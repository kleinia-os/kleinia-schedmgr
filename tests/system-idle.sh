#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
#
# system-idle.sh — system 后端在空闲时不得重写 state.ini（每轮轮询做的是
# 序列化比对，内容不变就不落盘）；只有真实变化触发一次写入，之后稳定。
#
# system 后端以编译期 PM_SYSFS_ROOT 指向脚本生成的合成 sysfs 树运行
#（绝不读真实 /sys），在私有 session 总线上运行，全程不触发 polkit
#（没有任何授权路径被走到）。daemon 二进制变体编译到脚本的临时目录，
# 仓库工作树不留任何构建产物。
#
# 私有总线通路按可用性选择：优先 dbus-run-session（自带整条总线，脚本以
# --inner 在其环境内重入）；没有时用套接字激活的 dbus-broker-launch
# --scope user（监听套接字占 fd 3，sd_listen_fds 约定）。两条通路都不可
# 用时显式失败并说明缺什么；后台进程一律按 PID 回收。
#
# 工具需求：cc + pkg-config + glib2（gio-2.0）+ json-c、dbus-run-session 或
# dbus-broker-launch + python3（私有总线）。缺哪个都显式失败。
#
# 用法：bash tests/system-idle.sh

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SELF="$SCRIPT_DIR/$(basename "$0")"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
DAEMON_DIR="$REPO_DIR/daemon"

TMP="$(mktemp -d /tmp/schedmgr-idle-XXXXXX)"
DAEMON_PID=""
BUS_PID=""
PASS=0
FAIL=0

ok()   { echo "ok:   $*"; PASS=$((PASS + 1)); }
fail() { echo "FAIL: $*"; FAIL=$((FAIL + 1)); }

cleanup()
{
    [ -n "$DAEMON_PID" ] && kill "$DAEMON_PID" 2>/dev/null
    [ -n "$DAEMON_PID" ] && wait "$DAEMON_PID" 2>/dev/null
    # launcher 收到 SIGTERM 会连同它起的 broker 一起退出
    [ -n "$BUS_PID" ] && kill -TERM "$BUS_PID" 2>/dev/null
    [ -n "$BUS_PID" ] && wait "$BUS_PID" 2>/dev/null
    rm -rf "$TMP"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

die()
{
    echo "system-idle: FAIL: $*" >&2
    exit 1
}

for tool in cc pkg-config gdbus; do
    command -v "$tool" >/dev/null 2>&1 || die "$tool is not installed"
done
command -v python3 >/dev/null 2>&1 || die "python3 is not installed"

# ---- transport selection ---------------------------------------------------
# dbus-run-session brings its own session bus: re-enter this script as
# --inner inside its environment and use the inherited bus address.
# Otherwise fall back to the socket-activated dbus-broker-launch path in
# this process. Neither tool => explicit failure naming what to install.
if [ "${1:-}" != "--inner" ]; then
    if command -v dbus-run-session >/dev/null 2>&1; then
        echo "system-idle: transport = dbus-run-session"
        dbus-run-session -- bash "$SELF" --inner
        exit $?
    fi
    if ! command -v dbus-broker-launch >/dev/null 2>&1; then
        die "no private session bus tooling available (install dbus-run-session or dbus-broker-launch)"
    fi
    echo "system-idle: transport = socket-activated dbus-broker"
fi

# ---- synthetic sysfs + daemon variant -----------------------------------
FAKESYS="$TMP/fakesys"
mkdir -p "$FAKESYS/kernel/sched_ext"
echo disabled >"$FAKESYS/kernel/sched_ext/state"
for dev in sda nvme0n1; do
    mkdir -p "$FAKESYS/block/$dev/queue"
    echo "none [kyber] bfq mq-deadline" >"$FAKESYS/block/$dev/queue/scheduler"
done

GLB_CFLAGS="$(pkg-config --cflags gio-2.0)" || die "gio-2.0 development files are missing"
GLB_LIBS="$(pkg-config --libs gio-2.0)" || die "gio-2.0 development files are missing"
JSON_CFLAGS="$(pkg-config --cflags json-c)" || die "json-c development files are missing"
JSON_LIBS="$(pkg-config --libs json-c)" || die "json-c development files are missing"
# shellcheck disable=SC2086
cc -O2 -g -Wall -Wextra -std=gnu11 -DPM_SYSFS_ROOT="\"$FAKESYS\"" $GLB_CFLAGS $JSON_CFLAGS \
    -o "$TMP/schedmgrd-sysfs" \
    "$DAEMON_DIR/schedmgrd.c" "$DAEMON_DIR/schedmgr-core.c" \
    "$DAEMON_DIR/dbus-server.c" "$DAEMON_DIR/backend-sim.c" \
    "$DAEMON_DIR/scene-auto.c" "$DAEMON_DIR/backend-system.c" \
    $GLB_LIBS $JSON_LIBS \
    || die "cannot build the PM_SYSFS_ROOT daemon variant"

mkdir -p "$TMP/state"
cat >"$TMP/schedmgr.conf" <<EOF
[Io]
PollIntervalSec=1
EOF

# ---- private bus ---------------------------------------------------------
# The dbus-run-session transport already provides DBUS_SESSION_BUS_ADDRESS;
# the broker transport starts the launcher here (socket activation on fd 3).
if [ "${1:-}" = "--inner" ]; then
    [ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ] \
        || die "DBUS_SESSION_BUS_ADDRESS is not set in the dbus-run-session environment"
else
    python3 - "$TMP/bus" >/dev/null 2>&1 <<'PYEOF' &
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
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$TMP/bus"
    for i in $(seq 1 80); do
        if ! kill -0 "$BUS_PID" 2>/dev/null; then
            die "dbus-broker-launch exited during startup"
        fi
        if gdbus call --session --dest org.freedesktop.DBus \
            --object-path /org/freedesktop/DBus \
            --method org.freedesktop.DBus.ListNames >/dev/null 2>&1; then
            break
        fi
        [ "$i" -eq 80 ] && die "private dbus-broker never answered a bus call"
        sleep 0.1
    done
fi

# ---- daemon --------------------------------------------------------------
"$TMP/schedmgrd-sysfs" --backend=system --session \
    --config="$TMP/schedmgr.conf" --state-dir="$TMP/state" \
    --strategies="$DAEMON_DIR/strategies.ini" \
    >"$TMP/daemon.log" 2>&1 &
DAEMON_PID=$!
for i in $(seq 1 60); do
    gdbus call --session --dest io.kleinia.SchedMgr \
        --object-path /io/kleinia/SchedMgr \
        --method org.freedesktop.DBus.Peer.Ping >/dev/null 2>&1 && break
    if ! kill -0 "$DAEMON_PID" 2>/dev/null; then
        echo "---- daemon log ----" >&2
        cat "$TMP/daemon.log" >&2
        die "schedmgrd exited during startup"
    fi
    [ "$i" -eq 60 ] && die "schedmgrd never answered on the private bus"
    sleep 0.1
done
ok "system-backend schedmgrd is up on the private bus"

STATE_INI="$TMP/state/state.ini"

# ---- idle: three poll cycles must not create or rewrite state.ini --------
sleep 4
if [ -e "$STATE_INI" ]; then
    fail "idle state.ini not written (file exists: $(wc -c <"$STATE_INI") bytes)"
else
    ok "idle state.ini not written"
fi

# ---- one real change: external elevator flip persists exactly once -------
echo "none [bfq] kyber mq-deadline" >"$FAKESYS/block/sda/queue/scheduler"
sleep 3
if [ ! -e "$STATE_INI" ]; then
    fail "external elevator change persisted state.ini"
else
    ok "external elevator change persisted state.ini"
fi
grep -q "sda=bfq" "$STATE_INI" \
    && ok "state.ini records the new raw elevator (sda=bfq)" \
    || fail "state.ini records the new raw elevator (sda=bfq): $(cat "$STATE_INI" | tr '\n' ' ')"
INODE1=$(stat -c %i "$STATE_INI")
MTIME1=$(stat -c %Y "$STATE_INI")

# ---- idle again: several poll cycles, inode/mtime must stay put ---------
sleep 4
INODE2=$(stat -c %i "$STATE_INI")
MTIME2=$(stat -c %Y "$STATE_INI")
if [ "$INODE1" = "$INODE2" ] && [ "$MTIME1" = "$MTIME2" ]; then
    ok "subsequent idle polls do not rewrite state.ini"
else
    fail "subsequent idle polls do not rewrite state.ini (inode $INODE1->$INODE2, mtime $MTIME1->$MTIME2)"
fi

# ---- daemon exits cleanly on SIGTERM ------------------------------------
kill "$DAEMON_PID" 2>/dev/null
wait "$DAEMON_PID" 2>/dev/null
DAEMON_PID=""
RC=$?
[ "$RC" -eq 0 ] && ok "daemon exited cleanly on SIGTERM (rc=0)" \
    || fail "daemon exited cleanly on SIGTERM (rc=$RC)"

if grep -qi "CRITICAL\|WARNING" "$TMP/daemon.log"; then
    fail "daemon log free of CRITICAL/WARNING"
    grep -i "CRITICAL\|WARNING" "$TMP/daemon.log" | head -n 5
else
    ok "daemon log free of CRITICAL/WARNING"
fi

echo
echo "system-idle: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
