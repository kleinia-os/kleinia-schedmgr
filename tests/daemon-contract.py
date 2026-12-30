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
阶段 D（sim 后端）：ListDomains/ListStrategies/属性契约，以及
  [Auto] 关闭时的 Mode=manual、UseAuto 报错、AutoEnabled/Scene 与
  introspection 里自动模式面的有无。
阶段 E（sim 后端 + Enable=true）：Mode 默认 auto、ApplyStrategy 置
  manual 并播报 ModeChanged、UseAuto 切回 auto、Mode 在 state.ini 里
  持久化并跨重启保留。
阶段 F（system 后端 + Enable=true + 假 polkit）：UseAuto 被拒绝时不改
  Mode，授权通过后回到 auto，且 CheckAuthorization 的动作与
  ApplyStrategy 相同；被拒绝的 ApplyStrategy 既不改变该域状态，也不把它
  固定成 manual（pin 只发生在请求已获授权、即将执行时）。
阶段 G（sim 后端 + Enable=true + 假 wident，冷却期为 0）：场景报到后三域
  按映射表切换（含逐盘 elevator）且不置 pin；目标与当前相同时不切换；手动
  ApplyStrategy 后该域不再跟随、UseAuto 后立即按当前场景生效；条目只写一个
  域时其余域回到各自的默认（条目没写的盘原样不动）；表里没有的场景按空条目
  （三域默认）处理且不记警告；表里有的设备不存在时只跳过该条；wident 放弃
  总线名后同样按空条目运行、重新出现后恢复跟随；revision 更低的全量快照被
  丢弃；GetSystemState 返回 null 时场景不变。
阶段 H（sim 后端 + CooldownSec=2）：启动后的首次评估不受冷却期限制；冷却
  期内的场景变化被推迟，到期后按当时的主导场景生效（不回放中间场景）；切换
  失败的场景立即回退到空条目，之后同一场景不再尝试。
阶段 I（system 后端 + Enable=true 冷启动）：状态文件里 Mode=manual 的域照旧
  重放记录的策略，Mode=auto 的域跳过恢复、由决策模块按当前场景（这里是空表
  带来的空条目）生效。

工具需求：cc + pkg-config + gio-2.0 + json-c（编译 PM_SYSFS_ROOT 变体
daemon）、python3 + PyGObject（假权威与假 wident）、dbus-run-session 或
dbus-broker-launch（私有总线）。缺哪个都显式失败。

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


def subscribe_signals(conn, records):
    """把总线上所有信号记进 records：先调用再触发动作，随后 pump()
    让回调在默认主上下文里跑完，再断言收到了哪些信号。"""

    def on_signal(_conn, _sender, path, iface, member, params):
        records.append((path, iface, member, params.unpack()))

    return conn.signal_subscribe(None, None, None, None, None,
                                 Gio.DBusSignalFlags.NONE, on_signal)


def pump(seconds=1.0):
    """在默认主上下文里泵一会儿事件：同步调用之外的信号与回调只有在这
    里才会被分派。"""
    ctx = GLib.MainContext.default()
    deadline = time.time() + seconds
    while time.time() < deadline:
        while ctx.iteration(False):
            pass
        time.sleep(0.02)


def spawn_daemon(daemon_bin, log_path, tmpdir, backend, config_path=None,
                 state_dir=None):
    env = dict(os.environ, DBUS_SESSION_BUS_ADDRESS=BUS_ADDRESS)
    argv = [daemon_bin, "--backend=%s" % backend, "--session",
            "--state-dir=%s" % (state_dir or os.path.join(tmpdir, "state")),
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
        ["pkg-config", "--cflags", "gio-2.0", "json-c"], capture_output=True,
        text=True, check=True).stdout.split()
    cmd = ["cc", "-O2", "-g", "-Wall", "-std=gnu11",
           '-DPM_SYSFS_ROOT="%s"' % fakesys] + cflags + [
        "-o", output,
        os.path.join(repo, "daemon", "schedmgrd.c"),
        os.path.join(repo, "daemon", "schedmgr-core.c"),
        os.path.join(repo, "daemon", "dbus-server.c"),
        os.path.join(repo, "daemon", "backend-sim.c"),
        os.path.join(repo, "daemon", "scene-auto.c"),
        os.path.join(repo, "daemon", "backend-system.c")]
    libs = subprocess.run(
        ["pkg-config", "--libs", "gio-2.0", "json-c"], capture_output=True,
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
        try:
            action = params.unpack()[1]
        except (ValueError, TypeError, AttributeError):
            action = "?"
        log("CheckAuthorization mode=%s action=%s"
            % (" ".join(mode), action))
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


def spawn_wident(log_path):
    """假 wident 发布者（子进程模式）：持有 io.kleinia.Wident，按
    io.kleinia.Wident.Control1 的指令改状态、发 SystemChanged、放弃总线名。"""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "fake-wident.py")
    return subprocess.Popen(
        [sys.executable, script],
        env=dict(os.environ, DBUS_SESSION_BUS_ADDRESS=BUS_ADDRESS),
        stdout=open(log_path, "w"), stderr=subprocess.STDOUT)


def wait_log_line(log_path, needle, deadline_s=8.0):
    deadline = time.time() + deadline_s
    while time.time() < deadline:
        try:
            with open(log_path) as f:
                if needle in f.read():
                    return True
        except OSError:
            pass
        time.sleep(0.05)
    return False


def log_count(log_path, needle):
    try:
        with open(log_path, errors="replace") as f:
            return sum(1 for line in f if needle in line)
    except OSError:
        return 0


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

        # ---- 自动模式：关闭时对外只有 manual ------------------------
        check("未配置 [Auto] 时 AutoEnabled 为 false、Scene 为空串",
              prop(ROOT_PATH, "io.kleinia.Manager1", "AutoEnabled") ==
              (True, False) and
              prop(ROOT_PATH, "io.kleinia.Manager1", "Scene") == (True, ""))
        check("[Auto] Enable=false 时三域 Mode 恒为 manual",
              all(prop(path, "io.kleinia.Sched1", "Mode") == (True, "manual")
                  for path in (CPU_PATH, ROOT_PATH + "/Cache",
                               ROOT_PATH + "/Io")))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "UseAuto", None)
        check("Enable=false 时 UseAuto 报错并说明自动模式已在配置里关闭",
              (not ok) and "NotSupported" in msg
              and "[Auto] Enable=false" in msg,
              "ok=%s msg=%s" % (ok, msg))
        check("设备对象不对外暴露 Mode（模式属于 Io 域）",
              (not prop(dev_path, "io.kleinia.Sched1", "Mode")[0]) or
              prop(dev_path, "io.kleinia.Sched1", "Mode") == (True, "manual"))
        ok, val, msg = call(conn, BUS_NAME, CPU_PATH,
                            "org.freedesktop.DBus.Introspectable",
                            "Introspect")
        xml = val[0] if ok else ""
        check("域对象的 Sched1 introspection 带 UseAuto/Mode/ModeChanged",
              ok and "UseAuto" in xml and
              "<property name='Mode' type='s' access='read'/>" in xml and
              "<signal name='ModeChanged'>" in xml, msg)
        ok, val, msg = call(conn, BUS_NAME, dev_path,
                            "org.freedesktop.DBus.Introspectable",
                            "Introspect")
        xml = val[0] if ok else ""
        check("设备对象的 Sched1 introspection 不带自动模式面",
              ok and "UseAuto" not in xml and
              "name='Mode'" not in xml, msg)
        stop(sim_daemon)

        # ---- 阶段 E：sim 后端的自动模式（Enable=true） --------------
        # 只有这里会写 state.ini 的 Mode：用独立 state 目录，别影响别的
        # 阶段对 state.ini 的断言
        auto_bin = os.path.join(tmpdir, "auto-bin")
        os.makedirs(auto_bin)
        for name in ("scx_agent", "cax_mru", "iox_fifo"):
            write_stub(auto_bin, name, "import sys\nsys.exit(0)\n")
        auto_table = os.path.join(tmpdir, "scene-policies.ini")
        with open(auto_table, "w") as f:
            f.write("[Scene.desktop]\n"
                    "Cpu=scx_agent\nCpuParams=\n"
                    "Cache=cax_mru\nCacheParams=\n"
                    "Io=iox_fifo\nIoParams=\n")
        auto_conf = os.path.join(tmpdir, "schedmgr-auto.conf")
        auto_state = os.path.join(tmpdir, "state-auto")
        with open(auto_conf, "w") as f:
            f.write("[Cpu]\nSchedDirs = %s\nDefaultStrategy = none\n"
                    "[Cache]\nCaxDirs = %s\nCgroup = %s\n"
                    "[Io]\nIoxDirs = %s\n"
                    "[Auto]\nEnable = true\nCooldownSec = 0\n"
                    "Table = %s\nOverride = %s\n"
                    % (auto_bin, auto_bin,
                       os.path.join(tmpdir, "cache_ext_schedmgr"),
                       auto_bin, auto_table,
                       os.path.join(tmpdir, "no-override.ini")))
        auto_log = os.path.join(tmpdir, "schedmgrd-sim-auto.log")

        def start_auto_daemon(log_path):
            proc = spawn_daemon(os.path.join(repo, "daemon", "schedmgrd"),
                                log_path, tmpdir, "sim", config_path=auto_conf,
                                state_dir=auto_state)
            procs.append(proc)
            if not wait_name(conn):
                print("FAIL: auto-mode schedmgrd never claimed %s"
                      % BUS_NAME, flush=True)
                with open(log_path) as f:
                    print(f.read(), flush=True)
            return proc

        auto_daemon = start_auto_daemon(auto_log)
        check("Enable=true 时 AutoEnabled 为 true",
              prop(ROOT_PATH, "io.kleinia.Manager1", "AutoEnabled") ==
              (True, True))
        check("Enable=true 且无记录时三域默认 auto",
              all(prop(path, "io.kleinia.Sched1", "Mode") == (True, "auto")
                  for path in (CPU_PATH, ROOT_PATH + "/Cache",
                               ROOT_PATH + "/Io")))

        signals = []
        sub = subscribe_signals(conn, signals)
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy", GLib.Variant("(s)", ("scx_agent",)))
        pump(0.5)
        check("sim（Enable=true）应用 scx_agent 成功", ok, msg)
        check("ApplyStrategy 之后该域 Mode 变为 manual",
              prop(CPU_PATH, "io.kleinia.Sched1", "Mode") == (True, "manual"))
        check("ModeChanged 报出 manual",
              (CPU_PATH, "io.kleinia.Sched1", "ModeChanged", ("manual",))
              in signals, str([s[2:] for s in signals]))
        check("Mode 属性也以 PropertiesChanged 播报",
              any(s[1] == "org.freedesktop.DBus.Properties" and
                  s[2] == "PropertiesChanged" and s[3][0] ==
                  "io.kleinia.Sched1" and "Mode" in s[3][1] for s in signals),
              str([s[2:] for s in signals]))

        signals.clear()
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "UseAuto", None)
        pump(0.5)
        check("UseAuto 把域切回 auto", ok and
              prop(CPU_PATH, "io.kleinia.Sched1", "Mode") == (True, "auto"),
              msg)
        check("UseAuto 后 ModeChanged 报出 auto",
              (CPU_PATH, "io.kleinia.Sched1", "ModeChanged", ("auto",))
              in signals, str([s[2:] for s in signals]))
        conn.signal_unsubscribe(sub)

        # Mode 持久化在 state.ini 里（只有 system 后端写状态文件）：阶段 F
        # 用同一份 state 目录重启守护进程再断言（见下）
        ok, _, msg = call(conn, BUS_NAME, ROOT_PATH + "/Cache",
                          "io.kleinia.Sched1", "ApplyStrategy",
                          GLib.Variant("(s)", ("cax_mru",)))
        check("sim（Enable=true）应用 cax_mru 成功", ok, msg)
        stop(auto_daemon)

        # ---- 阶段 F：UseAuto 走与 ApplyStrategy 相同的 polkit 动作 ---
        # CPU 域在合成 sysfs 上（sched_ext 关闭）只有 unknown 哨兵，卸载
        # 会被拒；Cache 域在空载时可以直接停止，所以用 Cache 演示 pin 与
        # Mode 的持久化
        cache_path = ROOT_PATH + "/Cache"
        with open(mode_file, "w") as f:
            f.write("deny\n")
        with open(polkit_log, "w") as f:
            f.truncate(0)
        authority = spawn_authority(script, mode_file, polkit_log)
        procs.append(authority)
        if not wait_authority_ready(polkit_log):
            print("FAIL: fake polkit authority never came up for phase F",
                  flush=True)
            return 1
        sys_auto_state = os.path.join(tmpdir, "state-sysauto")
        sys_auto_log = os.path.join(tmpdir, "schedmgrd-system-auto.log")
        # 阶段 F 只看 Mode/polkit 的往返：桌面场景写成"三域都不跑策略"，
        # 让决策模块在启动时无事可做，不和加载器时序纠缠
        sys_auto_table = os.path.join(tmpdir, "scene-sys.ini")
        with open(sys_auto_table, "w") as f:
            f.write("[Scene.desktop]\n"
                    "Cpu=none\nCpuParams=\n"
                    "Cache=none\nCacheParams=\n"
                    "Io=none\nIoParams=\n")
        sys_auto_conf = os.path.join(tmpdir, "schedmgr-sysauto.conf")
        with open(sys_auto_conf, "w") as f:
            f.write("[Cpu]\nSchedDirs = %s\nDefaultStrategy = none\n"
                    "[Cache]\nCaxDirs = %s\nCgroup = %s\n"
                    "[Io]\nIoxDirs = %s\n"
                    "[Auto]\nEnable = true\nCooldownSec = 0\n"
                    "Table = %s\nOverride = %s\n"
                    % (auto_bin, auto_bin,
                       os.path.join(tmpdir, "cache_ext_schedmgr"),
                       auto_bin, sys_auto_table,
                       os.path.join(tmpdir, "no-override.ini")))

        def start_sys_auto():
            proc = spawn_daemon(
                os.path.join(tmpdir, "schedmgrd-sysfs"), sys_auto_log, tmpdir,
                "system", config_path=sys_auto_conf, state_dir=sys_auto_state)

            procs.append(proc)
            if not wait_name(conn):
                print("FAIL: system-backend schedmgrd (auto) never claimed %s"
                      % BUS_NAME, flush=True)
                with open(sys_auto_log) as f:
                    print(f.read(), flush=True)
            return proc

        sys_auto_daemon = start_sys_auto()
        check("system（Enable=true）的 Cache 域默认 auto",
              prop(cache_path, "io.kleinia.Sched1", "Mode") == (True, "auto"))
        ok, _, msg = call(conn, BUS_NAME, cache_path, "io.kleinia.Sched1",
                          "UseAuto", None)
        check("UseAuto 被 polkit 拒绝 → NotAuthorized",
              (not ok) and "NotAuthorized" in msg,
              "ok=%s msg=%s" % (ok, msg))
        check("被拒绝的 UseAuto 不改 Mode",
              prop(cache_path, "io.kleinia.Sched1", "Mode") == (True, "auto"))

        # 被拒绝的变更请求既不改域状态，也不把域固定成 manual（pin 只发生在
        # 请求已获授权、即将执行时）
        signals = []
        sub = subscribe_signals(conn, signals)
        ok, _, msg = call(conn, BUS_NAME, cache_path, "io.kleinia.Sched1",
                          "ApplyStrategy", GLib.Variant("(s)", ("none",)))
        pump(0.6)
        check("被 polkit 拒绝的 ApplyStrategy 返回 NotAuthorized",
              (not ok) and "NotAuthorized" in msg, "ok=%s msg=%s" % (ok, msg))
        check("被拒绝的请求不会把域固定成 manual",
              prop(cache_path, "io.kleinia.Sched1", "Mode") == (True, "auto"),
              str(signals[-3:]))
        check("被拒绝的请求不播报 ModeChanged",
              not any(s[2] == "ModeChanged" for s in signals),
              str([s[2:] for s in signals]))
        conn.signal_unsubscribe(sub)

        # 让域进入 manual：一次明确的 StopStrategy（空载 Cache 上成功）
        with open(mode_file, "w") as f:
            f.write("allow 0.05\n")
        ok, _, msg = call(conn, BUS_NAME, cache_path, "io.kleinia.Sched1",
                          "StopStrategy", None)
        check("system（Enable=true）停止空闲 Cache 域成功", ok, msg)
        check("StopStrategy 之后该域 Mode 变为 manual",
              prop(cache_path, "io.kleinia.Sched1", "Mode") ==
              (True, "manual"))
        stop(sys_auto_daemon)

        # Mode 写进 state.ini 并跨重启保留
        sys_auto_state_ini = os.path.join(sys_auto_state, "state.ini")
        state_text = (open(sys_auto_state_ini).read()
                      if os.path.exists(sys_auto_state_ini) else "")
        check("state.ini 记录 [cache] Mode=manual",
              "[cache]" in state_text and "Mode=manual" in state_text,
              state_text.replace("\n", " ") or "<missing>")
        sys_auto_daemon = start_sys_auto()
        check("重启后 Cache 的 Mode 仍是 manual（Mode 持久化往返）",
              prop(cache_path, "io.kleinia.Sched1", "Mode") ==
              (True, "manual"))

        # 授权通过后 UseAuto 把域切回 auto，polkit 动作与 ApplyStrategy 相同
        with open(polkit_log, "w") as f:
            f.truncate(0)
        ok, _, msg = call(conn, BUS_NAME, cache_path, "io.kleinia.Sched1",
                          "UseAuto", None)
        check("授权通过后 UseAuto 成功", ok, msg)
        check("UseAuto 让域回到 auto",
              prop(cache_path, "io.kleinia.Sched1", "Mode") == (True, "auto"))
        with open(polkit_log) as f:
            actions = [l.split("action=")[-1].strip()
                       for l in f if "CheckAuthorization" in l]
        check("UseAuto 的 polkit 动作与 ApplyStrategy 相同（%s）"
              % "io.kleinia.schedmgr.apply",
              actions == ["io.kleinia.schedmgr.apply"], str(actions))
        stop(sys_auto_daemon)

        # ---- 阶段 G：场景驱动的自动选策略（sim + 假 wident） ----------
        scene_bin = os.path.join(tmpdir, "scene-bin")
        os.makedirs(scene_bin)
        for name in ("scx_agent", "scx_simple", "scx_central", "scx_broken",
                     "cax_mru", "cax_lhd", "cax_s3fifo", "iox_fifo",
                     "iox_wedf", "iox_merge"):
            write_stub(scene_bin, name, "import sys\nsys.exit(0)\n")
        scene_table = os.path.join(tmpdir, "scene-table.ini")
        with open(scene_table, "w") as f:
            # 表里没有 desktop 条目：无主导场景、wident 不在、场景失败都落
            # 空条目（按 RestoreDefault 评估），不需要任何人声明它
            f.write(
                "[Scene.work]\nCpu=scx_simple\nCache=cax_lhd\nIo=iox_wedf\n"
                "IoDevice.sda=mq-deadline\n"
                # 目标与 work 完全一致的第二个场景：切换一次都不该发生
                "[Scene.game]\nCpu=scx_central\nCache=cax_s3fifo\n"
                "Io=iox_merge\n"
                "[Scene.other]\nCpu=scx_agent\nCache=cax_mru\nIo=iox_fifo\n"
                # 只写了一个域：省略的域按各自的 DefaultStrategy 处理，
                # [Cache]/[Io] 都没配默认，因此它们完全不动
                "[Scene.cpuonly]\nCpu=scx_simple\n"
                # 只写 Io：[Cpu] DefaultStrategy=none，省略的 CPU 键回 none
                "[Scene.ioonly]\nIo=iox_wedf\n"
                # sim 不认识 scx_broken：这一场的 CPU 切换必然失败
                "[Scene.broken]\nCpu=scx_broken\nCache=none\nIo=none\n"
                # 表里有、机器上没有的设备只跳过该条
                "[Scene.withghost]\nCpu=scx_agent\nCache=cax_mru\n"
                "Io=iox_fifo\nIoDevice.nvme9n9=bfq\n")

        def scene_config(path, cooldown):
            with open(path, "w") as f:
                f.write("[Cpu]\nSchedDirs = %s\nDefaultStrategy = none\n"
                        "[Cache]\nCaxDirs = %s\nCgroup = %s\n"
                        "[Io]\nIoxDirs = %s\n"
                        "[Auto]\nEnable = true\nCooldownSec = %d\n"
                        "Table = %s\nOverride = %s\n"
                        % (scene_bin, scene_bin,
                           os.path.join(tmpdir, "cache_ext_schedmgr"),
                           scene_bin, cooldown, scene_table,
                           os.path.join(tmpdir, "no-override.ini")))
            return path

        wident_log = os.path.join(tmpdir, "fake-wident.log")
        wident = spawn_wident(wident_log)
        procs.append(wident)
        check("假 wident 持有 io.kleinia.Wident",
              wait_log_line(wident_log, "fake-wident: ready"), wident_log)

        def wident_call(method, params=None):
            return call(conn, "io.kleinia.Wident", "/io/kleinia/Wident",
                        "io.kleinia.Wident.Control1", method, params)

        def scene_of():
            ok, value, _ = call(conn, BUS_NAME, ROOT_PATH,
                                "org.freedesktop.DBus.Properties", "Get",
                                GLib.Variant("(ss)", ("io.kleinia.Manager1",
                                                      "Scene")))
            return value[0] if ok else None

        def wait_prop(path, iface, name, want, deadline_s=6.0):
            deadline = time.time() + deadline_s
            while time.time() < deadline:
                ok, value, _ = call(conn, BUS_NAME, path,
                                    "org.freedesktop.DBus.Properties", "Get",
                                    GLib.Variant("(ss)", (iface, name)))
                if ok and value[0] == want:
                    return True
                pump(0.05)
            return False

        def start_scene_daemon(conf, log_path, state_dir):
            proc = spawn_daemon(os.path.join(repo, "daemon", "schedmgrd"),
                                log_path, tmpdir, "sim", config_path=conf,
                                state_dir=state_dir)
            procs.append(proc)
            if not wait_name(conn):
                print("FAIL: scene daemon never claimed %s" % BUS_NAME,
                      flush=True)
                with open(log_path) as f:
                    print(f.read(), flush=True)
            return proc

        scene_conf = scene_config(os.path.join(tmpdir, "schedmgr-scene.conf"),
                                  0)
        scene_log = os.path.join(tmpdir, "schedmgrd-scene.log")
        scene_daemon = start_scene_daemon(
            scene_conf, scene_log, os.path.join(tmpdir, "state-scene"))
        check("场景模块启动时 Scene 是空串（还没有主导场景）",
              wait_prop(ROOT_PATH, "io.kleinia.Manager1", "Scene", ""),
              str(scene_of()))
        check("场景模块启动后三域仍是 auto",
              all(prop(p, "io.kleinia.Sched1", "Mode") == (True, "auto")
                  for p in (CPU_PATH, ROOT_PATH + "/Cache",
                            ROOT_PATH + "/Io")))

        # 场景报告 → 三域按表切换（含逐盘 elevator），且不置 pin
        wident_call("SetState", GLib.Variant("(st)", ("work", 5)))
        wident_call("EmitSystemChanged")
        check("场景 work 报到后 CPU 切到表里的 scx_simple",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy",
                        "scx_simple"))
        check("场景 work 报到后页缓存切到 cax_lhd",
              wait_prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1",
                        "CurrentStrategy", "cax_lhd"))
        check("场景 work 报到后全局 IO 切到 iox_wedf",
              wait_prop(ROOT_PATH + "/Io", "io.kleinia.Sched1",
                        "CurrentStrategy", "iox_wedf"))
        check("场景 work 的逐盘 elevator 落到 sda",
              wait_prop(ROOT_PATH + "/Io/sda", "io.kleinia.Sched1",
                        "CurrentStrategy", "mq-deadline"))
        check("Scene 属性反映 wident 报告的场景",
              scene_of() == "work", str(scene_of()))
        check("自动切换不置 pin（三域仍报 auto）",
              all(prop(p, "io.kleinia.Sched1", "Mode") == (True, "auto")
                  for p in (CPU_PATH, ROOT_PATH + "/Cache",
                            ROOT_PATH + "/Io")))

        # 目标与当前相同的场景：不产生任何切换
        signals = []
        sub = subscribe_signals(conn, signals)
        wident_call("SetState", GLib.Variant("(st)", ("work", 6)))
        wident_call("EmitSystemChanged")
        pump(1.0)
        check("目标与当前相同时不切换（CPU 仍是 scx_simple）",
              prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy") ==
              (True, "scx_simple"))
        check("目标与当前相同时没有 StrategyChanged",
              not any(s[2] == "StrategyChanged" and s[0] == CPU_PATH
                      for s in signals), str([s[2:] for s in signals]))
        conn.signal_unsubscribe(sub)

        # 手动固定一个域：它不再跟随场景；UseAuto 后立刻按当前场景生效
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "ApplyStrategy", GLib.Variant("(s)", ("scx_agent",)))
        check("场景模块运行中仍可手动 ApplyStrategy", ok, msg)
        check("手动 ApplyStrategy 把 CPU 固定成 manual",
              prop(CPU_PATH, "io.kleinia.Sched1", "Mode") == (True, "manual"))
        wident_call("SetState", GLib.Variant("(st)", ("game", 7)))
        wident_call("EmitSystemChanged")
        check("其余两域跟随新场景（页缓存 cax_s3fifo）",
              wait_prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1",
                        "CurrentStrategy", "cax_s3fifo"))
        check("manual 的 CPU 不跟随场景（仍是 scx_agent）",
              prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy") ==
              (True, "scx_agent"))
        ok, _, msg = call(conn, BUS_NAME, CPU_PATH, "io.kleinia.Sched1",
                          "UseAuto", None)
        check("UseAuto 立即按当前场景生效（CPU 切到 game 的 scx_central）",
              ok and wait_prop(CPU_PATH, "io.kleinia.Sched1",
                               "CurrentStrategy", "scx_central"), msg)
        check("UseAuto 之后该域回到 auto",
              prop(CPU_PATH, "io.kleinia.Sched1", "Mode") == (True, "auto"))

        # 表里没有的场景 → 空条目（三域默认）
        wident_call("SetState", GLib.Variant("(st)", ("nope", 8)))
        wident_call("EmitSystemChanged")
        check("未知场景的 Scene 属性照实报告",
              wait_prop(ROOT_PATH, "io.kleinia.Manager1", "Scene", "nope"),
              str(scene_of()))
        check("未知场景按空条目处理（有默认的 CPU 回 none，没配默认的域不动）",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy", "")
              and prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1",
                       "CurrentStrategy") == (True, "cax_s3fifo")
              and prop(ROOT_PATH + "/Io", "io.kleinia.Sched1",
                       "CurrentStrategy") == (True, "iox_merge"))
        check("未知场景不再记「does not map」警告",
              log_count(scene_log, "does not map") == 0,
              str(log_count(scene_log, "does not map")))

        # 设备不存在：跳过该条，不让整个场景失败
        wident_call("SetState", GLib.Variant("(st)", ("withghost", 9)))
        wident_call("EmitSystemChanged")
        check("场景里的设备不存在时只跳过该条",
              wait_prop(ROOT_PATH, "io.kleinia.Manager1", "Scene",
                        "withghost"))
        check("缺失设备记一条日志",
              wait_log_line(scene_log, "nvme9n9", 3.0), scene_log)
        check("缺失设备不让场景失败",
              log_count(scene_log, "failed") == 0,
              str(log_count(scene_log, "failed")))

        # 只写了一个域的条目：省略的域按 RestoreDefault 处理——[Cpu] 配了
        # DefaultStrategy=none，[Cache]/[Io] 都没配，于是这两域完全不动，
        # 没写在条目里的盘也原样不动
        wident_call("SetState", GLib.Variant("(st)", ("cpuonly", 10)))
        wident_call("EmitSystemChanged")
        check("只配 Cpu 的场景把 CPU 切到 scx_simple",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy",
                        "scx_simple"))
        check("只配 Cpu 的场景不会停掉正在跑的页缓存策略（[Cache] 没有默认）",
              prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1",
                   "CurrentStrategy") == (True, "cax_mru"),
              str(prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1",
                       "CurrentStrategy")))
        check("只配 Cpu 的场景不会停掉正在跑的 IO 策略（[Io] 没有默认）",
              prop(ROOT_PATH + "/Io", "io.kleinia.Sched1",
                   "CurrentStrategy") == (True, "iox_fifo"),
              str(prop(ROOT_PATH + "/Io", "io.kleinia.Sched1",
                       "CurrentStrategy")))
        check("条目没写的盘保持它原来的 elevator（sda 仍是 mq-deadline）",
              wait_prop(ROOT_PATH + "/Io/sda", "io.kleinia.Sched1",
                        "CurrentStrategy", "mq-deadline"),
              str(prop(ROOT_PATH + "/Io/sda", "io.kleinia.Sched1",
                       "CurrentStrategy")))

        # 反过来：只写 Io 的条目里，省略的 CPU 键回配置的默认 none
        wident_call("SetState", GLib.Variant("(st)", ("ioonly", 11)))
        wident_call("EmitSystemChanged")
        check("只配 Io 的场景把全局 IO 切到 iox_wedf",
              wait_prop(ROOT_PATH + "/Io", "io.kleinia.Sched1",
                        "CurrentStrategy", "iox_wedf"))
        check("只配 Io 的场景把 CPU 切回配置的默认（none）",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy", ""),
              str(prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy")))
        check("只配 Io 的场景仍不碰没有默认的页缓存域",
              prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1",
                   "CurrentStrategy") == (True, "cax_mru"),
              str(prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1",
                       "CurrentStrategy")))

        # wident 离开总线 → 空条目；配置了默认的 CPU 回 none，其余域不动
        wident_call("SetState", GLib.Variant("(st)", ("work", 12)))
        wident_call("EmitSystemChanged")
        check("wident 报到 work 后 CPU 切到 scx_simple",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy",
                        "scx_simple"))
        wident_call("DropName", GLib.Variant("(u)", (1200,)))
        check("wident 离开总线后 Scene 变空串",
              wait_prop(ROOT_PATH, "io.kleinia.Manager1", "Scene", ""),
              str(scene_of()))
        check("wident 不在时按空条目评估（CPU 回 none，没配默认的域不动）",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy", "")
              and prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1",
                       "CurrentStrategy") == (True, "cax_lhd")
              and prop(ROOT_PATH + "/Io", "io.kleinia.Sched1",
                       "CurrentStrategy") == (True, "iox_wedf"),
              str(prop(ROOT_PATH + "/Io", "io.kleinia.Sched1",
                       "CurrentStrategy")))
        check("wident 重新出现并报告场景后恢复跟随",
              wait_prop(ROOT_PATH, "io.kleinia.Manager1", "Scene", "work",
                        8.0)
              and wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy",
                            "scx_simple", 8.0))

        # 过期的全量快照：GetSystemState 的应答比后来的 SystemChanged 旧
        wident_call("SetState", GLib.Variant("(st)", ("game", 21)))
        wident_call("SetReplyDelay", GLib.Variant("(u)", (1500,)))
        wident_call("DropName", GLib.Variant("(u)", (300,)))
        pump(0.8)
        wident_call("SetState", GLib.Variant("(st)", ("other", 30)))
        wident_call("EmitSystemChanged")
        check("revision 更高的 SystemChanged 立刻生效",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy",
                        "scx_agent"))
        pump(1.8)
        check("revision 更低的全量快照被丢弃（Scene 仍是 other）",
              scene_of() == "other" and
              prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy") ==
              (True, "scx_agent"), str(scene_of()))

        # GetSystemState 答 null：wident 暂不可用，场景不变
        wident_call("SetState", GLib.Variant("(st)", ("work", 40)))
        wident_call("ReturnNull", GLib.Variant("(b)", (True,)))
        wident_call("DropName", GLib.Variant("(u)", (300,)))
        pump(0.8)
        wident_call("SetState", GLib.Variant("(st)", ("game", 50)))
        wident_call("EmitSystemChanged")
        check("null 快照之前报到的场景照常生效",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy",
                        "scx_central"))
        pump(1.8)
        check("GetSystemState 返回 null 时场景不变",
              scene_of() == "game" and
              prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy") ==
              (True, "scx_central"), str(scene_of()))
        check("null 应答记一条日志",
              log_count(scene_log, "reports no system state") >= 1)
        wident_call("ReturnNull", GLib.Variant("(b)", (False,)))
        stop(scene_daemon)

        # ---- 阶段 H：冷却期与失败场景回退（CooldownSec=2） ------------
        wident_call("SetReplyDelay", GLib.Variant("(u)", (0,)))
        wident_call("SetState", GLib.Variant("(st)", ("", 0)))
        slow_conf = scene_config(
            os.path.join(tmpdir, "schedmgr-scene-slow.conf"), 2)
        slow_log = os.path.join(tmpdir, "schedmgrd-scene-slow.log")
        slow_daemon = start_scene_daemon(
            slow_conf, slow_log, os.path.join(tmpdir, "state-scene-slow"))
        check("冷却期用例的起点是 desktop",
              wait_prop(ROOT_PATH, "io.kleinia.Manager1", "Scene", "") and
              prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy") ==
              (True, ""))

        wident_call("SetState", GLib.Variant("(st)", ("work", 60)))
        wident_call("EmitSystemChanged")
        check("启动后的首次评估不受冷却期限制",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy",
                        "scx_simple", 3.0),
              str(prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy")))
        wident_call("SetState", GLib.Variant("(st)", ("game", 61)))
        wident_call("EmitSystemChanged")
        pump(0.6)
        check("冷却期内的第二次变化被推迟（CPU 仍是 scx_simple）",
              prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy") ==
              (True, "scx_simple"))
        check("推迟时记一条冷却日志",
              log_count(slow_log, "cooldown expires") >= 1)
        wident_call("SetState", GLib.Variant("(st)", ("other", 62)))
        wident_call("EmitSystemChanged")
        pump(0.4)
        check("冷却期内再换场景仍按推迟处理",
              prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy") ==
              (True, "scx_simple"))
        check("冷却到期后按当时的主导场景生效（other，不是 game）",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy",
                        "scx_agent", 8.0) and scene_of() == "other",
              str(prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy")))

        # 切换失败：立即（不受冷却期限制）回退到空条目，同一场景不再尝试
        pump(2.2)
        wident_call("SetState", GLib.Variant("(st)", ("broken", 63)))
        wident_call("EmitSystemChanged")
        check("失败的场景立即回退到空条目（三域都不跑策略）",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy", "")
              and wait_prop(ROOT_PATH + "/Io", "io.kleinia.Sched1",
                            "CurrentStrategy", ""),
              str(prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy")))
        check("失败日志含场景 id 与原因",
              log_count(slow_log, "scene 'broken': switching Cpu to "
                                  "'scx_broken' failed:") == 1, slow_log)
        wident_call("EmitSystemChanged")
        pump(1.2)
        check("已失败的场景再次成为主导时不再尝试",
              prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy") ==
              (True, "") and
              log_count(slow_log, "no such strategy: scx_broken") == 1,
              str(log_count(slow_log, "no such strategy: scx_broken")))
        check("Scene 仍反映 wident 的报告（broken）",
              scene_of() == "broken", str(scene_of()))
        stop(slow_daemon)

        # ---- 阶段 I：Enable=true 的冷启动 -----------------------------
        # 状态文件里 CPU 是 manual（记录 scx_heartbeat，照旧恢复）、Cache 是
        # auto（记录 cax_lhd，跳过恢复并按空条目——即默认——生效）
        cold_bin = os.path.join(tmpdir, "cold-bin")
        os.makedirs(cold_bin)
        cold_pid = os.path.join(tmpdir, "cold.pid")
        write_stub(cold_bin, "scx_heartbeat", '''import os, signal, sys, time
with open(%r, "w") as f:
    f.write("enabled\\n")
with open(%r, "w") as f:
    f.write(str(os.getpid()))
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''' % (se_state, cold_pid))
        write_stub(cold_bin, "cax_lhd", '''import signal, sys, time
signal.signal(signal.SIGINT, lambda *a: sys.exit(0))
signal.signal(signal.SIGTERM, lambda *a: sys.exit(0))
while True:
    time.sleep(0.2)
''')
        cold_table = os.path.join(tmpdir, "scene-cold.ini")
        with open(cold_table, "w") as f:
            # 只有注释的空表：没有场景可配，任何场景都是空条目
            f.write("# no scene: every domain follows RestoreDefault\n")
        cold_conf = os.path.join(tmpdir, "schedmgr-cold.conf")
        with open(cold_conf, "w") as f:
            f.write("[Cpu]\nSchedDirs = %s\nDefaultStrategy = none\n"
                    "[Cache]\nCaxDirs = %s\nCgroup = %s\n"
                    "[Io]\nIoxDirs = %s\n"
                    "[Auto]\nEnable = true\nCooldownSec = 0\n"
                    "Table = %s\nOverride = %s\n"
                    % (cold_bin, cold_bin,
                       os.path.join(tmpdir, "cache_ext_schedmgr"),
                       cold_bin, cold_table,
                       os.path.join(tmpdir, "no-override.ini")))
        cold_state = os.path.join(tmpdir, "state-cold")
        os.makedirs(cold_state)
        with open(os.path.join(cold_state, "state.ini"), "w") as f:
            f.write("[cpu]\nStrategy=scx_heartbeat\nMode=manual\n"
                    "[cache]\nStrategy=cax_lhd\nMode=auto\n"
                    "[io]\nMode=auto\n")
        with open(se_state, "w") as f:
            f.write("disabled\n")
        cold_log = os.path.join(tmpdir, "schedmgrd-cold.log")
        cold_daemon = spawn_daemon(
            os.path.join(tmpdir, "schedmgrd-sysfs"), cold_log, tmpdir,
            "system", config_path=cold_conf, state_dir=cold_state)
        procs.append(cold_daemon)
        if not wait_name(conn):
            print("FAIL: cold-start schedmgrd never claimed %s" % BUS_NAME,
                  flush=True)
            with open(cold_log) as f:
                print(f.read(), flush=True)
            return 1
        check("manual 域照旧恢复状态文件里的策略（CPU 跑起 scx_heartbeat）",
              wait_prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy",
                        "scx_heartbeat", 20.0),
              str(prop(CPU_PATH, "io.kleinia.Sched1", "CurrentStrategy")))
        check("auto 域不做状态文件恢复（Cache 停在默认，即不跑策略）",
              prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1",
                   "CurrentStrategy") == (True, ""),
              str(prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1",
                       "CurrentStrategy")))
        check("冷启动不改 Mode（cpu manual / cache auto）",
              prop(CPU_PATH, "io.kleinia.Sched1", "Mode") == (True, "manual")
              and prop(ROOT_PATH + "/Cache", "io.kleinia.Sched1", "Mode") ==
              (True, "auto"))
        stop(cold_daemon)
        try:
            with open(cold_pid) as f:
                os.kill(int(f.read()), 9)
        except (OSError, ValueError):
            pass
        with open(se_state, "w") as f:
            f.write("disabled\n")
        stop(wident)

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
