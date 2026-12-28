// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
/*
 * backend-sim.c — in-memory fake backend for development, demos and CI.
 *
 * Never touches sysfs, never spawns processes, skips polkit.  The
 * global Io object is an iox_* policy domain (single-select — device
 * applies follow it), device objects expose native ∪ iox combined
 * strategy lists with effective CurrentStrategy names, and the Cache
 * domain runs the cax_* fake policy set.  Sim1.Hotplug drives
 * DevicesChanged and Sim1.SetAvailable flips any object's Available
 * flag for rehearsing the unavailable path.
 */
#include <glib/gi18n.h>
#include <string.h>

#include "schedmgr-core.h"

/* the fixed strategy ids of every simulated domain; display metadata
 * comes from the catalog like in the system backend */
static const gchar *const sim_cpu_ids[] = {
    "none", "scx_agent", "scx_simple", "scx_central", NULL
};

/* fake cax_* policies */
static const gchar *const sim_cax_ids[] = {
    "cax_mru", "cax_lhd", "cax_s3fifo", NULL
};

/* fake global iox_* policies; "none" = stop */
static const gchar *const sim_iox_ids[] = {
    "none", "iox_fifo", "iox_wedf", "iox_merge", NULL
};

static const gchar *const sim_io_scheds[] = {
    "none", "mq-deadline", "kyber", "bfq", "scx_io", NULL
};

static const struct {
    const gchar *dev, *desc, *current, *model;
    guint64 size_bytes;
} sim_devices[] = {
    { "sda",     "SATA SSD 512G", "kyber", "SATA SSD 512G",
      512ULL * 1000 * 1000 * 1000 },
    { "nvme0n1", "NVMe SSD 1T",   "kyber", "NVMe SSD 1T",
      1000ULL * 1000 * 1000 * 1000 },
    { "nvme1n1", "NVMe SSD 2T",   "kyber", "NVMe SSD 2T",
      2000ULL * 1000 * 1000 * 1000 },
    { NULL, NULL, NULL, NULL, 0 }
};

static gboolean sim_iox_known(const gchar *name)
{
    gint i;
    for (i = 0; sim_iox_ids[i]; i++)
        if (g_strcmp0(sim_iox_ids[i], name) == 0)
            return TRUE;
    return FALSE;
}

static gboolean sim_cax_known(const gchar *name)
{
    gint i;
    for (i = 0; sim_cax_ids[i]; i++)
        if (g_strcmp0(sim_cax_ids[i], name) == 0)
            return TRUE;
    return FALSE;
}

/* combined per-device list: native elevators ∪ global iox policies */
static gboolean sim_device_strategy_known(const gchar *name)
{
    gint i;

    for (i = 0; sim_io_scheds[i]; i++)
        if (g_strcmp0(sim_io_scheds[i], name) == 0)
            return TRUE;
    return g_str_has_prefix(name, "iox_") && sim_iox_known(name);
}

/* move the catalog-ordered entries of @l into @out (both own their
 * PmStrategy entries) */
static void sim_list_add(PmApp *app, PmObj *o, GPtrArray *out, PmSection sec,
                         PmSection fallback, const gchar *const *ids)
{
    GPtrArray *l = pm_catalog_strategies2(app->catalog, sec, fallback, ids);
    guint i;

    for (i = 0; i < l->len; i++)
        g_ptr_array_add(out, g_ptr_array_index(l, i));
    g_ptr_array_set_free_func(l, NULL);
    g_ptr_array_free(l, TRUE);
    (void)o;
}

static void sim_list(PmApp *app, PmObj *o, GPtrArray *out)
{
    switch (o->kind) {
    case PM_KIND_CPU:
        sim_list_add(app, o, out, PM_SECTION_CPU, PM_SECTION_CPU, sim_cpu_ids);
        break;
    case PM_KIND_CACHE:
        sim_list_add(app, o, out, PM_SECTION_CACHE, PM_SECTION_CACHE, sim_cax_ids);
        break;
    case PM_KIND_IO:
        sim_list_add(app, o, out, PM_SECTION_IO, PM_SECTION_IO, sim_iox_ids);
        break;
    case PM_KIND_DEVICE: {
        /* native elevators plus the global iox policies (the native
         * "none" already covers the stop entry) */
        GPtrArray *ids = g_ptr_array_new();
        gint i;

        for (i = 0; sim_io_scheds[i]; i++)
            g_ptr_array_add(ids, (gpointer)sim_io_scheds[i]);
        for (i = 0; sim_iox_ids[i]; i++)
            if (g_strcmp0(sim_iox_ids[i], "none") != 0)
                g_ptr_array_add(ids, (gpointer)sim_iox_ids[i]);
        g_ptr_array_add(ids, NULL);
        sim_list_add(app, o, out, PM_SECTION_DEVICE, PM_SECTION_IO,
                     (const gchar *const *)ids->pdata);
        g_ptr_array_free(ids, TRUE);
        break;
    }
    default:
        break;
    }
}

static void sim_apply(PmApp *app, PmObj *o, gchar *strategy,
                      gchar **params, PmDoneFn done, gpointer ud)
{
    gboolean known = FALSE;

    /* "none" applies to every loader domain as "no policy running",
     * even though the Cache and global Io lists do not contain it */
    if (pm_apply_none_is_accepted(o->kind) &&
        g_strcmp0(strategy, "none") == 0) {
        g_free(strategy);
        g_strfreev(params);
        done(app, o, "", NULL, NULL, ud);
        return;
    }

    switch (o->kind) {
    case PM_KIND_CPU: {
        gint i;
        for (i = 0; sim_cpu_ids[i]; i++)
            if (g_strcmp0(sim_cpu_ids[i], strategy) == 0)
                known = TRUE;
        break;
    }
    case PM_KIND_CACHE:
        known = sim_cax_known(strategy);
        break;
    case PM_KIND_IO:
        known = sim_iox_known(strategy);
        break;
    case PM_KIND_DEVICE:
        known = sim_device_strategy_known(strategy);
        break;
    default:
        known = FALSE;
        break;
    }

    if (!known) {
        GError *e = g_error_new(PM_ERROR, PM_ERR_NO_SUCH_STRATEGY,
                                "no such strategy: %s", strategy);

        g_free(strategy);
        g_strfreev(params);
        done(app, o, "", NULL, e, ud);
        return;
    }

    switch (o->kind) {
    case PM_KIND_CPU:
    case PM_KIND_IO:
        done(app, o, strategy, params, NULL, ud);  /* borrowed + owned */
        g_free(strategy);
        return;
    case PM_KIND_DEVICE:
        if (g_str_has_prefix(strategy, "iox_")) {
            if (!app->io || !app->io->available) {
                /* kernel lacks the scx_io elevator */
                GError *e = g_error_new(PM_ERROR, PM_ERR_NOT_AVAILABLE,
                                        "kernel lacks iosched_ext "
                                        "(scx_io elevator)");

                g_free(strategy);
                g_strfreev(params);
                done(app, o, "", NULL, e, ud);
                return;
            }
            /* the global iox policy is single-select system wide (the
             * last apply wins), the device moves onto the scx_io
             * elevator, and CurrentStrategy reports the effective name */
            pm_obj_set_current(app->io, strategy, NULL);
            g_free(o->raw);
            o->raw = g_strdup("scx_io");
            done(app, o, strategy, NULL, NULL, ud);
            g_free(strategy);
            return;
        }
        g_free(o->raw);
        o->raw = g_strdup(strategy);
        done(app, o, strategy, params, NULL, ud);
        g_free(strategy);
        return;
    default:
        /* cache: plain memory state change, params (e.g. -w override)
         * are recorded in CurrentParams */
        done(app, o, strategy, params, NULL, ud);
        g_free(strategy);
        return;
    }
}

static void sim_stop(PmApp *app, PmObj *o, PmDoneFn done, gpointer ud)
{
    /* pure memory model: stopping always yields "no policy running" */
    done(app, o, "", NULL, NULL, ud);
}

static gboolean sim_hotplug(PmApp *app, const gchar *action, const gchar *dev,
                            GError **error)
{
    if (g_strcmp0(action, "add") == 0) {
        PmObj *o;

        if (pm_app_find_device(app, dev)) {
            g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                        "device already exists: %s", dev);
            return FALSE;
        }
        if (!pm_dev_name_valid(dev)) {
            g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                        "invalid device name: %s", dev);
            return FALSE;
        }
        o = pm_app_add_device(app, dev,
                              N_("simulated block device (hotplug)"),
                              TRUE, "", "none", "none", "", 0);
        pm_app_refresh_io_devices(app);
        pm_app_devices_changed(app);
        (void)o;
        return TRUE;
    }
    if (g_strcmp0(action, "remove") == 0) {
        if (!pm_app_find_device(app, dev)) {
            g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                        "no such device: %s", dev);
            return FALSE;
        }
        pm_app_remove_device(app, dev);
        pm_app_devices_changed(app);
        return TRUE;
    }
    g_set_error(error, PM_ERROR, PM_ERR_NOT_SUPPORTED,
                "hotplug action must be 'add' or 'remove', not '%s'", action);
    return FALSE;
}

static void sim_startup(PmApp *app)
{
    gint i;

    app->cpu = pm_obj_new(app, PM_KIND_CPU, "Cpu");
    app->cpu->available = TRUE;

    app->cache = pm_obj_new(app, PM_KIND_CACHE, "Cache");
    app->cache->available = TRUE;

    app->io = pm_obj_new(app, PM_KIND_IO, "Io");
    app->io->available = TRUE;   /* sim pretends the scx_io elevator exists */

    for (i = 0; sim_devices[i].dev; i++) {
        pm_app_add_device(app, sim_devices[i].dev, sim_devices[i].desc,
                          TRUE, "", sim_devices[i].current,
                          sim_devices[i].current, sim_devices[i].model,
                          sim_devices[i].size_bytes);
    }
}

const PmBackend pm_sim_backend = {
    .id = "sim",
    .list_strategies = sim_list,
    .apply = sim_apply,
    .stop = sim_stop,
    .startup = sim_startup,
    .shutdown = NULL,
    .hotplug = sim_hotplug,
};
