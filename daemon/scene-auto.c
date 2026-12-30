// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
/*
 * scene-auto.c — the scene-driven decision module (see scene-auto.h).
 *
 * wident publishes the system-wide dominant scene on the same bus the daemon
 * is on: GetSystemState() answers the full state as a JSON string, and
 * SystemChanged(s json, t stamp) pushes it.  This module keeps the daemon's
 * domains in line with the scene the mapping table assigns them, subject to
 * the domain modes, the cooldown and the defaults an entry leaves out.
 *
 * Bus bookkeeping: the module subscribes on the connection the daemon already
 * owns (app->conns[0]); NameOwnerChanged tells it when io.kleinia.Wident
 * appears or leaves, GetNameOwner answers that question once at startup, and
 * every state carries a monotonically growing revision the module uses to
 * drop replies that a newer SystemChanged already overtook.  Each owner
 * change resets the revision, because a restarted wident counts from 1
 * again.
 *
 * Only the system-wide state is consumed: the per-subject signals
 * (ProfileChanged, SubjectRemoved) are deliberately not subscribed, because
 * the scene targets are literals and carry no subject-level direction.
 */
#include <json-c/json.h>

#include "scene-auto.h"

#define WIDENT_BUS_NAME   "io.kleinia.Wident"
#define WIDENT_PATH       "/io/kleinia/Wident"
#define WIDENT_IFACE      "io.kleinia.Classify1"
#define DBUS_NAME         "org.freedesktop.DBus"
#define DBUS_PATH         "/org/freedesktop/DBus"
#define DBUS_IFACE        "org.freedesktop.DBus"

#define AUTO_RETRY_MS     200    /* poll while an object's slot is taken */
#define AUTO_CALL_TIMEOUT 5000   /* GetSystemState round-trip, ms */

typedef struct {
    struct _PmAuto *m;
    PmObj          *o;
    gchar          *scene;      /* scene the switch belongs to */
    gchar          *strategy;   /* strategy id / elevator that was asked for */
    gboolean        fallback;   /* the switch applies the empty entry */
} PmAutoOp;

/* one GetSystemState round-trip: the reply belongs to the owner generation it
 * was issued for */
typedef struct {
    struct _PmAuto *m;
    guint           gen;
} PmAutoSync;

struct _PmAuto {
    PmApp           *app;
    GDBusConnection *conn;          /* borrowed from app->conns */
    guint            conn_wait_id;
    guint            first_id;
    guint            sub_owner;
    guint            sub_state;
    gchar           *owner;         /* unique name of io.kleinia.Wident, NULL if absent */
    guint            sync_gen;      /* increments per request and per owner change */
    gboolean         have_revision;
    gint64           revision;
    gchar           *reported;      /* dominant.scenario as reported, NULL if none */
    GHashTable      *failed;        /* scene id -> scene id, failed this boot */
    GHashTable      *missing_logged; /* "<scene>/<device>" already reported */
    gint64           last_switch_sec; /* monotonic second the last batch started */
    gboolean         bypass_cooldown;
    gboolean         in_pass;         /* an evaluation pass is running */
    gboolean         pass_pending;    /* a nested request waits for it */
    gboolean         pending_force;
    guint            retry_id;
    guint            cooldown_id;
    GPtrArray       *ops;           /* PmAutoOp* in flight */
    gboolean         stopped;
};

static void auto_pass(PmAuto *m, gboolean force, PmObj *only);

static gint64 mono_sec(void)
{
    return g_get_monotonic_time() / G_USEC_PER_SEC;
}

/* NULL and an empty vector both mean "no extra arguments" */
static gboolean params_equal(gchar **a, gchar **b)
{
    gsize i;

    if (!a || !b)
        return (!a || !*a) && (!b || !*b);
    for (i = 0; a[i] && b[i]; i++)
        if (g_strcmp0(a[i], b[i]) != 0)
            return FALSE;
    return a[i] == NULL && b[i] == NULL;
}

/* ---- pure decision helpers (unit-tested) ---- */

PmAutoSceneChoice pm_auto_scene_choose(const gchar *reported,
                                      GHashTable *failed)
{
    PmAutoSceneChoice c;

    c.scene = PM_AUTO_DESKTOP;
    c.failed = FALSE;
    if (!reported || !*reported)
        return c;
    /* a scene that failed this boot is still the scene wident reports; the
     * flag sends the domains to the empty entry instead of its targets */
    c.scene = reported;
    c.failed = (failed && g_hash_table_contains(failed, reported));
    return c;
}

gboolean pm_auto_cooldown_elapsed(gint64 now_sec, gint64 last_switch_sec,
                                  gint cooldown_sec)
{
    if (last_switch_sec <= 0)
        return TRUE;        /* no automatic switch started yet in this boot */
    if (cooldown_sec <= 0)
        return TRUE;
    return now_sec - last_switch_sec >= (gint64)cooldown_sec;
}

gboolean pm_auto_target_matches(const PmSceneTarget *target,
                                const gchar *current, gchar **current_params)
{
    const gchar *cur = current ? current : "";

    if (!target)
        return TRUE;
    if (g_strcmp0(target->id, "none") == 0) {
        if (*cur)
            return FALSE;
    } else if (g_strcmp0(target->id, cur) != 0) {
        return FALSE;
    }
    return params_equal(target->params, current_params);
}

/* ---- completion of one automatic switch ---- */

static void auto_op_free(PmAutoOp *op)
{
    g_free(op->scene);
    g_free(op->strategy);
    g_free(op);
}

static void auto_op_done(PmApp *app, PmObj *o, gboolean ok, gpointer ud)
{
    PmAutoOp *op = ud;
    PmAuto *m = op->m;
    gboolean refollow = FALSE;

    (void)app;
    g_ptr_array_remove(m->ops, op);
    if (!ok) {
        /* the backend rolled the switch back already; the reason is the
         * failure notice it left on the object (the D-Bus layer logs the
         * detailed loader failure one line above) */
        const gchar *reason = (o->status_message && *o->status_message)
                                  ? o->status_message : "no reason reported";

        g_warning("schedmgrd: scene '%s': switching %s to '%s' failed: %s",
                  op->scene, o->name, op->strategy, reason);
        if (!op->fallback) {
            g_hash_table_add(m->failed, g_strdup(op->scene));
            /* the reported scene falls back to the empty entry — every
             * domain on its default — right now, without waiting for the
             * cooldown, but only while that scene is still the one wident
             * reports; a scene that changed meanwhile is evaluated on its
             * own terms */
            refollow = g_strcmp0(m->reported, op->scene) == 0;
        }
        /* a failure while the empty entry is being applied has nothing
         * below it to fall back to: the defaults are the bottom, retrying
         * them would loop, so it is only logged */
    }
    auto_op_free(op);
    if (m->stopped)
        return;
    auto_pass(m, refollow, NULL);
}

/* ---- timers ---- */

static gboolean auto_retry_cb(gpointer ud)
{
    PmAuto *m = ud;

    m->retry_id = 0;
    auto_pass(m, FALSE, NULL);
    return G_SOURCE_REMOVE;
}

static gboolean auto_cooldown_cb(gpointer ud)
{
    PmAuto *m = ud;

    m->cooldown_id = 0;
    auto_pass(m, FALSE, NULL);
    return G_SOURCE_REMOVE;
}

static gboolean auto_first_cb(gpointer ud)
{
    PmAuto *m = ud;

    m->first_id = 0;
    auto_pass(m, FALSE, NULL);
    return G_SOURCE_REMOVE;
}

/* keep a poll running while some object still has to be waited for */
static void auto_schedule_retry(PmAuto *m, gboolean wait)
{
    if (wait) {
        if (!m->retry_id)
            m->retry_id = g_timeout_add(AUTO_RETRY_MS, auto_retry_cb, m);
        return;
    }
    if (m->retry_id) {
        g_source_remove(m->retry_id);
        m->retry_id = 0;
    }
}

/* the deferred scene is gone once nothing is left to apply */
static void auto_clear_cooldown(PmAuto *m)
{
    if (m->cooldown_id) {
        g_source_remove(m->cooldown_id);
        m->cooldown_id = 0;
    }
}

/* ---- evaluation ---- */

typedef struct {
    PmObj        *o;
    PmSceneTarget t;     /* id / params borrowed from the table */
    gboolean      fallback;  /* the target is the empty entry's */
} PmAutoCand;

static PmAutoOp *find_op(PmAuto *m, PmObj *o)
{
    guint i;

    for (i = 0; i < m->ops->len; i++) {
        PmAutoOp *op = g_ptr_array_index(m->ops, i);

        if (op->o == o)
            return op;
    }
    return NULL;
}

static void auto_start_switch(PmAuto *m, PmObj *o, const gchar *scene,
                              const PmSceneTarget *t, gboolean fallback)
{
    PmAutoOp *op = g_new0(PmAutoOp, 1);

    op->m = m;
    op->o = o;
    op->scene = g_strdup(scene);
    op->strategy = g_strdup(t->id);
    op->fallback = fallback;
    g_ptr_array_add(m->ops, op);
    g_message("schedmgrd: scene '%s': switching %s to '%s'", scene, o->name,
              t->id);
    pm_backend_apply_async_notify(o, t->id, g_strdupv(t->params),
                                   auto_op_done, op);
}

gboolean pm_auto_resolve_target(const PmSceneTarget *entry,
                                const gchar *default_strategy,
                                PmSceneTarget *out)
{
    if (entry && entry->id) {
        *out = *entry;
        return TRUE;
    }
    if (!default_strategy || !*default_strategy)
        return FALSE;
    out->id = (gchar *)default_strategy;   /* borrowed, like the entry's */
    out->params = NULL;
    return TRUE;
}

static void auto_collect_domain(PmAuto *m, PmObj *o, const PmSceneTarget *t,
                                gboolean fallback, GPtrArray *cands,
                                gboolean *wait)
{
    PmSceneTarget want;
    PmAutoCand *c;

    if (!o || !o->auto_on || !o->available)
        return;
    if (!pm_auto_resolve_target(t, o->default_strategy, &want))
        return;
    if (pm_auto_target_matches(&want, o->current, o->current_params))
        return;
    if (g_strcmp0(want.id, "none") == 0 &&
        pm_unload_rejected_unknown(o->kind, o->current)) {
        /* a scheduler this daemon did not start cannot be unloaded; the
         * domain keeps it and the scene is not turned into a failure */
        g_debug("schedmgrd: %s keeps its externally started scheduler while "
                "the scene asks for no policy", o->name);
        return;
    }
    if (find_op(m, o) || o->op_busy) {
        /* a manual operation or an earlier automatic switch is still running
         * on this object: wait for it and evaluate again afterwards */
        *wait = TRUE;
        return;
    }
    c = g_new0(PmAutoCand, 1);
    c->o = o;
    c->t = want;
    c->fallback = fallback;
    g_ptr_array_add(cands, c);
}

static void auto_collect_devices(PmAuto *m, const PmScenePolicy *pol,
                                 gboolean fallback, GPtrArray *cands,
                                 gboolean *wait)
{
    PmApp *app = m->app;
    GHashTable *named = pol ? pol->dev_elevators : NULL;
    GHashTableIter it;
    gpointer k, v;
    guint i;

    /* a device the entry names but the machine does not have is skipped,
     * never a reason to give up on the scene; one line per scene and
     * device */
    if (named) {
        g_hash_table_iter_init(&it, named);
        while (g_hash_table_iter_next(&it, &k, &v)) {
            const gchar *dev = k;

            if (pm_app_find_device(app, dev))
                continue;
            {
                gchar *key = g_strdup_printf("%s/%s", pol->id, dev);

                if (!g_hash_table_contains(m->missing_logged, key)) {
                    g_warning("schedmgrd: scene '%s' names device '%s', which "
                              "is not present; skipping its elevator", pol->id,
                              dev);
                    g_hash_table_add(m->missing_logged, key);
                } else {
                    g_free(key);
                }
            }
        }
    }

    for (i = 0; i < app->devices->len; i++) {
        PmObj *d = g_ptr_array_index(app->devices, i);
        const gchar *elevator = named ? g_hash_table_lookup(named, d->name)
                                      : NULL;
        PmAutoCand *c;

        if (!elevator) {
            /* the key is omitted: the device keeps the elevator
             * RestoreDefault would give it, which is the default of
             * [Io.DeviceDefaults] or [Io] DefaultStrategy.  A device without
             * a configured default is left exactly as it is, because
             * RestoreDefault reports NoDefault for it and changes nothing. */
            elevator = d->default_strategy;
            if (!elevator || !*elevator)
                continue;
        }
        if (!d->available)
            continue;
        if (g_strcmp0(d->raw, elevator) == 0)
            continue;
        if (find_op(m, d) || d->op_busy) {
            *wait = TRUE;
            continue;
        }
        c = g_new0(PmAutoCand, 1);
        c->o = d;
        c->t.id = (gchar *)elevator;
        c->t.params = NULL;
        c->fallback = fallback;
        g_ptr_array_add(cands, c);
    }
}

/* one evaluation pass over the three domains (or the one @only object when a
 * UseAuto() hook asks for a single domain).  @force skips the cooldown, which
 * the first evaluation of a boot and the fallback to the defaults after a
 * failure use. */
static void auto_pass_body(PmAuto *m, gboolean force, PmObj *only)
{
    PmApp *app = m->app;
    PmAutoSceneChoice choice;
    const PmScenePolicy *pol;
    PmObj *domains[3];
    GPtrArray *cands;
    gboolean fallback, wait = FALSE;
    guint i;

    if (m->stopped)
        return;
    choice = pm_auto_scene_choose(m->reported, m->failed);
    /* Manager1.Scene mirrors wident's report, not the table entry the
     * domains end up on */
    pm_app_set_scene(app, m->reported ? m->reported : "");
    /* a scene the table does not hold is an empty entry, and so is a scene
     * that failed earlier in this boot */
    pol = choice.failed ? NULL : pm_scene_lookup(app->scene_table,
                                                 choice.scene);
    if (!pol && !choice.failed)
        g_debug("schedmgrd: the scene table has no entry for scene '%s'; "
                "every domain follows RestoreDefault", choice.scene);
    fallback = pol == NULL;

    domains[0] = app->cpu;
    domains[1] = app->cache;
    domains[2] = app->io;
    cands = g_ptr_array_new_with_free_func(g_free);

    for (i = 0; i < G_N_ELEMENTS(domains); i++) {
        PmObj *o = domains[i];
        const PmSceneTarget *t = NULL;

        if (only && only != o)
            continue;
        if (pol)
            t = i == 0 ? &pol->cpu : (i == 1 ? &pol->cache : &pol->io);
        auto_collect_domain(m, o, t, fallback, cands, &wait);
    }
    /* the per-device elevators are part of the Io domain: they follow the Io
     * mode, and a UseAuto() on a device object evaluates the whole Io side */
    if (app->io && app->io->auto_on && (!only || only == app->io))
        auto_collect_devices(m, pol, fallback, cands, &wait);

    if (cands->len == 0) {
        m->bypass_cooldown = FALSE;
        auto_clear_cooldown(m);
        auto_schedule_retry(m, wait);
        g_ptr_array_free(cands, TRUE);
        return;
    }
    if (!force && !m->bypass_cooldown &&
        !pm_auto_cooldown_elapsed(mono_sec(), m->last_switch_sec,
                                  app->cfg.auto_cooldown_sec)) {
        gint64 due = m->last_switch_sec + app->cfg.auto_cooldown_sec;
        gint64 wait_s = due - mono_sec();

        if (wait_s < 1)
            wait_s = 1;
        /* the deferred scene is not replayed: when the cooldown expires the
         * domains are evaluated against whatever is dominant then */
        g_message("schedmgrd: scene '%s' differs from the running policies; "
                  "evaluating again when the %d s cooldown expires",
                  choice.scene, app->cfg.auto_cooldown_sec);
        if (m->cooldown_id)
            g_source_remove(m->cooldown_id);
        m->cooldown_id = g_timeout_add_seconds((guint)wait_s,
                                               auto_cooldown_cb, m);
        auto_schedule_retry(m, wait);
        g_ptr_array_free(cands, TRUE);
        return;
    }

    m->bypass_cooldown = FALSE;
    m->last_switch_sec = mono_sec();
    /* all three domains (and the per-device elevators) start in parallel: the
     * internal entry is asynchronous, so this loop only submits them */
    for (i = 0; i < cands->len; i++) {
        PmAutoCand *c = g_ptr_array_index(cands, i);

        auto_start_switch(m, c->o, choice.scene, &c->t, c->fallback);
    }
    g_ptr_array_free(cands, TRUE);
    /* a batch just started: a timer left from the previous deferral must not
     * fire in the middle of this one */
    auto_clear_cooldown(m);
    auto_schedule_retry(m, wait);
}

/* Passes must not nest: the internal apply entry reports back synchronously
 * for a local backend, so a switch started inside the loop would otherwise
 * re-enter the pass while it is still collecting candidates and start the
 * same domain twice.  A nested request is remembered and served once the
 * running pass is done. */
static void auto_pass(PmAuto *m, gboolean force, PmObj *only)
{
    if (m->in_pass) {
        m->pass_pending = TRUE;
        m->pending_force = m->pending_force || force;
        return;
    }
    m->in_pass = TRUE;
    auto_pass_body(m, force, only);
    m->in_pass = FALSE;
    if (m->pass_pending) {
        gboolean f = m->pending_force;

        m->pass_pending = FALSE;
        m->pending_force = FALSE;
        auto_pass(m, f, NULL);
    }
}

/* installed through pm_auto_set_eval_cb(): UseAuto() put @o back into
 * automatic mode, so the current scene is applied to it right away */
static void auto_eval_cb(PmApp *app, PmObj *o, gpointer ud)
{
    PmAuto *m = ud;

    (void)app;
    if (m->stopped)
        return;
    m->bypass_cooldown = TRUE;   /* the user asked for this domain explicitly;
                                  * a wait for a busy slot must not turn the
                                  * request into a deferred scene */
    auto_pass(m, FALSE, o);
}

/* ---- wident state ---- */

static void auto_parse_state(PmAuto *m, const gchar *text)
{
    struct json_object *root, *dominant, *revision;
    gchar *reported = NULL;
    gboolean have_rev = FALSE, changed;
    gint64 rev = 0;

    if (!text || !*text || g_strcmp0(text, "null") == 0) {
        g_message("schedmgrd: wident reports no system state; keeping scene "
                  "'%s'", m->reported ? m->reported : "");
        return;
    }
    root = json_tokener_parse(text);
    if (!root || !json_object_is_type(root, json_type_object)) {
        g_warning("schedmgrd: cannot parse the wident system state; keeping "
                  "scene '%s'", m->reported ? m->reported : "");
        if (root)
            json_object_put(root);
        return;
    }
    if (json_object_object_get_ex(root, "revision", &revision)) {
        if (json_object_is_type(revision, json_type_int)) {
            rev = json_object_get_int64(revision);
            have_rev = TRUE;
        } else if (json_object_is_type(revision, json_type_double)) {
            rev = (gint64)json_object_get_double(revision);
            have_rev = TRUE;
        }
    }
    if (!have_rev)
        g_warning("schedmgrd: the wident system state carries no revision; "
                  "staleness cannot be detected");

    if (have_rev && m->have_revision && rev < m->revision) {
        g_debug("schedmgrd: dropping a wident state older than revision "
                "%" G_GINT64_FORMAT, m->revision);
        json_object_put(root);
        return;
    }

    /* dominant null / a missing scenario means "no dominant scene" */
    if (json_object_object_get_ex(root, "dominant", &dominant) &&
        json_object_is_type(dominant, json_type_object)) {
        struct json_object *scenario = NULL;

        if (json_object_object_get_ex(dominant, "scenario", &scenario) &&
            json_object_is_type(scenario, json_type_string)) {
            const gchar *s = json_object_get_string(scenario);

            if (s && *s)
                reported = g_strdup(s);
        }
    }
    json_object_put(root);

    if (have_rev) {
        m->have_revision = TRUE;
        m->revision = rev;
    }
    changed = g_strcmp0(m->reported, reported) != 0;
    if (changed) {
        g_free(m->reported);
        m->reported = reported;
        reported = NULL;
    }
    g_free(reported);
    if (changed)
        auto_pass(m, FALSE, NULL);
}

static void auto_state_cb(GObject *source, GAsyncResult *res, gpointer ud)
{
    PmAutoSync *s = ud;
    PmAuto *m = s->m;
    GVariant *reply;
    GError *e = NULL;
    const gchar *text;

    reply = g_dbus_connection_call_finish(G_DBUS_CONNECTION(source), res, &e);
    if (m->stopped || s->gen != m->sync_gen) {
        /* the owner changed or the module stopped meanwhile */
        if (reply)
            g_variant_unref(reply);
        g_clear_error(&e);
        g_free(s);
        return;
    }
    g_free(s);
    if (!reply) {
        g_warning("schedmgrd: cannot read the wident system state: %s; "
                  "keeping scene '%s'", e->message,
                  m->reported ? m->reported : "");
        g_error_free(e);
        return;
    }
    if (!g_variant_is_of_type(reply, G_VARIANT_TYPE("(s)"))) {
        g_warning("schedmgrd: GetSystemState answered %s instead of a string; "
                  "keeping scene '%s'", g_variant_get_type_string(reply),
                  m->reported ? m->reported : "");
        g_variant_unref(reply);
        return;
    }
    g_variant_get(reply, "(&s)", &text);
    auto_parse_state(m, text);
    g_variant_unref(reply);
}

static void auto_sync_system_state(PmAuto *m)
{
    PmAutoSync *s = g_new0(PmAutoSync, 1);

    s->m = m;
    s->gen = ++m->sync_gen;
    g_dbus_connection_call(m->conn, WIDENT_BUS_NAME, WIDENT_PATH, WIDENT_IFACE,
                           "GetSystemState", NULL, G_VARIANT_TYPE("(s)"),
                           G_DBUS_CALL_FLAGS_NONE, AUTO_CALL_TIMEOUT, NULL,
                           auto_state_cb, s);
}

static void auto_set_owner(PmAuto *m, const gchar *owner)
{
    if (g_strcmp0(m->owner, owner) == 0)
        return;
    g_free(m->owner);
    m->owner = (owner && *owner) ? g_strdup(owner) : NULL;
    /* a fresh wident counts its revisions from 1 again, and a reply still in
     * flight belongs to the instance that just left */
    m->sync_gen++;
    m->have_revision = FALSE;
    m->revision = 0;
    if (!m->owner) {
        g_message("schedmgrd: wident left the bus; using scene '%s'",
                  PM_AUTO_DESKTOP);
        g_free(m->reported);
        m->reported = NULL;
        auto_pass(m, FALSE, NULL);
        return;
    }
    g_message("schedmgrd: wident is on the bus; reading its system state");
    auto_sync_system_state(m);
}

static void auto_owner_changed_cb(GDBusConnection *conn, const gchar *sender,
                                  const gchar *path, const gchar *iface,
                                  const gchar *member, GVariant *params,
                                  gpointer ud)
{
    PmAuto *m = ud;
    const gchar *name, *old_owner, *new_owner;

    (void)conn; (void)sender; (void)path; (void)iface; (void)member;
    if (!g_variant_is_of_type(params, G_VARIANT_TYPE("(sss)")))
        return;
    g_variant_get(params, "(&s&s&s)", &name, &old_owner, &new_owner);
    (void)old_owner;
    if (g_strcmp0(name, WIDENT_BUS_NAME) != 0)
        return;
    auto_set_owner(m, new_owner);
}

static void auto_system_changed_cb(GDBusConnection *conn, const gchar *sender,
                                   const gchar *path, const gchar *iface,
                                   const gchar *member, GVariant *params,
                                   gpointer ud)
{
    PmAuto *m = ud;
    gchar *text;
    guint64 stamp;

    (void)conn; (void)path; (void)iface; (void)member;
    /* the subscription matches any sender so a stale well-known-name match
     * cannot leak through: only the instance the module tracks counts */
    if (!m->owner || g_strcmp0(sender, m->owner) != 0)
        return;
    if (!g_variant_is_of_type(params, G_VARIANT_TYPE("(st)")))
        return;
    g_variant_get(params, "(st)", &text, &stamp);
    (void)stamp;
    auto_parse_state(m, text);
    g_free(text);
}

static void auto_name_owner_cb(GObject *source, GAsyncResult *res, gpointer ud)
{
    PmAuto *m = ud;
    GVariant *reply;
    GError *e = NULL;
    const gchar *owner;

    reply = g_dbus_connection_call_finish(G_DBUS_CONNECTION(source), res, &e);
    if (m->stopped) {
        if (reply)
            g_variant_unref(reply);
        g_clear_error(&e);
        return;
    }
    if (!reply) {
        /* ServiceUnknown: no wident is running, which is the normal state and
         * means "desktop" */
        g_debug("schedmgrd: wident is not on the bus (%s)", e->message);
        g_error_free(e);
        auto_set_owner(m, NULL);
        return;
    }
    g_variant_get(reply, "(&s)", &owner);
    auto_set_owner(m, owner);
    g_variant_unref(reply);
}

static gboolean auto_conn_cb(gpointer ud)
{
    PmAuto *m = ud;
    PmApp *app = m->app;

    m->conn_wait_id = 0;
    if (app->conns->len == 0) {
        if (app->direct_mode) {
            /* --bus-address: no bus daemon, hence no wident to follow */
            g_message("schedmgrd: direct connection mode, no wident to follow; "
                      "using scene '%s'", PM_AUTO_DESKTOP);
            return G_SOURCE_REMOVE;
        }
        m->conn_wait_id = g_timeout_add(AUTO_RETRY_MS, auto_conn_cb, m);
        return G_SOURCE_REMOVE;
    }
    m->conn = g_ptr_array_index(app->conns, 0);
    m->sub_owner = g_dbus_connection_signal_subscribe(
        m->conn, DBUS_NAME, DBUS_IFACE, "NameOwnerChanged", DBUS_PATH,
        WIDENT_BUS_NAME, G_DBUS_SIGNAL_FLAGS_NONE, auto_owner_changed_cb, m,
        NULL);
    m->sub_state = g_dbus_connection_signal_subscribe(
        m->conn, NULL, WIDENT_IFACE, "SystemChanged", WIDENT_PATH, NULL,
        G_DBUS_SIGNAL_FLAGS_NONE, auto_system_changed_cb, m, NULL);
    g_dbus_connection_call(m->conn, DBUS_NAME, DBUS_PATH, DBUS_IFACE,
                           "GetNameOwner", g_variant_new("(s)", WIDENT_BUS_NAME),
                           G_VARIANT_TYPE("(s)"), G_DBUS_CALL_FLAGS_NONE,
                           AUTO_CALL_TIMEOUT, NULL, auto_name_owner_cb, m);
    return G_SOURCE_REMOVE;
}

/* ---- module lifetime ---- */

PmAuto *pm_auto_start(PmApp *app)
{
    PmAuto *m = g_new0(PmAuto, 1);

    m->app = app;
    m->failed = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, NULL);
    m->missing_logged = g_hash_table_new_full(g_str_hash, g_str_equal, g_free,
                                              NULL);
    m->ops = g_ptr_array_new();
    pm_auto_set_eval_cb(app, auto_eval_cb, m);
    /* the first evaluation runs from an idle callback: the daemon has not
     * entered its main loop yet and nothing may be applied before the object
     * tree is complete.  It is not held back by the cooldown. */
    m->first_id = g_idle_add(auto_first_cb, m);
    /* the bus connection is created asynchronously by pm_dbus_setup(), so the
     * subscriptions wait for it; a direct connection (--bus-address) never
     * gets one and stays on "desktop" for the whole run */
    if (app->direct_mode) {
        g_message("schedmgrd: direct connection mode, no wident to follow; "
                  "using scene '%s'", PM_AUTO_DESKTOP);
    } else {
        m->conn_wait_id = g_timeout_add(AUTO_RETRY_MS, auto_conn_cb, m);
    }
    return m;
}

void pm_auto_stop(PmAuto *m)
{
    guint i;

    if (!m)
        return;
    m->stopped = TRUE;
    pm_auto_set_eval_cb(m->app, NULL, NULL);
    if (m->conn && m->sub_owner)
        g_dbus_connection_signal_unsubscribe(m->conn, m->sub_owner);
    if (m->conn && m->sub_state)
        g_dbus_connection_signal_unsubscribe(m->conn, m->sub_state);
    if (m->conn_wait_id)
        g_source_remove(m->conn_wait_id);
    if (m->first_id)
        g_source_remove(m->first_id);
    if (m->retry_id)
        g_source_remove(m->retry_id);
    if (m->cooldown_id)
        g_source_remove(m->cooldown_id);
    /* switches still in flight are answered from the D-Bus layer's aborted
     * path, which does not call the notification hook, so their records are
     * released here */
    for (i = 0; i < m->ops->len; i++)
        auto_op_free(g_ptr_array_index(m->ops, i));
    g_ptr_array_free(m->ops, TRUE);
    g_hash_table_destroy(m->failed);
    g_hash_table_destroy(m->missing_logged);
    g_free(m->owner);
    g_free(m->reported);
    g_free(m);
}
