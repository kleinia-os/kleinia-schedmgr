#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""overview.py — 概览页：每个可用资源一行，行首示意图进资源页。

页面结构：``StateView`` 包住一个 ``GtkScrolledWindow → AdwClamp(780) →
Box(vertical, spacing 36)``；大标题与副标题随“换过策略的资源数量”变化，
下面是 ``boxed-list``，每个可用域一行：示意图按钮、域名称 / 当前策略名 /
策略说明三行文字、“更换”菜单按钮。

“更换”菜单按目录给出的分组分节，条目是策略显示名；当前策略的条目
带选中指示（有状态的动作，菜单里显示为勾选标记）。选中后立即
``client.apply``，在途期间该行标题改成目标策略、说明改成“正在切换…”、
按钮换成转圈，其它行的按钮暂时不可用。

不可用域不进入列表；“系统默认”与缺失的名称、说明、分组统一由
:mod:`present` 回退。连接状态（加载中 / 服务未运行）由本页的
``StateView`` 呈现，曾连上后断开时的横幅与灰显由窗口负责。
"""

import re

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gio, GLib, Gtk  # noqa: E402

from i18n import _  # noqa: E402

import present  # noqa: E402
import schedmgr_client  # noqa: E402
from kleinia_ui.state_view import StateView  # noqa: E402
from pages import strategies  # noqa: E402
from widgets import Diagram  # noqa: E402

_SYSTEM_DEFAULT = ("", "none")


def _action_id(strategy_id):
    return re.sub(r"[^0-9A-Za-z_]", "_", strategy_id)


class OverviewRow(Gtk.ListBoxRow):
    """概览里的一行资源。"""

    __gtype_name__ = "SchedMgrOverviewRow"

    def __init__(self, window, domain, other_busy):
        super().__init__()
        self._window = window
        self._domain = domain
        self._pending = window.client.pending.get(domain.path)

        box = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=24)
        box.set_margin_top(18)
        box.set_margin_bottom(18)
        box.set_margin_start(18)
        box.set_margin_end(18)
        self.set_child(box)

        self._preview = Gtk.Button(css_classes=["flat"],
                                   valign=Gtk.Align.CENTER,
                                   tooltip_text=_("%s details") % domain.title)
        self._preview.set_size_request(216, 98)
        self._preview.update_property([Gtk.AccessibleProperty.LABEL],
                                      [_("%s details") % domain.title])
        self._preview.connect("clicked", self._on_preview)
        if domain.loading:
            self._preview.set_child(Adw.Spinner())
            self._preview.set_sensitive(False)
        else:
            self._preview.set_child(Diagram(
                strategies.diagram_key(domain, domain.current),
                show_labels=False, backdrop=True))
        box.append(self._preview)

        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                       hexpand=True, valign=Gtk.Align.CENTER)
        self._kind = Gtk.Label(label=domain.title, xalign=0,
                               css_classes=["caption", "dimmed"])
        self._name = Gtk.Label(xalign=0, wrap=True,
                               css_classes=["title-2"])
        self._detail = Gtk.Label(xalign=0, wrap=True,
                                 css_classes=["caption", "dimmed"])
        text.append(self._kind)
        text.append(self._name)
        text.append(self._detail)
        box.append(text)

        self._suffix = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                               valign=Gtk.Align.CENTER)
        box.append(self._suffix)

        if domain.loading:
            self._name.set_label("")
            self._detail.set_label("")
            self._suffix.append(Adw.Spinner())
        elif self._pending:
            self._name.set_label(self._pending_name())
            self._detail.set_label(_("Switching…"))
            self._suffix.append(Adw.Spinner())
        else:
            self._name.set_label(present.current_name(domain))
            self._detail.set_label(present.strategy_description(
                domain, domain.current or "none"))
            self._suffix.append(self._build_change_button(other_busy))

    def _pending_name(self):
        if self._pending in ("stop", "restore"):
            return present.strategy_name(self._domain, "none")
        if self._pending == "restart":
            return present.current_name(self._domain)
        return present.strategy_name(self._domain, self._pending)

    def _on_preview(self, _button):
        self._window.navigate_to(self._domain.path)

    def _build_change_button(self, other_busy):
        button = Gtk.Button(label=_("Change"), valign=Gtk.Align.CENTER)
        button.update_property([Gtk.AccessibleProperty.LABEL],
                               [_("Change %s policy") % self._domain.title])
        button.set_sensitive(not other_busy)

        domain = self._domain
        current = domain.current or "none"
        sections = {}
        order = []
        for strategy in domain.strategies:
            key = strategy.group or ""
            if key not in sections:
                sections[key] = []
                order.append(key)
            sections[key].append(strategy)
        if "" in order:
            order.remove("")
            order.append("")

        actions = Gio.SimpleActionGroup()
        menu = Gio.Menu()
        for key in order:
            section = Gio.Menu()
            for strategy in sections[key]:
                action_name = "pick_" + _action_id(strategy.id)
                action = Gio.SimpleAction.new_stateful(
                    action_name, None,
                    GLib.Variant.new_boolean(strategy.id == current))
                action.connect("activate", self._on_pick, strategy.id)
                actions.add_action(action)
                section.append_item(Gio.MenuItem.new(
                    present.strategy_name(domain, strategy),
                    "row." + action_name))
            menu.append_section(present.group_name(key), section)
        button.insert_action_group("row", actions)
        popover = Gtk.PopoverMenu.new_from_model(menu)
        popover.set_parent(button)
        button.connect("clicked", lambda _button: popover.popup())
        return button

    def _on_pick(self, _action, _parameter, strategy_id):
        self._window.apply_policy(self._domain.path, strategy_id)


class OverviewView(StateView):
    """概览页的页面主体，自带连接状态。"""

    __gtype_name__ = "SchedMgrOverviewView"

    def __init__(self, window):
        super().__init__()
        self._window = window
        self.client = window.client

        self._headline = Gtk.Label(xalign=0, wrap=True,
                                   css_classes=["title-1", "numeric"])
        self._subtitle = Gtk.Label(xalign=0, wrap=True,
                                   css_classes=["body", "dimmed"])
        say = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6)
        say.append(self._headline)
        say.append(self._subtitle)

        self._list = Gtk.ListBox(css_classes=["boxed-list"],
                                 selection_mode=Gtk.SelectionMode.NONE,
                                 valign=Gtk.Align.START)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=36)
        content.set_margin_top(18)
        content.set_margin_bottom(36)
        content.set_margin_start(24)
        content.set_margin_end(24)
        content.append(say)
        content.append(self._list)

        clamp = Adw.Clamp(maximum_size=780, child=content)
        clamp.set_tightening_threshold(780)
        self._page = Gtk.ScrolledWindow(hexpand=True, vexpand=True,
                                        child=clamp)
        self.show_normal(self._page)

        self.client.connect("ready", self._on_changed)
        self.client.connect("connection-changed", self._on_connection_changed)
        self.client.connect("domains-changed", self._on_changed)
        self.client.connect("domain-changed", self._on_changed)
        self._sync_connection()

    def refresh(self):
        """按当前域状态重建标题与行（在途操作完成后由窗口调用）。"""
        self._rebuild()
        if (self.client.connection
                == schedmgr_client.CONNECTION_DISCONNECTED
                and not self.client.ever_connected):
            return
        self.show_normal(self._page)

    def _on_changed(self, _client, *_args):
        self.refresh()

    def _on_connection_changed(self, _client, _state):
        self._sync_connection()

    def _sync_connection(self):
        connection = self.client.connection
        if connection == schedmgr_client.CONNECTION_CONNECTING:
            self.show_loading()
            return
        if (connection == schedmgr_client.CONNECTION_DISCONNECTED
                and not self.client.ever_connected):
            self.show_status(
                "computer-fail-symbolic",
                _("The scheduler service isn't running"),
                _("The system is using the default policy. Start the "
                  "service to choose again."),
                (_("Start Service"), self._window.start_service))
            return
        self.refresh()

    def _rebuild(self):
        domains = self.client.domains
        self._headline.set_label(present.headline(domains))
        self._subtitle.set_label(present.subtitle(domains))

        row = self._list.get_first_child()
        while row is not None:
            following = row.get_next_sibling()
            self._list.remove(row)
            row = following

        busy = bool(self.client.pending)
        for domain in domains:
            if domain.available:
                self._list.append(OverviewRow(self._window, domain, busy))


def build(window):
    """窗口创建根页时调用：返回概览页的页面主体。"""
    return OverviewView(window)
