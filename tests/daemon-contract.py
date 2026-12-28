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
阶段 C（system 后端 + 每域独立目录里的替身加载器）：
  * 加载器 stderr 写入非法 UTF-8 或被长度限制切开的多字节行时，失败
    错误与 StatusMessage 仍是合法 UTF-8（替换为 U+FFFD），daemon 日志
    里没有 GLib-CRITICAL；
  * 留下持有 stderr 的孙进程后退出的加载器不泄漏守护进程的采集 fd
    （对比 /proc/<pid>/fd 里的 memfd 计数），失败上报也不再等待
    stderr 排水；
  * 持续大量输出的加载器不阻塞主循环（ListStrategies 全程可应答），
    采集文件大小保持有界；
  * 周期写 stderr 的加载器在 daemon 停止再启动后仍然存活、被接管，
    且其后的输出继续进入新 daemon 的日志。

工具需求：cc + pkg-config + gio-2.0（编译 PM_SYSFS_ROOT 变体 daemon）、
python3 + PyGObject（假权威）、dbus-run-session 或 dbus-broker-launch
（私有总线）。缺哪个都显式失败。

用法：python3 tests/daemon-contract.py
"""

import configparser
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
STRATEGIES = None   # 策略目录文件，所有子进程都用仓库里的那一份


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


def spawn_daemon(daemon_bin, log_path, tmpdir, backend, config_path=None):
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=BUS_ADDRESS)
    argv = [daemon_bin, "--backend=%s" % backend, "--session",
            "--state-dir=%s" % os.path.join(tmpdir, "state"),
            "--strategies=%s" % STRATEGIES]
    if config_path:
        argv.append("--config=%s" % config_path)
    return subprocess.Popen(
        argv, env=env, stdout=open(log_path, "w"), stderr=subprocess.STDOUT)


def make_fakesys(root):
    """合成 sysfs 树：sched_ext 关闭（CPU 域可用、无可采用加载器），
    enable_seq 计数器在位（dev86 内核有该属性），两块磁盘带方括号
    激活项。"""
    os.makedirs(os.path.join(root, "kernel", "sched_ext"))
    with open(os.path.join(root, "kernel", "sched_ext", "state"), "w") as f:
        f.write("disabled\n")
    with open(os.path.join(root, "kernel", "sched_ext",
                           "enable_seq"), "w") as f:
        f.write("0\n")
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


def write_stub(bin_dir, name, body):
    """替身加载器：可执行 Python 脚本，行为由调用方内插路径后写入。"""
    path = os.path.join(bin_dir, name)
    with open(path, "w") as f:
        f.write("#!/usr/bin/env python3\n" + body)
    os.chmod(path, 0o755)
    return path


def memfd_fds(pid):
    """守护进程当前持有的匿名采集文件 fd 路径列表（/proc/<pid>/fd 里
    链接目标是 memfd 的条目）；采集按"每个 loader 恰好一个 fd"管理，
    失败收尾后应归零。"""
    out = []
    try:
        names = os.listdir("/proc/%d/fd" % pid)
    except OSError:
        return out
    for fn in names:
        try:
            target = os.readlink("/proc/%d/fd/%s" % (pid, fn))
        except OSError:
            continue
        if target.startswith("/memfd:"):
            out.append("/proc/%d/fd/%s" % (pid, fn))
    return out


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
        stop(sim_daemon)

        # ---- 阶段 C：加载器 stderr 采集行为 -------------------------
        with open(mode_file, "w") as f:
            f.write("allow 0.05\n")
        authority = spawn_authority(script, mode_file, polkit_log)
        procs.append(authority)
        if not wait_authority_ready(polkit_log):
            print("FAIL: fake polkit authority never came up for phase C",
                  flush=True)
            return 1

        stub_pids = []
        bin_dir = os.path.join(tmpdir, "loaders")
        os.makedirs(bin_dir)
        hb_pid_file = os.path.join(tmpdir, "hb.pid")
        hb_count_file = os.path.join(tmpdir, "hb.count")
        gc_pid_file = os.path.join(tmpdir, "gc.pids")
        good_pid_file = os.path.join(tmpdir, "good.pid")
        hb2_pid_file = os.path.join(tmpdir, "hb2.pid")
        good2_pid_file = os.path.join(tmpdir, "good2.pid")
        transient_pid_file = os.path.join(tmpdir, "transient.pid")
        se_state = os.path.join(tmpdir, "fakesys", "kernel", "sched_ext",
                                "state")
        write_stub(bin_dir, "scx_utfbad", '''import os, sys
os.write(1, b"Error: raw invalid utf8 \\xff\\xfe\\x80\\x81 end\\n")
sys.exit(1)
''')
        write_stub(bin_dir, "scx_utfcut", '''import os, sys
msg = ("E" * 196) + "\\u4e2d" + ("X" * 30) + "\\n"
os.write(2, msg.encode("utf-8"))
sys.exit(1)
''')
        write_stub(bin_dir, "scx_grandchild", '''import os, subprocess, sys
p = subprocess.Popen(["sleep", "20"], stdout=subprocess.DEVNULL,
                     stderr=None, close_fds=False)
with open(%r, "a") as f:
    f.write(str(p.pid) + "\\n")
sys.stderr.write("Error: parent died while grandchild holds stderr\\n")
sys.exit(1)
''' % gc_pid_file)
        write_stub(bin_dir, "scx_flood", '''import os, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
for batch in range(12):
    for i in range(700):
        sys.stderr.write("flood-line-%%03d-%%04d: %%s\\n" %% (batch, i, "A" * 90))
    sys.stderr.flush()
    time.sleep(0.4)
sys.stderr.write("Error: flood root cause\\n")
sys.exit(1)
''' % se_state)
        write_stub(bin_dir, "scx_floodfail", '''import sys
for i in range(8000):
    sys.stderr.write("flood-line-%04d: %s\\n" % (i, "B" * 100))
sys.stderr.write("Error: flood root cause\\n")
sys.exit(1)
''')
        # tracing 风格的真实形态：根因行走 stdout，anyhow 收尾走 stderr，
        # 两个流必须汇入同一份采集（失败原因两段都在、日志两行都转发）
        write_stub(bin_dir, "scx_stdoutfail", '''import os, sys
os.write(1, b"2026-12-14T12:55:04.408980Z  WARN ThreadId(01) "
         b"scx_utils::libbpf_logger: libbpf: failed to open system "
         b"Kconfig\\n")
os.write(1, b"2026-12-14T12:55:04.409024Z  WARN ThreadId(01) "
         b"scx_utils::libbpf_logger: libbpf: failed to load BPF "
         b"skeleton 'bpf_bpf': -EINVAL\\n")
sys.stderr.write("Error: Failed to load BPF program\\n"
                 "Caused by:\\n"
                 "    Invalid argument (os error 22)\\n")
sys.stderr.flush()
sys.exit(1)
''')
        write_stub(bin_dir, "scx_slowload", '''import os, signal, sys, time
sys.stdout.write("\\x1b[2mslowload: verifying BPF program\\x1b[0m\\n")
sys.stdout.flush()
time.sleep(3)
with open(%r, "w") as f:
    f.write("enabled\\n")
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''' % se_state)
        write_stub(bin_dir, "scx_heartbeat", '''import os, signal, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(%r, "w") as f:
    f.write(str(os.getpid()))
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
n = 0
while True:
    n += 1
    os.write(2, ("heartbeat %%d\\n" %% n).encode())
    with open(%r, "w") as f:
        f.write(str(n))
    time.sleep(0.3)
''' % (se_state, hb_pid_file, hb_count_file))
        cap_conf = os.path.join(tmpdir, "schedmgr-cap.conf")
        with open(cap_conf, "w") as f:
            f.write("[Daemon]\nStateDir = %s\nIoPollSec = 2\n"
                    "[Cpu]\nSchedDirs = %s\nDefaultStrategy = none\n"
                    "[Io]\nIoxDirs = %s\n[Cache]\nCaxDirs = %s\n"
                    % (os.path.join(tmpdir, "state"),
                       bin_dir, bin_dir, bin_dir))
        cap_log = os.path.join(tmpdir, "schedmgrd-cap.log")

        def loader_check_log_clean(label):
            with open(cap_log, "rb") as f:
                log = f.read().decode("utf-8", errors="replace")
            check(label, "GLib-CRITICAL" not in log and "Invalid UTF-8"
                  not in log,
                  "GLib-CRITICAL=%s" % ("GLib-CRITICAL" in log))

        cap_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"), cap_log, tmpdir,
            "system", config_path=cap_conf)
        procs.append(cap_daemon)
        if not wait_name(conn):
            print("FAIL: capture-phase schedmgrd never claimed %s"
                  % BUS_NAME, flush=True)
            with open(cap_log) as f:
                print(f.read(), flush=True)
            return 1

        # 非法 UTF-8：D-Bus 错误与 StatusMessage 保持合法 UTF-8，原因里的
        # 原始字节以 U+FFFD 呈现，日志无 GLib 断言
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_utfbad",)), 8000)
        check("非法 UTF-8 输出仍得到失败错误", not ok, msg)
        check("D-Bus 错误是净化后的合法 UTF-8",
              "[Invalid UTF-8]" not in msg and "\ufffd" in msg
              and "raw invalid utf8" in msg, repr(msg))
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "StatusMessage")))
        check("StatusMessage 是合法 UTF-8", ok and "failed" in val[0],
              str(val))
        loader_check_log_clean("非法 UTF-8 不产生 GLib 断言")

        # 被长度限制切开的多字节行：同样的净化路径
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_utfcut",)), 8000)
        check("截断多字节输出仍得到失败错误", not ok, msg)
        check("截断多字节的错误是合法 UTF-8",
              "[Invalid UTF-8]" not in msg, repr(msg))
        loader_check_log_clean("截断多字节不产生 GLib 断言")

        # 留下持有 stderr 的孙进程：不再等待 stderr 排水，采集 fd 不增长
        fd_base = len(memfd_fds(cap_daemon.pid))
        t0 = time.time()
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_grandchild",)), 8000)
        elapsed = time.time() - t0
        check("孙进程持写端仍得到失败原因",
              not ok and "parent died while grandchild holds stderr" in msg,
              repr(msg))
        check("失败上报不再等待 stderr 排水", elapsed < 1.5,
              "%.2fs" % elapsed)
        time.sleep(0.3)
        for _ in range(3):
            call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                 "ApplyStrategy", GLib.Variant("(s)", ("scx_grandchild",)),
                 8000)
        time.sleep(0.3)
        fd_after = len(memfd_fds(cap_daemon.pid))
        check("持写端子进程不泄漏采集 fd（%d -> %d）" % (fd_base, fd_after),
              fd_base == 0 and fd_after == 0)
        with open(gc_pid_file) as f:
            for line in f:
                line = line.strip()
                if line.isdigit():
                    stub_pids.append(int(line))

        # 大量输出（慢速、跨多个转发周期、加载器存活）：主循环保持可
        # 应答，采集文件大小有界
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_flood",)), 20000)
        check("洪泛加载器确认运行", ok, msg)
        # stub 写 12 批、每批间隔 0.4s（约 5s，共约 900 KiB）：确认在
        # 2s 处发生，此处覆盖其后的洪泛期
        deadline = time.time() + 2.5
        pings_ok = 0
        pings_bad = 0
        max_lat = 0.0
        max_cap = 0
        while time.time() < deadline:
            t0 = time.time()
            okp, _, _ = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                             "ListStrategies", None, 2500)
            max_lat = max(max_lat, time.time() - t0)
            if okp:
                pings_ok += 1
            else:
                pings_bad += 1
            for fd_path in memfd_fds(cap_daemon.pid):
                try:
                    max_cap = max(max_cap, os.stat(fd_path).st_size)
                except OSError:
                    pass
            time.sleep(0.05)
        check("洪泛期间 ListStrategies 全部可应答（%d ok, %d 超时, "
              "最长 %.2fs）" % (pings_ok, pings_bad, max_lat),
              pings_bad == 0 and pings_ok > 0)
        # 输出总量约 900 KiB：采集文件在转发裁剪下必须远小于总量
        check("洪泛期间采集文件大小有界（峰值 %d 字节）" % max_cap,
              0 < max_cap < 450 * 1024)
        loader_check_log_clean("洪泛不产生 GLib 断言")
        # 等待洪泛加载器写完并自行退出（exit 1 按运行中意外死亡处理）
        time.sleep(2.8)
        with open(cap_log, "rb") as f:
            flood_text = f.read().decode("utf-8", errors="replace")
        flood_rows = [l for l in flood_text.splitlines()
                      if "schedmgrd: scx_flood: flood-line-" in l]
        flood_counts = {}
        for l in flood_rows:
            flood_counts[l] = flood_counts.get(l, 0) + 1
        flood_dupes = sorted(l for l, n in flood_counts.items() if n > 1)
        check("洪流行不重复转发（%d 行全部唯一）" % len(flood_rows),
              len(flood_rows) > 0 and not flood_dupes,
              repr(flood_dupes[:2]))
        check("运行中死亡的加载器在日志里有失败行",
              "schedmgrd: strategy 'scx_flood' failed on Cpu: "
              "strategy process exited unexpectedly" in flood_text)

        # 一次性快速洪泛后退出的加载器：失败摘要取自输出末尾
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_floodfail",)), 15000)
        check("洪泛失败的摘要取自末尾",
              not ok and "flood root cause" in msg
              and "flood-line-0000" not in msg, repr(msg[:200]))
        loader_check_log_clean("快速洪泛不产生 GLib 断言")

        # stdout 上的根因行 + stderr 上的 anyhow 收尾：同一份采集的两段
        # 都要进失败原因与守护进程日志
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_stdoutfail",)), 8000)
        check("stdout 根因行进入失败原因",
              not ok and "failed to open system Kconfig" in msg, repr(msg[:200]))
        check("stderr 收尾与 stdout 行合并为一条原因",
              "Caused by: Invalid argument (os error 22)" in msg, repr(msg[:200]))
        with open(cap_log, "rb") as f:
            cap_text = f.read().decode("utf-8", errors="replace")
        check("stdout 行出现在守护进程日志转发行",
              "schedmgrd: scx_stdoutfail: " in cap_text
              and "failed to open system Kconfig" in cap_text)
        check("stderr 收尾行也出现在守护进程日志转发行",
              "schedmgrd: scx_stdoutfail: Error: Failed to load BPF "
              "program" in cap_text)
        loader_check_log_clean("双流采集不产生 GLib 断言")

        # 加载器加载耗时约 3 秒（BPF 校验与 attach 的实测量级）：确认
        # 窗口必须容得下它，应用成功。先重置 fake sched_ext 状态，前面
        # 场景的加载器可能把它留在 enabled
        with open(se_state, "w") as f:
            f.write("disabled\n")
        t0 = time.time()
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_slowload",)), 40000)
        elapsed = time.time() - t0
        check("慢加载加载器（约 3 秒）应用成功（耗时 %.2fs）" % elapsed,
              ok, msg)
        with open(cap_log, "rb") as f:
            cap_text = f.read().decode("utf-8", errors="replace")
        check("慢加载加载器写往 stdout 的行出现在守护进程日志",
              "schedmgrd: scx_slowload: slowload: verifying BPF program"
              in cap_text)
        check("ANSI 颜色被剥离（日志无 ESC、无 CSI 残留）",
              "\x1b" not in cap_text and "[2m" not in cap_text
              and "[0m" not in cap_text)
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "StopStrategy", None, 20000)
        check("慢加载加载器可被停止", ok, msg)

        # 周期写 stderr 的加载器跨 daemon 重启存活、被接管、继续被采集
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_heartbeat",)))
        check("心跳加载器确认运行", ok, msg)
        with open(hb_pid_file) as f:
            hb_pid = int(f.read().strip())
        stub_pids.append(hb_pid)
        stop(cap_daemon)
        time.sleep(1.0)
        hb_alive = True
        try:
            os.kill(hb_pid, 0)
            with open("/proc/%d/stat" % hb_pid) as f:
                if f.read().split()[2] == "Z":
                    hb_alive = False
        except OSError:
            hb_alive = False
        check("daemon 停止后周期写 stderr 的加载器仍然存活", hb_alive)
        cap_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"), cap_log, tmpdir,
            "system", config_path=cap_conf)
        procs.append(cap_daemon)
        if not wait_name(conn):
            print("FAIL: restarted capture-phase schedmgrd never claimed "
                  "%s" % BUS_NAME, flush=True)
            with open(cap_log) as f:
                print(f.read(), flush=True)
            return 1
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "CurrentStrategy")))
        check("重启后接管运行中的加载器", ok and val[0] == "scx_heartbeat",
              str(val))
        time.sleep(2.5)
        with open(cap_log, "rb") as f:
            cap_log_text = f.read().decode("utf-8", errors="replace")
        check("接管后的加载器输出仍被采集转发",
              "schedmgrd: scx_heartbeat: heartbeat" in cap_log_text)
        loader_check_log_clean("接管路径不产生 GLib 断言")
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "StopStrategy", None, 20000)
        check("接管的加载器可被停止", ok, msg)
        check("停止后采集 fd 归零",
              len(memfd_fds(cap_daemon.pid)) == 0)

        # 切换失败且回滚也失败：state.ini 记录正在运行的策略，此刻
        # 没有任何策略在运行，文件必须跟随运行态写成空——否则下次启动
        # 恢复会在用户已被明确告知"没有策略在运行"之后悄然拉起旧策略
        write_stub(bin_dir, "scx_good", '''import os, signal, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(%r, "w") as f:
    f.write(str(os.getpid()) + "\\n")
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''' % (se_state, good_pid_file))
        write_stub(bin_dir, "scx_cosmos", '''import os, sys
sys.stderr.write(
    "kernel features: arena=0\\n"
    "libbpf: failed to open system Kconfig\\n"
    "Error: Failed to load BPF program\\n"
    "\\n"
    "Caused by:\\n"
    "    Invalid argument (os error 22)\\n")
sys.stderr.flush()
sys.exit(1)
''')
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_good",)))
        check("回滚场景的初始策略应用成功", ok, msg)
        # 桩的存活期覆盖整个场景；登记 pid 供异常中断时清理
        with open(good_pid_file) as f:
            stub_pids.append(int(f.read().strip()))
        # 回滚目标从磁盘消失：切换进失败路径后，恢复 scx_good 的重新
        # spawn 会以 "no such strategy" 失败
        os.unlink(os.path.join(bin_dir, "scx_good"))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_cosmos",)), 10000)
        check("切换与回滚都失败时如实报告",
              not ok and "no such strategy: scx_good" in msg
              and "no strategy is running" in msg
              and "was restored" not in msg, repr(msg[:200]))
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "CurrentStrategy")))
        check("回滚彻底失败后没有策略在运行", ok and val[0] == "",
              str(val))
        # spawn_daemon 以 --state-dir 落盘（config 里的 StateDir 只是
        # 兜底），全部阶段共用同一个 state 目录
        state_path = os.path.join(tmpdir, "state", "state.ini")
        parser = configparser.ConfigParser()
        parser.read(state_path)
        kept = parser.get("cpu", "Strategy", fallback="<no key>")
        check("state.ini 跟随运行态写成空策略（%r）" % kept,
              kept == "", "state.ini: %s"
              % open(state_path).read() if os.path.exists(state_path)
              else "<missing>")
        stop(cap_daemon)

        # 手工启动的加载器、stderr 重定向到有名普通文件：接管照常进行，
        # 但有名文件不得被采集机制触碰——守护进程靠截断匿名采集文件
        # 限制大小，有名文件（st_nlink != 0）一律不附着
        manual_log = os.path.join(tmpdir, "manual-loader.log")
        manual_pid_file = os.path.join(tmpdir, "manual.pid")
        write_stub(bin_dir, "scx_manual", '''import os, signal, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(%r, "w") as f:
    f.write(str(os.getpid()) + "\\n")
sys.stderr.write("manual loader stderr line\\n")
sys.stderr.flush()
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''' % (se_state, manual_pid_file))
        with open(state_path, "w") as f:
            f.write("[cpu]\nStrategy=scx_manual\n\n[cache]\nStrategy=\n")
        manual = subprocess.Popen(
            [os.path.join(bin_dir, "scx_manual")],
            stdout=subprocess.DEVNULL, stderr=open(manual_log, "wb"))
        stub_pids.append(manual.pid)
        time.sleep(0.5)
        manual_before = open(manual_log, "rb").read()
        check("手工加载器的重定向文件有内容",
              manual_before == b"manual loader stderr line\n", repr(manual_before))
        adopt_log = os.path.join(tmpdir, "schedmgrd-adopt.log")
        cap_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"), adopt_log, tmpdir,
            "system", config_path=cap_conf)
        procs.append(cap_daemon)
        if not wait_name(conn):
            print("FAIL: adoption-phase schedmgrd never claimed %s"
                  % BUS_NAME, flush=True)
            with open(adopt_log) as f:
                print(f.read(), flush=True)
            return 1
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "CurrentStrategy")))
        check("守护进程接管手工启动的加载器", ok and val[0] == "scx_manual",
              str(val))
        time.sleep(3.5)   # 跨过至少 3 个转发周期
        manual_after = open(manual_log, "rb").read()
        check("有名重定向文件一字不变（%d 字节）" % len(manual_after),
              manual_after == manual_before, repr(manual_after[:120]))
        with open(adopt_log, "rb") as f:
            adopt_text = f.read().decode("utf-8", errors="replace")
        check("守护进程日志没有手工加载器的转发行",
              "schedmgrd: scx_manual: " not in adopt_text)
        check("有名文件未附着采集（守护进程 memfd fd=0）",
              len(memfd_fds(cap_daemon.pid)) == 0)
        with open(manual_pid_file) as f:
            manual_pid = int(f.read().strip())
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "StopStrategy", None, 20000)
        check("接管的加载器可被停止", ok, msg)
        stop(cap_daemon)
        # 等待桩真正消失（SIGINT 后退出中的进程在父进程 wait 前是
        # zombie，kill(0) 对它不报 ESRCH）
        manual_gone = False
        deadline = time.time() + 4
        while time.time() < deadline:
            try:
                with open("/proc/%d/stat" % manual_pid) as f:
                    if f.read().split()[2] == "Z":
                        manual_gone = True
                        break
            except OSError:
                manual_gone = True
                break
            time.sleep(0.1)
        check("Stop 后手工加载器已被信号停止", manual_gone)

        # 启用后被内核卸载：桩短暂 enabled（enable_seq 自增）后回退
        # disabled 并保持存活 → 守护进程两次轮询确认后立即判败（不等
        # 30 s deadline），原策略被回滚拉起
        se_file = os.path.join(tmpdir, "fakesys", "kernel", "sched_ext",
                               "state")
        seq_file = os.path.join(tmpdir, "fakesys", "kernel", "sched_ext",
                                "enable_seq")
        # 回滚场景删除过 scx_good；这里重写标准版供卸载场景回滚拉起
        write_stub(bin_dir, "scx_good", '''import os, signal, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(%r, "w") as f:
    f.write(str(os.getpid()) + "\\n")
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''' % (se_file, good_pid_file))
        cap_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"), cap_log, tmpdir,
            "system", config_path=cap_conf)
        procs.append(cap_daemon)
        if not wait_name(conn):
            print("FAIL: unload-detect schedmgrd never claimed %s"
                  % BUS_NAME, flush=True)
            with open(cap_log) as f:
                print(f.read(), flush=True)
            return 1
        write_stub(bin_dir, "scx_unload", '''import os, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(%r, "w") as f:
    f.write("1\\n")
time.sleep(0.1)
with open(%r, "w") as f:
    f.write("disabled\\n")
sys.stdout.write("unloaded by the kernel mid-startup\\n")
sys.stdout.flush()
while True:
    time.sleep(0.2)
''' % (se_file, seq_file, se_file))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_good",)))
        check("卸载场景的初始策略应用成功", ok, msg)
        t0 = time.time()
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_unload",)), 15000)
        elapsed = time.time() - t0
        check("启用后被内核卸载在 2 秒内判失败（耗时 %.2fs）" % elapsed,
              not ok and elapsed < 2.0, repr(msg[:160]))
        check("卸载失败原因写明启用后又被卸载",
              "sched_ext enabled the scheduler but unloaded it again "
              "during startup" in msg, repr(msg[:160]))
        check("卸载失败原因带加载器自己的输出",
              "unloaded by the kernel mid-startup" in msg, repr(msg[:160]))
        check("卸载失败后原策略被回滚拉起",
              "previous strategy 'scx_good' was restored" in msg,
              repr(msg[:160]))
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "CurrentStrategy")))
        check("卸载判败后原策略在运行", ok and val[0] == "scx_good",
              str(val))

        # 瞬态：enable_seq 先自增（state 尚未 enabled），隔一个轮询
        # 周期后 enabled 出现 → 必须确认成功，不得误判为卸载。桩一直
        # 活到被停止：结论不能取决于确认轮询与子进程回收谁先到
        write_stub(bin_dir, "scx_transient", '''import os, signal, sys, time
with open(%r, "w") as f:
    f.write(str(os.getpid()) + "\\n")
time.sleep(0.1)
with open(%r, "w") as f:
    f.write("1\\n")
time.sleep(0.25)
with open(%r, "w") as f:
    f.write("enabled\\n")
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''' % (transient_pid_file, seq_file, se_file))
        with open(se_file, "w") as f:
            f.write("disabled\\n")
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_transient",)), 15000)
        check("瞬态（seq 先行、enabled 隔拍出现）不被误判",
              ok and "unloaded" not in msg, msg)
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "CurrentStrategy")))
        check("瞬态用例最终在运行", ok and val[0] == "scx_transient",
              str(val))
        with open(transient_pid_file) as f:
            transient_pid = int(f.read().strip())
        stub_pids.append(transient_pid)
        # 给子进程回收留出一个窗口：桩若在确认那一刻其实已经退出，
        # 守护进程会在这段时间里上报失败并把它回收；僵尸状态不算存活
        time.sleep(0.5)
        alive = False
        try:
            with open("/proc/%d/stat" % transient_pid) as f:
                alive = f.read().rsplit(")", 1)[1].split()[0] != "Z"
        except FileNotFoundError:
            pass
        check("瞬态用例确认后加载器仍在运行", alive, str(transient_pid))
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "CurrentStrategy")))
        check("瞬态用例确认后状态保持为运行", ok and val[0] == "scx_transient",
              str(val))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "StopStrategy", None, 20000)
        check("瞬态加载器可被停止", ok, msg)

        # 回滚加载器自身也被内核卸载：好版先运行，切换失败前把它的
        # 桩改写为卸载行为——回滚拉起的也是卸载桩，两段失败原因合并、
        # state.ini 写空（跟随运行态）
        write_stub(bin_dir, "scx_good2", '''import os, signal, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(%r, "w") as f:
    f.write(str(os.getpid()) + "\\n")
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''' % (se_file, good2_pid_file))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_good2",)))
        check("两段卸载场景的好版应用成功", ok, msg)
        with open(good2_pid_file) as f:
            stub_pids.append(int(f.read().strip()))
        write_stub(bin_dir, "scx_good2", '''import os, sys, time
seq_file = %r
cur = int(open(seq_file).read().strip()) + 1
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(seq_file, "w") as f:
    f.write(str(cur) + "\\n")
time.sleep(0.1)
with open(%r, "w") as f:
    f.write("disabled\\n")
while True:
    time.sleep(0.2)
''' % (seq_file, se_file, se_file))
        write_stub(bin_dir, "scx_unload2", '''import os, sys, time
seq_file = %r
cur = int(open(seq_file).read().strip()) + 1
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(seq_file, "w") as f:
    f.write(str(cur) + "\\n")
time.sleep(0.1)
with open(%r, "w") as f:
    f.write("disabled\\n")
while True:
    time.sleep(0.2)
''' % (seq_file, se_file, se_file))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_unload2",)), 45000)
        check("回滚加载器也被卸载时两段失败合并",
              not ok and "restoring previous strategy 'scx_good2' also "
              "failed" in msg
              and msg.count("unloaded it again during startup") == 2,
              repr(msg[:300]))
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "CurrentStrategy")))
        check("两段都失败后没有策略在运行", ok and val[0] == "",
              str(val))
        parser = configparser.ConfigParser()
        parser.read(state_path)
        kept = parser.get("cpu", "Strategy", fallback="<no key>")
        check("两段都失败后 state.ini 写空（%r）" % kept,
              kept == "", "state.ini: %s"
              % open(state_path).read() if os.path.exists(state_path)
              else "<missing>")
        stop(cap_daemon)

        # 确认 deadline（30 s）→ 强杀卡死加载器 → 回滚拉起原策略：失败
        # 原因带窗口数字与加载器自己的输出，之后域仍可正常操作。
        # 本用例删掉 enable_seq 文件：没有该属性的内核不做卸载检测，
        # 行为与旧版一致（等满整个窗口）
        os.unlink(seq_file)
        cap_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"), cap_log, tmpdir,
            "system", config_path=cap_conf)
        procs.append(cap_daemon)
        if not wait_name(conn):
            print("FAIL: stuck-deadline schedmgrd never claimed %s"
                  % BUS_NAME, flush=True)
            with open(cap_log) as f:
                print(f.read(), flush=True)
            return 1
        with open(se_state, "w") as f:
            f.write("disabled\n")
        write_stub(bin_dir, "scx_good", '''import os, signal, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(%r, "w") as f:
    f.write(str(os.getpid()) + "\\n")
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''' % (se_state, good_pid_file))
        write_stub(bin_dir, "scx_stuck", '''import os, signal, sys, time
sys.stdout.write("stuck: waiting for the kernel to come up\\n")
sys.stdout.flush()
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''')
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_good",)))
        check("卡死场景的初始策略应用成功", ok, msg)
        # 原策略桩把 fake sched_ext 留在 enabled；卡死桩永不写 enabled，
        # 先重置才能走到 deadline
        with open(se_state, "w") as f:
            f.write("disabled\n")
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_stuck",)), 45000)
        check("卡死加载器在确认窗口后被判失败",
              not ok and "sched_ext did not report 'enabled' within 30s"
              in msg, repr(msg[:160]))
        check("卡死失败原因带加载器自己的输出",
              "stuck: waiting for the kernel to come up" in msg,
              repr(msg[:160]))
        check("回滚把原策略拉起",
              "previous strategy 'scx_good' was restored" in msg,
              repr(msg[:160]))
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "CurrentStrategy")))
        check("回滚后原策略在运行", ok and val[0] == "scx_good", str(val))
        with open(good_pid_file) as f:
            stub_pids.append(int(f.read().strip()))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "StopStrategy", None, 20000)
        check("回滚后的域仍可正常操作", ok, msg)

        # 守护进程被 SIGKILL → 新守护进程接管周期输出的桩 → kill -9 桩：
        # 失败原因必须带桩自己的最后输出行（转发压缩保留尾部，死亡拍
        # 总能读到）
        write_stub(bin_dir, "scx_hb2", '''import os, signal, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(%r, "w") as f:
    f.write(str(os.getpid()) + "\\n")
signal.signal(signal.SIGPIPE, signal.SIG_DFL)
n = 0
while True:
    n += 1
    sys.stderr.write("hb2 beat %%d\\n" %% n)
    sys.stderr.flush()
    time.sleep(0.2)
''' % (se_state, hb2_pid_file))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_hb2",)))
        check("接管死亡场景的桩应用成功", ok, msg)
        with open(hb2_pid_file) as f:
            stub_pids.append(int(f.read().strip()))
        cap_daemon.kill()      # SIGKILL：守护进程来不及做任何收尾
        cap_daemon.wait(timeout=10)
        procs.remove(cap_daemon)
        cap_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"), cap_log, tmpdir,
            "system", config_path=cap_conf)
        procs.append(cap_daemon)
        if not wait_name(conn):
            print("FAIL: post-SIGKILL schedmgrd never claimed %s"
                  % BUS_NAME, flush=True)
            with open(cap_log) as f:
                print(f.read(), flush=True)
            return 1
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "CurrentStrategy")))
        check("新守护进程接管被强杀前的桩", ok and val[0] == "scx_hb2",
              str(val))
        time.sleep(1.3)        # 跨过至少一个转发/死亡拍
        with open(hb2_pid_file) as f:
            hb2_pid = int(f.read().strip())
        os.kill(hb2_pid, 9)
        deadline = time.time() + 6
        st = ""
        while time.time() < deadline:
            ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                                "org.freedesktop.DBus.Properties", "Get",
                                GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                      "StatusMessage")))
            if ok:
                st = val[0]
                if "hb2 beat" in st:
                    break
            time.sleep(0.2)
        check("被接管桩的失败原因带它最后的输出行",
              "hb2 beat" in st and "adopted pid" in st, repr(st[:200]))
        with open(cap_log, "rb") as f:
            hb2_log = f.read().decode("utf-8", errors="replace")
        check("接管桩死亡在日志里也有失败行",
              "schedmgrd: strategy 'scx_hb2' failed on Cpu: "
              "strategy process (adopted pid) exited unexpectedly"
              in hb2_log)
        stop(cap_daemon)

        # 安静加载器：启动写 5 行后保持安静，转发行必须恰好一轮——
        # 转发位置推进后同一行内容不得每拍重复（派生路径）
        cap_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"), cap_log, tmpdir,
            "system", config_path=cap_conf)
        procs.append(cap_daemon)
        if not wait_name(conn):
            print("FAIL: quiet schedmgrd never claimed %s" % BUS_NAME,
                  flush=True)
            with open(cap_log) as f:
                print(f.read(), flush=True)
            return 1
        quiet_pid_file = os.path.join(tmpdir, "quiet.pid")
        write_stub(bin_dir, "scx_quiet", '''import os, signal, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(%r, "w") as f:
    f.write(str(os.getpid()) + "\\n")
for i in range(1, 6):
    sys.stderr.write("quiet line %%d\\n" %% i)
sys.stderr.flush()
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''' % (se_state, quiet_pid_file))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_quiet",)))
        check("安静加载器应用成功", ok, msg)
        with open(quiet_pid_file) as f:
            stub_pids.append(int(f.read().strip()))

        def quiet_rows(path):
            with open(path, "rb") as f:
                text = f.read().decode("utf-8", errors="replace")
            return [l for l in text.splitlines()
                    if "schedmgrd: scx_quiet: quiet line " in l]

        time.sleep(3.5)        # 跨过至少 3 个转发周期
        rows = quiet_rows(cap_log)
        counts = {}
        for l in rows:
            counts[l] = counts.get(l, 0) + 1
        dupes = sorted(l for l, n in counts.items() if n > 1)
        check("派生安静加载器的转发行恰好 5 行、各行一次（实得 %d 行）"
              % len(rows), len(rows) == 5 and not dupes,
              repr(sorted(counts.items())[:3]))

        # 接管路径：SIGKILL 守护进程 → 新守护进程接管 → 同样恰好一轮
        cap_daemon.kill()
        cap_daemon.wait(timeout=10)
        procs.remove(cap_daemon)
        cap_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"), cap_log, tmpdir,
            "system", config_path=cap_conf)
        procs.append(cap_daemon)
        if not wait_name(conn):
            print("FAIL: quiet-adopt schedmgrd never claimed %s"
                  % BUS_NAME, flush=True)
            with open(cap_log) as f:
                print(f.read(), flush=True)
            return 1
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Properties", "Get",
                            GLib.Variant("(ss)", ("io.kleinia.Sched1",
                                                  "CurrentStrategy")))
        check("新守护进程接管安静加载器", ok and val[0] == "scx_quiet",
              str(val))
        time.sleep(3.5)
        rows = quiet_rows(cap_log)
        counts = {}
        for l in rows:
            counts[l] = counts.get(l, 0) + 1
        dupes = sorted(l for l, n in counts.items() if n > 1)
        check("接管安静加载器的转发行恰好 5 行、各行一次（实得 %d 行）"
              % len(rows), len(rows) == 5 and not dupes,
              repr(sorted(counts.items())[:3]))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "StopStrategy", None, 20000)
        check("安静加载器可被停止", ok, msg)
        stop(cap_daemon)

        # ---- 阶段 D：sim 后端的 D-Bus 契约 -------------------------
        sim_log = os.path.join(tmpdir, "schedmgrd-sim.log")
        sim_daemon = spawn_daemon(
            os.path.join(repo, "daemon", "schedmgrd"), sim_log, tmpdir, "sim")
        procs.append(sim_daemon)
        if not wait_name(conn):
            print("FAIL: sim-backend schedmgrd never claimed %s"
                  % BUS_NAME, flush=True)
            with open(sim_log) as f:
                print(f.read(), flush=True)
            return 1

        ok, val, msg = call(conn, BUS_NAME, ROOT_PATH,
                            "io.kleinia.Manager1", "ListDomains")
        domains = list(val[0]) if ok else []
        check("ListDomains 按 Cpu/Cache/Io 顺序给出域、类型与标题",
              ok and domains == [
                  (ROOT_PATH + "/Cpu", "cpu", "CPU"),
                  (ROOT_PATH + "/Cache", "cache", "Page Cache"),
                  (ROOT_PATH + "/Io", "io", "Disk")],
              str(domains))

        ok, val, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                            "ListStrategies")
        strategies = {e[0]: e for e in val[0]} if ok else {}
        check("ListStrategies 返回五元组，目录内的策略带完整元数据",
              ok and strategies.get("scx_agent") ==
              ("scx_agent", "System agents first",
               "System agents get more CPU; app agents and ordinary "
               "programs compete fairly.", "Agents", "Desktop"),
              str(strategies.get("scx_agent")))
        check("目录未登记的已安装策略排在其后、后四个字段为空",
              ok and strategies.get("scx_simple") ==
              ("scx_simple", "", "simple sched_ext demo scheduler", "", ""),
              str(strategies.get("scx_simple")))
        order = [e[0] for e in val[0]] if ok else []
        check("目录顺序优先于扫描顺序（scx_agent 在 scx_simple 之前）",
              ok and order.index("scx_agent") < order.index("scx_simple"),
              str(order))

        def prop(path, iface, name):
            ok, value, _ = call(conn, BUS_NAME, path,
                                "org.freedesktop.DBus.Properties", "Get",
                                GLib.Variant("(ss)", (iface, name)))
            return ok, (value[0] if ok else None)

        check("初始 PreviousStrategy 为空、LastChangedAt 为 0",
              prop(CPU_PATH, "io.kleinia.Sched1", "PreviousStrategy") ==
              (True, "") and
              prop(CPU_PATH, "io.kleinia.Sched1", "LastChangedAt") ==
              (True, 0))

        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy", GLib.Variant("(s)", ("scx_agent",)))
        check("sim 应用 scx_agent 成功", ok, msg)
        check("首次成功变更：PreviousStrategy 仍是空串",
              prop(CPU_PATH, "io.kleinia.Sched1", "PreviousStrategy") ==
              (True, ""))
        ok, stamp = prop(CPU_PATH, "io.kleinia.Sched1", "LastChangedAt")
        check("首次成功变更新增 LastChangedAt 时间戳",
              ok and isinstance(stamp, int) and stamp > 0, str(stamp))

        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy",
                          GLib.Variant("(s)", ("scx_simple",)))
        check("sim 应用 scx_simple 成功", ok, msg)
        check("PreviousStrategy 记录切换前生效的策略",
              prop(CPU_PATH, "io.kleinia.Sched1", "PreviousStrategy") ==
              (True, "scx_agent"))
        first_stamp = stamp
        ok, stamp = prop(CPU_PATH, "io.kleinia.Sched1", "LastChangedAt")
        check("LastChangedAt 随成功切换前移",
              ok and stamp >= first_stamp, "%s -> %s" % (first_stamp, stamp))

        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy", GLib.Variant("(s)", ("bogus",)))
        check("失败的应用只返回 NoSuchStrategy",
              (not ok) and "NoSuchStrategy" in msg, msg)
        check("失败的变更不改 PreviousStrategy",
              prop(CPU_PATH, "io.kleinia.Sched1", "PreviousStrategy") ==
              (True, "scx_agent"))

        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "StopStrategy", None)
        check("sim 停止成功", ok, msg)
        check("StopStrategy 成功后 PreviousStrategy 是刚停下的策略",
              prop(CPU_PATH, "io.kleinia.Sched1", "PreviousStrategy") ==
              (True, "scx_simple") and
              prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy") ==
              (True, ""))

        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "RestartStrategy", None)
        check("从停止状态 RestartStrategy 成功", ok, msg)
        check("RestartStrategy 成功后 PreviousStrategy 是切换前的空串",
              prop(CPU_PATH, "io.kleinia.Sched1", "PreviousStrategy") ==
              (True, ""), msg)

        dev_path = ROOT_PATH + "/Io/sda"
        check("devices 的 BlockDevice1 属性与 sim 设备数据一致",
              prop(dev_path, "io.kleinia.BlockDevice1", "Name") ==
              (True, "sda") and
              prop(dev_path, "io.kleinia.BlockDevice1", "Model") ==
              (True, "SATA SSD 512G") and
              prop(dev_path, "io.kleinia.BlockDevice1", "SizeBytes") ==
              (True, 512000000000))
        ok, val, msg = call(conn, BUS_NAME, dev_path, "io.kleinia.Sched1",
                            "ListStrategies")
        dev_list = {e[0]: e for e in val[0]} if ok else {}
        check("设备列表并入 iox_* 时直接给目录元数据，不再拼后缀",
              ok and dev_list.get("iox_fifo", ("",))[1] ==
              "First come, first served", str(dev_list.get("iox_fifo")))
        check("设备对象也带 PreviousStrategy/LastChangedAt",
              prop(dev_path, "io.kleinia.Sched1", "PreviousStrategy") ==
              (True, "") and
              prop(dev_path, "io.kleinia.Sched1", "LastChangedAt") ==
              (True, 0))
        stop(sim_daemon)

        return 0
    finally:
        for pid in stub_pids:
            try:
                os.kill(pid, 9)
            except OSError:
                pass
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
    global STRATEGIES
    if "--authority" in sys.argv:
        idx = sys.argv.index("--authority")
        run_authority(sys.argv[idx + 1], sys.argv[idx + 2])
        return 0

    if "--inner" in sys.argv:
        # dbus-run-session 通路：总线地址由 dbus-run-session 注入环境
        idx = sys.argv.index("--inner")
        tmpdir, repo = sys.argv[idx + 1], sys.argv[idx + 2]
        STRATEGIES = os.path.join(repo, "daemon", "strategies.ini")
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
    STRATEGIES = os.path.join(repo, "daemon", "strategies.ini")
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
