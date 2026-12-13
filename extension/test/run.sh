#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
#
# run.sh — GNOME Shell 扩展的 gjs 测试入口：在一条私有 session 总线上依次运行
#   client-test.js      app/mock-schedmgrd.py 提供 io.kleinia.SchedMgr 时的客户端层测试
#   focus-test.js       FocusPublisher 广播 io.kleinia.Focus1 的测试
#   indicator-test.js   扩展指示器（extension.js）对 daemon 重启 / 错误分类 /
#                       失败提示持久 / disable 清理的行为——需要 Mutter 的
#                       Meta typelib（gi://Meta）；本脚本自动发现并经
#                       GI_TYPELIB_PATH 提供给 gjs，缺失时以失败退出并给
#                       出安装包名
#
# 私有总线按下面的顺序取第一个可用的，都不可用时以失败退出（不静默跳过）：
#   1. dbus-run-session                               完全私有的 session 总线
#   2. 套接字激活的 dbus-broker-launch --scope user   宿主只有 dbus-broker 时
#   3. python3 Gio.TestDBus                           经 GLib 起 PATH 上的 dbus-daemon
# 没有 gjs 时同样以失败退出（没有解释器，测试无从跑起）。
#
# 测试进程一律以 GIO_USE_VFS=local 运行。GIO 默认会经 session 总线找 GVFS 守护
# 进程，在私有总线上这次激活永远等不到（每次启动白等 25 秒）；而
# dbus-broker-launch 处理激活请求时会去调用宿主的 systemctl --user。测试总线
# 必须与真实会话互不相扰。
#
# 用法：bash extension/test/run.sh

set -u

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
SELF="$SCRIPT_DIR/$(basename "$0")"
REPO_DIR="$(cd "$SCRIPT_DIR/../.." && pwd)"
MOCK="$REPO_DIR/app/mock-schedmgrd.py"
# 外层调用用它放总线套接字，--inner 调用用它放 mock 守护进程的日志
TMP_DIR="$(mktemp -d /tmp/schedmgr-ext-test-XXXXXX)" || {
    echo "run.sh: FAIL: cannot create a temp dir under /tmp"
    exit 1
}
MOCK_LOG="$TMP_DIR/mock.log"
BROKER_LOG="$TMP_DIR/broker.log"
MOCK_PID=""
BUS_PID=""

# 对总线做一次真实的调用往返；地址经环境变量传入，不拼进脚本
BUS_PROBE="const Gio = imports.gi.Gio; const GLib = imports.gi.GLib;
const conn = Gio.DBusConnection.new_for_address_sync(
    GLib.getenv('DBUS_SESSION_BUS_ADDRESS'),
    Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
    Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, null, null);
conn.call_sync('org.freedesktop.DBus', '/org/freedesktop/DBus',
    'org.freedesktop.DBus', 'ListNames', null, null,
    Gio.DBusCallFlags.NONE, 2000, null);
conn.close_sync(null);"

cleanup()
{
    [ -n "$MOCK_PID" ] && kill "$MOCK_PID" 2>/dev/null
    [ -n "$MOCK_PID" ] && wait "$MOCK_PID" 2>/dev/null
    # launcher 收到 SIGTERM 会连同它起的 broker 一起退出
    [ -n "$BUS_PID" ] && kill -TERM "$BUS_PID" 2>/dev/null
    [ -n "$BUS_PID" ] && wait "$BUS_PID" 2>/dev/null
    rm -rf "$TMP_DIR"
}
# 信号也走正常退出路径，保证 cleanup 执行
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

export GIO_USE_VFS=local

# sd_listen_fds 约定：监听套接字必须占 fd 3，LISTEN_PID 必须等于 launcher 自己的
# PID。python3 建好监听套接字后直接 exec 成 dbus-broker-launch（PID 不变），
# LISTEN_PID 才对得上；建监听用的原来那份 fd 随 exec 关闭，不会多留持有者。
start_broker()
{
    export DBUS_SESSION_BUS_ADDRESS="unix:path=$TMP_DIR/bus"
    python3 - "$TMP_DIR/bus" >"$BROKER_LOG" 2>&1 <<'PYEOF' &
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
}

# 等总线能应答一次调用；launcher 中途退出则直接判失败
wait_bus()
{
    local i
    for i in $(seq 1 80); do
        kill -0 "$BUS_PID" 2>/dev/null || return 1
        if gjs -c "$BUS_PROBE" 2>/dev/null; then
            return 0
        fi
        sleep 0.1
    done
    return 1
}

# 等 mock 守护进程在总线上占好名；它中途退出则直接判失败
wait_mock()
{
    local i
    for i in $(seq 1 100); do
        grep -q "ready on" "$MOCK_LOG" 2>/dev/null && return 0
        kill -0 "$MOCK_PID" 2>/dev/null || return 1
        sleep 0.1
    done
    return 1
}

# 指示器测试对 gi://Meta 做一次真实 import（临时 ESM 模块；gjs -c 的脚本
# 模式不走 ESM 解析），作为 typelib 可用性的探测
meta_probe()
{
    gjs -m "$TMP_DIR/meta-probe.mjs" >/dev/null 2>&1
}

# 在发行版的标准库目录下发现装着 Meta-<N>.typelib 的 mutter 私有目录
# （Debian/Ubuntu 是 /usr/lib/<triplet>/mutter-<N>/，Fedora 是
# /usr/lib64/mutter-<N>/；typelib 文件与目录同版本号）。ABI 号不进本脚本，
# mutter 升级换目录后无需改动；同机残留多份 ABI 时取号最大的一份。
find_meta_typelib_dir()
{
    shopt -s nullglob
    local candidates=(
        /usr/lib/*/mutter-*/Meta-*.typelib
        /usr/lib/mutter-*/Meta-*.typelib
        /usr/lib64/mutter-*/Meta-*.typelib
    )
    shopt -u nullglob
    local best="" best_n=-1 c n
    for c in "${candidates[@]}"; do
        n="${c%/Meta-*.typelib}"
        n="${n##*/mutter-}"
        case "$n" in
            ''|*[!0-9]*) continue ;;
        esac
        if [ "$n" -gt "$best_n" ]; then
            best_n=$n
            best="${c%/Meta-*.typelib}"
        fi
    done
    printf '%s' "$best"
}

run_inner()
{
    local rc_client=0 rc_focus=0 rc_indicator=0

    python3 "$MOCK" >"$MOCK_LOG" 2>&1 &
    MOCK_PID=$!
    # 挂死兜底由各测试文件自带的看门狗负责（超时退出码 2）。这里不另包
    # timeout：它会把 gjs 放进另一个进程组，终端的 Ctrl-C 就到不了 gjs。
    if wait_mock; then
        gjs -m "$SCRIPT_DIR/client-test.js"
        rc_client=$?
    else
        echo "run.sh: FAIL: app/mock-schedmgrd.py did not come up:"
        cat "$MOCK_LOG"
        rc_client=1
    fi
    kill "$MOCK_PID" 2>/dev/null
    wait "$MOCK_PID" 2>/dev/null
    MOCK_PID=""

    gjs -m "$SCRIPT_DIR/focus-test.js"
    rc_focus=$?

    # 指示器测试需要 Mutter 的 Meta typelib（extension.js 硬导入 gi://Meta）。
    # 它不在 gjs 的默认 introspection 目录里，而是随 mutter ABI 放在私有库
    # 目录下：先直接探测，失败时自动发现并把目录加进 GI_TYPELIB_PATH 再探
    # 一次；仍不可用就以失败退出并说明缺什么、怎么装，绝不静默跳过。
    cat >"$TMP_DIR/meta-probe.mjs" <<'EOF'
import Meta from 'gi://Meta';
EOF
    if ! meta_probe; then
        meta_dir="$(find_meta_typelib_dir)"
        if [ -n "$meta_dir" ]; then
            export GI_TYPELIB_PATH="${GI_TYPELIB_PATH:+$GI_TYPELIB_PATH:}$meta_dir"
        fi
    fi
    if ! meta_probe; then
        echo "run.sh: FAIL: the Mutter typelib (gi://Meta, imported by extension.js) is not available to gjs — the indicator test cannot run"
        echo "run.sh: install it with: Fedora: dnf install mutter; Debian/Ubuntu: apt install gir1.2-mutter-<ABI> (Ubuntu 24.04: gir1.2-mutter-14, Ubuntu 26.10: gir1.2-mutter-51)"
        echo "run.sh: the typelib lives in the private mutter-<ABI> library dir; this script adds it to GI_TYPELIB_PATH automatically once the package is installed"
        rc_indicator=1
        echo "run.sh: client-test rc=$rc_client, focus-test rc=$rc_focus, indicator-test rc=$rc_indicator"
        return 1
    fi
    for tool in glib-compile-resources glib-compile-schemas; do
        if ! command -v "$tool" >/dev/null 2>&1; then
            echo "run.sh: FAIL: $tool is not installed (part of the GLib tooling, needed to load the shell stubs)"
            rc_indicator=1
            echo "run.sh: client-test rc=$rc_client, focus-test rc=$rc_focus, indicator-test rc=$rc_indicator"
            return 1
        fi
    done
    # 桩模块伪装 GNOME Shell 的 resource:// 布局；gsettings 走 keyfile
    # 后端 + 临时目录，与真实桌面互不相扰
    glib-compile-resources --sourcedir="$SCRIPT_DIR" \
        --target="$TMP_DIR/stubs.gresource" \
        "$SCRIPT_DIR/shell-stubs.gresource.xml" \
        >"$TMP_DIR/gresource.log" 2>&1 || {
        echo "run.sh: FAIL: cannot compile the shell stubs gresource:"
        cat "$TMP_DIR/gresource.log"
        rc_indicator=1
        echo "run.sh: client-test rc=$rc_client, focus-test rc=$rc_focus, indicator-test rc=$rc_indicator"
        return 1
    }
    mkdir -p "$TMP_DIR/config"
    SCHEMA_DIR="$TMP_DIR/schemas"
    mkdir -p "$SCHEMA_DIR"
    glib-compile-schemas --targetdir="$SCHEMA_DIR" \
        "$SCRIPT_DIR/../schedmgr@kleinia.io/schemas" \
        >"$TMP_DIR/schema.log" 2>&1 || {
        echo "run.sh: FAIL: cannot compile the extension schemas:"
        cat "$TMP_DIR/schema.log"
        rc_indicator=1
        echo "run.sh: client-test rc=$rc_client, focus-test rc=$rc_focus, indicator-test rc=$rc_indicator"
        return 1
    }
    GIO_USE_VFS=local \
    PROBE_GRESOURCE="$TMP_DIR/stubs.gresource" \
    PROBE_EXT_DIR="$SCRIPT_DIR/../schedmgr@kleinia.io" \
    MOCK_PATH="$MOCK" \
    GSETTINGS_BACKEND=keyfile \
    GSETTINGS_SCHEMA_DIR="$SCHEMA_DIR" \
    XDG_CONFIG_HOME="$TMP_DIR/config" \
        gjs -m "$SCRIPT_DIR/indicator-test.js"
    rc_indicator=$?

    echo
    echo "run.sh: client-test rc=$rc_client, focus-test rc=$rc_focus, indicator-test rc=$rc_indicator"
    [ "$rc_client" -eq 0 ] && [ "$rc_focus" -eq 0 ] && [ "$rc_indicator" -eq 0 ]
}

main()
{
    if [ "${1:-}" = "--inner" ]; then
        run_inner
        return
    fi

    if ! command -v gjs >/dev/null 2>&1; then
        echo "run.sh: FAIL: gjs is not installed — the extension tests cannot run"
        exit 1
    fi
    if [ ! -f "$MOCK" ]; then
        echo "run.sh: FAIL: $MOCK is missing"
        exit 1
    fi

    if command -v dbus-run-session >/dev/null 2>&1; then
        dbus-run-session -- "$SELF" --inner
        exit $?
    fi

    if command -v dbus-broker-launch >/dev/null 2>&1 &&
        command -v python3 >/dev/null 2>&1; then
        start_broker
        if ! wait_bus; then
            echo "run.sh: FAIL: private dbus-broker did not come up:"
            cat "$BROKER_LOG"
            exit 1
        fi
        "$SELF" --inner
        exit $?
    fi

    # Gio.TestDBus 只认 PATH 上的 dbus-daemon（或 G_TEST_DBUS_DAEMON 指定的程序）；
    # 找不到时 g_test_dbus_up() 会以致命错误中止整个进程，所以先确认它在，
    # 再试探 python3 的 gi 是否可用。
    testdbus_daemon="${G_TEST_DBUS_DAEMON:-}"
    if { [ -n "$testdbus_daemon" ] ||
         command -v dbus-daemon >/dev/null 2>&1; } &&
        python3 - <<'PYEOF' >/dev/null 2>&1
import gi
gi.require_version('Gio', '2.0')
from gi.repository import Gio
db = Gio.TestDBus()
db.up()
db.down()
PYEOF
    then
        python3 - "$SELF" <<'PYEOF'
import os, subprocess, sys
import gi
gi.require_version('Gio', '2.0')
from gi.repository import Gio
db = Gio.TestDBus()
db.up()
env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=db.get_bus_address())
rc = subprocess.call([sys.argv[1], '--inner'], env=env)
try:
    db.down()
except Exception:
    pass
sys.exit(rc)
PYEOF
        exit $?
    fi

    echo "run.sh: FAIL: no private session bus available"
    echo "run.sh:        install dbus-run-session (dbus-tools / dbus-broker) or"
    echo "run.sh:        dbus-broker-launch + python3, or dbus-daemon for Gio.TestDBus"
    exit 1
}

main "$@"
