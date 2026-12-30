// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
/*
 * scene-auto.h — the scene-driven decision module of schedmgrd.
 *
 * The module turns the system-wide dominant scene wident publishes into one
 * policy per domain (CPU, page cache, the global IO policy plus per-device
 * elevators), following the rules of the [Auto] section:
 *
 *  - the scene is wident's dominant.scenario; no dominant scene and a
 *    wident that is not on the bus resolve to the pseudo scene "desktop",
 *    which a table may configure like any other scene;
 *  - an entry the table does not hold — a scene id it has never seen, and
 *    a scene whose switch failed — is an empty entry: every domain and
 *    every device is evaluated like RestoreDefault;
 *  - a key a scene entry leaves out is that same default for its domain: the
 *    strategy RestoreDefault applies (the configured DefaultStrategy, with
 *    no extra arguments), and no switch at all when the configuration names
 *    no default, since RestoreDefault then changes nothing either;
 *  - only domains whose stored Mode is "auto" follow the table, a domain a
 *    client pinned to manual is never touched;
 *  - a switch happens only when the target differs from what runs, never
 *    more often than [Auto] CooldownSec apart (the first evaluation after
 *    startup is exempt), and a deferred scene is not replayed later: the
 *    domain is evaluated against the scene that is dominant when the
 *    cooldown expires;
 *  - switches go through the daemon's internal apply entry
 *    (pm_backend_apply_async_notify()), in parallel over the three domains,
 *    without D-Bus and without polkit, and never pin a domain.  A manual
 *    operation in progress on an object is waited for, not rejected; a
 *    domain whose own automatic switch is still running is re-evaluated
 *    after it settles;
 *  - a failed switch is rolled back by the backend; the scene is then marked
 *    failed for the rest of this boot and the domains continue on the empty
 *    entry (RestoreDefault) immediately, cooldown or not.  A failure while
 *    the empty entry itself is being applied is only logged: nothing is
 *    below RestoreDefault and retrying it would loop.
 *
 * Manager1.Scene reports what wident reported (the dominant scene id, "" when
 * there is none), not the table entry the domains were driven to.
 *
 * The parts that depend only on their arguments — scene choice, cooldown,
 * target comparison — are separate functions so the unit tests can exercise
 * them without a bus, a backend or a clock.
 */
#ifndef SCHEDMGR_SCENE_AUTO_H
#define SCHEDMGR_SCENE_AUTO_H

#include <glib.h>

#include "schedmgr-core.h"

/* The pseudo scene that stands for "no dominant scene" and "wident not on
 * the bus": a table may carry a [Scene.desktop] entry like for any other
 * scene, and without one the domains are evaluated like RestoreDefault. */
#define PM_AUTO_DESKTOP "desktop"

typedef struct _PmAuto PmAuto;

/* Which table entry drives the domains for the reported scene, and why.
 * scene is borrowed: it points either into @reported or at the static
 * "desktop" literal. */
typedef struct {
    const gchar *scene;   /* scene wident reports, PM_AUTO_DESKTOP when none */
    gboolean     failed;  /* @reported failed earlier in this boot: the
                           * domains fall back to the empty entry */
} PmAutoSceneChoice;

/* Resolve the scene the domains are driven by.  @reported is wident's
 * dominant.scenario (NULL or "" when there is none); @failed holds the scene
 * ids that failed since startup (may be NULL).  Whether the table has an
 * entry for the scene does not change the answer: a missing entry is an
 * empty entry and is resolved by the caller's table lookup. */
PmAutoSceneChoice pm_auto_scene_choose(const gchar *reported, GHashTable *failed);

/* TRUE when a new automatic switch may start at @now_sec.
 * @last_switch_sec is the monotonic second the previous automatic switch
 * started (<= 0 when none has started yet), @cooldown_sec the configured
 * minimum distance between two switches.  The first switch after startup is
 * never held back. */
gboolean pm_auto_cooldown_elapsed(gint64 now_sec, gint64 last_switch_sec,
                                  gint cooldown_sec);

/* TRUE when @target already describes what the object runs: the strategy id
 * matches (a "none" target matches the empty current strategy) and the argv
 * matches element by element (NULL and empty argv are the same). */
gboolean pm_auto_target_matches(const PmSceneTarget *target,
                                const gchar *current, gchar **current_params);

/* Resolve the target @entry names for a domain.  An entry that names the
 * domain yields its own target, arguments included.  A key the entry leaves
 * out is resolved exactly like RestoreDefault: the target is then
 * @default_strategy ([Cpu]/[Cache]/[Io] DefaultStrategy) with no extra
 * arguments, and when that key is empty there is no target at all — FALSE is
 * returned, the evaluation produces no candidate for the domain and leaves
 * it as it runs, because RestoreDefault reports NoDefault for it and changes
 * nothing.  The resolved id stays borrowed from @entry or @default_strategy. */
gboolean pm_auto_resolve_target(const PmSceneTarget *entry,
                                const gchar *default_strategy,
                                PmSceneTarget *out);

/* Start the module: install the UseAuto() evaluation hook, subscribe to the
 * wident signals on the daemon's bus connection and run the first evaluation,
 * which finds no dominant scene yet.  Called only when [Auto] Enable is true
 * and after the backend created the object tree; it never fails. */
PmAuto *pm_auto_start(PmApp *app);

/* Detach from the bus, drop the timers and free the module.  Must run after
 * the backend shut down (its completion callbacks still reach the module)
 * and before pm_dbus_teardown() aborts the in-flight operations, whose
 * aborted completion path never calls the notification hook. */
void pm_auto_stop(PmAuto *m);

#endif /* SCHEDMGR_SCENE_AUTO_H */
