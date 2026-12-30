// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
/*
 * test-core.c — g_test unit tests for the pure helpers in schedmgr-core.c.
 * Everything runs against temporary
 * fake directories; the real /sys is never touched.  The config/drift
 * test re-parses the shipped ../packaging/schedmgr.conf so a key renamed
 * on one side cannot silently invalidate the other.
 */
#define _GNU_SOURCE
#include <glib.h>
#include <glib/gstdio.h>
#include <string.h>
#include <unistd.h>

#include "schedmgr-core.h"
#include "scene-auto.h"

/* ---------------- scheduler list parsing ---------------- */

static void test_sched_parse_basic(void)
{
    gchar *cur = NULL;
    gchar **names = pm_parse_scheduler_list(
        "none mq-deadline [kyber] bfq scx_io", &cur);
    gchar *empty = NULL;
    gchar **none_names;

    g_assert_cmpuint(g_strv_length(names), ==, 5);
    g_assert_cmpstr(names[0], ==, "none");
    g_assert_cmpstr(names[1], ==, "mq-deadline");
    g_assert_cmpstr(names[2], ==, "kyber");
    g_assert_cmpstr(names[3], ==, "bfq");
    g_assert_cmpstr(names[4], ==, "scx_io");
    g_assert_cmpstr(cur, ==, "kyber");
    g_strfreev(names);
    g_free(cur);

    none_names = pm_parse_scheduler_list("[none] mq-deadline", &empty);
    g_assert_cmpstr(empty, ==, "none");
    g_assert_cmpuint(g_strv_length(none_names), ==, 2);
    g_strfreev(none_names);
    g_free(empty);
}

static void test_sched_parse_edge_cases(void)
{
    gchar *cur = NULL;
    gchar **names;

    /* no brackets -> no current */
    names = pm_parse_scheduler_list("mq-deadline kyber", &cur);
    g_assert_cmpuint(g_strv_length(names), ==, 2);
    g_assert_null(cur);
    g_strfreev(names);
    g_free(cur);
    cur = NULL;

    /* empty / whitespace */
    names = pm_parse_scheduler_list("   \n\t ", &cur);
    g_assert_cmpuint(g_strv_length(names), ==, 0);
    g_assert_null(cur);
    g_strfreev(names);
    g_free(cur);
    cur = NULL;

    names = pm_parse_scheduler_list("", &cur);
    g_assert_cmpuint(g_strv_length(names), ==, 0);
    g_assert_null(cur);
    g_strfreev(names);
    g_free(cur);
    cur = NULL;

    /* NULL input */
    names = pm_parse_scheduler_list(NULL, &cur);
    g_assert_cmpuint(g_strv_length(names), ==, 0);
    g_assert_null(cur);
    g_strfreev(names);
    g_free(cur);
}

static void test_sched_file_roundtrip(void)
{
    gchar *dir = g_dir_make_tmp("schedmgr-test-XXXXXX", NULL);
    gchar *path = g_build_filename(dir, "scheduler", NULL);
    gchar **names = NULL;
    gchar *cur = NULL;

    g_file_set_contents(path, "none mq-deadline [kyber] bfq scx_io\n", -1,
                        NULL);
    g_assert_true(pm_read_scheduler_file(path, &names, &cur, NULL));
    g_assert_cmpstr(cur, ==, "kyber");
    g_assert_cmpuint(g_strv_length(names), ==, 5);
    g_strfreev(names);
    g_free(cur);

    /* reading a missing file must fail cleanly */
    g_assert_false(pm_read_scheduler_file("/nonexistent/zzz", &names, &cur,
                                          NULL));
    g_assert_null(names);
    g_assert_null(cur);

    g_free(path);
    g_rmdir(dir);
    g_free(dir);
}

/* writing a plain tmp file cannot produce bracketed output, so the
 * confirmation must fail — exactly the mismatch path we want covered */
static void test_sched_write_confirm_mismatch(void)
{
    gchar *dir = g_dir_make_tmp("schedmgr-test-XXXXXX", NULL);
    gchar *path = g_build_filename(dir, "scheduler", NULL);
    gchar *confirmed = NULL;
    GError *e = NULL;

    g_file_set_contents(path, "[kyber] bfq\n", -1, NULL);
    g_assert_false(pm_write_scheduler_file(path, "bfq", &confirmed, &e));
    g_assert_nonnull(e);
    /* plain file cannot produce bracketed output -> confirmation fails */
    g_assert_nonnull(strstr(e->message, "no active scheduler reported"));
    g_assert_null(confirmed);
    g_clear_error(&e);

    g_free(path);
    g_rmdir(dir);
    g_free(dir);
}

/* ---------------- device filtering / enumeration ---------------- */

static void test_device_filter(void)
{
    g_assert_true(pm_device_should_skip("zram0", "zram,loop"));
    g_assert_true(pm_device_should_skip("loop3", "zram,loop"));
    g_assert_false(pm_device_should_skip("sda", "zram,loop"));
    g_assert_false(pm_device_should_skip("nvme0n1", "zram,loop"));
    /* empty config disables skipping entirely */
    g_assert_false(pm_device_should_skip("zram0", ""));
    g_assert_false(pm_device_should_skip("zram0", NULL));
    /* whitespace tolerance */
    g_assert_true(pm_device_should_skip("zram9", " zram , loop "));
}

static void make_fake_sysfs(const gchar *root)
{
    struct {
        const gchar *dev;
        gboolean with_sched;
    } devs[] = {
        { "sda",     TRUE },
        { "sdb",     TRUE },
        { "zram0",   TRUE },
        { "loop0",   TRUE },
        { "nvme0n1", TRUE },
        { "dm-0",    TRUE },  /* unsafe name -> skipped by enumeration */
        { "sdc",     FALSE },  /* no queue/scheduler file -> excluded */
    };
    gsize i;

    for (i = 0; i < G_N_ELEMENTS(devs); i++) {
        gchar *d;
        if (devs[i].with_sched) {
            d = g_build_filename(root, "block", devs[i].dev, "queue", NULL);
            g_mkdir_with_parents(d, 0755);
            g_free(d);
            d = g_build_filename(root, "block", devs[i].dev, "queue",
                                 "scheduler", NULL);
            g_file_set_contents(d, "none [mq-deadline] kyber\n", -1, NULL);
            g_free(d);
        } else {
            d = g_build_filename(root, "block", devs[i].dev, NULL);
            g_mkdir_with_parents(d, 0755);
            g_free(d);
        }
    }
}

static void rm_rf_fake_sysfs(const gchar *root)
{
    const gchar *names[] = { "sda", "sdb", "zram0", "loop0", "nvme0n1",
                             "dm-0", "sdc" };
    gsize i;

    for (i = 0; i < G_N_ELEMENTS(names); i++) {
        gchar *p = g_build_filename(root, "block", names[i], "queue",
                                    "scheduler", NULL);
        if (g_file_test(p, G_FILE_TEST_EXISTS))
            g_unlink(p);
        g_free(p);
        p = g_build_filename(root, "block", names[i], "queue", NULL);
        if (g_file_test(p, G_FILE_TEST_EXISTS))
            g_rmdir(p);
        g_free(p);
        p = g_build_filename(root, "block", names[i], NULL);
        if (g_file_test(p, G_FILE_TEST_EXISTS))
            g_rmdir(p);
        g_free(p);
    }
    {
        gchar *p = g_build_filename(root, "block", NULL);
        g_rmdir(p);
        g_free(p);
    }
}

static void test_enumerate_devices(void)
{
    gchar *root = g_dir_make_tmp("schedmgr-test-XXXXXX", NULL);
    GPtrArray *devs;

    make_fake_sysfs(root);

    /* the unsafe name is skipped and warned about exactly once per
     * process; the warning is expected here so it stays non-fatal */
    g_test_expect_message(NULL, G_LOG_LEVEL_WARNING,
                          "schedmgrd: skipping block device with unsafe "
                          "name: dm-0");
    devs = pm_enumerate_block_devices(root, "zram,loop");
    /* sda, sdb, nvme0n1 survive: no zram/loop, dm-0 skipped as an
     * unsafe name, sdc lacks a scheduler file */
    g_assert_cmpuint(devs->len, ==, 3);
    g_assert_cmpstr(g_ptr_array_index(devs, 0), ==, "nvme0n1");
    g_assert_cmpstr(g_ptr_array_index(devs, 1), ==, "sda");
    g_assert_cmpstr(g_ptr_array_index(devs, 2), ==, "sdb");
    g_ptr_array_free(devs, TRUE);

    /* empty skip list keeps zram/loop but still drops dm-0 and sdc */
    devs = pm_enumerate_block_devices(root, "");
    g_assert_cmpuint(devs->len, ==, 5);
    g_ptr_array_free(devs, TRUE);

    /* missing root -> empty, no crash */
    devs = pm_enumerate_block_devices("/nonexistent-root-xyz", "zram,loop");
    g_assert_cmpuint(devs->len, ==, 0);
    g_ptr_array_free(devs, TRUE);

    g_test_assert_expected_messages();
    rm_rf_fake_sysfs(root);
    g_rmdir(root);
    g_free(root);
}

/* ---------------- sysfs path helpers ---------------- */

static void test_sysfs_paths(void)
{
    gchar *p;

    p = pm_path_block("/sys", "sda");
    g_assert_cmpstr(p, ==, "/sys/block/sda");
    g_free(p);

    p = pm_path_sched("/sys", "nvme0n1");
    g_assert_cmpstr(p, ==, "/sys/block/nvme0n1/queue/scheduler");
    g_free(p);

    p = pm_path_model("/sys", "sda");
    g_assert_cmpstr(p, ==, "/sys/block/sda/device/model");
    g_free(p);

    p = pm_path_size("/sys", "sda");
    g_assert_cmpstr(p, ==, "/sys/block/sda/size");
    g_free(p);
}

static void test_device_description(void)
{
    gchar *root = g_dir_make_tmp("schedmgr-test-XXXXXX", NULL);
    gchar *dir, *p, *desc;

    dir = g_build_filename(root, "block", "sda", "device", NULL);
    g_mkdir_with_parents(dir, 0755);
    g_free(dir);
    p = g_build_filename(root, "block", "sda", "size", NULL);
    g_file_set_contents(p, "1000215216", -1, NULL);  /* ~477 GiB */
    g_free(p);
    p = g_build_filename(root, "block", "sda", "device", "model", NULL);
    g_file_set_contents(p, "Fake SSD 9000\n", -1, NULL);
    g_free(p);

    desc = pm_device_description(root, "sda");
    g_assert_nonnull(strstr(desc, "Fake SSD 9000"));
    g_assert_nonnull(strstr(desc, "GiB"));
    g_free(desc);

    /* no model, no size -> falls back to the device name */
    desc = pm_device_description(root, "no-such-dev");
    g_assert_cmpstr(desc, ==, "no-such-dev");
    g_free(desc);

    dir = g_build_filename(root, "block", "sda", "device", NULL);
    g_rmdir(dir);
    g_free(dir);
    p = g_build_filename(root, "block", "sda", NULL);
    g_rmdir(p);
    g_free(p);
    p = g_build_filename(root, "block", NULL);
    g_rmdir(p);
    g_free(p);
    g_rmdir(root);
    g_free(root);
}

/* ---------------- state.ini ---------------- */

static void test_state_roundtrip(void)
{
    gchar *dir = g_dir_make_tmp("schedmgr-test-XXXXXX", NULL);
    PmState st;
    GHashTable *io = g_hash_table_new_full(g_str_hash, g_str_equal,
                                           g_free, g_free);
    gchar *params[] = { "--slice-ms", "20", NULL };
    gchar *cparams[] = { "-w", "/tmp/custom-watch", NULL };
    gchar *path;

    g_hash_table_insert(io, g_strdup("sda"), g_strdup("kyber"));
    g_hash_table_insert(io, g_strdup("nvme0n1"), g_strdup("none"));

    /* [cache] Strategy/Params and [io] Global persist too */
    g_assert_true(pm_state_save(dir, "scx_agent", params, "auto",
                                "cax_mru", cparams, "manual", "iox_wedf", io,
                                "auto", NULL));

    memset(&st, 0, sizeof(st));
    pm_state_load(&st, dir);
    g_assert_true(st.existed);
    g_assert_cmpstr(st.cpu_strategy, ==, "scx_agent");
    g_assert_cmpuint(g_strv_length(st.cpu_params), ==, 2);
    g_assert_cmpstr(st.cpu_params[0], ==, "--slice-ms");
    g_assert_cmpstr(st.cpu_params[1], ==, "20");
    g_assert_cmpstr(st.cache_strategy, ==, "cax_mru");
    g_assert_cmpuint(g_strv_length(st.cache_params), ==, 2);
    g_assert_cmpstr(st.cache_params[0], ==, "-w");
    g_assert_cmpstr(st.cache_params[1], ==, "/tmp/custom-watch");
    g_assert_cmpstr(st.io_global, ==, "iox_wedf");
    g_assert_cmpstr(g_hash_table_lookup(st.io, "sda"), ==, "kyber");
    g_assert_cmpstr(g_hash_table_lookup(st.io, "nvme0n1"), ==, "none");
    /* "Global" is hoisted out of the device table */
    g_assert_null(g_hash_table_lookup(st.io, "Global"));
    pm_state_clear(&st);

    /* stopped state persists Strategy="" without params / global */
    g_assert_true(pm_state_save(dir, "", NULL, NULL, "", NULL, NULL, "", io,
                                NULL, NULL));
    pm_state_load(&st, dir);
    g_assert_true(st.existed);
    g_assert_cmpstr(st.cpu_strategy, ==, "");
    g_assert_null(st.cpu_params);
    g_assert_cmpstr(st.cache_strategy, ==, "");
    g_assert_cmpstr(st.io_global ? st.io_global : "", ==, "");
    pm_state_clear(&st);

    /* missing directory -> empty state */
    pm_state_load(&st, "/nonexistent-state-dir-xyz");
    g_assert_false(st.existed);
    g_assert_null(st.cpu_strategy);
    g_assert_null(st.cpu_params);
    g_assert_null(st.cache_strategy);
    g_assert_null(st.io_global);
    g_assert_null(st.io);
    pm_state_clear(&st);

    g_hash_table_destroy(io);
    path = g_build_filename(dir, "state.ini", NULL);
    g_unlink(path);
    g_free(path);
    g_rmdir(dir);
    g_free(dir);
}

/* graceful shutdown: the daemon writes what is *still
 * running* — cpu + cache + global iox loaders + device table — into
 * state.ini before exiting without killing the healthy children */
static void test_state_shutdown_write(void)
{
    gchar *dir = g_dir_make_tmp("schedmgr-test-XXXXXX", NULL);
    PmState st;
    GHashTable *io = g_hash_table_new_full(g_str_hash, g_str_equal,
                                           g_free, g_free);
    gchar *path;

    /* composition mirroring pm_app_persist_state() at shutdown:
     * cpu=scx_agent, cache=cax_lhd, io Global=iox_fifo,
     * sda follows the global policy, nvme0n1 stays native */
    g_hash_table_insert(io, g_strdup("sda"), g_strdup("iox_fifo"));
    g_hash_table_insert(io, g_strdup("nvme0n1"), g_strdup("mq-deadline"));
    g_assert_true(pm_state_save(dir, "scx_agent", NULL, NULL, "cax_lhd", NULL,
                                NULL, "iox_fifo", io, NULL, NULL));
    pm_state_load(&st, dir);
    g_assert_true(st.existed);
    g_assert_cmpstr(st.cpu_strategy, ==, "scx_agent");
    g_assert_cmpstr(st.cache_strategy, ==, "cax_lhd");
    g_assert_cmpstr(st.io_global, ==, "iox_fifo");
    g_assert_cmpstr(g_hash_table_lookup(st.io, "sda"), ==, "iox_fifo");
    g_assert_cmpstr(g_hash_table_lookup(st.io, "nvme0n1"), ==,
                    "mq-deadline");
    pm_state_clear(&st);

    g_hash_table_destroy(io);
    path = g_build_filename(dir, "state.ini", NULL);
    g_unlink(path);
    g_free(path);
    g_rmdir(dir);
    g_free(dir);
}

/* ---------------- config ---------------- */

static void test_config_defaults(void)
{
    PmConfig cfg;

    pm_config_defaults(&cfg);
    g_assert_cmpstr(cfg.sched_dirs, ==, "/usr/bin");
    g_assert_cmpstr(cfg.state_dir, ==, "/var/lib/kleinia/schedmgr");
    g_assert_cmpint(cfg.io_poll_sec, ==, 5);
    g_assert_cmpstr(cfg.io_skip, ==, "zram,loop");
    g_assert_cmpstr(cfg.cpu_default, ==, "none");
    g_assert_cmpstr(cfg.cache_default, ==, "");
    g_assert_cmpstr(cfg.io_default, ==, "");
    g_assert_cmpstr(cfg.iox_dirs, ==,
                    "/usr/bin:/usr/local/bin:/var/usrlocal/bin");
    g_assert_cmpstr(cfg.cax_dirs, ==,
                    "/usr/bin:/usr/local/bin:/var/usrlocal/bin");
    g_assert_cmpstr(cfg.cache_watch_dir, ==, "/var/tmp");
    g_assert_cmpstr(cfg.cache_cgroup, ==, "/sys/fs/cgroup/cache_ext_schedmgr");
    pm_config_free(&cfg);
}

static void test_config_load(void)
{
    gchar *dir = g_dir_make_tmp("schedmgr-test-XXXXXX", NULL);
    gchar *path = g_build_filename(dir, "schedmgr.conf", NULL);
    PmConfig cfg;
    const gchar *conf =
        "[Cpu]\n"
        "SchedDirs=/opt/scx:/usr/bin\n"
        "DefaultStrategy=scx_simple\n"
        "\n"
        "[Cache]\n"
        "CaxDirs=/opt/cax:/usr/bin\n"
        "WatchDir=/tmp/watch\n"
        "Cgroup=/sys/fs/cgroup/cache_ext_test\n"
        "\n"
        "[Io]\n"
        "PollIntervalSec=9\n"
        "SkipPrefixes=zd\n"
        "DefaultStrategy=bfq\n"
        "IoxDirs=/opt/iox:/usr/bin\n"
        "\n"
        "[Io.DeviceDefaults]\n"
        "sda=kyber\n";

    g_file_set_contents(path, conf, -1, NULL);
    /* pm_config_load applies the defaults itself before reading */
    g_assert_true(pm_config_load(&cfg, path, NULL));
    g_assert_cmpstr(cfg.sched_dirs, ==, "/opt/scx:/usr/bin");
    g_assert_cmpstr(cfg.cpu_default, ==, "scx_simple");
    g_assert_cmpstr(cfg.cax_dirs, ==, "/opt/cax:/usr/bin");
    g_assert_cmpstr(cfg.cache_watch_dir, ==, "/tmp/watch");
    g_assert_cmpstr(cfg.cache_cgroup, ==, "/sys/fs/cgroup/cache_ext_test");
    g_assert_cmpint(cfg.io_poll_sec, ==, 9);
    g_assert_cmpstr(cfg.io_skip, ==, "zd");
    g_assert_cmpstr(cfg.io_default, ==, "bfq");
    g_assert_cmpstr(cfg.iox_dirs, ==, "/opt/iox:/usr/bin");
    g_assert_cmpstr(g_hash_table_lookup(cfg.io_dev_defaults, "sda"), ==,
                    "kyber");
    pm_config_free(&cfg);

    /* missing file keeps defaults */
    g_assert_true(pm_config_load(&cfg, "/nonexistent/schedmgr.conf", NULL));
    g_assert_cmpstr(cfg.sched_dirs, ==, "/usr/bin");
    g_assert_cmpint(cfg.io_poll_sec, ==, 5);
    g_assert_cmpstr(cfg.iox_dirs, ==,
                    "/usr/bin:/usr/local/bin:/var/usrlocal/bin");
    pm_config_free(&cfg);

    g_unlink(path);
    g_free(path);
    g_rmdir(dir);
    g_free(dir);
}

/* locate the shipped packaging/schedmgr.conf relative to the test binary
 * (make check runs in daemon/); a hard failure keeps drift protection
 * enforced no matter where the binary is invoked from */
static gchar *find_shipped_conf(void)
{
    static const gchar *const cands[] = {
        "../packaging/schedmgr.conf",
        "./packaging/schedmgr.conf",
        NULL,
    };
    gint i;

    for (i = 0; cands[i]; i++) {
        if (g_file_test(cands[i], G_FILE_TEST_EXISTS))
            return g_strdup(cands[i]);
    }
    return NULL;
}

/* config drift: the shipped schedmgr.conf must parse cleanly, contain
 * only keys the parser knows, and carry *valid* values — a key renamed
 * on one side must fail here instead of silently disabling a feature */
static void test_config_drift(void)
{
    static const gchar *const known_cpu[] = { "SchedDirs",
                                              "DefaultStrategy", NULL };
    static const gchar *const known_cache[] = { "CaxDirs",
                                                "WatchDir", "Cgroup",
                                                "DefaultStrategy", NULL };
    static const gchar *const known_io[] = { "DefaultStrategy",
                                             "SkipPrefixes",
                                             "PollIntervalSec", "IoxDirs",
                                             NULL };
    static const gchar *const known_auto[] = { "Enable", "CooldownSec",
                                               "Table", "Override", NULL };
    gchar *conf = find_shipped_conf();
    GKeyFile *kf;
    gchar **keys = NULL;
    gsize len = 0, i, j;
    PmConfig cfg;

    if (!conf)
        g_error("cannot locate packaging/schedmgr.conf (run via make check)");

    kf = g_key_file_new();
    g_assert_true(g_key_file_load_from_file(kf, conf, G_KEY_FILE_NONE, NULL));

    /* every shipped key must be recognized by the parser */
    keys = g_key_file_get_keys(kf, "Cpu", &len, NULL);
    for (i = 0; keys && i < len; i++) {
        gboolean ok = FALSE;
        for (j = 0; known_cpu[j]; j++)
            if (g_strcmp0(keys[i], known_cpu[j]) == 0)
                ok = TRUE;
        if (!ok)
            g_error("unknown [Cpu] key in packaging/schedmgr.conf: %s",
                    keys[i]);
    }
    g_strfreev(keys);

    keys = g_key_file_get_keys(kf, "Cache", &len, NULL);
    for (i = 0; keys && i < len; i++) {
        gboolean ok = FALSE;
        for (j = 0; known_cache[j]; j++)
            if (g_strcmp0(keys[i], known_cache[j]) == 0)
                ok = TRUE;
        if (!ok)
            g_error("unknown [Cache] key in packaging/schedmgr.conf: %s",
                    keys[i]);
    }
    g_strfreev(keys);

    keys = g_key_file_get_keys(kf, "Io", &len, NULL);
    for (i = 0; keys && i < len; i++) {
        gboolean ok = FALSE;
        for (j = 0; known_io[j]; j++)
            if (g_strcmp0(keys[i], known_io[j]) == 0)
                ok = TRUE;
        if (!ok)
            g_error("unknown [Io] key in packaging/schedmgr.conf: %s",
                    keys[i]);
    }
    g_strfreev(keys);

    /* device defaults: keys must be valid device names (may be absent) */
    keys = g_key_file_get_keys(kf, "Io.DeviceDefaults", &len, NULL);
    for (i = 0; keys && i < len; i++) {
        if (!pm_dev_name_valid(keys[i]))
            g_error("invalid device name in [Io.DeviceDefaults]: %s",
                    keys[i]);
    }
    g_strfreev(keys);

    keys = g_key_file_get_keys(kf, "Auto", &len, NULL);
    for (i = 0; keys && i < len; i++) {
        gboolean ok = FALSE;
        for (j = 0; known_auto[j]; j++)
            if (g_strcmp0(keys[i], known_auto[j]) == 0)
                ok = TRUE;
        if (!ok)
            g_error("unknown [Auto] key in packaging/schedmgr.conf: %s",
                    keys[i]);
    }
    g_strfreev(keys);

    /* values must be valid */
    {
        gint poll = g_key_file_get_integer(kf, "Io", "PollIntervalSec", NULL);

        g_assert_cmpint(poll, >, 0);
    }
    {
        const gchar *dirkeys[] = { "Cpu::SchedDirs", "Io::IoxDirs",
                                   "Cache::CaxDirs", NULL };

        for (i = 0; dirkeys[i]; i++) {
            gchar *grp = g_strdup(dirkeys[i]);
            gchar *sep = strstr(grp, "::");
            gchar *val, **toks, **t;
            gboolean ok = TRUE;

            g_assert_nonnull(sep);
            *sep = '\0';
            val = g_key_file_get_string(kf, grp, sep + 2, NULL);
            g_assert_nonnull(val);
            toks = g_strsplit(val, ":", 0);
            for (t = toks; *t; t++) {
                g_strstrip(*t);
                if (**t && !g_str_has_prefix(*t, "/"))
                    ok = FALSE;
            }
            g_strfreev(toks);
            g_free(val);
            g_free(grp);
            g_assert_true(ok);
        }
    }
    {
        gchar *wd = g_key_file_get_string(kf, "Cache", "WatchDir", NULL);

        g_assert_nonnull(wd);
        g_assert_true(*wd == '\0' || g_str_has_prefix(wd, "/"));
        g_free(wd);
    }
    {
        gchar *cg = g_key_file_get_string(kf, "Cache", "Cgroup", NULL);

        g_assert_nonnull(cg);
        g_assert_true(pm_cache_cgroup_valid(cg));
        g_free(cg);
    }

    /* and the parser must accept everything the file ships */
    g_assert_true(pm_config_load(&cfg, conf, NULL));
    g_assert_cmpstr(cfg.cpu_default, ==, "none");
    g_assert_cmpstr(cfg.iox_dirs, ==,
                    "/usr/bin:/usr/local/bin:/var/usrlocal/bin");
    g_assert_cmpstr(cfg.cax_dirs, ==,
                    "/usr/bin:/usr/local/bin:/var/usrlocal/bin");
    g_assert_cmpstr(cfg.cache_watch_dir, ==, "/var/tmp");
    g_assert_cmpstr(cfg.cache_cgroup, ==,
                    "/sys/fs/cgroup/cache_ext_schedmgr");
    /* the shipped [Auto] block: the switch is off by default and the paths
     * are the packaged ones */
    g_assert_false(cfg.auto_enabled);
    g_assert_cmpint(cfg.auto_cooldown_sec, ==, 60);
    g_assert_cmpstr(cfg.auto_table, ==, PM_SCENE_TABLE_PATH);
    g_assert_cmpstr(cfg.auto_override, ==,
                    "/etc/kleinia/schedmgr/scene-policies.ini");
    pm_config_free(&cfg);

    g_key_file_free(kf);
    g_free(conf);
}

/* ---------------- domain helpers ---------------- */

/* iox/cax discovery: dedup across dirs, sorted, executable-only */
static void test_scan_prefix_exes(void)
{
    gchar *d1 = g_dir_make_tmp("schedmgr-scan1-XXXXXX", NULL);
    gchar *d2 = g_dir_make_tmp("schedmgr-scan2-XXXXXX", NULL);
    gchar *p, *csv;
    GPtrArray *arr;

    /* d1: iox_b (exec), iox_a (exec), iox_c (non-exec), scx_x (wrong prefix) */
    p = g_build_filename(d1, "iox_b", NULL);
    g_file_set_contents(p, "#!/bin/sh\n", -1, NULL);
    g_chmod(p, 0755);
    g_free(p);
    p = g_build_filename(d1, "iox_a", NULL);
    g_file_set_contents(p, "#!/bin/sh\n", -1, NULL);
    g_chmod(p, 0755);
    g_free(p);
    p = g_build_filename(d1, "iox_c", NULL);
    g_file_set_contents(p, "#!/bin/sh\n", -1, NULL);
    g_chmod(p, 0644);
    g_free(p);
    p = g_build_filename(d1, "scx_x", NULL);
    g_file_set_contents(p, "#!/bin/sh\n", -1, NULL);
    g_chmod(p, 0755);
    g_free(p);
    /* d2: iox_a again (dedup), cax_mru */
    p = g_build_filename(d2, "iox_a", NULL);
    g_file_set_contents(p, "#!/bin/sh\n", -1, NULL);
    g_chmod(p, 0755);
    g_free(p);
    p = g_build_filename(d2, "cax_mru", NULL);
    g_file_set_contents(p, "#!/bin/sh\n", -1, NULL);
    g_chmod(p, 0755);
    g_free(p);

    csv = g_strdup_printf("%s:%s", d1, d2);
    arr = pm_scan_prefix_exes(csv, "iox_");
    g_assert_cmpuint(arr->len, ==, 2);
    g_assert_cmpstr(g_ptr_array_index(arr, 0), ==, "iox_a");  /* sorted */
    g_assert_cmpstr(g_ptr_array_index(arr, 1), ==, "iox_b");  /* dedup'd */
    g_ptr_array_free(arr, TRUE);

    arr = pm_scan_prefix_exes(csv, "cax_");
    g_assert_cmpuint(arr->len, ==, 1);
    g_assert_cmpstr(g_ptr_array_index(arr, 0), ==, "cax_mru");
    g_ptr_array_free(arr, TRUE);
    g_free(csv);

    /* missing dirs -> empty, no crash */
    arr = pm_scan_prefix_exes("/nonexistent-dir-xyz", "iox_");
    g_assert_cmpuint(arr->len, ==, 0);
    g_ptr_array_free(arr, TRUE);

    p = g_build_filename(d1, "iox_a", NULL);
    g_unlink(p);
    g_free(p);
    p = g_build_filename(d1, "iox_b", NULL);
    g_unlink(p);
    g_free(p);
    p = g_build_filename(d1, "iox_c", NULL);
    g_unlink(p);
    g_free(p);
    p = g_build_filename(d1, "scx_x", NULL);
    g_unlink(p);
    g_free(p);
    p = g_build_filename(d2, "iox_a", NULL);
    g_unlink(p);
    g_free(p);
    p = g_build_filename(d2, "cax_mru", NULL);
    g_unlink(p);
    g_free(p);
    g_rmdir(d1);
    g_rmdir(d2);
    g_free(d1);
    g_free(d2);
}

/* effective per-device strategy, incl. the
 * "elevator = scx_io but no iox loader runs" branch */
static void test_effective_io_strategy(void)
{
    gboolean no_loader = TRUE;
    gchar *s;

    s = pm_effective_io_strategy("kyber", "iox_fifo", &no_loader);
    g_assert_cmpstr(s, ==, "kyber");
    g_assert_false(no_loader);
    g_free(s);

    s = pm_effective_io_strategy("scx_io", "iox_fifo", &no_loader);
    g_assert_cmpstr(s, ==, "iox_fifo");
    g_assert_false(no_loader);
    g_free(s);

    /* no-loader branch: show the literal elevator + hint flag */
    s = pm_effective_io_strategy("scx_io", "", &no_loader);
    g_assert_cmpstr(s, ==, "scx_io");
    g_assert_true(no_loader);
    g_free(s);

    s = pm_effective_io_strategy("scx_io", NULL, &no_loader);
    g_assert_cmpstr(s, ==, "scx_io");
    g_assert_true(no_loader);
    g_free(s);

    s = pm_effective_io_strategy("", "iox_fifo", &no_loader);
    g_assert_cmpstr(s, ==, "");
    g_free(s);

    s = pm_effective_io_strategy(NULL, "iox_fifo", NULL);
    g_assert_cmpstr(s, ==, "");
    g_free(s);
}

/* the kernel requires the cache cgroup name to start with "cache_ext" */
static void test_cache_cgroup_valid(void)
{
    g_assert_true(pm_cache_cgroup_valid("/sys/fs/cgroup/cache_ext_schedmgr"));
    g_assert_true(pm_cache_cgroup_valid("/sys/fs/cgroup/cache_ext"));
    g_assert_false(pm_cache_cgroup_valid("/sys/fs/cgroup/schedmgr"));
    g_assert_false(pm_cache_cgroup_valid("cache_ext_schedmgr")); /* relative */
    g_assert_false(pm_cache_cgroup_valid(""));
    g_assert_false(pm_cache_cgroup_valid(NULL));
    g_assert_false(pm_cache_cgroup_valid("/"));
}

/* kernel capability probe: any device's scheduler list containing
 * scx_io makes the global IO domain available */
static void test_kernel_has_scx_io(void)
{
    gchar *root = g_dir_make_tmp("schedmgr-cap-XXXXXX", NULL);
    gchar *p;

    /* sda without scx_io */
    p = g_build_filename(root, "block", "sda", "queue", NULL);
    g_mkdir_with_parents(p, 0755);
    g_free(p);
    p = g_build_filename(root, "block", "sda", "queue", "scheduler", NULL);
    g_file_set_contents(p, "none [mq-deadline] kyber\n", -1, NULL);
    g_free(p);
    g_assert_false(pm_kernel_has_scx_io(root));

    /* sdb gains scx_io -> capability detected */
    p = g_build_filename(root, "block", "sdb", "queue", NULL);
    g_mkdir_with_parents(p, 0755);
    g_free(p);
    p = g_build_filename(root, "block", "sdb", "queue", "scheduler", NULL);
    g_file_set_contents(p, "none mq-deadline [scx_io]\n", -1, NULL);
    g_free(p);
    g_assert_true(pm_kernel_has_scx_io(root));

    g_assert_false(pm_kernel_has_scx_io("/nonexistent-cap-root"));

    p = g_build_filename(root, "block", "sdb", "queue", "scheduler", NULL);
    g_unlink(p);
    g_free(p);
    p = g_build_filename(root, "block", "sdb", "queue", NULL);
    g_rmdir(p);
    g_free(p);
    p = g_build_filename(root, "block", "sdb", NULL);
    g_rmdir(p);
    g_free(p);
    {
        gchar *q = g_build_filename(root, "block", "sda", "queue",
                                    "scheduler", NULL);
        g_unlink(q);
        g_free(q);
        q = g_build_filename(root, "block", "sda", "queue", NULL);
        g_rmdir(q);
        g_free(q);
        q = g_build_filename(root, "block", "sda", NULL);
        g_rmdir(q);
        g_free(q);
    }
    p = g_build_filename(root, "block", NULL);
    g_rmdir(p);
    g_free(p);
    g_rmdir(root);
    g_free(root);
}

/* ---------------- strategy catalog ---------------- */

/* the catalog sits next to the test binary: `make -C daemon check` runs
 * ./test-core with daemon/ as the working directory */
static gchar *catalog_path(void)
{
    gchar *p = g_build_filename(g_get_current_dir(), "strategies.ini", NULL);

    g_assert_true(g_file_test(p, G_FILE_TEST_IS_REGULAR));
    return p;
}

static void test_catalog_load(void)
{
    gchar *path = catalog_path();
    GError *e = NULL;
    PmCatalog *c = pm_catalog_load(path, &e);
    const PmStrategyInfo *i;

    g_assert_no_error(e);
    g_assert_nonnull(c);
    /* every strategy the daemon can list is registered once per section */
    g_assert_cmpuint(c->sections[PM_SECTION_CPU]->len, ==, 25);
    g_assert_cmpuint(c->sections[PM_SECTION_CACHE]->len, ==, 8);
    g_assert_cmpuint(c->sections[PM_SECTION_IO]->len, ==, 10);
    g_assert_cmpuint(c->sections[PM_SECTION_DEVICE]->len, ==, 5);

    /* entries are kept in file order */
    i = g_ptr_array_index(c->sections[PM_SECTION_CPU], 0);
    g_assert_cmpstr(i->id, ==, "scx_agent");
    i = g_ptr_array_index(c->sections[PM_SECTION_CPU], 24);
    g_assert_cmpstr(i->id, ==, "scx_tiny");
    i = g_ptr_array_index(c->sections[PM_SECTION_CACHE], 0);
    g_assert_cmpstr(i->id, ==, "cax_s3fifo");
    i = g_ptr_array_index(c->sections[PM_SECTION_IO], 0);
    g_assert_cmpstr(i->id, ==, "iox_wedf");
    i = g_ptr_array_index(c->sections[PM_SECTION_DEVICE], 0);
    g_assert_cmpstr(i->id, ==, "none");

    /* full metadata of a prototype entry */
    i = pm_catalog_find(c, PM_SECTION_CPU, "scx_agent");
    g_assert_nonnull(i);
    g_assert_cmpstr(i->name, ==, "System agents first");
    g_assert_cmpstr(i->description, ==,
                    "System agents get more CPU; app agents and ordinary "
                    "programs compete fairly.");
    g_assert_cmpstr(i->suited_for, ==, "Agents");
    g_assert_cmpstr(i->group, ==, "Desktop");

    /* strategies the prototype does not describe keep a description but
     * no name, use case or group */
    i = pm_catalog_find(c, PM_SECTION_CPU, "scx_layered");
    g_assert_nonnull(i);
    g_assert_cmpstr(i->name, ==, "");
    g_assert_cmpstr(i->group, ==, "");
    g_assert_nonnull(strstr(i->description, "layered"));

    /* "none" is a separate entry per section and means something else */
    g_assert_cmpstr(pm_catalog_find(c, PM_SECTION_CPU, "none")->name, ==,
                    "System default");
    g_assert_cmpstr(pm_catalog_find(c, PM_SECTION_IO, "none")->name, ==,
                    "Each disk on its own");
    g_assert_cmpstr(pm_catalog_find(c, PM_SECTION_DEVICE, "none")->description,
                    ==, "no scheduler");
    g_assert_cmpstr(pm_catalog_find(c, PM_SECTION_DEVICE, "none")->name, ==,
                    "No sorting");

    /* group descriptions are keyed by the group msgid */
    g_assert_nonnull(strstr(pm_catalog_group_description(c, "Experimental"),
                            "hotplug"));
    g_assert_nonnull(pm_catalog_group_description(c, "Test policies"));
    g_assert_nonnull(pm_catalog_group_description(c, "Kernel-named policies"));
    g_assert_null(pm_catalog_group_description(c, "Desktop"));
    g_assert_null(pm_catalog_group_description(c, ""));

    g_assert_null(pm_catalog_find(c, PM_SECTION_CPU, "scx_nosuchthing"));
    g_assert_null(pm_catalog_find(c, PM_SECTION_DEVICE, "scx_agent"));
    pm_catalog_free(c);
    g_free(path);
}

/* the strategy list of one object: registered strategies in catalog order,
 * unregistered ones behind them with empty metadata */
static void test_catalog_strategies(void)
{
    gchar *path = catalog_path();
    PmCatalog *c = pm_catalog_load(path, NULL);
    const gchar *ids[] = { "zz_unlisted", "scx_layered", "scx_agent", NULL };
    GPtrArray *l = pm_catalog_strategies(c, PM_SECTION_CPU, ids);
    PmStrategy *s;

    g_assert_cmpuint(l->len, ==, 3);
    s = g_ptr_array_index(l, 0);
    g_assert_cmpstr(s->name, ==, "scx_agent");
    g_assert_cmpstr(s->display_name, ==, "System agents first");
    g_assert_cmpstr(s->group, ==, "Desktop");
    g_assert_cmpstr(s->suited_for, ==, "Agents");
    s = g_ptr_array_index(l, 1);
    g_assert_cmpstr(s->name, ==, "scx_layered");
    g_assert_cmpstr(s->display_name, ==, "");
    s = g_ptr_array_index(l, 2);
    g_assert_cmpstr(s->name, ==, "zz_unlisted");
    g_assert_cmpstr(s->description, ==, "");
    g_assert_cmpstr(s->group, ==, "");
    g_ptr_array_free(l, TRUE);

    /* a catalog entry the object does not offer is not listed */
    {
        const gchar *one[] = { "none", NULL };

        l = pm_catalog_strategies(c, PM_SECTION_CPU, one);
        g_assert_cmpuint(l->len, ==, 1);
        g_assert_cmpstr(((PmStrategy *)g_ptr_array_index(l, 0))->name, ==,
                        "none");
        g_ptr_array_free(l, TRUE);
    }
    pm_catalog_free(c);
    g_free(path);
}

static void test_catalog_groups(void)
{
    gchar *path = catalog_path();
    PmCatalog *c = pm_catalog_load(path, NULL);
    const gchar *ids[] = { "zz_unlisted", "scx_agent", "scx_mlfq",
                           "scx_layered", NULL };
    GPtrArray *l = pm_catalog_strategies(c, PM_SECTION_CPU, ids);
    GPtrArray *g = pm_strategy_groups(c, l);
    PmStrategyGroup *e;

    /* one entry per group in order of first appearance: catalog order
     * first, then the unregistered strategy's "" group */
    g_assert_cmpuint(g->len, ==, 3);
    e = g_ptr_array_index(g, 0);
    g_assert_cmpstr(e->group, ==, "Desktop");
    g_assert_cmpstr(e->description, ==, "");
    e = g_ptr_array_index(g, 1);
    g_assert_cmpstr(e->group, ==, "Experimental");
    g_assert_nonnull(strstr(e->description, "hotplug"));
    e = g_ptr_array_index(g, 2);
    g_assert_cmpstr(e->group, ==, "");
    g_assert_cmpstr(e->description, ==, "");

    /* the same group listed twice appears once */
    g_ptr_array_free(l, TRUE);
    {
        const gchar *two[] = { "scx_agent", "scx_bpfland", NULL };

        l = pm_catalog_strategies(c, PM_SECTION_CPU, two);
        g_ptr_array_free(g, TRUE);
        g = pm_strategy_groups(c, l);
        g_assert_cmpuint(g->len, ==, 1);
        g_assert_cmpstr(((PmStrategyGroup *)g_ptr_array_index(g, 0))->group,
                        ==, "Desktop");
        g_ptr_array_free(l, TRUE);
    }

    /* no strategies, no groups */
    g_ptr_array_free(g, TRUE);
    {
        const gchar *none_ids[] = { NULL };

        l = pm_catalog_strategies(c, PM_SECTION_CPU, none_ids);
        g = pm_strategy_groups(c, l);
        g_assert_cmpuint(g->len, ==, 0);
        g_ptr_array_free(l, TRUE);
    }
    g_ptr_array_free(g, TRUE);
    pm_catalog_free(c);
    g_free(path);
}

static void test_catalog_load_errors(void)
{
    GError *e = NULL;
    gchar *dir = g_dir_make_tmp("schedmgr-catalog-XXXXXX", NULL);
    gchar *p = g_build_filename(dir, "broken.ini", NULL);
    PmCatalog *c;

    /* a missing catalog is an error naming the path */
    c = pm_catalog_load("/nonexistent-strategies.ini", &e);
    g_assert_null(c);
    g_assert_nonnull(e);
    g_assert_nonnull(strstr(e->message, "/nonexistent-strategies.ini"));
    g_clear_error(&e);

    /* unknown section */
    g_file_set_contents(p, "[Gpu.foo]\nName=x\n", -1, NULL);
    c = pm_catalog_load(p, &e);
    g_assert_null(c);
    g_assert_nonnull(strstr(e->message, "Gpu.foo"));
    g_clear_error(&e);

    /* group without a strategy id */
    g_file_set_contents(p, "[Cpu]\nName=x\n", -1, NULL);
    c = pm_catalog_load(p, &e);
    g_assert_null(c);
    g_assert_nonnull(strstr(e->message, "Cpu"));
    g_clear_error(&e);

    /* a GroupDescription without a Group */
    g_file_set_contents(p, "[Cpu.a]\nGroupDescription=x\n", -1, NULL);
    c = pm_catalog_load(p, &e);
    g_assert_null(c);
    g_assert_nonnull(strstr(e->message, "GroupDescription"));
    g_clear_error(&e);

    /* a well-formed fragment loads even though it holds a single entry */
    g_file_set_contents(p, "[Cpu.a]\nName=x\n", -1, NULL);
    c = pm_catalog_load(p, &e);
    g_assert_no_error(e);
    g_assert_nonnull(c);
    g_assert_cmpuint(c->sections[PM_SECTION_CPU]->len, ==, 1);
    g_assert_cmpstr(pm_catalog_find(c, PM_SECTION_CPU, "a")->name, ==, "x");
    pm_catalog_free(c);

    g_unlink(p);
    g_free(p);
    g_rmdir(dir);
    g_free(dir);
}

/* device lists mix native elevators (Device section) with the global
 * iox_* policies, whose metadata comes from the Io section */
static void test_catalog_device_fallback(void)
{
    gchar *path = catalog_path();
    PmCatalog *c = pm_catalog_load(path, NULL);
    const gchar *ids[] = { "iox_fifo", "zz_unknown", "kyber", NULL };
    GPtrArray *l = pm_catalog_strategies2(c, PM_SECTION_DEVICE, PM_SECTION_IO,
                                          ids);
    PmStrategy *s;

    g_assert_cmpuint(l->len, ==, 3);
    s = g_ptr_array_index(l, 0);
    g_assert_cmpstr(s->name, ==, "kyber");
    g_assert_cmpstr(s->description, ==, "Kyber I/O scheduler");
    s = g_ptr_array_index(l, 1);
    g_assert_cmpstr(s->name, ==, "iox_fifo");
    g_assert_cmpstr(s->display_name, ==, "First come, first served");
    g_assert_cmpstr(s->group, ==, "Kleinia policies");
    s = g_ptr_array_index(l, 2);
    g_assert_cmpstr(s->name, ==, "zz_unknown");
    g_assert_cmpstr(s->display_name, ==, "");
    g_ptr_array_free(l, TRUE);
    pm_catalog_free(c);
    g_free(path);
}

/* ---------------- domain table / change history ---------------- */

static void test_domains(void)
{
    gsize n = 0, i;
    const PmDomainInfo *d = pm_domains(&n);

    g_assert_cmpuint(n, ==, 3);
    g_assert_cmpstr(d[0].path, ==, PM_ROOT_PATH "/Cpu");
    g_assert_cmpstr(d[0].kind, ==, "cpu");
    g_assert_cmpstr(d[0].title, ==, "CPU");
    g_assert_cmpstr(d[1].path, ==, PM_ROOT_PATH "/Cache");
    g_assert_cmpstr(d[1].kind, ==, "cache");
    g_assert_cmpstr(d[1].title, ==, "Page Cache");
    g_assert_cmpstr(d[2].path, ==, PM_ROOT_PATH "/Io");
    g_assert_cmpstr(d[2].kind, ==, "io");
    g_assert_cmpstr(d[2].title, ==, "Disk");
    for (i = 0; i < n; i++)
        g_assert_cmpstr(d[i].path, !=, PM_ROOT_PATH);
}

/* PreviousStrategy/LastChangedAt only move on a confirmed change; a
 * failed apply, a failed switch rolled back to the running strategy, and
 * an internal state update all leave them untouched */
static void test_change_history(void)
{
    PmObj o = { 0 };

    /* a freshly started object runs nothing and has no history */
    o.current = g_strdup("");
    g_assert_cmpint(o.last_changed, ==, 0);

    /* first apply out of the stopped state: nothing was in effect */
    g_assert_true(pm_obj_note_change(&o, TRUE, 1000));
    g_assert_cmpstr(o.previous, ==, "");
    g_assert_cmpint(o.last_changed, ==, 1000);
    g_free(o.current);
    o.current = g_strdup("scx_agent");

    /* apply: previous becomes the strategy that ran before the change */
    g_assert_true(pm_obj_note_change(&o, TRUE, 2000));
    g_assert_cmpstr(o.previous, ==, "scx_agent");
    g_assert_cmpint(o.last_changed, ==, 2000);
    g_free(o.current);
    o.current = g_strdup("scx_bpfland");

    /* failed apply (no rollback): nothing moves */
    g_assert_false(pm_obj_note_change(&o, FALSE, 3000));
    g_assert_cmpstr(o.previous, ==, "scx_agent");
    g_assert_cmpint(o.last_changed, ==, 2000);

    /* failed apply rolled back: the backend restored scx_agent via
     * pm_obj_set_current() before reporting the failure, which is not a
     * change either */
    g_free(o.current);
    o.current = g_strdup("scx_agent");
    g_assert_false(pm_obj_note_change(&o, FALSE, 4000));
    g_assert_cmpstr(o.previous, ==, "scx_agent");
    g_assert_cmpint(o.last_changed, ==, 2000);

    /* stop: a confirmed stop changes the object from scx_agent to "" */
    g_assert_true(pm_obj_note_change(&o, TRUE, 5000));
    g_assert_cmpstr(o.previous, ==, "scx_agent");
    g_assert_cmpint(o.last_changed, ==, 5000);
    g_free(o.current);
    o.current = g_strdup("");

    /* restart from the stopped state: "" was in effect before the call */
    g_assert_true(pm_obj_note_change(&o, TRUE, 6000));
    g_assert_cmpstr(o.previous, ==, "");
    g_assert_cmpint(o.last_changed, ==, 6000);

    g_free(o.current);
    g_free(o.previous);
}

/* BlockDevice1 metadata: Model is the trimmed sysfs string, SizeBytes the
 * capacity derived from the 512-byte sector count */
static void test_device_identity(void)
{
    gchar *root = g_dir_make_tmp("schedmgr-ident-XXXXXX", NULL);
    gchar *dir, *p, *model = NULL;
    guint64 size = 1;

    dir = g_build_filename(root, "block", "sda", "device", NULL);
    g_mkdir_with_parents(dir, 0755);
    g_free(dir);
    p = g_build_filename(root, "block", "sda", "size", NULL);
    g_file_set_contents(p, "1000215216\n", -1, NULL);
    g_free(p);
    p = g_build_filename(root, "block", "sda", "device", "model", NULL);
    g_file_set_contents(p, "  Fake SSD 9000 \n", -1, NULL);
    g_free(p);

    pm_device_identity(root, "sda", &model, &size);
    g_assert_cmpstr(model, ==, "Fake SSD 9000");
    g_assert_cmpuint(size, ==, 1000215216ULL * 512);
    g_free(model);

    /* a device with neither model nor size reports "" / 0 */
    pm_device_identity(root, "no-such-dev", &model, &size);
    g_assert_cmpstr(model, ==, "");
    g_assert_cmpuint(size, ==, 0);
    g_free(model);

    dir = g_build_filename(root, "block", "sda", "device", NULL);
    g_unlink(g_build_filename(dir, "model", NULL));
    g_rmdir(dir);
    g_free(dir);
    p = g_build_filename(root, "block", "sda", "size", NULL);
    g_unlink(p);
    g_free(p);
    p = g_build_filename(root, "block", "sda", NULL);
    g_rmdir(p);
    g_free(p);
    p = g_build_filename(root, "block", NULL);
    g_rmdir(p);
    g_free(p);
    g_rmdir(root);
    g_free(root);
}

static void test_dev_name_valid(void)
{
    g_assert_true(pm_dev_name_valid("sda"));
    g_assert_true(pm_dev_name_valid("nvme0n1"));
    g_assert_true(pm_dev_name_valid("mmcblk1_2"));
    /* hyphens are rejected: device names become unescaped object-path
     * segments, and dm-N devices only offer the "none" scheduler */
    g_assert_false(pm_dev_name_valid("mmcblk-1_2"));
    g_assert_false(pm_dev_name_valid(""));
    g_assert_false(pm_dev_name_valid("sd/a"));
    g_assert_false(pm_dev_name_valid("sd a"));
    g_assert_false(pm_dev_name_valid("sda:b"));
    g_assert_false(pm_dev_name_valid(NULL));
    /* the name must stay within 63 characters */
    g_assert_true(pm_dev_name_valid("ab_012345678901234567890123456789012345678901234567890123456789"));
    g_assert_false(pm_dev_name_valid("ab_0123456789012345678901234567890123456789012345678901234567890"));
}

/* ApplyStrategy("none") is accepted on the three loader domains only;
 * device objects list "none" themselves and need no special case */
static void test_none_apply_domains(void)
{
    g_assert_true(pm_apply_none_is_accepted(PM_KIND_CPU));
    g_assert_true(pm_apply_none_is_accepted(PM_KIND_CACHE));
    g_assert_true(pm_apply_none_is_accepted(PM_KIND_IO));
    g_assert_false(pm_apply_none_is_accepted(PM_KIND_DEVICE));
    g_assert_false(pm_apply_none_is_accepted(PM_KIND_ROOT));
}

/* the "unknown" rejection applies to unload-type requests on the CPU
 * domain only; Cache and global Io have no externally-started state */
static void test_unknown_rejection(void)
{
    g_assert_true(pm_unload_rejected_unknown(PM_KIND_CPU, "unknown"));
    g_assert_false(pm_unload_rejected_unknown(PM_KIND_CPU, "scx_simple"));
    g_assert_false(pm_unload_rejected_unknown(PM_KIND_CPU, ""));
    g_assert_false(pm_unload_rejected_unknown(PM_KIND_CPU, NULL));
    g_assert_false(pm_unload_rejected_unknown(PM_KIND_CACHE, "unknown"));
    g_assert_false(pm_unload_rejected_unknown(PM_KIND_IO, "unknown"));
    g_assert_false(pm_unload_rejected_unknown(PM_KIND_DEVICE, "unknown"));
}

/* the loader stderr tail must become a single-line failure reason that
 * keeps the last lines and the "Caused by:" chain */
static void test_failure_summary(void)
{
    gchar *s;

    /* scx-style: error line and cause line, joined into one line */
    s = pm_loader_failure_summary(
        "starting sched_ext scheduler\n"
        "Error: Failed to load BPF program\n"
        "Caused by: Invalid argument (os error 22)\n");
    g_assert_nonnull(s);
    g_assert_nonnull(strstr(s, "Error: Failed to load BPF program"));
    g_assert_nonnull(strstr(s, "Caused by: Invalid argument (os error 22)"));
    g_assert_null(strchr(s, '\n'));
    g_free(s);

    /* anyhow-style output: the bare "Caused by:" header merges with the
     * indented cause line that follows it */
    s = pm_loader_failure_summary(
        "Error: Failed to load BPF program\n"
        "\n"
        "Caused by:\n"
        "    Invalid argument (os error 22)\n");
    g_assert_nonnull(strstr(s, "Caused by: Invalid argument (os error 22)"));
    g_assert_null(strchr(s, '\n'));
    g_free(s);

    /* nothing printable -> no summary */
    g_assert_null(pm_loader_failure_summary(NULL));
    g_assert_null(pm_loader_failure_summary(""));
    g_assert_null(pm_loader_failure_summary("  \n\t\n"));

    /* only the most recent lines survive a longer tail */
    s = pm_loader_failure_summary("l1\nl2\nl3\nl4\nl5\nthe error line\n");
    g_assert_nonnull(strstr(s, "the error line"));
    g_assert_nonnull(strstr(s, "l3"));
    g_assert_null(strstr(s, "l1"));
    g_assert_null(strstr(s, "l2"));
    g_free(s);

    /* real-world tracing-style loader output (timestamps and the
     * tracing prefix on stdout, the anyhow tail on stderr — the capture
     * file holds both streams in write order), with the ANSI colour
     * escapes tracing keeps emitting for non-terminal stdout: the
     * escapes must vanish, no parameter text may survive as visible
     * text, and the informative line tails must survive intact */
    s = pm_loader_failure_summary(
        "\x1b[2m2026-12-14T12:55:04.408980Z\x1b[0m \x1b[33m WARN\x1b[0m "
        "\x1b[2mThreadId(01)\x1b[0m \x1b[35mscx_utils::libbpf_logger\x1b[0m"
        "\x1b[2m:\x1b[0m rust/scx_utils/src/libbpf_logger.rs:12: "
        "libbpf: failed to open system Kconfig\n"
        "\x1b[2m2026-12-14T12:55:04.409024Z\x1b[0m \x1b[33m WARN\x1b[0m "
        "\x1b[2mThreadId(01)\x1b[0m \x1b[35mscx_utils::libbpf_logger\x1b[0m"
        "\x1b[2m:\x1b[0m rust/scx_utils/src/libbpf_logger.rs:12: "
        "libbpf: failed to load BPF skeleton 'bpf_bpf': -EINVAL\n"
        "Error: Failed to load BPF program\n"
        "Caused by:\n"
        "Invalid argument (os error 22)\n");
    g_assert_null(strchr(s, '\x1b'));
    g_assert_null(strstr(s, "[2m"));
    g_assert_null(strstr(s, "[0m"));
    g_assert_null(strstr(s, "[33m"));
    g_assert_nonnull(strstr(s, "libbpf: failed to open system Kconfig; "));
    g_assert_nonnull(strstr(s, "libbpf: failed to load BPF skeleton "
                               "'bpf_bpf': -EINVAL"));
    g_assert_nonnull(strstr(s, "Caused by: Invalid argument (os error 22)"));
    g_assert_null(strchr(s, '\n'));
    g_free(s);

    /* an overlong line keeps its tail: the message sits at the end of
     * the line, the front (timestamp, level, module) is replaceable */
    {
        GString *line = g_string_new(
            "2026-12-14T12:55:04.408980Z  WARN ThreadId(01) module: ");
        gint i;

        for (i = 0; i < 40; i++)
            g_string_append(line, "MSG_TAIL_");
        g_string_append(line, "final root cause\n");
        s = pm_loader_failure_summary(line->str);
        g_assert_nonnull(strstr(s, "MSG_TAIL_MSG_TAIL_final root cause"));
        g_assert_null(strstr(s, "module:"));
        g_assert_true(g_str_has_prefix(s, "…"));
        g_string_free(line, TRUE);
        g_free(s);
    }

    /* overlong input stays bounded and still one line */
    {
        GString *big = g_string_new("Error: ");
        gint i;

        for (i = 0; i < 400; i++)
            g_string_append_c(big, 'x');
        g_string_append(big, "\nfiller\nfiller\nfiller\nCaused by: boom\n");
        s = pm_loader_failure_summary(big->str);
        g_assert_nonnull(strstr(s, "Caused by: boom"));
        g_assert_cmpuint(strlen(s), <, 700);
        g_assert_null(strchr(s, '\n'));
        g_string_free(big, TRUE);
        g_free(s);
    }
}

/* loader output is arbitrary bytes: anything that reaches a gettext
 * template, a DBus string or a log line must already be sanitized */
static void test_utf8_sanitize(void)
{
    gchar *s;

    /* raw invalid bytes become U+FFFD ("\xef\xbf\xbd"), the rest
     * survives */
    s = pm_utf8_sanitize("bad \xff\xfe\x80 tail", -1);
    g_assert_true(g_utf8_validate(s, -1, NULL));
    g_assert_nonnull(strstr(s, "bad "));
    g_assert_nonnull(strstr(s, "\xef\xbf\xbd\xef\xbf\xbd\xef\xbf\xbd tail"));
    g_free(s);

    /* a multi-byte sequence cut by a length limit sanitizes instead of
     * staying invalid: "中" is 3 bytes and the third is missing, so the
     * two orphaned bytes each become U+FFFD */
    s = pm_utf8_sanitize("\xe4\xb8", -1);
    g_assert_true(g_utf8_validate(s, -1, NULL));
    g_assert_cmpstr(s, ==, "\xef\xbf\xbd\xef\xbf\xbd");
    g_free(s);

    /* control characters other than newline and tab collapse to
     * spaces; newline and tab are formatting and survive */
    s = pm_utf8_sanitize("a\x01\x7f" "b\n c\td ", -1);
    g_assert_cmpstr(s, ==, "a  b\n c\td ");
    g_free(s);

    /* an embedded NUL does not end the text (gettext treats NUL as an
     * invalid byte, so it becomes U+FFFD like any other stray byte) */
    s = pm_utf8_sanitize("a\0b", 3);
    g_assert_true(g_utf8_validate(s, -1, NULL));
    g_assert_nonnull(strstr(s, "b"));
    g_free(s);

    /* ANSI escape sequences vanish: CSI with parameters, two-byte
     * escapes and OSC (both terminators); an incomplete sequence is
     * treated conservatively as control characters */
    s = pm_utf8_sanitize(
        "a\x1b[2mbold\x1b[0mb\x1b[7mc\x1bM d\x1b]0;title\x07" "e"
        "\x1b]8;;http://x\x1b\\f\x1b[", -1);
    g_assert_cmpstr(s, ==, "aboldbc def [");
    g_free(s);

    /* valid text passes through untouched */
    s = pm_utf8_sanitize("加载器 normal line\n", -1);
    g_assert_cmpstr(s, ==, "加载器 normal line\n");
    g_free(s);

    /* empty and NULL inputs */
    s = pm_utf8_sanitize(NULL, -1);
    g_assert_cmpstr(s, ==, "");
    g_free(s);
    s = pm_utf8_sanitize("", -1);
    g_assert_cmpstr(s, ==, "");
    g_free(s);

    /* end-to-end: a failure reason over raw invalid bytes is a single
     * valid UTF-8 line, so g_variant_new_string() can never reject it */
    s = pm_loader_failure_summary(
        "Error: raw invalid utf8 \xff\xfe\x80\x81 end\n");
    g_assert_nonnull(s);
    g_assert_true(g_utf8_validate(s, -1, NULL));
    g_assert_nonnull(strstr(s, "Error: raw invalid utf8"));
    g_assert_null(strchr(s, '\n'));
    g_free(s);

    /* the per-line byte clip never splits a multi-byte character: one
     * 3-byte character pushed the line past the limit and the clip
     * lands between characters */
    {
        GString *line = g_string_new("");
        gint i;

        g_string_append(line, "\xE4\xB8\xAD");
        for (i = 0; i < 210; i++)
            g_string_append_c(line, 'x');
        g_string_append(line, "\n");
        s = pm_loader_failure_summary(line->str);
        g_assert_true(g_utf8_validate(s, -1, NULL));
        g_assert_null(strchr(s, '\n'));
        g_free(s);
        g_string_free(line, TRUE);
    }
}

/* every DBus error the daemon can return keeps its wire name */
static void test_err_names(void)
{
    g_assert_cmpstr(pm_err_name(PM_ERR_NO_SUCH_STRATEGY), ==,
                    "io.kleinia.Sched1.NoSuchStrategy");
    g_assert_cmpstr(pm_err_name(PM_ERR_NOT_SUPPORTED), ==,
                    "io.kleinia.Sched1.NotSupported");
    g_assert_cmpstr(pm_err_name(PM_ERR_NOT_RUNNING), ==,
                    "io.kleinia.Sched1.NotRunning");
    g_assert_cmpstr(pm_err_name(PM_ERR_NO_DEFAULT), ==,
                    "io.kleinia.Sched1.NoDefault");
    g_assert_cmpstr(pm_err_name(PM_ERR_NOT_AVAILABLE), ==,
                    "io.kleinia.Sched1.NotAvailable");
    g_assert_cmpstr(pm_err_name(PM_ERR_NOT_AUTHORIZED), ==,
                    "io.kleinia.Sched1.NotAuthorized");
    g_assert_cmpstr(pm_err_name(PM_ERR_FAILED), ==,
                    "io.kleinia.Sched1.Failed");
}

/* equal state must dump to equal text regardless of hash-table
 * insertion order, so unchanged state never rewrites state.ini */
static void test_state_dump_deterministic(void)
{
    gchar *p1, *p2;
    GHashTable *io1 = g_hash_table_new_full(g_str_hash, g_str_equal,
                                            g_free, g_free);
    GHashTable *io2 = g_hash_table_new_full(g_str_hash, g_str_equal,
                                            g_free, g_free);
    gchar *params[] = { "--slice-ms", "20", NULL };

    g_hash_table_insert(io1, g_strdup("sda"), g_strdup("kyber"));
    g_hash_table_insert(io1, g_strdup("nvme0n1"), g_strdup("mq-deadline"));
    g_hash_table_insert(io2, g_strdup("nvme0n1"), g_strdup("mq-deadline"));
    g_hash_table_insert(io2, g_strdup("sda"), g_strdup("kyber"));

    p1 = pm_state_dump("scx_agent", params, "auto", "cax_mru", NULL, "auto",
                       "iox_fifo", io1, "auto");
    p2 = pm_state_dump("scx_agent", params, "auto", "cax_mru", NULL, "auto",
                       "iox_fifo", io2, "auto");
    g_assert_nonnull(p1);
    g_assert_cmpstr(p1, ==, p2);
    g_free(p1);
    g_free(p2);

    /* empty device values are omitted from the dump */
    g_hash_table_remove_all(io1);
    g_hash_table_insert(io1, g_strdup("sda"), g_strdup(""));
    p1 = pm_state_dump("", NULL, NULL, "", NULL, NULL, "", io1, NULL);
    g_assert_null(strstr(p1, "sda"));
    g_free(p1);

    /* the CPU sentinel "unknown" (scheduler not started by this
     * daemon) serializes as no strategy, never as a strategy name */
    p1 = pm_state_dump("unknown", NULL, NULL, "", NULL, NULL, "", NULL, NULL);
    g_assert_null(strstr(p1, "unknown"));
    p2 = pm_state_dump("", NULL, NULL, "", NULL, NULL, "", NULL, NULL);
    g_assert_cmpstr(p1, ==, p2);
    g_free(p1);
    g_free(p2);

    g_hash_table_destroy(io1);
    g_hash_table_destroy(io2);
}

/* ---------------- [Auto] configuration and scene mapping ---------------- */

/* locate a data file shipped next to the daemon sources (make check runs in
 * daemon/) */
static gchar *find_shipped_data(const gchar *rel)
{
    static const gchar *const roots[] = { "..", ".", NULL };
    gint i;

    for (i = 0; roots[i]; i++) {
        gchar *p = g_build_filename(roots[i], rel, NULL);

        if (g_file_test(p, G_FILE_TEST_EXISTS))
            return p;
        g_free(p);
    }
    return NULL;
}

static void write_text_file(const gchar *path, const gchar *text)
{
    g_assert_true(g_file_set_contents(path, text, -1, NULL));
}

/* the [Auto] section: defaults, the shipped values and the values that must
 * stop the startup instead of being replaced by a default */
static void test_auto_config(void)
{
    gchar *dir = g_dir_make_tmp("schedmgr-auto-XXXXXX", NULL);
    gchar *path = g_build_filename(dir, "schedmgr.conf", NULL);
    static const struct {
        const gchar *text;
        const gchar *needle;
    } bad[] = {
        { "[Auto]\nEnable=maybe\n",            "[Auto] Enable" },
        { "[Auto]\nCooldownSec=-1\n",          "[Auto] CooldownSec" },
        { "[Auto]\nCooldownSec=abc\n",         "[Auto] CooldownSec" },
        { "[Auto]\nTable=\n",                  "[Auto] Table" },
        { "[Auto]\nTable=relative.ini\n",      "[Auto] Table" },
        { "[Auto]\nOverride=\n",               "[Auto] Override" },
        { "[Auto]\nOverride=sub/x.ini\n",      "[Auto] Override" },
    };
    PmConfig cfg;
    GError *e = NULL;
    guint i;

    /* defaults: automatic mode off, 60 s cooldown, packaged table */
    pm_config_defaults(&cfg);
    g_assert_false(cfg.auto_enabled);
    g_assert_cmpint(cfg.auto_cooldown_sec, ==, 60);
    g_assert_cmpstr(cfg.auto_table, ==, PM_SCENE_TABLE_PATH);
    g_assert_cmpstr(cfg.auto_override, ==,
                    "/etc/kleinia/schedmgr/scene-policies.ini");
    pm_config_free(&cfg);

    /* every key is read; CooldownSec=0 is legal */
    write_text_file(path,
                    "[Auto]\n"
                    "Enable=true\n"
                    "CooldownSec=0\n"
                    "Table=/etc/kleinia/table.ini\n"
                    "Override=/etc/kleinia/override.ini\n");
    g_assert_true(pm_config_load(&cfg, path, &e));
    g_assert_no_error(e);
    g_assert_true(cfg.auto_enabled);
    g_assert_cmpint(cfg.auto_cooldown_sec, ==, 0);
    g_assert_cmpstr(cfg.auto_table, ==, "/etc/kleinia/table.ini");
    g_assert_cmpstr(cfg.auto_override, ==, "/etc/kleinia/override.ini");
    pm_config_free(&cfg);

    /* an empty [Auto] group keeps every default */
    write_text_file(path, "[Auto]\n");
    g_assert_true(pm_config_load(&cfg, path, &e));
    g_assert_false(cfg.auto_enabled);
    g_assert_cmpint(cfg.auto_cooldown_sec, ==, 60);
    g_assert_cmpstr(cfg.auto_table, ==, PM_SCENE_TABLE_PATH);
    pm_config_free(&cfg);

    /* invalid values are refused, naming their section and key */
    for (i = 0; i < G_N_ELEMENTS(bad); i++) {
        GError *err = NULL;

        write_text_file(path, bad[i].text);
        g_assert_false(pm_config_load(&cfg, path, &err));
        g_assert_nonnull(err);
        if (!strstr(err->message, bad[i].needle))
            g_error("config error '%s' does not name '%s'", err->message,
                    bad[i].needle);
        g_clear_error(&err);
        pm_config_free(&cfg);
    }

    g_unlink(path);
    g_free(path);
    g_rmdir(dir);
    g_free(dir);
}

/* a set of ids a scene table may name, without touching any directory */
static PmSceneAllowed *test_allowed(const gchar *const *cpu,
                                    const gchar *const *cache,
                                    const gchar *const *io,
                                    const gchar *const *elevators)
{
    GPtrArray **slots[4] = { NULL, NULL, NULL, NULL };
    const gchar *const *lists[4];
    PmSceneAllowed *a = g_new0(PmSceneAllowed, 1);
    guint i, k;

    slots[0] = &a->cpu;
    slots[1] = &a->cache;
    slots[2] = &a->io;
    slots[3] = &a->elevators;
    lists[0] = cpu;
    lists[1] = cache;
    lists[2] = io;
    lists[3] = elevators;
    for (i = 0; i < 4; i++) {
        *slots[i] = g_ptr_array_new_with_free_func(g_free);
        for (k = 0; lists[i] && lists[i][k]; k++)
            g_ptr_array_add(*slots[i], g_strdup(lists[i][k]));
    }
    return a;
}

/* the ids the shipped strategies.ini registers per section */
static GPtrArray *catalog_ids(const PmCatalog *cat, PmSection sec)
{
    GPtrArray *out = g_ptr_array_new_with_free_func(g_free);
    guint i;

    for (i = 0; i < cat->sections[sec]->len; i++) {
        const PmStrategyInfo *si = g_ptr_array_index(cat->sections[sec], i);

        g_ptr_array_add(out, g_strdup(si->id));
    }
    g_ptr_array_add(out, NULL);
    return out;
}

/* the shipped table must load against the shipped catalog; it declares no
 * scene, so every scene is an empty entry and the domains keep their
 * defaults until an administrator writes an override */
static void test_auto_shipped_table(void)
{
    gchar *table = find_shipped_data("daemon/scene-policies.ini");
    gchar *catpath = find_shipped_data("daemon/strategies.ini");
    GPtrArray *cpu, *cache, *io, *elev;
    PmSceneAllowed *allowed;
    PmCatalog *cat;
    PmSceneTable *t;
    GError *e = NULL;

    if (!table || !catpath)
        g_error("cannot locate daemon/scene-policies.ini and "
                "daemon/strategies.ini (run via make check)");
    cat = pm_catalog_load(catpath, &e);
    g_assert_no_error(e);

    cpu = catalog_ids(cat, PM_SECTION_CPU);
    cache = catalog_ids(cat, PM_SECTION_CACHE);
    io = catalog_ids(cat, PM_SECTION_IO);
    /* per-device elevators: the catalog's Device.* ids, like the daemon
     * builds them from the catalog */
    elev = catalog_ids(cat, PM_SECTION_DEVICE);
    allowed = test_allowed((const gchar *const *)cpu->pdata,
                           (const gchar *const *)cache->pdata,
                           (const gchar *const *)io->pdata,
                           (const gchar *const *)elev->pdata);
    t = pm_scene_table_load(table, "/nonexistent/override.ini", allowed, &e);
    if (!t)
        g_error("the shipped scene table does not load: %s", e->message);

    g_assert_cmpuint(t->scenes->len, ==, 0);
    /* no scene, the pseudo scene included, has an entry at all: the lookup
     * answers NULL and the caller drives the domains to their defaults */
    g_assert_null(pm_scene_lookup(t, PM_AUTO_DESKTOP));
    g_assert_null(pm_scene_lookup(t, "game"));
    g_assert_null(pm_scene_lookup(t, "no-such-scene"));
    g_assert_null(pm_scene_lookup(t, ""));

    pm_scene_table_free(t);
    pm_scene_allowed_free(allowed);
    g_ptr_array_free(cpu, TRUE);
    g_ptr_array_free(cache, TRUE);
    g_ptr_array_free(io, TRUE);
    g_ptr_array_free(elev, TRUE);
    pm_catalog_free(cat);
    g_free(table);
    g_free(catpath);
}

/* loading, argv splitting, the admin override and every rejection */
static void test_auto_scene_table(void)
{
    static const struct {
        const gchar *text;
        const gchar *needle;
    } bad[] = {
        /* strategy ids are checked against the domain's directory */
        { "[Scene.desktop]\nCpu=scx_missing\nCache=none\nIo=none\n",
          "[Scene.desktop] Cpu" },
        { "[Scene.desktop]\nCpu=scx_a\nCache=cax_missing\nIo=none\n",
          "[Scene.desktop] Cache" },
        { "[Scene.desktop]\nCpu=scx_a\nCache=none\nIo=iox_missing\n",
          "[Scene.desktop] Io" },
        /* *Params must be shell-quotable, and "none" takes none */
        { "[Scene.desktop]\nCpu=scx_a\nCpuParams=--x 'open\n"
          "Cache=none\nIo=none\n", "[Scene.desktop] CpuParams" },
        { "[Scene.desktop]\nCpu=none\nCpuParams=--x\nCache=none\nIo=none\n",
          "[Scene.desktop] CpuParams" },
        /* arguments of a domain the group leaves at its default have no
         * target to attach to */
        { "[Scene.desktop]\nCpuParams=--x\n", "[Scene.desktop] CpuParams" },
        { "[Scene.desktop]\nCpu=scx_a\nCacheParams=-w /tmp\n",
          "[Scene.desktop] CacheParams" },
        /* closed group: an unknown key is a typo, not an extension point */
        { "[Scene.desktop]\nCpu=scx_a\nCache=none\nIo=none\nCpuParam=x\n",
          "[Scene.desktop] CpuParam" },
        /* elevators come from the catalog's Device.* entries */
        { "[Scene.desktop]\nCpu=scx_a\nCache=none\nIo=none\n"
          "IoDevice.sda=weird\n", "[Scene.desktop] IoDevice.sda" },
        /* only [Scene.<id>] groups belong in a table */
        { "[Settings]\nCpu=scx_a\n",            "[Auto] Table" },
        /* not a key file at all */
        { "this is not an ini file\n",         "[Auto] Table" },
    };
    static const gchar *const cpu_ids[] = { "scx_a", NULL };
    static const gchar *const cache_ids[] = { "cax_a", NULL };
    static const gchar *const io_ids[] = { "iox_x", NULL };
    static const gchar *const elevators[] = { "kyber", "mq-deadline", "none",
                                              NULL };
    const gchar *table = "[Scene.desktop]\n"
                         "Cpu=scx_a\n"
                         "CpuParams=--slice-ms 20 'a b'\n"
                         "Cache=none\n"
                         "Io=iox_x\n"
                         "IoDevice.sda=kyber\n"
                         "\n"
                         "[Scene.game]\n"
                         "Cpu=none\n"
                         "Cache=cax_a\n"
                         "Io=none\n"
                         "\n"
                         "[Scene.partial]\n"
                         "Cpu=scx_a\n"
                         "\n"
                         "[Scene.noneonly]\n"
                         "Cache=none\n";
    const gchar *override = "[Scene.game]\n"
                            "Cpu=scx_a\n"
                            "Cache=none\n"
                            "Io=iox_x\n"
                            "IoDevice.nvme0n1=mq-deadline\n"
                            "\n"
                            "[Scene.extra]\n"
                            "Cpu=none\n"
                            "Cache=none\n"
                            "Io=none\n";
    gchar *dir = g_dir_make_tmp("schedmgr-table-XXXXXX", NULL);
    gchar *tpath = g_build_filename(dir, "table.ini", NULL);
    gchar *opath = g_build_filename(dir, "override.ini", NULL);
    PmSceneAllowed *allowed = test_allowed(cpu_ids, cache_ids, io_ids,
                                           elevators);
    PmSceneTable *t;
    const PmScenePolicy *p;
    GError *e = NULL;
    guint i;

    /* the table alone: three domains, argv split, per-device elevators */
    write_text_file(tpath, table);
    t = pm_scene_table_load(tpath, NULL, allowed, &e);
    if (!t)
        g_error("table did not load: %s", e->message);
    p = pm_scene_lookup(t, "desktop");
    g_assert_nonnull(p);
    g_assert_cmpstr(p->cpu.id, ==, "scx_a");
    g_assert_cmpuint(g_strv_length(p->cpu.params), ==, 3);
    g_assert_cmpstr(p->cpu.params[0], ==, "--slice-ms");
    g_assert_cmpstr(p->cpu.params[1], ==, "20");
    g_assert_cmpstr(p->cpu.params[2], ==, "a b");
    g_assert_cmpstr(p->cache.id, ==, "none");
    g_assert_null(p->cache.params);
    g_assert_cmpstr(p->io.id, ==, "iox_x");
    g_assert_cmpstr(g_hash_table_lookup(p->dev_elevators, "sda"), ==,
                    "kyber");
    g_assert_nonnull(pm_scene_lookup(t, "game"));
    g_assert_nonnull(pm_scene_lookup(t, "partial"));
    p = pm_scene_lookup(t, "partial");
    /* a key the group leaves out is not written at all: the domain keeps
     * its default, which a policy id and an explicit "none" both are not */
    g_assert_cmpstr(p->cpu.id, ==, "scx_a");
    g_assert_null(p->cpu.params);
    g_assert_null(p->cache.id);
    g_assert_null(p->cache.params);
    g_assert_null(p->io.id);
    g_assert_null(p->io.params);
    g_assert_cmpuint(g_hash_table_size(p->dev_elevators), ==, 0);
    p = pm_scene_lookup(t, "noneonly");
    g_assert_nonnull(p);
    g_assert_null(p->cpu.id);
    g_assert_cmpstr(p->cache.id, ==, "none");
    g_assert_null(p->io.id);
    g_assert_null(pm_scene_lookup(t, "extra"));
    pm_scene_table_free(t);

    /* a table without a single scene is legal: only comments, no groups */
    write_text_file(tpath, "# no scene configured\n#\n# [Scene.game]\n");
    t = pm_scene_table_load(tpath, NULL, allowed, &e);
    if (!t)
        g_error("an empty scene table did not load: %s", e->message);
    g_assert_cmpuint(t->scenes->len, ==, 0);
    g_assert_null(pm_scene_lookup(t, PM_AUTO_DESKTOP));
    g_assert_null(pm_scene_lookup(t, "game"));
    g_assert_cmpuint(g_hash_table_size(t->index), ==, 0);
    pm_scene_table_free(t);

    /* a missing table (automatic mode on) is fatal */
    g_assert_false(g_file_test("/nonexistent/table.ini", G_FILE_TEST_EXISTS));
    t = pm_scene_table_load("/nonexistent/table.ini", NULL, allowed, &e);
    g_assert_null(t);
    g_assert_nonnull(e);
    g_assert_nonnull(strstr(e->message, "[Auto] Table"));
    g_clear_error(&e);

    /* an absent override is not in effect, a broken one is an admin error */
    write_text_file(tpath, table);
    t = pm_scene_table_load(tpath, "/nonexistent/override.ini", allowed, &e);
    g_assert_no_error(e);
    g_assert_nonnull(t);
    g_assert_null(pm_scene_lookup(t, "extra"));
    pm_scene_table_free(t);

    write_text_file(opath, "not an ini file\n");
    t = pm_scene_table_load(tpath, opath, allowed, &e);
    g_assert_null(t);
    g_assert_nonnull(e);
    g_assert_nonnull(strstr(e->message, "[Auto] Override"));
    g_clear_error(&e);

    /* the override replaces a whole scene entry and adds new ids */
    write_text_file(opath, override);
    t = pm_scene_table_load(tpath, opath, allowed, &e);
    if (!t)
        g_error("overridden table did not load: %s", e->message);
    p = pm_scene_lookup(t, "game");
    g_assert_nonnull(p);
    g_assert_cmpstr(p->cpu.id, ==, "scx_a");
    g_assert_cmpstr(p->cache.id, ==, "none");
    g_assert_cmpstr(p->io.id, ==, "iox_x");
    g_assert_cmpstr(g_hash_table_lookup(p->dev_elevators, "nvme0n1"), ==,
                    "mq-deadline");
    /* the replaced entry keeps the position of the base table */
    g_assert_true(g_ptr_array_index(t->scenes, 1) == p);
    /* the base entry's own lines survive untouched */
    p = pm_scene_lookup(t, "desktop");
    g_assert_nonnull(p);
    g_assert_cmpstr(g_hash_table_lookup(p->dev_elevators, "sda"), ==,
                    "kyber");
    g_assert_nonnull(pm_scene_lookup(t, "extra"));
    pm_scene_table_free(t);

    /* every rejection names the group (or the [Auto] key that pointed at
     * the file) and the key that caused it */
    for (i = 0; i < G_N_ELEMENTS(bad); i++) {
        GError *err = NULL;

        write_text_file(tpath, bad[i].text);
        t = pm_scene_table_load(tpath, NULL, allowed, &err);
        g_assert_null(t);
        g_assert_nonnull(err);
        if (!strstr(err->message, bad[i].needle))
            g_error("table error '%s' does not name '%s'", err->message,
                    bad[i].needle);
        g_clear_error(&err);
    }

    pm_scene_allowed_free(allowed);
    g_unlink(tpath);
    g_unlink(opath);
    g_free(tpath);
    g_free(opath);
    g_rmdir(dir);
    g_free(dir);
}

/* Mode: defaults, the disabled-mode report, pinning by an explicit request,
 * the internal apply path that does not pin, and the state.ini round trip */
static void test_auto_mode(void)
{
    gchar *dir = g_dir_make_tmp("schedmgr-mode-XXXXXX", NULL);
    PmApp app;
    PmObj *dev;
    PmState st;
    GHashTable *io;
    gchar *text;

    memset(&app, 0, sizeof(app));
    pm_config_defaults(&app.cfg);
    g_free(app.cfg.state_dir);
    app.cfg.state_dir = g_strdup(dir);
    app.cfg.auto_enabled = TRUE;
    app.backend = &pm_sim_backend;
    app.backend_is_sim = TRUE;
    app.conns = g_ptr_array_new();
    app.devices = g_ptr_array_new();
    app.cpu = pm_obj_new(&app, PM_KIND_CPU, "Cpu");
    app.cache = pm_obj_new(&app, PM_KIND_CACHE, "Cache");
    app.io = pm_obj_new(&app, PM_KIND_IO, "Io");
    dev = pm_app_add_device(&app, "sda", "SATA SSD", TRUE, "", "kyber",
                            "kyber", "SATA SSD", 1);

    /* no record and automatic mode on: automatic */
    g_assert_cmpstr(pm_obj_mode(app.cpu), ==, "auto");
    g_assert_cmpstr(pm_obj_mode(app.cache), ==, "auto");
    g_assert_cmpstr(pm_obj_mode(app.io), ==, "auto");

    /* an explicit request pins the domain and announces it */
    pm_obj_set_auto_mode(app.cpu, FALSE);
    g_assert_cmpstr(pm_obj_mode(app.cpu), ==, "manual");
    g_assert_cmpstr(pm_obj_mode(app.cache), ==, "auto");
    pm_obj_set_auto_mode(app.cpu, TRUE);
    g_assert_cmpstr(pm_obj_mode(app.cpu), ==, "auto");

    /* a device request pins the Io domain it belongs to */
    pm_obj_set_auto_mode(dev, FALSE);
    g_assert_cmpstr(pm_obj_mode(app.io), ==, "manual");
    g_assert_cmpstr(pm_obj_mode(dev), ==, "manual");
    pm_obj_set_auto_mode(app.io, TRUE);
    g_assert_cmpstr(pm_obj_mode(app.io), ==, "auto");

    /* the internal apply entry (cold start recovery, decision module) is
     * not a manual choice: the mode survives it */
    pm_backend_apply_async(app.cpu, "scx_simple", NULL, NULL);
    g_assert_cmpstr(pm_obj_mode(app.cpu), ==, "auto");
    g_assert_cmpstr(app.cpu->current, ==, "scx_simple");
    pm_backend_stop_async(app.cpu, NULL);
    g_assert_cmpstr(pm_obj_mode(app.cpu), ==, "auto");

    /* [Auto] Enable=false: every domain reports manual, whatever is stored */
    g_assert_true(app.cpu->auto_on);
    app.cfg.auto_enabled = FALSE;
    g_assert_cmpstr(pm_obj_mode(app.cpu), ==, "manual");
    g_assert_cmpstr(pm_obj_mode(app.io), ==, "manual");
    app.cfg.auto_enabled = TRUE;
    g_assert_cmpstr(pm_obj_mode(app.cpu), ==, "auto");

    /* Mode survives the state file; an absent record stays absent */
    io = g_hash_table_new_full(g_str_hash, g_str_equal, g_free, g_free);
    g_hash_table_insert(io, g_strdup("sda"), g_strdup("kyber"));
    text = pm_state_dump("scx_simple", NULL, "auto", "", NULL, "manual",
                         "", io, "auto");
    g_assert_nonnull(strstr(text, "Mode=auto"));
    g_assert_nonnull(strstr(text, "Mode=manual"));
    g_assert_true(pm_state_save_text(dir, text, NULL));
    g_free(text);

    memset(&st, 0, sizeof(st));
    pm_state_load(&st, dir);
    g_assert_cmpstr(st.cpu_mode, ==, "auto");
    g_assert_cmpstr(st.cache_mode, ==, "manual");
    g_assert_cmpstr(st.io_mode, ==, "auto");
    /* the io Mode line is not a device */
    g_assert_null(g_hash_table_lookup(st.io, "Mode"));
    g_assert_cmpstr(g_hash_table_lookup(st.io, "sda"), ==, "kyber");
    pm_state_clear(&st);

    /* a dump without modes carries no Mode key at all */
    text = pm_state_dump("", NULL, NULL, "", NULL, NULL, "", NULL, NULL);
    g_assert_null(strstr(text, "Mode"));
    g_free(text);

    pm_obj_free(dev);
    g_ptr_array_set_size(app.devices, 0);
    pm_obj_free(app.cpu);
    pm_obj_free(app.cache);
    pm_obj_free(app.io);
    g_ptr_array_free(app.devices, TRUE);
    g_ptr_array_free(app.conns, TRUE);
    g_hash_table_destroy(io);
    pm_config_free(&app.cfg);
    text = g_build_filename(dir, "state.ini", NULL);
    g_unlink(text);
    g_free(text);
    g_rmdir(dir);
    g_free(dir);
}

/* ---------------- scene-driven decision module (pure parts) ---------------- */

/* which table entry drives the domains for a reported scene */
static void test_auto_scene_choice(void)
{
    GHashTable *failed;
    PmAutoSceneChoice c;

    /* no dominant scene (wident absent, or reporting null): desktop */
    c = pm_auto_scene_choose(NULL, NULL);
    g_assert_cmpstr(c.scene, ==, PM_AUTO_DESKTOP);
    g_assert_false(c.failed);
    c = pm_auto_scene_choose("", NULL);
    g_assert_cmpstr(c.scene, ==, PM_AUTO_DESKTOP);

    /* the reported scene drives the domains itself, whether the table holds
     * an entry for it or not: the missing entry is the caller's empty entry */
    c = pm_auto_scene_choose("game", NULL);
    g_assert_cmpstr(c.scene, ==, "game");
    g_assert_false(c.failed);
    c = pm_auto_scene_choose("no-such-scene", NULL);
    g_assert_cmpstr(c.scene, ==, "no-such-scene");
    g_assert_false(c.failed);

    /* a scene that failed earlier in this boot is answered as failed, which
     * sends the domains to the empty entry instead of its own targets */
    failed = g_hash_table_new(g_str_hash, g_str_equal);
    g_hash_table_add(failed, (gpointer)"game");
    c = pm_auto_scene_choose("game", failed);
    g_assert_cmpstr(c.scene, ==, "game");
    g_assert_true(c.failed);
    /* another scene is not affected by it */
    c = pm_auto_scene_choose("other", failed);
    g_assert_false(c.failed);
    /* and a scene that succeeds again after a restart of the daemon is not
     * remembered: the set is per boot */
    g_hash_table_remove(failed, "game");
    c = pm_auto_scene_choose("game", failed);
    g_assert_false(c.failed);
    g_hash_table_destroy(failed);
}

/* the minimum distance between two automatic switches */
static void test_auto_cooldown(void)
{
    /* the first switch after startup is never held back */
    g_assert_true(pm_auto_cooldown_elapsed(1000, 0, 60));
    /* a second one waits for the full distance */
    g_assert_false(pm_auto_cooldown_elapsed(1000, 1000, 60));
    g_assert_false(pm_auto_cooldown_elapsed(1059, 1000, 60));
    g_assert_true(pm_auto_cooldown_elapsed(1060, 1000, 60));
    g_assert_true(pm_auto_cooldown_elapsed(2000, 1000, 60));
    /* CooldownSec = 0 lets every change through */
    g_assert_true(pm_auto_cooldown_elapsed(1000, 1000, 0));
}

/* target of a scene entry against what the object runs */
static void test_auto_target_matches(void)
{
    PmSceneTarget t;
    gchar *params1[] = { "-w", "/var/tmp", NULL };
    gchar *params2[] = { "-w", "/tmp", NULL };

    /* "none" means "no policy running", which is the empty current strategy */
    t.id = (gchar *)"none";
    t.params = NULL;
    g_assert_true(pm_auto_target_matches(&t, "", NULL));
    g_assert_true(pm_auto_target_matches(&t, NULL, NULL));
    g_assert_false(pm_auto_target_matches(&t, "scx_simple", NULL));

    t.id = (gchar *)"scx_simple";
    g_assert_true(pm_auto_target_matches(&t, "scx_simple", NULL));
    g_assert_false(pm_auto_target_matches(&t, "scx_agent", NULL));
    g_assert_false(pm_auto_target_matches(&t, "", NULL));

    /* the argv is part of the target; no argv and an empty argv are the same */
    t.params = params1;
    g_assert_false(pm_auto_target_matches(&t, "scx_simple", NULL));
    g_assert_true(pm_auto_target_matches(&t, "scx_simple", params1));
    g_assert_false(pm_auto_target_matches(&t, "scx_simple", params2));
}

/* the target a scene entry names for one domain: its own keys, or the
 * domain's RestoreDefault target when the group leaves the key out */
static void test_auto_resolve_target(void)
{
    PmSceneTarget named, omitted, explicit_none, out;
    gchar *params[] = { "--slice-ms", "20", NULL };

    /* the entry names the domain: its strategy and argv are the target */
    named.id = (gchar *)"scx_simple";
    named.params = params;
    g_assert_true(pm_auto_resolve_target(&named, "scx_agent", &out));
    g_assert_true(out.id == named.id);
    g_assert_true(out.params == params);

    /* an explicit "none" stays "none": the configuration default does not
     * replace it */
    explicit_none.id = (gchar *)"none";
    explicit_none.params = NULL;
    g_assert_true(pm_auto_resolve_target(&explicit_none, "scx_agent", &out));
    g_assert_cmpstr(out.id, ==, "none");
    g_assert_null(out.params);

    /* the group leaves the key out and a default is configured: the target
     * is that default, without arguments */
    omitted.id = NULL;
    omitted.params = NULL;
    g_assert_true(pm_auto_resolve_target(&omitted, "scx_agent", &out));
    g_assert_cmpstr(out.id, ==, "scx_agent");
    g_assert_null(out.params);
    /* the same for an empty entry (no scene entry at all) */
    g_assert_true(pm_auto_resolve_target(NULL, "scx_agent", &out));
    g_assert_cmpstr(out.id, ==, "scx_agent");
    g_assert_null(out.params);

    /* ... and without a configured default the evaluation has no candidate
     * for the domain, exactly like RestoreDefault's NoDefault */
    g_assert_false(pm_auto_resolve_target(&omitted, NULL, &out));
    g_assert_false(pm_auto_resolve_target(&omitted, "", &out));
    g_assert_false(pm_auto_resolve_target(NULL, "", &out));
}

/* ---------------- misc ---------------- */

static void test_kernel_release(void)
{
    gchar *k = pm_kernel_release();

    g_assert_nonnull(k);
    g_assert_cmpuint(strlen(k), >, 0);
    g_free(k);
}

int main(int argc, char **argv)
{
    g_test_init(&argc, &argv, NULL);
    g_test_add_func("/sched/parse-basic", test_sched_parse_basic);
    g_test_add_func("/sched/parse-edge", test_sched_parse_edge_cases);
    g_test_add_func("/sched/file-roundtrip", test_sched_file_roundtrip);
    g_test_add_func("/sched/write-confirm", test_sched_write_confirm_mismatch);
    g_test_add_func("/device/filter", test_device_filter);
    g_test_add_func("/device/enumerate", test_enumerate_devices);
    g_test_add_func("/sysfs/paths", test_sysfs_paths);
    g_test_add_func("/sysfs/description", test_device_description);
    g_test_add_func("/state/roundtrip", test_state_roundtrip);
    g_test_add_func("/state/shutdown-write", test_state_shutdown_write);
    g_test_add_func("/state/dump-deterministic", test_state_dump_deterministic);
    g_test_add_func("/config/defaults", test_config_defaults);
    g_test_add_func("/config/load", test_config_load);
    g_test_add_func("/config/drift", test_config_drift);
    g_test_add_func("/auto/config", test_auto_config);
    g_test_add_func("/auto/scene-table", test_auto_scene_table);
    g_test_add_func("/auto/shipped-table", test_auto_shipped_table);
    g_test_add_func("/auto/mode", test_auto_mode);
    g_test_add_func("/auto/scene-choice", test_auto_scene_choice);
    g_test_add_func("/auto/cooldown", test_auto_cooldown);
    g_test_add_func("/auto/target-matches", test_auto_target_matches);
    g_test_add_func("/auto/resolve-target", test_auto_resolve_target);
    g_test_add_func("/scan/prefix-exes", test_scan_prefix_exes);
    g_test_add_func("/io/effective-name", test_effective_io_strategy);
    g_test_add_func("/cache/cgroup-name", test_cache_cgroup_valid);
    g_test_add_func("/io/kernel-scx-io", test_kernel_has_scx_io);
    g_test_add_func("/catalog/load", test_catalog_load);
    g_test_add_func("/catalog/strategies", test_catalog_strategies);
    g_test_add_func("/catalog/groups", test_catalog_groups);
    g_test_add_func("/catalog/errors", test_catalog_load_errors);
    g_test_add_func("/catalog/device-fallback", test_catalog_device_fallback);
    g_test_add_func("/domain/table", test_domains);
    g_test_add_func("/domain/change-history", test_change_history);
    g_test_add_func("/device/identity", test_device_identity);
    g_test_add_func("/misc/dev-name", test_dev_name_valid);
    g_test_add_func("/domain/none-apply", test_none_apply_domains);
    g_test_add_func("/domain/unknown-rejection", test_unknown_rejection);
    g_test_add_func("/domain/failure-summary", test_failure_summary);
    g_test_add_func("/domain/utf8-sanitize", test_utf8_sanitize);
    g_test_add_func("/misc/err-names", test_err_names);
    g_test_add_func("/misc/kernel-release", test_kernel_release);
    return g_test_run();
}
