#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""uitest.py — io.kleinia.SchedMgr 界面回归（结构、导航、交互、状态、无障碍、布局）。

跑法（在 Xvfb 下，避免打扰真实桌面；两种语言各跑一遍即窗口级 i18n 回归）::

  cd app && python3 locale/gen-translations.py
  cd app && GDK_BACKEND=x11 LANG=C.UTF-8 \\
      xvfb-run -a -s "-screen 0 1920x1080x24 -dpi 96" python3 -I uitest.py
  cd app && GDK_BACKEND=x11 LANG=zh_CN.UTF-8 \\
      xvfb-run -a -s "-screen 0 1920x1080x24 -dpi 96" python3 -I uitest.py

总线与后端：用 ``uisnap.start_private_bus()`` 起一条 socket 激活的
dbus-broker 私有总线（``dbus-broker-launch --scope user``，fd 3 监听），
``mock-schedmgrd.py`` 经 ``KLEINIA_SCHEDMGR_ADDRESS`` 挂在它上面，策略目录
显式指向源码树的 ``daemon/strategies.ini``。mock 不是一开始就启动：窗口先
在“尚无服务”的连接态下被检查（加载态与“调度服务没有运行”），随后才启动
mock 并走“启动服务”。

驱动方式：进程内构造 ``SchedMgrWindow``（不跑 main.py 的完整应用），
``STEPS`` 列表 + ``GLib.timeout_add`` 串行执行，每步同步断言；等待用
“把自己重新插回队首”的轮询步完成，不阻塞主循环。布局稳定的判定用
``content_signature()``：可见页控件的分配尺寸连续两帧一致并静默 300 ms
（滚动条的淡入淡出不参与签名）。

断言对象：控件树遍历、``Adw.Sidebar`` 的项（标题与后缀里的当前策略名）、
页头标题、``Gtk.PopoverMenu`` 的 ``Gio.Menu`` 模型（条目数、分组与条目
文案）以及弹出后条目上的选中标记、Toast（在 ``Adw.ToastOverlay.add_toast``
上挂钩子记下 ``Adw.Toast`` 对象，撤销即 emit ``button-clicked``）、对话框
（在 ``Adw.Dialog.present`` 上挂钩子）、剪贴板（``read_text_async`` 读回）、
mock 侧状态（``io.kleinia.Mock1.DumpState``）、无障碍角色与名称（名称优先
读 AT-SPI 上下文，读不到时用 ``update_property`` 的记录与控件文案回退；
GTK 自己生成的关闭按钮不计入）、以及逐标签的测量溢出。

导航按 ``AdwNavigationView.replace()`` 的单页替换语义断言：进资源页后可见
页就是该页、内容栈始终只有一层，1000×700 下资源页与概览页都没有返回箭头，
“回概览”靠激活侧栏的概览项；折叠（640×480）时返回侧栏的按钮由
``AdwNavigationSplitView`` 自己给，不在断言范围内。

策略卡是 ``GtkToggleButton.card``（无障碍角色复选框），点按即切换，当前
策略的那张保持按下。``action-done`` / ``action-error`` 之后页面按客户端状态
重建，切换一完成“在途”外观就消失，断言直接读重建后的控件。

期望文案一律经 ``i18n._()`` / ``i18n.daemon_()`` 取得，守护进程给的元数据
（策略名、说明、分组、域标题）走 daemon 域，因此同一套断言在 C 与
zh_CN 下都成立。最后打印 ``RESULT: PASS=n FAIL=n``，有失败时退出码为 1。
"""

import os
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
    Adw, Gio, GLib, GObject, Gtk, Pango)

import i18n  # noqa: E402  （gettext 初始化：先于窗口模块）
from i18n import _, _n, daemon_  # noqa: E402

import schedmgr_client  # noqa: E402
import uisnap  # noqa: E402
import window as window_mod  # noqa: E402

BUS_NAME = schedmgr_client.BUS_NAME
ROOT_PATH = schedmgr_client.ROOT_PATH
CPU_PATH = schedmgr_client.CPU_PATH
CACHE_PATH = schedmgr_client.CACHE_PATH
IO_PATH = schedmgr_client.IO_PATH
MOCK_SERVICE = "io.kleinia.Mock1"

KINDS = ("cpu", "cache", "io")
PAGE_TITLES = {"cpu": "CPU", "cache": "Page Cache", "io": "Disk"}
LOCALE_PAGE_TITLES = {
    "cpu": ("CPU", "CPU"),
    "cache": ("页缓存", "Page Cache"),
    "io": ("磁盘", "Disk"),
}

PASS = 0
FAIL = 0

APP = None
WIN = None
CONN = None
MOCK = None
BROKER = None
SERVER = None
MOCK_LOG = None
MOCK_OWNER = ""

TOASTS = []
DIALOGS = []
ACCESSIBLE_LABELS = {}
ACCESSIBLE_DESCRIPTIONS = {}
ACCESSIBLE_ROLES = {}
CLIPBOARD = {}


# ---------------------------------------------------------------------------
# 断言
# ---------------------------------------------------------------------------
def check(name, condition, detail=""):
    global PASS, FAIL
    if condition:
        PASS += 1
        print("ok:   %s" % name, flush=True)
    else:
        FAIL += 1
        suffix = " — %s" % (detail,) if detail != "" else ""
        print("FAIL: %s%s" % (name, suffix), flush=True)


# ---------------------------------------------------------------------------
# 控件树辅助
# ---------------------------------------------------------------------------
def walk(widget):
    yield widget
    child = widget.get_first_child()
    while child is not None:
        yield from walk(child)
        child = child.get_next_sibling()


def widgets(root, classes):
    return [widget for widget in walk(root) if isinstance(widget, classes)]


def first_label(root, css_class=None, text=None):
    for widget in walk(root):
        if not isinstance(widget, Gtk.Label):
            continue
        if css_class is not None and css_class not in widget.get_css_classes():
            continue
        if text is not None and widget.get_text() != text:
            continue
        return widget
    return None


def label_texts(root, css_class):
    return [widget.get_text() for widget in walk(root)
            if isinstance(widget, Gtk.Label)
            and css_class in widget.get_css_classes()]


def buttons_with_label(root, label):
    return [widget for widget in walk(root)
            if isinstance(widget, Gtk.Button) and widget.get_label() == label]


def cards(root):
    """资源页的策略卡：``GtkToggleButton`` 且带 ``card`` 样式。"""
    return [widget for widget in walk(root)
            if isinstance(widget, Gtk.ToggleButton)
            and widget.has_css_class("card")]


def bounds(widget, relative_to):
    """``widget`` 相对 ``relative_to`` 的矩形；取不到时返回 ``None``。"""
    ok, rect = widget.compute_bounds(relative_to)
    return rect if ok else None


def page_content(page):
    return WIN._page_content[page]


def visible_page():
    return WIN._nav.get_visible_page()


def visible_content():
    return page_content(visible_page())


def body(content):
    """``StateView`` 的可见子控件；普通容器原样返回。"""
    if hasattr(content, "get_visible_child_name"):
        child = content.get_visible_child()
        if child is not None:
            return child
    return content


def header_title(page):
    box = page.get_child()
    header = box.get_first_child()
    title = header.get_title_widget()
    return title.get_title() if title is not None else None


def sidebar_items():
    sidebar = WIN._sidebar
    model = sidebar.get_items()
    return [model.get_item(index) for index in range(model.get_n_items())]


def sidebar_titles():
    return [item.get_title() for item in sidebar_items()]


def sidebar_value(item):
    """侧栏项后缀里的值标签（当前策略名）。"""
    suffix = item.get_suffix()
    if isinstance(suffix, Gtk.Label):
        return suffix.get_text()
    return None


def group_sections(content):
    """页面里的分组：(组名, 组说明或 "")，按 FlowBox 出现顺序。"""
    sections = []
    for flow in widgets(content, Gtk.FlowBox):
        parent = flow.get_parent()
        header = parent.get_first_child() if parent is not None else None
        name = ""
        description = ""
        if header is not None:
            for label in widgets(header, Gtk.Label):
                if "heading" in label.get_css_classes() and not name:
                    name = label.get_text()
                elif "caption" in label.get_css_classes() and not description:
                    description = label.get_text()
        sections.append((name, description))
    return sections


def menu_entries(model):
    """展开 Gio.Menu 的节：[(节名或 None, 条目文字, 动作名)]。"""
    entries = []
    for index in range(model.get_n_items()):
        label = model.get_item_attribute_value(
            index, Gio.MENU_ATTRIBUTE_LABEL, None)
        section = model.get_item_link(index, Gio.MENU_LINK_SECTION)
        if section is not None:
            name = label.get_string() if label is not None else None
            for position in range(section.get_n_items()):
                item_label = section.get_item_attribute_value(
                    position, Gio.MENU_ATTRIBUTE_LABEL, None)
                item_action = section.get_item_attribute_value(
                    position, Gio.MENU_ATTRIBUTE_ACTION, None)
                entries.append((name,
                                item_label.get_string() if item_label else "",
                                item_action.get_string() if item_action else ""))
            continue
        action = model.get_item_attribute_value(
            index, Gio.MENU_ATTRIBUTE_ACTION, None)
        entries.append((None,
                        label.get_string() if label is not None else "",
                        action.get_string() if action is not None else ""))
    return entries


def popover_items(popover):
    """弹出菜单里的条目：(文字, 是否带选中标记)。"""
    items = []
    for widget in walk(popover):
        if GObject.type_name(widget.__gtype__) != "GtkModelButton":
            continue
        labels = [label.get_text() for label in widgets(widget, Gtk.Label)]
        try:
            active = bool(widget.get_property("active"))
        except Exception:
            active = None
        items.append((labels[0] if labels else "", active))
    return items


def popover_of(button):
    for widget in walk(button):
        if isinstance(widget, Gtk.PopoverMenu):
            return widget
    return None


def device_rows(content):
    """磁盘页的设备行：[(行控件, 型号或名称)]。"""
    rows = []
    for row in widgets(content, Adw.PreferencesRow):
        labels = [label.get_text() for label in widgets(row, Gtk.Label)]
        rows.append((row, labels[0] if labels else ""))
    return rows


def row_switch(row):
    switches = widgets(row, Gtk.Switch)
    return switches[0] if switches else None


def row_dropdown(row):
    dropdowns = widgets(row, Gtk.DropDown)
    return dropdowns[0] if dropdowns else None


def row_of_device(content, model):
    for row, label in device_rows(content):
        if label == model:
            return row
    return None


def focus_within(widget):
    """焦点是否落在 ``widget`` 或它的子控件上（按父链判定）。"""
    focus = WIN.get_focus()
    while focus is not None:
        if focus is widget:
            return True
        focus = focus.get_parent()
    return False


def accessible_name(widget):
    """无障碍名称：AT 上下文优先，其次应用经 update_property 给出的名称，
    最后按控件自身的文案与提示回退。"""
    try:
        context = widget.get_at_context()
    except Exception:
        context = None
    getter = getattr(context, "get_name", None) if context is not None else None
    if getter is not None:
        try:
            name = getter() or ""
        except Exception:
            name = ""
        if name:
            return name
    recorded = ACCESSIBLE_LABELS.get(widget)
    if recorded:
        return recorded
    if isinstance(widget, Gtk.Label):
        return widget.get_text() or ""
    if isinstance(widget, Gtk.Button):
        label = widget.get_label()
        if label:
            return label
    if isinstance(widget, Adw.EntryRow):
        if widget.get_title():
            return widget.get_title()
    for label in widgets(widget, Gtk.Label):
        text = label.get_text()
        if text:
            return text
    return widget.get_tooltip_text() or ""


A11Y_TYPES = (Gtk.Button, Gtk.ToggleButton, Gtk.CheckButton, Gtk.Switch,
              Gtk.DropDown, Gtk.SearchEntry, Gtk.Entry, Adw.EntryRow,
              Gtk.MenuButton)


def accessibility_gaps(root):
    """控件树里交互控件的 (控件, 角色, 名称) 缺口清单。"""
    gaps = []
    for widget in walk(root):
        if not isinstance(widget, A11Y_TYPES):
            continue
        if not widget.get_mapped() or not widget.get_visible():
            continue
        role = widget.get_accessible_role().value_nick
        name = accessible_name(widget).strip()
        if "close" in widget.get_css_classes():
            # libadwaita 的关闭按钮（AdwSheetControls）由 GTK 依图标生成
            # 名称，PyGObject 这一代读不到 AT-SPI 名称，不计入缺口
            continue
        if role in ("", "none", "invalid") or not name:
            gaps.append((GObject.type_name(widget.__gtype__), role, name))
    return gaps


def diagram_widgets(root):
    return [widget for widget in walk(root)
            if GObject.type_name(widget.__gtype__) == "SchedMgrDiagram"]


def label_overflow():
    """可见页与侧栏里标签的分配尺寸小于其最小尺寸的清单。

    侧栏的值标签用省略号截断并带 tooltip，属于允许的溢出。
    """
    bad = []
    sidebar = WIN._split.get_sidebar()
    roots = [body(visible_content()), sidebar.get_child() if sidebar else None]
    for root in [root for root in roots if root is not None]:
        for widget in walk(root):
            if not isinstance(widget, Gtk.Label) or not widget.get_mapped():
                continue
            if widget.get_width() <= 0 or widget.get_height() <= 0:
                continue
            width = widget.get_width()
            height = widget.get_height()
            min_width, _, _, _ = widget.measure(Gtk.Orientation.HORIZONTAL, -1)
            min_height, _, _, _ = widget.measure(Gtk.Orientation.VERTICAL, width)
            if width + 0.5 >= min_width and height + 0.5 >= min_height:
                continue
            ellipsized = (widget.get_ellipsize() != Pango.EllipsizeMode.NONE
                          and bool(widget.get_tooltip_text()))
            if ellipsized:
                continue
            bad.append((widget.get_text()[:40], width, min_width,
                        height, min_height))
    return bad


# ---------------------------------------------------------------------------
# 私有总线 + mock
# ---------------------------------------------------------------------------
def strategies_path():
    return os.path.normpath(
        os.path.join(HERE, os.pardir, "daemon", "strategies.ini"))


def mock_env(address):
    return dict(os.environ,
                DBUS_SESSION_BUS_ADDRESS=address,
                KLEINIA_SCHEDMGR_ADDRESS=address,
                KLEINIA_SCHEDMGR_STRATEGIES=strategies_path())


def start_mock():
    global MOCK, MOCK_LOG, MOCK_OWNER
    if not os.path.isfile(strategies_path()):
        raise RuntimeError("strategy catalog not found at %s"
                           % strategies_path())
    MOCK_LOG = open(os.path.join(TMPDIR, "mock.log"), "w+", encoding="utf-8")
    MOCK = subprocess.Popen(
        [sys.executable, os.path.join(HERE, "mock-schedmgrd.py")],
        env=mock_env(os.environ["KLEINIA_SCHEDMGR_ADDRESS"]),
        stdout=subprocess.DEVNULL, stderr=MOCK_LOG)
    if not uisnap.wait_name_owner(CONN, 10):
        raise RuntimeError("mock-schedmgrd did not own %s within 10s"
                           % BUS_NAME)
    # vanish 之后总线名不再存在，revive 只能投给 mock 进程的唯一名
    MOCK_OWNER = CONN.call_sync(
        "org.freedesktop.DBus", "/org/freedesktop/DBus",
        "org.freedesktop.DBus", "GetNameOwner",
        GLib.Variant("(s)", (BUS_NAME,)), GLib.VariantType("(s)"),
        Gio.DBusCallFlags.NONE, -1, None).unpack()[0]


def stop_mock():
    global MOCK
    if MOCK is not None and MOCK.poll() is None:
        MOCK.terminate()
        try:
            MOCK.wait(timeout=5)
        except subprocess.TimeoutExpired:
            MOCK.kill()
    MOCK = None


def poke(event, argument=""):
    CONN.call_sync(BUS_NAME, ROOT_PATH, MOCK_SERVICE, "PokeEvent",
                   GLib.Variant("(ss)", (event, argument)), None,
                   Gio.DBusCallFlags.NONE, -1, None)


def poke_owner(event, argument=""):
    """vanish 之后总线名已不存在，revive 只能投给 mock 进程的唯一名。"""
    CONN.call_sync(MOCK_OWNER, ROOT_PATH, MOCK_SERVICE, "PokeEvent",
                   GLib.Variant("(ss)", (event, argument)), None,
                   Gio.DBusCallFlags.NONE, -1, None)


def mock_state():
    reply = CONN.call_sync(BUS_NAME, ROOT_PATH, MOCK_SERVICE, "DumpState",
                           None, GLib.VariantType("(s)"),
                           Gio.DBusCallFlags.NONE, -1, None)
    import json
    return json.loads(reply.unpack()[0])


def domain(kind):
    for entry in WIN.client.domains:
        if entry.kind == kind:
            return entry
    return None


def device_state(name):
    for entry in WIN.client.devices:
        if entry.name == name:
            return entry
    return None


# ---------------------------------------------------------------------------
# Toast / 对话框 / 剪贴板钩子
# ---------------------------------------------------------------------------
def install_hooks():
    overlay = WIN._toasts
    original = overlay.add_toast

    def add_toast(toast):
        TOASTS.append(toast)
        return original(toast)

    overlay.add_toast = add_toast

    original_present = Adw.Dialog.present

    def present(dialog, parent):
        DIALOGS.append(dialog)
        return original_present(dialog, parent)

    Adw.Dialog.present = present


def toast_titles():
    return [toast.get_title() for toast in TOASTS]


def last_toast():
    return TOASTS[-1] if TOASTS else None


def dismiss_toasts():
    WIN._toasts.dismiss_all()


def read_clipboard():
    def done(source, result):
        try:
            CLIPBOARD["text"] = source.read_text_finish(result)
        except GLib.Error as error:
            CLIPBOARD["text"] = "error: %s" % error.message

    CLIPBOARD.pop("text", None)
    WIN.get_clipboard().read_text_async(None, done)


# ---------------------------------------------------------------------------
# 步骤驱动
# ---------------------------------------------------------------------------
STEPS = []


def step(delay, function):
    STEPS.append((delay, function))


def wait_for(name, predicate, timeout_ms=8000, detail=None):
    """排队一个轮询步：条件成立继续，超时记一条失败后继续。"""
    started = {"at": None}

    def poll():
        now = time.monotonic()
        if started["at"] is None:
            started["at"] = now
        try:
            done = predicate()
        except Exception:
            done = False
        if done:
            return
        if (time.monotonic() - started["at"]) * 1000 > timeout_ms:
            extra = None
            if detail is not None:
                try:
                    extra = detail()
                except Exception as error:
                    extra = "detail failed: %r" % error
            check(name, False, ("wait timed out", extra))
            return
        STEPS.insert(0, (100, poll))

    STEPS.append((0, poll))


def content_signature():
    """可见页与窗口尺寸的几何签名（只取分配尺寸，避免逐控件 compute_bounds）。"""
    content = visible_content()
    parts = ["%dx%d" % (WIN.get_width(), WIN.get_height())]
    for widget in walk(content):
        if isinstance(widget, Gtk.Scrollbar):
            continue
        parts.append("%s%s,%s,%s" % (
            GObject.type_name(widget.__gtype__),
            int(widget.get_mapped()), widget.get_width(), widget.get_height()))
    return "|".join(parts)


def _signature_diff(before, after):
    """两份签名的前几处差异，供布局不稳定时的诊断输出。"""
    if not before:
        return "no sample"
    old = before.split("|")
    new = after.split("|")
    diff = []
    for index in range(max(len(old), len(new))):
        left = old[index] if index < len(old) else "-"
        right = new[index] if index < len(new) else "-"
        if left != right:
            diff.append("%s -> %s" % (left, right))
        if len(diff) >= 4:
            break
    return "; ".join(diff) or "no difference"


def wait_settle(name, timeout_ms=6000):
    """排队一个轮询步：可见页几何连续两帧一致且静默 300 ms。"""
    state = {"hash": None, "last": None, "since": None, "at": None}

    def poll():
        current = content_signature()
        now = time.monotonic()
        if state["at"] is None:
            state["at"] = now
            state["since"] = now
        changed = current != state["hash"]
        state["last"] = state["hash"]
        if changed:
            state["hash"] = current
            state["since"] = now
        elif (now - state["since"]) * 1000 >= 300:
            return
        if (now - state["at"]) * 1000 > timeout_ms:
            check("布局稳定：%s" % name, False,
                  "settle timed out: %s | last change: %s"
                  % (round((time.monotonic() - state["since"]) * 1000),
                     _signature_diff(state["last"], current)))
            return
        STEPS.insert(0, (50, poll))

    STEPS.append((0, poll))


def _run_next_step():
    if not STEPS:
        _finish()
        return GLib.SOURCE_REMOVE
    delay, function = STEPS.pop(0)

    def run():
        try:
            function()
        except Exception:
            check("步骤 %s 无异常" % getattr(function, "__name__", function),
                  False, traceback.format_exc())
        _run_next_step()
        return GLib.SOURCE_REMOVE

    GLib.timeout_add(delay, run)
    return GLib.SOURCE_REMOVE


def _finish():
    print("RESULT: PASS=%d FAIL=%d" % (PASS, FAIL), flush=True)
    GLib.timeout_add(200, APP.quit)
    return GLib.SOURCE_REMOVE


# ---------------------------------------------------------------------------
# 步骤：连接态（mock 尚未启动）
# ---------------------------------------------------------------------------
def steps_connecting():
    def loading_before_spinner():
        content = WIN._overview
        check("连接中：概览停在加载态",
              content.get_visible_child_name() == "loading",
              content.get_visible_child_name())
        check("连接中：300 ms 前不显示转圈与“正在加载…”",
              CONNECT["spinner_hidden_at_start"], CONNECT)
        check("连接中：侧栏只有概览一项", sidebar_titles() == [_("Overview")],
              sidebar_titles())

    def loading_after_delay():
        content = WIN._overview
        spinners = [widget for widget in widgets(content, Adw.Spinner)
                    if widget.get_visible()]
        loading = [widget for widget in widgets(content, Gtk.Label)
                   if widget.get_text() == _("Loading…") and widget.get_visible()]
        elapsed = (time.monotonic() - CONNECT["created_at"]) * 1000
        check("连接中：300 ms 后出现转圈与“正在加载…”",
              bool(spinners) and bool(loading) and elapsed >= 250,
              (content.get_visible_child_name(), len(spinners), len(loading),
               round(elapsed), WIN.client.connection))
        spinner = content._spinner
        check("连接中：转圈是 42×42 的正方形",
              spinner.get_size_request() == (42, 42)
              and spinner.get_width() == 42 and spinner.get_height() == 42,
              (spinner.get_size_request(), spinner.get_width(),
               spinner.get_height()))

    def own_then_release():
        name_id = Gio.bus_own_name_on_connection(
            CONN, BUS_NAME, Gio.BusNameOwnerFlags.NONE, None, None)

        def release():
            Gio.bus_unown_name(name_id)

        GLib.timeout_add(400, release)

    def disconnected_observed():
        client = WIN.client
        check("从未就绪就断开：客户端的连接态为 disconnected 且从未连上",
              client.connection == schedmgr_client.CONNECTION_DISCONNECTED
              and not client.ever_connected,
              (client.connection, client.ever_connected))
        content = WIN._overview
        check("从未就绪就断开：概览切到状态页",
              content.get_visible_child_name() == "status",
              content.get_visible_child_name())
        pages = widgets(content, Adw.StatusPage)
        page = pages[0] if pages else None
        check("状态页标题「调度服务没有运行」",
              page is not None
              and page.get_title() == _("The scheduler service isn't running"),
              page.get_title() if page is not None else None)
        check("状态页说明给出启动办法",
              page is not None
              and page.get_description()
              == _("The system is using the default policy. Start the "
                   "service to choose again."),
              page.get_description() if page is not None else None)
        action = None
        if page is not None:
            children = [widget for widget in widgets(page, Gtk.Button)]
            action = children[0] if children else None
        check("状态页按钮「启动服务」且为 suggested-action + pill",
              action is not None
              and action.get_label() == _("Start Service")
              and action.has_css_class("suggested-action")
              and action.has_css_class("pill"),
              action.get_label() if action is not None else None)
        CONNECT["button"] = action

    def start_mock_and_click():
        start_mock()
        button = CONNECT.get("button")
        if button is not None:
            button.emit("clicked")

    def started():
        check("启动服务后连上并发「调度服务已启动」",
              WIN.client.ever_connected
              and toast_titles()
              and toast_titles()[-1] == _("Scheduler service started"),
              toast_titles()[-1:])
        check("启动服务后概览回到正常内容",
              WIN._overview.get_visible_child_name() == "normal",
              WIN._overview.get_visible_child_name())

    step(50, loading_before_spinner)
    step(400, loading_after_delay)
    step(0, own_then_release)
    wait_for("从未就绪就断开：客户端报告断开",
             lambda: WIN.client.connection
             == schedmgr_client.CONNECTION_DISCONNECTED
             and not WIN.client.ever_connected, timeout_ms=8000)
    step(0, disconnected_observed)
    step(50, start_mock_and_click)
    wait_for("启动服务后客户端就绪与首个 Toast",
             lambda: WIN.client.ever_connected
             and _("Scheduler service started") in toast_titles(),
             timeout_ms=15000)
    step(100, started)
    wait_for("启动服务后概览显示正常内容",
             lambda: WIN._overview.get_visible_child_name() == "normal")
    step(0, dismiss_toasts)


CONNECT = {}


# ---------------------------------------------------------------------------
# 步骤：结构
# ---------------------------------------------------------------------------
def steps_structure():
    def structure():
        check("窗口是 Adw.ApplicationWindow", isinstance(WIN, Adw.ApplicationWindow),
              GObject.type_name(WIN.__gtype__))
        check("默认窗口尺寸 1000×700", WIN.get_default_size() == (1000, 700),
              WIN.get_default_size())
        check("窗口标题", WIN.get_title() == _("Kleinia Sched Manager"),
              WIN.get_title())
        expected = [_("Overview")] + [daemon_(title) for title in
                                      ("CPU", "Page Cache", "Disk")]
        check("侧栏项 = 概览 + ListDomains 的域",
              sidebar_titles() == expected,
              (sidebar_titles(), expected))
        chinese = os.environ.get("LANG", "").startswith("zh")
        localised = [_("Overview")] + [
            (LOCALE_PAGE_TITLES[kind][0] if chinese
             else LOCALE_PAGE_TITLES[kind][1]) for kind in KINDS]
        check("侧栏项文案随语言（zh 页缓存/磁盘，en Page Cache/Disk）",
              sidebar_titles() == localised,
              (sidebar_titles(), localised))
        check("侧栏副标题显示当前策略", sidebar_value(sidebar_items()[1])
              == daemon_("System agents first"),
              sidebar_value(sidebar_items()[1]))
        check("侧栏第一项为概览", sidebar_titles()[0] == _("Overview"))
        check("内容页头标题 = 页名",
              header_title(visible_page()) == _("Overview"),
              header_title(visible_page()))
        sidebar = WIN._split.get_sidebar()
        check("侧栏宽 268", abs(sidebar.get_width() - 268) <= 1,
              (sidebar.get_width(), WIN.get_width(),
               WIN._split.get_sidebar_width_fraction()))
        header = sidebar.get_parent().get_first_child()
        title = [label for label in widgets(header, Gtk.Label)
                 if label.get_text() == _("Sched Manager")]
        menu = [button for button in widgets(header, Gtk.MenuButton)]
        title_rect = bounds(title[0], header) if title else None
        menu_rect = bounds(menu[0], header) if menu else None
        check("侧栏头栏的应用名靠左、汉堡菜单在右端",
              title_rect is not None and 0 <= title_rect.origin.x <= 24
              and menu_rect is not None
              and menu_rect.origin.x > header.get_width() * 0.6,
              (title_rect and (title_rect.origin.x, title_rect.size.width),
               menu_rect and menu_rect.origin.x, header.get_width()))

    def overview_content():
        content = body(WIN._overview)
        headline = first_label(content, "title-1")
        expected = _n("%d resource class switched policy",
                      "%d resource classes switched policy", 3) % 3
        check("概览大标题是 title-1 且计已换策略的资源类",
              headline is not None
              and headline.get_text() == expected
              and "title-1" in headline.get_css_classes(),
              headline.get_text() if headline is not None else None)
        subtitle = first_label(content, "body")
        check("概览副标题说明如何恢复默认",
              subtitle is not None
              and subtitle.get_text()
              == _("Turn any of them off to go back to the system default."),
              subtitle.get_text() if subtitle is not None else None)
        rows = widgets(content, Gtk.ListBoxRow)
        check("概览三行（三个可用资源类）", len(rows) == 3, len(rows))
        if len(rows) != 3:
            return
        for row, entry in zip(rows, [domain for domain in WIN.client.domains
                                     if domain.available]):
            labels = [label for label in widgets(row, Gtk.Label)]
            texts = [label.get_text() for label in labels]
            current = next((strategy for strategy in entry.strategies
                            if strategy.id == entry.current), None)
            expected = [entry.title,
                        daemon_(current.name) if current is not None
                        else entry.current,
                        daemon_(current.description) if current is not None
                        else ""]
            check("概览行 %s：域名称 / 当前策略名 / 说明" % entry.title,
                  texts[:3] == expected, (texts[:3], expected))
            preview = [button for button in widgets(row, Gtk.Button)
                       if button.get_label() is None]
            diagram = diagram_widgets(preview[0]) if preview else []
            check("概览行 %s：示意图按钮请求 216×98，绘制区 200×78"
                  % entry.title,
                  len(preview) == 1
                  and preview[0].get_size_request() == (216, 98)
                  and len(diagram) == 1
                  and diagram[0].get_width() == 200
                  and diagram[0].get_height() == 78,
                  (preview and preview[0].get_size_request(),
                   preview and (preview[0].get_width(),
                                preview[0].get_height()),
                   [widget.get_width() for widget in diagram]))
            check("概览行 %s：行高 134/135" % entry.title,
                  row.get_height() in (134, 135),
                  (row.get_height(),
                   preview and preview[0].get_height()))
            change = buttons_with_label(row, _("Change"))
            check("概览行 %s：「更换」是 GtkButton，带 PopoverMenu，不是 MenuButton"
                  % entry.title,
                  len(change) == 1
                  and not isinstance(change[0], Gtk.MenuButton)
                  and popover_of(change[0]) is not None,
                  (change and type(change[0]).__name__,
                   [label.get_text() for label in widgets(row, Gtk.Label)],
                   len(widgets(row, Adw.Spinner)),
                   WIN.client.pending.get(entry.path), entry.loading))

    step(0, structure)
    wait_settle("概览（结构）")
    step(0, overview_content)


# ---------------------------------------------------------------------------
# 步骤：导航
# ---------------------------------------------------------------------------
def steps_navigation():
    def click_preview():
        content = WIN._overview
        rows = widgets(content, Gtk.ListBoxRow)
        preview = [button for button in widgets(rows[0], Gtk.Button)
                   if button.get_label() is None][0]
        preview.emit("clicked")

    def back_affordance():
        """内容区只有一页时没有返回箭头；宽窗口下资源页不该有返回按钮。"""
        stack = WIN._nav.get_navigation_stack()
        depth = stack.get_n_items()
        back = [widget for widget in widgets(visible_page(), Gtk.Button)
                if widget.get_icon_name() == "go-previous-symbolic"
                and widget.get_visible() and widget.get_mapped()]
        check("内容栈始终只有一层（replace 单页替换）", depth == 1, depth)
        check("1000×700 下资源页没有返回箭头", not back,
              [widget.get_icon_name() for widget in
               widgets(visible_page(), Gtk.Button)])

    def replaced():
        target = WIN.page_for(domain("cpu"))
        check("点示意图按钮 → 内容区换成资源页",
              visible_page() is target,
              (WIN._nav.get_navigation_stack().get_n_items(),
               visible_page().get_title()))
        check("内容区就是 CPU 页",
              visible_page().get_title() == daemon_("CPU")
              and header_title(visible_page()) == daemon_("CPU"),
              visible_page().get_title())
        check("侧栏选中项随页面变化（CPU 位于第二项）",
              WIN._sidebar.get_selected() == 1,
              WIN._sidebar.get_selected())

    def back_to_overview():
        WIN._sidebar.emit("activated", 0)

    def popped():
        check("激活侧栏「概览」回到概览页",
              visible_page() is WIN._root
              and header_title(visible_page()) == _("Overview"),
              header_title(visible_page()))
        check("回到概览后侧栏选中概览", WIN._sidebar.get_selected() == 0,
              WIN._sidebar.get_selected())
        WIN._sidebar.emit("activated", 2)

    def sidebar_activated():
        check("侧栏项激活 → 对应页（页缓存）",
              visible_page().get_title() == daemon_("Page Cache")
              and header_title(visible_page()) == daemon_("Page Cache"),
              visible_page().get_title())
        check("侧栏激活后选中项正确", WIN._sidebar.get_selected() == 2,
              WIN._sidebar.get_selected())
        WIN.navigate_overview()

    def programmatic():
        WIN.navigate_to("cpu")
        check("window.navigate_to(\"cpu\") 打开 CPU 页",
              visible_page().get_title() == daemon_("CPU"),
              visible_page().get_title())

    def page_option():
        import main as main_mod
        app = main_mod.SchedMgrApplication(bus_type=Gio.BusType.SESSION)
        options = GLib.VariantDict.new()
        options.insert_value("page", GLib.Variant("s", "cpu"))
        rc = app.do_handle_local_options(options)
        check("--page cpu 被接受（处理函数返回 -1，记录页名）",
              rc == -1 and app._page == "cpu", (rc, app._page))
        bad = GLib.VariantDict.new()
        bad.insert_value("page", GLib.Variant("s", "bogus"))
        rc = app.do_handle_local_options(bad)
        check("--page 未知类型 → 退出码 2", rc == 2, rc)
        WIN.navigate_overview()
        WIN.show_page("io")
        check("show_page（--page 的处理路径）打开磁盘页",
              visible_page().get_title() == daemon_("Disk"),
              visible_page().get_title())

    def exit_code():
        env = dict(os.environ)
        env.pop("KLEINIA_SCHEDMGR_ADDRESS", None)
        result = subprocess.run(
            [sys.executable, "-I", os.path.join(HERE, "main.py"),
             "--page", "bogus"],
            env=env, capture_output=True, text=True, timeout=60)
        check("--page 未知类型：进程退出码 2 且 stderr 说明",
              result.returncode == 2
              and "unknown resource kind" in result.stderr,
              (result.returncode, result.stderr.strip()[:200]))

    step(0, click_preview)
    wait_for("预览按钮打开 CPU 页",
             lambda: visible_page().get_title() == daemon_("CPU"))
    wait_settle("CPU 页")
    step(0, replaced)
    step(0, back_affordance)
    step(0, back_to_overview)
    wait_for("侧栏概览项回到概览页", lambda: visible_page() is WIN._root)
    wait_settle("概览页")
    step(0, popped)
    wait_for("侧栏激活打开页缓存页",
             lambda: visible_page().get_title() == daemon_("Page Cache"))
    wait_settle("页缓存页")
    step(0, sidebar_activated)
    wait_for("navigate_overview", lambda: visible_page() is WIN._root)
    step(50, programmatic)
    wait_for("navigate_to(\"cpu\") 生效",
             lambda: visible_page().get_title() == daemon_("CPU"))
    step(0, page_option)
    wait_for("show_page(\"io\") 生效",
             lambda: visible_page().get_title() == daemon_("Disk"))
    step(0, exit_code)


# ---------------------------------------------------------------------------
# 步骤：资源页结构
# ---------------------------------------------------------------------------
def steps_resource_structure():
    def open_cpu():
        WIN.navigate_to("cpu")

    def cpu_structure():
        content = body(visible_content())
        entry = domain("cpu")
        count = len(entry.strategies)
        check("CPU 页：当前策略名是 title-1",
              first_label(content, "title-1") is not None
              and first_label(content, "title-1").get_text()
              == daemon_("System agents first"),
              first_label(content, "title-1").get_text()
              if first_label(content, "title-1") else None)
        check("CPU 页：当前策略说明取目录元数据",
              daemon_("System agents get more CPU; app agents and ordinary "
                      "programs compete fairly.")
              in [label.get_text() for label in widgets(content, Gtk.Label)],
              [label.get_text()[:30] for label in widgets(content, Gtk.Label)][:6])
        stop = buttons_with_label(content, _("Stop"))
        height = (stop[0].measure(Gtk.Orientation.VERTICAL, -1)[0]
                  if stop else None)
        check("CPU 页：「停用」是只改圆角的 stop-pill、最小高 34（不是 pill 的 44）",
              len(stop) == 1 and stop[0].has_css_class("stop-pill")
              and not stop[0].has_css_class("pill") and height == 34,
              (len(stop), stop and list(stop[0].get_css_classes()), height))
        more = [button for button in widgets(content, Gtk.Button)
                if button.get_icon_name() == "view-more-symbolic"]
        check("CPU 页：更多操作是 GtkButton（图标 view-more-symbolic）",
              len(more) == 1 and not isinstance(more[0], Gtk.MenuButton),
              more and type(more[0]).__name__)
        check("CPU 页：更多操作的无障碍名称",
              bool(more) and accessible_name(more[0])
              == _("More options for %s") % daemon_("CPU"),
              more and accessible_name(more[0]))
        heading = [label.get_text() for label in walk(content)
                   if isinstance(label, Gtk.Label)
                   and "title-2" in label.get_css_classes()]
        check("CPU 页：「更换策略」栏标题是 title-2",
              _("Change policy") in heading, heading[:3])
        expected_count = _n("%d policy; click to switch, undo any time",
                            "%d policies; click to switch, undo any time",
                            count) % count
        check("CPU 页：「更换策略」栏复数副标题计策略数",
              expected_count in [label.get_text()
                                 for label in widgets(content, Gtk.Label)],
              expected_count)
        sections = group_sections(content)
        check("CPU 页：分组顺序（实验性在其他策略之前，空分组排最后）",
              [name for name, _description in sections]
              == [daemon_("Desktop"), daemon_("Specific hardware and workloads"),
                  daemon_("Experimental"), _("Other policies")],
              [name for name, _description in sections])
        check("CPU 页：实验性分组带组说明行",
              sections[2][1] == daemon_(
                  "Worth a try; after a CPU hotplug the policy has to be "
                  "started again."),
              sections[2][1])
        check("CPU 页：其余分组没有说明行",
              sections[0][1] == "" and sections[1][1] == ""
              and sections[3][1] == "",
              [description for _name, description in sections])
        view = visible_content()
        column = view._diagram_column
        frame = view._diagram.get_parent()
        frame_rect = bounds(frame, column)
        caption_rect = bounds(view._caption, column)
        check("CPU 页：顶部区示意图框 380×168",
              view._diagram.get_width() == 380
              and view._diagram.get_height() == 168
              and frame_rect is not None
              and frame_rect.size.width == 380
              and frame_rect.size.height == 168,
              (view._diagram.get_width(), view._diagram.get_height(),
               frame_rect and (frame_rect.size.width, frame_rect.size.height)))
        check("CPU 页：图注在示意图框下 12",
              frame_rect is not None and caption_rect is not None
              and abs(caption_rect.origin.y
                      - (frame_rect.origin.y + frame_rect.size.height)
                      - 12) <= 1,
              (frame_rect and (frame_rect.origin.y, frame_rect.size.height),
               caption_rect and caption_rect.origin.y))
        current_row = view._content.get_first_child()
        check("CPU 页：左列相对顶部区垂直居中",
              isinstance(current_row, Gtk.Box)
              and current_row.get_orientation() == Gtk.Orientation.HORIZONTAL
              and current_row.get_spacing() == 36
              and current_row.get_first_child().get_valign() == Gtk.Align.CENTER,
              (current_row.get_spacing(),
               current_row.get_first_child().get_valign().value_nick))
        following = current_row.get_next_sibling()
        check("CPU 页：顶部区与「更换策略」之间有分隔线",
              isinstance(following, Gtk.Separator)
              and not isinstance(following.get_next_sibling(), Gtk.Separator),
              GObject.type_name(following.__gtype__))
        found = cards(content)
        check("CPU 页：策略卡是 GtkToggleButton.card，数 = 策略数",
              len(found) == count, (len(found), count))
        active = [card for card in found if card.get_active()]
        check("CPU 页：当前项按下且只有一张卡选中",
              len(active) == 1, len(active))
        check("CPU 页：选中的卡片是当前策略",
              bool(active) and accessible_name(active[0]).startswith(
                  daemon_("System agents first")),
              active and accessible_name(active[0])[:40])
        check("CPU 页：卡片的无障碍角色是复选框、名称与说明取策略元数据",
              bool(found)
              and all(card.get_accessible_role() == Gtk.AccessibleRole.CHECKBOX
                      for card in found)
              and accessible_name(found[0]) == daemon_("System agents first")
              and ACCESSIBLE_DESCRIPTIONS.get(found[0])
              == daemon_("System agents get more CPU; app agents and ordinary "
                         "programs compete fairly."),
              (found and found[0].get_accessible_role().value_nick,
               found and accessible_name(found[0]),
               found and ACCESSIBLE_DESCRIPTIONS.get(found[0])))
        marks = [(card, image) for card in found for image in walk(card)
                 if isinstance(image, Gtk.Image)
                 and image.get_icon_name() == "object-select-symbolic"]
        check("CPU 页：对勾只画在当前策略卡的标题行右端",
              len(marks) == 1 and bool(active) and marks[0][0] is active[0],
              [accessible_name(card) for card, _image in marks])
        flows = widgets(content, Gtk.FlowBox)
        check("CPU 页：卡片栅格三列、列间距 12",
              bool(flows)
              and all(flow.get_max_children_per_line() == 3
                      and flow.get_column_spacing() == 12 for flow in flows),
              [(flow.get_max_children_per_line(), flow.get_column_spacing())
               for flow in flows])
        diagrams = [diagram for card in found for diagram in walk(card)
                    if GObject.type_name(diagram.__gtype__) == "SchedMgrDiagram"]
        check("CPU 页：卡片里的示意图固定 81 高",
              bool(diagrams) and all(diagram.get_height() == 81
                                     for diagram in diagrams),
              [diagram.get_height() for diagram in diagrams][:5])
        check("CPU 页：策略数 > 6 时给出搜索框与用途下拉",
              view._search.get_visible() and view._purpose_dd.get_visible())

    def focus_search():
        content = visible_content()
        content.focus_search()
        check("focus_search() 后焦点落在搜索框（无 WM 时按焦点链判定）",
              focus_within(content._search),
              type(WIN.get_focus()).__name__ if WIN.get_focus() else None)

    def filter_works():
        content = visible_content()
        content._search.set_text("scx_mlfq")

    def filtered():
        content = visible_content()
        found = cards(content)
        check("搜索文本过滤生效（只留命中的策略）",
              len(found) == 1, len(found))
        content._search.set_text("zzzz no hit")

    def no_hit():
        content = visible_content()
        pages = [page for page in widgets(content, Adw.StatusPage)
                 if page.get_title() == _("No policies found")]
        check("搜索无结果：「没有找到策略」", len(pages) == 1,
              [page.get_title() for page in widgets(content, Adw.StatusPage)])
        clear = buttons_with_label(pages[0], _("Clear Filters")) if pages else []
        check("搜索无结果：「清除条件」按钮",
              len(clear) == 1 and clear[0].has_css_class("pill"),
              [button.get_label() for button in clear])
        if clear:
            clear[0].emit("clicked")

    def cleared():
        content = visible_content()
        count = len(domain("cpu").strategies)
        found = cards(content)
        check("清除条件后全部卡片回来",
              len(found) == count, (len(found), count))

    step(0, open_cpu)
    wait_for("打开 CPU 页", lambda: visible_page().get_title() == daemon_("CPU"))
    wait_settle("CPU 页结构")
    step(0, cpu_structure)
    step(0, focus_search)
    step(0, filter_works)
    wait_for("搜索过滤到一张卡片",
             lambda: len(cards(visible_content())) == 1)
    step(0, filtered)
    wait_for("搜索无结果状态页",
             lambda: any(page.get_title() == _("No policies found")
                         for page in widgets(visible_content(),
                                             Adw.StatusPage)))
    step(100, no_hit)
    wait_for("清除条件后卡片恢复", lambda: len(cards(visible_content())) > 1)
    step(0, cleared)


# ---------------------------------------------------------------------------
# 步骤：交互（真实客户端 + mock）
# ---------------------------------------------------------------------------
def steps_interactions():
    def pick_card():
        content = visible_content()
        found = [card for card in cards(content)
                 if accessible_name(card).startswith(daemon_("Interactive first"))]
        check("CPU 页：找到目标策略的卡片", len(found) == 1, len(found))
        if found:
            found[0].set_active(True)

    def card_applied():
        entry = domain("cpu")
        title = _("%s switched to “%s”") % (daemon_("CPU"),
                                            daemon_("Interactive first"))
        check("卡片点按 → 策略切换（action-done）",
              entry.current == "scx_bpfland", entry.current)
        check("卡片点按 → 可撤销的 Toast 文案",
              title in toast_titles(), toast_titles()[-1:])
        toast = last_toast()
        check("卡片点按 → Toast 带「撤销」按钮",
              toast is not None and toast.get_button_label() == _("Undo"),
              toast and toast.get_button_label())
        if toast is not None:
            toast.emit("button-clicked")

    def apply_finished_page():
        content = body(visible_content())
        shown = [spinner for spinner in widgets(content, Adw.Spinner)
                 if spinner.get_mapped()]
        check("切换完成后：进行中的转圈消失、卡片恢复敏感",
              not shown and all(card.get_sensitive() for card in cards(content)),
              (len(shown),
               [card.get_sensitive() for card in cards(content)][:4]))
        check("切换完成后「停用」按钮回来",
              len(buttons_with_label(content, _("Stop"))) == 1,
              [button.get_label() for button in widgets(content, Gtk.Button)])

    def undone():
        entry = domain("cpu")
        check("撤销回到 previous 策略", entry.current == "scx_agent",
              entry.current)
        found = cards(visible_content())
        check("撤销后页面选中项跟随",
              [card.get_active() for card in found].count(True) == 1,
              [card.get_active() for card in found].count(True))
        dismiss_toasts()
        WIN.navigate_overview()

    def change_menu():
        content = body(WIN._overview)
        rows = widgets(content, Gtk.ListBoxRow)
        candidates = [button for row in rows
                      for button in buttons_with_label(row, _("Change"))]
        check("概览里每行都有「更换」按钮", len(candidates) == len(rows),
              (len(candidates), len(rows)))
        cpu_rows = [row for row in rows
                    if widgets(row, Gtk.Label)
                    and widgets(row, Gtk.Label)[0].get_text() == daemon_("CPU")]
        cpu_change = [buttons_with_label(row, _("Change")) for row in cpu_rows]
        cpu_change = [button for group in cpu_change for button in group]
        check("CPU 行的「更换」按钮可用", len(cpu_change) == 1, len(cpu_change))
        if not cpu_change:
            return
        change = cpu_change[0]
        popover = popover_of(change)
        model = popover.get_menu_model()
        entries = menu_entries(model)
        strategies = domain("cpu").strategies
        check("「更换」菜单条目数 = 策略数", len(entries) == len(strategies),
              (len(entries), len(strategies)))
        check("「更换」菜单条目文案取策略显示名",
              [label for _section, label, _action in entries][:2]
              == [daemon_("System agents first"), daemon_("Interactive first")],
              [label for _section, label, _action in entries][:3])
        INTERACT["change"] = change
        INTERACT["pick"] = [action for _section, label, action in entries
                            if label == daemon_("Fewer stalls")][0]
        change.emit("clicked")

    def change_menu_state():
        change = INTERACT["change"]
        popover = popover_of(change)
        items = popover_items(popover)
        marked = [label for label, active in items if active]
        check("「更换」菜单当前项带选中标记且只有一项",
              marked == [daemon_("System agents first")],
              (marked, items[:4]))
        popover.popdown()
        change.activate_action(INTERACT["pick"], None)

    def menu_applied():
        entry = domain("cpu")
        check("菜单激活一项 → apply",
              entry.current == "scx_lavd", entry.current)
        check("菜单切换也发可撤销 Toast",
              _("%s switched to “%s”") % (daemon_("CPU"),
                                          daemon_("Fewer stalls"))
              in toast_titles(), toast_titles()[-1:])
        dismiss_toasts()
        WIN.navigate_to("cpu")

    def stop_strategy():
        stop = buttons_with_label(visible_content(), _("Stop"))
        check("当前策略在运行时给出「停用」按钮", len(stop) == 1, len(stop))
        if stop:
            stop[0].emit("clicked")

    def stopped():
        entry = domain("cpu")
        check("「停用」→ 当前策略回到系统默认",
              entry.current in ("", "none"), entry.current)
        check("「停用」→ Toast 说换成系统默认",
              _("%s switched to “%s”") % (daemon_("CPU"),
                                          daemon_("System default"))
              in toast_titles(), toast_titles()[-1:])
        dismiss_toasts()
        WIN.apply_policy(CPU_PATH, "scx_agent")

    def running_again():
        check("准备：scx_agent 重新运行", domain("cpu").current == "scx_agent",
              domain("cpu").current)
        content = visible_content()
        more = [button for button in widgets(content, Gtk.Button)
                if button.get_icon_name() == "view-more-symbolic"][0]
        entries = menu_entries(popover_of(more).get_menu_model())
        check("更多操作菜单（重启 / 恢复默认 / 启动参数 / 复制等效命令）",
              [label for _section, label, _action in entries]
              == [_("Restart"),
                  _("Restore default (%s)") % daemon_("System default"),
                  _("Launch parameters…"),
                  _("Copy equivalent command")],
              [label for _section, label, _action in entries])
        more.activate_action("res.restart", None)

    def restarted():
        check("「重新启动」→ Toast「已重新启动“X”」",
              _("Restarted “%s”") % daemon_("System agents first")
              in toast_titles(), toast_titles()[-1:])
        dismiss_toasts()
        content = visible_content()
        more = [button for button in widgets(content, Gtk.Button)
                if button.get_icon_name() == "view-more-symbolic"][0]
        more.activate_action("res.restore", None)

    def restored():
        check("「恢复默认」→ 当前策略回到系统默认",
              domain("cpu").current in ("", "none"), domain("cpu").current)
        check("「恢复默认」→ Toast 说换成系统默认",
              _("%s switched to “%s”") % (daemon_("CPU"),
                                          daemon_("System default"))
              in toast_titles(), toast_titles()[-1:])
        dismiss_toasts()
        WIN.apply_policy(CPU_PATH, "scx_agent")

    def open_params():
        check("准备：启动参数前策略在运行", domain("cpu").current == "scx_agent",
              domain("cpu").current)
        content = visible_content()
        more = [button for button in widgets(content, Gtk.Button)
                if button.get_icon_name() == "view-more-symbolic"][0]
        more.activate_action("res.params", None)

    def params_dialog():
        check("启动参数对话框已打开（AdwDialog）",
              DIALOGS and isinstance(DIALOGS[-1], Adw.Dialog), len(DIALOGS))
        dialog = DIALOGS[-1] if DIALOGS else None
        check("启动参数对话框标题", dialog is not None
              and dialog.get_title() == _("Launch parameters"),
              dialog.get_title() if dialog is not None else None)
        rows = widgets(dialog, Adw.EntryRow) if dialog is not None else []
        check("启动参数对话框里有 AdwEntryRow",
              len(rows) == 1 and rows[0].get_title() == _("Parameters"),
              rows and rows[0].get_title())
        gaps = accessibility_gaps(dialog) if dialog is not None else [("none",)]
        detail = []
        if gaps and dialog is not None:
            for widget in walk(dialog):
                if isinstance(widget, A11Y_TYPES) and widget.get_mapped() \
                        and not accessible_name(widget).strip():
                    parent = widget.get_parent()
                    detail.append((GObject.type_name(widget.__gtype__),
                                   list(widget.get_css_classes()),
                                   GObject.type_name(parent.__gtype__)
                                   if parent is not None else None,
                                   widget.get_width(), widget.get_height()))
        check("启动参数对话框控件都有无障碍角色与名称", not gaps,
              detail or gaps)
        if rows:
            rows[0].set_text("-v")
        save = buttons_with_label(dialog, _("Save")) if dialog is not None else []
        check("启动参数对话框有「保存」（suggested-action）",
              len(save) == 1 and save[0].has_css_class("suggested-action"),
              save and save[0].get_label())
        if save:
            save[0].emit("clicked")
        INTERACT["params_dialog"] = dialog

    def params_saved():
        entry = domain("cpu")
        check("保存 → ApplyStrategyWithParams（mock 的当前参数变化）",
              entry.params == ("-v",), entry.params)
        dumped = mock_state()
        check("mock 侧记录到当前参数",
              dumped.get(CPU_PATH, {}).get("CurrentParams") == ["-v"],
              dumped.get(CPU_PATH, {}).get("CurrentParams"))
        check("保存 → Toast「已保存并重新启动」",
              _("Saved and restarted") in toast_titles(), toast_titles()[-1:])
        dismiss_toasts()

    def copy_command():
        content = visible_content()
        more = [button for button in widgets(content, Gtk.Button)
                if button.get_icon_name() == "view-more-symbolic"][0]
        more.activate_action("res.copy", None)

    def copied():
        check("复制等效命令 → Toast 带命令",
              _("Copied %s") % "schedmgr cpu apply scx_agent"
              in toast_titles(), toast_titles()[-1:])
        read_clipboard()

    def clipboard_text():
        check("剪贴板内容 = schedmgr cpu apply <id>",
              CLIPBOARD.get("text") == "schedmgr cpu apply scx_agent",
              CLIPBOARD.get("text"))
        dismiss_toasts()

    step(0, pick_card)
    wait_for("卡片点按后策略切换", lambda: domain("cpu").current == "scx_bpfland")
    wait_for("卡片点按后的 Toast",
             lambda: _("%s switched to “%s”")
             % (daemon_("CPU"), daemon_("Interactive first")) in toast_titles())
    step(100, card_applied)
    wait_for("撤销后回到 previous", lambda: domain("cpu").current == "scx_agent")
    wait_for("撤销后页面选中项跟随",
             lambda: [accessible_name(card)
                      for card in cards(body(visible_content()))
                      if card.get_active()]
             == [accessible_name(card)
                 for card in cards(body(visible_content()))
                 if accessible_name(card).startswith(
                     daemon_("System agents first"))])
    step(100, apply_finished_page)
    wait_for("撤销后资源页恢复",
             lambda: buttons_with_label(body(visible_content()), _("Stop")),
             detail=lambda: ([button.get_label() for button in
                              widgets(visible_content(), Gtk.Button)],
                             WIN.client.pending))
    step(100, undone)
    wait_for("回到概览", lambda: visible_page() is WIN._root)
    def overview_rows_detail():
        rows = widgets(body(WIN._overview), Gtk.ListBoxRow)
        return (WIN.client.pending,
                [[label.get_text() for label in widgets(row, Gtk.Label)][:1]
                 for row in rows],
                [len(buttons_with_label(row, _("Change"))) for row in rows],
                [len(widgets(row, Adw.Spinner)) for row in rows])

    wait_for("切换完成后概览行恢复",
             lambda: all(buttons_with_label(row, _("Change"))
                         for row in widgets(body(WIN._overview), Gtk.ListBoxRow)),
             timeout_ms=2000)
    wait_for("概览行全部给出「更换」按钮",
             lambda: not WIN.client.pending
             and len([button for row in widgets(body(WIN._overview),
                                                Gtk.ListBoxRow)
                      for button in buttons_with_label(row, _("Change"))])
             == len(widgets(body(WIN._overview), Gtk.ListBoxRow)),
             detail=overview_rows_detail)
    wait_settle("概览（交互前）")
    step(0, change_menu)
    wait_for("「更换」菜单弹出",
             lambda: popover_of(INTERACT["change"]).get_mapped())
    step(100, change_menu_state)
    wait_for("菜单里选中的策略生效", lambda: domain("cpu").current == "scx_lavd")
    wait_for("菜单切换的 Toast",
             lambda: _("%s switched to “%s”")
             % (daemon_("CPU"), daemon_("Fewer stalls")) in toast_titles())
    step(100, menu_applied)
    wait_for("回到 CPU 页", lambda: visible_page().get_title() == daemon_("CPU"))
    wait_settle("CPU 页（交互前）")
    wait_for("停用按钮出现",
             lambda: buttons_with_label(visible_content(), _("Stop")),
             detail=lambda: (visible_content().get_visible_child_name(),
                             domain("cpu").current, WIN.client.pending,
                             [button.get_label() for button in
                              widgets(visible_content(), Gtk.Button)]))
    step(0, stop_strategy)
    wait_for("停用后回到系统默认",
             lambda: domain("cpu").current in ("", "none"))
    wait_for("停用的 Toast",
             lambda: _("%s switched to “%s”")
             % (daemon_("CPU"), daemon_("System default")) in toast_titles())
    step(100, stopped)
    wait_for("重新应用 scx_agent", lambda: domain("cpu").current == "scx_agent")
    wait_for("再次运行后页面恢复",
             lambda: buttons_with_label(body(visible_content()), _("Stop")))
    wait_settle("CPU 页（运行中）")
    step(100, running_again)
    wait_for("重新启动的 Toast",
             lambda: _("Restarted “%s”") % daemon_("System agents first")
             in toast_titles())
    step(100, restarted)
    wait_for("恢复默认生效", lambda: domain("cpu").current in ("", "none"))
    wait_for("恢复默认的 Toast",
             lambda: _("%s switched to “%s”")
             % (daemon_("CPU"), daemon_("System default")) in toast_titles())
    step(100, restored)
    wait_for("准备：再次运行 scx_agent",
             lambda: domain("cpu").current == "scx_agent")
    wait_for("参数前页面恢复",
             lambda: buttons_with_label(body(visible_content()), _("Stop")))
    wait_settle("CPU 页（参数前）")
    step(100, open_params)
    wait_for("启动参数对话框打开", lambda: len(DIALOGS) >= 1)
    step(100, params_dialog)
    wait_for("参数写入客户端", lambda: domain("cpu").params == ("-v",))
    wait_for("保存参数的 Toast",
             lambda: _("Saved and restarted") in toast_titles())
    step(100, params_saved)
    step(400, copy_command)
    wait_for("复制命令的 Toast",
             lambda: _("Copied %s") % "schedmgr cpu apply scx_agent"
             in toast_titles())
    step(100, copied)
    wait_for("剪贴板读回", lambda: CLIPBOARD.get("text") is not None,
             detail=lambda: (CLIPBOARD, toast_titles()[-2:]))
    step(100, clipboard_text)


INTERACT = {}


# ---------------------------------------------------------------------------
# 步骤：磁盘页设备行
# ---------------------------------------------------------------------------
def steps_devices():
    def open_io():
        WIN.navigate_to("io")

    def io_structure():
        content = visible_content()
        entry = domain("io")
        check("磁盘页：「应用到哪些磁盘」节标题",
              _("Applies to which disks")
              in label_texts(content, "heading"))
        check("磁盘页：节说明「关闭后，这个磁盘改用自己的调度器」",
              _("Turn one off to give that disk its own scheduler")
              in [label.get_text() for label in widgets(content, Gtk.Label)])
        rows = device_rows(content)
        check("磁盘页：设备行数 = 客户端设备数",
              len(rows) == len(WIN.client.devices),
              (len(rows), len(WIN.client.devices)))
        check("磁盘页：设备行显示型号",
              [label for _row, label in rows] == ["NVMe SSD", "SATA HDD"],
              [label for _row, label in rows])
        sda = row_of_device(content, "SATA HDD")
        nvme = row_of_device(content, "NVMe SSD")
        check("磁盘页：统一的磁盘开关为 ON、自己的调度器为 OFF",
              row_switch(nvme) is not None and row_switch(nvme).get_active()
              and row_switch(sda) is not None
              and not row_switch(sda).get_active(),
              (row_switch(nvme) and row_switch(nvme).get_active(),
               row_switch(sda) and row_switch(sda).get_active()))
        dropdown = row_dropdown(sda)
        check("磁盘页：自己的调度器给出电梯下拉并能读回当前项",
              dropdown is not None
              and dropdown.get_selected_item() is not None
              and dropdown.get_selected_item().get_string() == "mq-deadline",
              dropdown and dropdown.get_selected_item()
              and dropdown.get_selected_item().get_string())
        check("磁盘页：统一策略的磁盘没有电梯下拉",
              row_dropdown(nvme) is None)
        check("磁盘页：开关的无障碍名称",
              accessible_name(row_switch(nvme))
              == _("%s uses the unified policy") % "NVMe SSD",
              accessible_name(row_switch(nvme)))

    def sda_on():
        row = row_of_device(visible_content(), "SATA HDD")
        row_switch(row).emit("state-set", True)

    def sda_on_done():
        state = device_state("sda")
        check("sda 开关 ON → 设备改用统一策略",
              state is not None and (state.current == "scx_io"
                                     or state.current.startswith("iox_")),
              state and state.current)
        check("sda 开关 ON → Toast「已使用统一策略」",
              _("%s now uses the unified policy") % "SATA HDD"
              in toast_titles(), toast_titles()[-1:])
        check("mock 侧 sda 写的是 scx_io",
              mock_state().get(IO_PATH + "/sda", {}).get("RawStrategy")
              == "scx_io",
              mock_state().get(IO_PATH + "/sda", {}).get("RawStrategy"))
        dismiss_toasts()

    def sda_off():
        row = row_of_device(visible_content(), "SATA HDD")
        switch = row_switch(row)
        check("统一策略下 sda 的开关为 ON", switch.get_active())
        switch.emit("state-set", False)

    def sda_off_done():
        state = device_state("sda")
        check("sda 开关 OFF → 改用自己的调度器（默认 mq-deadline）",
              state is not None and state.current == "mq-deadline",
              state and state.current)
        check("sda 开关 OFF → Toast「已改用自己的调度器」",
              _("%s uses its own scheduler") % "SATA HDD"
              in toast_titles(), toast_titles()[-1:])
        content = visible_content()
        row = row_of_device(content, "SATA HDD")
        dropdown = row_dropdown(row)
        check("sda 改用自己的调度器后出现电梯下拉",
              dropdown is not None)
        INTERACT["dropdown"] = dropdown
        dismiss_toasts()

    def sda_kyber():
        dropdown = row_dropdown(row_of_device(visible_content(), "SATA HDD"))
        model = dropdown.get_model()
        for index in range(model.get_n_items()):
            if model.get_item(index).get_string() == "kyber":
                dropdown.set_selected(index)
                return
        check("电梯下拉里有 kyber", False, [model.get_item(i).get_string()
                                            for i in range(model.get_n_items())])

    def sda_kyber_done():
        state = device_state("sda")
        check("下拉选 kyber → 设备改用 kyber",
              state is not None and state.current == "kyber",
              state and state.current)
        check("下拉选 kyber → Toast「已改用 kyber」",
              _("%s now uses %s") % ("SATA HDD", "kyber") in toast_titles(),
              toast_titles()[-1:])
        check("mock 侧 sda 写的是 kyber",
              mock_state().get(IO_PATH + "/sda", {}).get("RawStrategy")
              == "kyber", mock_state().get(IO_PATH + "/sda", {}).get("RawStrategy"))
        toast = last_toast()
        if toast is not None:
            toast.emit("button-clicked")

    def sda_undone():
        state = device_state("sda")
        check("设备切换的撤销恢复原调度器",
              state is not None and state.current == "mq-deadline",
              state and state.current)
        dismiss_toasts()

    def remove_all():
        poke("hotplug-remove", "sda")
        poke("hotplug-remove", "nvme0n1")

    def no_disks():
        content = visible_content()
        pages = [page for page in widgets(content, Adw.StatusPage)
                 if page.get_title() == _("No disks found")]
        check("io 无设备：「未发现磁盘」",
              pages and pages[0].get_title() == _("No disks found"),
              pages and pages[0].get_title())
        check("io 无设备：说明磁盘接入后会出现在这里",
              pages and pages[0].get_description()
              == _("Disks appear here once they are plugged in."),
              pages and pages[0].get_description())

    def restore_devices():
        poke("set-devices",
             "nvme0n1|NVMe SSD|1000000000000|scx_io,"
             "sda|SATA HDD|500000000000|mq-deadline")

    def devices_back():
        check("设备恢复后行数回到两台",
              len(device_rows(visible_content())) == 2,
              len(device_rows(visible_content())))
        WIN.navigate_overview()

    step(0, open_io)
    wait_for("打开磁盘页", lambda: visible_page().get_title() == daemon_("Disk"))
    wait_settle("磁盘页")
    step(0, io_structure)
    step(0, sda_on)
    wait_for("sda 切到统一策略",
             lambda: device_state("sda") is not None
             and (device_state("sda").current == "scx_io"
                  or device_state("sda").current.startswith("iox_")))
    wait_for("sda 统一策略的 Toast",
             lambda: _("%s now uses the unified policy") % "SATA HDD"
             in toast_titles())
    step(100, sda_on_done)
    wait_settle("磁盘页（统一策略）")
    step(100, sda_off)
    wait_for("sda 改用自己的调度器",
             lambda: device_state("sda") is not None
             and device_state("sda").current == "mq-deadline")
    wait_for("sda 自定义调度器的 Toast",
             lambda: _("%s uses its own scheduler") % "SATA HDD"
             in toast_titles())
    step(100, sda_off_done)
    wait_settle("磁盘页（自己的调度器）")
    step(100, sda_kyber)
    wait_for("sda 改用 kyber",
             lambda: device_state("sda") is not None
             and device_state("sda").current == "kyber")
    wait_for("sda 改用 kyber 的 Toast",
             lambda: _("%s now uses %s") % ("SATA HDD", "kyber")
             in toast_titles())
    step(100, sda_kyber_done)
    wait_for("撤销恢复 mq-deadline",
             lambda: device_state("sda") is not None
             and device_state("sda").current == "mq-deadline")
    step(100, sda_undone)
    wait_settle("磁盘页（撤销后）")
    step(0, remove_all)
    wait_for("设备全部移除", lambda: not WIN.client.devices)
    wait_settle("磁盘页（无设备）")
    step(100, no_disks)
    step(0, restore_devices)
    wait_for("设备重新出现", lambda: len(WIN.client.devices) == 2)
    wait_settle("磁盘页（设备恢复）")
    step(100, devices_back)


# ---------------------------------------------------------------------------
# 步骤：连接状态（曾连上后断开）
# ---------------------------------------------------------------------------
def connection_banner():
    box = visible_page().get_child()
    child = box.get_first_child()
    while child is not None:
        if isinstance(child, Adw.Banner):
            return child
        child = child.get_next_sibling()
    return None


def steps_connection_states():
    def vanish():
        poke("vanish")

    def reconnecting():
        check("ready 后断开：客户端进入 reconnecting",
              WIN.client.connection
              == schedmgr_client.CONNECTION_RECONNECTING,
              WIN.client.connection)
        banner = connection_banner()
        check("ready 后断开：横幅「正在重新连接…」",
              banner is not None and banner.get_revealed()
              and banner.get_title().startswith(_("Reconnecting…")),
              banner and banner.get_title())
        insensitive = [content.get_sensitive()
                       for content in WIN._page_content.values()]
        check("ready 后断开：内容区灰显（横幅保持可用）",
              insensitive and not any(insensitive), insensitive)

    def timed_out():
        banner = connection_banner()
        check("8 s 后横幅改成「已断开」",
              banner is not None and banner.get_revealed()
              and banner.get_title() == _("Disconnected"),
              banner and banner.get_title())
        check("「已断开」横幅给出「重试」按钮",
              banner is not None and banner.get_button_label() == _("Retry"),
              banner and banner.get_button_label())
        if banner is not None:
            banner.emit("button-clicked")
        poke_owner("revive")

    def revived():
        check("重试 + revive 后恢复连接",
              WIN.client.connection == schedmgr_client.CONNECTION_CONNECTED
              and WIN.client.ever_connected, WIN.client.connection)
        banner = connection_banner()
        check("恢复后横幅清空", banner is None or not banner.get_revealed(),
              banner and banner.get_title())
        check("恢复后保留原有数据（CPU 仍是 scx_agent）",
              domain("cpu").current == "scx_agent", domain("cpu").current)
        check("恢复后侧栏仍有四项", len(sidebar_titles()) == 4,
              sidebar_titles())
        check("恢复后内容区重新可用",
              all(content.get_sensitive()
                  for content in WIN._page_content.values()))

    step(0, vanish)
    wait_for("vanish 后客户端报告 reconnecting",
             lambda: WIN.client.connection
             == schedmgr_client.CONNECTION_RECONNECTING or
             WIN.client.connection == schedmgr_client.CONNECTION_DISCONNECTED,
             timeout_ms=10000)
    wait_settle("断开横幅")
    step(100, reconnecting)
    # 客户端在 8 s 后把横幅改成“已断开”
    step(9000, timed_out)
    wait_for("revive 后重新连上",
             lambda: WIN.client.connection
             == schedmgr_client.CONNECTION_CONNECTED
             and WIN.client.ever_connected, timeout_ms=15000)
    wait_settle("重连后")
    step(100, revived)


# ---------------------------------------------------------------------------
# 步骤：CPU 不可用
# ---------------------------------------------------------------------------
def steps_unavailable():
    def disable_cpu():
        poke("set-available", "cpu false")

    def cpu_unavailable():
        check("CPU 不可用：客户端标记 available=False",
              domain("cpu").available is False, domain("cpu").available)
        WIN.navigate_to("cpu")

    def cpu_status_page():
        content = visible_content()
        pages = widgets(content, Adw.StatusPage)
        check("CPU 不可用：资源页换成状态页",
              pages and content.get_visible_child_name() == "status",
              content.get_visible_child_name())
        check("CPU 不可用：标题「此内核不能更换 CPU 策略」",
              pages and pages[0].get_title()
              == _("This kernel can't change the %s policy") % daemon_("CPU"),
              pages and pages[0].get_title())
        expected = _("%s. The fair default scheduler stays in use; page "
                     "cache and disk policies are not affected.") % daemon_(
                         "sched_ext is not enabled in this kernel")
        check("CPU 不可用：说明取守护进程文案并补一句影响范围",
              pages and pages[0].get_description() == expected,
              (pages and pages[0].get_description(), expected))
        WIN.navigate_overview()

    def overview_without_cpu():
        content = body(WIN._overview)
        rows = widgets(content, Gtk.ListBoxRow)
        check("CPU 不可用：概览保留 CPU 所在的行（仍是三行）",
              len(rows) == 3, len(rows))
        if len(rows) != 3:
            return
        cpu_row = rows[0]
        labels = [label.get_text() for label in widgets(cpu_row, Gtk.Label)]
        check("CPU 不可用：行里域名仍是 CPU、策略名写「系统默认」",
              labels[:2] == [daemon_("CPU"), _("System default")], labels[:3])
        check("CPU 不可用：行说明是固定的 sched_ext 文案",
              labels[2:3] == [_("sched_ext is not enabled on this kernel; "
                                "policies cannot be changed yet.")],
              labels[2:3])
        check("CPU 不可用：行里没有「更换」按钮",
              not buttons_with_label(cpu_row, _("Change")),
              [button.get_label() for button in widgets(cpu_row, Gtk.Button)])
        preview = [button for button in widgets(cpu_row, Gtk.Button)
                   if button.get_label() is None]
        check("CPU 不可用：示意图框保留（画系统默认的图）",
              len(preview) == 1 and len(diagram_widgets(preview[0])) == 1,
              preview and [GObject.type_name(widget.__gtype__)
                           for widget in widgets(preview[0], Gtk.Widget)])
        check("CPU 不可用：侧栏该域的尾部值显示「系统默认」",
              sidebar_value(sidebar_items()[1]) == _("System default"),
              sidebar_value(sidebar_items()[1]))
        subtitle = first_label(content, "body")
        expected = _("%s use the system default.") % daemon_("CPU")
        check("CPU 不可用：概览副标题列出 CPU 使用系统默认",
              subtitle is not None and subtitle.get_text() == expected,
              (subtitle and subtitle.get_text(), expected))
        headline = first_label(content, "title-1")
        expected_headline = _n("%d resource class switched policy",
                               "%d resource classes switched policy", 2) % 2
        check("CPU 不可用：概览大标题只计仍在运行的两资源类",
              headline is not None and headline.get_text() == expected_headline,
              headline and headline.get_text())

    def enable_cpu():
        poke("set-available", "cpu true")

    def cpu_back():
        check("CPU 恢复可用", domain("cpu").available is True)
        check("CPU 恢复后概览行回到三行",
              len(widgets(WIN._overview, Gtk.ListBoxRow)) == 3,
              len(widgets(WIN._overview, Gtk.ListBoxRow)))

    step(0, disable_cpu)
    wait_for("CPU 变为不可用", lambda: domain("cpu").available is False)
    step(100, cpu_unavailable)
    wait_for("CPU 资源页显示状态页",
             lambda: widgets(visible_content(), Adw.StatusPage))
    wait_settle("CPU 不可用状态页")
    step(100, cpu_status_page)
    wait_for("回到概览", lambda: visible_page() is WIN._root)
    wait_settle("概览（CPU 不可用）")
    step(100, overview_without_cpu)
    step(0, enable_cpu)
    wait_for("CPU 恢复可用", lambda: domain("cpu").available is True)
    wait_settle("概览（CPU 恢复）")
    step(100, cpu_back)


# ---------------------------------------------------------------------------
# 步骤：切换失败
# ---------------------------------------------------------------------------
def steps_failure():
    def fail_apply():
        INTERACT["toasts"] = len(TOASTS)
        poke("fail-next", "scx_lavd")
        WIN.apply_policy(CPU_PATH, "scx_lavd")

    def failed():
        check("切换失败：失败横幅出现",
              WIN.failure_banner.visible, WIN.failure_banner.title)
        expected = _("Couldn't switch to “%s”, restored “%s”") % (
            daemon_("Fewer stalls"), daemon_("System agents first"))
        check("失败横幅文案带目标策略与已恢复的策略",
              WIN.failure_banner.title == expected,
              (WIN.failure_banner.title, expected))
        check("失败横幅的按钮是「详情」",
              WIN.failure_banner.detail_label == _("Details"),
              WIN.failure_banner.detail_label)
        check("失败横幅在页面上可见",
              any(banner.get_revealed()
                  for banner in widgets(visible_page(), Adw.Banner)))
        check("失败后策略保持原样", domain("cpu").current == "scx_agent",
              domain("cpu").current)
        check("失败只走横幅与「详情」，不再弹 Toast",
              len(TOASTS) == INTERACT.get("toasts"), toast_titles()[-2:])
        banner = [banner for banner in widgets(visible_page(), Adw.Banner)
                  if banner.get_revealed() and banner.get_button_label()
                  == _("Details")]
        check("失败横幅挂上了「详情」按钮", len(banner) == 1)
        if banner:
            banner[0].emit("button-clicked")

    def failure_dialog():
        dialog = DIALOGS[-1] if DIALOGS else None
        check("「详情」→ 对话框「切换失败」",
              dialog is not None and dialog.get_title() == _("Switch Failed"),
              dialog and dialog.get_title())
        texts = [label.get_text() for label in widgets(dialog, Gtk.Label)] \
            if dialog is not None else []
        check("失败对话框说明系统已恢复原策略",
              _("The new policy didn't start, so the system restored the "
                "previous one.") in texts, texts[:3])
        check("失败对话框给出守护进程原因",
              any("simulated confirmation failure" in text for text in texts),
              texts)
        copy = buttons_with_label(dialog, _("Copy Log")) if dialog else []
        check("失败对话框有「复制日志」（suggested-action）",
              len(copy) == 1 and copy[0].has_css_class("suggested-action"))
        if dialog is not None:
            dialog.close()
        WIN.failure_banner.clear()

    def cleared():
        check("关闭对话框并清除失败横幅后横幅消失",
              not WIN.failure_banner.visible)
        dismiss_toasts()

    step(0, fail_apply)
    wait_for("失败横幅出现", lambda: WIN.failure_banner.visible, timeout_ms=12000)
    wait_settle("失败横幅")
    step(100, failed)
    wait_for("切换失败对话框打开", lambda: len(DIALOGS) >= 2)
    step(100, failure_dialog)
    step(100, cleared)


# ---------------------------------------------------------------------------
# 步骤：策略少于 7 种时不给搜索与用途筛选
# ---------------------------------------------------------------------------
def steps_small_catalog():
    def add_domain():
        poke("add-domain", "gpu|GPU|gpx_share,nex_fq")
        WIN.client.reconnect()

    def added():
        entry = domain("gpu")
        check("新增的资源类型出现在侧栏与客户端里",
              entry is not None and len(entry.strategies) == 2
              and len(sidebar_titles()) == 5,
              (entry is not None and len(entry.strategies),
               sidebar_titles()))
        WIN.navigate_to("gpu")

    def small_page():
        content = visible_content()
        check("策略数 ≤ 6 时没有搜索框",
              not content._search.get_visible(),
              content._search.get_visible())
        check("策略数 ≤ 6 时没有用途下拉",
              not content._purpose_dd.get_visible(),
              content._purpose_dd.get_visible())
        check("策略数 ≤ 6 时卡片数 = 策略数",
              len(cards(content)) == 2, len(cards(content)))
        check("小目录页的页头标题是域标题",
              header_title(visible_page()) == daemon_("GPU"),
              header_title(visible_page()))
        WIN.navigate_overview()

    step(0, add_domain)
    wait_for("新增资源类型后客户端就绪",
             lambda: domain("gpu") is not None
             and WIN.client.ever_connected
             and not any(entry.loading for entry in WIN.client.domains),
             timeout_ms=15000)
    wait_settle("新增资源类型后")
    step(100, added)
    wait_for("打开小目录页",
             lambda: visible_page().get_title() == daemon_("GPU"))
    wait_settle("小目录页")
    step(100, small_page)
    wait_for("回到概览（小目录之后）",
             lambda: visible_page() is WIN._root)


# ---------------------------------------------------------------------------
# 步骤：自动模式（自动带场景 / 手动 / 自动关闭）
# ---------------------------------------------------------------------------
def steps_auto_mode():
    """三种模式状态下的模式行与「切回自动」。

    mock 默认与 sim 后端一致（AutoEnabled=false、Scene=""、三域 manual），
    三种状态全靠 Mock1.PokeEvent 的 auto / scene / mode 注入构造：先打开
    自动并给一个主导场景，再把三域切成 auto；随后把三域切回 manual（自动
    仍开着，于是出现「切回自动」）；最后关掉自动总开关（模式行回到手动，
    并多一行“自动模式已在配置里关闭”）。收尾恢复默认三态，后面的步骤照
    旧跑在 AutoEnabled=false 上。
    """
    SCENE = "game"

    def modes():
        return {entry.kind: entry.mode for entry in WIN.client.domains}

    def check_page(kind):
        content = visible_content()
        label = content._mode_label
        check("%s 页：模式行「%s」" % (kind, EXPECT["text"]),
              label is not None and label.get_text() == EXPECT["text"],
              label and label.get_text())
        button = content._auto_button
        check("%s 页：%s「切回自动」" % (kind, "有" if EXPECT["button"]
                                       else "没有"),
              (button is not None) == EXPECT["button"],
              button and button.get_label())
        note = content._auto_note
        if EXPECT["note"]:
            check("%s 页：说明自动模式已在配置里关闭" % kind,
                  note is not None and note.get_text() == EXPECT["note"],
                  note and note.get_text())
        else:
            check("%s 页：没有自动模式关闭的说明" % kind, note is None,
                  note and note.get_text())

    def each_page(callback):
        for kind in KINDS:
            step(0, lambda kind=kind: WIN.navigate_to(kind))
            wait_for("%s 页：切换到 %s 页" % (kind, kind),
                     lambda kind=kind: visible_page().get_title()
                     == daemon_(PAGE_TITLES[kind]), timeout_ms=6000)
            step(100, lambda kind=kind: callback(kind))
            step(0, lambda: WIN.navigate_overview())

    def use_auto():
        content = visible_content()
        check("切回自动：按钮在 CPU 页上可点",
              content._auto_button is not None
              and content._auto_button.get_sensitive())
        if content._auto_button is not None:
            content._auto_button.emit("clicked")

    EXPECT = {"text": "", "button": False, "note": ""}

    def set_expect(text, button, note):
        EXPECT.update(text=text, button=button, note=note)

    # 1. 自动 + 场景
    step(0, lambda: poke("auto", "on"))
    step(0, lambda: poke("scene", SCENE))
    step(0, lambda: poke("mode", "all auto"))
    wait_for("三域都报告 auto",
             lambda: all(mode == "auto" for mode in modes().values()), detail=modes)
    step(0, lambda: set_expect(daemon_("auto · scene: %s") % SCENE, False, ""))
    each_page(check_page)

    # 2. 手动（自动仍开着）→ 「切回自动」把某一个域交还给映射
    step(0, lambda: poke("mode", "all manual"))
    wait_for("三域都报告 manual",
             lambda: all(mode == "manual" for mode in modes().values()),
             detail=modes)
    step(0, lambda: set_expect(daemon_("manual"), True, ""))
    each_page(check_page)
    step(0, lambda: WIN.navigate_to("cpu"))
    wait_for("手动状态回到 CPU 页",
             lambda: visible_page().get_title() == daemon_(PAGE_TITLES["cpu"]))
    step(100, use_auto)
    wait_for("UseAuto 后 CPU 域回到 auto", lambda: domain("cpu").mode == "auto",
             detail=lambda: domain("cpu").mode)
    step(100, lambda: check(
        "UseAuto 后 CPU 页的模式行是自动 + 场景",
        visible_content()._mode_label is not None
        and visible_content()._mode_label.get_text()
        == daemon_("auto · scene: %s") % SCENE,
        visible_content()._mode_label
        and visible_content()._mode_label.get_text()))
    step(0, lambda: check(
        "UseAuto 成功 → Toast「已切回自动」",
        _("Switched back to automatic") in toast_titles(),
        toast_titles()[-1:]))
    step(0, lambda: check(
        "UseAuto 后 mock 侧记录 CPU 域 Mode=auto",
        mock_state().get(CPU_PATH, {}).get("Mode") == "auto",
        mock_state().get(CPU_PATH, {}).get("Mode")))
    step(0, dismiss_toasts)
    step(0, lambda: poke("mode", "cpu manual"))
    wait_for("CPU 域切回 manual", lambda: domain("cpu").mode == "manual",
             detail=lambda: domain("cpu").mode)

    # 3. 自动在配置里关闭
    step(0, lambda: poke("auto", "off"))
    wait_for("关闭自动后三域都报告 manual",
             lambda: all(mode == "manual" for mode in modes().values()),
             detail=modes)
    step(0, lambda: set_expect(
        daemon_("manual"), False,
        _("Automatic mode is disabled in the configuration "
          "([Auto] Enable=false).")))
    each_page(check_page)

    # 收尾：场景清空，三域停在 manual（与 mock 默认世界一致）
    step(0, lambda: poke("scene", "-"))
    step(0, lambda: poke("mode", "all manual"))
    step(0, lambda: check("收尾后 AutoEnabled 仍是 false",
                          WIN.client.auto_enabled is False,
                          WIN.client.auto_enabled))
    step(0, lambda: check("收尾后 Scene 是空串", WIN.client.scene == "",
                          WIN.client.scene))
    step(0, lambda: WIN.navigate_to("cpu"))
    wait_for("收尾后回到 CPU 页",
             lambda: visible_page().get_title() == daemon_(PAGE_TITLES["cpu"]))


# ---------------------------------------------------------------------------
# 步骤：无障碍与示意图
# ---------------------------------------------------------------------------
def steps_accessibility():
    def page_a11y(kind):
        def run():
            content = visible_content() if kind != "overview" else WIN._overview
            gaps = accessibility_gaps(content)
            check("%s 页：交互控件都有无障碍角色与名称" % kind, not gaps,
                  gaps[:5])

        return run

    def diagrams(kind):
        def run():
            content = visible_content() if kind != "overview" else WIN._overview
            found = diagram_widgets(content)
            check("%s 页：有示意图控件" % kind, bool(found), len(found))
            prefix = _("Diagram: %s") % ""
            wrong = []
            for widget in found:
                role = widget.get_accessible_role().value_nick
                intended = ACCESSIBLE_ROLES.get(widget)
                name = accessible_name(widget)
                if widget.caption:
                    if intended != Gtk.AccessibleRole.IMG \
                            or not name.startswith(prefix) or role not in ("img",
                                                                         "label"):
                        wrong.append((widget.key, role, intended, name[:20]))
                elif not name:
                    wrong.append((widget.key, role, intended, name[:20]))
            check("%s 页：有图的示意图角色 IMG、名称以「%s」开头" % (kind, prefix),
                  bool(found) and not wrong, wrong[:3])

        return run

    def open_page(kind):
        def run():
            if kind == "overview":
                WIN.navigate_overview()
            else:
                WIN.navigate_to(kind)

        return run

    for kind in ("overview",) + KINDS:
        step(0, open_page(kind))
        if kind == "overview":
            wait_for("回到概览（无障碍）", lambda: visible_page() is WIN._root)
        else:
            wait_for("打开 %s 页（无障碍）" % kind,
                     lambda kind=kind: domain(kind) is not None
                     and visible_page().get_title() == daemon_(PAGE_TITLES[kind]))
        wait_settle("无障碍检查 %s" % kind)
        step(0, page_a11y(kind))
        step(0, diagrams(kind))


# ---------------------------------------------------------------------------
# 步骤：布局矩阵（两种尺寸 × 两种主题 × 四个页面）
# ---------------------------------------------------------------------------
SIZES = ((1000, 700), (640, 480))
THEMES = ((Adw.ColorScheme.FORCE_LIGHT, "light"),
          (Adw.ColorScheme.FORCE_DARK, "dark"))


def resize_step(width, height):
    def run():
        WIN.set_default_size(width, height)

    return run


def expect_size(width, height):
    def predicate():
        # 无窗口管理器时 GTK 把 CSD 阴影从请求尺寸里扣掉（实测差 10），
        # 内容的自然尺寸也可能让窗口略大：允许一点余量，超出说明缩不到目标
        return (width - 30 <= WIN.get_width() <= width
                and height - 30 <= WIN.get_height() <= height)

    return predicate


def layout_page(width, height, theme, kind):
    def run():
        content = visible_content() if kind != "overview" else WIN._overview
        label = "%d×%d %s %s（实测 %d×%d）" % (
            width, height, theme, kind, WIN.get_width(), WIN.get_height())
        overflow = label_overflow()
        check("布局 %s：没有标签溢出" % label, not overflow, overflow[:4])
        suggested = [widget for widget in walk(content)
                     if widget.has_css_class("suggested-action")
                     and widget.get_mapped()]
        check("布局 %s：最多一个 suggested-action" % label,
              len(suggested) <= 1,
              [getattr(widget, "get_label", lambda: None)()
               for widget in suggested])

    return run


def steps_layout():
    def open_page(kind):
        def run():
            if kind == "overview":
                WIN.navigate_overview()
            else:
                WIN.navigate_to(kind)

        return run

    for width, height in SIZES:
        for scheme, theme in THEMES:
            def apply_theme(scheme=scheme, theme=theme):
                Adw.StyleManager.get_default().set_color_scheme(scheme)
                check("主题切换到 %s" % theme,
                      Adw.StyleManager.get_default().get_dark()
                      == (scheme == Adw.ColorScheme.FORCE_DARK),
                      Adw.StyleManager.get_default().get_dark())

            step(0, resize_step(width, height))
            wait_for("窗口尺寸 %d×%d" % (width, height),
                     expect_size(width, height), timeout_ms=6000)
            step(50, apply_theme)
            for kind in ("overview",) + KINDS:
                step(0, open_page(kind))
                if kind == "overview":
                    wait_for("布局：回到概览", lambda: visible_page() is WIN._root)
                else:
                    wait_for("布局：打开 %s" % kind,
                             lambda kind=kind: visible_page().get_title()
                             == daemon_(PAGE_TITLES[kind]), timeout_ms=6000)
                wait_settle("布局 %d×%d %s %s" % (width, height, theme, kind))
                step(0, layout_page(width, height, theme, kind))


    def restore():
        WIN.set_default_size(1000, 700)
        Adw.StyleManager.get_default().set_color_scheme(
            Adw.ColorScheme.DEFAULT)
        WIN.navigate_to("cpu")

    step(0, restore)
    wait_for("恢复默认尺寸", expect_size(1000, 700), timeout_ms=6000)


# ---------------------------------------------------------------------------
# 步骤：快捷键 <Control>f
# ---------------------------------------------------------------------------
def steps_shortcut():
    def press():
        controllers = WIN.observe_controllers()
        trigger_strings = []
        target = None
        for index in range(controllers.get_n_items()):
            controller = controllers.get_item(index)
            if not isinstance(controller, Gtk.ShortcutController):
                continue
            for position in range(controller.get_n_items()):
                shortcut = controller.get_item(position)
                trigger = shortcut.get_trigger()
                text = trigger.to_string() if trigger is not None else ""
                trigger_strings.append(text)
                if text == "<Control>f":
                    target = shortcut
        check("窗口装有 <Control>f 快捷键",
              target is not None and "<Control>f" in trigger_strings,
              trigger_strings)
        if target is None:
            return
        activated = target.get_action().activate(
            Gtk.ShortcutActionFlags.EXCLUSIVE, WIN, None)
        check("合成 <Control>f 得到处理（返回 True）", activated is True,
              activated)

    def focused():
        content = visible_content()
        check("<Control>f 后焦点落到搜索框",
              focus_within(content._search),
              type(WIN.get_focus()).__name__ if WIN.get_focus() else None)

    wait_for("快捷键前搜索框就位",
             lambda: visible_content()._search.get_mapped()
             and visible_content()._search.get_visible())
    step(0, press)
    step(300, focused)


# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------
def build_steps():
    steps_connecting()
    steps_structure()
    steps_navigation()
    steps_resource_structure()
    steps_interactions()
    steps_devices()
    steps_connection_states()
    steps_unavailable()
    steps_failure()
    steps_small_catalog()
    steps_auto_mode()
    steps_accessibility()
    steps_layout()
    steps_shortcut()


def install_accessible_recorder():
    """记下应用给出的无障碍名称与示意图角色。

    GTK 这一代从 PyGObject 读不回 AT-SPI 名称，角色读回也不稳定（重建过的
    页面里示意图会读成 label），所以名称靠 ``update_property`` 的记录回退，
    示意图角色在 ``Diagram`` 设完的那一刻记下来再比对。
    """
    import widgets.diagram as diagram_module

    original_sync = diagram_module.Diagram._sync_accessible

    def sync_accessible(self):
        original_sync(self)
        ACCESSIBLE_ROLES[self] = self.get_accessible_role()

    diagram_module.Diagram._sync_accessible = sync_accessible

    original = Gtk.Widget.update_property

    def update_property(widget, properties, values):
        for prop, value in zip(properties, values):
            if prop == Gtk.AccessibleProperty.LABEL:
                ACCESSIBLE_LABELS.setdefault(widget, value)
            elif prop == Gtk.AccessibleProperty.DESCRIPTION:
                ACCESSIBLE_DESCRIPTIONS.setdefault(widget, value)
        return original(widget, properties, values)

    Gtk.Widget.update_property = update_property


def main():
    global APP, CONN, BROKER, SERVER, TMPDIR
    TMPDIR = tempfile.mkdtemp(prefix="schedmgr-uitest-")
    try:
        address, CONN, BROKER, SERVER = uisnap.start_private_bus(TMPDIR)
        os.environ["KLEINIA_SCHEDMGR_ADDRESS"] = address
        install_accessible_recorder()

        APP = Adw.Application(application_id="io.kleinia.SchedMgr.UITest",
                              flags=Gio.ApplicationFlags.NON_UNIQUE)

        def on_activate(app):
            global WIN
            WIN = window_mod.SchedMgrWindow(app, Gio.BusType.SESSION)
            CONNECT["created_at"] = time.monotonic()
            spinners = widgets(WIN._overview, Adw.Spinner)
            loading = [label for label in widgets(WIN._overview, Gtk.Label)
                       if label.get_text() == _("Loading…")]
            CONNECT["spinner_hidden_at_start"] = (
                bool(spinners) and not spinners[0].get_visible()
                and bool(loading) and not loading[0].get_visible())
            CONNECT["spinner_start"] = [spinner.get_visible()
                                        for spinner in spinners]
            app.add_window(WIN)
            WIN.present()
            install_hooks()
            build_steps()
            GLib.timeout_add(50, _run_next_step)

        APP.connect("activate", on_activate)
        APP.run([])
    except uisnap.SnapError as error:
        print("uitest: error: %s" % error, file=sys.stderr, flush=True)
        print("RESULT: PASS=%d FAIL=%d" % (PASS, FAIL + 1), flush=True)
        return 2
    finally:
        stop_mock()
        if MOCK_LOG is not None:
            try:
                MOCK_LOG.flush()
                MOCK_LOG.seek(0)
                tail = MOCK_LOG.read()[-1500:]
                if tail.strip():
                    print("--- mock-schedmgrd 日志尾部 ---", flush=True)
                    print(tail, flush=True)
            except Exception:
                pass
            MOCK_LOG.close()
        if CONN is not None:
            CONN.close()
        if BROKER is not None and BROKER.poll() is None:
            BROKER.kill()
        if SERVER is not None:
            SERVER.close()
    print("uitest 退出码 rc=%d" % (0 if FAIL == 0 else 1), flush=True)
    return 0 if FAIL == 0 else 1


TMPDIR = None

if __name__ == "__main__":
    sys.exit(main())
