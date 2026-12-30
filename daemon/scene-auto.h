// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
/*
 * scene-auto.h — the scene-driven decision module of schedmgrd.
 *
 * The module turns the system-wide dominant scene wident publishes into one
 * policy per domain (CPU, page cache, the global IO policy plus per-device
 * elevators), following the rules of the [Auto] section:
 *
 *  - the scene is wident's dominant.scenario; no dominant scene, a wident
 *    that is not on the bus, an id the mapping table does not hold and a
 *    scene whose switch failed all resolve to the built-in "desktop" entry;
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
 *    failed for the rest of this boot, the domains fall back to "desktop"
 *    immediately (cooldown or not), and the same scene is not attempted
 *    again.  A failing "desktop" target is only logged: "desktop" is the
 *    last fallback and retrying it would loop.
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

/* The built-in pseudo scene the table must hold: "no dominant scene", "wident
 * not on the bus", "scene id the table does not know" and "scene whose switch
 * failed" all resolve to it. */
#define PM_AUTO_DESKTOP "desktop"

typedef struct _PmAuto PmAuto;

/* Which table entry drives the domains for the reported scene, and why.
 * scene is borrowed: it points either into @reported or at the static
 * "desktop" literal. */
typedef struct {
    const gchar *scene;   /* table entry to evaluate, never NULL */
    gboolean     unknown; /* @reported has no entry in the table */
    gboolean     failed;  /* @reported failed earlier in this boot */
} PmAutoSceneChoice;

/* Resolve the scene the domains are driven by.  @reported is wident's
 * dominant.scenario (NULL or "" when there is none); @failed holds the scene
 * ids that failed since startup (may be NULL).  @table is only consulted for
 * membership, so a NULL table still yields "desktop". */
PmAutoSceneChoice pm_auto_scene_choose(const PmSceneTable *table,
                                      const gchar *reported,
                                      GHashTable *failed);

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

/* Start the module: install the UseAuto() evaluation hook, subscribe to the
 * wident signals on the daemon's bus connection and run the first evaluation
 * against the desktop scene.  Called only when [Auto] Enable is true and
 * after the backend created the object tree; it never fails. */
PmAuto *pm_auto_start(PmApp *app);

/* Detach from the bus, drop the timers and free the module.  Must run after
 * the backend shut down (its completion callbacks still reach the module)
 * and before pm_dbus_teardown() aborts the in-flight operations, whose
 * aborted completion path never calls the notification hook. */
void pm_auto_stop(PmAuto *m);

#endif /* SCHEDMGR_SCENE_AUTO_H */
