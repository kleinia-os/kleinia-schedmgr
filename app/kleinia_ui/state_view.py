#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""state_view.py — 五状态容器（kleinia-ui 共享层）。

``StateView`` 是一个 ``Gtk.Stack``，在三种呈现之间交叉淡化：

  * 正常内容（:meth:`show_normal`）——整页滚动区或页面主体；
  * 加载（:meth:`show_loading`）——先留白，300 ms 后才显示 42×42 的
    ``Adw.Spinner`` 与“正在加载…”，整块在面板内垂直居中，避免一闪而过的
    指示；
  * 状态页（:meth:`show_status`）——``Adw.StatusPage``，用于空、错误与
    不可用，可选一个 pill 样式的建议操作按钮。

正常内容由调用方提供并保留在栈里；再次调用 :meth:`show_normal` 传入
同一控件不会重建。切换状态会取消尚未触发的加载延时，页面被替换时
不残留定时器。
"""

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, GLib, Gtk  # noqa: E402

from i18n import _  # noqa: E402

LOADING_DELAY_MS = 300


class StateView(Gtk.Stack):
    """加载 / 状态页 / 正常内容之间的交叉淡化容器。"""

    __gtype_name__ = "KleiniaStateView"

    def __init__(self):
        super().__init__(transition_type=Gtk.StackTransitionType.CROSSFADE,
                         transition_duration=150)
        self._delay_id = 0
        self._normal = None

        self._loading = Gtk.Box(orientation=Gtk.Orientation.VERTICAL,
                                spacing=12,
                                halign=Gtk.Align.CENTER,
                                valign=Gtk.Align.CENTER)
        self._spinner = Adw.Spinner(visible=False, halign=Gtk.Align.CENTER)
        self._spinner.set_size_request(42, 42)
        self._loading_label = Gtk.Label(label=_("Loading…"),
                                        css_classes=["body", "dimmed"],
                                        visible=False)
        self._loading.append(self._spinner)
        self._loading.append(self._loading_label)
        self.add_named(self._loading, "loading")

        self._status = Adw.StatusPage()
        self.add_named(self._status, "status")

    def show_normal(self, widget):
        """显示正常内容；``widget`` 首次传入时加入栈。"""
        self._cancel_delay()
        if widget is not self._normal:
            if self._normal is not None:
                self.remove(self._normal)
            self._normal = widget
            self.add_named(widget, "normal")
        self.set_visible_child_name("normal")

    def show_loading(self):
        """切到加载态；指示在 300 ms 后才出现。"""
        self._cancel_delay()
        self._spinner.set_visible(False)
        self._loading_label.set_visible(False)
        self.set_visible_child_name("loading")
        self._delay_id = GLib.timeout_add(LOADING_DELAY_MS,
                                          self._reveal_loading)

    def show_status(self, icon_name, title, description, button=None):
        """显示状态页；``button`` 为 ``(label, callback)`` 或 ``None``。"""
        self._cancel_delay()
        self._status.set_icon_name(icon_name)
        self._status.set_title(title)
        self._status.set_description(description)
        action = None
        if button is not None:
            label, callback = button
            action = Gtk.Button(label=label,
                                css_classes=["pill", "suggested-action"],
                                halign=Gtk.Align.CENTER)
            action.connect("clicked", lambda _button: callback())
        self._status.set_child(action)
        self.set_visible_child_name("status")

    def _reveal_loading(self):
        self._delay_id = 0
        self._spinner.set_visible(True)
        self._loading_label.set_visible(True)
        return GLib.SOURCE_REMOVE

    def _cancel_delay(self):
        if self._delay_id:
            GLib.source_remove(self._delay_id)
            self._delay_id = 0
