// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
/*
 * schedmgr-core.h — shared types and pure helpers for schedmgrd.
 *
 * Everything in schedmgr-core.c is side-effect-free with respect to the
 * real system: sysfs accessors take an explicit root path so the unit
 * tests can run them against throw-away directories.
 */
#ifndef SCHEDMGR_CORE_H
#define SCHEDMGR_CORE_H

#include <glib.h>
#include <gio/gio.h>
#include <sys/types.h>

/* ---- names ---- */
#define PM_BUS_NAME          "io.kleinia.SchedMgr"
#define PM_ROOT_PATH         "/io/kleinia/SchedMgr"
#define PM_IFACE_POLICY      "io.kleinia.Sched1"
#define PM_IFACE_MANAGER     "io.kleinia.Manager1"
#define PM_IFACE_IO          "io.kleinia.Io1"
#define PM_IFACE_BLOCK_DEVICE "io.kleinia.BlockDevice1"
#define PM_IFACE_SIM         "io.kleinia.Sim1"
#define PM_IFACE_PROPS       "org.freedesktop.DBus.Properties"
#define PM_IFACE_INTROSPECT  "org.freedesktop.DBus.Introspectable"
#define PM_IFACE_PEER        "org.freedesktop.DBus.Peer"
#define PM_ERR_PREFIX        "io.kleinia.Sched1."

#define PM_POLKIT_ACTION     "io.kleinia.schedmgr.apply"
#define PM_POLKIT_BUS        "org.freedesktop.PolicyKit1"
#define PM_POLKIT_PATH       "/org/freedesktop/PolicyKit1/Authority"
#define PM_POLKIT_IFACE      "org.freedesktop.PolicyKit1.Authority"

/* PM_SYSFS_ROOT can be overridden at compile time (-DPM_SYSFS_ROOT=...)
 * to point the system backend at a synthetic sysfs tree for testing;
 * production builds always use /sys. */
#ifndef PM_SYSFS_ROOT
#define PM_SYSFS_ROOT        "/sys"
#endif

/* PM_LOCALE_DIR can be overridden at compile time (-DPM_LOCALE_DIR=...)
 * to match the install prefix, like PM_SYSFS_ROOT; production builds use
 * the system locale tree.  The daemon binds PM_GETTEXT_DOMAIN under this
 * directory at startup, so translations are read from
 * <PM_LOCALE_DIR>/<lang>/LC_MESSAGES/kleinia-schedmgrd.mo. */
#ifndef PM_LOCALE_DIR
#define PM_LOCALE_DIR        "/usr/share/locale"
#endif

/* PM_STRATEGIES_PATH is the compile-time default of the strategy catalog
 * the daemon reads at startup; schedmgrd --strategies=PATH overrides it.
 * A missing or unparsable catalog aborts the daemon startup. */
#ifndef PM_STRATEGIES_PATH
#define PM_STRATEGIES_PATH   "/usr/share/kleinia/schedmgr/strategies.ini"
#endif

/* PM_SCENE_TABLE_PATH is the default of [Auto] Table: the scene→policy
 * mapping table shipped with the package.  The admin override of [Auto]
 * Override replaces whole scene entries of it and is read only when the
 * file exists. */
#ifndef PM_SCENE_TABLE_PATH
#define PM_SCENE_TABLE_PATH  "/usr/share/kleinia/schedmgr/scene-policies.ini"
#endif

/* gettext domain of the daemon's user-visible data strings (object
 * descriptions, status messages, strategy metadata); the template and
 * translations live in daemon/locale/.  The daemon returns those strings
 * untranslated — it runs as a root system service whose locale is not the
 * user's — and every client translates them with dgettext() in its own
 * locale.  DBus error messages, log output and CLI output stay
 * untranslated: clients classify failures by the error message body (for
 * example "another strategy operation is in progress"), so those strings
 * must never change. */
#define PM_GETTEXT_DOMAIN    "kleinia-schedmgrd"

/* ---- error domain ---- */
typedef enum {
    PM_ERR_NO_SUCH_STRATEGY,
    PM_ERR_NOT_SUPPORTED,
    PM_ERR_NOT_RUNNING,
    PM_ERR_NO_DEFAULT,
    PM_ERR_NOT_AVAILABLE,
    PM_ERR_NOT_AUTHORIZED,   /* polkit denied, dismissed or unusable */
    PM_ERR_FAILED,
} PmErrCode;

GQuark pm_error_quark(void);
#define PM_ERROR pm_error_quark()
const gchar *pm_err_name(PmErrCode code);   /* full DBus error name */

/* ---- configuration (GKeyFile) ---- */
typedef struct {
    gchar *sched_dirs;        /* colon-separated, default /usr/bin */
    gchar *state_dir;         /* default /var/lib/kleinia/schedmgr */
    gint   io_poll_sec;       /* default 5 */
    gchar *io_skip;           /* comma-separated prefixes, default "zram,loop" */
    gchar *cpu_default;       /* default "none"; empty = no default */
    gchar *cache_default;     /* default "" */
    gchar *io_default;        /* per-device elevator default; default "" */
    gchar *iox_dirs;          /* [Io] IoxDirs, default
                               * /usr/bin:/usr/local/bin:/var/usrlocal/bin */
    gchar *cax_dirs;          /* [Cache] CaxDirs, default same as IoxDirs */
    gchar *cache_watch_dir;   /* [Cache] WatchDir, default /var/tmp */
    gchar *cache_cgroup;      /* [Cache] Cgroup, default
                               * /sys/fs/cgroup/cache_ext_schedmgr */
    GHashTable *io_dev_defaults; /* dev -> strategy, may be empty */

    /* [Auto]: scene-driven automatic policy selection.  Enable is the
     * master switch; while it is false the daemon exposes Mode=manual on
     * every domain and never touches the mapping table. */
    gboolean auto_enabled;    /* default FALSE */
    gint     auto_cooldown_sec; /* minimum distance between two automatic
                                 * switches in seconds, >= 0, default 60;
                                 * the first evaluation after startup is
                                 * not held back by it */
    gchar *auto_table;        /* default PM_SCENE_TABLE_PATH */
    gchar *auto_override;     /* default
                               * /etc/kleinia/schedmgr/scene-policies.ini */
} PmConfig;

void pm_config_defaults(PmConfig *cfg);
/* Load @path on top of the compiled-in defaults (NULL keeps the defaults
 * alone; a missing file is not an error).  Invalid values of the [Auto]
 * section are fatal instead of silently replaced: a non-boolean Enable, a
 * CooldownSec that is not an integer >= 0, an empty or relative Table /
 * Override.  FALSE is then returned and @error reads "[Auto] <Key>:
 * <reason>", so the daemon can name the section and the key before it
 * refuses to start.  The other sections keep their historical lenient
 * treatment. */
gboolean pm_config_load(PmConfig *cfg, const gchar *path, GError **error);
void pm_config_free(PmConfig *cfg);

/* ---- persisted state (state.ini) ---- */
typedef struct {
    gboolean   existed;       /* state file was found */
    gchar     *cpu_strategy;  /* NULL when absent */
    gchar    **cpu_params;    /* NULL-terminated or NULL */
    gchar     *cpu_mode;      /* [cpu] Mode: "auto"/"manual", NULL when
                               * absent (no record yet) */
    gchar     *cache_strategy; /* [cache] Strategy, NULL when absent */
    gchar    **cache_params;
    gchar     *cache_mode;    /* [cache] Mode, NULL when absent */
    gchar     *io_global;     /* [io] Global (running iox loader), NULL/""=none */
    GHashTable *io;           /* dev -> strategy, may be NULL; never
                               * contains the "Global" or "Mode" key */
    gchar     *io_mode;       /* [io] Mode, NULL when absent */
} PmState;

void pm_state_load(PmState *st, const gchar *state_dir);
/* serialize persisted state exactly as pm_state_save() writes it; the
 * device table is sorted so equal content always dumps to equal text
 * (callers compare dumps to skip unchanged writes).  A *mode argument
 * writes "<domain> Mode=" when it is "auto"/"manual" and omits the key
 * when it is NULL, so a daemon whose automatic mode is disabled never
 * creates a record for a mode it does not manage.  Never returns NULL;
 * freshly dumped text is owned by the caller. */
gchar *pm_state_dump(const gchar *cpu_strategy, gchar **cpu_params,
                     const gchar *cpu_mode,
                     const gchar *cache_strategy, gchar **cache_params,
                     const gchar *cache_mode,
                     const gchar *io_global, GHashTable *io,
                     const gchar *io_mode);
gboolean pm_state_save_text(const gchar *state_dir, const gchar *text,
                            GError **error);
gboolean pm_state_save(const gchar *state_dir,
                       const gchar *cpu_strategy, gchar **cpu_params,
                       const gchar *cpu_mode,
                       const gchar *cache_strategy, gchar **cache_params,
                       const gchar *cache_mode,
                       const gchar *io_global, GHashTable *io,
                       const gchar *io_mode, GError **error);
void pm_state_clear(PmState *st);

/* ---- scheduler list parsing ("none mq-deadline [kyber] bfq") ---- */
gchar **pm_parse_scheduler_list(const gchar *text, gchar **current_out);
gboolean pm_read_scheduler_file(const gchar *path, gchar ***names_out,
                                gchar **current_out, GError **error);
gboolean pm_write_scheduler_file(const gchar *path, const gchar *sched,
                                 gchar **confirmed_out, GError **error);

/* ---- device filtering / enumeration ---- */
gboolean pm_device_should_skip(const gchar *dev, const gchar *skip_csv);
GPtrArray *pm_enumerate_block_devices(const gchar *sys_root, const gchar *skip_csv);

/* ---- sysfs path helpers ---- */
gchar *pm_path_block(const gchar *sys_root, const gchar *dev);
gchar *pm_path_sched(const gchar *sys_root, const gchar *dev);
gchar *pm_path_model(const gchar *sys_root, const gchar *dev);
gchar *pm_path_size(const gchar *sys_root, const gchar *dev);
gchar *pm_device_description(const gchar *sys_root, const gchar *dev);
/* BlockDevice1 metadata of one block device: Model is the trimmed
 * device/model string and SizeBytes the capacity in bytes taken from
 * sysfs/block/<dev>/size (512-byte sectors); both are "" / 0 when the
 * file is absent or empty.  *model_out is always newly allocated. */
void pm_device_identity(const gchar *sys_root, const gchar *dev,
                        gchar **model_out, guint64 *size_out);
gchar *pm_read_sched_ext_state(const gchar *sys_root);  /* NULL if absent */

/* ---- loader output tail distillation ---- */
/* Loader output is arbitrary bytes: before any of it enters a gettext
 * template, a DBus string or a log line it must pass through
 * pm_utf8_sanitize() — invalid UTF-8 and multi-byte sequences cut by a
 * length limit become U+FFFD, well-formed ANSI escape sequences (CSI,
 * two-byte ESC plus one byte, OSC up to BEL or ESC \) are removed
 * entirely, and incomplete or unknown escape sequences degrade to the
 * control-character rules (ESC itself and every other control character
 * other than newline and tab become spaces), so
 * g_variant_new_string() and the log functions can never trip over
 * loader bytes.  len < 0 reads to the first NUL; embedded NULs and a
 * truncated tail are handled.  Returns a newly allocated, always valid
 * UTF-8 string ("" for NULL/empty input). */
gchar *pm_utf8_sanitize(const gchar *text, gssize len);

/* Distill the kept tail of a loader's output (both of its streams are
 * captured into one file) into the lines that explain a failure: the
 * last non-empty lines, with a bare "Caused by:" line merged into the
 * cause line that follows it (loaders in the style of Rust's anyhow
 * print "Error: ...\n\nCaused by:\n    <cause>").  The input may hold
 * arbitrary loader bytes; the whole result is sanitized
 * (pm_utf8_sanitize semantics) and clipped at UTF-8 character
 * boundaries — a line that outgrows the clip keeps its end (the
 * message) and loses its front (timestamps, level, module), replaced
 * with "…"; the joined total is clipped from the front the same way.
 * The returned string is a single valid-UTF-8 line (lines joined with
 * "; ", overlong lines and totals clipped) that front ends rendering
 * the reason inline — error banners, menu rows — can show as-is and
 * D-Bus strings built from it are always accepted.  Returns NULL when
 * the tail holds no printable line. */
gchar *pm_loader_failure_summary(const gchar *tail);

/* ---- domain helpers ---- */
/* discover <prefix>* executables under a colon-separated dir list;
 * returns a sorted, de-duplicated GPtrArray of file names (g_free) */
GPtrArray *pm_scan_prefix_exes(const gchar *dirs_csv, const gchar *prefix);
/* StatusMessage of a device sitting on the scx_io elevator while no
 * global iox_* policy loader runs; gettext-translated user-visible data */
const gchar *pm_iox_no_loader_message(void);
/* effective per-device strategy: elevator != scx_io -> elevator;
 * scx_io -> running global iox name, or "scx_io" when no loader runs
 * (*no_loader_out set) */
gchar *pm_effective_io_strategy(const gchar *elevator, const gchar *global_iox,
                                gboolean *no_loader_out);
/* the kernel requires the cache cgroup name to start with "cache_ext" */
gboolean pm_cache_cgroup_valid(const gchar *cgroup);
/* TRUE when any block device's queue/scheduler file (under sys_root)
 * lists the scx_io elevator */
gboolean pm_kernel_has_scx_io(const gchar *sys_root);

/* ---- strategy catalog (strategies.ini) ---- */
/* The catalog is the single source of the strategy display metadata the
 * daemon hands out: one entry per [<Section>.<id>] group, in file order.
 * Values are English msgids of the PM_GETTEXT_DOMAIN domain and are
 * returned to clients untranslated; "" means the catalog has no value
 * for that field and clients fall back to the strategy id. */
typedef enum {
    PM_SECTION_CPU,
    PM_SECTION_CACHE,
    PM_SECTION_IO,
    PM_SECTION_DEVICE,
} PmSection;

typedef struct {
    gchar *id;            /* strategy id, the part after "<Section>." */
    gchar *name;          /* Name, "" when absent */
    gchar *description;   /* Description, "" when absent */
    gchar *suited_for;    /* SuitedFor, "" when absent */
    gchar *group;         /* Group, "" when absent */
} PmStrategyInfo;

typedef struct {
    GPtrArray *sections[4];   /* PmStrategyInfo*, file order per PmSection */
    GHashTable *group_desc;   /* Group msgid -> GroupDescription msgid */
} PmCatalog;

/* Load and validate the catalog; @error names the file and the reason
 * when it cannot be read, parsed, or when a group name is not
 * "<Section>.<id>" with a known Section.  Never returns NULL without
 * setting @error. */
PmCatalog *pm_catalog_load(const gchar *path, GError **error);
void pm_catalog_free(PmCatalog *c);
const PmStrategyInfo *pm_catalog_find(const PmCatalog *c, PmSection s,
                                      const gchar *id);
/* Description of the group @group, or NULL when the catalog has none. */
const gchar *pm_catalog_group_description(const PmCatalog *c,
                                          const gchar *group);
/* Build the ListStrategies() payload of one object from the strategy ids
 * the backend found (@ids is scan order, NULL-terminated).  Registered
 * ids come first in catalog order and carry the catalog metadata; the
 * unregistered ones follow in scan order with empty metadata.  The
 * returned array owns its PmStrategy entries (pm_strategy_free). */
GPtrArray *pm_catalog_strategies(const PmCatalog *c, PmSection s,
                                 const gchar *const *ids);
/* pm_catalog_strategies() with a second section whose entries fill in
 * ids the primary section does not register: device lists mix native
 * elevators (Device section) with the global iox_* policies, whose
 * metadata lives in the Io section.  Primary-section entries come first,
 * then the fallback section's, then the unregistered ids in scan order. */
GPtrArray *pm_catalog_strategies2(const PmCatalog *c, PmSection s,
                                  PmSection fallback,
                                  const gchar *const *ids);

/* One entry of ListStrategyGroups() output.  Both fields are English
 * msgids: a strategy the catalog does not register contributes the ""
 * group (clients show it as "Other policies") with no description. */
typedef struct {
    gchar *group;
    gchar *description;   /* "" when the catalog has no GroupDescription */
} PmStrategyGroup;
void pm_strategy_group_free(gpointer g);  /* GDestroyNotify compatible */

/* Groups of @strategies in order of first appearance, each with the
 * GroupDescription the catalog gives it ("" when there is none).  The
 * returned array owns its entries (pm_strategy_group_free). */
GPtrArray *pm_strategy_groups(const PmCatalog *c, const GPtrArray *strategies);

/* ---- scene→policy mapping table ([Auto] Table / Override) ---- */
/* One domain of one scene: the strategy id the loader domain runs ("none"
 * = no policy running) plus the extra argv the table names for it.  The
 * argv is appended after the daemon's own preset arguments (the cache
 * domain's "-c <cgroup> [-w <dir>]"), which it may therefore override.
 *
 * A NULL id means the group leaves the domain out: the domain is then
 * evaluated exactly like RestoreDefault — driven to the strategy
 * [Cpu]/[Cache]/[Io] DefaultStrategy names, with no extra arguments.  When
 * that key is empty RestoreDefault reports NoDefault and changes nothing, so
 * the evaluation leaves the domain as it runs and names no target. */
typedef struct {
    gchar  *id;          /* NULL: key omitted, domain follows RestoreDefault */
    gchar **params;      /* NULL-terminated, NULL when the scene names none */
} PmSceneTarget;

/* One [Scene.<id>] group.  Every key is optional, so a group may name no
 * domain at all.  dev_elevators maps a block device name to the elevator
 * the scene asks for; it holds only the devices the group names, and a
 * device it does not name keeps the elevator RestoreDefault would give it.
 * A device the kernel does not (or no longer does) have is skipped at
 * apply time, never a reason to reject the table. */
typedef struct {
    gchar        *id;
    PmSceneTarget cpu, cache, io;
    GHashTable   *dev_elevators;   /* dev -> elevator name */
} PmScenePolicy;

typedef struct {
    GPtrArray  *scenes;   /* PmScenePolicy*, table order, overrides in place */
    GHashTable *index;    /* scene id -> PmScenePolicy* (borrowed) */
} PmSceneTable;

/* The ids a scene table may name, built from the same sources the daemon
 * lists strategies from: the executable names the configured strategy
 * directories hold, and the elevator names the catalog registers under
 * Device.*.  "none" is additionally accepted for every domain without
 * being listed here. */
typedef struct {
    GPtrArray *cpu;        /* scx_* names found under [Cpu] SchedDirs */
    GPtrArray *cache;      /* cax_* names found under [Cache] CaxDirs */
    GPtrArray *io;         /* iox_* names found under [Io] IoxDirs */
    GPtrArray *elevators;  /* Device.* ids of the catalog, plus "none" */
} PmSceneAllowed;

PmSceneAllowed *pm_scene_allowed_new(const PmConfig *cfg,
                                     const PmCatalog *catalog);
void pm_scene_allowed_free(PmSceneAllowed *a);

/* Load and validate the mapping table at @table and merge the admin
 * override at @override on top.  A key a group leaves out is not an error:
 * the domain follows RestoreDefault (see PmSceneTarget).  A group may
 * therefore be empty, and the table may hold no scene at all — only comments,
 * which is what the package ships.  An unparsable *Params value, a strategy id
 * outside @allowed, an elevator id outside @allowed->elevators, an
 * *Params key whose domain key the group omits, or any unknown key inside
 * the group is fatal: FALSE is returned and @error reads
 * "[<group>] <key>: <reason>".  A group of @override whose scene id the
 * table already has replaces that entry as a whole, including its
 * IoDevice.* lines; an id the table lacks adds the scene at the end.  A
 * missing @override file is not an error (the override is simply not in
 * effect).  When @table itself is absent or unparsable @error names
 * "[Auto] Table".  Never returns NULL without setting @error. */
PmSceneTable *pm_scene_table_load(const gchar *table, const gchar *override,
                                  const PmSceneAllowed *allowed,
                                  GError **error);
void pm_scene_table_free(PmSceneTable *t);
/* The entry the table holds for @scene, or NULL when it has none.  A NULL
 * answer is an empty entry, not an error: every domain (and every device) is
 * then evaluated like RestoreDefault, and so is a scene id the table has
 * never seen. */
const PmScenePolicy *pm_scene_lookup(const PmSceneTable *t, const gchar *scene);

guint64 pm_proc_starttime(pid_t pid);   /* 0 on failure (for polkit) */

/* ---- misc ---- */
gchar *pm_kernel_release(void);
gboolean pm_dev_name_valid(const gchar *dev);

/* ---- domain display metadata ---- */
typedef struct {
    const gchar *path;    /* object path of the domain object */
    const gchar *kind;    /* "cpu" | "cache" | "io" */
    const gchar *title;   /* English title msgid */
} PmDomainInfo;

/* The policy domains in the order clients show them (Cpu, Cache, Io);
 * Manager1.ListDomains() reports exactly this list. */
const PmDomainInfo *pm_domains(gsize *n_out);

/* ---- objects and app (filled in by dbus-server.c / backends) ---- */
typedef struct _PmApp PmApp;
typedef struct _PmObj PmObj;

/* one entry of ListStrategies() output; every field except name is the
 * catalog metadata of the strategy and stays "" for strategies the
 * catalog does not know */
typedef struct {
    gchar *name;
    gchar *display_name;
    gchar *description;
    gchar *suited_for;
    gchar *group;
} PmStrategy;
void pm_strategy_free(gpointer s);  /* GDestroyNotify compatible */

typedef enum {
    PM_KIND_ROOT,
    PM_KIND_CPU,
    PM_KIND_CACHE,
    PM_KIND_IO,
    PM_KIND_DEVICE,
} PmObjKind;

/* ApplyStrategy("none") is valid on every loader domain — Cpu, Cache
 * and the global Io policy — and means "no strategy running", whether
 * or not the domain's strategy list contains it; device objects are
 * not covered ("none" is a regular entry of their elevator list) */
gboolean pm_apply_none_is_accepted(PmObjKind kind);
/* unload-type requests (StopStrategy, or ApplyStrategy("none")) on the
 * CPU domain must be rejected while the current scheduler is the
 * "unknown" sentinel: it was not started by this daemon, so it can be
 * neither signalled nor honestly reported as unloaded.  Cache and the
 * global Io policy have no such externally-started state. */
gboolean pm_unload_rejected_unknown(PmObjKind kind, const gchar *current);

/* completion of an async backend operation.
 * confirmed == "" means "no strategy active" (a stop, or an apply of
 * "none", succeeded); confirmed is BORROWED (the callee must not free
 * it), params and error are owned by the callee (g_strfreev /
 * g_error_free).
 *
 * Failure semantics: a backend or loader failure that happens after a
 * request was accepted makes the completion handler emit StrategyFailed
 * (attempted strategy + reason) and return the method error.  If such a
 * failure leaves no strategy running where one ran before, the backend
 * switches the object to "" via pm_obj_set_current() AFTER calling
 * done(), so observers always see StrategyFailed before the matching
 * StrategyChanged("").  Validation failures (unknown strategy,
 * unavailable domain, missing default, ...) and authorization failures
 * never reach the backend: they only return a method error and emit no
 * signal.
 *
 * A failed switch that relaunches the strategy which ran when the
 * operation started keeps the object on that strategy: the backend
 * confirms the relaunch via pm_obj_set_current() (StrategyChanged with
 * the restored strategy) and only then calls done() with the failure,
 * so observers always see StrategyFailed after the restoration signal.
 * The failure notice must outlive the restoration signal in front ends:
 * they clear a pending failure notice only on a non-empty
 * StrategyChanged, and here that signal precedes StrategyFailed. */
typedef void (*PmDoneFn)(PmApp *app, PmObj *o, const gchar *confirmed,
                         gchar **params, GError *error, gpointer user_data);

/* notification that an internally-triggered apply finished (ok = no
 * error); used e.g. by the device->global iox chaining in the system
 * backend */
typedef void (*PmNotifyFn)(PmApp *app, PmObj *o, gboolean ok, gpointer user_data);

/* Evaluation hook of the automatic decision module.  It is installed once
 * with pm_auto_set_eval_cb() and called on a domain object right after
 * UseAuto() put that domain back into automatic mode; while none is
 * installed UseAuto() only flips the mode.  The callback owns everything
 * it starts: it must not assume the object's operation slot is free (it
 * is released before the callback runs) and it must not pin the domain. */
typedef void (*PmAutoEvalFn)(PmApp *app, PmObj *o, gpointer user_data);

typedef struct {
    const gchar *id;          /* "system" / "sim" */
    void (*list_strategies)(PmApp *app, PmObj *o, GPtrArray *out);
    void (*apply)(PmApp *app, PmObj *o, gchar *strategy /*owned*/,
                  gchar **params /*owned*/, PmDoneFn done, gpointer ud);
    void (*stop)(PmApp *app, PmObj *o, PmDoneFn done, gpointer ud);
    void (*startup)(PmApp *app);
    void (*shutdown)(PmApp *app);
    gboolean (*hotplug)(PmApp *app, const gchar *action, const gchar *dev,
                        GError **error);
} PmBackend;

typedef struct {
    GDBusConnection *conn;
    guint id;
} PmReg;

struct _PmObj {
    PmApp      *app;
    PmObjKind   kind;
    gchar      *path;
    gchar      *name;            /* "Cpu", "Cache", "Io" or device name */
    gchar      *description;
    gboolean    available;
    gchar      *status_message;
    gchar      *current;         /* "" = none running */
    gchar     **current_params;  /* NULL allowed */
    gchar      *last_ok;         /* last confirmed non-empty strategy */
    gchar     **last_ok_params;
    gchar      *default_strategy;
    gchar      *previous;        /* strategy in effect before the last
                                  * successful change; "" = none */
    gint64      last_changed;    /* Unix UTC seconds of that change,
                                  * 0 = unknown */
    gchar      *raw;             /* devices: raw sysfs elevator (backend use) */
    gchar      *model;           /* devices: BlockDevice1.Model, "" unknown */
    guint64     size_bytes;      /* devices: BlockDevice1.SizeBytes, 0 unknown */
    gboolean    auto_on;         /* domain: stored Mode flag; TRUE means the
                                  * domain is automatic whenever automatic
                                  * mode is enabled.  Reported through
                                  * pm_obj_mode(), which forces "manual"
                                  * while [Auto] Enable is false */
    GPtrArray  *regs;            /* PmReg */
    gboolean    op_busy;         /* an authorization or strategy operation
                                  * is in flight on this object; further
                                  * state-changing calls fail fast instead
                                  * of queueing behind it */
    gboolean    dead;            /* removed from the tree */
    gpointer    priv;            /* backend private data */
};

struct _PmApp {
    GMainLoop   *loop;
    PmConfig     cfg;
    PmCatalog   *catalog;        /* strategies.ini, loaded before startup */
    const PmBackend *backend;
    gboolean     backend_is_sim;

    /* connection */
    gboolean     direct_mode;    /* --bus-address: no bus name, GDBusServer */
    gchar       *bus_address;
    GPtrArray   *conns;          /* GDBusConnection* */
    guint        owner_id;
    GDBusServer *server;

    gboolean     session_bus;     /* --session */
    gchar       *kernel_release;

    /* bus ownership: used to log and to report the exact exit reason */
    gboolean     name_acquired;   /* the bus name was acquired */
    gboolean     bus_closed;      /* the bus connection reported "closed" */
    gint         exit_code;       /* 0 = clean shutdown, 1 = bus/name loss */
    gchar       *state_cache;     /* last state.ini content written, or
                                   * NULL when nothing was written yet;
                                   * equal dumps skip the disk write */

    PmObj       *root;
    PmObj       *cpu;
    PmObj       *cache;
    PmObj       *io;
    GPtrArray   *devices;        /* PmObj* */
    GPtrArray   *graveyard;      /* removed objects, freed at shutdown */
    guint        io_poll_id;
    gboolean     running;

    /* automatic mode ([Auto] Enable) */
    PmSceneTable *scene_table;   /* [Auto] Table merged with Override; NULL
                                  * while automatic mode is disabled */
    gchar       *scene;          /* Manager1.Scene: the dominant scene wident
                                  * last reported, "" when there is none */
    PmAutoEvalFn auto_eval;      /* decision-module hook; NULL until installed */
    gpointer     auto_eval_ud;
};

/* provided by dbus-server.c, used by backends and main */
void pm_dbus_setup(PmApp *app);
void pm_dbus_teardown(PmApp *app);
PmObj *pm_obj_new(PmApp *app, PmObjKind kind, const gchar *name);
void pm_obj_register(PmObj *o);
void pm_obj_set_current(PmObj *o, const gchar *strategy, gchar **params /*owned*/);
/* Note the outcome of a strategy operation on the object's change
 * history.  Only a confirmed success moves it: PreviousStrategy becomes
 * the strategy that was in effect before the change and LastChangedAt is
 * stamped with @now_sec.  A failure — including a failed switch that was
 * rolled back to the previous strategy — leaves both untouched.  Returns
 * TRUE when the history moved; the caller announces the two properties. */
gboolean pm_obj_note_change(PmObj *o, gboolean succeeded, gint64 now_sec);
void pm_obj_report_failure(PmObj *o, const gchar *strategy, const gchar *reason);
/* replace StatusMessage (printf-style, skipped when the rendered text is
 * unchanged) and announce it with PropertiesChanged; used for failure
 * reasons and restoration notices on the loader domains */
void pm_obj_set_status_message(PmObj *o, const gchar *format,
                               ...) G_GNUC_PRINTF(2, 3);
void pm_obj_set_available(PmObj *o, gboolean available, const gchar *status);
/* The internal apply entry every daemon-side switch goes through: cold
 * start recovery, the device→global iox chaining, and (from the next phase
 * on) the automatic decision module.  @inv NULL marks an internal request:
 * no polkit check, no method reply, no mode pin, and no StrategyFailed
 * signal (a failure is only logged and handed to @notify, if any).  With
 * a non-NULL @inv the call is the tail of a D-Bus method.
 *
 * @strategy is the strategy id of the domain ("none" = no policy running,
 * handled like a stop) and @params the argv appended after the daemon's
 * preset arguments; both are owned by the callee, @params may be NULL.
 * The object's single operation slot (op_busy) is claimed for the duration
 * of the switch and released in the completion callback, so a caller that
 * needs to chain several switches must wait for its completion — a second
 * request while an operation is in flight is not queued by this layer.
 * Every switch started here reports back through @done / @notify with the
 * confirmed strategy and the failure (if any). */
void pm_backend_apply_async(PmObj *o, const gchar *strategy,
                            gchar **params /*owned, NULL ok*/,
                            gpointer inv /* GDBusMethodInvocation*, NULL for internal */);
void pm_backend_apply_async_notify(PmObj *o, const gchar *strategy,
                                   gchar **params /*owned, NULL ok*/,
                                   PmNotifyFn notify, gpointer notify_ud);
void pm_backend_stop_async(PmObj *o, gpointer inv /* NULL for internal */);
PmObj *pm_app_add_device(PmApp *app, const gchar *dev, const gchar *description,
                         gboolean available, const gchar *status,
                         const gchar *current, const gchar *raw_elevator,
                         const gchar *model, guint64 size_bytes);
void pm_app_remove_device(PmApp *app, const gchar *dev);
void pm_app_devices_changed(PmApp *app);
PmObj *pm_app_find_device(PmApp *app, const gchar *dev);
void pm_app_persist_state(PmApp *app);
void pm_app_refresh_io_devices(PmApp *app);
void pm_obj_free(PmObj *o);

/* ---- automatic mode (Sched1.Mode, Manager1.Scene) ---- */

/* Install the evaluation hook of the decision module: it runs after
 * UseAuto() returned a domain to automatic mode and may apply the current
 * scene's targets through pm_backend_apply_async_notify().  Installing
 * NULL removes it, after which UseAuto() only flips the mode. */
void pm_auto_set_eval_cb(PmApp *app, PmAutoEvalFn cb, gpointer user_data);

/* The mode a domain object reports: "auto" while the domain's stored flag
 * is set and [Auto] Enable is true, "manual" otherwise — with automatic
 * mode disabled every domain reports "manual" no matter what the state
 * file holds.  A block device answers for the Io domain it belongs to. */
const gchar *pm_obj_mode(PmObj *o);

/* Store a domain's mode flag: FALSE pins it to manual (an explicit
 * request), TRUE returns it to automatic.  Announces ModeChanged and the
 * PropertiesChanged of "Mode" when the reported value moves, persists the
 * result to state.ini, and does nothing else — in particular it does not
 * evaluate the current scene; UseAuto() is the only caller that follows a
 * switch to automatic with pm_auto_set_eval_cb()'s hook. */
void pm_obj_set_auto_mode(PmObj *o, gboolean auto_on);

/* Manager1.Scene: the dominant scene id wident last reported.  "" means
 * "no dominant scene" (wident absent, no subject dominant, or none of the
 * ids it names is usable).  Announces the property; the decision module
 * calls this whenever its view of the dominant scene changes. */
void pm_app_set_scene(PmApp *app, const gchar *scene);

/* backends */
extern const PmBackend pm_sim_backend;
extern const PmBackend pm_system_backend;

#endif /* SCHEDMGR_CORE_H */
