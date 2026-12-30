#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""uisnap.py — 导出窗口截图与控件几何，供人工检查与定量对比。

用法（在 Xvfb 下运行，窗口不会出现在真实桌面上）::

  cd app && GDK_BACKEND=x11 LANG=zh_CN.UTF-8 \\
      xvfb-run -a -s "-screen 0 1920x1080x24" \\
      python3 -I uisnap.py --out <dir> [--width 1000] [--height 700] \\
      [--theme light|dark|both] [--states overview.default,...|all] \\
      [--pages overview,cpu,cache,io]

``--theme both`` 把浅色与深色分别写入 ``<out>/light`` 与 ``<out>/dark``，
因为文件名不含主题；单主题模式直接写 ``<out>``。

每个 ``<page>.<state>`` 产出一份 ``.png``（窗口内容区，像素 = 宽度×高度）
和一份 ``.json``（控件树、文本、溢出）。流程：

  * 在私有总线上启动 ``mock-schedmgrd.py``（``KLEINIA_SCHEDMGR_ADDRESS``），
    策略目录固定指向源码树的 ``daemon/strategies.ini``；
  * 在进程内构造 ``SchedMgrWindow``（最小 ``Adw.Application``），按状态注入
    ``PokeEvent``：``load`` 在 mock 尚未占名时截取连接中；``down`` 由一个
    临时的空名持有者制造“曾出现又消失、从未就绪”；``fail`` 先 ``fail-next``
    再经 ``window.apply_policy()`` 触发一次切换；``more`` 用 ``add-domain`` /
    ``add-strategies`` 后重连；``unavail`` 用 ``set-available cpu false``；
    ``auto`` / ``manual`` / ``off`` 用 mock 的 ``auto`` / ``scene`` / ``mode``
    注入出三种模式（自动带场景、自动仍开着但三域手动、自动在配置里关闭）；
    ``lost`` 用 ``vanish`` 截取“曾连上后断开”的横幅态：只要要求 ``down``
    就一并导出，便于与从未连上的画面区分；
  * 导航到目标页后等布局稳定（连续两帧 ``compute_bounds`` 一致且 300 ms
    内无变化，上限 5 s；超时仍导出并在 JSON 记 ``settle_timeout``）；
  * 资源页由 ``pages/resource.py`` 提供；该模块不存在时 ``page_for()`` 抛
    ``ImportError``，对应状态只写一份带 ``"skipped"`` 的 JSON，不产生 PNG。

退出码：0 全部完成（skipped 不算失败）；1 参数错误；2 总线/mock/窗口/
导出失败，原因写到 stderr。
"""

import argparse
import hashlib
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import traceback

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import gi  # noqa: E402

try:
    gi.require_version("Adw", "1.0")
except ValueError:
    gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
gi.require_version("Pango", "1.0")
from gi.repository import (  # noqa: E402
    Adw, Gio, GLib, GObject, Graphene, Gtk, Pango)

import i18n  # noqa: E402,F401  （gettext 初始化：先于窗口模块）

import schedmgr_client  # noqa: E402

import window as window_mod  # noqa: E402

BUS_NAME = "io.kleinia.SchedMgr"
ROOT_PATH = "/io/kleinia/SchedMgr"
MOCK_SERVICE = "io.kleinia.Mock1"

PAGES = ("overview", "cpu", "cache", "io")
STATES = ("default", "auto", "manual", "off", "load", "fail", "more",
          "unavail", "down")
RESOURCE_PAGES = ("cpu", "cache", "io")
# 自动模式三态只在资源页上呈现；场景 id 取映射表里已登记的一个（id 对
# schedmgr 不透明，原样显示）
MODE_STATES = ("auto", "manual", "off")
AUTO_SCENE = "game"

SETTLE_QUIET_MS = 300
SETTLE_LIMIT_MS = 5000


class SnapError(RuntimeError):
    """导出流程中不可继续的错误（总线、mock、窗口、渲染）。"""


# ---------------------------------------------------------------------------
# 私有总线：socket 激活 dbus-broker-launch（sd_listen_fds 约定，fd 3）
# ---------------------------------------------------------------------------
def start_private_bus(tmpdir):
    if shutil.which("dbus-broker-launch") is None:
        raise SnapError("dbus-broker-launch is not installed; the private "
                        "bus cannot be started")
    sock_path = os.path.join(tmpdir, "bus")
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(sock_path)
    server.listen(64)
    if server.fileno() != 3:
        os.dup2(server.fileno(), 3)
    os.set_inheritable(3, True)
    env = dict(os.environ)
    env["LISTEN_FDS"] = "1"
    env["XDG_RUNTIME_DIR"] = tmpdir  # dbus-broker-launch 只认 $XDG_RUNTIME_DIR/bus
    broker = subprocess.Popen(
        ["bash", "-c",
         'export LISTEN_PID=$$; exec dbus-broker-launch --scope user'],
        env=env, pass_fds=(3,), stderr=subprocess.DEVNULL)
    address = "unix:path=%s" % sock_path
    deadline = time.monotonic() + 8
    while time.monotonic() < deadline:
        if broker.poll() is not None:
            raise SnapError("dbus-broker-launch exited with rc=%s"
                            % broker.returncode)
        try:
            conn = Gio.DBusConnection.new_for_address_sync(
                address,
                Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
                | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
                None, None)
            return address, conn, broker, server
        except GLib.Error:
            time.sleep(0.05)
    broker.kill()
    raise SnapError("the private dbus-broker bus did not come up within 8s")


def wait_name_owner(conn, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            res = conn.call_sync(
                "org.freedesktop.DBus", "/org/freedesktop/DBus",
                "org.freedesktop.DBus", "NameHasOwner",
                GLib.Variant("(s)", (BUS_NAME,)), GLib.VariantType("(b)"),
                Gio.DBusCallFlags.NONE, -1, None)
            if res.unpack()[0]:
                return True
        except GLib.Error:
            pass
        time.sleep(0.05)
    return False


# ---------------------------------------------------------------------------
# 主循环推进与布局稳定判定
# ---------------------------------------------------------------------------
def iterate():
    context = GLib.MainContext.default()
    while context.pending():
        context.iteration(False)


def pump(seconds, predicate=None):
    """推进默认主循环最多 ``seconds`` 秒；给出 ``predicate`` 时提前返回。"""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        iterate()
        if predicate is not None and predicate():
            return True
        time.sleep(0.005)
    iterate()
    return predicate() if predicate is not None else False


def widget_bounds_hash(window):
    digest = hashlib.sha256()
    digest.update(b"%d,%d" % (window.get_width(), window.get_height()))

    def visit(widget):
        ok, rect = widget.compute_bounds(window)
        if ok:
            digest.update(("%s|%.2f,%.2f,%.2f,%.2f;" % (
                GObject.type_name(widget.__gtype__),
                rect.get_x(), rect.get_y(),
                rect.get_width(), rect.get_height())).encode("utf-8"))
        else:
            digest.update(b"none;")
        child = widget.get_first_child()
        while child is not None:
            visit(child)
            child = child.get_next_sibling()

    visit(window)
    return digest.hexdigest()


def wait_no_toast(window):
    """等 transient toast 自行消失（上限 6 s），截图只留页面自身的状态。"""
    deadline = time.monotonic() + 6.0
    while time.monotonic() < deadline:
        if not any(w.get_visible() for w in walk(window)
                   if w.__gtype__.name == "AdwToastWidget"):
            return
        pump(0.2)


def settle(window):
    """等连续两帧几何一致且静默 300 ms；返回是否在 5 s 内稳定。"""
    start = time.monotonic()
    last = widget_bounds_hash(window)
    changed_at = time.monotonic()
    while (time.monotonic() - start) * 1000 < SETTLE_LIMIT_MS:
        iterate()
        time.sleep(0.05)
        current = widget_bounds_hash(window)
        if current != last:
            last = current
            changed_at = time.monotonic()
        elif (time.monotonic() - changed_at) * 1000 >= SETTLE_QUIET_MS:
            return True
    return False


# ---------------------------------------------------------------------------
# 控件树导出
# ---------------------------------------------------------------------------
def text_scale():
    settings = Gtk.Settings.get_default()
    dpi = settings.get_property("gtk-xft-dpi") if settings is not None else -1
    if not dpi or dpi <= 0:
        return 1.0
    return round((dpi / 1024.0) / 96.0, 3)


def widget_text(widget):
    if isinstance(widget, Gtk.Label):
        return widget.get_text() or ""
    if isinstance(widget, Gtk.Editable):
        return widget.get_text() or ""
    return ""


def accessible_name(widget):
    """accessible name：AT 上下文优先，其次控件自身的可见文本与提示。

    GTK 4.24 的 ``GtkAtSpiContext`` 没有暴露 name 读取口，因此先试
    ``get_name()``（新版本可用），取不到时依次退回 GtkLabel 文本、
    按钮标签与 tooltip——这三者正是 GTK 生成无障碍名称的来源。
    """
    try:
        context = widget.get_at_context()
    except AttributeError:
        context = None
    getter = getattr(context, "get_name", None) if context is not None else None
    if getter is not None:
        try:
            name = getter() or ""
        except Exception:
            name = ""
        if name:
            return name
    text = widget_text(widget)
    if text:
        return text
    if isinstance(widget, (Gtk.Button, Gtk.MenuButton)):
        label = widget.get_label()
        if label:
            return label
    return widget.get_tooltip_text() or ""


def widget_font(widget):
    layout = None
    if isinstance(widget, Gtk.Label):
        layout = widget.get_layout()
    if layout is None:
        return None
    description = layout.get_context().get_font_description()
    if description is None:
        return None
    return {
        "family": description.get_family() or "",
        "size_pt": round(description.get_size() / float(Pango.SCALE), 2),
        "weight": int(description.get_weight()),
        "scale": text_scale(),
    }


def widget_path(widget, root):
    segments = []
    current = widget
    while current is not None and current is not root:
        parent = current.get_parent()
        index = 0
        if parent is not None:
            sibling = parent.get_first_child()
            while sibling is not None and sibling is not current:
                if GObject.type_name(sibling.__gtype__) \
                        == GObject.type_name(current.__gtype__):
                    index += 1
                sibling = sibling.get_next_sibling()
        segments.append("%s[%d]" % (GObject.type_name(current.__gtype__),
                                    index))
        current = parent
    segments.append(GObject.type_name(root.__gtype__))
    return "/".join(reversed(segments))


def widget_record(window, widget):
    record = {
        "type": GObject.type_name(widget.__gtype__),
        "classes": list(widget.get_css_classes()),
        "role": widget.get_accessible_role().value_nick,
        "name": accessible_name(widget),
        "text": widget_text(widget),
        "rect": None,
        "font": widget_font(widget),
        "fg": None,
        "sensitive": bool(widget.get_sensitive()),
        "visible": bool(widget.get_visible()),
        "focusable": bool(widget.get_focusable()),
        "path": widget_path(widget, window),
    }
    ok, rect = widget.compute_bounds(window)
    if ok and widget.get_mapped():
        record["rect"] = [round(rect.get_x(), 2), round(rect.get_y(), 2),
                          round(rect.get_width(), 2),
                          round(rect.get_height(), 2)]
    try:
        color = widget.get_color()
        record["fg"] = [round(color.red, 4), round(color.green, 4),
                        round(color.blue, 4), round(color.alpha, 4)]
    except Exception:
        record["fg"] = None
    return record


def walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from walk(child)
        child = child.get_next_sibling()


def collect_texts(records):
    seen = set()
    texts = []
    for record in records:
        text = record["text"].strip()
        if not record["visible"] or not text or text in seen:
            continue
        seen.add(text)
        texts.append(text)
    return texts


def collect_overflow(window):
    overflow = []
    for widget in walk(window):
        if not isinstance(widget, Gtk.Label) or not widget.get_mapped():
            continue
        ok, bounds = widget.compute_bounds(window)
        if not ok:
            continue
        allocated_w = bounds.get_width()
        allocated_h = bounds.get_height()
        min_w, natural_w, _, _ = widget.measure(Gtk.Orientation.HORIZONTAL, -1)
        min_h, _, _, _ = widget.measure(Gtk.Orientation.VERTICAL, allocated_w)
        too_narrow = (not widget.get_wrap()
                      and allocated_w + 0.5 < natural_w)
        too_short = allocated_h + 0.5 < min_h
        if not too_narrow and not too_short:
            continue
        entry = {
            "path": widget_path(widget, window),
            "text": widget.get_text() or "",
            "allocated_w": round(allocated_w, 2),
            "min_w": round(min_w, 2),
            "natural_w": round(natural_w, 2),
            "allocated_h": round(allocated_h, 2),
            "min_h": round(min_h, 2),
        }
        ellipsized = (widget.get_ellipsize() != Pango.EllipsizeMode.NONE
                      and bool(widget.get_tooltip_text()))
        if ellipsized:
            entry["kind"] = "ellipsis_allowed"
        overflow.append(entry)
    return overflow


def export_png(window, path, width, height):
    paintable = Gtk.WidgetPaintable.new(window)
    snapshot = Gtk.Snapshot()
    paintable.snapshot(snapshot, width, height)
    node = snapshot.to_node()
    if node is None:
        raise SnapError("rendering %s produced an empty scene" % path)
    native = window.get_native()
    if native is None:
        raise SnapError("window has no GdkSurface; cannot render %s" % path)
    renderer = native.get_renderer()
    region = Graphene.Rect().init(0, 0, width, height)
    texture = renderer.render_texture(node, region)
    if texture is None:
        raise SnapError("renderer produced no texture for %s" % path)
    if not texture.save_to_png(path):
        raise SnapError("saving %s failed" % path)
    if texture.get_width() != width or texture.get_height() != height:
        raise SnapError("rendered %s at %dx%d instead of %dx%d"
                        % (path, texture.get_width(), texture.get_height(),
                           width, height))


# ---------------------------------------------------------------------------
# 导出流程
# ---------------------------------------------------------------------------
class SnapshotRun:
    def __init__(self, args, theme, address, conn, tmpdir):
        self.theme = theme
        self.address = address
        self.conn = conn
        self.tmpdir = tmpdir
        self.out_dir = args.out
        self.width = args.width
        self.height = args.height
        self.font = args.font
        self.requested = list(args.states)
        self.skipped = {}
        self.done = []
        self.window = None
        self.app = None
        self.mock = None
        self.mock_log = None
        self.ready = False
        self.strategy_failed = False
        self.mock_owner = ""
        self.page_by_kind = {}

    # -- 输出 --------------------------------------------------------------
    def write_json(self, page, state, settled):
        records = [widget_record(self.window, widget)
                   for widget in walk(self.window)]
        payload = {
            "locale": os.environ.get("LANG", ""),
            "theme": self.theme,
            "font": Gtk.Settings.get_default().get_property("gtk-font-name"),
            "dpi": Gtk.Settings.get_default().get_property("gtk-xft-dpi"),
            "width": self.width,
            "height": self.height,
            "page": page,
            "state": state,
            "window_title": self.window.get_title() or "",
            "connection": self.window.client.connection,
            "settle_timeout": not settled,
            "widgets": records,
            "texts": collect_texts(records),
            "overflow": collect_overflow(self.window),
        }
        path = os.path.join(self.out_dir, "%s.%s.json" % (page, state))
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")

    def skip(self, page, state, reason):
        self.skipped[(page, state)] = reason
        payload = {
            "locale": os.environ.get("LANG", ""),
            "theme": self.theme,
            "font": Gtk.Settings.get_default().get_property("gtk-font-name"),
            "dpi": Gtk.Settings.get_default().get_property("gtk-xft-dpi"),
            "width": self.width,
            "height": self.height,
            "page": page,
            "state": state,
            "skipped": reason,
        }
        path = os.path.join(self.out_dir, "%s.%s.json" % (page, state))
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        print("uisnap: skipped %s.%s — %s" % (page, state, reason),
              flush=True)

    def capture(self, page, state, force=False):
        if not force and (page, state) not in self.requested:
            return
        if (page, state) in self.skipped:
            return
        if page == "overview":
            self.window.navigate_overview()
        else:
            domain = self.domain_of(page)
            if domain is None:
                self.skip(page, state, "no %s domain on the client" % page)
                return
            self.window.navigate_to(domain.path)
        pump(0.1)
        wait_no_toast(self.window)
        settled = settle(self.window)
        if not settled:
            print("uisnap: %s.%s did not settle within %d ms"
                  % (page, state, SETTLE_LIMIT_MS), flush=True)
        png = os.path.join(self.out_dir, "%s.%s.png" % (page, state))
        export_png(self.window, png, self.width, self.height)
        self.write_json(page, state, settled)
        self.done.append((page, state))
        print("uisnap: wrote %s" % png, flush=True)

    def wants(self, state):
        return any(state == wanted for _page, wanted in self.requested)

    def capture_all(self, state, pages=None, force=False):
        for page in (pages or PAGES):
            self.capture(page, state, force)

    # -- 世界注入 ----------------------------------------------------------
    def poke_to(self, destination, event, argument):
        self.conn.call_sync(
            destination, ROOT_PATH, MOCK_SERVICE, "PokeEvent",
            GLib.Variant("(ss)", (event, argument)), None,
            Gio.DBusCallFlags.NONE, -1, None)

    def poke(self, event, argument):
        self.poke_to(BUS_NAME, event, argument)

    def name_owner(self):
        res = self.conn.call_sync(
            "org.freedesktop.DBus", "/org/freedesktop/DBus",
            "org.freedesktop.DBus", "GetNameOwner",
            GLib.Variant("(s)", (BUS_NAME,)), GLib.VariantType("(s)"),
            Gio.DBusCallFlags.NONE, -1, None)
        return res.unpack()[0]

    def domain_of(self, kind):
        for domain in self.window.client.domains:
            if domain.kind == kind:
                return domain
        return None

    def start_mock(self):
        strategies = os.path.normpath(
            os.path.join(HERE, os.pardir, "daemon", "strategies.ini"))
        if not os.path.isfile(strategies):
            raise SnapError("strategy catalog not found at %s" % strategies)
        env = dict(os.environ,
                   DBUS_SESSION_BUS_ADDRESS=self.address,
                   KLEINIA_SCHEDMGR_ADDRESS=self.address,
                   KLEINIA_SCHEDMGR_STRATEGIES=strategies)
        self.mock_log = open(
            os.path.join(self.tmpdir, "mock.log"), "w+", encoding="utf-8")
        self.mock = subprocess.Popen(
            [sys.executable, os.path.join(HERE, "mock-schedmgrd.py")],
            env=env, stdout=subprocess.DEVNULL, stderr=self.mock_log)
        if not wait_name_owner(self.conn, 8):
            self.mock_log.flush()
            self.mock_log.seek(0)
            raise SnapError("mock-schedmgrd did not own %s within 8s:\n%s"
                            % (BUS_NAME, self.mock_log.read()[-800:]))
        # Mock1 在 vanish 后仍挂在 mock 进程的唯一名上，revive 必须直接投给
        # 那个唯一名（总线名此时已不存在）
        self.mock_owner = self.name_owner()
        if not pump(10, lambda: self.ready):
            raise SnapError("the client did not become ready within 10s")

    def stop_mock(self):
        if self.mock is not None and self.mock.poll() is None:
            self.mock.terminate()
            try:
                self.mock.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.mock.kill()

    # -- 窗口 --------------------------------------------------------------
    def create_window(self):
        scheme = (Adw.ColorScheme.FORCE_DARK if self.theme == "dark"
                  else Adw.ColorScheme.FORCE_LIGHT)
        Adw.StyleManager.get_default().set_color_scheme(scheme)
        if self.font:
            Gtk.Settings.get_default().set_property("gtk-font-name", self.font)
        self.window = window_mod.SchedMgrWindow(self.app, Gio.BusType.SESSION)
        self.app.add_window(self.window)
        self.window.client.connect("ready", self._on_ready)
        self.window.client.connect("strategy-failed", self._on_failed)
        self.window.set_default_size(self.width, self.height)
        self.window.present()
        if not pump(10, lambda: self.window.get_mapped()):
            raise SnapError("the window did not map within 10s")
        # 无窗口管理器时 GTK 会把 CSD 阴影从 set_default_size 里扣掉；
        # 按实测差补齐，让导出区域精确等于请求尺寸（缩放 1，不重采样）
        for _attempt in range(3):
            width = self.window.get_width()
            height = self.window.get_height()
            if (width, height) == (self.width, self.height):
                break
            self.window.set_default_size(self.width + self.width - width,
                                         self.height + self.height - height)
            pump(2, lambda: self.window.get_width() == self.width
                 and self.window.get_height() == self.height)
        if (self.window.get_width(), self.window.get_height()) \
                != (self.width, self.height):
            raise SnapError("window is %dx%d, requested %dx%d"
                            % (self.window.get_width(),
                               self.window.get_height(),
                               self.width, self.height))

    def _on_ready(self, _client):
        self.ready = True

    def _on_failed(self, _client, _path, _strategy, _reason):
        self.strategy_failed = True

    # -- 状态场景 ----------------------------------------------------------
    def scenario_load(self):
        # 尚无 mock 占名：客户端停在 connecting，概览显示加载态
        pump(0.6)
        self.capture_all("load", pages=("overview",))

    def scenario_down(self):
        # 一个临时的空名持有者让名字出现后消失：客户端因此进入
        # disconnected 且 ever_connected=False，概览显示“调度服务没有运行”
        name_id = Gio.bus_own_name_on_connection(
            self.conn, BUS_NAME, Gio.BusNameOwnerFlags.NONE, None, None)
        pump(0.4)
        Gio.bus_unown_name(name_id)
        if not pump(8, lambda: self.window.client.connection
                    == schedmgr_client.CONNECTION_DISCONNECTED):
            raise SnapError("the client did not report a disconnected "
                            "service after the name was released")
        self.capture_all("down", pages=("overview",))

    def preflight_pages(self):
        """确认每个资源页能否构建；缺失的页整页记为 skipped。"""
        for page in RESOURCE_PAGES:
            if not any(p == page for p, _state in self.requested):
                continue
            domain = self.domain_of(page)
            states = [state for page_, state in self.requested
                      if page_ == page]
            if domain is None:
                for state in states:
                    self.skip(page, state, "no %s domain on the client" % page)
                continue
            try:
                self.window.page_for(domain)
            except ImportError:
                for state in states:
                    self.skip(page, state, "resource page not available")
                continue
            self.page_by_kind[page] = domain
            if "load" in states:
                self.skip(page, "load",
                          "a resource page cannot be built before the client "
                          "is ready")
            if "down" in states:
                # 从未连上的状态页只在概览呈现：此时还没有域数据，资源页
                # 构建不出来；连上后断开的横幅态由 lost 场景覆盖
                self.skip(page, "down",
                          "the never-connected state is shown by the "
                          "overview page alone")
        # 模式行只长在资源页上：概览没有模式状态可看
        for state in MODE_STATES:
            if ("overview", state) in self.requested:
                self.skip("overview", state,
                          "the mode states only show on the resource pages")

    def scenario_default(self):
        self.capture_all("default")

    def scenario_auto(self):
        """自动模式三态：带场景 / 手动（自动仍开着）/ 自动在配置里关闭。

        sim 后端的 AutoEnabled 恒为 false，三态全靠 Mock1 的 auto / scene /
        mode 注入；收尾恢复成 mock 默认世界（关闭、无场景、三域手动），后面
        的状态照旧跑在默认态上。
        """
        if not any(state in MODE_STATES for _page, state in self.requested):
            return

        def modes():
            return [domain.mode for domain in self.window.client.domains]

        def expects(mode):
            return lambda: all(value == mode for value in modes())

        self.poke("auto", "on")
        self.poke("scene", AUTO_SCENE)
        self.poke("mode", "all auto")
        if not pump(8, expects("auto")):
            raise SnapError("the client never reported the automatic mode "
                            "after the mock enabled it: %s" % modes())
        self.capture_all("auto", pages=RESOURCE_PAGES)
        self.poke("mode", "all manual")
        if not pump(8, expects("manual")):
            raise SnapError("the client never reported the manual mode "
                            "after the mock pinned the domains: %s" % modes())
        self.capture_all("manual", pages=RESOURCE_PAGES)
        self.poke("auto", "off")
        if not pump(8, expects("manual")):
            raise SnapError("the client never reported the manual mode "
                            "after the mock disabled the automatic mode: %s"
                            % modes())
        self.capture_all("off", pages=RESOURCE_PAGES)
        self.poke("scene", "-")
        if not pump(8, lambda: self.window.client.scene == ""):
            raise SnapError("the client kept the scene '%s' after the mock "
                            "cleared it" % self.window.client.scene)

    def scenario_unavail(self):
        self.poke("set-available", "cpu false")
        pump(0.3)
        self.capture_all("unavail")
        self.poke("set-available", "cpu true")
        pump(0.3)

    def scenario_fail(self):
        targets = [("overview", schedmgr_client.CPU_PATH)]
        for page in RESOURCE_PAGES:
            domain = self.page_by_kind.get(page)
            if domain is not None:
                targets.append((page, domain.path))
        for page, path in targets:
            if (page, "fail") not in self.requested:
                continue
            domain = self.window.client.domain(path)
            if domain is None:
                self.skip(page, "fail", "no domain at %s" % path)
                continue
            if page == "overview":
                self.poke("fail-next", "*")
            else:
                self.poke("fail-switch", "%s *" % path)
            self.strategy_failed = False
            strategy = next((entry.id for entry in domain.strategies
                             if entry.id not in (domain.current, "none")),
                            "*")
            self.window.apply_policy(path, strategy)
            if not pump(8, lambda: self.strategy_failed
                        and self.window.failure_banner.visible):
                raise SnapError("no failure banner appeared for %s" % page)
            self.capture(page, "fail")
            self.window.failure_banner.clear()
            # Adw.Toast 的默认寿命是 5 s；等它自己消失再进入下一个状态，
            # 否则失败 Toast 会跟着后面的画面一起入镜
            pump(5.5)

    def scenario_lost(self):
        if not any((page, state) in self.requested
                   for page, state in (("overview", "down"),
                                       ("overview", "lost"))):
            return
        self.poke("vanish", "")
        if not pump(8, lambda: self.window.client.connection
                    == schedmgr_client.CONNECTION_RECONNECTING):
            raise SnapError("the client did not report reconnecting after "
                            "the service vanished")
        # 曾连上后断开的横幅态：只要取 down 就一并导出，便于与从未连上的
        # 画面区分（down 请求本身不包含 lost）
        self.capture_all("lost", pages=("overview",), force=True)
        self.ready = False
        self.poke_to(self.mock_owner, "revive", "")
        if not wait_name_owner(self.conn, 8):
            raise SnapError("mock-schedmgrd did not revive the bus name")
        if not pump(10, lambda: self.ready):
            raise SnapError("the client did not become ready after revive")

    def scenario_more(self):
        # 原型 more 态的资源顺序：cpu、cache、io、gpu、net。显卡正在按窗口
        # 分配，网络走系统默认（目录里的 [Net.none] 给出说明）
        self.poke("add-domain", "gpu|GPU|gpx_share,none|current=gpx_share")
        self.poke("add-domain", "net|Network|none,nex_fq")
        self.poke("add-strategies", "cpu|scx_layered,scx_mylab")
        self.ready = False
        self.window.client.reconnect()
        if not pump(10, lambda: self.ready):
            raise SnapError("the client did not become ready after reconnect")
        self.capture_all("more")

    def run(self):
        self.create_window()
        if self.wants("load"):
            self.scenario_load()
        if self.wants("down") or self.wants("lost"):
            self.scenario_down()
        self.start_mock()
        self.preflight_pages()
        self.scenario_default()
        self.scenario_auto()
        if self.wants("unavail"):
            self.scenario_unavail()
        self.scenario_fail()
        self.scenario_lost()
        if self.wants("more"):
            self.scenario_more()
        missing = []
        for page, state in self.requested:
            if (page, state) in self.done or (page, state) in self.skipped:
                continue
            missing.append("%s.%s" % (page, state))
        if missing:
            raise SnapError("states were not exported: %s"
                            % ", ".join(missing))


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------
def parse_states(spec, pages):
    if spec.strip() == "all":
        return [(page, state) for page in pages for state in STATES]
    states = []
    for item in spec.split(","):
        item = item.strip()
        if not item:
            continue
        if "." not in item:
            raise ValueError("state %r is not <page>.<state>" % item)
        page, state = item.split(".", 1)
        if page not in PAGES:
            raise ValueError("unknown page %r in %r" % (page, item))
        if state not in STATES and state != "lost":
            raise ValueError("unknown state %r in %r" % (state, item))
        if state == "lost" and page != "overview":
            raise ValueError("state 'lost' only exists on the overview page")
        if (page, state) not in states:
            states.append((page, state))
    return states


def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Export SchedMgr window snapshots and widget geometry.")
    parser.add_argument("--out", required=True, help="output directory")
    parser.add_argument("--width", type=int, default=1000,
                        help="content width in pixels (default 1000)")
    parser.add_argument("--height", type=int, default=700,
                        help="content height in pixels (default 700)")
    parser.add_argument("--theme", choices=("light", "dark", "both"),
                        default="light")
    parser.add_argument("--pages", default=",".join(PAGES),
                        help="pages to enumerate with --states all")
    parser.add_argument("--states", default="overview.default",
                        help="comma-separated <page>.<state> list or 'all'")
    parser.add_argument("--font", default=None,
                        help="GTK font for the render, e.g. 'Inter Tight 11'")
    parser.add_argument("--all", action="store_true",
                        help="shortcut for --states all")
    args = parser.parse_args(argv)
    args.pages = tuple(page.strip() for page in args.pages.split(",")
                       if page.strip())
    for page in args.pages:
        if page not in PAGES:
            parser.error("unknown page %r in --pages" % page)
    try:
        args.states = parse_states("all" if args.all else args.states,
                                   args.pages)
    except ValueError as err:
        parser.error(str(err))
    return args


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------
def run_theme(args, theme, address, conn, tmpdir):
    out_dir = args.out
    if args.theme == "both":
        out_dir = os.path.join(args.out, theme)
    os.makedirs(out_dir, exist_ok=True)
    themed = argparse.Namespace(**vars(args))
    themed.out = out_dir
    run = SnapshotRun(themed, theme, address, conn, tmpdir)
    app = Adw.Application(application_id="io.kleinia.SchedMgr.UiSnap",
                          flags=Gio.ApplicationFlags.NON_UNIQUE)
    run.app = app
    outcome = {"rc": 2}

    def on_activate(_app):
        try:
            run.run()
            outcome["rc"] = 0
        except SnapError as err:
            print("uisnap: error: %s" % err, file=sys.stderr, flush=True)
            outcome["rc"] = 2
        except Exception:
            print("uisnap: error: unexpected failure\n%s"
                  % traceback.format_exc(), file=sys.stderr, flush=True)
            outcome["rc"] = 2
        finally:
            app.quit()

    app.connect("activate", on_activate)
    try:
        app.run([])
    finally:
        run.stop_mock()
        if run.mock_log is not None:
            run.mock_log.close()
    return outcome["rc"]


def main(argv=None):
    args = parse_args(sys.argv[1:] if argv is None else argv)
    tmpdir = tempfile.mkdtemp(prefix="schedmgr-uisnap-")
    broker = server = None
    conn = None
    try:
        address, conn, broker, server = start_private_bus(tmpdir)
        # 客户端读 KLEINIA_SCHEDMGR_ADDRESS 直连私有总线；不设置时会落到
        # 开发机的会话总线，与真实守护进程串在一起
        os.environ["KLEINIA_SCHEDMGR_ADDRESS"] = address
        themes = ("light", "dark") if args.theme == "both" else (args.theme,)
        rc = 0
        for theme in themes:
            rc = run_theme(args, theme, address, conn, tmpdir) or rc
        return rc
    except SnapError as err:
        print("uisnap: error: %s" % err, file=sys.stderr, flush=True)
        return 2
    finally:
        if conn is not None:
            conn.close()
        if broker is not None and broker.poll() is None:
            broker.kill()
        if server is not None:
            server.close()
        shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
