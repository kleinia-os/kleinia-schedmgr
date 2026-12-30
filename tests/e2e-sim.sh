#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
#
# e2e-sim.sh — end-to-end test of schedmgrd/schedmgr against the sim
# backend, followed by the gjs cross-client check (tests/cross-client.gjs)
# against the same daemon.
#
# The test never touches the system bus, the real /sys or any real
# process: the daemon always runs with --backend=sim, and the bus is
# always a private one.  Transport selection, first available wins:
#   1. dbus-run-session            (fully private session bus)
#   2. socket-activated dbus-broker-launch --scope user
#                                  (private session bus; the listener socket
#                                   is created by python3 on fd 3, the
#                                   sd_listen_fds contract)
# No private bus tooling => the script fails and names what is missing;
# it never falls back to the user's session bus and never kills processes
# by pattern — everything is tracked and reaped by PID.
#
# PM_E2E_FORCE_MODE=<run-session|broker> pins the transport; an unknown
# value is an error.
#
# Usage: tests/e2e-sim.sh

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SELF="$SCRIPT_DIR/$(basename "$0")"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DAEMON_DIR="$REPO_DIR/daemon"
SCHEDMGRD="$DAEMON_DIR/schedmgrd"
SCHEDMGRCTL="$DAEMON_DIR/schedmgr"
CROSS_CLIENT="$SCRIPT_DIR/cross-client.gjs"

TMPDIR_E2E="$(mktemp -d /tmp/schedmgr-e2e-XXXXXX)"
MON_LOG="$TMPDIR_E2E/monitor.log"
OUT_LOG="$TMPDIR_E2E/out.txt"
DAEMON_LOG="$TMPDIR_E2E/schedmgrd.log"
DAEMON_PID=""
BUS_PID=""
PASS=0
FAIL=0

cleanup()
{
    [ -n "$DAEMON_PID" ] && kill "$DAEMON_PID" 2>/dev/null
    [ -n "$DAEMON_PID" ] && wait "$DAEMON_PID" 2>/dev/null
    # dbus-broker-launch exits together with its broker child on SIGTERM
    [ -n "$BUS_PID" ] && kill "$BUS_PID" 2>/dev/null
    [ -n "$BUS_PID" ] && wait "$BUS_PID" 2>/dev/null
    rm -rf "$TMPDIR_E2E"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

ok()   { echo "ok:   $*"; PASS=$((PASS + 1)); }
fail() { echo "FAIL: $*"; FAIL=$((FAIL + 1)); }

# check <desc> <cmd...>            — command must succeed
check()
{
    local desc="$1"; shift
    if "$@" >"$OUT_LOG" 2>&1; then
        ok "$desc"
    else
        fail "$desc: $(head -n 2 "$OUT_LOG" | tr '\n' ' ')"
    fi
}

# check_grep <desc> <pattern> <cmd...> — command must succeed and output
# must contain the pattern
check_grep()
{
    local desc="$1" pat="$2"; shift 2
    if "$@" >"$OUT_LOG" 2>&1 && grep -q -- "$pat" "$OUT_LOG"; then
        ok "$desc"
    else
        fail "$desc: $(head -n 3 "$OUT_LOG" | tr '\n' ' ')"
    fi
}

# check_domain <desc> <domain-heading> <pattern> <cmd...> — like
# check_grep, but the pattern is matched only inside the `Domain: <name>`
# section of the status output (headings read `Domain: Cpu (path)`), so
# one domain's state can never satisfy another domain's assertion
check_domain()
{
    local desc="$1" domain="$2" pat="$3"; shift 3
    if "$@" >"$OUT_LOG" 2>&1 && \
        sed -n "/^Domain: $domain /,/^\$/p" "$OUT_LOG" | grep -q -- "$pat"
    then
        ok "$desc"
    else
        fail "$desc: $(sed -n "/^Domain: $domain /,/^\$/p" "$OUT_LOG" | head -n 3 | tr '\n' ' ')"
    fi
}

# check_fail <desc> <err-pattern> <cmd...> — command must fail with the
# given error text on stderr
check_fail()
{
    local desc="$1" pat="$2"; shift 2
    if "$@" >"$OUT_LOG" 2>&1; then
        fail "$desc: unexpectedly succeeded"
    elif ! grep -q -- "$pat" "$OUT_LOG"; then
        fail "$desc: wrong error: $(head -n 2 "$OUT_LOG" | tr '\n' ' ')"
    else
        ok "$desc"
    fi
}

# ---------------- the actual test suite ----------------

start_daemon()
{
    local conf=""
    [ -f "$TMPDIR_E2E/schedmgr.conf" ] && conf="--config=$TMPDIR_E2E/schedmgr.conf"
    # shellcheck disable=SC2086
    LANG=zh_CN.UTF-8 "$SCHEDMGRD" $PM_E2E_DAEMON_ARGS --backend=sim $conf \
        --state-dir="$TMPDIR_E2E/state" \
        --strategies="$REPO_DIR/daemon/strategies.ini" \
        >"$DAEMON_LOG" 2>&1 &
    DAEMON_PID=$!
}

stop_daemon()
{
    if [ -n "$DAEMON_PID" ]; then
        kill "$DAEMON_PID" 2>/dev/null
        wait "$DAEMON_PID" 2>/dev/null
        local rc=$?
        DAEMON_PID=""
        # SIGTERM must shut the daemon down cleanly (exit 0); anything
        # else means the shutdown path misbehaves
        if [ "$rc" -ne 0 ]; then
            fail "schedmgrd exited cleanly on SIGTERM (rc=$rc)"
            echo "---- daemon log tail ----"
            tail -n 10 "$DAEMON_LOG"
            return 1
        fi
        ok "schedmgrd exited cleanly on SIGTERM"
    fi
    return 0
}

wait_for_daemon()
{
    local i
    for i in $(seq 1 60); do
        if "${CTL[@]}" status >/dev/null 2>&1; then
            return 0
        fi
        if ! kill -0 "$DAEMON_PID" 2>/dev/null; then
            return 1
        fi
        sleep 0.1
    done
    return 1
}

run_tests()
{
    # config exercising the device-default machinery and the loader-domain
    # keys; the cache cgroup points inside the test's temp directory (the
    # sim backend never touches cgroups, but the test must not name a real
    # system path)
    cat >"$TMPDIR_E2E/schedmgr.conf" <<EOF
[Cpu]
DefaultStrategy=none

[Io.DeviceDefaults]
sda=bfq

[Io]
IoxDirs=/usr/bin:/usr/local/bin

[Cache]
CaxDirs=/usr/bin
WatchDir=/var/tmp
Cgroup=$TMPDIR_E2E/cache_ext_schedmgr
EOF

    start_daemon
    if ! wait_for_daemon; then
        fail "schedmgrd started and is reachable"
        echo "---- daemon log ----"
        cat "$DAEMON_LOG"
        return 1
    fi
    ok "schedmgrd started and is reachable"

    # --- 1. status ------------------------------------------------
    check_grep "status: sim backend"            "Backend:.*sim"                  "${CTL[@]}" status
    check_grep "status: kernel release"        "Kernel:.*[0-9]"                 "${CTL[@]}" status
    check_domain "status: cpu initially none"  "Cpu"  "Current:.*(none)"       "${CTL[@]}" status
    check_grep "status: 3 devices"             "Block devices (3)"              "${CTL[@]}" status
    check_grep "status: sda present"           "sda .*kyber"                    "${CTL[@]}" status

    # --- 2. strategy lists (EEVDF + scx_*, cax_*, iox_* sets) -----
    check_grep "cpu list: scx_agent"             "scx_agent"                      "${CTL[@]}" cpu list
    check_grep "cpu list: none present"          "none"                           "${CTL[@]}" cpu list
    check_grep "cache list: cax_mru"             "cax_mru"                        "${CTL[@]}" cache list
    check_grep "cache list: no none entry"       "cax_s3fifo"                     "${CTL[@]}" cache list
    check_grep "io list: global iox_fifo"        "iox_fifo"                       "${CTL[@]}" io list
    check_grep "io policy list: iox_wedf"        "iox_wedf"                       "${CTL[@]}" io policy list
    check_grep "io list sda: native kyber"       "kyber"                          "${CTL[@]}" io list sda
    check_grep "io list sda: iox entries listed" "iox_fifo"                       "${CTL[@]}" io list sda
    check_grep "io devices: nvme0n1"             "nvme0n1 .*kyber"                "${CTL[@]}" io devices
    check_grep "io devices: 3 rows"              "Block devices (3)"              "${CTL[@]}" io devices

    # --- 3. cpu apply/stop/restart cycle --------------------------
    check       "cpu apply scx_agent"                                               "${CTL[@]}" cpu apply scx_agent
    check_domain "status: current scx_agent"     "Cpu"  "Current:.*scx_agent"     "${CTL[@]}" status
    check       "cpu apply with params"                                            "${CTL[@]}" cpu apply scx_simple --slice-ms 20
    check_domain "status: params recorded"       "Cpu"  "scx_simple (params: --slice-ms 20)" "${CTL[@]}" status
    check       "cpu restart"                                                      "${CTL[@]}" cpu restart
    check_domain "status: restart kept strategy" "Cpu"  "Current:.*scx_simple"    "${CTL[@]}" status
    check       "cpu stop"                                                         "${CTL[@]}" cpu stop
    check_domain "status: cpu stopped"           "Cpu"  "Current:.*(none)"        "${CTL[@]}" status

    # --- 4. cache full chain (apply / params / stop / restart) ----
    check       "cache apply cax_mru"                                              "${CTL[@]}" cache apply cax_mru
    check_domain "status: cache cax_mru"         "Cache" "Current:.*cax_mru" "${CTL[@]}" status
    check       "cache apply cax_lhd with -w override"                             "${CTL[@]}" cache apply cax_lhd -w /tmp/schedmgr-watch
    check_domain "status: cache params recorded" "Cache" "cax_lhd.*-w /tmp/schedmgr-watch" "${CTL[@]}" status
    check       "cache stop"                                                       "${CTL[@]}" cache stop
    check_domain "status: cache stopped"         "Cache" "Current:       (none)"  "${CTL[@]}" status
    check       "cache restart (last strategy)"                                    "${CTL[@]}" cache restart
    check_domain "status: cache restarted cax_lhd" "Cache" "Current:.*cax_lhd" "${CTL[@]}" status
    # loader domains accept ApplyStrategy("none") even though the cache
    # list does not advertise it (idle-stop signal behavior, C12); the
    # global Io list does carry none, so both sides are exercised
    check       "cache apply none accepted"                                        "${CTL[@]}" cache apply none
    check_domain "status: cache none applied"    "Cache" "Current:       (none)"  "${CTL[@]}" status
    check       "io policy apply none accepted"                                    "${CTL[@]}" io policy apply none
    check_domain "status: global io none applied" "Io"   "Current:       (none)"  "${CTL[@]}" status

    # --- 5. global iox policy: apply / switch / stop --------------
    check       "io policy apply iox_fifo"                                         "${CTL[@]}" io policy apply iox_fifo
    check_domain "status: global io iox_fifo"    "Io"   "Current:.*iox_fifo" "${CTL[@]}" status
    check       "io policy apply iox_wedf (switch)"                                "${CTL[@]}" io policy apply iox_wedf
    check_domain "status: global io iox_wedf"    "Io"   "Current:.*iox_wedf" "${CTL[@]}" status
    check       "io policy stop"                                                   "${CTL[@]}" io policy stop
    check_domain "status: global io stopped"     "Io"   "Current:       (none)"   "${CTL[@]}" status

    # --- 6. device apply(iox): two devices, single-select linkage -
    check       "io apply sda iox_fifo"                                            "${CTL[@]}" io apply sda iox_fifo
    check_grep "io devices: sda effective iox_fifo" "sda .*iox_fifo"              "${CTL[@]}" io devices
    check       "io apply nvme0n1 iox_wedf"                                        "${CTL[@]}" io apply nvme0n1 iox_wedf
    check_grep "io devices: nvme0n1 iox_wedf"    "nvme0n1 .*iox_wedf"             "${CTL[@]}" io devices
    check_grep "io devices: sda follows global"  "sda .*iox_wedf"                 "${CTL[@]}" io devices
    check       "global io policy stop"                                            "${CTL[@]}" io stop
    check_grep "io devices: sda falls back to scx_io" "sda .*scx_io"              "${CTL[@]}" io devices

    # --- 7. signals via schedmgr monitor -------------------------
    ("${CTL[@]}" monitor 6 >"$MON_LOG" 2>&1) &
    local MON_PID=$!
    sleep 0.5
    "${CTL[@]}" cpu apply scx_central >/dev/null 2>&1
    sleep 0.3
    "${CTL[@]}" cache apply cax_mru >/dev/null 2>&1
    sleep 0.3
    "${CTL[@]}" sim-hotplug add sdb >/dev/null 2>&1
    wait "$MON_PID" 2>/dev/null
    grep -q "StrategyChanged strategy='scx_central'" "$MON_LOG" \
        && ok "signal: cpu StrategyChanged"   || fail "signal: cpu StrategyChanged"
    grep -q "StrategyChanged strategy='cax_mru'" "$MON_LOG" \
        && ok "signal: cache StrategyChanged" || fail "signal: cache StrategyChanged"
    grep -q "PropertiesChanged iface=io.kleinia.Sched1 CurrentStrategy" "$MON_LOG" \
        && ok "signal: PropertiesChanged"     || fail "signal: PropertiesChanged"
    grep -q "DevicesChanged" "$MON_LOG" \
        && ok "signal: DevicesChanged"        || fail "signal: DevicesChanged"
    "${CTL[@]}" sim-hotplug remove sdb >/dev/null 2>&1

    # raw gdbus monitor check (gdbus ships with the GLib tooling the
    # daemon build already requires)
    if [ -z "${PM_E2E_DIRECT:-}" ]; then
        local GLOG="$TMPDIR_E2E/gdbus-monitor.log"
        timeout 4 gdbus monitor $PM_E2E_CTL_ARGS \
            --dest io.kleinia.SchedMgr >"$GLOG" 2>&1 &
        local GPID=$!
        sleep 0.5
        "${CTL[@]}" cpu apply scx_agent >/dev/null 2>&1
        wait "$GPID" 2>/dev/null
        grep -q "StrategyChanged" "$GLOG" \
            && ok "gdbus monitor sees StrategyChanged" \
            || fail "gdbus monitor sees StrategyChanged"
    fi

    # --- 8. error paths (NoSuchStrategy / NotAvailable / ...) -----
    check_fail "bogus cache strategy"  "NoSuchStrategy"                           "${CTL[@]}" cache apply bogus
    check_fail "bogus iox strategy"    "NoSuchStrategy"                           "${CTL[@]}" io policy apply iox_bogus
    check_fail "bogus io scheduler"    "NoSuchStrategy"                          "${CTL[@]}" io apply sda bogus
    check_fail "bogus device iox"      "NoSuchStrategy"                          "${CTL[@]}" io apply sda iox_bogus
    check_fail "cache has no default"  "NoDefault"                               "${CTL[@]}" cache default
    check_fail "io policy has no default" "NoDefault"                            "${CTL[@]}" io default
    check_fail "hotplug duplicate dev" "already exists"                          "${CTL[@]}" sim-hotplug add sda
    check_fail "hotplug remove missing" "no such device"                         "${CTL[@]}" sim-hotplug remove nosuchdev
    check_fail "hotplug invalid name"  "invalid device name"                     "${CTL[@]}" sim-hotplug add dm-0
    check_fail "hotplug invalid action" "add' or 'remove"                        "${CTL[@]}" sim-hotplug poke sda
    # NotAvailable via the sim SetAvailable knob
    check       "sim-available io off"                                              "${CTL[@]}" sim-available io off
    check_fail "io policy stop while unavailable" "NotAvailable"                  "${CTL[@]}" io policy stop
    check_fail "io device iox while global off" "NotAvailable"                    "${CTL[@]}" io apply nvme0n1 iox_merge
    check       "sim-available io on"                                               "${CTL[@]}" sim-available io on
    check       "sim-available cache off"                                           "${CTL[@]}" sim-available cache off
    check_fail "cache apply while unavailable" "NotAvailable"                      "${CTL[@]}" cache apply cax_mru
    check       "sim-available cache on"                                            "${CTL[@]}" sim-available cache on
    check       "cache apply works again"                                           "${CTL[@]}" cache apply cax_mru

    # --- 9. per-device native io apply + config default -----------
    check       "io apply sda none"                                              "${CTL[@]}" io apply sda none
    check_grep "io devices: sda none"           "sda .*none"                     "${CTL[@]}" io devices
    check       "io stop sda restores default"                                   "${CTL[@]}" io stop sda
    check_grep "io devices: sda back to bfq"    "sda .*bfq"                      "${CTL[@]}" io devices

    # --- 10. hotplug lifecycle -------------------------------------
    check       "hotplug add sdb"                                                "${CTL[@]}" sim-hotplug add sdb
    check_grep "io devices: now 4"              "Block devices (4)"              "${CTL[@]}" io devices
    check_grep "io devices: sdb listed"         "sdb .*none .*simulated block device" "${CTL[@]}" io devices
    check       "io apply on hotplugged device"                                  "${CTL[@]}" io apply sdb kyber
    check_grep "io devices: sdb kyber"          "sdb .*kyber"                    "${CTL[@]}" io devices
    check       "hotplug remove sdb"                                             "${CTL[@]}" sim-hotplug remove sdb
    check_grep "io devices: back to 3"          "Block devices (3)"              "${CTL[@]}" io devices
    check       "hotplug re-add works"                                           "${CTL[@]}" sim-hotplug add sdb
    check       "hotplug remove again"                                           "${CTL[@]}" sim-hotplug remove sdb

    # --- 11. cpu default -------------------------------------------
    check       "cpu default applies configured default"                          "${CTL[@]}" cpu default
    check_domain "status: cpu none after default" "Cpu"  "Current:.*(none)"       "${CTL[@]}" status

    # --- 12. daemon restart: fresh state --------------------------
    stop_daemon || return 1
    start_daemon
    if ! wait_for_daemon; then
        fail "schedmgrd restarted"
        return 1
    fi
    ok "schedmgrd restarted"
    check_domain "restart: fresh sim state"     "Cpu"  "Current:       (none)"   "${CTL[@]}" status
    check_grep "restart: devices back"          "Block devices (3)"              "${CTL[@]}" io devices
    check_fail "restart: cpu restart has nothing" "NotRunning"                  "${CTL[@]}" cpu restart

    # --- 13. daemon contract over gdbus: ListDomains, the five-field
    #         strategy list, the change history and BlockDevice1 ---------
    GDBUS=(gdbus call $PM_E2E_CTL_ARGS --dest io.kleinia.SchedMgr)
    check_grep "ListDomains reports the cpu domain" "'/io/kleinia/SchedMgr/Cpu', 'cpu', 'CPU'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr \
        --method io.kleinia.Manager1.ListDomains
    check_grep "ListDomains reports the cache domain" "'/io/kleinia/SchedMgr/Cache', 'cache', 'Page Cache'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr \
        --method io.kleinia.Manager1.ListDomains
    check_grep "ListDomains reports the io domain" "'/io/kleinia/SchedMgr/Io', 'io', 'Disk'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr \
        --method io.kleinia.Manager1.ListDomains
    # the daemon runs under LANG=zh_CN.UTF-8: its strings stay English msgids,
    # translation is the client's job
    check_grep "Description is an English msgid" "'CPU scheduler'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Cpu \
        --method org.freedesktop.DBus.Properties.Get io.kleinia.Sched1 Description
    check_grep "ListStrategies carries catalog metadata" \
        "'scx_agent', 'System agents first'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Cpu \
        --method io.kleinia.Sched1.ListStrategies
    check_grep "ListStrategyGroups keeps group order; an unregistered strategy follows with no description" \
        "('Desktop', ''), ('', '')" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Cpu \
        --method io.kleinia.Sched1.ListStrategyGroups
    check_grep "ListStrategyGroups carries the catalog GroupDescription" \
        "('Kleinia policies', ''), ('Test policies', 'For testing that loading and observation work; not meant for everyday use.')" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Io \
        --method io.kleinia.Sched1.ListStrategyGroups
    check_grep "a device reports its ungrouped strategies with no description" \
        "('', ''), ('Kleinia policies', '')" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Io/nvme0n1 \
        --method io.kleinia.Sched1.ListStrategyGroups
    check       "cpu apply scx_agent (history baseline)"                         "${CTL[@]}" cpu apply scx_agent
    check       "cpu apply scx_simple (history move)"                           "${CTL[@]}" cpu apply scx_simple
    check_grep "PreviousStrategy follows the change" "'scx_agent'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Cpu \
        --method org.freedesktop.DBus.Properties.Get io.kleinia.Sched1 PreviousStrategy
    {
        LAST_CHANGED="$("${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Cpu \
            --method org.freedesktop.DBus.Properties.Get io.kleinia.Sched1 LastChangedAt 2>&1)"
        case "$LAST_CHANGED" in
        *"int64 0"*|*"int64 0>"*) fail "LastChangedAt is stamped on a confirmed change: $LAST_CHANGED" ;;
        *int64*) ok "LastChangedAt is stamped on a confirmed change" ;;
        *) fail "LastChangedAt is stamped on a confirmed change: $LAST_CHANGED" ;;
        esac
    }
    check       "cpu stop (history move)"                                       "${CTL[@]}" cpu stop
    check_grep "PreviousStrategy after stop is the stopped strategy" "'scx_simple'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Cpu \
        --method org.freedesktop.DBus.Properties.Get io.kleinia.Sched1 PreviousStrategy
    "${CTL[@]}" cpu apply bogus >/dev/null 2>&1
    check_grep "failed apply leaves the history alone" "'scx_simple'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Cpu \
        --method org.freedesktop.DBus.Properties.Get io.kleinia.Sched1 PreviousStrategy
    check_grep "BlockDevice1.Name" "'sda'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Io/sda \
        --method org.freedesktop.DBus.Properties.Get io.kleinia.BlockDevice1 Name
    check_grep "BlockDevice1.Model" "'SATA SSD 512G'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Io/sda \
        --method org.freedesktop.DBus.Properties.Get io.kleinia.BlockDevice1 Model
    check_grep "BlockDevice1.SizeBytes" "uint64 512000000000" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Io/sda \
        --method org.freedesktop.DBus.Properties.Get io.kleinia.BlockDevice1 SizeBytes
    # automatic mode is off in this configuration: the domains report
    # Mode=manual and the manager answers AutoEnabled=false
    check_grep "a domain reports Mode=manual while [Auto] Enable is false" "'manual'" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr/Cpu \
        --method org.freedesktop.DBus.Properties.Get io.kleinia.Sched1 Mode
    check_grep "Manager1 reports AutoEnabled=false" "false" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr \
        --method org.freedesktop.DBus.Properties.Get io.kleinia.Manager1 AutoEnabled
    check_grep "Manager1 reports an empty Scene" "''" \
        "${GDBUS[@]}" --object-path /io/kleinia/SchedMgr \
        --method org.freedesktop.DBus.Properties.Get io.kleinia.Manager1 Scene

    # --- 14. gjs cross-client check against the same daemon ------
    if ! command -v gjs >/dev/null 2>&1; then
        fail "cross-client ran (gjs is not installed — install gjs to run the full suite)"
    else
        if gjs -m "$CROSS_CLIENT" >"$OUT_LOG" 2>&1; then
            ok "cross-client (extension proxies vs real daemon)"
        else
            fail "cross-client (extension proxies vs real daemon): $(grep -E 'FATAL|FAIL' "$OUT_LOG" | head -n 3 | tr '\n' ' ')"
        fi
    fi

    stop_daemon || return 1
    return 0
}

# ---------------- bus / transport selection ----------------

run_inner()
{
    CTL=("$SCHEDMGRCTL" $PM_E2E_CTL_ARGS)
    run_tests
    echo
    echo "e2e-sim: $PASS passed, $FAIL failed"
    [ "$FAIL" -eq 0 ]
}

# both transports are fully private session buses: daemon + ctl use
# --session so they can never fall through to the system bus
run_with_private_bus()
{
    PM_E2E_DAEMON_ARGS="--session"
    PM_E2E_CTL_ARGS="--session"
    export PM_E2E_DAEMON_ARGS PM_E2E_CTL_ARGS
    "$SELF" --inner
}

# socket-activated dbus-broker-launch: python3 creates the listening
# socket on fd 3 (sd_listen_fds contract), execs the launcher in place
# (PID preserved so LISTEN_PID matches), and is reaped by PID afterwards
run_with_broker()
{
    local BUS_SOCK="$TMPDIR_E2E/bus"
    python3 - "$BUS_SOCK" >"$TMPDIR_E2E/broker.log" 2>&1 <<'PYEOF' &
import os, socket, sys

server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind(sys.argv[1])
server.listen(64)
if server.fileno() != 3:
    os.dup2(server.fileno(), 3)
os.set_inheritable(3, True)
env = dict(os.environ, LISTEN_FDS="1", LISTEN_PID=str(os.getpid()))
os.execvpe("dbus-broker-launch", ["dbus-broker-launch", "--scope", "user"], env)
PYEOF
    BUS_PID=$!
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$BUS_SOCK"
    local i
    for i in $(seq 1 80); do
        if ! kill -0 "$BUS_PID" 2>/dev/null; then
            echo "e2e-sim: FAIL: dbus-broker-launch exited during startup:" >&2
            cat "$TMPDIR_E2E/broker.log" >&2
            return 1
        fi
        if gdbus call --session --dest org.freedesktop.DBus \
            --object-path /org/freedesktop/DBus \
            --method org.freedesktop.DBus.ListNames >/dev/null 2>&1; then
            run_with_private_bus
            return
        fi
        sleep 0.1
    done
    echo "e2e-sim: FAIL: private dbus-broker never answered a bus call:" >&2
    cat "$TMPDIR_E2E/broker.log" >&2
    return 1
}

select_mode()
{
    if [ -n "${PM_E2E_FORCE_MODE:-}" ]; then
        case "$PM_E2E_FORCE_MODE" in
        run-session|broker) echo "$PM_E2E_FORCE_MODE" ;;
        *)
            echo "e2e-sim: unknown PM_E2E_FORCE_MODE '$PM_E2E_FORCE_MODE'" \
                "(supported: run-session, broker)" >&2
            echo invalid
            ;;
        esac
        return
    fi
    if command -v dbus-run-session >/dev/null 2>&1; then
        echo run-session
        return
    fi
    if command -v dbus-broker-launch >/dev/null 2>&1 && command -v python3 >/dev/null 2>&1; then
        echo broker
        return
    fi
    echo none
}

main()
{
    local mode

    # inner invocation? --private-bus is the dbus-run-session entry point:
    # the bus (and DBUS_SESSION_BUS_ADDRESS) already exist in this
    # environment, only the daemon/ctl arguments are still missing
    if [ "${1:-}" = "--inner" ]; then
        run_inner
        return
    fi
    if [ "${1:-}" = "--private-bus" ]; then
        run_with_private_bus
        return
    fi

    if [ ! -x "$SCHEDMGRD" ] || [ ! -x "$SCHEDMGRCTL" ]; then
        echo "e2e-sim: building daemon first..."
        make -C "$DAEMON_DIR" || { echo "e2e-sim: build failed"; exit 1; }
    fi
    if ! command -v gdbus >/dev/null 2>&1; then
        echo "e2e-sim: FAIL: gdbus is not installed (part of the GLib tooling)" >&2
        exit 1
    fi

    mode="$(select_mode)"
    case "$mode" in
    run-session)
        echo "e2e-sim: transport = dbus-run-session"
        dbus-run-session -- "$SELF" --private-bus
        exit $?
        ;;
    broker)
        echo "e2e-sim: transport = socket-activated dbus-broker"
        run_with_broker
        exit $?
        ;;
    invalid)
        exit 2
        ;;
    *)
        echo "e2e-sim: FAIL: no private session bus tooling available" >&2
        echo "e2e-sim:        install dbus-run-session or dbus-broker-launch (+ python3)" >&2
        exit 1
        ;;
    esac
}

main "$@"
