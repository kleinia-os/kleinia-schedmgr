#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""client-sim.py — schedmgr_client 对真实 schedmgrd（sim 后端）的契约测试。

在一条**私有**总线上运行，绝不接触用户的会话/系统总线，也不触碰真实
/sys、/proc 或任何真实策略进程：

  * 优先 dbus-run-session（完全私有的会话总线）；
  * 没有时用套接字激活的 dbus-broker-launch --scope user（监听套接字占
    fd 3，sd_listen_fds 约定）；
  * 两条通路都不可用 => 显式失败并说明缺什么，绝不回退到用户总线。

被测对象是 app/schedmgr_client.py；daemon 用 --backend=sim 与一份临时
策略目录（KLEINIA_CLIENT_SIM_CATALOG 可覆盖）启动，二进制路径默认
daemon/schedmgrd，可用 KLEINIA_CLIENT_SIM_DAEMON 覆盖。

断言：
  * ready 到达，三个域的 kind/title 正确；
  * 每域 ListStrategies 的每行是 5 元组（Strategy 的五个字段）；
  * 每域的 ListStrategyGroups 与策略表同序、带目录里的分组说明；
  * 连续两次 ApplyStrategy 后 PreviousStrategy 与 LastChangedAt 更新；
  * 设备 BlockDevice1 的 Model/SizeBytes 可读；
  * Sim1.SetAvailable(io,false) 后向设备应用 iox_* 触发真实
    StrategyFailed，客户端原样透传路径、策略与原因。

用法：python3 tests/client-sim.py
"""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
REPO_DIR = os.path.dirname(HERE)
APP_DIR = os.path.join(REPO_DIR, "app")
DAEMON = os.environ.get(
    "KLEINIA_CLIENT_SIM_DAEMON", os.path.join(REPO_DIR, "daemon", "schedmgrd"))
BUS_NAME = "io.kleinia.SchedMgr"
ROOT_PATH = "/io/kleinia/SchedMgr"
CPU_PATH = ROOT_PATH + "/Cpu"
CACHE_PATH = ROOT_PATH + "/Cache"
IO_PATH = ROOT_PATH + "/Io"
IFACE_SIM = "io.kleinia.Sim1"

PASS = 0
FAILS = []

CATALOG = """\
[Cpu.scx_agent]
Name=System agent first
Description=System agents get more CPU.
SuitedFor=Agents
Group=Desktop

[Cpu.scx_simple]
Name=Simple demo
Description=A small demo scheduler.
SuitedFor=Testing
Group=Development
GroupDescription=Work in progress; expect rough edges.

[Cache.cax_mru]
Name=Most recently used
Description=The most recently used pages leave first.
SuitedFor=Loops
Group=Desktop

[Io.iox_fifo]
Name=First in, first out
Description=Requests are handled in arrival order.
SuitedFor=Fairness
Group=Desktop

[Device.mq-deadline]
Name=Multi-queue deadline
Description=Per-device deadline queues.
SuitedFor=General IO
Group=Desktop
"""


def ok(label):
    global PASS
    PASS += 1
    print("ok:   %s" % label, flush=True)


def fail(label, detail=""):
    FAILS.append(label)
    print("FAIL: %s%s" % (label, " — %s" % detail if detail else ""),
          flush=True)


def check(label, condition, detail=""):
    if condition:
        ok(label)
    else:
        fail(label, detail)
    return bool(condition)


def wait_until(context, predicate, timeout, what):
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            fail("timed out waiting for %s" % what)
            return False
        while context.pending():
            context.iteration(False)
        time.sleep(0.005)
    while context.pending():
        context.iteration(False)
    return True


def start_broker(tmpdir):
    """套接字激活的私有 dbus-broker；返回 (process, address)。"""
    sock_path = os.path.join(tmpdir, "bus")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(64)
    if server.fileno() != 3:
        os.dup2(server.fileno(), 3)
    os.set_inheritable(3, True)
    env = dict(os.environ, LISTEN_FDS="1")
    broker = subprocess.Popen(
        ["bash", "-c", "export LISTEN_PID=$$; exec dbus-broker-launch "
                       "--scope user"], env=env, pass_fds=(3,),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    server.close()
    address = "unix:path=%s" % sock_path
    flags = (Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
             | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION)
    deadline = time.time() + 8
    while time.time() < deadline:
        if broker.poll() is not None:
            raise RuntimeError("dbus-broker-launch exited during startup "
                               "(rc=%s)" % broker.returncode)
        try:
            Gio.DBusConnection.new_for_address_sync(
                address, flags, None, None).close_sync(None)
            return broker, address
        except GLib.Error:
            time.sleep(0.05)
    broker.terminate()
    raise RuntimeError("dbus-broker-launch never answered a bus call")


def main():
    if "--inner" not in sys.argv[1:]:
        return outer_main()
    return inner_main()


def outer_main():
    tmpdir = tempfile.mkdtemp(prefix="client-sim-", dir="/tmp/opencode")
    env = dict(os.environ, LANG="C.UTF-8", LC_ALL="C.UTF-8", LANGUAGE="")
    try:
        if shutil.which("dbus-run-session"):
            return subprocess.call(
                ["dbus-run-session", "--", sys.executable, __file__,
                 "--inner"], env=env)
        if shutil.which("dbus-broker-launch"):
            broker, address = start_broker(tmpdir)
            try:
                env["DBUS_SESSION_BUS_ADDRESS"] = address
                return subprocess.call(
                    [sys.executable, __file__, "--inner"], env=env)
            finally:
                broker.terminate()
                try:
                    broker.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    broker.kill()
        print("client-sim: FAIL: no private bus tool available "
              "(install dbus-run-session or dbus-broker-launch)", flush=True)
        return 2
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def inner_main():
    if not os.path.exists(DAEMON):
        print("client-sim: FAIL: daemon binary not found: %s" % DAEMON,
              flush=True)
        return 2
    sys.path.insert(0, APP_DIR)
    import schedmgr_client as client_module
    SchedMgrClient = client_module.SchedMgrClient
    CONNECTION_CONNECTED = client_module.CONNECTION_CONNECTED
    CLIENT_CPU = client_module.CPU_PATH

    tmpdir = tempfile.mkdtemp(prefix="client-sim-run-", dir="/tmp/opencode")
    catalog = os.environ.get("KLEINIA_CLIENT_SIM_CATALOG")
    if not catalog:
        catalog = os.path.join(tmpdir, "strategies.ini")
        with open(catalog, "w", encoding="utf-8") as fh:
            fh.write(CATALOG)
    config = os.path.join(tmpdir, "schedmgr.conf")
    with open(config, "w", encoding="utf-8") as fh:
        fh.write("[Cpu]\nDefaultStrategy=none\n")
    log_path = os.path.join(tmpdir, "schedmgrd.log")
    log = open(log_path, "w", encoding="utf-8")
    daemon = subprocess.Popen(
        [DAEMON, "--backend=sim", "--session",
         "--strategies=%s" % catalog,
         "--state-dir=%s" % os.path.join(tmpdir, "state"),
         "--config=%s" % config],
        stdout=log, stderr=subprocess.STDOUT, env=dict(os.environ))
    context = GLib.MainContext.default()

    def daemon_log():
        log.flush()
        with open(log_path, encoding="utf-8", errors="replace") as fh:
            return fh.read()[-2000:]

    try:
        client = SchedMgrClient(Gio.BusType.SESSION)
    except GLib.Error as err:
        fail("client construction", err.message)
        daemon.terminate()
        return 1
    events = {"ready": 0, "done": [], "errors": [], "failed": [],
              "connections": []}
    client.connect("ready", lambda _c: events.__setitem__(
        "ready", events["ready"] + 1))
    client.connect("action-done", lambda _c, ctx: events["done"].append(ctx))
    client.connect("action-error",
                   lambda _c, ctx, msg: events["errors"].append((ctx, msg)))
    client.connect("strategy-failed", lambda _c, path, strategy, reason:
                   events["failed"].append((path, strategy, reason)))
    client.connect("connection-changed",
                   lambda _c, state: events["connections"].append(state))

    try:
        if not wait_until(context, lambda: events["ready"], 15,
                          "ready (see %s)" % log_path):
            print("---- daemon log ----\n%s" % daemon_log(), flush=True)
            return 1
        check("ready arrived", events["ready"] == 1)
        check("connection is connected", client.connection ==
              CONNECTION_CONNECTED, client.connection)
        check("ever_connected is set", client.ever_connected)

        domains = client.domains
        check("three domains listed", len(domains) == 3,
              "%d: %s" % (len(domains), [d.path for d in domains]))
        if len(domains) != 3:
            print("---- daemon log ----\n%s" % daemon_log(), flush=True)
            return 1
        expected = [(CPU_PATH, "cpu", "CPU"),
                    (CACHE_PATH, "cache", "Page Cache"),
                    (IO_PATH, "io", "Disk")]
        for state, (path, kind, title) in zip(domains, expected):
            check("domain %s kind" % path, state.kind == kind, state.kind)
            check("domain %s title" % path, state.title == title, state.title)
            check("domain %s strategies loaded" % path,
                  not state.loading and len(state.strategies) > 0)
            check("domain %s strategy rows are 5-tuples" % path,
                  all(len(row) == 5 for row in state.strategies))

        check("devices discovered", len(client.devices) >= 1,
              str(len(client.devices)))
        if client.devices:
            device = client.devices[0]
            check("device model readable", bool(device.model), device.model)
            check("device size readable", device.size_bytes > 0,
                  str(device.size_bytes))
            check("device strategies are 5-tuples",
                  len(device.strategies) > 0 and
                  all(len(row) == 5 for row in device.strategies))
        else:
            print("---- daemon log ----\n%s" % daemon_log(), flush=True)
            return 1

        cpu = client.domain(CLIENT_CPU)
        # 最后一个 ("", "") 是目录里没有登记的策略（none）带来的“其他策略”
        check("cpu groups follow the strategy order",
              cpu.groups == (("Desktop", ""),
                             ("Development",
                              "Work in progress; expect rough edges."),
                             ("", "")),
              str(cpu.groups))
        check("cache groups carry their group only",
              client.domain(CACHE_PATH).groups == (("Desktop", ""), ("", "")),
              str(client.domain(CACHE_PATH).groups))
        check("device groups carry their group only",
              device.groups == (("Desktop", ""), ("", "")), str(device.groups))
        before_changed = cpu.last_changed_at
        client.apply(CLIENT_CPU, "scx_simple")
        if not wait_until(context, lambda: len(events["done"]) >= 1, 10,
                          "first action-done"):
            print("---- daemon log ----\n%s" % daemon_log(), flush=True)
            return 1
        client.apply(CLIENT_CPU, "scx_agent")
        if not wait_until(context, lambda: len(events["done"]) >= 2, 10,
                          "second action-done"):
            print("---- daemon log ----\n%s" % daemon_log(), flush=True)
            return 1
        if not wait_until(
                context,
                lambda: client.domain(CLIENT_CPU).previous == "scx_simple",
                5, "PreviousStrategy update"):
            return 1
        cpu = client.domain(CLIENT_CPU)
        check("PreviousStrategy updated", cpu.previous == "scx_simple",
              cpu.previous)
        check("LastChangedAt updated", cpu.last_changed_at > before_changed,
              "%s -> %s" % (before_changed, cpu.last_changed_at))

        # 真实 StrategyFailed：全局 io 置为不可用后给设备应用 iox_*，
        # daemon 在请求被接受后由 sim 后端失败 => 发 StrategyFailed。
        device_path = client.devices[0].path
        conn = Gio.DBusConnection.new_for_address_sync(
            os.environ["DBUS_SESSION_BUS_ADDRESS"],
            Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
            | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, None, None)
        try:
            conn.call_sync(BUS_NAME, ROOT_PATH, IFACE_SIM, "SetAvailable",
                           GLib.Variant("(sb)", ("Io", False)), None,
                           Gio.DBusCallFlags.NONE, 5000, None)
            errors_before = len(events["errors"])
            client.apply(device_path, "iox_wedf")
            if wait_until(context, lambda: len(events["failed"]) >= 1, 10,
                          "StrategyFailed"):
                path, strategy, reason = events["failed"][0]
                check("StrategyFailed path", path == device_path, path)
                check("StrategyFailed strategy", strategy == "iox_wedf",
                      strategy)
                check("StrategyFailed reason passed through",
                      "kernel lacks iosched_ext" in reason, reason)
            check("failed apply reported action-error",
                  len(events["errors"]) > errors_before)
        finally:
            conn.call_sync(BUS_NAME, ROOT_PATH, IFACE_SIM, "SetAvailable",
                           GLib.Variant("(sb)", ("Io", True)), None,
                           Gio.DBusCallFlags.NONE, 5000, None)
            conn.close_sync(None)
    finally:
        daemon.terminate()
        try:
            daemon.wait(timeout=5)
        except subprocess.TimeoutExpired:
            daemon.kill()
        log.close()
        shutil.rmtree(tmpdir, ignore_errors=True)

    print()
    print("client-sim: %d passed, %d failed" % (PASS, len(FAILS)))
    if FAILS:
        for label in FAILS:
            print("  FAILED: %s" % label)
        print("---- daemon log ----\n%s" % daemon_log(), flush=True)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
