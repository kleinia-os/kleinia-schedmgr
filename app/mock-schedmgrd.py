#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""mock-schedmgrd.py — io.kleinia.SchedMgr 的模拟 daemon（sim 语义）。

在一条总线上实现 schedmgrd 的完整对外接口，供 GUI、GNOME Shell 扩展与
自动化测试在没有 C daemon 时联调。行为以 daemon 的 sim 后端为准
（backend-sim.c + dbus-server.c）：

  io.kleinia.Manager1  @ /io/kleinia/SchedMgr      Version=1 / Backend="sim" / KernelRelease
  io.kleinia.Sched1    @ /io/kleinia/SchedMgr/Cpu  EEVDF + scx_* 策略表（"none" = 不加载
                       /Cache                      sched_ext 策略；Cache 只列 cax_*，没有
                       /Io     （全局 iox 域）     none——停止用 StopStrategy）
                       /Io/<dev>（native ∪ iox）   ListStrategies / ApplyStrategy(WithParams)
                                                   / StopStrategy / RestartStrategy /
                                                   RestoreDefault + 属性 + 信号
  io.kleinia.Io1       @ /io/kleinia/SchedMgr/Io   Devices:ao + DevicesChanged()

方法语义（与 C daemon 一一对应）：
  * 信号顺序：StrategyChanged → PropertiesChanged(CurrentStrategy) →
    PropertiesChanged(CurrentParams)；每次属性变更都是恰好携带一个属性的
    独立 PropertiesChanged（CurrentStrategy 与 CurrentParams 分两条发，
    Available 与 StatusMessage 也分两条发）；设备对象另有
    PropertiesChanged(StatusMessage)。
  * ApplyStrategy：域/设备不可用 → NotAvailable；策略不在列表 → NoSuchStrategy；
    例外（C12）：三个加载器域（Cpu / Cache / 全局 Io）一律接受 "none"——
    空闲时立即成功、信号行为与空闲 StopStrategy 相同，有策略在运行时等同
    StopStrategy；Cache 与全局 Io 的 ListStrategies 仍不列出 none；设备对象
    不在此列（设备的 none 是真实 elevator 名）。设备 iox_* 项 = 拉起全局
    iox 加载器 + 设备写 scx_io；全局 iox 是单选事实，其余 scx_io 设备的
    有效名联动跟随。
  * StopStrategy：设备 = 恢复该设备 DefaultStrategy（无默认值 → NoDefault）；
    其它域即使空闲也成功并把 CurrentStrategy 规约为 ""，信号照发。
  * RestartStrategy：无当前且无最近成功策略 → NotRunning。
  * RestoreDefault：无 DefaultStrategy → NoDefault。
  * 设备 CurrentStrategy 是有效名：raw elevator ≠ scx_io → elevator 名；
    = scx_io → 运行中的全局 iox 名，无加载器时为 "scx_io" 并置 StatusMessage=
    "scx_io scheduler selected but no iox policy is running"。

测试注入接口 io.kleinia.Mock1（根对象；真实 daemon 没有）：
  PokeEvent(s type, s arg) — type 与 arg 的约定：
    hotplug-add <dev>        插入块设备：注册 /Io/<dev> 对象（初始 elevator=none、
                             DefaultStrategy=mq-deadline、描述 simulated block device
                             (hotplug)），更新 Devices 属性并发 DevicesChanged；
                             名字不在合法集合 [A-Za-z0-9_]{1,63} 内（含超长、
                             连字符、'/' 等一切集合外字符）或与既有设备重名
                             报 Failed
    hotplug-remove <dev>     拔出设备：注销对象、更新 Devices、发 DevicesChanged；
                             设备不存在报 Failed
    fail-next <strategy|*>   下一次 Cpu 域 ApplyStrategy(<strategy>；*=任意) 在请求
                             被接受之后失败：发 StrategyFailed(strategy, 原因) 并回
                             Failed 方法错误，状态不变（复刻后端确认失败的时序）
    fail-switch <path> <strategy|*>
                             该对象下一次 ApplyStrategy(WithParams)（strategy 匹配
                             或 * = 任意）模拟“切换后新加载器起不来、原策略回滚”：
                             有策略在运行时先发恢复信号 StrategyChanged(原策略,
                             原参数) 与属性变更，再发 StrategyFailed(请求策略,
                             合并原因)，回 Failed 方法错误；原策略保持运行，
                             StatusMessage 说明失败与恢复（复刻 system 后端
                             回滚成功的信号顺序）。空闲时退化为普通失败
                             （StrategyFailed + 状态不变）。
    fail-switch-lost <path> <strategy|*>
                             同上，但回滚也失败：先发 StrategyFailed(请求策略,
                             两者合并的原因)，随后 StrategyChanged("") 与属性
                             变更（卸载），StatusMessage 说明两者都失败且当前
                             无策略运行（复刻回滚失败的信号顺序）。
    deny-next <path> <msg>   该对象下一次状态变更方法回 io.kleinia.Sched1.NotAuthorized，
                             消息正文为 <msg>（复刻 polkit 拒绝）
    busy-next <path>         该对象下一次状态变更方法回 Failed
                             "another strategy operation is in progress"（复刻
                             daemon 的同对象操作在途保护）
    delay-next <path> <ms>   该对象下一次状态变更方法延迟 <ms> 毫秒后再按正常
                             语义处理（复刻慢授权/慢后端）
    default <path> <value>   设置该对象的 DefaultStrategy 并发
                             PropertiesChanged(DefaultStrategy)；value 为 "-" 或
                             空串表示清除
    defaults-clear-devices   清空全部设备对象的 DefaultStrategy（逐设备发
                             PropertiesChanged），复刻“没有任何设备默认值”
    availability <cpu|cache|io> <on|off>
                             置域不可用/可用；off 时 StatusMessage=
                             "simulated unavailability"（与 daemon 的
                             Sim1.SetAvailable 一致），并发 PropertiesChanged
  状态变更方法 = ApplyStrategy / ApplyStrategyWithParams / StopStrategy /
  RestartStrategy / RestoreDefault 五个；deny/busy/delay 注入各消费一次。
  DumpState() -> s — 全部对象状态 JSON（{"_devices": [...], "<path>": {...}}）。

总线接入：
  * 默认在 DBUS_SESSION_BUS_ADDRESS 指向的会话总线上占名；
  * KLEINIA_SCHEDMGR_ADDRESS=<dbus address> 时直连该地址并在其上占名
    （GUI 的 mock 模式经同一钩子直连，二者落在同一条总线上）。

sim 纪律：只改内存态 + 发信号，绝不触碰真实 sysfs/进程；跳过 polkit。
"""

import json
import os
import platform
import re
import signal as os_signal
import sys
import traceback

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

BUS_NAME = "io.kleinia.SchedMgr"
ROOT_PATH = "/io/kleinia/SchedMgr"
CPU_PATH = ROOT_PATH + "/Cpu"
CACHE_PATH = ROOT_PATH + "/Cache"
IO_PATH = ROOT_PATH + "/Io"
IO_DEV_PREFIX = IO_PATH + "/"

IFACE_POLICY = "io.kleinia.Sched1"
IFACE_MANAGER = "io.kleinia.Manager1"
IFACE_IO = "io.kleinia.Io1"
IFACE_MOCK = "io.kleinia.Mock1"
ERROR_NS = "io.kleinia.Sched1."

# 与 daemon 的同对象操作在途保护共用同一消息正文（客户端按正文分类）
IN_PROGRESS_MESSAGE = "another strategy operation is in progress"
# 设备 elevator=scx_io 且无全局 iox 加载器运行时的 StatusMessage（daemon 的
# pm_iox_no_loader_message() 同文）
NO_IOX_LOADER_MESSAGE = \
    "scx_io scheduler selected but no iox policy is running"
# 域不可用时的 StatusMessage（daemon 的 Sim1.SetAvailable 同文）
SIMULATED_UNAVAILABLE_MESSAGE = "simulated unavailability"

# fail-switch 注入复刻的 daemon 合并原因（单行，加载器输出行以 "; " 连接，
# 与 pm_loader_failure_summary 的产物同形）
SWITCH_LOADER_LINES = ("strategy process exited before confirmation "
                       "(exit status 1): Error: Failed to load BPF program; "
                       "Caused by: Invalid argument (os error 22)")

NODE_XML = """
<node>
  <interface name="io.kleinia.Manager1">
    <property name="Version" type="u" access="read"/>
    <property name="Backend" type="s" access="read"/>
    <property name="KernelRelease" type="s" access="read"/>
  </interface>
  <interface name="io.kleinia.Mock1">
    <method name="PokeEvent">
      <arg type="s" name="type" direction="in"/>
      <arg type="s" name="arg" direction="in"/>
    </method>
    <method name="DumpState">
      <arg type="s" name="state" direction="out"/>
    </method>
  </interface>
  <interface name="io.kleinia.Sched1">
    <method name="ListStrategies">
      <arg type="a(ss)" name="strategies" direction="out"/>
    </method>
    <method name="ApplyStrategy">
      <arg type="s" name="strategy" direction="in"/>
    </method>
    <method name="ApplyStrategyWithParams">
      <arg type="s" name="strategy" direction="in"/>
      <arg type="as" name="args" direction="in"/>
    </method>
    <method name="StopStrategy"/>
    <method name="RestartStrategy"/>
    <method name="RestoreDefault"/>
    <property name="CurrentStrategy" type="s" access="read"/>
    <property name="CurrentParams" type="as" access="read"/>
    <property name="DefaultStrategy" type="s" access="read"/>
    <property name="Description" type="s" access="read"/>
    <property name="Available" type="b" access="read"/>
    <property name="StatusMessage" type="s" access="read"/>
    <signal name="StrategyChanged">
      <arg type="s" name="strategy"/>
      <arg type="as" name="params"/>
    </signal>
    <signal name="StrategyFailed">
      <arg type="s" name="strategy"/>
      <arg type="s" name="reason"/>
    </signal>
  </interface>
  <interface name="io.kleinia.Io1">
    <property name="Devices" type="ao" access="read"/>
    <signal name="DevicesChanged"/>
  </interface>
</node>
"""

# CPU：none = EEVDF（内核默认调度类）；其余为 sched_ext 策略
#（描述与 daemon 策略描述表的英文源串逐串一致）
CPU_STRATEGIES = [
    ("none", "EEVDF (kernel default scheduling class)"),
    ("scx_agent", "agent-aware sched_ext scheduler (acb)"),
    ("scx_simple", "simple sched_ext demo scheduler"),
    ("scx_central", "central-pool sched_ext scheduler"),
]
# Cache：只列已安装的 cax_* 加载器，没有 none（daemon 的 sim 后端同构）
CACHE_STRATEGIES = [
    ("cax_mru", "most-recently-used page-eviction policy"),
    ("cax_lhd", "LRU-heap-diff page-eviction policy"),
    ("cax_s3fifo", "S3-FIFO page-eviction policy"),
]
# 全局 /Io = iox 域："none" = 停止全局加载器（设备 elevator 不回退）
IOX_STRATEGIES = [
    ("none", "no global IO policy (kernel elevators only)"),
    ("iox_fifo", "first-in-first-out iosched_ext policy"),
    ("iox_wedf", "weighted-EDF iosched_ext policy"),
    ("iox_merge", "request-merging iosched_ext policy"),
]
# 设备：native elevator（含 scx_io 开关本身）∪ iox 策略项
NATIVE_DEV_STRATEGIES = [
    ("none", "no scheduler"),
    ("mq-deadline", "multiqueue deadline scheduler"),
    ("kyber", "Kyber I/O scheduler"),
    ("bfq", "Budget Fair Queueing scheduler"),
    ("scx_io", "sched_ext IO scheduler"),
]
IOX_DEV_ITEMS = [(n, "%s (global eBPF policy)" % d)
                 for n, d in IOX_STRATEGIES if n != "none"]
DEV_STRATEGIES = NATIVE_DEV_STRATEGIES + IOX_DEV_ITEMS

# 状态变更方法集合（deny/busy/delay 注入与“在途”判断都用它）
MUTATING_METHODS = ("ApplyStrategy", "ApplyStrategyWithParams", "StopStrategy",
                    "RestartStrategy", "RestoreDefault")


class MockError(Exception):
    """按 DBus API 语义抛出的错误（名字在 io.kleinia.Sched1. 前缀下）。"""

    def __init__(self, short, message):
        super().__init__(message)
        self.name = ERROR_NS + short
        self.message = message


class SimDomain(object):
    """一个 Sched1 对象（Cpu / Cache / 全局 Io / 每设备）的模拟状态。

    设备对象额外跟踪 raw elevator：CurrentStrategy 是有效名
    （raw ≠ scx_io → raw；raw = scx_io → 运行中的全局 iox 名，无加载器时
    为 "scx_io"）。current 始终镜像有效名，与 daemon 的 current/refresh
    行为对齐。last 记录最近一次成功应用的非空策略（供 RestartStrategy）。
    """

    def __init__(self, path, kind, description, strategies,
                 default="", current="", raw=None):
        self.path = path
        self.kind = kind            # 'cpu' | 'cache' | 'io' | 'device'
        self.description = description
        self.strategies = list(strategies)
        self.default = default
        self.current = current      # "" = 未运行/none
        self.params = []
        self.last = ""              # 最近一次成功应用的非空策略
        self.last_params = []
        self.available = True
        self.status = ""
        self.emitted_status = None  # 上次发出的 StatusMessage（联动去重）
        self.raw = raw if raw is not None else \
            (current if kind == "device" else None)

    @property
    def names(self):
        return [name for name, _ in self.strategies]

    def effective(self):
        if self.kind != "device":
            return self.current
        if self.raw != "scx_io":
            return self.raw
        return self.global_current or "scx_io"

    @property
    def global_current(self):
        app = getattr(self, "app", None)
        io = app.domains.get(IO_PATH) if app is not None else None
        return io.current if io is not None else ""

    def status_now(self):
        """设备当前 StatusMessage：scx_io elevator 无全局加载器 → 提示。"""
        if self.kind == "device" and self.available and self.raw == "scx_io" \
                and not self.global_current:
            return self.status or NO_IOX_LOADER_MESSAGE
        return self.status

    def props(self):
        if self.kind == "device":
            return {
                "CurrentStrategy": self.effective(),
                "CurrentParams": [],
                "DefaultStrategy": self.default,
                "Description": self.description,
                "Available": self.available,
                "StatusMessage": self.status_now(),
            }
        return {
            "CurrentStrategy": self.current,
            "CurrentParams": list(self.params),
            "DefaultStrategy": self.default,
            "Description": self.description,
            "Available": self.available,
            "StatusMessage": self.status,
        }


class MockDaemon(object):
    def __init__(self, conn):
        self.conn = conn
        self.domains = {}          # path -> SimDomain
        self._dev_order = []       # 设备路径顺序
        self._reg_ids = []         # 常驻对象（根 / 三域 / Io1）的注册 id
        self._device_regs = {}     # 设备路径 -> 注册 id（拔出时注销）
        self._fail_next = None     # (strategy, reason)：cpu 域下一次应用失败
        self._fail_switch = None   # (path, strategy, lost)：下一次切换失败注入
        self._injections = {}      # path -> ("deny"|"busy", 名字, 消息) | ("delay", 毫秒)
        self._policy_info = Gio.DBusNodeInfo.new_for_xml(
            NODE_XML).lookup_interface(IFACE_POLICY)
        self._seed()
        self._register_all()
        for domain in self.domains.values():
            domain.app = self

    # ------------------------------------------------------------------
    # 初始数据（mock 的 fixture 选择）：策略表与对象描述沿用 C sim 后端的
    # 数据集，但每台设备都带 default="mq-deadline"——C sim 后端的设备没有
    # 默认值（对它 StopStrategy/RestoreDefault 起初返回 NoDefault）。给
    # fixture 设备配默认值是为了让恢复流程能在 mock 上被测到；要复现
    # “无默认值”状态用 `default <path> -` 注入清掉。
    # ------------------------------------------------------------------
    def _seed(self):
        self.domains[CPU_PATH] = SimDomain(
            CPU_PATH, "cpu", "CPU scheduler", CPU_STRATEGIES, default="none")
        self.domains[CACHE_PATH] = SimDomain(
            CACHE_PATH, "cache", "Page cache policy", CACHE_STRATEGIES,
            default="cax_mru")
        self.domains[IO_PATH] = SimDomain(
            IO_PATH, "io", "IO policy", IOX_STRATEGIES)
        for dev, desc in (("sda", "SATA SSD 512G"),
                          ("nvme0n1", "NVMe SSD 1T"),
                          ("nvme1n1", "NVMe SSD 2T")):
            path = IO_DEV_PREFIX + dev
            self.domains[path] = SimDomain(
                path, "device", desc, DEV_STRATEGIES,
                default="mq-deadline", current="kyber", raw="kyber")
            self._dev_order.append(path)

    # ------------------------------------------------------------------
    # 对象注册
    # ------------------------------------------------------------------
    def _register_all(self):
        node = Gio.DBusNodeInfo.new_for_xml(NODE_XML)
        self._reg_ids.append(self.conn.register_object(
            ROOT_PATH, node.lookup_interface(IFACE_MANAGER),
            self._manager_method, self._get_property, None))
        self._reg_ids.append(self.conn.register_object(
            ROOT_PATH, node.lookup_interface(IFACE_MOCK),
            self._mock_method, None, None))
        self._reg_ids.append(self.conn.register_object(
            IO_PATH, node.lookup_interface(IFACE_IO),
            self._io_method, self._get_property, None))
        for path in self._dev_order + [CPU_PATH, CACHE_PATH, IO_PATH]:
            self._register_device(path)

    def _register_device(self, path):
        self._device_regs[path] = self.conn.register_object(
            path, self._policy_info, self._policy_method,
            self._get_property, None)

    # ------------------------------------------------------------------
    # 属性读取（GDBus 自动处理 Properties.Get/GetAll 与 Introspect/Peer）
    # ------------------------------------------------------------------
    def _get_property(self, conn, sender, path, iface, prop):
        if iface == IFACE_MANAGER:
            values = {
                "Version": GLib.Variant("u", 1),
                "Backend": GLib.Variant("s", "sim"),
                "KernelRelease": GLib.Variant("s", platform.release()),
            }
            return values.get(prop)
        if iface == IFACE_POLICY:
            domain = self.domains.get(path)
            if domain is None:
                return None
            props = domain.props()
            if prop not in props:
                return None
            type_str = {"CurrentStrategy": "s", "CurrentParams": "as",
                        "DefaultStrategy": "s", "Description": "s",
                        "Available": "b", "StatusMessage": "s"}[prop]
            return GLib.Variant(type_str, props[prop])
        if iface == IFACE_IO and path == IO_PATH and prop == "Devices":
            return GLib.Variant("ao", list(self._dev_order))
        return None

    def _manager_method(self, conn, sender, path, iface, method, params,
                        invocation):
        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.UnknownMethod",
            "io.kleinia.Manager1 defines no methods")

    def _io_method(self, conn, sender, path, iface, method, params,
                   invocation):
        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.UnknownMethod",
            "io.kleinia.Io1 defines no methods (properties + DevicesChanged only)")

    # ------------------------------------------------------------------
    # Sched1 方法
    # ------------------------------------------------------------------
    def _policy_method(self, conn, sender, path, iface, method, params,
                       invocation):
        domain = self.domains.get(path)
        if domain is None:
            invocation.return_dbus_error(ERROR_NS + "Failed",
                                         "unknown object %s" % path)
            return
        if method in MUTATING_METHODS:
            injected = self._injections.pop(path, None)
            if injected is not None:
                if injected[0] == "delay":
                    self._log("INJECT %s %s delayed %sms"
                              % (path.rsplit("/", 1)[-1], method, injected[1]))
                    GLib.timeout_add(injected[1], self._dispatch, domain,
                                     method, params, invocation)
                    return
                self._log("INJECT %s %s -> %s: %s"
                          % (path.rsplit("/", 1)[-1], method,
                             injected[1], injected[2]))
                invocation.return_dbus_error(injected[1], injected[2])
                return
        self._dispatch(domain, method, params, invocation)

    def _dispatch(self, domain, method, params, invocation):
        path = domain.path
        try:
            if method == "ListStrategies":
                invocation.return_value(
                    GLib.Variant("(a(ss))", (domain.strategies,)))
            elif method == "ApplyStrategy":
                (strategy,) = params.unpack()
                self._apply(domain, strategy, [])
                invocation.return_value(None)
            elif method == "ApplyStrategyWithParams":
                strategy, args = params.unpack()
                self._apply(domain, strategy, list(args))
                invocation.return_value(None)
            elif method == "StopStrategy":
                self._stop(domain)
                invocation.return_value(None)
            elif method == "RestartStrategy":
                self._restart(domain)
                invocation.return_value(None)
            elif method == "RestoreDefault":
                self._restore_default(domain)
                invocation.return_value(None)
            else:
                invocation.return_dbus_error(
                    "org.freedesktop.DBus.Error.UnknownMethod",
                    "no such method %s" % method)
        except MockError as err:
            self._log("ERR  %s %s -> %s: %s"
                      % (path.rsplit("/", 1)[-1], method, err.name, err.message))
            invocation.return_dbus_error(err.name, err.message)
        except Exception as err:  # 显式失败：不给客户端留一个永不应答的调用
            import traceback
            self._log("BUG  %s %s\n%s"
                      % (path, method, traceback.format_exc()))
            invocation.return_dbus_error(ERROR_NS + "Failed",
                                         "mock internal error: %s" % err)

    # ------------------------------------------------------------------
    # 应用链：校验 → fail-next 注入 → 生效。与 daemon 一致，校验类失败只回
    # 方法错误；被接受的请求失败才发 StrategyFailed。
    # ------------------------------------------------------------------
    def _validate(self, domain, strategy, params):
        if not domain.available:
            raise MockError("NotAvailable", "not available: %s"
                            % (domain.status or domain.description))
        if domain.kind == "device" and params:
            raise MockError("NotSupported",
                            "device objects do not accept strategy parameters")
        if domain.kind in ("cpu", "io") and strategy == "none" and params:
            raise MockError("NotSupported",
                            "strategy 'none' takes no parameters")
        # "none" 是三个加载器域的隐含合法值（回到内核默认/停止加载器），
        # 即使不出现在 ListStrategies 里（C12）；设备对象的 none 是真实
        # elevator 名，本来就在列表里
        if strategy not in domain.names and not (
                strategy == "none"
                and domain.kind in ("cpu", "cache", "io")):
            raise MockError("NoSuchStrategy", "no such strategy: %s" % strategy)

    def _apply(self, domain, strategy, params):
        self._validate(domain, strategy, params)
        if domain.kind == "cpu" and self._fail_next is not None \
                and self._fail_next[0] in (strategy, "*"):
            _, reason = self._fail_next
            self._fail_next = None
            self._log("INJECT fail-next consumed (%s)" % strategy)
            self._emit_failed(domain, strategy, reason)
            raise MockError("Failed", reason)
        if self._fail_switch is not None \
                and self._fail_switch[0] == domain.path \
                and self._fail_switch[1] in (strategy, "*"):
            lost = self._fail_switch[2]
            self._fail_switch = None
            self._fail_switch_event(domain, strategy, lost)
        self._execute(domain, strategy, params)

    def _fail_switch_event(self, domain, strategy, lost):
        """复刻 system 后端的切换失败：有原策略时先恢复（回滚成功）或卸载
        （回滚失败），信号顺序与 daemon 完全一致，方法错误合并两段原因。"""
        path = domain.path
        old = domain.current or "?"
        # 信号顺序与 daemon 一致：StatusMessage 属性先于 StrategyFailed
        # （失败先落状态面，再发失败信号），失败信号先于卸载信号
        # （回滚失败时）或后于恢复信号（回滚成功时），保证客户端的失败
        # 提示不被随后的状态信号抹掉
        if lost:
            if domain.current:
                combined = (
                    "switch to '%s' failed: %s; restoring previous strategy "
                    "'%s' also failed: no such strategy: %s; no strategy is "
                    "running" % (strategy, SWITCH_LOADER_LINES, old, old))
                domain.status = (
                    "Switch to %s failed: %s; restoring %s also failed: "
                    "no such strategy: %s; no strategy is running"
                    % (strategy, SWITCH_LOADER_LINES, old, old))
            else:
                combined = "Strategy '%s' failed: %s" % (
                    strategy, SWITCH_LOADER_LINES)
                domain.status = combined
            self._emit_props(path, IFACE_POLICY, {
                "StatusMessage": GLib.Variant("s", domain.status)})
            self._emit_failed(domain, strategy, combined)
            if domain.current:
                self._set_current(domain, "", [])
                self._sync_devices()
            self._log("INJECT fail-switch-lost consumed (%s on %s)"
                      % (strategy, path))
        else:
            if domain.current:
                restored = domain.current
                restored_params = list(domain.params)
                combined = (
                    "switch to '%s' failed: %s; previous strategy '%s' was "
                    "restored" % (strategy, SWITCH_LOADER_LINES, restored))
                domain.status = ("Switch to %s failed: %s; previous strategy "
                                 "%s is running again"
                                 % (strategy, SWITCH_LOADER_LINES, restored))
                # 恢复信号在前、失败信号在后：客户端在非空 StrategyChanged
                # 上清失败提示，这个顺序保证提示存活
                self._set_current(domain, restored, restored_params)
                if domain.kind in ("cpu", "cache", "io"):
                    self._sync_devices()
                self._emit_props(path, IFACE_POLICY, {
                    "StatusMessage": GLib.Variant("s", domain.status)})
                self._emit_failed(domain, strategy, combined)
            else:
                combined = "Strategy '%s' failed: %s" % (
                    strategy, SWITCH_LOADER_LINES)
                domain.status = combined
                self._emit_props(path, IFACE_POLICY, {
                    "StatusMessage": GLib.Variant("s", domain.status)})
                self._emit_failed(domain, strategy, combined)
            self._log("INJECT fail-switch consumed (%s on %s)"
                      % (strategy, path))
        raise MockError("Failed", combined)

    def _execute(self, domain, strategy, params):
        if domain.kind == "device" and strategy.startswith("iox_"):
            if not self.domains[IO_PATH].available:
                raise MockError(
                    "NotAvailable",
                    "kernel lacks iosched_ext (scx_io elevator)")
            # 全局 iox 是单选事实：先落全局（发全局信号 + 联动），设备随后
            # 写 scx_io 并以 iox 名为当前有效名
            self._set_current(self.domains[IO_PATH], strategy, [])
            domain.raw = "scx_io"
            self._set_current(domain, strategy, None)
            self._sync_devices()
            self._log("APPLY %s <- %s"
                      % (domain.path.rsplit("/", 1)[-1], strategy))
            return
        if domain.kind == "device":
            domain.raw = strategy
            self._set_current(domain, strategy, None)
            self._sync_devices()
            self._log("APPLY %s <- %s"
                      % (domain.path.rsplit("/", 1)[-1], strategy))
            return
        if domain.kind == "io":
            self._set_current(domain, "" if strategy == "none" else strategy,
                              [])
            # 一次成功收尾会结束上一轮失败提示（daemon 同语义）
            if domain.status:
                domain.status = ""
                self._emit_props(domain.path, IFACE_POLICY, {
                    "StatusMessage": GLib.Variant("s", "")})
            self._sync_devices()
            self._log("APPLY Io <- %s" % strategy)
            return
        # cpu / cache："none" = 卸载回内核默认，CurrentStrategy 规约为 ""
        current = "" if strategy == "none" else strategy
        self._set_current(domain, current,
                          list(params) if current else [])
        # 加载器域的一次成功收尾会结束上一轮失败提示（daemon 同语义）
        if domain.kind in ("cpu", "cache", "io") and domain.status:
            domain.status = ""
            self._emit_props(domain.path, IFACE_POLICY, {
                "StatusMessage": GLib.Variant("s", "")})
        self._log("APPLY %s <- %s %s"
                  % (domain.path.rsplit("/", 1)[-1], strategy, params))

    def _set_current(self, domain, current, params):
        """生效点：先记 last，再按 daemon 顺序发 StrategyChanged →
        PropertiesChanged(CurrentStrategy) → PropertiesChanged(CurrentParams)；
        两条属性变更各自只带一个属性，与 daemon 的单属性发射形状一致。"""
        domain.current = current
        domain.params = list(params) if params else []
        if current:
            domain.last = current
            domain.last_params = list(params) if params else []
        self.conn.emit_signal(
            None, domain.path, IFACE_POLICY, "StrategyChanged",
            GLib.Variant("(sas)", (domain.current, domain.params)))
        self._emit_props(domain.path, IFACE_POLICY, {
            "CurrentStrategy": GLib.Variant("s", domain.current)})
        self._emit_props(domain.path, IFACE_POLICY, {
            "CurrentParams": GLib.Variant("as", domain.params)})

    def _sync_devices(self):
        """按全局 iox 事实重算每台设备的有效名/StatusMessage 并去重发信号。"""
        for path in self._dev_order:
            domain = self.domains.get(path)
            if domain is None or not domain.available:
                continue
            effective = domain.effective()
            if effective != domain.current:
                self._set_current(domain, effective, None)
            status = domain.status_now()
            if domain.emitted_status != status:
                domain.emitted_status = status
                self._emit_props(path, IFACE_POLICY, {
                    "StatusMessage": GLib.Variant("s", status)})

    def _stop(self, domain):
        if not domain.available:
            raise MockError("NotAvailable", "not available: %s"
                            % (domain.status or domain.description))
        if domain.kind == "device":
            # 设备 Stop = 恢复该设备 DefaultStrategy
            if not domain.default:
                raise MockError("NoDefault",
                                "no default strategy configured for device %s"
                                % domain.path.rsplit("/", 1)[-1])
            self._apply(domain, domain.default, [])
            return
        # sim 语义：空闲时 Stop 同样成功，CurrentStrategy 规约 ""，信号照发
        self._set_current(domain, "", [])
        # 加载器域的一次成功收尾会结束上一轮失败提示（daemon 同语义）
        if domain.status:
            domain.status = ""
            self._emit_props(domain.path, IFACE_POLICY, {
                "StatusMessage": GLib.Variant("s", "")})
        self._sync_devices()
        self._log("STOP  %s" % domain.path.rsplit("/", 1)[-1])

    def _restart(self, domain):
        if not domain.available:
            raise MockError("NotAvailable", "not available: %s"
                            % (domain.status or domain.description))
        if domain.current:
            self._apply(domain, domain.current, list(domain.params))
        elif domain.last:
            self._apply(domain, domain.last, list(domain.last_params))
        else:
            raise MockError("NotRunning", "no strategy to restart")

    def _restore_default(self, domain):
        if not domain.available:
            raise MockError("NotAvailable", "not available: %s"
                            % (domain.status or domain.description))
        if not domain.default:
            raise MockError("NoDefault", "no default strategy configured")
        self._apply(domain, domain.default, [])

    # ------------------------------------------------------------------
    # Mock1 注入接口
    # ------------------------------------------------------------------
    def _mock_method(self, conn, sender, path, iface, method, params,
                     invocation):
        try:
            if method == "PokeEvent":
                type_, arg = params.unpack()
                self._poke(type_.strip(), (arg or "").strip())
                invocation.return_value(None)
            elif method == "DumpState":
                invocation.return_value(
                    GLib.Variant("(s)", (self.dump_state(),)))
            else:
                invocation.return_dbus_error(
                    "org.freedesktop.DBus.Error.UnknownMethod",
                    "no such method %s" % method)
        except MockError as err:
            self._log("ERR  poke -> %s: %s" % (err.name, err.message))
            invocation.return_dbus_error(err.name, err.message)

    def _resolve_path(self, path):
        domain = self.domains.get(path)
        if domain is None:
            raise MockError("Failed", "no such object '%s'" % path)
        return domain

    def _poke(self, type_, arg):
        if type_ == "hotplug-add":
            # 与 daemon 的 pm_dev_name_valid 同一合法集合：[A-Za-z0-9_]{1,63}
            #（带 '-' 的名字连对象路径都不合法，必须拒绝）
            if not arg or not re.fullmatch(r"[A-Za-z0-9_]{1,63}", arg):
                raise MockError("Failed", "invalid device name: %s" % arg)
            path = IO_DEV_PREFIX + arg
            if path in self.domains:
                raise MockError("Failed", "device already exists: %s" % arg)
            domain = SimDomain(path, "device",
                               "simulated block device (hotplug)",
                               DEV_STRATEGIES, default="mq-deadline",
                               current="none", raw="none")
            domain.app = self
            self.domains[path] = domain
            self._dev_order.append(path)
            self._register_device(path)
            self._set_devices()
            self._log("HOTPLUG add %s" % arg)
        elif type_ == "hotplug-remove":
            path = IO_DEV_PREFIX + arg
            if path not in self.domains:
                raise MockError("Failed", "no such device: %s" % arg)
            del self.domains[path]
            self._dev_order.remove(path)
            self.conn.unregister_object(self._device_regs.pop(path))
            self._set_devices()
            self._log("HOTPLUG remove %s" % arg)
        elif type_ == "fail-next":
            self._fail_next = ((arg or "*"),
                               "simulated confirmation failure (%s)" % arg)
            self._log("INJECT fail-next=%s (cpu)" % self._fail_next[0])
        elif type_ in ("fail-switch", "fail-switch-lost"):
            try:
                path, strategy = arg.split(" ", 1)
            except ValueError:
                raise MockError("Failed",
                                "usage: %s <object-path> <strategy|*>" % type_)
            self._resolve_path(path)
            self._fail_switch = (path, strategy or "*",
                                 type_ == "fail-switch-lost")
            self._log("INJECT %s=%s on %s" % (type_, strategy, path))
        elif type_ == "deny-next":
            try:
                path, message = arg.split(" ", 1)
            except ValueError:
                raise MockError("Failed",
                                "usage: deny-next <object-path> <message>")
            self._resolve_path(path)
            self._injections[path] = ("deny", ERROR_NS + "NotAuthorized",
                                      message)
            self._log("INJECT deny-next %s (%s)" % (path, message))
        elif type_ == "busy-next":
            self._resolve_path(arg)
            self._injections[arg] = ("busy", ERROR_NS + "Failed",
                                     IN_PROGRESS_MESSAGE)
            self._log("INJECT busy-next %s" % arg)
        elif type_ == "delay-next":
            try:
                path, ms = arg.rsplit(" ", 1)
                delay_ms = int(ms)
            except ValueError:
                raise MockError("Failed",
                                "usage: delay-next <object-path> <milliseconds>")
            self._resolve_path(path)
            self._injections[path] = ("delay", delay_ms)
            self._log("INJECT delay-next %s %sms" % (path, delay_ms))
        elif type_ == "default":
            try:
                path, value = arg.split(" ", 1)
            except ValueError:
                raise MockError("Failed",
                                "usage: default <object-path> <strategy|->")
            domain = self._resolve_path(path)
            domain.default = "" if value in ("-", "") else value
            self._emit_props(path, IFACE_POLICY, {
                "DefaultStrategy": GLib.Variant("s", domain.default)})
            self._log("INJECT default %s <- '%s'" % (path, domain.default))
        elif type_ == "defaults-clear-devices":
            for path in self._dev_order:
                domain = self.domains.get(path)
                if domain is None:
                    continue
                domain.default = ""
                self._emit_props(path, IFACE_POLICY, {
                    "DefaultStrategy": GLib.Variant("s", "")})
            self._log("INJECT defaults-clear-devices")
        elif type_ == "availability":
            parts = arg.split()
            if len(parts) != 2 or parts[0] not in ("cpu", "cache", "io") \
                    or parts[1] not in ("on", "off"):
                raise MockError("Failed",
                                "usage: availability <cpu|cache|io> <on|off>")
            domain = {"cpu": self.domains[CPU_PATH],
                      "cache": self.domains[CACHE_PATH],
                      "io": self.domains[IO_PATH]}[parts[0]]
            domain.available = (parts[1] == "on")
            domain.status = "" if domain.available \
                else SIMULATED_UNAVAILABLE_MESSAGE
            # Available 与 StatusMessage 各发一条独立的 PropertiesChanged
            self._emit_props(domain.path, IFACE_POLICY, {
                "Available": GLib.Variant("b", domain.available)})
            self._emit_props(domain.path, IFACE_POLICY, {
                "StatusMessage": GLib.Variant("s", domain.status)})
            self._log("INJECT availability %s" % arg)
        else:
            raise MockError("Failed", "unknown poke type '%s' (%s)" % (
                type_, "hotplug-add|hotplug-remove|fail-next|fail-switch|"
                       "fail-switch-lost|deny-next|busy-next|delay-next|"
                       "default|defaults-clear-devices|availability"))

    def dump_state(self):
        data = {"_devices": list(self._dev_order)}
        for path, domain in self.domains.items():
            data[path] = domain.props()
        return json.dumps(data, indent=1, sort_keys=True)

    # ------------------------------------------------------------------
    # 信号发送
    # ------------------------------------------------------------------
    def _emit_props(self, path, iface, props):
        self.conn.emit_signal(None, path, "org.freedesktop.DBus.Properties",
                              "PropertiesChanged",
                              GLib.Variant("(sa{sv}as)", (iface, props, [])))

    def _emit_failed(self, domain, strategy, reason):
        self.conn.emit_signal(None, domain.path, IFACE_POLICY, "StrategyFailed",
                              GLib.Variant("(ss)", (strategy, reason)))

    def _set_devices(self):
        self._emit_props(IO_PATH, IFACE_IO,
                         {"Devices": GLib.Variant("ao", list(self._dev_order))})
        self.conn.emit_signal(None, IO_PATH, IFACE_IO, "DevicesChanged",
                              GLib.Variant("()", ()))

    @staticmethod
    def _log(msg):
        print("mock-schedmgrd: %s" % msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# 总线占有与主循环
# ---------------------------------------------------------------------------
_DAEMON = None  # 防 GC


def _owner_flags():
    return Gio.BusNameOwnerFlags.NONE


def main():
    address = os.environ.get("KLEINIA_SCHEDMGR_ADDRESS", "").strip()
    if address:
        # 直连指定地址的总线（GUI 的 mock 模式经同一钩子接入）
        try:
            conn = Gio.DBusConnection.new_for_address_sync(
                address,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                None, None)
        except GLib.Error as err:
            print("mock-schedmgrd: cannot connect to %s: %s"
                  % (address, err.message), file=sys.stderr, flush=True)
            return 1
        owner_id = Gio.bus_own_name_on_connection(
            conn, BUS_NAME, _owner_flags(), _on_bus_acquired, _on_name_lost)
    else:
        owner_id = Gio.bus_own_name(
            Gio.BusType.SESSION, BUS_NAME, _owner_flags(),
            _on_bus_acquired, _on_name_acquired, _on_name_lost)
    loop = GLib.MainLoop()
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, os_signal.SIGTERM,
                         lambda *_: loop.quit())
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, os_signal.SIGINT,
                         lambda *_: loop.quit())
    try:
        loop.run()
    finally:
        Gio.bus_unown_name(owner_id)
    return 0


def _on_bus_acquired(conn, name):
    global _DAEMON
    _DAEMON = MockDaemon(conn)
    print("mock-schedmgrd: objects registered", file=sys.stderr, flush=True)


def _on_name_acquired(conn, name):
    print("mock-schedmgrd: ready on the bus as %s (backend=sim)" % name,
          file=sys.stderr, flush=True)


def _on_name_lost(conn, name):
    print("mock-schedmgrd: lost/failed to acquire %s — another instance "
          "running?" % name, file=sys.stderr, flush=True)
    raise SystemExit(1)


if __name__ == "__main__":
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        sys.exit(0)
    sys.exit(main())
