#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""schedmgr_client.py — io.kleinia.SchedMgr 的 DBus 客户端封装。

行为约定：
  * 用 Gio.DBusProxy 连接各对象——代理构造时 GDBus 自动执行 GetAll
    加载缓存属性，并自动订阅 org.freedesktop.DBus.Properties.PropertiesChanged；
  * 通过 g-signal 订阅 StrategyChanged / StrategyFailed / DevicesChanged；
  * **禁止轮询**：所有 UI 刷新均由 GObject 信号驱动（本文件对外发信号，
    界面层订阅后读取不可变状态对象）；
  * 方法调用全部异步（proxy.call），错误经 friendly_dbus_error 转成
    人读文案后以 "action-error" 信号抛给界面（未授权 / 操作在途 / 超时
    有专门文案）。状态变更类调用的超时是 330 s：daemon 在应答前可能
    等待 polkit 授权最长 300 s，客户端超时必须晚于它，否则会在授权
    对话框还没关闭时误报失败。

翻译：daemon 返回的所有人类可读字符串都是英文 msgid，归属
kleinia-schedmgrd gettext 域，本文件用 i18n.daemon_() 翻译后才能装进
DomainState / DeviceState / Strategy；客户端自身的错误文案走应用域 _()。

总线选择：默认 system；`--session` / KLEINIA_SCHEDMGR_BUS=session 时用会话
总线；KLEINIA_SCHEDMGR_ADDRESS 直连测试用的私有总线地址。
"""

import os
import sys
from typing import NamedTuple

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("GObject", "2.0")
from gi.repository import Gio, GLib, GObject  # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
from i18n import _, daemon_  # noqa: E402

# ---------------------------------------------------------------------------
# 常量（DBus 命名与接口）
# ---------------------------------------------------------------------------
BUS_NAME = "io.kleinia.SchedMgr"
ROOT_PATH = "/io/kleinia/SchedMgr"
IFACE_POLICY = "io.kleinia.Sched1"
IFACE_MANAGER = "io.kleinia.Manager1"
IFACE_IO = "io.kleinia.Io1"
IFACE_BLOCK = "io.kleinia.BlockDevice1"

CPU_PATH = ROOT_PATH + "/Cpu"
CACHE_PATH = ROOT_PATH + "/Cache"
IO_PATH = ROOT_PATH + "/Io"

CONNECTION_CONNECTING = "connecting"
CONNECTION_CONNECTED = "connected"
CONNECTION_RECONNECTING = "reconnecting"
CONNECTION_DISCONNECTED = "disconnected"

# 总线名消失后等待它回来的宽限期；超时转 disconnected，但数据保留
RECONNECT_GRACE_MS = 8000

# 状态变更类方法（ApplyStrategy / ApplyStrategyWithParams / StopStrategy /
# RestartStrategy / RestoreDefault / UseAuto）的超时。daemon 应答前可能等待
# polkit 授权最长 300 s，客户端超时必须晚于它（330 s），否则授权对话框还没
# 关闭就会误报超时失败。读取类（ListStrategies、ListDomains、属性）保持
# GDBus 默认超时。
TIMEOUT_MUTATING_MS = 330000
_MUTATING_METHODS = ("ApplyStrategy", "ApplyStrategyWithParams",
                     "StopStrategy", "RestartStrategy", "RestoreDefault",
                     "UseAuto")

# io.kleinia.Sched1.* 与 DBus 错误的友好文案（英文源串 + gettext；
# zh_CN 译本在 locale/ 下——这些是 UI 横幅/Toast 文案，属 i18n 范围）
FRIENDLY_ERRORS = {
    "io.kleinia.Sched1.NoSuchStrategy":
        _("No such strategy on this domain."),
    "io.kleinia.Sched1.NotSupported":
        _("This operation is not supported on this domain "
          "(parameters only apply to the CPU scheduler)."),
    "io.kleinia.Sched1.NotRunning":
        _("No strategy is currently running."),
    "io.kleinia.Sched1.NoDefault":
        _("No default strategy is configured."),
    "io.kleinia.Sched1.NotAvailable":
        _("This feature is not available on this system."),
    "io.kleinia.Sched1.Failed":
        _("The policy manager daemon reported a failure."),
    # daemon 侧 polkit 拒绝/取消/权威不可用统一返回该错误名，
    # 消息正文说明具体原因（用户取消 / 未被授权 / 权威不可用: <原因>）
    "io.kleinia.Sched1.NotAuthorized":
        _("This action was not authorized."),
    "org.freedesktop.DBus.Error.UnknownMethod":
        _("No such method on the daemon — client/server version mismatch?"),
}

# daemon 在同一对象上已有授权或策略操作在途时返回 Failed，消息固定为该串
_IN_PROGRESS_TEXT = "another strategy operation is in progress"


def dbus_error_name(err):
    """GDBus 错误的 D-Bus 错误名；GLib/GIO 自身的错误（超时、断连等）返回 None。

    GDBus 把错误名拼在消息正文前面（``GDBus.Error:<name>: <detail>``），
    所以错误名只能从正文里取。
    """
    msg = getattr(err, "message", None) or str(err)
    if not msg.startswith("GDBus.Error:"):
        return None
    rest = msg[len("GDBus.Error:"):].strip()
    name = rest.split(":", 1)[0].strip()
    return name or None


def friendly_dbus_error(err):
    """把 GLib.Error(GDBus) 转成人读文案（未授权 / 操作在途 / 超时给准确提示）。

    错误识别分两类：GLib/GIO 自身产生的错误（超时、连接断开等）按错误域
    与错误码判断——它们的消息正文会被 glib20 等系统翻译目录本地化（如
    TIMED_OUT 的英文正文 "Timeout was reached" 在 zh_CN 下译作“已到超时
    限制”），按正文匹配在非英文系统上永远命中不了；daemon 返回的 D-Bus
    错误按错误名与正文判断——daemon 的错误消息正文约定不翻译、恒为英文，
    正文即稳定标识。
    """
    msg = getattr(err, "message", None) or str(err)
    if err.matches(Gio.io_error_quark(), int(Gio.IOErrorEnum.TIMED_OUT)):
        # 本地超时先于 daemon 应答：操作可能仍在后台完成（如 polkit 延迟后放行）
        return _("The operation timed out — the daemon may still complete "
                 "it in the background.")
    name = dbus_error_name(err)
    detail = msg
    if name is not None:
        rest = msg[len("GDBus.Error:"):].strip()
        detail = rest.split(":", 1)[1].strip() if ":" in rest else ""
    if name == "io.kleinia.Sched1.Failed" and _IN_PROGRESS_TEXT in detail:
        return _("Another strategy operation is in progress — wait for it "
                 "to finish and try again.")
    if name in FRIENDLY_ERRORS:
        base = FRIENDLY_ERRORS[name]
        # Failed / NotAuthorized 保留 daemon 给出的具体原因
        if name in ("io.kleinia.Sched1.Failed",
                    "io.kleinia.Sched1.NotAuthorized") and detail:
            return "%s (%s)" % (base, detail)
        return base
    return detail or msg


def _daemon_text(value):
    """翻译 daemon 给出的 msgid；空串保持空串。

    gettext("") 会返回目录头而不是空串，因此空串必须先挡掉（daemon 用
    空串表示“没有提供”）。
    """
    return daemon_(value) if value else ""


class Strategy(NamedTuple):
    """ListStrategies 的一行；后四个字段为空串表示目录里没有该策略。"""

    id: str
    name: str
    description: str
    suited_for: str
    group: str


class DomainState(NamedTuple):
    path: str
    kind: str
    title: str
    current: str
    params: tuple
    default: str
    description: str
    available: bool
    status_message: str
    previous: str
    last_changed_at: int
    strategies: tuple
    groups: tuple
    loading: bool
    # "auto" while the scene mapping drives this domain, "manual" once an
    # explicit switch pinned it or while [Auto] Enable is off (the daemon
    # reports "manual" in every one of those cases)
    mode: str


class DeviceState(NamedTuple):
    path: str
    name: str
    model: str
    size_bytes: int
    current: str
    params: tuple
    default: str
    description: str
    available: bool
    status_message: str
    previous: str
    last_changed_at: int
    strategies: tuple
    groups: tuple
    loading: bool


class SchedMgrClient(GObject.Object):
    """策略管理器 DBus 客户端（缓存属性 + 信号驱动，无轮询）。

    对外信号：
      ready()                        Manager 代理、ListDomains、每个域与设备
                                     的 ListStrategies 与 ListStrategyGroups
                                     全部到位（每代一次）
      vanished()                     总线名消失（daemon 掉线）
      connection-changed(str)        connecting/connected/reconnecting/
                                     disconnected 状态变化
      domains-changed()              域清单变化（新增/移除域，或整体重建）
      domain-changed(str path)       某域属性或策略表变化
      device-changed(str path)       某设备属性或策略表变化
      devices-changed()              设备清单增删
      strategy-failed(str path, str strategy, str reason)
                                     Sched1.StrategyFailed 透传（reason 已翻译）
      auto-changed()                 Manager1.AutoEnabled 或 Manager1.Scene 变化
                                     （每个域的模式文案都由此决定，界面整体重绘）
      action-error(str context, str message)   方法调用失败（message 可直显）
      action-done(str context)                 方法调用成功

    状态对象（DomainState / DeviceState / Strategy）不可变；每次属性变化
    重建并发出对应信号。``groups`` 是已翻译的 ``(分组名, 分组说明)``，顺序与
    守护进程一致（首见顺序），在 ``ready`` 之前与策略表一起拉取。
    reconnecting / disconnected 期间保留最后一次快照（界面灰显），只有
    reconnect() 清空重建。
    """

    __gsignals__ = {
        "ready": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "vanished": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "connection-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "domains-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "domain-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "device-changed": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "devices-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "strategy-failed": (GObject.SignalFlags.RUN_FIRST, None,
                            (str, str, str)),
        "auto-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "action-error": (GObject.SignalFlags.RUN_FIRST, None, (str, str)),
        "action-done": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
    }

    connection = GObject.Property(type=str, default=CONNECTION_CONNECTING)
    ever_connected = GObject.Property(type=bool, default=False)

    def __init__(self, bus_type=Gio.BusType.SYSTEM):
        GObject.Object.__init__(self)
        self._bus_type = bus_type
        self._conn = None
        self._watch_id = 0
        self._proxies = {}          # (path, iface) -> Gio.DBusProxy

        self._domain_order = []     # ListDomains 顺序中的对象路径
        self._domain_meta = {}      # path -> (kind, title_msgid)
        self._domain_state = {}     # path -> DomainState
        self._strategies = {}       # path -> tuple[Strategy, ...]
        self._groups = {}           # path -> tuple[(group, description), ...]
        self._loading = set()       # 策略表在途的对象路径
        self._groups_loading = set()  # 分组说明在途的对象路径

        self._devices_by_io = {}     # io 域路径 -> [device path, ...]
        self._device_order = []      # 全部设备，按域顺序再按设备名
        self._device_state = {}      # path -> DeviceState

        self._pending = {}           # path -> 在途操作的目标策略 id/动作
        self._pending_context = {}   # path -> action-done/error 的 context

        self._ready = False
        self._domains_listed = False
        self._io_ready = set()       # 已读到 Devices 的 io 域路径
        self._generation = 0
        self._started_generation = -1
        self._reconnect_timer = 0
        self._pending_reconnect = False
        self._seen_name = False

        # 测试钩子：KLEINIA_SCHEDMGR_ADDRESS=<dbus address> 直连指定地址的
        # 总线（用于在私有测试总线上联调而不干扰 GTK 的 portal/会话总线）
        address = os.environ.get("KLEINIA_SCHEDMGR_ADDRESS", "").strip()
        if address:
            self._conn = Gio.DBusConnection.new_for_address_sync(
                address,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                None, None)
            self._watch_on_connection()
        else:
            Gio.bus_get(bus_type, None, self._bus_ready)

    # ------------------------------------------------------------------
    # 名称监听与代理生命周期
    # ------------------------------------------------------------------
    def _bus_ready(self, source, result, user_data=None):
        try:
            conn = Gio.bus_get_finish(result)
        except GLib.Error as err:
            message = _("Failed to connect to the %s bus: %s") \
                % ("session" if self._bus_type == Gio.BusType.SESSION
                   else "system", err.message)
            self._warn(message)
            self.emit("action-error", "connect", message)
            return
        self._conn = conn
        self._watch_on_connection()
        if self._pending_reconnect:
            self._pending_reconnect = False
            self._begin()

    def _watch_on_connection(self):
        if self._watch_id:
            Gio.bus_unwatch_name(self._watch_id)
            self._watch_id = 0
        self._watch_id = Gio.bus_watch_name_on_connection(
            self._conn, BUS_NAME, Gio.BusNameWatcherFlags.NONE,
            self._on_name_appeared, self._on_name_vanished)

    @staticmethod
    def _warn(message):
        print("schedmgr_client: %s" % message, file=sys.stderr, flush=True)

    def _on_name_appeared(self, conn, name, owner):
        self._conn = conn
        self._seen_name = True
        self._cancel_reconnect_timer()
        if self._started_generation == self._generation:
            return
        self._begin()

    def _on_name_vanished(self, conn, name):
        if not self._seen_name:
            # 名称从未出现过：保持 connecting，等它在启动服务后出现
            return
        self._generation += 1
        self._started_generation = -1
        self._ready = False
        self._domains_listed = False
        self._io_ready.clear()
        self._proxies.clear()
        self._loading.clear()
        self._groups_loading.clear()
        # 旧快照保留：界面据此灰显，而不是突然变成空列表
        self._abort_pending(_("The policy manager service is not connected."))
        self.emit("vanished")
        if not self.ever_connected:
            self._set_connection(CONNECTION_DISCONNECTED)
            return
        self._set_connection(CONNECTION_RECONNECTING)
        self._reconnect_timer = GLib.timeout_add(
            RECONNECT_GRACE_MS, self._reconnect_timed_out)

    def _reconnect_timed_out(self):
        self._reconnect_timer = 0
        if not self._ready and self.connection == CONNECTION_RECONNECTING:
            self._set_connection(CONNECTION_DISCONNECTED)
        return GLib.SOURCE_REMOVE

    def _cancel_reconnect_timer(self):
        if self._reconnect_timer:
            GLib.source_remove(self._reconnect_timer)
            self._reconnect_timer = 0

    def _begin(self):
        """建立新一代代理（名称出现或 reconnect() 主动触发）。

        名称出现时保留旧快照，直到新的 ListDomains 返回；reconnect()
        会先清空快照再调用本函数。
        """
        self._generation += 1
        self._started_generation = self._generation
        self._ready = False
        self._domains_listed = False
        self._io_ready.clear()
        self._proxies.clear()
        self._loading.clear()
        self._groups_loading.clear()
        self._new_proxy(ROOT_PATH, IFACE_MANAGER)

    def _new_proxy(self, path, iface):
        Gio.DBusProxy.new(
            self._conn, Gio.DBusProxyFlags.NONE, None,
            BUS_NAME, path, iface, None,
            self._proxy_created, (path, iface, self._generation))

    def _proxy_created(self, source, result, user_data):
        path, iface, generation = user_data
        if generation != self._generation:
            return
        try:
            proxy = Gio.DBusProxy.new_finish(result)
        except GLib.Error as err:
            message = _("Failed to create proxy for %s (%s): %s") \
                % (path, iface, err.message)
            self._warn(message)
            self.emit("action-error", "connect", message)
            return
        proxy.connect("g-properties-changed", self._on_props_changed,
                      path, iface)
        proxy.connect("g-signal", self._on_g_signal, path, iface)
        self._proxies[(path, iface)] = proxy
        if iface == IFACE_MANAGER:
            self._list_domains(proxy)
        elif iface == IFACE_POLICY:
            # 策略表不是属性，只能在对象就绪时一次性调用 ListStrategies；
            # 先置 loading，让界面在应答前显示“加载中”而不是空清单
            self._loading.add(path)
            if path in self._domain_meta:
                self._rebuild_domain(path)
                self.emit("domain-changed", path)
            else:
                self._rebuild_device(path)
                self.emit("device-changed", path)
            self._fetch_strategies(path)
            self._fetch_groups(path)
        elif iface == IFACE_BLOCK:
            self._rebuild_device(path)
            self.emit("device-changed", path)
        elif iface == IFACE_IO:
            self._sync_devices_from_proxy(proxy, path)
        self._maybe_ready()

    # ------------------------------------------------------------------
    # Manager1：域清单
    # ------------------------------------------------------------------
    def _list_domains(self, proxy):
        proxy.call("ListDomains", None, Gio.DBusCallFlags.NONE, -1, None,
                   self._list_domains_done, self._generation)

    def _list_domains_done(self, source, result, generation):
        if generation != self._generation:
            return
        try:
            value = source.call_finish(result)
        except GLib.Error as err:
            message = _("Failed to list the scheduler domains: %s") \
                % friendly_dbus_error(err)
            self._warn(message)
            self.emit("action-error", "list-domains", message)
            return
        rows = value.unpack()
        if len(rows) != 1 or not isinstance(rows[0], (list, tuple)):
            self._invalid_domains()
            return
        order = []
        meta = {}
        for row in rows[0]:
            if not isinstance(row, (list, tuple)) or len(row) != 3 \
                    or not all(isinstance(field, str) for field in row):
                self._invalid_domains()
                return
            path, kind, title = (str(field) for field in row)
            if path in meta:
                self._invalid_domains()
                return
            order.append(path)
            meta[path] = (kind, title)
        self._apply_domains(order, meta)

    def _invalid_domains(self):
        message = _("The policy manager returned an invalid domain list.")
        self._warn(message)
        self.emit("action-error", "list-domains", message)

    def _apply_domains(self, order, meta):
        old_paths = set(self._domain_order)
        new_paths = set(order)
        for gone in old_paths - new_paths:
            self._drop_domain(gone)
        self._domain_order = order
        self._domain_meta = meta
        self._refresh_device_order()
        self._prune_devices()
        for path in order:
            kind, _title = meta[path]
            if (path, IFACE_POLICY) not in self._proxies:
                self._new_proxy(path, IFACE_POLICY)
            if kind == "io" and (path, IFACE_IO) not in self._proxies:
                self._new_proxy(path, IFACE_IO)
            self._rebuild_domain(path)
        self._domains_listed = True
        self.emit("domains-changed")
        self._maybe_ready()

    def _drop_domain(self, path):
        self._proxies.pop((path, IFACE_POLICY), None)
        self._proxies.pop((path, IFACE_IO), None)
        self._domain_state.pop(path, None)
        self._domain_meta.pop(path, None)
        self._strategies.pop(path, None)
        self._groups.pop(path, None)
        self._loading.discard(path)
        self._groups_loading.discard(path)
        self._io_ready.discard(path)
        for device in self._devices_by_io.pop(path, []):
            self._drop_device(device)

    def _maybe_ready(self):
        if self._ready or not self._domains_listed:
            return
        for path in self._domain_order:
            if (path, IFACE_POLICY) not in self._proxies:
                return
            if path in self._loading or path in self._groups_loading:
                return
            kind = self._domain_meta.get(path, ("", ""))[0]
            if kind == "io":
                if (path, IFACE_IO) not in self._proxies:
                    return
                if path not in self._io_ready:
                    return
        for path in self._device_order:
            if (path, IFACE_POLICY) not in self._proxies:
                return
            if (path, IFACE_BLOCK) not in self._proxies:
                return
            if path in self._loading or path in self._groups_loading:
                return
        self._ready = True
        self.ever_connected = True
        self._set_connection(CONNECTION_CONNECTED)
        self.emit("ready")

    # ------------------------------------------------------------------
    # 设备发现
    # ------------------------------------------------------------------
    def _sync_devices_from_proxy(self, proxy, io_path):
        cached = proxy.get_cached_property("Devices")
        if cached is not None:
            self._sync_devices(io_path, cached.unpack())
            return
        proxy.call(
            "org.freedesktop.DBus.Properties.Get",
            GLib.Variant("(ss)", (IFACE_IO, "Devices")),
            Gio.DBusCallFlags.NONE, -1, None,
            self._get_devices_done, (io_path, self._generation))

    def _get_devices_done(self, source, result, user_data):
        io_path, generation = user_data
        if generation != self._generation:
            return
        try:
            value = source.call_finish(result)
        except GLib.Error as err:
            message = _("Failed to read the block device list: %s") \
                % friendly_dbus_error(err)
            self._warn(message)
            self.emit("action-error", "list-devices", message)
            return
        # Properties.Get 的应答是 (v)：unpack 会透明拆包内层 Variant，取首
        # 元素即得到设备对象路径的 Python 列表，与属性缓存路径产出的列表同型
        unpacked = value.unpack()
        if len(unpacked) != 1 or not isinstance(unpacked[0], (list, tuple)):
            message = _("The policy manager returned an invalid device list.")
            self._warn(message)
            self.emit("action-error", "list-devices", message)
            return
        self._sync_devices(io_path, unpacked[0])

    def _sync_devices(self, io_path, paths):
        new_paths = [str(path) for path in paths]
        old_paths = self._devices_by_io.get(io_path, [])
        old_set = set(old_paths)
        new_set = set(new_paths)
        self._devices_by_io[io_path] = new_paths
        for gone in old_set - new_set:
            self._drop_device(gone)
        # 按新清单补齐代理：重连后快照里的设备集合可能没变，但代理已被
        # _begin() 清空，不能只处理新增的设备
        for device in new_paths:
            if (device, IFACE_POLICY) not in self._proxies:
                self._new_proxy(device, IFACE_POLICY)
            if (device, IFACE_BLOCK) not in self._proxies:
                self._new_proxy(device, IFACE_BLOCK)
        self._refresh_device_order()
        self._io_ready.add(io_path)
        self.emit("devices-changed")
        self._maybe_ready()

    def _refresh_device_order(self):
        order = []
        seen = set()
        for path in self._domain_order:
            if self._domain_meta.get(path, ("", ""))[0] != "io":
                continue
            for device in self._devices_by_io.get(path, []):
                if device not in seen:
                    seen.add(device)
                    order.append(device)
        self._device_order = order

    def _prune_devices(self):
        keep = set(self._device_order)
        for path in set(self._device_state) - keep:
            self._drop_device(path)

    def _drop_device(self, path):
        self._proxies.pop((path, IFACE_POLICY), None)
        self._proxies.pop((path, IFACE_BLOCK), None)
        self._device_state.pop(path, None)
        self._strategies.pop(path, None)
        self._groups.pop(path, None)
        self._loading.discard(path)
        self._groups_loading.discard(path)

    # ------------------------------------------------------------------
    # 策略表与状态快照
    # ------------------------------------------------------------------
    def _fetch_strategies(self, path):
        proxy = self._proxies.get((path, IFACE_POLICY))
        if proxy is None:
            return
        self._loading.add(path)
        proxy.call("ListStrategies", None, Gio.DBusCallFlags.NONE, -1, None,
                   self._strategies_done, (path, self._generation))

    def _strategies_done(self, source, result, user_data):
        path, generation = user_data
        if generation != self._generation:
            return
        self._loading.discard(path)
        try:
            value = source.call_finish(result)
        except GLib.Error as err:
            message = _("Failed to list the strategies of %s: %s") \
                % (path, friendly_dbus_error(err))
            self._warn(message)
            self.emit("action-error", "list-strategies", message)
            self._notify_state_changed(path)
            self._maybe_ready()
            return
        rows = value.unpack()
        if len(rows) != 1 or not isinstance(rows[0], (list, tuple)):
            self._invalid_strategies(path)
            return
        entries = []
        for row in rows[0]:
            if not isinstance(row, (list, tuple)) or len(row) != 5 \
                    or not all(isinstance(field, str) for field in row):
                self._invalid_strategies(path)
                return
            ident, name, description, suited_for, group = \
                (str(field) for field in row)
            entries.append(Strategy(ident, _daemon_text(name),
                                    _daemon_text(description),
                                    _daemon_text(suited_for),
                                    _daemon_text(group)))
        self._strategies[path] = tuple(entries)
        self._notify_state_changed(path)
        self._maybe_ready()

    def _invalid_strategies(self, path):
        message = _("The policy manager returned an invalid strategy list.")
        self._warn(message)
        self.emit("action-error", "list-strategies", message)
        self._strategies[path] = ()
        self._notify_state_changed(path)
        self._maybe_ready()

    def _fetch_groups(self, path):
        proxy = self._proxies.get((path, IFACE_POLICY))
        if proxy is None:
            return
        self._groups_loading.add(path)
        proxy.call("ListStrategyGroups", None, Gio.DBusCallFlags.NONE, -1,
                   None, self._groups_done, (path, self._generation))

    def _groups_done(self, source, result, user_data):
        path, generation = user_data
        if generation != self._generation:
            return
        self._groups_loading.discard(path)
        try:
            value = source.call_finish(result)
        except GLib.Error as err:
            message = _("Failed to list the strategy groups of %s: %s") \
                % (path, friendly_dbus_error(err))
            self._warn(message)
            self.emit("action-error", "list-strategy-groups", message)
            self._groups[path] = ()
            self._notify_state_changed(path)
            self._maybe_ready()
            return
        rows = value.unpack()
        if len(rows) != 1 or not isinstance(rows[0], (list, tuple)):
            self._invalid_groups(path)
            return
        entries = []
        for row in rows[0]:
            if not isinstance(row, (list, tuple)) or len(row) != 2 \
                    or not all(isinstance(field, str) for field in row):
                self._invalid_groups(path)
                return
            group, description = (str(field) for field in row)
            entries.append((_daemon_text(group), _daemon_text(description)))
        self._groups[path] = tuple(entries)
        self._notify_state_changed(path)
        self._maybe_ready()

    def _invalid_groups(self, path):
        message = _("The policy manager returned an invalid strategy group "
                    "list.")
        self._warn(message)
        self.emit("action-error", "list-strategy-groups", message)
        self._groups[path] = ()
        self._notify_state_changed(path)
        self._maybe_ready()

    def _notify_state_changed(self, path):
        if path in self._domain_meta:
            self._rebuild_domain(path)
            self.emit("domain-changed", path)
        else:
            self._rebuild_device(path)
            self.emit("device-changed", path)

    def _prop(self, path, iface, name, default):
        proxy = self._proxies.get((path, iface))
        if proxy is None:
            return default
        value = proxy.get_cached_property(name)
        return value.unpack() if value is not None else default

    def _policy_props(self, path):
        return {
            "current": str(self._prop(path, IFACE_POLICY,
                                      "CurrentStrategy", "")),
            "params": tuple(str(item) for item in self._prop(
                path, IFACE_POLICY, "CurrentParams", [])),
            "default": str(self._prop(path, IFACE_POLICY,
                                      "DefaultStrategy", "")),
            "description": _daemon_text(str(self._prop(
                path, IFACE_POLICY, "Description", ""))),
            "available": bool(self._prop(path, IFACE_POLICY,
                                         "Available", True)),
            "status_message": _daemon_text(str(self._prop(
                path, IFACE_POLICY, "StatusMessage", ""))),
            "previous": str(self._prop(path, IFACE_POLICY,
                                       "PreviousStrategy", "")),
            "last_changed_at": int(self._prop(path, IFACE_POLICY,
                                              "LastChangedAt", 0)),
            "mode": str(self._prop(path, IFACE_POLICY, "Mode", "manual")),
            "loading": path in self._loading,
        }

    def _rebuild_domain(self, path):
        meta = self._domain_meta.get(path)
        if meta is None or (path, IFACE_POLICY) not in self._proxies:
            return None
        props = self._policy_props(path)
        state = DomainState(
            path=path,
            kind=meta[0],
            title=_daemon_text(meta[1]),
            current=props["current"],
            params=props["params"],
            default=props["default"],
            description=props["description"],
            available=props["available"],
            status_message=props["status_message"],
            previous=props["previous"],
            last_changed_at=props["last_changed_at"],
            strategies=self._strategies.get(path, ()),
            groups=self._groups.get(path, ()),
            loading=props["loading"],
            mode=props["mode"],
        )
        self._domain_state[path] = state
        return state

    def _rebuild_device(self, path):
        if (path, IFACE_POLICY) not in self._proxies:
            return None
        props = self._policy_props(path)
        state = DeviceState(
            path=path,
            name=str(self._prop(path, IFACE_BLOCK, "Name",
                                path.rsplit("/", 1)[-1])),
            model=str(self._prop(path, IFACE_BLOCK, "Model", "")),
            size_bytes=int(self._prop(path, IFACE_BLOCK, "SizeBytes", 0)),
            current=props["current"],
            params=props["params"],
            default=props["default"],
            description=props["description"],
            available=props["available"],
            status_message=props["status_message"],
            previous=props["previous"],
            last_changed_at=props["last_changed_at"],
            strategies=self._strategies.get(path, ()),
            groups=self._groups.get(path, ()),
            loading=props["loading"],
        )
        self._device_state[path] = state
        return state

    # ------------------------------------------------------------------
    # 信号 / 属性回调
    # ------------------------------------------------------------------
    def _on_props_changed(self, proxy, changed, invalidated, path, iface):
        keys = set()
        if changed is not None:
            try:
                keys = set(changed.unpack().keys())
            except (TypeError, ValueError):
                keys = set()
        invalidated = list(invalidated or [])
        if iface == IFACE_MANAGER:
            # AutoEnabled 与 Scene 决定每个域的模式文案（daemon 侧
            # AutoEnabled 只是配置值，随重启改变；Scene 随 wident 的主导
            # 场景变化），两者任一变化都要让界面重画模式行
            if keys & {"AutoEnabled", "Scene"} \
                    or invalidated and set(invalidated) & {"AutoEnabled",
                                                           "Scene"}:
                self.emit("auto-changed")
            return
        if iface == IFACE_IO:
            if "Devices" in keys or "Devices" in invalidated:
                self._sync_devices_from_proxy(proxy, path)
            return
        if iface == IFACE_POLICY:
            if path in self._domain_meta:
                self._rebuild_domain(path)
                self.emit("domain-changed", path)
            else:
                self._rebuild_device(path)
                self.emit("device-changed", path)
        elif iface == IFACE_BLOCK:
            self._rebuild_device(path)
            self.emit("device-changed", path)

    def _on_g_signal(self, proxy, sender, signal, params, path, iface):
        if iface == IFACE_POLICY:
            if signal == "StrategyChanged":
                # 属性缓存已由随后的 PropertiesChanged 同步；这里也重建一次，
                # 覆盖 daemon 先改缓存再发信号的顺序
                if path in self._domain_meta:
                    self._rebuild_domain(path)
                    self.emit("domain-changed", path)
                else:
                    self._rebuild_device(path)
                    self.emit("device-changed", path)
            elif signal == "StrategyFailed":
                strategy, reason = params.unpack()
                self.emit("strategy-failed", path, str(strategy),
                          _daemon_text(str(reason)))
            elif signal == "ModeChanged":
                # daemon 先发 ModeChanged、再发 PropertiesChanged(Mode)；两条
                # 都重建一次，覆盖客户端只收到其中一条的场合
                if path in self._domain_meta:
                    self._rebuild_domain(path)
                    self.emit("domain-changed", path)
                else:
                    self._rebuild_device(path)
                    self.emit("device-changed", path)
        elif iface == IFACE_IO and signal == "DevicesChanged":
            self._sync_devices_from_proxy(proxy, path)

    # ------------------------------------------------------------------
    # 只读状态
    # ------------------------------------------------------------------
    @property
    def domains(self):
        return [self._domain_state[path] for path in self._domain_order
                if path in self._domain_state]

    @property
    def devices(self):
        return [self._device_state[path] for path in self._device_order
                if path in self._device_state]

    @property
    def pending(self):
        return dict(self._pending)

    @property
    def auto_enabled(self):
        """``[Auto] Enable`` 的当前值（Manager1.AutoEnabled，只读配置值）。"""
        return bool(self._prop(ROOT_PATH, IFACE_MANAGER, "AutoEnabled",
                               False))

    @property
    def scene(self):
        """wident 最近报告的主导场景 id；无主导场景或 wident 不在时为空串。"""
        return str(self._prop(ROOT_PATH, IFACE_MANAGER, "Scene", ""))

    def domain(self, path):
        return self._domain_state.get(path)

    def device(self, path):
        return self._device_state.get(path)

    # ------------------------------------------------------------------
    # 连接状态
    # ------------------------------------------------------------------
    def _set_connection(self, state):
        if self.connection != state:
            self.connection = state
            self.emit("connection-changed", state)

    def reconnect(self):
        """丢弃全部代理与快照并重新建立（“启动服务”按钮）。

        主动创建 Manager1 代理会让消息总线激活服务；名称监听也重新挂上，
        以覆盖“从未连上 → 用户启动服务”的路径。
        """
        self._cancel_reconnect_timer()
        self._generation += 1
        self._started_generation = -1
        self._ready = False
        self._domains_listed = False
        self._io_ready.clear()
        self._proxies.clear()
        self._loading.clear()
        self._domain_order = []
        self._domain_meta = {}
        self._domain_state = {}
        self._strategies.clear()
        self._groups.clear()
        self._devices_by_io.clear()
        self._device_order = []
        self._device_state.clear()
        self._pending.clear()
        self._pending_context.clear()
        self._set_connection(CONNECTION_CONNECTING)
        if self._conn is None:
            self._pending_reconnect = True
            Gio.bus_get(self._bus_type, None, self._bus_ready)
            return
        self._watch_on_connection()
        self._begin()

    # ------------------------------------------------------------------
    # 改状态方法（异步；结果走 action-done / action-error 信号）
    # ------------------------------------------------------------------
    def _abort_pending(self, message):
        for path, context in list(self._pending_context.items()):
            self.emit("action-error", context, message)
        self._pending.clear()
        self._pending_context.clear()

    def _begin_mutation(self, path, method, params_v, context, target):
        if path in self._pending:
            self.emit("action-error", context, _(
                "Another strategy operation is in progress — wait for it "
                "to finish and try again."))
            return
        proxy = self._proxies.get((path, IFACE_POLICY))
        if proxy is None:
            # 已就绪时指向不存在对象 = 设备刚被移除；未就绪才是整体未连接
            if self._ready and path.startswith(IO_PATH + "/"):
                message = _("That device is no longer present.")
            else:
                message = _("The policy manager service is not connected.")
            self.emit("action-error", context, message)
            return
        timeout_ms = TIMEOUT_MUTATING_MS if method in _MUTATING_METHODS else -1
        self._pending[path] = target
        self._pending_context[path] = context
        proxy.call(method, params_v, Gio.DBusCallFlags.NONE, timeout_ms, None,
                   self._call_done,
                   (path, target, context, method, self._generation))

    def _call_done(self, source, result, user_data):
        path, target, context, method, generation = user_data
        if generation != self._generation:
            return
        if self._pending.get(path) == target:
            self._pending.pop(path, None)
            self._pending_context.pop(path, None)
        try:
            source.call_finish(result)
        except GLib.Error as err:
            self.emit("action-error", context, self._error_text(method, err))
        else:
            self.emit("action-done", context)

    @staticmethod
    def _error_text(method, err):
        """方法失败的人读文案。

        UseAuto 在 ``[Auto] Enable=false`` 时回 NotSupported，而 NotSupported
        的通用文案讲的是“参数只对 CPU 调度器有意义”，用在这里会指错原因；
        该路径改成直说自动模式已在配置里关闭（界面本来就不提供这个按钮，
        只有配置在运行期被改掉时才走得到）。这句与资源页模式行下的说明是
        同一个 msgid，改一处要同步另一处。
        """
        if method == "UseAuto" \
                and dbus_error_name(err) == "io.kleinia.Sched1.NotSupported":
            return _("Automatic mode is disabled in the configuration "
                     "([Auto] Enable=false).")
        return friendly_dbus_error(err)

    def apply(self, path, strategy_id, params=None):
        """应用策略；params 非 None 且域为 CPU 时用 ApplyStrategyWithParams。"""
        kind = self._domain_meta.get(path, ("", ""))[0]
        context = "apply:%s:%s" % (path, strategy_id)
        if params is not None and kind == "cpu":
            self._begin_mutation(
                path, "ApplyStrategyWithParams",
                GLib.Variant("(sas)", (strategy_id,
                                       [str(item) for item in params])),
                context, strategy_id)
        else:
            self._begin_mutation(path, "ApplyStrategy",
                                 GLib.Variant("(s)", (strategy_id,)),
                                 context, strategy_id)
        return context

    def stop(self, path):
        context = "stop:%s" % path
        self._begin_mutation(path, "StopStrategy", None, context, "stop")
        return context

    def restart(self, path):
        context = "restart:%s" % path
        self._begin_mutation(path, "RestartStrategy", None, context,
                             "restart")
        return context

    def restore_default(self, path):
        context = "restore:%s" % path
        self._begin_mutation(path, "RestoreDefault", None, context,
                             "restore")
        return context

    def use_auto(self, path):
        """把该域切回自动模式（Sched1.UseAuto，守护进程随后立即评估一次）。

        ``[Auto] Enable=false`` 时守护进程回 NotSupported 并说明原因，
        界面据 client.auto_enabled 事先就不提供该操作。
        """
        context = "auto:%s" % path
        self._begin_mutation(path, "UseAuto", None, context, "auto")
        return context
