#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""resource.py — 资源页：当前策略、策略分组与磁盘应用范围。

页面自上而下：

  1. 当前策略区：左列垂直居中排布显示名、说明、模式行（自动/手动，必要时
     带「切回自动」或“自动模式已在配置里关闭”）与「停用」「更多操作」，右列
     是 380×168 的示意图框与图注（窗口窄于 720 时收窄到 270）。
  2. 一条分隔线，然后是「更换策略」栏：策略数量与提示语，策略多于 6 种时
     给出用途筛选与搜索框（用途多于两种才给筛选）。
  3. 按目录分组排列的策略卡片，点按即切换。筛选后没有结果时给“没有找到
     策略”与“清除条件”。
  4. 页脚：运行中显示加载器名与换上时间，未运行为“由 Linux 内核管理”。
  5. 仅磁盘页：“应用到哪些磁盘”，每台磁盘一行，统一策略开关在关闭时额外
     给出该磁盘自己的电梯下拉。

域不可用时整页换成状态页（标题说明这个内核不能更换该资源的策略，说明取
守护进程的 StatusMessage，CPU 追加一句它不影响页缓存与磁盘）；策略表还
没到时显示加载态。刷新由客户端信号驱动，页面自己订阅 ``domain-changed``
/ ``devices-changed`` / ``device-changed`` 等信号，窗口只负责横幅与导航。
"""

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gio, Gtk, Pango  # noqa: E402

from i18n import _, _n  # noqa: E402

import present  # noqa: E402
from kleinia_ui.format import changed_phrase  # noqa: E402
from kleinia_ui.state_view import StateView  # noqa: E402
import diagrams  # noqa: E402
from pages import dialogs, strategies  # noqa: E402
from widgets import Diagram  # noqa: E402

_MONO = "monospace"
_SYSTEM_DEFAULT = ("", "none")

# 窗口窄于这个宽度时示意图收窄到 270，卡片也不再画示意图标签
NARROW_WIDTH = 720

# 当前策略区文字的自然宽度上限（字符数）：右栏固定 380 时左栏仍要放得下，
# 不设上限时整行会被挤到最小宽度、文字被迫折成很多行
_TITLE_CHARS = 10
_DETAIL_CHARS = 20

DIAGRAM_WIDTH = 380
DIAGRAM_WIDTH_NARROW = 270

# 示意图框的绘制区内边距（原型 .cur .dbox 的 padding: 20px 14px 12px）
_FRAME_SIDE = 14
_FRAME_TOP = 20
_FRAME_BOTTOM = 12


QUICK_SETTINGS_SCHEMA = "org.gnome.shell.extensions.schedmgr"
QUICK_SETTINGS_KEY = "hidden-resources"


def _quick_settings():
    """快速设置相关的设置对象；扩展没有装成 schema 时返回 ``None``。"""
    source = Gio.SettingsSchemaSource.get_default()
    schema = (source.lookup(QUICK_SETTINGS_SCHEMA, True)
              if source is not None else None)
    if schema is None or not schema.has_key(QUICK_SETTINGS_KEY):
        return None
    return Gio.Settings.new_full(schema, None, None)


def _fit_frame(diagram, width):
    """把示意图框固定成给定列宽，图按 320×124 等比画在内边距里。"""
    inner = width - 2 * _FRAME_SIDE
    inner_height = int(round(inner * diagrams.CANVAS_HEIGHT
                              / diagrams.CANVAS_WIDTH))
    diagram.set_fixed_size(width, inner_height + _FRAME_TOP + _FRAME_BOTTOM,
                           inset=(_FRAME_SIDE, _FRAME_TOP, _FRAME_SIDE,
                                  _FRAME_BOTTOM))


def _clear_children(box):
    child = box.get_first_child()
    while child is not None:
        following = child.get_next_sibling()
        box.remove(child)
        child = following


class ResourceView(StateView):
    """一个资源域的页面主体。"""

    __gtype_name__ = "SchedMgrResourceView"

    def __init__(self, window, domain):
        super().__init__()
        self._window = window
        self.client = window.client
        self._path = domain.path
        self._kind = domain.kind

        self._query = ""
        self._purpose = ""
        self._purpose_tags = []
        self._syncing_purpose = False
        self._contexts = {}
        self._narrow = None
        self._surface = None
        # 当前策略区里的模式行；页面每次重建都重新创建，未构建时为 None
        self._mode_label = None
        self._auto_button = None
        self._auto_note = None

        self._diagram = Diagram("none", show_labels=True, backdrop=True)
        _fit_frame(self._diagram, DIAGRAM_WIDTH)
        # 原型的示意图框只是一层 3.5% 前景色淡底（Diagram 自己垫），没有卡片的
        # 边框和阴影，所以这里不加 card 类
        frame = Gtk.Box()
        frame.append(self._diagram)
        self._caption = Gtk.Label(xalign=0.5, wrap=True,
                                  justify=Gtk.Justification.CENTER,
                                  css_classes=["caption", "dimmed"])
        self._diagram_column = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                       spacing=12)
        self._diagram_column.set_size_request(DIAGRAM_WIDTH, -1)
        self._diagram_column.append(frame)
        self._diagram_column.append(self._caption)

        self._count = Gtk.Label(xalign=0, wrap=True,
                                css_classes=["caption", "dimmed"])
        self._fbar = self._build_catalog_bar()
        self._groups = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                               spacing=36)

        content = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=24)
        content.set_margin_top(18)
        content.set_margin_bottom(36)
        content.set_margin_start(24)
        content.set_margin_end(24)
        self._content = content

        clamp = Adw.Clamp(maximum_size=780, child=content)
        clamp.set_tightening_threshold(780)
        self._page = Gtk.ScrolledWindow(hexpand=True, vexpand=True,
                                        child=clamp)
        self.show_loading()

        self.connect("realize", self._attach_surface)
        self.client.connect("ready", self._on_changed)
        self.client.connect("domains-changed", self._on_changed)
        self.client.connect("domain-changed", self._on_changed)
        self.client.connect("auto-changed", self._on_changed)
        self.client.connect("device-changed", self._on_device_changed)
        self.client.connect("devices-changed", self._on_device_changed)
        self.client.connect("action-done", self._on_action_done)
        self.client.connect("action-error", self._on_action_error)
        self.refresh()

    # ------------------------------------------------------------------
    # 刷新
    # ------------------------------------------------------------------
    def refresh(self):
        """按客户端的最新状态重建页面；页面自己也调用它。"""
        domain = self.client.domain(self._path)
        if domain is None or (domain.loading and not domain.strategies):
            self.show_loading()
            return
        if not domain.available:
            self._show_unavailable(domain)
            return
        self._rebuild(domain)
        self.show_normal(self._page)

    def _on_changed(self, _client, *_args):
        self.refresh()

    def _on_device_changed(self, _client, *_args):
        if self._kind == "io":
            self.refresh()

    def _on_action_done(self, _client, context):
        entry = self._contexts.pop(context, None)
        if entry is not None:
            title, undo = entry
            if undo is not None:
                self._window.show_toast(title, _("Undo"), undo)
            else:
                self._window.show_toast(title)
        # 方法回复晚于 domain-changed，pending 到这里才清掉，必须重建一次
        # 页面，否则会停在“进行中”的外观
        self.refresh()

    def _on_action_error(self, _client, context, _message):
        self._contexts.pop(context, None)
        # 失败或取消后 pending 同样在方法回复时才清掉，页面要按新状态重建
        self.refresh()

    # ------------------------------------------------------------------
    # 不可用
    # ------------------------------------------------------------------
    def _show_unavailable(self, domain):
        description = domain.status_message \
            or _("This feature is not available on this system.")
        if domain.kind == "cpu" and domain.status_message:
            description = _(
                "%s. The fair default scheduler stays in use; page cache "
                "and disk policies are not affected.") % description
        self.show_status(present.domain_icon(domain.kind),
                         _("This kernel can't change the %s policy")
                         % domain.title,
                         description)

    # ------------------------------------------------------------------
    # 正常内容
    # ------------------------------------------------------------------
    def _rebuild(self, domain):
        pending = self.client.pending.get(self._path)
        self._mode_label = None
        self._auto_button = None
        self._auto_note = None
        self._clear_content()
        self._content.append(self._build_current(domain, pending))
        self._content.append(Gtk.Separator())
        self._sync_catalog_bar(domain)
        self._content.append(self._fbar)
        self._fill_groups(domain, pending)
        self._content.append(self._groups)
        if domain.kind == "io":
            self._content.append(self._build_devices(domain))
        self._content.append(self._build_footer(domain))

    def _clear_content(self):
        _clear_children(self._content)

    def _build_current(self, domain, pending):
        current = domain.current or "none"
        running = current not in _SYSTEM_DEFAULT

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=36)
        say = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=6,
                      hexpand=True, valign=Gtk.Align.CENTER)
        title = Gtk.Label(label=present.current_name(domain), xalign=0,
                          wrap=True, css_classes=["title-1"])
        title.set_width_chars(_TITLE_CHARS)
        detail = Gtk.Label(label=present.strategy_description(domain, current),
                           xalign=0, wrap=True,
                           css_classes=["body", "dimmed"])
        detail.set_width_chars(_DETAIL_CHARS)
        say.append(title)
        say.append(detail)
        say.append(self._build_mode_row(domain))

        buttons = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        buttons.set_margin_top(12)
        if pending is not None:
            buttons.append(Adw.Spinner(valign=Gtk.Align.CENTER))
        elif running:
            stop = Gtk.Button(label=_("Stop"), css_classes=["stop-pill"])
            stop.connect("clicked", self._on_stop)
            buttons.append(stop)
        buttons.append(self._build_more_button(domain, running))
        say.append(buttons)

        row.append(say)
        row.append(self._diagram_column)

        self._diagram.key = strategies.diagram_key(domain, current)
        self._caption.set_label(self._diagram.caption)
        return row

    def _on_stop(self, _button):
        self._window.apply_policy(self._path, "none")

    def _build_mode_row(self, domain):
        """模式行：自动 / 手动，附「切回自动」与自动模式关闭的说明。

        文案与 ``schedmgr status`` 的 ``Mode:`` 列同源（见
        :func:`present.mode_text`）。``[Auto] Enable=false`` 时守护进程对
        每个域都报 manual 且 UseAuto 会失败，所以这里不给按钮，另起一行
        说明自动模式已在配置里关闭；已在自动模式下的域没有可切回去的东西，
        同样不给按钮。
        """
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        box.set_margin_top(12)

        row = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        mode = present.mode_text(domain.mode, self.client.scene)
        self._mode_label = Gtk.Label(
            label=mode, xalign=0, ellipsize=Pango.EllipsizeMode.END,
            valign=Gtk.Align.CENTER, css_classes=["caption", "dimmed"])
        # 场景 id 是 wident 给的不透明串，可能很长：单行显示并把全文放进
        # 工具提示，宁可省略也不让整行把示意图挤窄
        self._mode_label.set_tooltip_text(mode)
        row.append(self._mode_label)
        if not self.client.auto_enabled:
            self._auto_note = Gtk.Label(
                label=_("Automatic mode is disabled in the configuration "
                        "([Auto] Enable=false)."),
                xalign=0, wrap=True, css_classes=["caption", "dimmed"])
        elif domain.mode != "auto":
            self._auto_button = Gtk.Button(
                label=_("Switch back to automatic"),
                css_classes=["flat"], valign=Gtk.Align.CENTER)
            self._auto_button.connect("clicked", self._on_use_auto)
            row.append(self._auto_button)
        box.append(row)
        if self._auto_note is not None:
            box.append(self._auto_note)
        return box

    def _on_use_auto(self, _button):
        context = self.client.use_auto(self._path)
        self._contexts[context] = (_("Switched back to automatic"), None)

    def _build_more_button(self, domain, running):
        button = Gtk.Button(icon_name="view-more-symbolic",
                            css_classes=["flat", "image-button"],
                            valign=Gtk.Align.CENTER)
        label = _("More options for %s") % domain.title
        button.set_tooltip_text(label)
        button.update_property([Gtk.AccessibleProperty.LABEL], [label])

        actions = Gio.SimpleActionGroup()
        menu = Gio.Menu()

        if running:
            restart = Gio.SimpleAction.new("restart", None)
            restart.connect("activate", self._on_restart, domain)
            actions.add_action(restart)
            menu.append(_("Restart"), "res.restart")

        default = domain.default or "none"
        if running and (domain.current or "none") != default:
            restore = Gio.SimpleAction.new("restore", None)
            restore.connect("activate", self._on_restore)
            actions.add_action(restore)
            menu.append(_("Restore default (%s)")
                        % present.strategy_name(domain, default),
                        "res.restore")

        if domain.kind == "cpu" and running:
            params = Gio.SimpleAction.new("params", None)
            params.connect("activate", self._on_launch_params, domain)
            actions.add_action(params)
            menu.append(_("Launch parameters…"), "res.params")

        settings = _quick_settings()
        if settings is not None:
            hidden = settings.get_strv(QUICK_SETTINGS_KEY)
            pin = Gio.SimpleAction.new("pin", None)
            pin.connect("activate", self._on_toggle_pin, domain, settings)
            actions.add_action(pin)
            if self._kind in hidden:
                menu.append(_("Show in Quick Settings"), "res.pin")
            else:
                menu.append(_("Remove from Quick Settings"), "res.pin")

        copy = Gio.SimpleAction.new("copy", None)
        copy.connect("activate", self._on_copy_command, domain)
        actions.add_action(copy)
        section = Gio.Menu()
        section.append(_("Copy equivalent command"), "res.copy")
        menu.append_section(None, section)

        button.insert_action_group("res", actions)
        popover = Gtk.PopoverMenu.new_from_model(menu)
        popover.set_parent(button)
        button.connect("clicked", lambda _button: popover.popup())
        return button

    def _on_restart(self, _action, _parameter, domain):
        context = self.client.restart(self._path)
        self._contexts[context] = (
            _("Restarted “%s”") % present.current_name(domain), None)

    def _on_restore(self, _action, _parameter):
        self._window.apply_policy(self._path, "none")

    def _on_launch_params(self, _action, _parameter, domain):
        dialogs.present_launch_params(self._window, domain, self._save_params)

    def _save_params(self, params):
        domain = self.client.domain(self._path)
        if domain is None:
            return
        context = self.client.apply(self._path, domain.current, params)
        self._contexts[context] = (_("Saved and restarted"), None)

    def _on_toggle_pin(self, _action, _parameter, domain, settings):
        hidden = settings.get_strv(QUICK_SETTINGS_KEY)
        if self._kind in hidden:
            hidden = [kind for kind in hidden if kind != self._kind]
            settings.set_strv(QUICK_SETTINGS_KEY, hidden)
            self._window.show_toast(_("Shown %s in Quick Settings")
                                    % domain.title)
        else:
            settings.set_strv(QUICK_SETTINGS_KEY, hidden + [self._kind])
            self._window.show_toast(_("Removed %s from Quick Settings")
                                    % domain.title)

    def _on_copy_command(self, _action, _parameter, domain):
        command = self._command(domain)
        self.get_clipboard().set(command)
        self._window.show_toast(_("Copied %s") % command)

    def _command(self, domain):
        """与 ``schedmgr`` 命令行一致的等效命令。"""
        if domain.kind == "io":
            prefix = "schedmgr io policy"
        else:
            prefix = "schedmgr %s" % domain.kind
        if domain.current not in _SYSTEM_DEFAULT:
            return "%s apply %s" % (prefix, domain.current)
        return "%s stop" % prefix

    # ------------------------------------------------------------------
    # 更换策略栏与分组
    # ------------------------------------------------------------------
    def _build_catalog_bar(self):
        bar = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        bar.set_margin_top(6)

        grow = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                       hexpand=True, valign=Gtk.Align.CENTER)
        grow.append(Gtk.Label(label=_("Change policy"), xalign=0,
                              css_classes=["title-2"]))
        grow.append(self._count)
        bar.append(grow)

        self._purpose_dd = Gtk.DropDown(valign=Gtk.Align.CENTER)
        self._purpose_dd.update_property([Gtk.AccessibleProperty.LABEL],
                                         [_("Suited for")])
        self._purpose_dd.connect("notify::selected",
                                 self._on_purpose_selected)
        bar.append(self._purpose_dd)

        self._search = Gtk.SearchEntry(placeholder_text=_("Search policies"),
                                       valign=Gtk.Align.CENTER)
        self._search.update_property([Gtk.AccessibleProperty.LABEL],
                                     [_("Search policies")])
        self._search.connect("search-changed", self._on_search_changed)
        bar.append(self._search)
        return bar

    def _sync_catalog_bar(self, domain):
        count = len(domain.strategies)
        self._count.set_label(
            _n("%d policy; click to switch, undo any time",
               "%d policies; click to switch, undo any time", count) % count)

        tags = []
        for strategy in domain.strategies:
            if strategy.suited_for and strategy.suited_for not in tags:
                tags.append(strategy.suited_for)
        self._purpose_tags = tags

        show_search = count > 6
        self._search.set_visible(show_search)
        self._purpose_dd.set_visible(show_search and len(tags) > 2)

        self._syncing_purpose = True
        self._purpose_dd.set_model(
            Gtk.StringList.new([_("All purposes")] + tags))
        if self._purpose in tags:
            self._purpose_dd.set_selected(tags.index(self._purpose) + 1)
        else:
            self._purpose_dd.set_selected(0)
            self._purpose = ""
        self._syncing_purpose = False

    def _on_purpose_selected(self, dropdown, _pspec):
        if self._syncing_purpose:
            return
        index = dropdown.get_selected()
        self._purpose = (self._purpose_tags[index - 1]
                         if 0 < index <= len(self._purpose_tags) else "")
        self._fill_groups(self.client.domain(self._path),
                          self.client.pending.get(self._path))

    def _on_search_changed(self, entry):
        self._query = entry.get_text()
        self._fill_groups(self.client.domain(self._path),
                          self.client.pending.get(self._path))

    def focus_search(self):
        """聚焦搜索框；策略少到没有搜索框时什么也不做。"""
        if self._search.get_visible() and self._search.get_mapped():
            self._search.grab_focus()

    def _clear_filters(self):
        self._query = ""
        self._purpose = ""
        self._search.set_text("")
        self.refresh()

    def _filtered(self, domain):
        query = self._query.strip().casefold()
        selected = []
        for strategy in domain.strategies:
            if self._purpose and strategy.suited_for != self._purpose:
                continue
            if query:
                haystack = " ".join((
                    present.strategy_name(domain, strategy.id),
                    present.strategy_description(domain, strategy.id),
                    strategy.id, strategy.suited_for)).casefold()
                if query not in haystack:
                    continue
            selected.append(strategy)
        return selected

    def _fill_groups(self, domain, pending):
        _clear_children(self._groups)
        if domain is None:
            return
        selected = self._filtered(domain)
        if not selected:
            self._groups.append(strategies.build_empty(self._clear_filters))
            return

        order = []
        sections = {}
        for strategy in selected:
            key = strategy.group or ""
            if key not in sections:
                sections[key] = []
                order.append(key)
            sections[key].append(strategy)
        if "" in order:
            order.remove("")
            order.append("")

        current = domain.current or "none"
        busy_target = None
        if pending is not None and pending not in ("stop", "restart",
                                                  "restore", "auto"):
            busy_target = pending
        show_labels = not self._narrow
        for key in order:
            self._groups.append(strategies.build_section(
                domain, key, present.group_description(domain, key),
                sections[key], current, busy_target, show_labels,
                self._on_pick))

    def _on_pick(self, strategy_id):
        self._window.apply_policy(self._path, strategy_id)

    # ------------------------------------------------------------------
    # 页脚
    # ------------------------------------------------------------------
    def _build_footer(self, domain):
        footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=6)
        if domain.current in _SYSTEM_DEFAULT:
            footer.append(Gtk.Label(label=_("Managed by the Linux kernel"),
                                    xalign=0, wrap=True,
                                    css_classes=["caption", "dimmed"]))
            return footer
        footer.append(Gtk.Label(label=domain.current, xalign=0,
                                css_classes=["caption", "dimmed",
                                             "policy-id"]))
        phrase = changed_phrase(domain.last_changed_at)
        if phrase:
            footer.append(Gtk.Label(label="· %s" % phrase, xalign=0,
                                    wrap=True,
                                    css_classes=["caption", "dimmed"]))
        return footer

    # ------------------------------------------------------------------
    # 磁盘
    # ------------------------------------------------------------------
    def _build_devices(self, domain):
        section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)

        header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2)
        header.append(Gtk.Label(label=_("Applies to which disks"), xalign=0,
                                wrap=True, css_classes=["heading"]))
        header.append(Gtk.Label(
            label=_("Turn one off to give that disk its own scheduler"),
            xalign=0, wrap=True, css_classes=["caption", "dimmed"]))
        section.append(header)

        devices = [device for device in self.client.devices
                   if device.path.startswith(self._path + "/")]
        if not devices:
            status = Adw.StatusPage(title=_("No disks found"),
                                    description=_(
                                        "Disks appear here once they are "
                                        "plugged in."))
            status.add_css_class("compact")
            section.append(status)
            return section

        rows = Gtk.ListBox(css_classes=["boxed-list"],
                           selection_mode=Gtk.SelectionMode.NONE)
        for device in devices:
            rows.append(self._build_device_row(device, domain))
        section.append(rows)
        return section

    def _build_device_row(self, device, io_domain):
        row = Adw.PreferencesRow(activatable=False)
        content = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=12)
        content.set_margin_top(6)
        content.set_margin_bottom(6)
        content.set_margin_start(12)
        content.set_margin_end(12)

        label = device.model or device.name
        text = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                       hexpand=True, valign=Gtk.Align.CENTER)
        text.append(Gtk.Label(label=label, xalign=0, wrap=True,
                              css_classes=["heading"]))
        text.append(Gtk.Label(label=device.name, xalign=0,
                              css_classes=["caption", _MONO, "dimmed"]))
        content.append(text)

        current = device.current or "none"
        unified = current == "scx_io" or current.startswith("iox_")
        elevators = [strategy for strategy in device.strategies
                     if strategy.id != "scx_io"
                     and not strategy.id.startswith("iox_")]

        if not unified and elevators:
            names = [present.strategy_name(device, strategy.id)
                     for strategy in elevators]
            dropdown = Gtk.DropDown(model=Gtk.StringList.new(names),
                                    valign=Gtk.Align.CENTER)
            dropdown.update_property([Gtk.AccessibleProperty.LABEL],
                                     [_("%s scheduler") % label])
            ids = [strategy.id for strategy in elevators]
            if current in ids:
                dropdown.set_selected(ids.index(current))
            dropdown.connect("notify::selected", self._on_elevator_selected,
                             device, elevators)
            content.append(dropdown)

        switch = Gtk.Switch(active=unified, valign=Gtk.Align.CENTER)
        switch.update_property([Gtk.AccessibleProperty.LABEL],
                               [_("%s uses the unified policy") % label])
        global_current = io_domain.current or ""
        unified_target = (global_current
                          if global_current.startswith("iox_") else "scx_io")
        switch.connect("state-set", self._on_unified_set, device,
                       unified_target, label)
        content.append(switch)

        row.set_child(content)
        return row

    def _on_unified_set(self, _switch, state, device, unified_target, label):
        if state:
            self._apply_device(device, unified_target,
                               _("%s now uses the unified policy") % label)
        else:
            self._apply_device(device, device.default or "none",
                               _("%s uses its own scheduler") % label)
        return False

    def _on_elevator_selected(self, dropdown, _pspec, device, elevators):
        index = dropdown.get_selected()
        if not 0 <= index < len(elevators):
            return
        strategy = elevators[index]
        if strategy.id == (device.current or "none"):
            return
        self._apply_device(device, strategy.id,
                           _("%s now uses %s") % (device.model or device.name,
                                                  present.strategy_name(
                                                      device, strategy.id)))

    def _apply_device(self, device, target, title):
        previous = device.current or ""
        if target == previous:
            self.refresh()
            return
        context = self.client.apply(device.path, target)
        undo = None
        if previous:
            undo = lambda: self.client.apply(device.path, previous)
        self._contexts[context] = (title, undo)

    # ------------------------------------------------------------------
    # 窄窗口
    # ------------------------------------------------------------------
    def _attach_surface(self, _widget):
        native = self.get_native()
        surface = native.get_surface() if native is not None else None
        if surface is None or surface is self._surface:
            return
        self._surface = surface
        surface.connect("layout", self._on_surface_layout)
        self._apply_width(surface.get_width())

    def _on_surface_layout(self, _surface, width, _height):
        self._apply_width(width)

    def _apply_width(self, width):
        narrow = 0 < width < NARROW_WIDTH
        if narrow == self._narrow:
            return
        self._narrow = narrow
        width = DIAGRAM_WIDTH_NARROW if narrow else DIAGRAM_WIDTH
        self._diagram_column.set_size_request(width, -1)
        _fit_frame(self._diagram, width)
        domain = self.client.domain(self._path)
        if domain is not None and domain.available:
            self._fill_groups(domain, self.client.pending.get(self._path))


def build_content(window, domain):
    """窗口为资源域创建页面主体时调用。"""
    return ResourceView(window, domain)
