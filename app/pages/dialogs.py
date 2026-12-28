#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""dialogs.py — 资源页的对话框。

目前只有 CPU 页的「启动参数」：一个 ``AdwDialog``，头栏左侧取消、右侧
保存（建议操作），正文是 ``AdwPreferencesGroup`` 里的一行等宽输入，下方
说明这段参数会传给哪个加载器、保存后会重新启动策略。

参数按空白分隔成 argv 片段，空输入表示不带参数。保存后对话框先关闭，
再交给调用方应用策略；应用失败由窗口的错误 Toast 呈现，对话框不重复
提示。
"""

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gtk  # noqa: E402

from i18n import _  # noqa: E402

_MONO = "monospace"


def present_launch_params(window, domain, on_apply):
    """打开「启动参数」对话框；保存时把解析好的参数表交给 ``on_apply``。"""
    title = _("Launch parameters")
    dialog = Adw.Dialog(title=title, content_width=480)

    toolbar = Adw.ToolbarView()
    header = Adw.HeaderBar()
    header.set_title_widget(Adw.WindowTitle(title=title))
    cancel = Gtk.Button(label=_("Cancel"))
    cancel.connect("clicked", lambda _button: dialog.close())
    header.pack_start(cancel)
    save = Gtk.Button(label=_("Save"), css_classes=["suggested-action"])
    header.pack_end(save)
    toolbar.add_top_bar(header)

    group = Adw.PreferencesGroup()
    entry = Adw.EntryRow(title=_("Parameters"))
    entry.add_css_class(_MONO)
    entry.set_text(" ".join(domain.params))
    group.add(entry)

    def apply_params():
        params = entry.get_text().split()
        dialog.close()
        on_apply(params)

    save.connect("clicked", lambda _button: apply_params())
    entry.connect("entry-activated", lambda _row: apply_params())

    caption = Gtk.Label(
        label=_("Passed to %s. Saving restarts this policy.")
        % (domain.current or "none"),
        xalign=0, wrap=True, css_classes=["caption", "dimmed"])

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    box.set_margin_top(18)
    box.set_margin_bottom(24)
    box.set_margin_start(24)
    box.set_margin_end(24)
    box.append(group)
    box.append(caption)

    toolbar.set_content(Adw.Clamp(maximum_size=480, child=box))
    dialog.set_child(toolbar)
    dialog.present(window)
    entry.grab_focus()
