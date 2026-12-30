// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
/*
 * schedmgr-core.c — pure helpers shared by schedmgrd, its backends and the
 * unit tests: config parsing, state.ini, scheduler-list parsing, sysfs
 * path composition / device filtering and the static strategy
 * description table.  No function here touches the real /sys unless it
 * is handed "/" as the root, and nothing here talks to DBus.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <glib/gi18n.h>
#include <glib/gstdio.h>
#include <string.h>
#include <sys/utsname.h>
#include <unistd.h>

#include "schedmgr-core.h"

/* ---------------- error domain ---------------- */

GQuark pm_error_quark(void)
{
    static GQuark q;
    if (!q)
        q = g_quark_from_static_string("schedmgr-error");
    return q;
}

const gchar *pm_err_name(PmErrCode code)
{
    switch (code) {
    case PM_ERR_NO_SUCH_STRATEGY: return PM_ERR_PREFIX "NoSuchStrategy";
    case PM_ERR_NOT_SUPPORTED:    return PM_ERR_PREFIX "NotSupported";
    case PM_ERR_NOT_RUNNING:      return PM_ERR_PREFIX "NotRunning";
    case PM_ERR_NO_DEFAULT:       return PM_ERR_PREFIX "NoDefault";
    case PM_ERR_NOT_AVAILABLE:    return PM_ERR_PREFIX "NotAvailable";
    case PM_ERR_NOT_AUTHORIZED:   return PM_ERR_PREFIX "NotAuthorized";
    case PM_ERR_FAILED:           return PM_ERR_PREFIX "Failed";
    default:                      return PM_ERR_PREFIX "Failed";
    }
}

/* ---------------- configuration ---------------- */

void pm_config_defaults(PmConfig *cfg)
{
    memset(cfg, 0, sizeof(*cfg));
    cfg->sched_dirs = g_strdup("/usr/bin");
    cfg->state_dir = g_strdup("/var/lib/kleinia/schedmgr");
    cfg->io_poll_sec = 5;
    cfg->io_skip = g_strdup("zram,loop");
    cfg->cpu_default = g_strdup("none");
    cfg->cache_default = g_strdup("");
    cfg->io_default = g_strdup("");
    cfg->iox_dirs = g_strdup("/usr/bin:/usr/local/bin:/var/usrlocal/bin");
    cfg->cax_dirs = g_strdup("/usr/bin:/usr/local/bin:/var/usrlocal/bin");
    cfg->cache_watch_dir = g_strdup("/var/tmp");
    cfg->cache_cgroup = g_strdup("/sys/fs/cgroup/cache_ext_schedmgr");
    cfg->io_dev_defaults = g_hash_table_new_full(g_str_hash, g_str_equal,
                                                 g_free, g_free);
    cfg->auto_enabled = FALSE;
    cfg->auto_cooldown_sec = 60;
    cfg->auto_table = g_strdup(PM_SCENE_TABLE_PATH);
    cfg->auto_override = g_strdup("/etc/kleinia/schedmgr/scene-policies.ini");
}

/* ---- [Auto] values ---- */

/* An absent key keeps the compiled-in default; a key that is present but
 * cannot be read as its type is fatal, because a value the daemon cannot
 * honour must not be replaced by a guess. */
static gboolean auto_key_boolean(GKeyFile *kf, const gchar *key,
                                 gboolean *out, GError **error)
{
    GError *e = NULL;
    gboolean v;

    if (!g_key_file_has_key(kf, "Auto", key, NULL))
        return TRUE;
    v = g_key_file_get_boolean(kf, "Auto", key, &e);
    if (e) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "[Auto] %s: expected true or false: %s", key, e->message);
        g_error_free(e);
        return FALSE;
    }
    *out = v;
    return TRUE;
}

static gboolean auto_key_int(GKeyFile *kf, const gchar *key, gint min,
                             gint *out, GError **error)
{
    GError *e = NULL;
    gint v;

    if (!g_key_file_has_key(kf, "Auto", key, NULL))
        return TRUE;
    v = g_key_file_get_integer(kf, "Auto", key, &e);
    if (e) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "[Auto] %s: expected an integer >= %d: %s", key, min,
                    e->message);
        g_error_free(e);
        return FALSE;
    }
    if (v < min) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "[Auto] %s: expected an integer >= %d, got %d", key, min,
                    v);
        return FALSE;
    }
    *out = v;
    return TRUE;
}

/* Paths are used as given: a relative one would silently resolve against
 * the service's working directory, so it is rejected here. */
static gboolean auto_key_path(GKeyFile *kf, const gchar *key, gchar **out,
                              GError **error)
{
    gchar *s;

    if (!g_key_file_has_key(kf, "Auto", key, NULL))
        return TRUE;
    s = g_key_file_get_string(kf, "Auto", key, NULL);
    if (!s || !*s) {
        g_free(s);
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "[Auto] %s: expected an absolute path, got an empty "
                    "value", key);
        return FALSE;
    }
    if (!g_path_is_absolute(s)) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "[Auto] %s: expected an absolute path, got '%s'", key, s);
        g_free(s);
        return FALSE;
    }
    g_free(*out);
    *out = s;
    return TRUE;
}

static gboolean config_auto_load(PmConfig *cfg, GKeyFile *kf, GError **error)
{
    if (!g_key_file_has_group(kf, "Auto"))
        return TRUE;
    return auto_key_boolean(kf, "Enable", &cfg->auto_enabled, error) &&
           auto_key_int(kf, "CooldownSec", 0, &cfg->auto_cooldown_sec, error) &&
           auto_key_path(kf, "Table", &cfg->auto_table, error) &&
           auto_key_path(kf, "Override", &cfg->auto_override, error);
}

gboolean pm_config_load(PmConfig *cfg, const gchar *path, GError **error)
{
    GKeyFile *kf;
    gchar *s;
    gint n;

    pm_config_defaults(cfg);
    if (!path || !g_file_test(path, G_FILE_TEST_EXISTS))
        return TRUE;

    kf = g_key_file_new();
    if (!g_key_file_load_from_file(kf, path, G_KEY_FILE_NONE, NULL)) {
        g_key_file_free(kf);
        g_warning("schedmgrd: cannot parse config file %s, using defaults", path);
        return TRUE;
    }

    s = g_key_file_get_string(kf, "Cpu", "SchedDirs", NULL);
    if (s && *s) { g_free(cfg->sched_dirs); cfg->sched_dirs = s; } else g_free(s);
    s = g_key_file_get_string(kf, "Cpu", "DefaultStrategy", NULL);
    if (s) { g_free(cfg->cpu_default); cfg->cpu_default = s; }

    s = g_key_file_get_string(kf, "Cache", "DefaultStrategy", NULL);
    if (s) { g_free(cfg->cache_default); cfg->cache_default = s; }
    s = g_key_file_get_string(kf, "Cache", "CaxDirs", NULL);
    if (s && *s) { g_free(cfg->cax_dirs); cfg->cax_dirs = s; } else g_free(s);
    s = g_key_file_get_string(kf, "Cache", "WatchDir", NULL);
    if (s && *s) { g_free(cfg->cache_watch_dir); cfg->cache_watch_dir = s; } else g_free(s);
    s = g_key_file_get_string(kf, "Cache", "Cgroup", NULL);
    if (s && *s) { g_free(cfg->cache_cgroup); cfg->cache_cgroup = s; } else g_free(s);

    s = g_key_file_get_string(kf, "Io", "SkipPrefixes", NULL);
    if (s) { g_free(cfg->io_skip); cfg->io_skip = s; }
    s = g_key_file_get_string(kf, "Io", "DefaultStrategy", NULL);
    if (s) { g_free(cfg->io_default); cfg->io_default = s; }
    s = g_key_file_get_string(kf, "Io", "IoxDirs", NULL);
    if (s && *s) { g_free(cfg->iox_dirs); cfg->iox_dirs = s; } else g_free(s);
    n = g_key_file_get_integer(kf, "Io", "PollIntervalSec", NULL);
    if (n > 0)
        cfg->io_poll_sec = n;

    if (g_key_file_has_group(kf, "Io.DeviceDefaults")) {
        gsize i, len = 0;
        gchar **keys = g_key_file_get_keys(kf, "Io.DeviceDefaults", &len, NULL);
        for (i = 0; keys && i < len; i++) {
            s = g_key_file_get_string(kf, "Io.DeviceDefaults", keys[i], NULL);
            if (s && *s)
                g_hash_table_insert(cfg->io_dev_defaults,
                                    g_strdup(keys[i]), s);
            else
                g_free(s);
        }
        g_strfreev(keys);
    }

    if (!config_auto_load(cfg, kf, error)) {
        g_key_file_free(kf);
        return FALSE;
    }

    g_key_file_free(kf);
    return TRUE;
}

void pm_config_free(PmConfig *cfg)
{
    g_free(cfg->sched_dirs);
    g_free(cfg->state_dir);
    g_free(cfg->io_skip);
    g_free(cfg->cpu_default);
    g_free(cfg->cache_default);
    g_free(cfg->io_default);
    g_free(cfg->iox_dirs);
    g_free(cfg->cax_dirs);
    g_free(cfg->cache_watch_dir);
    g_free(cfg->cache_cgroup);
    g_free(cfg->auto_table);
    g_free(cfg->auto_override);
    g_clear_pointer(&cfg->io_dev_defaults, g_hash_table_destroy);
    memset(cfg, 0, sizeof(*cfg));
}

/* ---------------- state.ini ---------------- */

static int cmp_str(gconstpointer a, gconstpointer b)
{
    return g_strcmp0(*(gchar *const *)a, *(gchar *const *)b);
}

void pm_state_clear(PmState *st)
{
    g_free(st->cpu_strategy);
    g_strfreev(st->cpu_params);
    g_free(st->cpu_mode);
    g_free(st->cache_strategy);
    g_strfreev(st->cache_params);
    g_free(st->cache_mode);
    g_free(st->io_global);
    g_free(st->io_mode);
    g_clear_pointer(&st->io, g_hash_table_destroy);
    memset(st, 0, sizeof(*st));
}

void pm_state_load(PmState *st, const gchar *state_dir)
{
    gchar *path;
    GKeyFile *kf;
    gsize len = 0, i;
    gchar **keys;

    memset(st, 0, sizeof(*st));
    path = g_build_filename(state_dir, "state.ini", NULL);
    if (!g_file_test(path, G_FILE_TEST_EXISTS)) {
        g_free(path);
        return;
    }
    kf = g_key_file_new();
    if (!g_key_file_load_from_file(kf, path, G_KEY_FILE_NONE, NULL)) {
        g_key_file_free(kf);
        g_free(path);
        return;
    }
    st->existed = TRUE;
    st->cpu_strategy = g_key_file_get_string(kf, "cpu", "Strategy", NULL);
    if (!st->cpu_strategy)
        st->cpu_strategy = g_key_file_get_string(kf, "cpu", "strategy", NULL);
    st->cpu_params = g_key_file_get_string_list(kf, "cpu", "Params", &len, NULL);
    if (!st->cpu_params)
        st->cpu_params = g_key_file_get_string_list(kf, "cpu", "params", &len, NULL);
    st->cpu_mode = g_key_file_get_string(kf, "cpu", "Mode", NULL);
    if (!st->cpu_mode)
        st->cpu_mode = g_key_file_get_string(kf, "cpu", "mode", NULL);

    st->cache_strategy = g_key_file_get_string(kf, "cache", "Strategy", NULL);
    if (!st->cache_strategy)
        st->cache_strategy = g_key_file_get_string(kf, "cache", "strategy", NULL);
    st->cache_params = g_key_file_get_string_list(kf, "cache", "Params", &len, NULL);
    if (!st->cache_params)
        st->cache_params = g_key_file_get_string_list(kf, "cache", "params", &len, NULL);
    st->cache_mode = g_key_file_get_string(kf, "cache", "Mode", NULL);
    if (!st->cache_mode)
        st->cache_mode = g_key_file_get_string(kf, "cache", "mode", NULL);

    keys = g_key_file_get_keys(kf, "io", &len, NULL);
    if (keys) {
        st->io = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, g_free);
        for (i = 0; i < len; i++) {
            gchar *v = g_key_file_get_string(kf, "io", keys[i], NULL);
            if (g_strcmp0(keys[i], "Global") == 0) {
                /* [io] Global = running iox loader */
                g_free(st->io_global);
                st->io_global = v ? v : g_strdup("");
                continue;
            }
            if (g_strcmp0(keys[i], "Mode") == 0 ||
                g_strcmp0(keys[i], "mode") == 0) {
                /* [io] Mode = the Io domain's mode, not a device */
                g_free(st->io_mode);
                st->io_mode = v ? v : g_strdup("");
                continue;
            }
            if (v && *v)
                g_hash_table_insert(st->io, g_strdup(keys[i]), v);
            else
                g_free(v);
        }
        g_strfreev(keys);
    }
    g_key_file_free(kf);
    g_free(path);
}

/* a domain's "Mode=" line is written only for a real value: a NULL mode
 * means "this daemon does not manage the domain's mode right now" */
static void state_set_mode(GKeyFile *kf, const gchar *group, const gchar *mode)
{
    if (mode && (g_strcmp0(mode, "auto") == 0 ||
                 g_strcmp0(mode, "manual") == 0))
        g_key_file_set_string(kf, group, "Mode", mode);
}

gchar *pm_state_dump(const gchar *cpu_strategy, gchar **cpu_params,
                     const gchar *cpu_mode,
                     const gchar *cache_strategy, gchar **cache_params,
                     const gchar *cache_mode,
                     const gchar *io_global, GHashTable *io,
                     const gchar *io_mode)
{
    GKeyFile *kf = g_key_file_new();
    GList *keys, *l;
    gchar *text;

    /* "unknown" marks a CPU scheduler that this daemon did not start
     * and cannot restore; it is not a strategy name and must not
     * reach the state file */
    if (cpu_strategy && g_strcmp0(cpu_strategy, "unknown") == 0)
        cpu_strategy = "";
    if (cpu_strategy && *cpu_strategy)
        g_key_file_set_string(kf, "cpu", "Strategy", cpu_strategy);
    else
        g_key_file_set_string(kf, "cpu", "Strategy", "");
    if (cpu_params && cpu_params[0])
        g_key_file_set_string_list(kf, "cpu", "Params",
                                   (const gchar *const *)cpu_params,
                                   g_strv_length(cpu_params));
    state_set_mode(kf, "cpu", cpu_mode);

    if (cache_strategy && *cache_strategy) {
        g_key_file_set_string(kf, "cache", "Strategy", cache_strategy);
        if (cache_params && cache_params[0])
            g_key_file_set_string_list(kf, "cache", "Params",
                                       (const gchar *const *)cache_params,
                                       g_strv_length(cache_params));
    } else {
        g_key_file_set_string(kf, "cache", "Strategy", "");
    }
    state_set_mode(kf, "cache", cache_mode);

    if (io_global && *io_global)
        g_key_file_set_string(kf, "io", "Global", io_global);
    state_set_mode(kf, "io", io_mode);
    if (io) {
        /* sort the device keys: GHashTable iteration order is not
         * stable, and equal state must always dump to equal text */
        GPtrArray *sorted = g_ptr_array_new();
        guint n;

        keys = g_hash_table_get_keys(io);
        for (l = keys; l; l = l->next)
            g_ptr_array_add(sorted, l->data);
        g_list_free(keys);
        g_ptr_array_sort(sorted, cmp_str);
        for (n = 0; n < sorted->len; n++) {
            const gchar *k = g_ptr_array_index(sorted, n);
            const gchar *v = g_hash_table_lookup(io, k);

            if (v && *v)
                g_key_file_set_string(kf, "io", k, v);
        }
        g_ptr_array_free(sorted, TRUE);
    }

    text = g_key_file_to_data(kf, NULL, NULL);
    g_key_file_free(kf);
    return text;
}

gboolean pm_state_save_text(const gchar *state_dir, const gchar *text,
                            GError **error)
{
    gchar *path;
    gboolean ok;

    g_mkdir_with_parents(state_dir, 0755);
    path = g_build_filename(state_dir, "state.ini", NULL);
    ok = g_file_set_contents(path, text, -1, error);
    g_free(path);
    return ok;
}

gboolean pm_state_save(const gchar *state_dir, const gchar *cpu_strategy,
                       gchar **cpu_params, const gchar *cpu_mode,
                       const gchar *cache_strategy, gchar **cache_params,
                       const gchar *cache_mode, const gchar *io_global,
                       GHashTable *io, const gchar *io_mode, GError **error)
{
    gchar *text = pm_state_dump(cpu_strategy, cpu_params, cpu_mode,
                                cache_strategy, cache_params, cache_mode,
                                io_global, io, io_mode);
    gboolean ok = pm_state_save_text(state_dir, text, error);

    g_free(text);
    return ok;
}

/* ---------------- scheduler list parsing ---------------- */

gchar **pm_parse_scheduler_list(const gchar *text, gchar **current_out)
{
    GPtrArray *arr = g_ptr_array_new_with_free_func(g_free);
    gchar **toks, **p;

    if (current_out)
        *current_out = NULL;
    if (!text) {
        g_ptr_array_add(arr, NULL);
        return (gchar **)g_ptr_array_free(arr, FALSE);
    }

    toks = g_strsplit_set(text, " \t\r\n", -1);
    for (p = toks; *p; p++) {
        gsize len;
        if (!**p)
            continue;
        len = strlen(*p);
        if ((*p)[0] == '[' && (*p)[len - 1] == ']' && len >= 2) {
            gchar *inner = g_strndup(*p + 1, len - 2);
            if (*inner) {
                g_ptr_array_add(arr, g_strdup(inner));
                if (current_out) {
                    g_free(*current_out);
                    *current_out = g_strdup(inner);
                }
            }
            g_free(inner);
        } else {
            g_ptr_array_add(arr, g_strdup(*p));
        }
    }
    g_strfreev(toks);
    g_ptr_array_add(arr, NULL);
    return (gchar **)g_ptr_array_free(arr, FALSE);
}

gboolean pm_read_scheduler_file(const gchar *path, gchar ***names_out,
                                gchar **current_out, GError **error)
{
    gchar *buf = NULL;
    gboolean ok;

    if (names_out)
        *names_out = NULL;
    if (current_out)
        *current_out = NULL;

    if (!g_file_get_contents(path, &buf, NULL, error))
        return FALSE;
    ok = TRUE;
    if (names_out)
        *names_out = pm_parse_scheduler_list(buf, current_out);
    else if (current_out) {
        gchar **tmp = pm_parse_scheduler_list(buf, current_out);
        g_strfreev(tmp);
    }
    g_free(buf);
    return ok;
}

gboolean pm_write_scheduler_file(const gchar *path, const gchar *sched,
                                 gchar **confirmed_out, GError **error)
{
    gchar *line, *buf = NULL, *current = NULL;
    gsize len;
    gssize n;
    int fd;

    if (confirmed_out)
        *confirmed_out = NULL;

    fd = g_open(path, O_WRONLY, 0);
    if (fd < 0) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "cannot open %s for writing: %s", path, g_strerror(errno));
        return FALSE;
    }
    line = g_strdup_printf("%s\n", sched);
    len = strlen(line);
    n = write(fd, line, len);
    g_free(line);
    close(fd);
    if (n != (gssize)len) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "short write to %s: %s", path, g_strerror(errno));
        return FALSE;
    }

    /* confirm by reading back the bracketed entry */
    if (!g_file_get_contents(path, &buf, NULL, error))
        return FALSE;
    {
        gchar **tmp = pm_parse_scheduler_list(buf, &current);
        g_strfreev(tmp);
    }
    g_free(buf);
    if (!current) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "no active scheduler reported by %s after write", path);
        return FALSE;
    }
    if (g_strcmp0(current, sched) != 0) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "scheduler did not switch to '%s' (still '%s')",
                    sched, current);
        g_free(current);
        return FALSE;
    }
    if (confirmed_out)
        *confirmed_out = current;
    else
        g_free(current);
    return TRUE;
}

/* ---------------- device filtering / enumeration ---------------- */

gboolean pm_device_should_skip(const gchar *dev, const gchar *skip_csv)
{
    gchar **p, **toks;
    gboolean skip = FALSE;

    if (!skip_csv || !*skip_csv)
        return FALSE;
    toks = g_strsplit(skip_csv, ",", 0);
    for (p = toks; *p; p++) {
        g_strstrip(*p);
        if (**p && g_str_has_prefix(dev, *p)) {
            skip = TRUE;
            break;
        }
    }
    g_strfreev(toks);
    return skip;
}

/* device names end up in object paths (no escaping) and in written
 * sysfs files; only a conservative [A-Za-z0-9_]{1,63} set is accepted */
gboolean pm_dev_name_valid(const gchar *dev)
{
    const gchar *p;
    gsize len;

    if (!dev || !*dev)
        return FALSE;
    len = strlen(dev);
    if (len > 63)
        return FALSE;
    for (p = dev; *p; p++) {
        if (!g_ascii_isalnum(*p) && *p != '_')
            return FALSE;
    }
    return TRUE;
}

/* warned_names tracks device names already reported as unsafe so each
 * name is logged once per process, not once per poll */
GPtrArray *pm_enumerate_block_devices(const gchar *sys_root, const gchar *skip_csv)
{
    GPtrArray *out = g_ptr_array_new_with_free_func(g_free);
    gchar *block = g_build_filename(sys_root, "block", NULL);
    GDir *d = g_dir_open(block, 0, NULL);
    static GHashTable *warned_names;
    const gchar *n;

    if (!warned_names)
        warned_names = g_hash_table_new_full(g_str_hash, g_str_equal,
                                             g_free, NULL);
    if (!d) {
        g_free(block);
        return out;
    }
    while ((n = g_dir_read_name(d))) {
        gchar *sched;
        if (pm_device_should_skip(n, skip_csv))
            continue;
        if (!pm_dev_name_valid(n)) {
            if (!g_hash_table_contains(warned_names, n)) {
                g_warning("schedmgrd: skipping block device with unsafe "
                          "name: %s", n);
                g_hash_table_add(warned_names, g_strdup(n));
            }
            continue;
        }
        sched = g_build_filename(block, n, "queue", "scheduler", NULL);
        if (g_file_test(sched, G_FILE_TEST_EXISTS))
            g_ptr_array_add(out, g_strdup(n));
        g_free(sched);
    }
    g_dir_close(d);
    g_free(block);
    g_ptr_array_sort(out, cmp_str);
    return out;
}

/* ---------------- sysfs path helpers ---------------- */

gchar *pm_path_block(const gchar *sys_root, const gchar *dev)
{
    return g_build_filename(sys_root, "block", dev, NULL);
}

gchar *pm_path_sched(const gchar *sys_root, const gchar *dev)
{
    gchar *b = pm_path_block(sys_root, dev);
    gchar *p = g_build_filename(b, "queue", "scheduler", NULL);
    g_free(b);
    return p;
}

gchar *pm_path_model(const gchar *sys_root, const gchar *dev)
{
    gchar *b = pm_path_block(sys_root, dev);
    gchar *p = g_build_filename(b, "device", "model", NULL);
    g_free(b);
    return p;
}

gchar *pm_path_size(const gchar *sys_root, const gchar *dev)
{
    gchar *b = pm_path_block(sys_root, dev);
    gchar *p = g_build_filename(b, "size", NULL);
    g_free(b);
    return p;
}

/* read one trimmed line from a file, NULL on failure */
static gchar *read_trimmed(const gchar *path)
{
    gchar *buf = NULL, *t, *r;

    if (!g_file_get_contents(path, &buf, NULL, NULL))
        return NULL;
    if (!buf)
        return NULL;
    t = g_strstrip(buf);
    if (!*t) {
        g_free(buf);
        return NULL;
    }
    r = g_strdup(t);
    g_free(buf);
    return r;
}

gchar *pm_read_sched_ext_state(const gchar *sys_root)
{
    gchar *p = g_build_filename(sys_root, "kernel", "sched_ext", "state", NULL);
    gchar *s = read_trimmed(p);

    g_free(p);
    return s;
}

void pm_device_identity(const gchar *sys_root, const gchar *dev,
                        gchar **model_out, guint64 *size_out)
{
    gchar *model, *size_str, *p;

    p = pm_path_model(sys_root, dev);
    model = read_trimmed(p);
    g_free(p);
    p = pm_path_size(sys_root, dev);
    size_str = read_trimmed(p);
    g_free(p);

    if (model_out)
        *model_out = model ? model : g_strdup("");
    else
        g_free(model);
    if (size_out) {
        /* sysfs size counts 512-byte sectors */
        *size_out = size_str ? g_ascii_strtoull(size_str, NULL, 10) * 512 : 0;
    }
    g_free(size_str);
}

gchar *pm_device_description(const gchar *sys_root, const gchar *dev)
{
    gchar *model, *desc;
    guint64 bytes = 0;
    gdouble gib;

    pm_device_identity(sys_root, dev, &model, &bytes);
    gib = (gdouble)bytes / (1024.0 * 1024.0 * 1024.0);

    if (*model && bytes)
        desc = g_strdup_printf("%s (%.1f GiB)", model, gib);
    else if (*model)
        desc = g_strdup(model);
    else if (bytes)
        desc = g_strdup_printf("%s (%.1f GiB)", dev, gib);
    else
        desc = g_strdup(dev);
    g_free(model);
    return desc;
}

/* ---------------- strategy catalog ---------------- */

static const gchar *const section_names[] = { "Cpu", "Cache", "Io", "Device" };

static void strategy_info_free(gpointer p)
{
    PmStrategyInfo *i = p;

    if (!i)
        return;
    g_free(i->id);
    g_free(i->name);
    g_free(i->description);
    g_free(i->suited_for);
    g_free(i->group);
    g_free(i);
}

/* "<Section>." prefix of a catalog group name, NULL when the prefix names
 * no known section */
static const gchar *section_prefix(const gchar *group, PmSection *out)
{
    gsize i;

    for (i = 0; i < G_N_ELEMENTS(section_names); i++) {
        gsize n = strlen(section_names[i]);

        if (g_str_has_prefix(group, section_names[i]) && group[n] == '.') {
            *out = (PmSection)i;
            return group + n + 1;
        }
    }
    return NULL;
}

static gboolean catalog_fail(GKeyFile *kf, GError **error,
                             const gchar *format, ...) G_GNUC_PRINTF(3, 4);

static gboolean catalog_fail(GKeyFile *kf, GError **error,
                             const gchar *format, ...)
{
    va_list ap;
    gchar *m;

    va_start(ap, format);
    m = g_strdup_vprintf(format, ap);
    va_end(ap);
    g_set_error(error, PM_ERROR, PM_ERR_FAILED, "%s", m);
    g_free(m);
    g_key_file_free(kf);
    return FALSE;
}

/* one catalog key as an owned string; a missing key is "" */
static gchar *catalog_key(GKeyFile *kf, const gchar *group, const gchar *key)
{
    gchar *v = g_key_file_get_value(kf, group, key, NULL);

    return v ? v : g_strdup("");
}

PmCatalog *pm_catalog_load(const gchar *path, GError **error)
{
    GKeyFile *kf = g_key_file_new();
    PmCatalog *c;
    gchar **groups = NULL;
    gsize n_groups = 0, gi;
    GError *e = NULL;

    if (!path || !*path) {
        catalog_fail(kf, error, "no strategy catalog path given");
        return NULL;
    }
    if (!g_key_file_load_from_file(kf, path, G_KEY_FILE_NONE, &e)) {
        gchar *why = g_strdup(e->message);

        g_clear_error(&e);
        catalog_fail(kf, error, "cannot read strategy catalog %s: %s",
                     path, why);
        g_free(why);
        return NULL;
    }
    c = g_new0(PmCatalog, 1);
    for (gi = 0; gi < G_N_ELEMENTS(c->sections); gi++)
        c->sections[gi] = g_ptr_array_new_with_free_func(strategy_info_free);
    c->group_desc = g_hash_table_new_full(g_str_hash, g_str_equal,
                                          g_free, g_free);

    groups = g_key_file_get_groups(kf, &n_groups);
    for (gi = 0; gi < n_groups; gi++) {
        const gchar *group = groups[gi];
        const gchar *id;
        PmSection sec = PM_SECTION_CPU;
        PmStrategyInfo *info;
        gchar *gdesc;
        const gchar *known;

        id = section_prefix(group, &sec);
        if (!id) {
            catalog_fail(kf, error, "strategy catalog %s: group [%s] is not "
                         "<Cpu|Cache|Io|Device>.<strategy id>", path, group);
            goto fail;
        }
        if (!*id) {
            catalog_fail(kf, error, "strategy catalog %s: group [%s] names "
                         "no strategy", path, group);
            goto fail;
        }
        info = g_new0(PmStrategyInfo, 1);
        info->id = g_strdup(id);
        info->name = catalog_key(kf, group, "Name");
        info->description = catalog_key(kf, group, "Description");
        info->suited_for = catalog_key(kf, group, "SuitedFor");
        info->group = catalog_key(kf, group, "Group");
        g_ptr_array_add(c->sections[sec], info);

        gdesc = catalog_key(kf, group, "GroupDescription");
        if (*gdesc) {
            if (!*info->group) {
                g_free(gdesc);
                catalog_fail(kf, error, "strategy catalog %s: group [%s] has "
                             "a GroupDescription but no Group", path, group);
                goto fail;
            }
            known = g_hash_table_lookup(c->group_desc, info->group);
            if (known && g_strcmp0(known, gdesc) != 0) {
                g_free(gdesc);
                catalog_fail(kf, error, "strategy catalog %s: two different "
                             "GroupDescription values for group '%s'", path,
                             info->group);
                goto fail;
            }
            if (!known)
                g_hash_table_insert(c->group_desc, g_strdup(info->group),
                                    gdesc);
            else
                g_free(gdesc);
        } else {
            g_free(gdesc);
        }
    }
    g_strfreev(groups);
    g_key_file_free(kf);
    return c;

fail:
    g_strfreev(groups);
    pm_catalog_free(c);
    return NULL;
}

void pm_catalog_free(PmCatalog *c)
{
    guint i;

    if (!c)
        return;
    for (i = 0; i < G_N_ELEMENTS(c->sections); i++)
        g_ptr_array_free(c->sections[i], TRUE);
    g_hash_table_destroy(c->group_desc);
    g_free(c);
}

const PmStrategyInfo *pm_catalog_find(const PmCatalog *c, PmSection s,
                                      const gchar *id)
{
    guint i;

    if (!c || !id || s > PM_SECTION_DEVICE)
        return NULL;
    for (i = 0; i < c->sections[s]->len; i++) {
        const PmStrategyInfo *info = g_ptr_array_index(c->sections[s], i);

        if (g_strcmp0(info->id, id) == 0)
            return info;
    }
    return NULL;
}

const gchar *pm_catalog_group_description(const PmCatalog *c,
                                          const gchar *group)
{
    if (!c || !group || !*group)
        return NULL;
    return g_hash_table_lookup(c->group_desc, group);
}

static PmStrategy *strategy_from_info(const PmStrategyInfo *info)
{
    PmStrategy *s = g_new0(PmStrategy, 1);

    s->name = g_strdup(info->id);
    s->display_name = g_strdup(info->name);
    s->description = g_strdup(info->description);
    s->suited_for = g_strdup(info->suited_for);
    s->group = g_strdup(info->group);
    return s;
}

GPtrArray *pm_catalog_strategies2(const PmCatalog *c, PmSection s,
                                   PmSection fallback,
                                   const gchar *const *ids)
{
    GPtrArray *out = g_ptr_array_new_with_free_func(pm_strategy_free);
    GHashTable *wanted;
    GHashTable *listed;
    PmSection order[2];
    gsize n_secs = 1, si;
    guint i;

    order[0] = s;
    if (fallback != s) {
        order[1] = fallback;
        n_secs = 2;
    }
    wanted = g_hash_table_new(g_str_hash, g_str_equal);
    listed = g_hash_table_new(g_str_hash, g_str_equal);
    for (i = 0; ids && ids[i]; i++)
        g_hash_table_add(wanted, (gpointer)ids[i]);

    for (si = 0; c && si < n_secs; si++) {
        const GPtrArray *sec = c->sections[order[si]];

        for (i = 0; i < sec->len; i++) {
            const PmStrategyInfo *info = g_ptr_array_index(sec, i);

            if (!g_hash_table_contains(wanted, info->id) ||
                g_hash_table_contains(listed, info->id))
                continue;
            g_ptr_array_add(out, strategy_from_info(info));
            g_hash_table_add(listed, info->id);
        }
    }
    /* strategies no section registers keep their scan order and carry
     * empty metadata so clients can fall back */
    for (i = 0; ids && ids[i]; i++) {
        PmStrategy *st;

        if (g_hash_table_contains(listed, ids[i]) ||
            pm_catalog_find(c, s, ids[i]) ||
            (n_secs > 1 && pm_catalog_find(c, fallback, ids[i])))
            continue;
        st = g_new0(PmStrategy, 1);
        st->name = g_strdup(ids[i]);
        st->display_name = g_strdup("");
        st->description = g_strdup("");
        st->suited_for = g_strdup("");
        st->group = g_strdup("");
        g_ptr_array_add(out, st);
        g_hash_table_add(listed, st->name);
    }
    g_hash_table_destroy(listed);
    g_hash_table_destroy(wanted);
    return out;
}

GPtrArray *pm_catalog_strategies(const PmCatalog *c, PmSection s,
                                 const gchar *const *ids)
{
    return pm_catalog_strategies2(c, s, s, ids);
}

void pm_strategy_free(gpointer p)
{
    PmStrategy *s = p;
    if (!s)
        return;
    g_free(s->name);
    g_free(s->display_name);
    g_free(s->description);
    g_free(s->suited_for);
    g_free(s->group);
    g_free(s);
}

void pm_strategy_group_free(gpointer p)
{
    PmStrategyGroup *g = p;

    if (!g)
        return;
    g_free(g->group);
    g_free(g->description);
    g_free(g);
}

GPtrArray *pm_strategy_groups(const PmCatalog *c, const GPtrArray *strategies)
{
    GPtrArray *out = g_ptr_array_new_with_free_func(pm_strategy_group_free);
    GHashTable *seen = g_hash_table_new(g_str_hash, g_str_equal);
    guint i;

    for (i = 0; strategies && i < strategies->len; i++) {
        const PmStrategy *s = g_ptr_array_index(strategies, i);
        const gchar *group = (s->group && *s->group) ? s->group : "";
        const gchar *desc;
        PmStrategyGroup *g;

        if (g_hash_table_contains(seen, group))
            continue;
        g_hash_table_add(seen, (gpointer)group);
        desc = pm_catalog_group_description(c, group);
        g = g_new0(PmStrategyGroup, 1);
        g->group = g_strdup(group);
        g->description = g_strdup(desc ? desc : "");
        g_ptr_array_add(out, g);
    }
    g_hash_table_destroy(seen);
    return out;
}

/* ---------------- scene→policy mapping table ---------------- */

#define SCENE_GROUP_PREFIX "Scene."

/* the ids a scene group uses: "none" is always available for every
 * domain, whether or not the daemon lists it */
static gboolean scene_id_allowed(const GPtrArray *ids, const gchar *id)
{
    guint i;

    if (g_strcmp0(id, "none") == 0)
        return TRUE;
    for (i = 0; ids && i < ids->len; i++)
        if (g_strcmp0(g_ptr_array_index(ids, i), id) == 0)
            return TRUE;
    return FALSE;
}

PmSceneAllowed *pm_scene_allowed_new(const PmConfig *cfg,
                                     const PmCatalog *catalog)
{
    PmSceneAllowed *a = g_new0(PmSceneAllowed, 1);
    const GPtrArray *dev;
    guint i;

    /* the same directory scans the domain strategy lists come from */
    a->cpu = pm_scan_prefix_exes(cfg->sched_dirs, "scx_");
    a->cache = pm_scan_prefix_exes(cfg->cax_dirs, "cax_");
    a->io = pm_scan_prefix_exes(cfg->iox_dirs, "iox_");

    /* per-device elevators are the Device.* entries of the catalog; "none"
     * stays available even on a catalog that does not register it */
    a->elevators = g_ptr_array_new_with_free_func(g_free);
    dev = catalog ? catalog->sections[PM_SECTION_DEVICE] : NULL;
    for (i = 0; dev && i < dev->len; i++) {
        const PmStrategyInfo *si = g_ptr_array_index(dev, i);

        g_ptr_array_add(a->elevators, g_strdup(si->id));
    }
    if (!scene_id_allowed(a->elevators, "none"))
        g_ptr_array_add(a->elevators, g_strdup("none"));
    return a;
}

void pm_scene_allowed_free(PmSceneAllowed *a)
{
    if (!a)
        return;
    g_ptr_array_free(a->cpu, TRUE);
    g_ptr_array_free(a->cache, TRUE);
    g_ptr_array_free(a->io, TRUE);
    g_ptr_array_free(a->elevators, TRUE);
    g_free(a);
}

static void scene_policy_free(gpointer data)
{
    PmScenePolicy *p = data;

    if (!p)
        return;
    g_free(p->id);
    g_free(p->cpu.id);
    g_strfreev(p->cpu.params);
    g_free(p->cache.id);
    g_strfreev(p->cache.params);
    g_free(p->io.id);
    g_strfreev(p->io.params);
    g_clear_pointer(&p->dev_elevators, g_hash_table_destroy);
    g_free(p);
}

/* one "<id>=<strategy or none>" line plus its optional argv line; a group
 * that omits the key leaves the domain on its default (out->id stays NULL) */
static gboolean scene_target_parse(GKeyFile *kf, const gchar *group,
                                   const gchar *key, const gchar *params_key,
                                   const GPtrArray *allowed,
                                   PmSceneTarget *out, GError **error)
{
    gchar *id, *ps;
    gchar **argv = NULL;
    gint argc = 0;

    if (!g_key_file_has_key(kf, group, key, NULL)) {
        /* arguments of a domain that is not named have nothing to attach
         * to: the omitted key means "default, no extra arguments" */
        if (g_key_file_has_key(kf, group, params_key, NULL)) {
            g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                        "[%s] %s: names arguments for a domain the group "
                        "leaves at its default; write %s as well or drop it",
                        group, params_key, key);
            return FALSE;
        }
        out->id = NULL;
        out->params = NULL;
        return TRUE;
    }
    id = g_key_file_get_string(kf, group, key, NULL);
    if (!id || !*id) {
        g_free(id);
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "[%s] %s: empty value; write a strategy id or 'none'",
                    group, key);
        return FALSE;
    }
    if (!scene_id_allowed(allowed, id)) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "[%s] %s: '%s' is not a strategy the daemon can run "
                    "(neither 'none' nor a policy the configured strategy "
                    "directory holds)", group, key, id);
        g_free(id);
        return FALSE;
    }

    ps = g_key_file_get_string(kf, group, params_key, NULL);
    if (ps && *ps) {
        GError *e = NULL;

        if (!g_shell_parse_argv(ps, &argc, &argv, &e)) {
            g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                        "[%s] %s: cannot be split into arguments: %s",
                        group, params_key, e->message);
            g_free(ps);
            g_free(id);
            g_error_free(e);
            return FALSE;
        }
        if (argc == 0) {
            g_strfreev(argv);
            argv = NULL;
        }
    }
    g_free(ps);

    if (argv && g_strcmp0(id, "none") == 0) {
        /* the daemon rejects parameters for "none" on every loader
         * domain, so a table that carries them can never be applied */
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "[%s] %s: strategy 'none' takes no arguments", group,
                    params_key);
        g_strfreev(argv);
        g_free(id);
        return FALSE;
    }

    out->id = id;
    out->params = argv;
    return TRUE;
}

static PmScenePolicy *scene_policy_parse(GKeyFile *kf, const gchar *group,
                                         const PmSceneAllowed *allowed,
                                         GError **error)
{
    static const gchar *const documented[] = { "Cpu", "CpuParams", "Cache",
                                               "CacheParams", "Io", "IoParams",
                                               NULL };
    PmScenePolicy *p = g_new0(PmScenePolicy, 1);
    gchar **keys;
    gsize len = 0, i;
    guint k;

    p->id = g_strdup(group + strlen(SCENE_GROUP_PREFIX));
    p->dev_elevators = g_hash_table_new_full(g_str_hash, g_str_equal,
                                             g_free, g_free);

    if (!scene_target_parse(kf, group, "Cpu", "CpuParams", allowed->cpu,
                            &p->cpu, error) ||
        !scene_target_parse(kf, group, "Cache", "CacheParams", allowed->cache,
                            &p->cache, error) ||
        !scene_target_parse(kf, group, "Io", "IoParams", allowed->io,
                            &p->io, error)) {
        scene_policy_free(p);
        return NULL;
    }

    /* unknown keys are almost always typos that would silently change what
     * the scene does, so the group is closed: only the documented keys and
     * the open IoDevice.* set are accepted */
    keys = g_key_file_get_keys(kf, group, &len, NULL);
    for (i = 0; keys && i < len; i++) {
        gboolean known = FALSE;

        for (k = 0; documented[k]; k++)
            if (g_strcmp0(keys[i], documented[k]) == 0)
                known = TRUE;
        if (known)
            continue;
        if (g_str_has_prefix(keys[i], "IoDevice.")) {
            const gchar *dev = keys[i] + strlen("IoDevice.");
            gchar *ev = g_key_file_get_string(kf, group, keys[i], NULL);

            if (!pm_dev_name_valid(dev)) {
                g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                            "[%s] %s: '%s' is not a block device name", group,
                            keys[i], dev);
                g_free(ev);
                goto fail;
            }
            if (!ev || !scene_id_allowed(allowed->elevators, ev)) {
                g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                            "[%s] %s: '%s' is not an elevator the catalog "
                            "registers under Device.*", group, keys[i],
                            ev ? ev : "");
                g_free(ev);
                goto fail;
            }
            g_hash_table_insert(p->dev_elevators, g_strdup(dev), ev);
            continue;
        }
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "[%s] %s: unknown key (the group takes Cpu, CpuParams, "
                    "Cache, CacheParams, Io, IoParams and IoDevice.<dev>)",
                    group, keys[i]);
        goto fail;
    }
    g_strfreev(keys);
    return p;

fail:
    g_strfreev(keys);
    scene_policy_free(p);
    return NULL;
}

/* read one mapping file; *absent is set when the file does not exist, which
 * is an error for the table and "not in effect" for the admin override */
static GKeyFile *scene_file_open(const gchar *path, const gchar *key,
                                 gboolean *absent, GError **error)
{
    GKeyFile *kf = g_key_file_new();
    GError *e = NULL;

    *absent = FALSE;
    if (!g_file_test(path, G_FILE_TEST_EXISTS)) {
        g_key_file_free(kf);
        *absent = TRUE;
        return NULL;
    }
    if (!g_key_file_load_from_file(kf, path, G_KEY_FILE_NONE, &e)) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "[Auto] %s: cannot parse %s: %s", key, path, e->message);
        g_key_file_free(kf);
        g_error_free(e);
        return NULL;
    }
    return kf;
}

/* merge one file into the table; an id the table already holds replaces
 * the entry as a whole (its IoDevice.* lines go with it) */
static gboolean scene_file_merge(GKeyFile *kf, const gchar *key,
                                 PmSceneTable *t,
                                 const PmSceneAllowed *allowed, GError **error)
{
    gchar **groups = g_key_file_get_groups(kf, NULL);
    guint i;

    for (i = 0; groups && groups[i]; i++) {
        const gchar *group = groups[i];
        PmScenePolicy *p, *old;
        guint pos;

        if (!g_str_has_prefix(group, SCENE_GROUP_PREFIX) ||
            !group[strlen(SCENE_GROUP_PREFIX)]) {
            g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                        "[Auto] %s: [%s] is not a scene group (the table "
                        "holds [Scene.<scene id>] groups only)", key, group);
            g_strfreev(groups);
            return FALSE;
        }
        p = scene_policy_parse(kf, group, allowed, error);
        if (!p) {
            g_strfreev(groups);
            return FALSE;
        }
        old = g_hash_table_lookup(t->index, p->id);
        if (!old) {
            g_ptr_array_add(t->scenes, p);
        } else {
            pos = 0;
            while (pos < t->scenes->len &&
                   g_ptr_array_index(t->scenes, pos) != old)
                pos++;
            g_ptr_array_remove_index(t->scenes, pos);   /* frees old */
            g_ptr_array_insert(t->scenes, pos, p);
        }
        g_hash_table_insert(t->index, p->id, p);
    }
    g_strfreev(groups);
    return TRUE;
}

PmSceneTable *pm_scene_table_load(const gchar *table, const gchar *override,
                                  const PmSceneAllowed *allowed,
                                  GError **error)
{
    PmSceneTable *t = g_new0(PmSceneTable, 1);
    GKeyFile *kf;
    gboolean absent;

    t->scenes = g_ptr_array_new_with_free_func(scene_policy_free);
    t->index = g_hash_table_new(g_str_hash, g_str_equal);

    kf = scene_file_open(table, "Table", &absent, error);
    if (!kf) {
        if (absent)
            g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                        "[Auto] Table: no such file: %s", table);
        goto fail;
    }
    if (!scene_file_merge(kf, "Table", t, allowed, error)) {
        g_key_file_free(kf);
        goto fail;
    }
    g_key_file_free(kf);

    if (override && *override) {
        kf = scene_file_open(override, "Override", &absent, error);
        if (!kf && !absent)
            goto fail;      /* unreadable override: an admin error */
        if (kf) {           /* absent override: simply not in effect */
            if (!scene_file_merge(kf, "Override", t, allowed, error)) {
                g_key_file_free(kf);
                goto fail;
            }
            g_key_file_free(kf);
        }
    }

    /* the table may name no scene at all: every scene is then an empty
     * entry and every domain follows RestoreDefault */
    return t;

fail:
    pm_scene_table_free(t);
    return NULL;
}

void pm_scene_table_free(PmSceneTable *t)
{
    if (!t)
        return;
    g_clear_pointer(&t->index, g_hash_table_destroy);
    g_clear_pointer(&t->scenes, g_ptr_array_unref);
    g_free(t);
}

const PmScenePolicy *pm_scene_lookup(const PmSceneTable *t, const gchar *scene)
{
    if (!t || !scene)
        return NULL;
    return g_hash_table_lookup(t->index, scene);
}

/* read the process start time (field 22 of /proc/<pid>/stat) */
guint64 pm_proc_starttime(pid_t pid)
{
    gchar *path = g_strdup_printf("/proc/%ld/stat", (long)pid);
    gchar *buf = NULL;
    guint64 t = 0;

    if (g_file_get_contents(path, &buf, NULL, NULL)) {
        gchar *p = strrchr(buf, ')');
        unsigned long v = 0;

        if (p)
            sscanf(p + 1,
                   "%*s %*s %*s %*s %*s %*s %*s %*s %*s %*s"
                   " %*s %*s %*s %*s %*s %*s %*s %*s %*s %lu",
                   &v);
        t = (guint64)v;
    }
    g_free(buf);
    g_free(path);
    return t;
}

/* ---------------- loader stderr tail distillation ---------------- */

#define TAIL_LINE_MAX   200   /* per-line clip, "…" marks the cut */
#define TAIL_TOTAL_MAX  512   /* whole-line clip of the joined summary */

gchar *pm_utf8_sanitize(const gchar *text, gssize len)
{
    const gchar *p, *end;
    GString *s;

    if (!text || len == 0)
        return g_strdup("");
    if (len < 0)
        len = (gssize)strlen(text);
    end = text + len;
    s = g_string_sized_new((gsize)len);
    p = text;
    while (p < end) {
        gunichar ch = g_utf8_get_char_validated(p, (gssize)(end - p));

        if (ch == 0x1B) {
            /* Rust schedulers log through tracing, which keeps emitting
             * colour and style escapes even when stdout is not a
             * terminal; strip the well-formed sequences so their
             * parameter bytes never surface as visible text in log
             * lines or waste summary budget.  Incomplete or unknown
             * sequences fall through to the control-character branch
             * below (conservative: never eat plain text). */
            const gchar *q = p + 1;
            const gchar *seq_end = NULL;

            if (q < end && *q == '[') {
                /* CSI: parameter bytes 0x30-0x3F, intermediate bytes
                 * 0x20-0x2F, a single final byte 0x40-0x7E */
                const gchar *r = q + 1;

                while (r < end && ((*r >= 0x30 && *r <= 0x3F) ||
                                   (*r >= 0x20 && *r <= 0x2F)))
                    r++;
                if (r < end && *r >= 0x40 && *r <= 0x7E)
                    seq_end = r + 1;
            } else if (q < end && *q == ']') {
                /* OSC: free text up to BEL or the two-byte ST (ESC \) */
                const gchar *r = q + 1;

                while (r < end) {
                    if (*r == 0x07) {
                        seq_end = r + 1;
                        break;
                    }
                    if (*r == 0x1B) {
                        if (r + 1 < end && r[1] == '\\')
                            seq_end = r + 2;
                        break;
                    }
                    r++;
                }
            } else if (q < end && *q >= 0x30 && *q <= 0x7E) {
                /* two-byte escape (ESC plus one final byte) */
                seq_end = q + 1;
            }
            if (seq_end) {
                p = seq_end;
                continue;
            }
        }

        if (ch == (gunichar)-1 || ch == (gunichar)-2) {
            /* an invalid byte, or the remnant of a multi-byte sequence
             * that a length limit cut apart: one replacement char per
             * lost byte */
            g_string_append_unichar(s, 0xFFFD);
            p++;
            continue;
        }
        /* control characters other than newline and tab would corrupt
         * log lines and protocol framing; newline and tab are
         * formatting, keep them (an embedded NUL never reaches this
         * branch: the validator classifies it as an invalid byte) */
        if (g_unichar_iscntrl(ch) && ch != '\n' && ch != '\t') {
            g_string_append_c(s, ' ');
            p++;
            continue;
        }
        g_string_append_len(s, p, (gsize)(g_utf8_next_char(p) - p));
        p = g_utf8_next_char(p);
    }
    return g_string_free(s, FALSE);
}

/* Split a stderr tail into sanitized trimmed non-empty lines, merging a
 * bare "Caused by:" line with the non-empty line that follows it (loaders
 * in the style of Rust's anyhow print the cause header and the cause text
 * on separate lines; clients need them as one line).  Returns a
 * NULL-terminated array of newly allocated strings. */
static gchar **tail_compact_lines(const gchar *tail)
{
    gchar **raw = g_strsplit(tail ? tail : "", "\n", -1);
    GPtrArray *out = g_ptr_array_new();
    gint i;
    gchar *pending_cause = NULL;

    for (i = 0; raw && raw[i]; i++) {
        gchar *line = g_strstrip(pm_utf8_sanitize(raw[i], -1));

        if (!*line) {
            g_free(line);
            continue;
        }
        if (strcmp(line, "Caused by:") == 0) {
            /* the cause text follows on the next non-empty line */
            g_free(pending_cause);
            pending_cause = line;
            continue;
        }
        if (pending_cause) {
            gchar *joined = g_strdup_printf("Caused by: %s", line);

            g_free(line);
            g_free(pending_cause);
            pending_cause = NULL;
            line = joined;
        }
        g_ptr_array_add(out, line);
    }
    g_free(pending_cause);
    g_ptr_array_add(out, NULL);
    g_strfreev(raw);
    return (gchar **)g_ptr_array_free(out, FALSE);
}

gchar *pm_loader_failure_summary(const gchar *tail)
{
    gchar **lines = tail_compact_lines(tail);
    guint n = g_strv_length(lines);
    GString *s;
    guint i, first;

    if (n == 0) {
        g_strfreev(lines);
        return NULL;
    }
    /* the most recent lines explain the failure; keep at most the last
     * four so progress chatter further back stays out */
    first = n > 4 ? n - 4 : 0;
    s = g_string_new("");
    for (i = first; i < n; i++) {
        gchar *line = lines[i];
        gsize len = strlen(line);

        if (s->len)
            g_string_append(s, "; ");
        if (len > TAIL_LINE_MAX) {
            /* the lines are already valid UTF-8 (tail_compact_lines
             * sanitizes): keep the tail of the line and mark the cut
             * with a leading "…" — the informative part of a log line
             * (the message) sits at its end while timestamps, level,
             * thread and module take the front.  The clip lands on a
             * character boundary so "…" never splits a multi-byte
             * character. */
            const gchar *cut = line + (len - (TAIL_LINE_MAX - 3));

            while (cut > line && ((*cut) & 0xC0) == 0x80)
                cut--;   /* step back over UTF-8 continuation bytes */
            g_string_append(s, "…");
            g_string_append(s, cut);
        } else {
            g_string_append(s, line);
        }
        /* whole-line clip from the front: the newest lines sit at the
         * end of the joined text and must survive; cut at the first
         * "; " separator past the budget when there is one (the
         * separator itself is ASCII, so the cut stays on a character
         * boundary) */
        if (s->len > TAIL_TOTAL_MAX) {
            const gchar *from = s->str + (s->len - TAIL_TOTAL_MAX);
            const gchar *sep = strstr(from, "; ");
            const gchar *cut = sep ? sep + 2 : from;

            g_string_erase(s, 0, (gsize)(cut - s->str));
            g_string_prepend(s, "…");
        }
    }
    g_strfreev(lines);
    if (s->len == 0) {
        g_string_free(s, TRUE);
        return NULL;
    }
    return g_string_free(s, FALSE);
}

/* ---------------- domain helpers ---------------- */

const PmDomainInfo *pm_domains(gsize *n_out)
{
    static const PmDomainInfo domains[] = {
        { PM_ROOT_PATH "/Cpu",   "cpu",   N_("CPU") },
        { PM_ROOT_PATH "/Cache", "cache", N_("Page Cache") },
        { PM_ROOT_PATH "/Io",    "io",    N_("Disk") },
    };

    if (n_out)
        *n_out = G_N_ELEMENTS(domains);
    return domains;
}

gboolean pm_obj_note_change(PmObj *o, gboolean succeeded, gint64 now_sec)
{
    if (!o || !succeeded)
        return FALSE;
    g_free(o->previous);
    o->previous = g_strdup(o->current ? o->current : "");
    o->last_changed = now_sec;
    return TRUE;
}

gboolean pm_apply_none_is_accepted(PmObjKind kind)
{
    return kind == PM_KIND_CPU || kind == PM_KIND_CACHE ||
           kind == PM_KIND_IO;
}

gboolean pm_unload_rejected_unknown(PmObjKind kind, const gchar *current)
{
    return kind == PM_KIND_CPU && g_strcmp0(current, "unknown") == 0;
}

const gchar *pm_iox_no_loader_message(void)
{
    return N_("scx_io scheduler selected but no iox policy is running");
}

GPtrArray *pm_scan_prefix_exes(const gchar *dirs_csv, const gchar *prefix)
{
    GPtrArray *out = g_ptr_array_new_with_free_func(g_free);
    GHashTable *seen = g_hash_table_new_full(g_str_hash, g_str_equal,
                                             g_free, NULL);
    gchar **dirs = g_strsplit(dirs_csv ? dirs_csv : "", ":", 0), **d;
    GList *names, *l;

    for (d = dirs; *d; d++) {
        GDir *dir;
        const gchar *n;

        g_strstrip(*d);
        if (!**d)
            continue;
        dir = g_dir_open(*d, 0, NULL);
        if (!dir)
            continue;
        while ((n = g_dir_read_name(dir))) {
            gchar *p;

            if (!g_str_has_prefix(n, prefix) || g_hash_table_contains(seen, n))
                continue;
            p = g_build_filename(*d, n, NULL);
            /* directories can carry the executable bit too */
            if (g_file_test(p, G_FILE_TEST_IS_EXECUTABLE) &&
                !g_file_test(p, G_FILE_TEST_IS_DIR))
                g_hash_table_insert(seen, g_strdup(n), GINT_TO_POINTER(1));
            g_free(p);
        }
        g_dir_close(dir);
    }
    g_strfreev(dirs);

    names = g_hash_table_get_keys(seen);
    for (l = names; l; l = l->next)
        g_ptr_array_add(out, g_strdup(l->data));
    g_list_free(names);
    g_ptr_array_sort(out, cmp_str);
    g_hash_table_destroy(seen);
    return out;
}

gchar *pm_effective_io_strategy(const gchar *elevator, const gchar *global_iox,
                                gboolean *no_loader_out)
{
    if (no_loader_out)
        *no_loader_out = FALSE;
    if (!elevator || !*elevator)
        return g_strdup("");
    if (g_strcmp0(elevator, "scx_io") != 0)
        return g_strdup(elevator);
    if (global_iox && *global_iox)
        return g_strdup(global_iox);
    if (no_loader_out)
        *no_loader_out = TRUE;
    return g_strdup("scx_io");
}

gboolean pm_cache_cgroup_valid(const gchar *cgroup)
{
    gboolean ok = FALSE;
    gchar *base;

    if (!cgroup || !g_str_has_prefix(cgroup, "/"))
        return FALSE;
    base = g_path_get_basename(cgroup);
    if (g_strcmp0(base, "/") != 0 && g_strcmp0(base, ".") != 0 &&
        g_strcmp0(base, "..") != 0 && g_str_has_prefix(base, "cache_ext"))
        ok = TRUE;
    g_free(base);
    return ok;
}

gboolean pm_kernel_has_scx_io(const gchar *sys_root)
{
    GPtrArray *devs = pm_enumerate_block_devices(sys_root, "");
    gboolean found = FALSE;
    guint i;

    for (i = 0; !found && i < devs->len; i++) {
        gchar *path = pm_path_sched(sys_root, g_ptr_array_index(devs, i));
        gchar **names = NULL;

        if (pm_read_scheduler_file(path, &names, NULL, NULL)) {
            gint j;
            for (j = 0; names && names[j]; j++)
                if (g_strcmp0(names[j], "scx_io") == 0) {
                    found = TRUE;
                    break;
                }
        }
        g_strfreev(names);
        g_free(path);
    }
    g_ptr_array_free(devs, TRUE);
    return found;
}

/* ---------------- misc ---------------- */

gchar *pm_kernel_release(void)
{
    struct utsname u;

    if (uname(&u) == 0)
        return g_strdup(u.release);
    return g_strdup("unknown");
}
