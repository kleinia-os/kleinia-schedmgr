#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""window.py — io.kleinia.SchedMgr 主窗口。

结构：``Adw.ApplicationWindow → AdwToastOverlay →
AdwNavigationSplitView``。

  * 侧栏是 ``AdwNavigationPage``：``AdwHeaderBar``（应用名 + 主菜单）+
    ``AdwSidebar``。侧栏只有两项来源：概览，以及客户端报告的每个域
    （副标题是当前策略显示名，未运行写“系统默认”）。窗口宽度不超过
    720sp 时折叠，内容页头栏自动出现回到侧栏的按钮。
  * 内容是 ``AdwNavigationView``，任何时刻只有一页：概览是根页，资源页按需
    ``page_for()`` 创建并缓存，翻页一律 ``replace()``，因此宽窗口下
    资源页没有返回箭头；快速连点时，正在移出动画里的页不会被重复加入。

每个页面都由 :meth:`SchedMgrWindow.make_page` 组装成
``Box[AdwHeaderBar][连接横幅][失败横幅][页面内容]``；两条横幅都绑定到
窗口持有的 :class:`kleinia_ui.connection.BannerState`，翻页时状态不丢。
失败横幅占满内容面板，关闭按钮叠在右端。

连接状态：客户端连接中时页面显示加载态；从未连上就断开时概览给出
“调度服务没有运行”和“启动服务”；连上后断开时显示“正在重新连接…”，
8 秒后仍未恢复则改成“已断开”加“重试”，期间旧数据灰显。

窗口对外的接口供资源页使用：``client``、``show_toast()``、
``connection_banner`` / ``failure_banner``、``make_page()``、
``navigate_to()`` / ``navigate_overview()``、``page_for()``、
``apply_policy()``。``page_for()`` 从 ``pages.resource.build_content()``
取页面主体，资源页只需实现该函数并自行监听客户端信号。
"""

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gdk, Gio, GLib, GObject, Gtk, Pango  # noqa: E402

from i18n import _  # noqa: E402

import kleinia_ui.connection  # noqa: E402
import present  # noqa: E402
import schedmgr_client  # noqa: E402
from kleinia_ui.connection import BannerState  # noqa: E402
from pages import overview  # noqa: E402

APP_ID = "io.kleinia.SchedMgr"

RECONNECT_TIMEOUT_SECONDS = 8

# 侧栏初始宽度：1000 宽窗口下恰好 268，英文尾部值「Look first, then keep」
# 才放得下（260 时会截断 3px）
SIDEBAR_WIDTH = 268

# 窗口级样式：卡片去掉按钮与栅格自带的 3px 内边距（内容按 12 的内边距
# 对齐），选中卡保持卡片底色并加 2px 强调色描边，失败横幅在右端给关闭
# 按钮留出空隙。颜色只引用主题命名色。
WINDOW_CSS = """
banner.failure-banner {
  padding-right: 42px;
}

label.policy-id {
  font-family: var(--monospace-font-family);
}

button.card {
  padding: 0;
}

flowbox > flowboxchild {
  padding: 0;
}

button.stop-pill {
  border-radius: 9999px;
}

button.card:checked {
  background-color: var(--card-bg-color);
  background-image: none;
  box-shadow: 0 0 0 2px @accent_color;
}
"""


class SchedMgrWindow(Adw.ApplicationWindow):
    __gtype_name__ = "SchedMgrWindow"

    def __init__(self, app, bus_type):
        super().__init__(application=app)
        self.set_title(_("Kleinia Sched Manager"))
        self.set_default_size(1000, 700)

        self.client = schedmgr_client.SchedMgrClient(bus_type)
        self.connection_banner = BannerState()
        self.failure_banner = BannerState()

        self._failure_reason = ""
        self._pages = {}
        self._page_content = {}
        self._sidebar_domains = []
        self._actions = {}
        self._starting = False
        self._initial_kind = None
        self._reconnect_timeout = 0
        self._mapped = False
        self._pending_page = None

        self._install_css()

        self._toasts = Adw.ToastOverlay()
        self.set_content(self._toasts)

        self._split = Adw.NavigationSplitView()
        self._split.set_sidebar_width_fraction(0.268)
        self._split.set_min_sidebar_width(SIDEBAR_WIDTH)
        self._split.set_max_sidebar_width(280)
        self._split.set_sidebar_width_unit(Adw.LengthUnit.PX)
        breakpoint = Adw.Breakpoint.new(
            Adw.BreakpointCondition.parse("max-width: 720sp"))
        breakpoint.add_setter(self._split, "collapsed", True)
        self.add_breakpoint(breakpoint)

        self._sidebar = Adw.Sidebar()
        self._sidebar.set_mode(Adw.SidebarMode.SIDEBAR)
        self._sidebar.connect("activated", self._on_sidebar_activated)
        self._build_sidebar_page()

        self._nav = Adw.NavigationView()
        self._overview = overview.build(self)
        self._root = self.make_page(_("Overview"), self._overview)
        self._nav.add(self._root)
        content_page = Adw.NavigationPage(title=_("Overview"))
        content_page.set_child(self._nav)
        self._split.set_content(content_page)

        self._toasts.set_child(self._split)
        self._install_window_actions()
        self._install_shortcuts()

        self._nav.connect("notify::visible-page",
                          self._on_visible_page_changed)
        self.client.connect("ready", self._on_ready)
        self.client.connect("connection-changed", self._on_connection_changed)
        self.client.connect("domains-changed", self._on_domains_changed)
        self.client.connect("domain-changed", self._on_domain_changed)
        self.client.connect("strategy-failed", self._on_strategy_failed)
        self.client.connect("action-done", self._on_action_done)
        self.client.connect("action-error", self._on_action_error)

        self._rebuild_sidebar()
        self._on_connection_changed(self.client, self.client.connection)
        self.connect("map", self._on_map)

    def _on_map(self, _window):
        if self._mapped:
            return
        self._mapped = True
        GLib.idle_add(self._show_initial_page)

    def _show_initial_page(self):
        if self._split.get_collapsed():
            self._split.set_show_content(True)
        return GLib.SOURCE_REMOVE

    def _install_css(self):
        """安装窗口级样式（选中卡描边、失败横幅的关闭按钮空隙）。"""
        display = Gdk.Display.get_default()
        if display is None:
            return
        provider = Gtk.CssProvider()
        provider.load_from_data(WINDOW_CSS.encode("utf-8"))
        Gtk.StyleContext.add_provider_for_display(
            display, provider, Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION)

    # ------------------------------------------------------------------
    # 页面组装（资源页也用这个）
    # ------------------------------------------------------------------
    def make_page(self, title, content):
        """创建带页头与两条横幅的 ``AdwNavigationPage``。"""
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title=title))
        box.append(header)

        connection_banner = Adw.Banner()
        kleinia_ui.connection.bind_connection_banner(
            connection_banner, self.connection_banner)
        box.append(connection_banner)

        failure_banner = Adw.Banner(hexpand=True)
        failure_banner.add_css_class("failure-banner")
        kleinia_ui.connection.bind_failure_banner(
            failure_banner, self.failure_banner)
        dismiss = Gtk.Button(icon_name="window-close-symbolic",
                             css_classes=["flat"],
                             halign=Gtk.Align.END,
                             valign=Gtk.Align.CENTER,
                             tooltip_text=_("Dismiss"))
        dismiss.update_property([Gtk.AccessibleProperty.LABEL], [_("Dismiss")])
        dismiss.set_margin_end(6)
        dismiss.connect("clicked", lambda _button: self.failure_banner.clear())
        self.failure_banner.bind_property("visible", dismiss, "visible",
                                          GObject.BindingFlags.SYNC_CREATE)
        failure_area = Gtk.Overlay(child=failure_banner)
        failure_area.add_overlay(dismiss)
        box.append(failure_area)

        content.set_vexpand(True)
        box.append(content)

        page = Adw.NavigationPage(title=title)
        page.set_child(box)
        page.connect("unmap", self._on_page_unmap)
        self._page_content[page] = content
        return page

    def page_for(self, domain):
        """按域取资源页（惰性创建并缓存）。"""
        page = self._pages.get(domain.path)
        if page is None:
            from pages import resource
            content = resource.build_content(self, domain)
            page = self.make_page(domain.title, content)
            self._pages[domain.path] = page
        return page

    # ------------------------------------------------------------------
    # 导航
    # ------------------------------------------------------------------
    def navigate_to(self, path):
        """按域对象路径或域类型打开资源页。"""
        domain = self._find_domain(path)
        if domain is None:
            return
        self._present(self.page_for(domain))
        if self._split.get_collapsed():
            self._split.set_show_content(True)
        self._sync_sidebar_selection()

    def navigate_overview(self):
        self._present(self._root)
        if self._split.get_collapsed():
            self._split.set_show_content(True)
        self._sync_sidebar_selection()

    def _present(self, page):
        """把 ``page`` 换成内容区唯一的一页。

        ``AdwNavigationView.replace()`` 用给定的页整栈替换，不能加入仍属于
        视图的页：页正在播放移出动画时还是视图的一部分，此时记下目标页，
        等它被移除、收到 ``unmap`` 后再切，快速连点不会抛错。
        """
        if self._nav.get_visible_page() is page:
            self._pending_page = None
            return
        if page.get_ancestor(Adw.NavigationView) is not None:
            self._pending_page = page
            return
        self._pending_page = None
        self._nav.replace([page])

    def _on_page_unmap(self, page):
        if self._pending_page is page:
            GLib.idle_add(self._present_idle, page)

    def _present_idle(self, page):
        if self._pending_page is page:
            self._pending_page = None
        if (self._nav.get_visible_page() is not page
                and page.get_ancestor(Adw.NavigationView) is None):
            self._nav.replace([page])
        self._sync_sidebar_selection()
        return GLib.SOURCE_REMOVE

    def show_page(self, kind):
        """``--page KIND``：客户端就绪后打开该类型的资源页。"""
        if self.client.ever_connected:
            self.navigate_to(kind)
        else:
            self._initial_kind = kind

    def _find_domain(self, key):
        for domain in self.client.domains:
            if domain.path == key or domain.kind == key:
                return domain
        return None

    # ------------------------------------------------------------------
    # 侧栏
    # ------------------------------------------------------------------
    def _build_sidebar_page(self):
        header = Adw.HeaderBar()
        # 页标题默认由导航页标题居中显示；侧栏不要居中标题，只在左端写应用名
        header.set_title_widget(Gtk.Box())
        title = Adw.WindowTitle(title=_("Sched Manager"))
        title.set_margin_start(6)
        header.pack_start(title)

        menu_button = Gtk.MenuButton(icon_name="open-menu-symbolic",
                                     tooltip_text=_("Main Menu"))
        menu_button.update_property([Gtk.AccessibleProperty.LABEL],
                                    [_("Main Menu")])
        menu = Gio.Menu()
        menu.append(_("About Sched Manager"), "win.about")
        menu_button.set_menu_model(menu)
        header.pack_end(menu_button)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(header)
        box.append(self._sidebar)

        page = Adw.NavigationPage(title=_("Sched Manager"))
        page.set_child(box)
        self._split.set_sidebar(page)

    def _rebuild_sidebar(self):
        self._sidebar.remove_all()
        section = Adw.SidebarSection()
        overview_item = Adw.SidebarItem.new(_("Overview"))
        overview_item.set_icon_name("view-grid-symbolic")
        section.append(overview_item)
        self._sidebar_domains = []
        for domain in self.client.domains:
            item = Adw.SidebarItem.new(domain.title)
            value = Gtk.Label(halign=Gtk.Align.END, ellipsize=Pango.EllipsizeMode.END,
                              css_classes=["caption", "dimmed"],
                              label=present.current_name(domain))
            item.set_suffix(value)
            item.set_tooltip(present.current_name(domain))
            item.set_icon_name(present.domain_icon(domain.kind))
            section.append(item)
            self._sidebar_domains.append(domain.path)
        self._sidebar.append(section)
        self._sync_sidebar_selection()

    def _sync_sidebar_selection(self):
        page = self._nav.get_visible_page()
        index = Gtk.INVALID_LIST_POSITION
        if page is self._root:
            index = 0
        else:
            for path, candidate in self._pages.items():
                if candidate is page:
                    try:
                        index = self._sidebar_domains.index(path) + 1
                    except ValueError:
                        index = Gtk.INVALID_LIST_POSITION
                    break
        self._sidebar.set_selected(index)

    def _on_sidebar_activated(self, _sidebar, index):
        if index == 0:
            self.navigate_overview()
            return
        position = index - 1
        if 0 <= position < len(self._sidebar_domains):
            self.navigate_to(self._sidebar_domains[position])

    def _on_visible_page_changed(self, _nav, _pspec):
        self._sync_sidebar_selection()

    # ------------------------------------------------------------------
    # 窗口级动作与快捷键
    # ------------------------------------------------------------------
    def _install_window_actions(self):
        actions = Gio.SimpleActionGroup()
        about = Gio.SimpleAction.new("about", None)
        about.connect("activate", self._on_about)
        actions.add_action(about)
        self.insert_action_group("win", actions)

    def _on_about(self, _action, _parameter):
        dialog = Adw.AboutDialog(
            application_name=_("Kleinia Sched Manager"),
            application_icon=APP_ID,
            comments=_("Choose how the system allocates CPU, cache and disks."),
            developer_name=_("The Kleinia Authors"))
        dialog.present(self)

    def _install_shortcuts(self):
        controller = Gtk.ShortcutController(scope=Gtk.ShortcutScope.GLOBAL)
        controller.add_shortcut(Gtk.Shortcut.new(
            Gtk.ShortcutTrigger.parse_string("<Control>f"),
            Gtk.CallbackAction.new(self._on_find)))
        self.add_controller(controller)

    def _on_find(self, _widget, _args):
        page = self._nav.get_visible_page()
        content = self._page_content.get(page)
        focus = getattr(content, "focus_search", None)
        if focus is None:
            return False
        focus()
        return True

    # ------------------------------------------------------------------
    # 操作
    # ------------------------------------------------------------------
    def apply_policy(self, path, strategy_id):
        """应用策略并安排带撤销的 Toast；返回客户端的操作令牌。"""
        domain = self.client.domain(path)
        previous = domain.current if domain is not None else ""
        context = self.client.apply(path, strategy_id)
        self._actions[context] = (path, previous)
        self._overview.refresh()
        return context

    def start_service(self):
        """从未连上时的“启动服务”：重新建立代理，连上后提示已启动。"""
        self._starting = True
        self.client.reconnect()

    def show_toast(self, title, undo_label=None, on_undo=None):
        toast = Adw.Toast(title=title)
        if undo_label is not None and on_undo is not None:
            toast.set_button_label(undo_label)
            toast.connect("button-clicked", lambda _toast: on_undo())
        self._toasts.add_toast(toast)

    def _undo(self, path, previous):
        if previous:
            self.apply_policy(path, previous)
        else:
            self.client.stop(path)
            self._overview.refresh()

    # ------------------------------------------------------------------
    # 客户端信号
    # ------------------------------------------------------------------
    def _on_ready(self, _client):
        self._rebuild_sidebar()
        self._overview.refresh()
        if self._starting:
            self._starting = False
            self.show_toast(_("Scheduler service started"))
        if self._initial_kind is not None:
            kind, self._initial_kind = self._initial_kind, None
            self.navigate_to(kind)

    def _on_connection_changed(self, client, connection):
        if connection == schedmgr_client.CONNECTION_CONNECTED:
            self._clear_reconnect_timeout()
            self.connection_banner.clear()
            self._set_content_sensitive(True)
            self._rebuild_sidebar()
            self._overview.refresh()
            if self._starting:
                self._starting = False
                self.show_toast(_("Scheduler service started"))
        elif connection == schedmgr_client.CONNECTION_RECONNECTING:
            self._set_content_sensitive(False)
            self._show_reconnecting()
        elif connection == schedmgr_client.CONNECTION_DISCONNECTED:
            self._clear_reconnect_timeout()
            if client.ever_connected:
                self._set_content_sensitive(False)
                self.connection_banner.set(_("Disconnected"), _("Retry"),
                                           client.reconnect)
            else:
                self.connection_banner.clear()
                self._set_content_sensitive(True)
        else:
            self._clear_reconnect_timeout()
            self.connection_banner.clear()
            self._set_content_sensitive(True)
        self._rebuild_sidebar()

    def _show_reconnecting(self):
        self._clear_reconnect_timeout()
        title = _("Reconnecting…")
        latest = max((domain.last_changed_at for domain in self.client.domains),
                     default=0)
        if latest:
            changed = GLib.DateTime.new_from_unix_local(latest)
            title = _("%s · Updated at %s") % (
                title, changed.format("%H:%M"))
        self.connection_banner.set(title)
        self._reconnect_timeout = GLib.timeout_add_seconds(
            RECONNECT_TIMEOUT_SECONDS, self._on_reconnect_timeout)

    def _on_reconnect_timeout(self):
        self._reconnect_timeout = 0
        if (self.client.connection
                == schedmgr_client.CONNECTION_RECONNECTING):
            self.connection_banner.set(_("Disconnected"), _("Retry"),
                                       self.client.reconnect)
        return GLib.SOURCE_REMOVE

    def _clear_reconnect_timeout(self):
        if self._reconnect_timeout:
            GLib.source_remove(self._reconnect_timeout)
            self._reconnect_timeout = 0

    def _set_content_sensitive(self, sensitive):
        for content in self._page_content.values():
            content.set_sensitive(sensitive)

    def _on_domains_changed(self, _client):
        self._rebuild_sidebar()
        self._overview.refresh()

    def _on_domain_changed(self, _client, _path):
        self._rebuild_sidebar()
        self._overview.refresh()

    def _on_action_done(self, _client, context):
        entry = self._actions.pop(context, None)
        domain = self.client.domain(entry[0]) if entry is not None else None
        if domain is not None:
            self.show_toast(_("%s switched to “%s”")
                            % (domain.title, present.current_name(domain)),
                            _("Undo"), lambda: self._undo(*entry))
        # pending 在方法回复时才清掉，晚于 domain-changed；概览行要在这里
        # 再刷新一次，“正在切换…”的转圈才会消失
        self._overview.refresh()

    def _on_action_error(self, _client, context, message):
        if context.startswith("apply:") and self.failure_banner.visible:
            # 切换失败已经由失败横幅说明，守护进程原文进详情对话框，
            # 不再额外弹一条带原文的 Toast（原型在失败后清空 Toast）
            self._actions.pop(context, None)
            return
        self.show_toast(message)
        self._overview.refresh()

    def _on_strategy_failed(self, client, path, strategy, reason):
        domain = client.domain(path)
        if domain is None:
            return
        self._failure_reason = reason
        self.failure_banner.set(
            _("Couldn't switch to “%s”, restored “%s”")
            % (present.strategy_name(domain, strategy),
               present.current_name(domain)),
            detail_label=_("Details"), on_detail=self._show_failure_dialog)
        self._overview.refresh()

    def _show_failure_dialog(self):
        dialog = Adw.Dialog(title=_("Switch Failed"), content_width=480)

        toolbar = Adw.ToolbarView()
        header = Adw.HeaderBar()
        header.set_title_widget(Adw.WindowTitle(title=_("Switch Failed")))
        toolbar.add_top_bar(header)

        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=18)
        box.set_margin_top(24)
        box.set_margin_bottom(24)
        box.set_margin_start(24)
        box.set_margin_end(24)

        body = Gtk.Label(
            label=_("The new policy didn't start, so the system restored "
                    "the previous one."),
            xalign=0, wrap=True, css_classes=["body"])
        box.append(body)

        reason = Gtk.Label(label=self._failure_reason, xalign=0, wrap=True,
                           selectable=True,
                           css_classes=["caption", "monospace"])
        reason_box = Gtk.Box(css_classes=["card"])
        reason_box.set_margin_top(12)
        reason_box.set_margin_bottom(12)
        reason_box.set_margin_start(12)
        reason_box.set_margin_end(12)
        reason_box.append(reason)
        box.append(reason_box)

        copy_button = Gtk.Button(label=_("Copy Log"),
                                 css_classes=["suggested-action"])
        copy_button.connect("clicked", self._on_copy_log)
        box.append(copy_button)

        toolbar.set_content(Adw.Clamp(maximum_size=480, child=box))
        dialog.set_child(toolbar)
        dialog.present(self)

    def _on_copy_log(self, _button):
        self.get_clipboard().set(self._failure_reason)
        self.show_toast(_("Copied"))
