#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""daemon-contract.py — schedmgrd 的授权路径回归测试（真实 C daemon）。

授权契约只能对 system 后端演练：sim 后端按设计跳过 polkit。system 后端
以编译期 PM_SYSFS_ROOT 指向脚本生成的合成 sysfs 树运行——绝不触碰真实
/sys，也不触发真实 polkit。全部流程在一条私有 session 总线上进行，通路
按可用性选择：优先 dbus-run-session；没有时用套接字激活的
dbus-broker-launch（监听套接字占 fd 3，sd_listen_fds 约定）；两条通路
都不可用时显式报错说明缺什么。后台进程一律按 PID 回收。

阶段 A（system 后端 + 假 polkit 权威）：
  * polkit 拒绝 / 用户取消（challenge）/ 权威不可用 → 方法错误一律是
    io.kleinia.Sched1.NotAuthorized，消息正文说明原因；
  * 同一对象上已有授权在途时，第二个状态变更调用快速失败
    Failed "another strategy operation is in progress"，且全程只发生过
    一次 CheckAuthorization（未进入 polkit 的调用不再触发授权交互）。
阶段 B（sim 后端）：
  * Sim1.Hotplug 的设备名不在 [A-Za-z0-9_]{1,63} 内 → Failed
    "invalid device name: <name>"，daemon 不崩、后续调用照常工作。

工具需求：cc + pkg-config + gio-2.0（编译 PM_SYSFS_ROOT 变体 daemon）、
python3 + PyGObject（假权威）、dbus-run-session 或 dbus-broker-launch
（私有总线）。缺哪个都显式失败。

用法：python3 tests/daemon-contract.py
"""

import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

BUS_NAME = "io.kleinia.SchedMgr"
ROOT_PATH = "/io/kleinia/SchedMgr"
CPU_PATH = ROOT_PATH + "/Cpu"
POLKIT_PATH = "/org/freedesktop/PolicyKit1/Authority"

FAILS = []
CHECKS = 0
BUS_ADDRESS = None  # 当前私有总线地址（子进程与调用共用）


def check(label, cond, detail=""):
    global CHECKS
    CHECKS += 1
    if cond:
        print("ok:   %s" % label, flush=True)
    else:
        FAILS.append(label)
        print("FAIL: %s%s" % (label, " — %s" % detail if detail else ""),
              flush=True)


def call(conn, dest, path, iface, method, params=None, timeout_ms=15000):
    """同步调用，返回 (ok, value_or_error_name, message)。"""
    try:
        value = conn.call_sync(dest, path, iface, method, params, None,
                               Gio.DBusCallFlags.NONE, timeout_ms, None)
        return True, value, ""
    except GLib.Error as err:
        name = Gio.DBusError.get_remote_error(err) or ""
        if not name:
            name = err.message.split(":")[0].strip() if ":" in err.message \
                else err.message
        return False, name, err.message


def start_private_bus(sock_path):
    """套接字激活的 dbus-broker-launch：监听套接字占 fd 3（sd_listen_fds
    约定），launcher 以同一 PID exec，按返回的 Popen 回收。"""
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(64)
    if server.fileno() != 3:
        os.dup2(server.fileno(), 3)
    os.set_inheritable(3, True)
    env = dict(os.environ, LISTEN_FDS="1")
    broker = subprocess.Popen(
        ["bash", "-c", "export LISTEN_PID=$$; exec dbus-broker-launch "
                       "--scope user"],
        env=env, pass_fds=(3,),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    address = "unix:path=%s" % sock_path
    flags = (Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
             | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION)
    deadline = time.time() + 8
    while time.time() < deadline:
        if broker.poll() is not None:
            raise RuntimeError(
                "dbus-broker-launch exited during startup (rc=%s)"
                % broker.returncode)
        try:
            Gio.DBusConnection.new_for_address_sync(
                address, flags, None, None).close_sync(None)
            return address, broker
        except GLib.Error:
            time.sleep(0.05)
    raise RuntimeError("private dbus-broker never answered a bus call")


def wait_name(conn, deadline_s=10.0):
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        ok, value, _ = call(
            conn, "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus", "NameHasOwner",
            GLib.Variant("(s)", (BUS_NAME,)), 2000)
        if ok and value.unpack()[0]:
            return True
        time.sleep(0.05)
    return False


def spawn_daemon(daemon_bin, log_path, tmpdir, backend):
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=BUS_ADDRESS)
    return subprocess.Popen(
        [daemon_bin, "--backend=%s" % backend, "--session",
         "--state-dir=%s" % os.path.join(tmpdir, "state")],
        env=env, stdout=open(log_path, "w"), stderr=subprocess.STDOUT)


def make_fakesys(root):
    """合成 sysfs 树：sched_ext 关闭（CPU 域可用、无可采用加载器），
    两块磁盘带方括号激活项。"""
    os.makedirs(os.path.join(root, "kernel", "sched_ext"))
    with open(os.path.join(root, "kernel", "sched_ext", "state"), "w") as f:
        f.write("disabled\n")
    for dev in ("sda", "nvme0n1"):
        d = os.path.join(root, "block", dev, "queue")
        os.makedirs(d)
        with open(os.path.join(d, "scheduler"), "w") as f:
            f.write("none [kyber] bfq mq-deadline\n")


def build_sysfs_daemon(repo, output, fakesys):
    """编译一个 PM_SYSFS_ROOT 指向合成树的 daemon 变体（产物只落在
    本脚本的临时目录，绝不进仓库）。"""
    cflags = subprocess.run(
        ["pkg-config", "--cflags", "gio-2.0"], capture_output=True,
        text=True, check=True).stdout.split()
    cmd = ["cc", "-O2", "-g", "-Wall", "-std=gnu11",
           '-DPM_SYSFS_ROOT="%s"' % fakesys] + cflags + [
        "-o", output,
        os.path.join(repo, "daemon", "schedmgrd.c"),
        os.path.join(repo, "daemon", "schedmgr-core.c"),
        os.path.join(repo, "daemon", "dbus-server.c"),
        os.path.join(repo, "daemon", "backend-sim.c"),
        os.path.join(repo, "daemon", "backend-system.c")]
    libs = subprocess.run(
        ["pkg-config", "--libs", "gio-2.0"], capture_output=True,
        text=True, check=True).stdout.split()
    subprocess.run(cmd + libs, check=True)


def run_authority(mode_file, log_file):
    """假 polkit 权威（子进程模式）：mode 文件每次请求重读，
    deny / dismiss（challenge=true，模拟用户取消）/ allow [秒]。"""
    INFO = Gio.DBusNodeInfo.new_for_xml(
        '<node><interface name="org.freedesktop.PolicyKit1.Authority">'
        '<method name="CheckAuthorization">'
        '<arg type="(sa{sv})" direction="in"/><arg type="s" direction="in"/>'
        '<arg type="a{ss}" direction="in"/><arg type="u" direction="in"/>'
        '<arg type="s" direction="in"/>'
        '<arg type="(bba{ss})" direction="out"/></method></interface></node>')

    def log(msg):
        with open(log_file, "a") as f:
            f.write("%.3f %s\n" % (time.time(), msg))

    def handle(conn, sender, path, iface, method, params, inv):
        with open(mode_file) as f:
            mode = f.read().split()
        log("CheckAuthorization mode=%s" % " ".join(mode))
        kind = mode[0]
        delay = float(mode[1]) if kind == "allow" and len(mode) > 1 else 0.3
        result = {"allow": (True, False, {}),
                  "dismiss": (False, True, {})}.get(kind, (False, False, {}))

        def reply():
            inv.return_value(GLib.Variant("((bba{ss}))", [result]))
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(int(delay * 1000), reply)

    gio_conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    gio_conn.register_object(
        POLKIT_PATH,
        INFO.lookup_interface("org.freedesktop.PolicyKit1.Authority"),
        handle, None, None)
    Gio.bus_own_name(Gio.BusType.SESSION, "org.freedesktop.PolicyKit1",
                     Gio.BusNameOwnerFlags.NONE, None, None, None)
    log("fake polkit authority ready")
    GLib.MainLoop().run()


def spawn_authority(script, mode_file, polkit_log):
    return subprocess.Popen(
        [sys.executable, script, "--authority", mode_file, polkit_log],
        env=dict(os.environ, DBUS_SESSION_BUS_ADDRESS=BUS_ADDRESS),
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def wait_authority_ready(polkit_log, deadline_s=8.0):
    """等权威子进程在总线上占好 org.freedesktop.PolicyKit1（它就绪时在
    日志里追加一行 ready）；不等到就继续跑只会把“权威不可用”误判成
    授权拒绝。"""
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        try:
            with open(polkit_log) as f:
                if "fake polkit authority ready" in f.read():
                    return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def run_contract(tmpdir, repo, bus_address, broker):
    """跑全部契约检查；bus_address 是私有 session 总线地址，broker 是
    套接字激活通路下的 launcher 进程（dbus-run-session 通路下为 None，
    总线生命周期由 dbus-run-session 管理）。"""
    global BUS_ADDRESS
    mode_file = os.path.join(tmpdir, "polkit-mode")
    polkit_log = os.path.join(tmpdir, "polkit.log")
    script = os.path.abspath(__file__)
    with open(mode_file, "w") as f:
        f.write("deny\n")

    BUS_ADDRESS = bus_address
    conn = Gio.DBusConnection.new_for_address_sync(
        BUS_ADDRESS,
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
        | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
        None, None)
    authority = spawn_authority(script, mode_file, polkit_log)
    procs = [p for p in (authority, broker) if p is not None]
    if not wait_authority_ready(polkit_log):
        print("FAIL: fake polkit authority never came up", flush=True)
        return 1

    def stop(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        if proc in procs:
            procs.remove(proc)

    try:
        # ---- 阶段 A：system 后端 + 假 polkit ------------------------
        sysfs_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"),
            os.path.join(tmpdir, "schedmgrd-system.log"), tmpdir, "system")
        procs.append(sysfs_daemon)
        if not wait_name(conn):
            print("FAIL: system-backend schedmgrd never claimed %s"
                  % BUS_NAME, flush=True)
            with open(os.path.join(tmpdir, "schedmgrd-system.log")) as f:
                print(f.read(), flush=True)
            return 1

        with open(mode_file, "w") as f:
            f.write("deny\n")
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy", GLib.Variant("(s)", ("none",)))
        check("polkit deny → NotAuthorized",
              (not ok) and "NotAuthorized" in msg,
              "ok=%s msg=%s" % (ok, msg))
        check("deny 消息说明未被授权",
              "not authorized" in msg, msg)

        with open(mode_file, "w") as f:
            f.write("dismiss\n")
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy", GLib.Variant("(s)", ("none",)))
        check("polkit dismiss → NotAuthorized",
              (not ok) and "NotAuthorized" in msg,
              "ok=%s msg=%s" % (ok, msg))
        check("dismiss 消息说明是被取消",
              "dismissed" in msg or "cancel" in msg, msg)

        stop(authority)
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy", GLib.Variant("(s)", ("none",)))
        check("权威不可用 → NotAuthorized",
              (not ok) and "NotAuthorized" in msg,
              "ok=%s msg=%s" % (ok, msg))
        check("权威不可用消息说明原因",
              "authority unavailable" in msg, msg)

        # ---- 操作在途：第二调用快速失败，且不触发第二次授权交互 -------
        # 先重启 daemon：前三轮失败后 op_busy 已清空，但换一个干净实例
        # 可以让 CheckAuthorization 计数断言零歧义
        stop(sysfs_daemon)
        with open(polkit_log, "w") as f:
            f.truncate(0)
        authority = spawn_authority(script, mode_file, polkit_log)
        procs.append(authority)
        if not wait_authority_ready(polkit_log):
            print("FAIL: restarted fake polkit authority never came up",
                  flush=True)
            return 1
        sysfs_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"),
            os.path.join(tmpdir, "schedmgrd-system2.log"), tmpdir, "system")
        procs.append(sysfs_daemon)
        if not wait_name(conn):
            print("FAIL: restarted system-backend schedmgrd never claimed "
                  "%s" % BUS_NAME, flush=True)
            return 1
        with open(mode_file, "w") as f:
            f.write("allow 2.0\n")
        results = {}

        def first_call():
            results["first"] = call(conn, BUS_NAME, CPU_PATH,
                                    "io.kleinia.Sched1", "ApplyStrategy",
                                    GLib.Variant("(s)", ("none",)))

        def second_call():
            time.sleep(0.3)
            t0 = time.time()
            results["second"] = call(conn, BUS_NAME, CPU_PATH,
                                     "io.kleinia.Sched1", "ApplyStrategy",
                                     GLib.Variant("(s)", ("none",)))
            results["second_elapsed"] = time.time() - t0

        t1 = threading.Thread(target=first_call)
        t2 = threading.Thread(target=second_call)
        t1.start()
        t2.start()
        t1.join(timeout=15)
        t2.join(timeout=15)
        check("在途第二调用快速失败（<1.5s）",
              results["second_elapsed"] < 1.5,
              "%.2fs" % results["second_elapsed"])
        check("在途第二调用是 Failed + in-progress 文案",
              (not results["second"][0])
              and "io.kleinia.Sched1.Failed" in results["second"][1]
              and "another strategy operation is in progress"
              in results["second"][2],
              str(results["second"]))
        check("在途第一调用最终得到应答（授权放行后成功）",
              results["first"][0], str(results["first"][2]))
        with open(polkit_log) as f:
            auth_calls = len([l for l in f if "CheckAuthorization" in l])
        check("两次调用只发生一次 CheckAuthorization",
              auth_calls == 1, "log lines=%d" % auth_calls)

        stop(sysfs_daemon)

        # ---- 阶段 B：sim 后端的非法热插拔 ---------------------------
        sim_daemon = spawn_daemon(
            os.path.join(repo, "daemon", "schedmgrd"),
            os.path.join(tmpdir, "schedmgrd-sim.log"), tmpdir, "sim")
        procs.append(sim_daemon)
        if not wait_name(conn):
            print("FAIL: sim schedmgrd never claimed %s" % BUS_NAME,
                  flush=True)
            return 1
        ok, _, msg = call(conn, BUS_NAME, ROOT_PATH, "io.kleinia.Sim1",
                          "Hotplug", GLib.Variant("(ss)", ("add", "dm-0")))
        check("非法设备名 → Failed + invalid device name",
              (not ok) and "Failed" in msg
              and "invalid device name: dm-0" in msg,
              "ok=%s msg=%s" % (ok, msg))
        ok, _, msg = call(conn, BUS_NAME, ROOT_PATH, "io.kleinia.Sim1",
                          "Hotplug", GLib.Variant("(ss)", ("add", "x" * 64)))
        check("超长设备名（>63）→ Failed",
              (not ok) and "invalid device name" in msg, msg)
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH,
                          "org.freedesktop.DBus.Properties", "Get",
                          GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                "CurrentStrategy")))
        check("daemon 在非法热插拔后仍然存活", ok, msg)

        return 0
    finally:
        for proc in procs:
            if proc is not None and proc.poll() is None:
                proc.kill()
        for proc in procs:
            if proc is not None:
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    pass
        try:
            conn.close_sync(None)
        except GLib.Error:
            pass


def select_transport():
    """私有 session 总线通路：dbus-run-session 优先（自备整条总线），
    其次套接字激活的 dbus-broker-launch；都没有返回 none。"""
    if shutil.which("dbus-run-session"):
        return "run-session"
    if shutil.which("dbus-broker-launch"):
        return "broker"
    return "none"


def main():
    if "--authority" in sys.argv:
        idx = sys.argv.index("--authority")
        run_authority(sys.argv[idx + 1], sys.argv[idx + 2])
        return 0

    if "--inner" in sys.argv:
        # dbus-run-session 通路：总线地址由 dbus-run-session 注入环境
        idx = sys.argv.index("--inner")
        tmpdir, repo = sys.argv[idx + 1], sys.argv[idx + 2]
        address = os.environ.get("DBUS_SESSION_BUS_ADDRESS", "").strip()
        if not address:
            print("daemon-contract: FAIL: DBUS_SESSION_BUS_ADDRESS is not "
                  "set in the dbus-run-session environment", flush=True)
            return 1
        rc = run_contract(tmpdir, repo, address, None)
        print("daemon-contract: %d checks, %d failed"
              % (CHECKS, len(FAILS)), flush=True)
        return 0 if rc == 0 and not FAILS else 1

    here = os.path.dirname(os.path.abspath(__file__))
    repo = os.path.dirname(here)
    plain_daemon = os.path.join(repo, "daemon", "schedmgrd")
    if not os.access(plain_daemon, os.X_OK):
        print("daemon-contract: building schedmgrd first...", flush=True)
        subprocess.run(["make", "-C", os.path.join(repo, "daemon")],
                       check=True)
    transport = select_transport()
    if transport == "none":
        print("daemon-contract: FAIL: no private session bus tooling "
              "available (install dbus-run-session or dbus-broker-launch)",
              flush=True)
        return 1

    with tempfile.TemporaryDirectory(prefix="schedmgr-contract-") as tmpdir:
        fakesys = os.path.join(tmpdir, "fakesys")
        make_fakesys(fakesys)
        sysfs_daemon_bin = os.path.join(tmpdir, "schedmgrd-sysfs")
        try:
            build_sysfs_daemon(repo, sysfs_daemon_bin, fakesys)
        except subprocess.CalledProcessError as err:
            print("daemon-contract: FAIL: cannot build the PM_SYSFS_ROOT "
                  "daemon variant: %s" % err, flush=True)
            return 1
        if transport == "run-session":
            print("daemon-contract: transport = dbus-run-session", flush=True)
            proc = subprocess.run(
                ["dbus-run-session", "--", sys.executable,
                 os.path.abspath(__file__), "--inner", tmpdir, repo])
            return proc.returncode
        print("daemon-contract: transport = socket-activated dbus-broker",
              flush=True)
        address, broker = start_private_bus(os.path.join(tmpdir, "bus"))
        rc = run_contract(tmpdir, repo, address, broker)
        print("daemon-contract: %d checks, %d failed"
              % (CHECKS, len(FAILS)), flush=True)
        return 0 if rc == 0 and not FAILS else 1


if __name__ == "__main__":
    sys.exit(main())
