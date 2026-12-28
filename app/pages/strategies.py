#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""strategies.py — 资源页的策略分组、策略卡片与示意图键。

资源页把目录里的策略按 ``group`` 字段分组，每组一个 ``Gtk.FlowBox``，
一行最多三张卡。卡片是 ``GtkCheckButton``（``card`` 样式，隐藏左侧的选中
指示）：当前策略的卡片在标题行右端显示强调色对勾，并在样式表里加 2px
强调色描边；点按任意一张卡即切换，不做二次确认。切换在途时目标卡的标题行
显示转圈，其余卡片不可用。

示意图的键在这里统一换算：页缓存与磁盘的“系统默认”各自有单独的示意图
（``cache_none``、``io_none``），其余策略直接用加载器 id。策略显示名、
说明与用途一律经 :mod:`present` 回退，未登记名称的策略用等宽字体显示
加载器 id。
"""

import gi

gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")

from gi.repository import Adw, Gtk  # noqa: E402

from i18n import _  # noqa: E402

import present  # noqa: E402
from widgets import Diagram  # noqa: E402

CARDS_PER_ROW = 3

# 卡片栅格与卡片内部的固定几何（取自原型 .opts/.opt：236×217 的卡、
# 208×81 的示意图、14 的内边距；列宽受内容列限制后按比例收窄）
CARD_SPACING = 12
CARD_PADDING = 12
CARD_DIAGRAM_HEIGHT = 81
CARD_DIAGRAM_GAP = 12
CARD_FOOTER_GAP = 12

# 分组标题行至少和原型一样高（34），卡片栅格才落在同一纵向位置
SECTION_HEADER_HEIGHT = 34

# 卡片文字的自然宽度上限（字符数）：栅格按自然宽度决定一行放几张卡，
# 不设上限时一行只能放下一张
_NAME_CHARS = 12
_DETAIL_CHARS = 16
_ID_CHARS = 10
_SUITED_CHARS = 6

# 分组说明的自然宽度（字符数）：一句话说明，超过就换行
_GROUP_DESC_CHARS = 60


def diagram_key(domain, strategy_id):
    """示意图键：页缓存与磁盘的“系统默认”用各自的图。"""
    if strategy_id in ("", "none"):
        if domain.kind in ("cache", "io"):
            return domain.kind + "_none"
        return "none"
    return strategy_id


def accessible_name(domain, strategy_id):
    """卡片的无障碍名称：策略显示名。"""
    return present.strategy_name(domain, strategy_id)


def _wrapping_label(chars, **kwargs):
    """会换行的标签；``chars`` 限制它的自然宽度，卡片才能排成三列。"""
    label = Gtk.Label(wrap=True, **kwargs)
    label.set_max_width_chars(chars)
    return label


def _has_name(domain, strategy):
    """目录里是否登记过显示名（没有时名称位置用等宽加载器 id）。"""
    return bool(strategy.name) or strategy.id in ("", "none")


def build_card(domain, strategy, current, busy_target, show_labels, on_pick):
    """一张策略卡片；返回 ``GtkToggleButton``。

    GTK 4.22 的 ``GtkCheckButton`` 没有隐藏左侧指示的接口，卡片改用
    ``GtkToggleButton``（``card`` 样式）并把无障碍角色设为复选框，点按语义
    与单选一致：当前策略的那张保持按下，点按其它卡即切换。
    """
    card = Gtk.ToggleButton(css_classes=["card"],
                            active=strategy.id == current)
    card.set_accessible_role(Gtk.AccessibleRole.CHECKBOX)
    card.update_property([Gtk.AccessibleProperty.LABEL],
                         [accessible_name(domain, strategy.id)])
    card.update_property([Gtk.AccessibleProperty.DESCRIPTION],
                         [present.strategy_description(domain,
                                                       strategy.id)])

    box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=4)
    box.set_margin_top(CARD_PADDING)
    box.set_margin_bottom(CARD_PADDING)
    box.set_margin_start(CARD_PADDING)
    box.set_margin_end(CARD_PADDING)

    diagram = Diagram(diagram_key(domain, strategy.id),
                      show_labels=show_labels,
                      height=CARD_DIAGRAM_HEIGHT)
    diagram.set_hexpand(True)
    diagram.set_margin_bottom(CARD_DIAGRAM_GAP)
    box.append(diagram)

    title = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL,
                    spacing=8, valign=Gtk.Align.CENTER)
    name = _wrapping_label(_NAME_CHARS,
                           label=present.strategy_name(domain, strategy.id),
                           xalign=0, hexpand=True,
                           css_classes=["heading"])
    if not _has_name(domain, strategy):
        name.add_css_class("monospace")
    title.append(name)
    if strategy.id == busy_target:
        title.append(Adw.Spinner(valign=Gtk.Align.CENTER))
    elif strategy.id == current:
        check = Gtk.Image.new_from_icon_name("object-select-symbolic")
        check.set_pixel_size(16)
        check.add_css_class("accent")
        title.append(check)
    box.append(title)

    box.append(_wrapping_label(
        _DETAIL_CHARS, label=present.strategy_description(domain, strategy.id),
        xalign=0, css_classes=["caption", "dimmed"]))

    footer = Gtk.Box(orientation=Gtk.Orientation.HORIZONTAL, spacing=8,
                     valign=Gtk.Align.END)
    footer.set_margin_top(CARD_FOOTER_GAP)
    loader = "" if strategy.id in ("", "none") else strategy.id
    footer.append(_wrapping_label(_ID_CHARS, label=loader, xalign=0,
                                  hexpand=True,
                                  css_classes=["caption", "dimmed",
                                               "policy-id"]))
    if strategy.suited_for:
        footer.append(_wrapping_label(_SUITED_CHARS,
                                      label=strategy.suited_for, xalign=1,
                                      css_classes=["caption"]))
    box.append(footer)

    card.set_child(box)
    if busy_target is not None:
        card.set_sensitive(False)
    card.connect("toggled", _on_toggled, strategy.id, current, on_pick)
    return card


def _on_toggled(card, strategy_id, current, on_pick):
    """点按卡片即切换；当前策略的那张保持选中。"""
    checked = strategy_id == current
    if card.get_active() == checked:
        return
    if checked:
        # 再点一次当前策略不该取消选中，交给下一次刷新恢复
        card.set_active(True)
        return
    on_pick(strategy_id)


def build_section(domain, group_key, description, strategies, current,
                  busy_target, show_labels, on_pick):
    """一个分组：标题（组名与目录给出的说明）加策略卡片栅格。"""
    section = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)

    header = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2,
                     valign=Gtk.Align.CENTER)
    header.set_size_request(-1, SECTION_HEADER_HEIGHT)
    header.append(_wrapping_label(_NAME_CHARS,
                                  label=present.group_name(group_key),
                                  xalign=0, css_classes=["heading"]))
    if description:
        header.append(_wrapping_label(_GROUP_DESC_CHARS, label=description,
                                      xalign=0,
                                      css_classes=["caption", "dimmed"]))
    section.append(header)

    flow = Gtk.FlowBox(selection_mode=Gtk.SelectionMode.NONE,
                       homogeneous=True,
                       column_spacing=CARD_SPACING,
                       row_spacing=CARD_SPACING,
                       min_children_per_line=1,
                       max_children_per_line=CARDS_PER_ROW,
                       valign=Gtk.Align.START)
    flow.set_focusable(False)
    for strategy in strategies:
        flow.append(build_card(domain, strategy, current, busy_target,
                               show_labels, on_pick))
    section.append(flow)
    return section


def build_empty(on_clear):
    """筛选后没有结果时的紧凑状态块。"""
    status = Adw.StatusPage(title=_("No policies found"))
    status.add_css_class("compact")
    button = Gtk.Button(label=_("Clear Filters"), halign=Gtk.Align.CENTER,
                        css_classes=["pill"])
    button.connect("clicked", lambda _button: on_clear())
    status.set_child(button)
    return status
