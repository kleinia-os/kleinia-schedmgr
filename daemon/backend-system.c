// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
/*
 * backend-system.c — real backend for kleinia.
 *
 * All three spawn-model domains share one async loader state machine:
 *   CPU   scx_*   (sched_ext; confirm also requires
 *                 /sys/kernel/sched_ext/state == "enabled")
 *   Io    iox_*   (global iosched_ext policy; kernel must list the
 *                 scx_io elevator on some block device scheduler file)
 *   Cache cax_*   (cache_ext; spawns `cax_X -c <cgroup> [-w <WatchDir>]`)
 * Stop-old is SIGINT -> 3s -> SIGKILL, apply is confirmed after the
 * child survives the confirmation window, and a g_subprocess_wait_async
 * child watch reports
 * unexpected exits (Running -> Failed/Stopped + StrategyFailed +
 * PropertiesChanged).
 *
 * Device objects keep the raw sysfs elevator in PmObj::raw and expose
 * the effective strategy (elevator != scx_io -> elevator; scx_io ->
 * running iox name, or "scx_io" when no loader runs).  Applying an
 * iox_* policy on a device (a) ensures the global loader runs, (b)
 * writes scx_io to the device, (c) confirms by read-back; a failure
 * rolls both phases back best-effort.
 *
 * Nothing here runs at build/test time: the unit tests only exercise
 * the pure helpers in schedmgr-core.c against temporary directories.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <glib/gi18n.h>
#include <glib/gstdio.h>
#include <signal.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#include "schedmgr-core.h"

#define STOP_GRACE_USEC   (3 * G_USEC_PER_SEC)
/* How long a spawned loader may take to come up before the apply is
 * treated as stuck, and how often the confirming state is polled.  A
 * sched_ext loader must run its BPF programs through verification and
 * attach before /sys/kernel/sched_ext/state reports "enabled"; on the
 * development machine scx_eevdf measured 2.44 s from spawn to enabled,
 * so the former 2 s window failed such loaders every time.  The
 * deadline only bounds the stuck case (the process alive but never
 * enabling): a loader that exits early is reported by the child watch
 * immediately, and one that enables earlier is confirmed at the next
 * poll. */
#define CONFIRM_MS        (30 * 1000)
#define CONFIRM_POLL_MS   200
#define WATCH_MS          1000
#define STEP_MS           100
/* bytes of loader output read back from the capture file for failure
 * reasons */
#define STDERR_TAIL_BYTES 8192
/* forwarding of loader output to the daemon's own stderr happens in
 * batches of at most this many bytes, once per period */
#define STDERR_FORWARD_MAX (64 * 1024)
#define STDERR_FORWARD_MS  1000

/* ---------------- generic loader state machine ---------------- */

typedef struct {
    gboolean check_sched_ext; /* CPU: confirmation needs sched_ext enabled */
    GSubprocess *proc;        /* current loader child, NULL if none */
    gboolean     wait_done;   /* proc was reaped and wait_cb ran for it */
    guint        confirm_id;  /* confirmation window timer */
    guint        watch_id;    /* adopted-pid liveness poll */
    guint        step_id;     /* stop-phase polling timer */
    pid_t        adopted_pid; /* loader adopted from a previous daemon */
    gboolean     busy;
    /* pending operation (in flight) */
    gchar       *pending;     /* NULL = pure stop; "none" = apply that
                               * ends with no loader running */
    gchar      **pending_params;
    PmDoneFn     done;
    gpointer     done_ud;
    gint64       stop_deadline;
    gboolean     kill_sent;
    /* switch failure bookkeeping: switch_target is the strategy this
     * apply tried to start; a switch that had a loader running at op
     * start relaunches exactly that strategy (name + params of that
     * moment, not last_ok) when the new loader fails to come up.  The
     * original failure is kept in switch_error until the relaunch
     * settled, then reported as the operation's failure. */
    gchar       *switch_target;
    gchar       *rollback;
    gchar      **rollback_params;
    gboolean     rolling_back;
    GError      *switch_error;
    gint64       confirm_deadline; /* monotonic: stuck-loader bound */
    /* kernel-side enable accounting for the confirmation window (CPU
     * only): the baseline is read when the loader is spawned, and two
     * consecutive polls seeing the sequence move past the baseline
     * without "enabled" mean the kernel enabled the scheduler and
     * unloaded it again during startup.  seq_tracked is FALSE on
     * kernels without /sys/kernel/sched_ext/enable_seq or when it
     * cannot be read; then the window degrades to the plain deadline. */
    gboolean     seq_tracked;
    gint64       seq_base;
    guint        unload_strikes;
    /* output capture (stdout+stderr): the running loader writes into
     * an anonymous file (see the capture section below).  One fd and
     * one forwarding timer per loader, released on stop and teardown;
     * cap_fd is -1 while no capture is armed. */
    gint         cap_fd;
    gint64       cap_forwarded; /* bytes already handed to the log */
    gchar       *cap_strategy;  /* log-line prefix of the current capture */
    guint        forward_id;    /* periodic forwarding timer */
} SysLoader;

static gchar *sys_sched_ext_state(void)
{
    return pm_read_sched_ext_state(PM_SYSFS_ROOT);
}

/* Read /sys/kernel/sched_ext/enable_seq: the kernel increments it once
 * per completed scheduler enable (kernel/sched/ext/ext.c increments
 * scx_enable_seq at the end of the successful enable path only, and
 * Documentation/scheduler/sched-ext.rst describes it as a
 * monotonically incrementing counter of completed enables).  Returns
 * FALSE when the attribute is absent (older kernels) or cannot be
 * read; the caller then runs the confirmation window without the
 * unload detection. */
static gboolean sys_read_enable_seq(gint64 *out)
{
    gchar *path = g_build_filename(PM_SYSFS_ROOT, "kernel", "sched_ext",
                                   "enable_seq", NULL);
    gchar *buf = NULL;
    gboolean ok = FALSE;

    if (g_file_get_contents(path, &buf, NULL, NULL)) {
        *out = g_ascii_strtoll(buf, NULL, 10);
        ok = TRUE;
    }
    g_free(buf);
    g_free(path);
    return ok;
}

static pid_t sys_find_pid_of_loader(const gchar *exe_name);
static void loader_spawn(PmObj *o);
static void loader_cap_release(SysLoader *c);

static const gchar *loader_dirs(PmObj *o)
{
    switch (o->kind) {
    case PM_KIND_CPU:   return o->app->cfg.sched_dirs;
    case PM_KIND_IO:    return o->app->cfg.iox_dirs;
    case PM_KIND_CACHE: return o->app->cfg.cax_dirs;
    default:            return NULL;
    }
}

static const gchar *loader_prefix(PmObj *o)
{
    switch (o->kind) {
    case PM_KIND_CPU:   return "scx_";
    case PM_KIND_IO:    return "iox_";
    case PM_KIND_CACHE: return "cax_";
    default:            return NULL;
    }
}

static gchar *loader_find_exe(PmObj *o, const gchar *strategy)
{
    const gchar *prefix = loader_prefix(o);
    gchar **dirs, **d, *found = NULL;

    if (!prefix || !g_str_has_prefix(strategy, prefix))
        return NULL;
    dirs = g_strsplit(loader_dirs(o), ":", 0);
    for (d = dirs; *d; d++) {
        gchar *p;

        g_strstrip(*d);
        if (!**d)
            continue;
        p = g_build_filename(*d, strategy, NULL);
        if (g_file_test(p, G_FILE_TEST_IS_EXECUTABLE) &&
            !g_file_test(p, G_FILE_TEST_IS_DIR)) {
            found = p;
            break;
        }
        g_free(p);
    }
    g_strfreev(dirs);
    return found;
}

/* free the switch bookkeeping of a settled operation */
static void loader_op_clear(SysLoader *c)
{
    g_free(c->switch_target);
    c->switch_target = NULL;
    g_free(c->rollback);
    c->rollback = NULL;
    g_strfreev(c->rollback_params);
    c->rollback_params = NULL;
    c->rolling_back = FALSE;
    g_clear_error(&c->switch_error);
}

/* The relaunch of the previous strategy failed too: report both
 * failures honestly.  The object ends with no strategy running (the
 * StrategyChanged("") unload follows done() below, matching the usual
 * failed-then-unloaded signal order). */
static void loader_rollback_finish(PmObj *o, GError *rollback_error)
{
    SysLoader *c = o->priv;
    gboolean had_policy = o->current && *o->current;
    gchar *target = g_strdup(c->switch_target);
    gchar *old = g_strdup(c->rollback);
    GError *e;

    e = g_error_new(PM_ERROR, c->switch_error ? c->switch_error->code
                                              : PM_ERR_FAILED,
                    "switch to '%s' failed: %s; restoring previous strategy "
                    "'%s' also failed: %s; no strategy is running",
                    target ? target : "?",
                    c->switch_error ? c->switch_error->message : "?",
                    old ? old : "?",
                    rollback_error->message);
    pm_obj_set_status_message(o, N_("Switch to %s failed: %s; restoring %s also failed: %s; no strategy is running"),
                              target ? target : "?",
                              c->switch_error ? c->switch_error->message : "?",
                              old ? old : "?",
                              rollback_error->message);
    loader_op_clear(c);
    loader_cap_release(c);
    c->busy = FALSE;
    g_free(c->pending);
    c->pending = NULL;
    g_strfreev(c->pending_params);
    c->pending_params = NULL;
    c->done(o->app, o, "", NULL, e, c->done_ud);
    if (had_policy)
        pm_obj_set_current(o, "", NULL);
    /* state.ini records what is running, and nothing runs after a
     * rollback that failed twice: the file follows the runtime to an
     * empty strategy.  Leaving the old record in place would make the
     * next start silently bring the strategy back, while this very
     * operation told the user that no strategy is running.  A failing
     * restore reports its failure through the startup recovery. */
    pm_app_persist_state(o->app);
    g_free(target);
    g_free(old);
    g_error_free(rollback_error);
}

static void loader_fail(PmObj *o, GError *error)
{
    SysLoader *c = o->priv;
    gboolean had_policy = o->current && *o->current;

    if (c->confirm_id) {
        g_source_remove(c->confirm_id);
        c->confirm_id = 0;
    }
    /* A switch whose target loader failed to come up relaunches the
     * strategy that was running when the operation started (same name
     * and params, no second authorization: the relaunch is part of the
     * operation the caller already asked for).  The operation completes
     * only after the relaunch settled, so the in-progress guard and the
     * method reply cover the whole rollback. */
    if (c->rollback && !c->rolling_back) {
        c->switch_error = error;   /* takes ownership */
        c->rolling_back = TRUE;
        g_free(c->pending);
        c->pending = g_strdup(c->rollback);
        g_strfreev(c->pending_params);
        c->pending_params = g_strdupv(c->rollback_params);
        loader_spawn(o);
        return;
    }
    if (c->rolling_back) {
        /* the relaunch itself failed: nothing will be running */
        loader_rollback_finish(o, error);
        return;
    }
    /* the loader that failed is gone (or being forced down and its
     * output already went into the composed reason): the capture has no
     * owner past this point */
    loader_cap_release(c);
    c->busy = FALSE;
    g_free(c->pending);
    c->pending = NULL;
    g_strfreev(c->pending_params);
    c->pending_params = NULL;
    pm_obj_set_status_message(o, N_("Strategy '%s' failed: %s"),
                              c->switch_target ? c->switch_target : "?",
                              error->message);
    loader_op_clear(c);
    /* the failure signal goes out first (via done()); only then the
     * unmount of the stopped previous strategy as StrategyChanged("") —
     * front ends key their failure notice on StrategyFailed and must
     * not see it erased by the unmount in the same round.  A CPU
     * scheduler recorded as "unknown" was never signalled by this
     * daemon, so it is still running: unmounting it would be false. */
    c->done(o->app, o, "", NULL, error, c->done_ud);
    if (had_policy && g_strcmp0(o->current, "unknown") != 0)
        pm_obj_set_current(o, "", NULL);
}

/* ---------------- loader child watches ---------------- */

/* A g_subprocess_wait callback has no cancellable source id: the
 * watch fires whenever the child exits, possibly after the daemon has
 * torn the loader state down.  Every armed watch is registered here so
 * shutdown can retire the watches of the loaders it frees; a retired
 * callback only reaps the child and releases the record. */
typedef struct {
    PmObj   *o;        /* borrowed; dereferenced only when not retired */
    gboolean retired;  /* set by shutdown once o->priv is about to go */
} SysWatch;

static GPtrArray *sys_watches;   /* SysWatch, lazily created */

static SysWatch *sys_watch_add(PmObj *o)
{
    SysWatch *w = g_new(SysWatch, 1);

    w->o = o;
    w->retired = FALSE;
    if (!sys_watches)
        sys_watches = g_ptr_array_new();
    g_ptr_array_add(sys_watches, w);
    return w;
}

static void sys_watch_unregister(SysWatch *w)
{
    if (sys_watches)
        g_ptr_array_remove(sys_watches, w);
}

/* invalidate the watches of a loader object whose private state is
 * about to be freed */
static void sys_watch_retire(PmObj *o)
{
    guint i;

    if (!sys_watches)
        return;
    for (i = 0; i < sys_watches->len; i++) {
        SysWatch *w = g_ptr_array_index(sys_watches, i);

        if (w->o == o)
            w->retired = TRUE;
    }
}

/* ---------------- loader output capture file ----------------
 *
 * Both the stdout and the stderr of every spawned loader are attached
 * to one anonymous capture file, created fresh for each spawn with
 * memfd_create(2) and immediately made unreachable on the filesystem:
 * the file lives only as long as some fd references it, so there is no
 * cleanup path and no name a loader could clobber.  Both streams go in
 * because sched_ext loaders split their output: the Rust ones log
 * through tracing on stdout (verification warnings, libbpf errors —
 * including the lines that name the root cause) and only the final
 * anyhow error lands on stderr, so a stderr-only capture would lose
 * exactly the lines a failure reason needs.  Capturing both keeps the
 * full chronology; C loaders keep their usual libc buffering (stdout
 * is fully buffered on a regular file just as it was on the inherited
 * journal stream).  memfd_create is used instead of O_TMPFILE because
 * it works on every filesystem (O_TMPFILE needs explicit filesystem
 * support) and sched_ext-capable kernels always provide it; if it ever
 * fails the spawn fails loudly — running without a capture would
 * silently degrade failure reasons and logging.
 *
 * The child's write ends and the daemon's handle are dup()s of the
 * same open file description, so they share one file offset state: the
 * write ends carry O_APPEND (the flag lives on the open file
 * description), which forces every write from either descriptor to the
 * current end of file — the two streams interleave in write order, and
 * truncation cannot punch holes into the file.  The daemon handle is
 * only ever used for pread() and ftruncate(), to which O_APPEND is
 * irrelevant.
 *
 * Two things read the file, both from the main loop:
 *   * failure reasons — when the loader must be reported as failed, the
 *     last STDERR_TAIL_BYTES are read back.  The child's writes are
 *     complete before it exits, so the report can happen as soon as
 *     the death is observed; there is no EOF wait, which also means a
 *     grandchild holding a write end can no longer stall an operation.
 *   * log forwarding — a 1 s timer hands newly written output to the
 *     daemon's log, line by line and sanitized, capped per callback;
 *     once the file outgrew twice the forwarding cap it is compacted
 *     to its last STDERR_TAIL_BYTES (see loader_cap_forward_cb), so
 *     the size stays bounded and a death that needs the loader's own
 *     last lines always finds them.
 *
 * A loader inherited from a previous daemon is adopted together with
 * its capture file by reopening /proc/<pid>/fd/2 (both of the child's
 * write ends are dups of that one file, so fd 2 identifies it); see
 * loader_cap_adopt.  Each loader holds exactly one fd and one timer;
 * both are released when the loader stops or the daemon tears down.
 * Boundary: after the release the daemon can no longer compact the
 * file — a loader that leaves behind a child holding a write end keeps
 * growing the anonymous file with its output until that child exits. */

static void loader_cap_forward_lines(SysLoader *c, const gchar *buf,
                                     gsize len, gint64 skipped);

static gint loader_cap_file_create(GError **error)
{
    gint fd = memfd_create("schedmgrd-loader-output", MFD_CLOEXEC);

    if (fd >= 0 && fchmod(fd, 0600) != 0) {
        gint saved = errno;

        close(fd);
        fd = -1;
        errno = saved;
    }
    if (fd < 0)
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "cannot create the loader output capture file: %s",
                    g_strerror(errno));
    return fd;
}

/* hand whatever the loader printed since the last forwarding tick to
 * the log; a loader that stops (or dies) within the forwarding period
 * would otherwise take its output to the grave — a switch, for
 * instance, stops the old loader long before its first tick */
static void loader_cap_flush(SysLoader *c)
{
    struct stat st;
    gint64 size, avail, start, skipped = 0;
    gsize want, got = 0;
    gchar *buf;

    if (c->cap_fd < 0 || fstat(c->cap_fd, &st) != 0 ||
        (size = (gint64)st.st_size) <= c->cap_forwarded)
        return;
    avail = size - c->cap_forwarded;
    start = c->cap_forwarded;
    if (avail > (gint64)STDERR_FORWARD_MAX) {
        start = size - (gint64)STDERR_FORWARD_MAX;
        skipped = avail - (gint64)STDERR_FORWARD_MAX;
    }
    want = (gsize)(size - start);
    buf = g_malloc(want);
    while (got < want) {
        gssize chunk = (gssize)(want - got);
        gssize n = pread(c->cap_fd, buf + got, (gsize)chunk,
                         start + (gint64)got);

        if (n <= 0)
            break;
        got += (gsize)n;
    }
    loader_cap_forward_lines(c, buf, got, skipped);
    g_free(buf);
}

/* release the capture of a loader that stopped or is being torn down:
 * the forwarding timer is removed, the unforwarded output goes to the
 * log and the fd is closed — no timer source and no fd survive the
 * loader */
static void loader_cap_release(SysLoader *c)
{
    if (c->forward_id) {
        g_source_remove(c->forward_id);
        c->forward_id = 0;
    }
    if (c->cap_fd >= 0) {
        loader_cap_flush(c);
        close(c->cap_fd);
        c->cap_fd = -1;
    }
    c->cap_forwarded = 0;
    g_free(c->cap_strategy);
    c->cap_strategy = NULL;
}

static gboolean loader_cap_forward_cb(gpointer ud);

/* arm a fresh capture for a spawned loader (releasing any previous one
 * first — a capture belongs to exactly one loader run) */
static void loader_cap_start(PmObj *o, gint cap_fd, const gchar *strategy)
{
    SysLoader *c = o->priv;

    loader_cap_release(c);
    c->cap_fd = cap_fd;
    c->cap_forwarded = 0;
    c->cap_strategy = g_strdup(strategy);
    c->forward_id = g_timeout_add(STDERR_FORWARD_MS, loader_cap_forward_cb, o);
}

/* adopt the capture file of a loader inherited from a previous daemon:
 * reopen the child's fd 2 through /proc read-write (both of its write
 * ends are dups of the one capture file), so failure reasons and
 * log forwarding keep working for the adopted loader.  Only an
 * anonymous file is reattached — regular but with no link count at all
 * (a memfd's fstat result).  This daemon bounds the capture by
 * truncating it, which is only acceptable for a file that has no path
 * name anywhere: a loader started by hand with its output redirected
 * to a named file would lose that file's contents to the first
 * forwarding tick.  Anything else — a named redirect, a pipe, a
 * socket — is simply not adopted: the loader keeps running normally,
 * just without a capture.  Capability detection, not an error. */
static void loader_cap_adopt(PmObj *o, pid_t pid, const gchar *strategy)
{
    gchar *path;
    gint fd;
    struct stat st;

    if (pid <= 0)
        return;
    path = g_strdup_printf("/proc/%ld/fd/2", (long)pid);
    fd = open(path, O_RDWR | O_CLOEXEC);
    g_free(path);
    if (fd < 0)
        return;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) || st.st_nlink != 0) {
        close(fd);
        return;
    }
    loader_cap_start(o, fd, strategy);
}

/* read the last STDERR_TAIL_BYTES of the capture file into buf (which
 * must hold STDERR_TAIL_BYTES + 1 bytes) and NUL-terminate; returns the
 * byte count */
static gsize loader_cap_read_tail(SysLoader *c, gchar *buf)
{
    struct stat st;
    gsize want, got = 0;
    gint64 start;

    if (c->cap_fd < 0 || fstat(c->cap_fd, &st) != 0 || st.st_size <= 0)
        return 0;
    if (st.st_size >= (gint64)STDERR_TAIL_BYTES) {
        want = STDERR_TAIL_BYTES;
        start = st.st_size - STDERR_TAIL_BYTES;
    } else {
        want = (gsize)st.st_size;
        start = 0;
    }
    while (got < want) {
        gssize chunk = (gssize)(want - got);
        gssize n;

        if (chunk <= 0)
            break;
        n = pread(c->cap_fd, buf + got, (gsize)chunk, start + (gint64)got);
        if (n <= 0)
            break;
        got += (gsize)n;
    }
    buf[got] = '\0';
    return got;
}

/* the failure reason quotes the loader's own last lines when it printed
 * anything; the summary is sanitized, so the composed message is always
 * valid UTF-8 (base is consumed) */
static GError *loader_error_with_tail(SysLoader *c, gchar *base)
{
    gchar tail[STDERR_TAIL_BYTES + 1];
    GError *e;
    gchar *summary = NULL;

    if (loader_cap_read_tail(c, tail) > 0)
        summary = pm_loader_failure_summary(tail);
    if (summary && *summary)
        e = g_error_new(PM_ERROR, PM_ERR_FAILED, "%s: %s", base, summary);
    else
        e = g_error_new(PM_ERROR, PM_ERR_FAILED, "%s", base);
    g_free(summary);
    g_free(base);
    return e;
}

/* forward the loader's new output to the daemon's own stderr (under
 * systemd: the journal, which keeps loader output visible there — the
 * loader lines now appear under the schedmgrd identity with the
 * strategy name as prefix, where the inherited-descriptor days showed
 * them under the loader's own pid).  Every line is sanitized before it
 * reaches the log function; a backlog beyond STDERR_FORWARD_MAX is
 * skipped with one explanatory line. */
static void loader_cap_forward_lines(SysLoader *c, const gchar *buf,
                                     gsize len, gint64 skipped)
{
    const gchar *p = buf, *end = buf + len;
    const gchar *name = c->cap_strategy ? c->cap_strategy : "?";

    if (skipped > 0)
        g_message("schedmgrd: %s: %lld bytes of earlier output skipped",
                  name, (long long)skipped);
    while (p < end) {
        const gchar *nl = memchr(p, '\n', (gsize)(end - p));
        const gchar *line_end = nl ? nl : end;
        gchar *line = g_strndup(p, (gsize)(line_end - p));
        gchar *clean = pm_utf8_sanitize(line, (gssize)(line_end - p));

        g_free(line);
        g_strstrip(clean);
        if (*clean)
            g_message("schedmgrd: %s: %s", name, clean);
        g_free(clean);
        p = nl ? nl + 1 : end;
    }
}

static gboolean loader_cap_forward_cb(gpointer ud)
{
    PmObj *o = ud;
    SysLoader *c = o->priv;
    struct stat st;

    if (c->cap_fd < 0)
        return G_SOURCE_REMOVE;   /* released while the id was armed */
    if (fstat(c->cap_fd, &st) != 0 || st.st_size <= c->cap_forwarded)
        return G_SOURCE_CONTINUE;
    {
        gint64 size = (gint64)st.st_size;
        gint64 avail = size - c->cap_forwarded;
        gint64 start = c->cap_forwarded;
        gint64 skipped = 0;
        gsize want, got = 0;
        gchar *buf;

        if (avail > (gint64)STDERR_FORWARD_MAX) {
            start = size - (gint64)STDERR_FORWARD_MAX;
            skipped = avail - (gint64)STDERR_FORWARD_MAX;
        }
        want = (gsize)(size - start);
        buf = g_malloc(want);
        while (got < want) {
            gssize n = pread(c->cap_fd, buf + got, want - got,
                             start + (gint64)got);

            if (n <= 0)
                break;
            got += (gsize)n;
        }
        loader_cap_forward_lines(c, buf, got, skipped);
        g_free(buf);
        /* Everything forwarded above now sits behind the forward
         * position.  Compaction: once the file outgrew twice the
         * forwarding cap, move its last STDERR_TAIL_BYTES to offset 0
         * and truncate behind them.  That keeps the size bounded (well
         * under 128 KiB) while the loader's most recent output stays
         * readable at all times — an adopted loader's death check runs
         * on the same 1 s beat as this timer, and truncating to empty
         * would make that check read an empty file every single time,
         * losing the loader's own last lines from the failure reason.
         * The tail must not be written through the capture fd itself:
         * O_APPEND lives on the shared open file description and would
         * force the pwrite to the end of file, and stripping the flag
         * here would strip it from the child's write ends too.  A
         * throw-away /proc/self/fd reopen hands back a fresh open file
         * description of the same file without O_APPEND, and is closed
         * right away.  Bytes written between the pread above and this
         * compaction are cut away with the rest — the copytruncate
         * trade-off, whose window is now just the compaction step: two
         * adjacent syscalls inside one main-loop callback, affecting
         * log forwarding only; failure reasons read the file in the
         * death-classification callbacks, which never run concurrently
         * with this timer. */
        if (size > (gint64)(2 * STDERR_FORWARD_MAX)) {
            gchar tail[STDERR_TAIL_BYTES + 1];
            gsize tail_len = loader_cap_read_tail(c, tail);
            gchar *rw_path;
            gint rw_fd;

            if (tail_len == 0)
                return G_SOURCE_CONTINUE;
            rw_path = g_strdup_printf("/proc/self/fd/%d", c->cap_fd);
            rw_fd = open(rw_path, O_RDWR | O_CLOEXEC);
            g_free(rw_path);
            if (rw_fd < 0 ||
                pwrite(rw_fd, tail, tail_len, 0) != (gssize)tail_len ||
                ftruncate(rw_fd, (off_t)tail_len) != 0) {
                /* cannot happen for a self-managed memfd; reported
                 * loudly if it ever does: stop the forwarding instead
                 * of letting the file grow unbounded */
                g_warning("schedmgrd: cannot compact the output capture "
                          "file of %s: %s",
                          c->cap_strategy ? c->cap_strategy : "?",
                          g_strerror(errno));
                if (rw_fd >= 0)
                    close(rw_fd);
                loader_cap_release(c);
                return G_SOURCE_REMOVE;
            }
            close(rw_fd);
            c->cap_forwarded = (gint64)tail_len;
        } else {
            /* no compaction: the file keeps everything, and the forward
             * position moves to what was just handed to the log so the
             * next tick reads only the writes that happened since */
            c->cap_forwarded = size;
        }
    }
    return G_SOURCE_CONTINUE;
}

/* poll the confirmation state every CONFIRM_POLL_MS: a loader that
 * enabled (and lives) confirms at the first poll past its startup, one
 * that stays unenabled until the deadline is taken down as stuck, and
 * one that dies inside the window is reported by its reaper */
/* Report an apply as failed inside the confirmation window and take
 * the loader down (base text is consumed; the loader's own last output
 * is appended).  Shared by the deadline and the unload detection. */
static void loader_confirm_fail(PmObj *o, SysLoader *c, gchar *base)
{
    GError *e;

    c->confirm_id = 0;
    e = loader_error_with_tail(c, base);
    if (c->proc && !c->wait_done)
        g_subprocess_force_exit(c->proc);
    loader_fail(o, e);
}

static gboolean loader_confirm_cb(gpointer ud)
{
    PmObj *o = ud;
    SysLoader *c = o->priv;
    gboolean alive = c->proc && !c->wait_done;
    gboolean enabled = TRUE;

    if (!alive) {
        /* died inside the window: the reaper armed the failure report */
        c->confirm_id = 0;
        return G_SOURCE_REMOVE;
    }
    if (c->check_sched_ext) {
        gchar *state = sys_sched_ext_state();

        enabled = state && g_strcmp0(state, "enabled") == 0;
        /* A scheduler the kernel enabled and then unloaded again during
         * startup is a failure right now — waiting out the deadline
         * would keep a dead scheduler "loading" for 30 s.  The kernel
         * bumps enable_seq only when an enable completes, so sequence
         * past the spawn-time baseline together with any state but
         * "enabled" means the enable completed and the scheduler is
         * gone; two consecutive polls confirm it (a single one could
         * straddle the sysfs reads around the enable completion).
         * Kernels without enable_seq, unreadable attributes and read
         * failures reset the strike count and keep the plain deadline
         * behaviour.  A loader that exits before confirmation is
         * reported by its reaper first, ahead of this detection. */
        if (c->seq_tracked) {
            gint64 seq;

            if (state && sys_read_enable_seq(&seq) &&
                seq > c->seq_base &&
                g_strcmp0(state, "enabled") != 0) {
                if (++c->unload_strikes >= 2) {
                    g_free(state);
                    loader_confirm_fail(o, c,
                            g_strdup("sched_ext enabled the scheduler "
                                     "but unloaded it again during "
                                     "startup"));
                    return G_SOURCE_REMOVE;
                }
            } else {
                c->unload_strikes = 0;
            }
        }
        g_free(state);
    }
    if (enabled) {
        gchar *strategy = c->pending;
        gchar **params = c->pending_params;

        c->confirm_id = 0;
        c->pending = NULL;
        c->pending_params = NULL;
        if (c->rolling_back) {
            /* the relaunch of the previous strategy confirmed: the
             * object runs that strategy again.  The operation still
             * fails — its failure signal is emitted only after the
             * restoration state signals, so front ends that clear a
             * failure notice on a non-empty StrategyChanged see the
             * restoration first and keep the notice visible. */
            gchar *target = g_strdup(c->switch_target);
            const gchar *old_msg = c->switch_error
                                       ? c->switch_error->message : "?";
            PmErrCode code = c->switch_error ? c->switch_error->code
                                             : PM_ERR_FAILED;
            GError *e;

            g_free(o->last_ok);
            o->last_ok = g_strdup(strategy);
            g_strfreev(o->last_ok_params);
            o->last_ok_params = g_strdupv(params);
            pm_obj_set_current(o, strategy, params);   /* takes ownership */
            pm_app_persist_state(o->app);
            pm_obj_set_status_message(o, N_("Switch to %s failed: %s; previous strategy %s is running again"),
                                      target, old_msg, strategy);
            e = g_error_new(PM_ERROR, code,
                            "switch to '%s' failed: %s; previous strategy "
                            "'%s' was restored", target, old_msg, strategy);
            loader_op_clear(c);
            c->busy = FALSE;
            c->done(o->app, o, "", NULL, e, c->done_ud);
            g_free(strategy);
            g_free(target);
            return G_SOURCE_REMOVE;
        }
        c->busy = FALSE;
        loader_op_clear(c);
        c->done(o->app, o, strategy, params, NULL, c->done_ud);
        g_free(strategy);       /* params ownership moved into done() */
        return G_SOURCE_REMOVE;
    }

    /* the loader is alive but still not confirmed: keep polling until
     * the deadline, then take what it printed so far into the reason
     * and take it down */
    if (g_get_monotonic_time() < c->confirm_deadline)
        return G_SOURCE_CONTINUE;
    loader_confirm_fail(o, c,
            g_strdup_printf("sched_ext did not report 'enabled' "
                            "within %ds", CONFIRM_MS / 1000));
    return G_SOURCE_REMOVE;
}

/* reaper of every spawned loader: classifies the exit — confirmation
 * death, stop-phase exit, unexpected death of a running loader or clean
 * self-exit — and routes the report accordingly */
static void loader_wait_cb(GObject *source, GAsyncResult *res, gpointer ud)
{
    SysWatch *w = ud;
    GSubprocess *p = G_SUBPROCESS(source);

    g_subprocess_wait_finish(p, res, NULL);
    sys_watch_unregister(w);
    if (w->retired) {
        /* the daemon already freed the loader state this watch belonged
         * to: reap the child and stop here */
        g_free(w);
        return;
    }
    {
        PmObj *o = w->o;
        SysLoader *c = o->priv;
        gboolean signaled;
        gint code;

        if (c->proc != p) {
            g_free(w);
            return;             /* stale watch of an already-replaced child */
        }
        c->wait_done = TRUE;
        signaled = g_subprocess_get_if_signaled(p);
        code = signaled ? (gint)g_subprocess_get_term_sig(p)
                        : g_subprocess_get_exit_status(p);
        g_clear_object(&c->proc);

        if (c->confirm_id) {    /* died inside the confirmation window */
            gchar *base;

            g_source_remove(c->confirm_id);
            c->confirm_id = 0;
            base = g_strdup_printf("strategy process exited before "
                                   "confirmation (%s %d)",
                                   signaled ? "killed by signal"
                                            : "exit status",
                                   code);
            /* the child's writes are complete by the time the
             * death is observed: report immediately with its own last
             * lines, no EOF wait */
            loader_fail(o, loader_error_with_tail(c, base));
        } else if (c->busy) {
            /* stop phase: the step poll continues */
        } else if (signaled || code != 0) {
            gchar *base = g_strdup_printf(
                "strategy process exited unexpectedly (%s %d)",
                signaled ? "killed by signal" : "exit status", code);
            GError *e = loader_error_with_tail(c, base);

            /* unexpected death of a confirmed, running loader; an
             * object that no longer records a running strategy (it was
             * already unloaded or replaced) needs no report */
            if (o->current && *o->current) {
                loader_cap_release(c);
                pm_obj_report_failure(o, o->current, e->message);
            }
            g_error_free(e);
        } else {
            /* clean exit: the loader stopped itself */
            loader_cap_release(c);
            pm_obj_set_current(o, "", NULL);
            pm_app_persist_state(o->app);
        }
    }
    g_free(w);
}

static gboolean loader_adopted_watch_cb(gpointer ud)
{
    PmObj *o = ud;
    SysLoader *c = o->priv;

    if (c->adopted_pid <= 0) {
        c->watch_id = 0;
        return G_SOURCE_REMOVE;
    }
    if (kill(c->adopted_pid, 0) == -1 && errno == ESRCH) {
        c->watch_id = 0;
        c->adopted_pid = 0;
        if (o->current && *o->current) {
            GError *e = loader_error_with_tail(
                c, g_strdup("strategy process (adopted pid) exited "
                            "unexpectedly"));

            loader_cap_release(c);
            pm_obj_report_failure(o, o->current, e->message);
            g_error_free(e);
        } else {
            loader_cap_release(c);
            pm_obj_set_current(o, "", NULL);
        }
        return G_SOURCE_REMOVE;
    }
    return G_SOURCE_CONTINUE;
}

static void loader_spawn(PmObj *o)
{
    SysLoader *c = o->priv;
    const gchar *strategy = c->pending;
    gchar **params = c->pending_params;
    gchar *exe = loader_find_exe(o, strategy);
    GPtrArray *argv;
    SysWatch *w_new_watch;
    GSubprocessLauncher *launcher;
    gint cap_fd = -1, err_fd = -1, out_fd = -1;
    GError *e = NULL;
    gint i;

    if (!exe) {
        loader_fail(o, g_error_new(PM_ERROR, PM_ERR_NO_SUCH_STRATEGY,
                                   "no such strategy: %s", strategy));
        return;
    }
    argv = g_ptr_array_new_with_free_func(g_free);
    g_ptr_array_add(argv, exe);   /* array takes ownership */
    if (o->kind == PM_KIND_CACHE) {
        /* `cax_X -c <cgroup> [-w <WatchDir>]`; params are
         * appended after and may override -w (last one wins) */
        g_ptr_array_add(argv, g_strdup("-c"));
        g_ptr_array_add(argv, g_strdup(o->app->cfg.cache_cgroup));
        if (o->app->cfg.cache_watch_dir && *o->app->cfg.cache_watch_dir) {
            g_ptr_array_add(argv, g_strdup("-w"));
            g_ptr_array_add(argv, g_strdup(o->app->cfg.cache_watch_dir));
        }
    }
    for (i = 0; params && params[i]; i++)
        g_ptr_array_add(argv, g_strdup(params[i]));
    g_ptr_array_add(argv, NULL);

    /* Both stdout and stderr go into the anonymous capture file: the
     * child receives one dup of the daemon's handle per stream, with
     * O_APPEND set on the shared open file description (see the capture
     * section above), so writes from the two descriptors interleave at
     * the end of file in write order.  The daemon keeps its own handle
     * for reading back and shrinking the file.  The dup'ed descriptors
     * become property of the launcher; the capture fd never leaves
     * this function's ownership. */
    cap_fd = loader_cap_file_create(&e);
    if (cap_fd >= 0) {
        out_fd = fcntl(cap_fd, F_DUPFD_CLOEXEC, 0);

        if (out_fd >= 0) {
            fcntl(out_fd, F_SETFL, O_APPEND);   /* shared OFD flag */
            err_fd = fcntl(cap_fd, F_DUPFD_CLOEXEC, 0);
        }
        if (out_fd < 0 || err_fd < 0) {
            g_clear_error(&e);
            g_set_error(&e, PM_ERROR, PM_ERR_FAILED,
                        "cannot duplicate the output capture fd: %s",
                        g_strerror(errno));
            if (err_fd >= 0)
                close(err_fd);
            if (out_fd >= 0)
                close(out_fd);
            close(cap_fd);
            cap_fd = -1;
        }
    }
    if (cap_fd < 0) {
        GError *err;

        g_ptr_array_free(argv, TRUE);
        err = g_error_new(PM_ERROR, PM_ERR_FAILED,
                          "failed to prepare %s output capture: %s",
                          strategy, e ? e->message : "unknown error");
        g_clear_error(&e);
        loader_fail(o, err);
        return;
    }
    launcher = g_subprocess_launcher_new(G_SUBPROCESS_FLAGS_NONE);
    g_subprocess_launcher_take_stdout_fd(launcher, out_fd);
    g_subprocess_launcher_take_stderr_fd(launcher, err_fd);
    /* A rollback spawn arrives while the stuck loader of the failed
     * apply is still on its way out: drop the old reference here so the
     * object is freed.  The old loader's reaper watch stays registered
     * and classifies its callback as stale (its subprocess is no longer
     * the current one), so the new loader is never touched by it. */
    g_clear_object(&c->proc);
    c->proc = g_subprocess_launcher_spawnv(
        launcher, (const gchar *const *)argv->pdata, &e);
    g_object_unref(launcher);   /* closes the taken fds it kept */
    g_ptr_array_free(argv, TRUE);
    c->wait_done = FALSE;
    if (!c->proc) {
        GError *err = g_error_new(PM_ERROR, PM_ERR_FAILED,
                                  "failed to spawn %s: %s", strategy,
                                  e ? e->message : "unknown error");
        g_clear_error(&e);
        close(cap_fd);
        loader_fail(o, err);
        return;
    }
    /* the capture file collects the loader's output (failure reasons +
     * periodic log forwarding) and the confirmation window starts */
    loader_cap_start(o, cap_fd, strategy);
    /* child watch: reports SIGKILL / abnormal exits while the loader
     * runs or is being stopped */
    w_new_watch = sys_watch_add(o);
    g_subprocess_wait_async(c->proc, NULL, loader_wait_cb, w_new_watch);
    c->confirm_deadline = g_get_monotonic_time() + CONFIRM_MS * 1000;
    /* baseline of the kernel-side enable sequence for the unload
     * detection; only the CPU domain runs a sched_ext scheduler */
    c->unload_strikes = 0;
    c->seq_tracked = c->check_sched_ext && sys_read_enable_seq(&c->seq_base);
    c->confirm_id = g_timeout_add(CONFIRM_POLL_MS, loader_confirm_cb, o);
}

/* the previous loader is gone (or there was none): finish the stop,
 * then either complete (pure stop / "none") or spawn the pending one */
static void loader_stop_done(PmObj *o)
{
    SysLoader *c = o->priv;

    if (c->step_id) {
        g_source_remove(c->step_id);
        c->step_id = 0;
    }
    g_clear_object(&c->proc);
    c->adopted_pid = 0;
    if (c->watch_id) {
        g_source_remove(c->watch_id);
        c->watch_id = 0;
    }
    /* the loader that was being stopped is gone: its capture belongs to
     * that loader run and ends here (a follow-up spawn arms a new one) */
    loader_cap_release(c);

    if (!c->pending || !*c->pending || g_strcmp0(c->pending, "none") == 0) {
        /* pure stop, or an apply of "none": both end with no loader
         * running and are confirmed as "no strategy active" */
        g_free(c->pending);
        c->pending = NULL;
        g_strfreev(c->pending_params);
        c->pending_params = NULL;
        c->busy = FALSE;
        loader_op_clear(c);
        c->done(o->app, o, "", NULL, NULL, c->done_ud);
        return;
    }
    loader_spawn(o);
}

static gboolean loader_step_cb(gpointer ud)
{
    PmObj *o = ud;
    SysLoader *c = o->priv;
    gboolean exited = FALSE;

    if (c->proc)
        exited = c->wait_done;  /* the wait callback owns exit detection */
    else if (c->adopted_pid > 0) {
        if (kill(c->adopted_pid, 0) == -1 && errno == ESRCH)
            exited = TRUE;
    } else
        exited = TRUE;

    if (!exited && g_get_monotonic_time() >= c->stop_deadline) {
        if (!c->kill_sent) {
            if (c->proc)
                g_subprocess_send_signal(c->proc, SIGKILL);
            else if (c->adopted_pid > 0)
                kill(c->adopted_pid, SIGKILL);
            c->kill_sent = TRUE;
            c->stop_deadline += G_USEC_PER_SEC;
        } else {
            exited = TRUE; /* give up waiting; nothing more we can do */
        }
    }
    if (exited) {
        c->step_id = 0;
        loader_stop_done(o);
        return G_SOURCE_REMOVE;
    }
    return G_SOURCE_CONTINUE;
}

static void loader_stop_old_start(PmObj *o)
{
    SysLoader *c = o->priv;

    if (c->watch_id) {
        g_source_remove(c->watch_id);
        c->watch_id = 0;
    }
    c->kill_sent = FALSE;
    c->stop_deadline = g_get_monotonic_time() + STOP_GRACE_USEC;

    if (c->proc)
        g_subprocess_send_signal(c->proc, SIGINT);
    else if (c->adopted_pid > 0)
        kill(c->adopted_pid, SIGINT);
    else if (o->current && *o->current &&
             g_strcmp0(o->current, "unknown") != 0) {
        /* loader adopted without a pid at cold start; find it */
        c->adopted_pid = sys_find_pid_of_loader(o->current);
        if (c->adopted_pid > 0)
            kill(c->adopted_pid, SIGINT);
        else {
            loader_stop_done(o);
            return;
        }
    } else {
        loader_stop_done(o);
        return;
    }
    c->step_id = g_timeout_add(STEP_MS, loader_step_cb, o);
}

static void loader_arm_adopted_watch(PmObj *o)
{
    SysLoader *c = o->priv;

    if (c->adopted_pid > 0 && !c->watch_id)
        c->watch_id = g_timeout_add(WATCH_MS, loader_adopted_watch_cb, o);
}

/* ---------------- cache_ext cgroup preparation ---------------- */

/* plain write(2): cgroupfs/sysfs do not support rename, so
 * g_file_set_contents cannot be used on them */
static gboolean write_sys_line(const gchar *path, const gchar *value,
                               GError **error)
{
    gint fd = g_open(path, O_WRONLY, 0);
    gsize len = strlen(value);
    gssize n;

    if (fd < 0) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "cannot open %s for writing: %s", path,
                    g_strerror(errno));
        return FALSE;
    }
    n = write(fd, value, len);
    close(fd);
    if (n != (gssize)len) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED, "short write to %s: %s",
                    path, g_strerror(errno));
        return FALSE;
    }
    return TRUE;
}

/* ensure <dir>/cgroup.subtree_control lists "memory", enabling it via
 * "+memory" when needed */
static gboolean ensure_memory_controller(const gchar *dir, GError **error)
{
    gchar *path = g_build_filename(dir, "cgroup.subtree_control", NULL);
    gchar *buf = NULL;
    gchar **toks, **t;
    gboolean has = FALSE;

    if (!g_file_get_contents(path, &buf, NULL, NULL)) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "cannot read %s: %s", path, g_strerror(errno));
        g_free(path);
        return FALSE;
    }
    toks = g_strsplit_set(buf, " \t\r\n", -1);
    for (t = toks; *t; t++)
        if (g_strcmp0(*t, "memory") == 0) {
            has = TRUE;
            break;
        }
    g_strfreev(toks);
    g_free(buf);
    if (!has && !write_sys_line(path, "+memory", error)) {
        g_prefix_error(error, "cannot enable memory controller on %s: ",
                       dir);
        g_free(path);
        return FALSE;
    }
    g_free(path);
    return TRUE;
}

static gboolean sys_cache_ensure_cgroup(PmApp *app, GError **error)
{
    const gchar *cg = app->cfg.cache_cgroup;
    gchar *parent;
    gboolean ok;

    if (!pm_cache_cgroup_valid(cg)) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED,
                    "cache cgroup '%s' is invalid: the kernel requires the "
                    "cgroup name to start with 'cache_ext'", cg);
        return FALSE;
    }
    if (g_mkdir(cg, 0755) != 0 && errno != EEXIST) {
        g_set_error(error, PM_ERROR, PM_ERR_FAILED, "cannot create %s: %s",
                    cg, g_strerror(errno));
        return FALSE;
    }
    parent = g_path_get_dirname(cg);
    ok = ensure_memory_controller(parent, error) &&
         ensure_memory_controller(cg, error);
    g_free(parent);
    return ok;
}

/* ---------------- strategy discovery ---------------- */

/* The backend contributes the strategy ids it can actually run (scan
 * order, plus "none" where the domain has a no-policy entry); the catalog
 * decides their order and metadata. */
static void fill_catalog_strategies(PmApp *app, GPtrArray *out, PmSection sec,
                                    const gchar *dirs, const gchar *prefix,
                                    gboolean with_none)
{
    GPtrArray *names = pm_scan_prefix_exes(dirs, prefix);
    GPtrArray *ids = g_ptr_array_new();
    GPtrArray *l;
    guint i;

    if (with_none)
        g_ptr_array_add(ids, (gpointer)"none");
    for (i = 0; i < names->len; i++)
        g_ptr_array_add(ids, g_ptr_array_index(names, i));
    g_ptr_array_add(ids, NULL);

    l = pm_catalog_strategies(app->catalog, sec,
                              (const gchar *const *)ids->pdata);
    for (i = 0; i < l->len; i++)
        g_ptr_array_add(out, g_ptr_array_index(l, i));
    g_ptr_array_set_free_func(l, NULL);   /* entries moved into @out */
    g_ptr_array_free(l, TRUE);

    g_ptr_array_free(ids, TRUE);
    g_ptr_array_free(names, TRUE);
}

static void cpu_fill_strategies(PmApp *app, GPtrArray *out)
{
    fill_catalog_strategies(app, out, PM_SECTION_CPU, app->cfg.sched_dirs,
                            "scx_", TRUE);
}

/* ---------------- device apply (iox_*) with two-phase rollback ------- */

typedef struct {
    PmObj   *dev;
    gchar   *strategy;        /* owned; iox_X */
    gchar   *old_elevator;    /* owned; may be NULL/"" */
    gboolean started_global;  /* this op spawned the global loader */
    PmDoneFn done;
    gpointer ud;
} SysDevIoxOp;

static void sys_dev_iox_op_free(SysDevIoxOp *op)
{
    g_free(op->strategy);
    g_free(op->old_elevator);
    g_free(op);
}

static void sys_dev_iox_write(SysDevIoxOp *op)
{
    PmObj *dev = op->dev;
    gchar *path = pm_path_sched(PM_SYSFS_ROOT, dev->name);
    gchar *confirmed = NULL;
    GError *e = NULL;

    if (pm_write_scheduler_file(path, "scx_io", &confirmed, &e)) {
        g_free(confirmed);
        g_free(dev->raw);
        dev->raw = g_strdup("scx_io");
        g_free(path);
        op->done(dev->app, dev, op->strategy /* borrowed */, NULL, NULL,
                 op->ud);
        sys_dev_iox_op_free(op);
        return;
    }
    /* phase (b) failed: roll back — restore the earlier elevator and
     * stop the global loader this operation started (best effort;
     * a loader that ran before the switch was already terminated by it
     * and is not resurrected) */
    if (op->old_elevator && *op->old_elevator)
        pm_write_scheduler_file(path, op->old_elevator, NULL, NULL);
    if (op->started_global && dev->app->io)
        pm_backend_stop_async(dev->app->io, NULL);
    g_free(path);
    op->done(dev->app, dev, "", NULL, e, op->ud);
    sys_dev_iox_op_free(op);
}

static void sys_dev_iox_global_done(PmApp *app, PmObj *o, gboolean ok,
                                    gpointer ud)
{
    SysDevIoxOp *op = ud;

    (void)o;
    if (op->dev->dead) {
        /* the device was unplugged while the global loader was coming
         * up: still complete the caller's invocation (with the removed
         * object the error path is handled by the done callback) */
        op->done(app, op->dev, "", NULL,
                 g_error_new(PM_ERROR, PM_ERR_FAILED,
                             "device %s was removed during the operation",
                             op->dev->name),
                 op->ud);
        sys_dev_iox_op_free(op);
        return;
    }
    if (!ok) {
        GError *e = g_error_new(PM_ERROR, PM_ERR_FAILED,
                                "failed to start global IO policy '%s' "
                                "for device %s", op->strategy, op->dev->name);

        op->done(app, op->dev, "", NULL, e, op->ud);
        sys_dev_iox_op_free(op);
        return;
    }
    sys_dev_iox_write(op);
}

/* return the basename of argv[argn] from a NUL-separated /proc cmdline
 * buffer, or NULL when absent; points into buf (valid until buf frees) */
static const gchar *basename_of_arg(const gchar *buf, gsize len, guint argn)
{
    gsize off = 0;
    guint i;

    for (i = 0; i < argn; i++) {
        gsize l = strnlen(buf + off, len - off);

        off += l + 1;
        if (off >= len)
            return NULL;
    }
    if (strnlen(buf + off, len - off) == 0)
        return NULL;
    {
        const gchar *slash = strrchr(buf + off, '/');

        return slash ? slash + 1 : buf + off;
    }
}

/* find a process running exe_name; 0 if none. Matches the basename of
 * argv[0] (ELF loaders) and argv[1] (shebang scripts: the kernel execs
 * "/bin/sh <script>", so the loader name lands in argv[1]) */
static pid_t sys_find_pid_of_loader(const gchar *exe_name)
{
    GDir *d;
    const gchar *n;
    pid_t found = 0;

    d = g_dir_open("/proc", 0, NULL);
    if (!d)
        return 0;
    while ((n = g_dir_read_name(d)) && !found) {
        gchar *path, *buf = NULL;
        gsize len;
        pid_t pid;

        if (!g_ascii_isdigit(n[0]))
            continue;
        pid = (pid_t)g_ascii_strtoll(n, NULL, 10);
        if (pid == getpid())
            continue;
        path = g_build_filename("/proc", n, "cmdline", NULL);
        if (!g_file_get_contents(path, &buf, &len, NULL)) {
            g_free(path);
            continue;
        }
        g_free(path);
        if (len > 0 && buf[0]) {
            /* argv[0] */
            const gchar *base = basename_of_arg(buf, len, 0);

            if (base && g_strcmp0(base, exe_name) == 0) {
                found = pid;
            } else {
                /* argv[1] (shebang: "/bin/sh /path/to/loader") */
                base = basename_of_arg(buf, len, 1);
                if (base && g_strcmp0(base, exe_name) == 0)
                    found = pid;
            }
        }
        g_free(buf);
    }
    g_dir_close(d);
    return found;
}

/* ---------------- generic backend entry points ---------------- */

/* the one rejection both StopStrategy and ApplyStrategy("none") return
 * for a CPU scheduler this daemon did not start */
static GError *unknown_scheduler_error(void)
{
    return g_error_new(PM_ERROR, PM_ERR_FAILED,
                       "cannot stop: current scheduler is 'unknown' "
                       "(not started by schedmgrd)");
}

static void sys_apply(PmApp *app, PmObj *o, gchar *strategy,
                      gchar **params, PmDoneFn done, gpointer ud)
{
    if (o->kind == PM_KIND_DEVICE) {
        if (g_str_has_prefix(strategy, "iox_")) {
            /* combined device policy: ensure the global loader, then
             * switch this device to the scx_io elevator */
            gchar *path = pm_path_sched(PM_SYSFS_ROOT, o->name);
            gchar **names = NULL, *cur = NULL;
            gboolean has_scx_io = FALSE;
            SysDevIoxOp *op;

            if (pm_read_scheduler_file(path, &names, NULL, NULL)) {
                gint i;
                for (i = 0; names && names[i]; i++)
                    if (g_strcmp0(names[i], "scx_io") == 0) {
                        has_scx_io = TRUE;
                        break;
                    }
            }
            pm_read_scheduler_file(path, NULL, &cur, NULL);
            g_strfreev(names);
            if (!has_scx_io) {
                GError *e = g_error_new(PM_ERROR, PM_ERR_NOT_AVAILABLE,
                                        "kernel lacks iosched_ext "
                                        "(scx_io elevator) on %s", o->name);

                g_free(cur);
                g_free(path);
                g_free(strategy);
                g_strfreev(params);
                done(app, o, "", NULL, e, ud);
                return;
            }
            op = g_new0(SysDevIoxOp, 1);
            op->dev = o;
            op->strategy = strategy;        /* takes ownership */
            op->old_elevator = cur;
            op->done = done;
            op->ud = ud;
            g_free(path);
            if (app->io && g_strcmp0(app->io->current, strategy) == 0) {
                op->started_global = FALSE;
                sys_dev_iox_write(op);
            } else {
                op->started_global = TRUE;
                pm_backend_apply_async_notify(app->io, strategy, NULL,
                                              sys_dev_iox_global_done, op);
            }
            g_strfreev(params);   /* devices take no params (checked earlier) */
            return;
        }

        /* native elevator: write + bracket read-back confirmation */
        {
            gchar *path = pm_path_sched(PM_SYSFS_ROOT, o->name);
            gchar *confirmed = NULL;
            GError *e = NULL;

            if (pm_write_scheduler_file(path, strategy, &confirmed, &e)) {
                g_free(o->raw);
                o->raw = g_strdup(confirmed);
                done(app, o, confirmed, params, NULL, ud);   /* borrowed */
                g_free(confirmed);
            } else {
                g_strfreev(params);
                done(app, o, "", NULL, e, ud);
            }
            g_free(path);
            g_free(strategy);
            return;
        }
    }

    if (o->kind == PM_KIND_CPU || o->kind == PM_KIND_IO ||
        o->kind == PM_KIND_CACHE) {
        SysLoader *c = o->priv;

        if (o->kind == PM_KIND_CACHE &&
            g_strcmp0(strategy, "none") != 0) {
            /* only a cax loader spawn needs the cache_ext cgroup;
             * "none" unloads like StopStrategy and prepares nothing */
            GError *ce = NULL;

            if (!sys_cache_ensure_cgroup(app, &ce)) {
                g_strfreev(params);
                g_free(strategy);
                done(app, o, "", NULL, ce, ud);
                return;
            }
        }
        if (c->busy) {
            g_strfreev(params);
            g_free(strategy);
            done(app, o, "", NULL,
                 g_error_new(PM_ERROR, PM_ERR_FAILED,
                             "another strategy operation is in progress"),
                 ud);
            return;
        }
        /* applying "none" unloads like StopStrategy, so the same
         * "unknown" rejection applies: an external scheduler must not
         * be reported as unloaded */
        if (g_strcmp0(strategy, "none") == 0 &&
            pm_unload_rejected_unknown(o->kind, o->current)) {
            g_strfreev(params);
            g_free(strategy);
            done(app, o, "", NULL, unknown_scheduler_error(), ud);
            return;
        }
        c->busy = TRUE;
        c->done = done;
        c->done_ud = ud;
        c->pending = strategy;           /* takes ownership */
        c->pending_params = params;
        g_free(c->switch_target);
        c->switch_target =
            (strategy && *strategy && g_strcmp0(strategy, "none") != 0)
                ? g_strdup(strategy) : NULL;
        /* A switch over a running loader arms the rollback target: the
         * strategy (with its params) that ran when this operation
         * started — not last_ok, which can name an older generation.  A
         * CPU scheduler recorded as "unknown" was not started by this
         * daemon: it is never signalled here, so there is nothing to
         * relaunch and nothing that could be honestly restored. */
        g_free(c->rollback);
        g_strfreev(c->rollback_params);
        c->rollback = NULL;
        c->rollback_params = NULL;
        c->rolling_back = FALSE;
        g_clear_error(&c->switch_error);
        if (c->switch_target && o->current && *o->current &&
            g_strcmp0(o->current, "unknown") != 0) {
            c->rollback = g_strdup(o->current);
            c->rollback_params = g_strdupv(o->current_params);
        }
        loader_stop_old_start(o);
        return;
    }

    g_strfreev(params);
    g_free(strategy);
    done(app, o, "", NULL,
         g_error_new(PM_ERROR, PM_ERR_NOT_AVAILABLE,
                     "%s domain is not available", o->name), ud);
}

static void sys_stop(PmApp *app, PmObj *o, PmDoneFn done, gpointer ud)
{
    if (o->kind == PM_KIND_CPU || o->kind == PM_KIND_IO ||
        o->kind == PM_KIND_CACHE) {
        SysLoader *c = o->priv;

        if (c->busy) {
            done(app, o, "", NULL,
                 g_error_new(PM_ERROR, PM_ERR_FAILED,
                             "another strategy operation is in progress"),
                 ud);
            return;
        }
        /* a CPU scheduler recorded as "unknown" was not started by this
         * daemon and its loader pid is not known: refuse to stop rather
         * than pretend the stop succeeded */
        if (pm_unload_rejected_unknown(o->kind, o->current)) {
            done(app, o, "", NULL, unknown_scheduler_error(), ud);
            return;
        }
        c->busy = TRUE;
        c->done = done;
        c->done_ud = ud;
        c->pending = NULL;      /* pure stop */
        c->pending_params = NULL;
        g_free(c->switch_target);
        c->switch_target = NULL;
        loader_stop_old_start(o);
        return;
    }
    done(app, o, "", NULL,
         g_error_new(PM_ERROR, PM_ERR_NOT_SUPPORTED,
                     "cannot stop %s directly", o->name), ud);
}

static void sys_list(PmApp *app, PmObj *o, GPtrArray *out)
{
    switch (o->kind) {
    case PM_KIND_CPU:
        cpu_fill_strategies(app, out);
        break;
    case PM_KIND_IO:
        fill_catalog_strategies(app, out, PM_SECTION_IO, app->cfg.iox_dirs,
                                "iox_", TRUE);
        break;
    case PM_KIND_CACHE:
        fill_catalog_strategies(app, out, PM_SECTION_CACHE, app->cfg.cax_dirs,
                                "cax_", TRUE);
        break;
    case PM_KIND_DEVICE: {
        gchar *path = pm_path_sched(PM_SYSFS_ROOT, o->name);
        gchar **names = NULL;
        gchar *cur = NULL;
        GPtrArray *ids = g_ptr_array_new();
        GPtrArray *l;
        guint i;

        if (pm_read_scheduler_file(path, &names, &cur, NULL)) {
            for (i = 0; names && names[i]; i++)
                g_ptr_array_add(ids, names[i]);
        }
        g_strfreev(names);
        g_free(cur);
        g_free(path);
        /* union with the global iox policies so the device list offers
         * the combined native+iox choice front ends show */
        {
            GPtrArray *iox = pm_scan_prefix_exes(app->cfg.iox_dirs, "iox_");

            for (i = 0; i < iox->len; i++)
                g_ptr_array_add(ids, g_ptr_array_index(iox, i));
            g_ptr_array_free(iox, TRUE);
        }
        g_ptr_array_add(ids, NULL);

        l = pm_catalog_strategies2(app->catalog, PM_SECTION_DEVICE,
                                   PM_SECTION_IO,
                                   (const gchar *const *)ids->pdata);
        for (i = 0; i < l->len; i++)
            g_ptr_array_add(out, g_ptr_array_index(l, i));
        g_ptr_array_set_free_func(l, NULL);   /* entries moved into @out */
        g_ptr_array_free(l, TRUE);
        g_ptr_array_free(ids, TRUE);
        break;
    }
    default:
        break;
    }
}

static gboolean sys_backend_strategy_known(PmApp *app, PmObj *o,
                                           const gchar *name)
{
    GPtrArray *l = g_ptr_array_new_with_free_func(pm_strategy_free);
    gboolean found = FALSE;
    guint i;

    if (g_strcmp0(name, "none") == 0)
        return TRUE;
    app->backend->list_strategies(app, o, l);
    for (i = 0; i < l->len; i++) {
        PmStrategy *s = g_ptr_array_index(l, i);
        if (g_strcmp0(s->name, name) == 0) {
            found = TRUE;
            break;
        }
    }
    g_ptr_array_free(l, TRUE);
    return found;
}

/* ---------------- device polling ---------------- */

static PmObj *sys_make_device_obj(PmApp *app, const gchar *dev)
{
    gchar *path = pm_path_sched(PM_SYSFS_ROOT, dev);
    gchar *desc = pm_device_description(PM_SYSFS_ROOT, dev);
    gchar *model = NULL;
    guint64 size_bytes = 0;
    gchar **names = NULL, *cur = NULL, *status = NULL, *eff = NULL;
    GError *e = NULL;
    gboolean ok;
    PmObj *o;

    ok = pm_read_scheduler_file(path, &names, &cur, &e);
    if (!ok) {
        /* StatusMessage carries the raw read error verbatim: it names the
         * sysfs path and the errno reason, which is exactly what the user
         * needs to see here */
        status = g_strdup(e ? e->message : N_("cannot read scheduler file"));
        g_clear_error(&e);
    } else {
        gboolean no_loader = FALSE;

        eff = pm_effective_io_strategy(cur, app->io ? app->io->current : "",
                                       &no_loader);
        /* the refresh path (pm_app_refresh_io_devices) recomputes this
         * status on every poll; both paths must produce the same string */
        if (no_loader)
            status = g_strdup(pm_iox_no_loader_message());
    }
    g_strfreev(names);
    g_free(path);
    pm_device_identity(PM_SYSFS_ROOT, dev, &model, &size_bytes);
    o = pm_app_add_device(app, dev, desc, ok, status ? status : "",
                          eff ? eff : "", cur ? cur : "", model, size_bytes);
    g_free(model);
    g_free(desc);
    g_free(status);
    g_free(eff);
    g_free(cur);
    return o;
}

static gboolean sys_io_poll_cb(gpointer ud)
{
    PmApp *app = ud;
    GPtrArray *names = pm_enumerate_block_devices(PM_SYSFS_ROOT,
                                                  app->cfg.io_skip);
    gboolean changed = FALSE;
    guint i, j;

    /* removals */
    for (i = 0; i < app->devices->len; ) {
        PmObj *d = g_ptr_array_index(app->devices, i);
        gboolean found = FALSE;

        for (j = 0; j < names->len; j++)
            if (g_strcmp0(g_ptr_array_index(names, j), d->name) == 0) {
                found = TRUE;
                break;
            }
        if (found)
            i++;
        else {
            pm_app_remove_device(app, d->name);
            changed = TRUE;
        }
    }
    /* additions */
    for (i = 0; i < names->len; i++) {
        const gchar *n = g_ptr_array_index(names, i);

        if (!pm_app_find_device(app, n)) {
            sys_make_device_obj(app, n);
            changed = TRUE;
        }
    }
    /* refresh raw elevators, then recompute effective names (external
     * changes emit StrategyChanged/PropertiesChanged) */
    for (i = 0; i < app->devices->len; i++) {
        PmObj *d = g_ptr_array_index(app->devices, i);
        gchar *dpath = pm_path_sched(PM_SYSFS_ROOT, d->name);
        gchar *cur = NULL;

        if (pm_read_scheduler_file(dpath, NULL, &cur, NULL) && cur &&
            g_strcmp0(cur, d->raw) != 0) {
            g_free(d->raw);
            d->raw = cur;
            cur = NULL;
        }
        g_free(cur);
        g_free(dpath);
    }
    pm_app_refresh_io_devices(app);
    /* persist (and announce) only on real device-set changes: refresh
     * above already persists when an external elevator change moved a
     * device's effective strategy, and a quiet poll must not rewrite
     * state.ini every cycle */
    if (changed) {
        pm_app_persist_state(app);
        pm_app_devices_changed(app);
    }
    g_ptr_array_free(names, TRUE);
    return G_SOURCE_CONTINUE;
}

/* ---------------- startup / shutdown ---------------- */

/* adopt the loader recorded in state.ini (find its pid so Stop can
 * signal it), or re-apply it best-effort when it is not running.
 * settled (optional) runs exactly once when the domain reached its
 * final state: immediately when there is nothing to restore or the
 * loader was adopted, otherwise when the re-apply finished (ok reports
 * whether it succeeded). */
static void sys_restore_loader(PmApp *app, PmObj *o, const gchar *strategy,
                               gchar **params, PmNotifyFn settled,
                               gpointer settled_ud)
{
    SysLoader *c = o->priv;
    pid_t pid;

    if (!strategy || !*strategy || g_strcmp0(strategy, "none") == 0 ||
        !sys_backend_strategy_known(app, o, strategy)) {
        if (settled)
            settled(app, o, TRUE, settled_ud);
        return;
    }

    pid = sys_find_pid_of_loader(strategy);
    if (pid > 0) {
        pm_obj_set_current(o, strategy, g_strdupv(params));
        g_free(o->last_ok);
        o->last_ok = g_strdup(strategy);
        g_strfreev(o->last_ok_params);
        o->last_ok_params = g_strdupv(params);
        c->adopted_pid = pid;
        loader_cap_adopt(o, pid, strategy);
        loader_arm_adopted_watch(o);
        if (settled)
            settled(app, o, TRUE, settled_ud);
    } else if (settled) {
        pm_backend_apply_async_notify(o, strategy, g_strdupv(params),
                                      settled, settled_ud);
    } else {
        pm_backend_apply_async(o, strategy, g_strdupv(params), NULL);
    }
}

/* restore the per-device elevators recorded in state.ini; consumes
 * wants (dev name -> activation name).  A native elevator or plain
 * "scx_io" is written straight to the device; an "iox_*" entry means
 * the device sat on the scx_io elevator under that global policy and is
 * restored through the combined device apply, which also brings the
 * global loader back when it is not running. */
static void sys_restore_devices(PmApp *app, GHashTable *wants)
{
    guint i;

    for (i = 0; i < app->devices->len; i++) {
        PmObj *d = g_ptr_array_index(app->devices, i);
        const gchar *want = g_hash_table_lookup(wants, d->name);

        if (!d->available || !want || !*want)
            continue;
        if (g_str_has_prefix(want, "iox_")) {
            if (g_strcmp0(d->raw, "scx_io") == 0 &&
                g_strcmp0(app->io->current, want) == 0)
                continue;   /* loader adopted, elevator still selected */
            pm_backend_apply_async(d, want, NULL, NULL);
            continue;
        }
        if (g_strcmp0(d->raw, want) == 0)
            continue;       /* sysfs already holds this elevator */
        pm_backend_apply_async(d, want, NULL, NULL);
    }
    /* native writes above completed synchronously: recompute the
     * effective names once so a device written to scx_io reports the
     * running iox policy instead of waiting for the next poll */
    pm_app_refresh_io_devices(app);
    g_hash_table_destroy(wants);
}

/* runs when the global iox policy of a startup restore settled */
static void sys_global_io_settled(PmApp *app, PmObj *o, gboolean ok,
                                  gpointer ud)
{
    (void)o;
    (void)ok;   /* per-device restore reads app->io->current and sysfs */
    sys_restore_devices(app, ud);
}

/* [Auto] Mode of one domain from state.ini: an absent record leaves the
 * default pm_obj_new() installed (automatic while [Auto] Enable is on), and
 * a cold-start restore never pins a domain — it replays what the daemon
 * last confirmed, it does not take a manual decision. */
static void sys_restore_mode(PmObj *o, const gchar *record)
{
    if (!o || !record || !*record)
        return;
    if (g_strcmp0(record, "auto") == 0)
        o->auto_on = TRUE;
    else if (g_strcmp0(record, "manual") == 0)
        o->auto_on = FALSE;
    else
        g_warning("schedmgrd: state.ini holds an unknown Mode '%s' for %s, "
                  "keeping the default", record, o->name);
}

static void sys_startup(PmApp *app)
{
    PmState st;
    gchar *state;
    gboolean had_state, auto_cpu, auto_cache, auto_io;
    guint i;

    /* CPU */
    app->cpu = pm_obj_new(app, PM_KIND_CPU, "Cpu");
    app->cpu->priv = g_new0(SysLoader, 1);
    ((SysLoader *)app->cpu->priv)->check_sched_ext = TRUE;
    ((SysLoader *)app->cpu->priv)->cap_fd = -1;
    state = sys_sched_ext_state();
    if (!state) {
        app->cpu->available = FALSE;
        g_free(app->cpu->status_message);
        app->cpu->status_message = g_strdup(N_("sched_ext is not enabled in this kernel"));
    } else {
        app->cpu->available = TRUE;
        g_free(state);
    }

    /* Cache: cax_* loader spawn model */
    app->cache = pm_obj_new(app, PM_KIND_CACHE, "Cache");
    app->cache->priv = g_new0(SysLoader, 1);
    ((SysLoader *)app->cache->priv)->cap_fd = -1;
    {
        GPtrArray *cax = pm_scan_prefix_exes(app->cfg.cax_dirs, "cax_");

        if (cax->len > 0) {
            app->cache->available = TRUE;
        } else {
            app->cache->available = FALSE;
            g_free(app->cache->status_message);
            app->cache->status_message = g_strdup(
                N_("no cache policy loaders are installed"));
        }
        g_ptr_array_free(cax, TRUE);
    }

    /* global IO: iox_* policy domain */
    app->io = pm_obj_new(app, PM_KIND_IO, "Io");
    app->io->priv = g_new0(SysLoader, 1);
    ((SysLoader *)app->io->priv)->cap_fd = -1;
    if (pm_kernel_has_scx_io(PM_SYSFS_ROOT)) {
        app->io->available = TRUE;
    } else {
        app->io->available = FALSE;
        g_free(app->io->status_message);
        app->io->status_message = g_strdup(
            N_("kernel lacks iosched_ext (scx_io elevator)"));
    }

    /* devices */
    {
        GPtrArray *devs = pm_enumerate_block_devices(PM_SYSFS_ROOT,
                                                     app->cfg.io_skip);
        for (i = 0; i < devs->len; i++)
            sys_make_device_obj(app, g_ptr_array_index(devs, i));
        g_ptr_array_free(devs, TRUE);
    }

    /* cold start (best effort; failures are logged, not fatal) */
    pm_state_load(&st, app->cfg.state_dir);
    had_state = st.existed;
    /* the modes are restored before anything is applied, so a domain that
     * is manual never looks automatic to a later evaluation */
    sys_restore_mode(app->cpu, st.cpu_mode);
    sys_restore_mode(app->cache, st.cache_mode);
    sys_restore_mode(app->io, st.io_mode);
    /* [Auto] Enable with a domain stored as automatic: the decision module
     * owns that domain's state from startup and evaluates the empty scene
     * entry (RestoreDefault) right away, so replaying the recorded strategy
     * would only keep a loader alive until it is replaced.  A domain stored as
     * manual replays what the daemon last confirmed, exactly as before. */
    auto_cpu = app->cfg.auto_enabled && app->cpu->auto_on;
    auto_cache = app->cfg.auto_enabled && app->cache->auto_on;
    auto_io = app->cfg.auto_enabled && app->io->auto_on;
    state = sys_sched_ext_state();
    if (state && g_strcmp0(state, "enabled") == 0) {
        if (st.cpu_strategy && *st.cpu_strategy &&
            g_strcmp0(st.cpu_strategy, "none") != 0 &&
            g_strcmp0(st.cpu_strategy, "unknown") != 0 &&
            sys_backend_strategy_known(app, app->cpu, st.cpu_strategy)) {
            SysLoader *c = app->cpu->priv;
            /* adopt the running scheduler; keep the pid so Stop works */
            pm_obj_set_current(app->cpu, st.cpu_strategy,
                               g_strdupv(st.cpu_params));
            g_free(app->cpu->last_ok);
            app->cpu->last_ok = g_strdup(st.cpu_strategy);
            g_strfreev(app->cpu->last_ok_params);
            app->cpu->last_ok_params = g_strdupv(st.cpu_params);
            c->adopted_pid = sys_find_pid_of_loader(st.cpu_strategy);
            loader_cap_adopt(app->cpu, c->adopted_pid, st.cpu_strategy);
            loader_arm_adopted_watch(app->cpu);
        } else {
            g_free(app->cpu->current);
            app->cpu->current = g_strdup("unknown");
        }
    } else if (!auto_cpu && had_state && st.cpu_strategy && *st.cpu_strategy &&
               g_strcmp0(st.cpu_strategy, "none") != 0 &&
               sys_backend_strategy_known(app, app->cpu, st.cpu_strategy)) {
        /* state file says a scheduler should be running — re-apply it */
        pm_backend_apply_async(app->cpu, st.cpu_strategy,
                               g_strdupv(st.cpu_params), NULL);
    } else if (!auto_cpu && !had_state && app->cfg.cpu_default &&
               *app->cfg.cpu_default &&
               g_strcmp0(app->cfg.cpu_default, "none") != 0) {
        pm_backend_apply_async(app->cpu, app->cfg.cpu_default, NULL, NULL);
    }
    g_free(state);

    /* cache before the global iox policy: the per-device pass below
     * restores iox_* device entries through the combined device apply,
     * which needs the global IO policy in its final state first */
    if (app->cache->available && !auto_cache) {
        if (had_state)
            sys_restore_loader(app, app->cache, st.cache_strategy,
                               st.cache_params, NULL, NULL);
        else if (app->cfg.cache_default && *app->cfg.cache_default &&
                 sys_backend_strategy_known(app, app->cache,
                                            app->cfg.cache_default))
            pm_backend_apply_async(app->cache, app->cfg.cache_default,
                                   NULL, NULL);
    }

    if (had_state && !auto_io) {
        /* devices: replay the activation names recorded in state.ini.
         * wants is consumed by sys_restore_devices — directly when the
         * global iox policy has nothing to restore or adopts a running
         * loader, otherwise from the re-apply completion callback. */
        GHashTable *wants = g_hash_table_new_full(g_str_hash, g_str_equal,
                                                  g_free, g_free);
        GHashTableIter iter;
        gpointer k, v;

        if (st.io) {
            g_hash_table_iter_init(&iter, st.io);
            while (g_hash_table_iter_next(&iter, &k, &v))
                g_hash_table_insert(wants, g_strdup(k), g_strdup(v));
        }
        if (app->io->available)
            sys_restore_loader(app, app->io, st.io_global, NULL,
                               sys_global_io_settled, wants);
        else
            sys_restore_devices(app, wants);
    } else if (!had_state && !auto_io) {
        /* device defaults when starting from a clean slate */
        for (i = 0; i < app->devices->len; i++) {
            PmObj *d = g_ptr_array_index(app->devices, i);
            const gchar *def = g_hash_table_lookup(app->cfg.io_dev_defaults,
                                                   d->name);
            if (!def || !*def)
                def = app->cfg.io_default;
            if (def && *def)
                pm_backend_apply_async(d, def, NULL, NULL);
        }
    }
    pm_state_clear(&st);

    app->io_poll_id = g_timeout_add_seconds(app->cfg.io_poll_sec,
                                            sys_io_poll_cb, app);
}

static void sys_shutdown(PmApp *app)
{
    PmObj *domains[3];
    guint i;

    if (app->io_poll_id) {
        g_source_remove(app->io_poll_id);
        app->io_poll_id = 0;
    }
    domains[0] = app->cpu;
    domains[1] = app->cache;
    domains[2] = app->io;
    for (i = 0; i < G_N_ELEMENTS(domains); i++) {
        SysLoader *c = domains[i] ? domains[i]->priv : NULL;

        if (!c)
            continue;
        /* the wait callback of this loader must not touch the state
         * freed below: g_subprocess_wait cannot be cancelled, so the
         * record is retired instead and releases itself */
        sys_watch_retire(domains[i]);
        if (c->confirm_id)
            g_source_remove(c->confirm_id);
        if (c->watch_id)
            g_source_remove(c->watch_id);
        if (c->step_id)
            g_source_remove(c->step_id);
        loader_cap_release(c);
        /* a healthy loader keeps running across the daemon restart:
         * drop the GSubprocess reference without signalling it; state.ini
         * records what is still running so the next start adopts it */
        g_clear_object(&c->proc);
        g_free(c->pending);
        g_strfreev(c->pending_params);
        loader_op_clear(c);
        g_free(c);
        domains[i]->priv = NULL;
    }
    pm_app_persist_state(app);
}

const PmBackend pm_system_backend = {
    .id = "system",
    .list_strategies = sys_list,
    .apply = sys_apply,
    .stop = sys_stop,
    .startup = sys_startup,
    .shutdown = sys_shutdown,
    .hotplug = NULL,   /* real hotplug arrives via the io poll */
};
