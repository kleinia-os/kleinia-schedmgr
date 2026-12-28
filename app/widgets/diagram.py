#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""diagram.py — 策略示意图控件。

``Diagram`` 把 :mod:`diagrams` 的几何画到自己的分配区域里：

  * 默认高度随宽度按 320×124 等比（``Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH``），
    宽度由父容器决定，所以概览行里能铺满；给定 ``height`` 时改用固定高度
    （策略卡片按原型固定 81 高）；
  * 固定尺寸模式可以用 :meth:`Diagram.set_fixed_size` 同时指定外框尺寸与
    绘制区内边距：外框就是资源页示意图框的 380×168，几何画在左右 14、
    上 20、下 12 的内区里，圆角淡底铺满外框；
  * 颜色与字号在每次绘制时从控件所在主题与字体上下文取，深浅色切换、
    系统字号与缩放变化都无需重建控件；
  * 无障碍：有图的控件角色为图片，名称是「示意图：<说明>」；没有示意图的
    策略画占位图，角色为标签，名称就是那段占位文字；
  * ``show_labels=False`` 对应概览行里的小图：只保留块与数字，不画文字
    标签（概览行高度有限，标签会互相挤压）；
  * ``backdrop=True`` 在图下垫一层卡片圆角的前景色淡底（前景色 3.5% 不
    透明度），用于概览行与资源页的示意图框；策略卡片里的图不加底色。

控件本身不接受输入，也不持有任何全局状态；``key`` 变化后重画并同步无障碍
名称。
"""

import gi

gi.require_version("Gtk", "4.0")

from gi.repository import Gsk, Graphene, Gtk

import i18n

_ = i18n._

import diagrams

# 示意图框垫底的圆角：与主题的卡片圆角一致（规范：卡片圆角 12）
BACKDROP_RADIUS = 12.0
BACKDROP_ALPHA = 0.035


class Diagram(Gtk.Widget):
    """一张 320×124 的策略示意图。"""

    __gtype_name__ = "SchedMgrDiagram"

    def __init__(self, key, show_labels=True, backdrop=False, height=None):
        super().__init__()
        self._key = key
        self._show_labels = show_labels
        self._backdrop = backdrop
        self._height = height
        self._inset = (0, 0, 0, 0)
        self._sync_accessible()

    def set_fixed_size(self, width, height, inset=(0, 0, 0, 0)):
        """固定外框尺寸，并把几何画在 ``inset`` 指定的内区里。

        ``inset`` 是 ``(左, 上, 右, 下)``；外框的圆角淡底仍铺满整个控件，
        因此示意图框的尺寸可以独立于图本身的 320×124 比例。
        """
        self._height = height
        self._inset = inset
        self.set_size_request(width, height)
        self.queue_resize()

    @property
    def key(self):
        return self._key

    @key.setter
    def key(self, value):
        if value == self._key:
            return
        self._key = value
        self._sync_accessible()
        self.queue_draw()

    @property
    def caption(self):
        """图的说明文字（已翻译）；没有示意图时为空串。"""
        return diagrams.caption(self._key)

    def _sync_accessible(self):
        text = self.caption
        if text:
            self.set_accessible_role(Gtk.AccessibleRole.IMG)
            self.update_property([Gtk.AccessibleProperty.LABEL],
                                 [_("Diagram: %s") % text])
        else:
            self.set_accessible_role(Gtk.AccessibleRole.LABEL)
            self.update_property([Gtk.AccessibleProperty.LABEL], [self._key])

    def do_get_request_mode(self):
        if self._height is not None:
            return Gtk.SizeRequestMode.CONSTANT_SIZE
        return Gtk.SizeRequestMode.HEIGHT_FOR_WIDTH

    def do_measure(self, orientation, for_size):
        if orientation == Gtk.Orientation.HORIZONTAL:
            return -1, -1, -1, -1
        if self._height is not None:
            return self._height, self._height, -1, -1
        if for_size < 0:
            # 不知道宽度时按已分配的宽度估算；min 与 natural 必须保持一致，
            # 否则 GtkBox 会报 natural < min 并把控件压扁
            for_size = max(self.get_width(), 0)
        height = int(round(for_size * diagrams.CANVAS_HEIGHT
                           / diagrams.CANVAS_WIDTH))
        return 0, height, -1, -1

    def do_snapshot(self, snapshot):
        width = float(self.get_width())
        height = float(self.get_height())
        if width <= 0 or height <= 0:
            return
        palette = diagrams.palette_from_widget(self)
        font = self.get_pango_context().get_font_description()
        if self._backdrop:
            rect = Graphene.Rect().init(0.0, 0.0, width, height)
            rounded = Gsk.RoundedRect()
            rounded.init_from_rect(rect, BACKDROP_RADIUS)
            tint = self.get_color()
            tint.alpha = BACKDROP_ALPHA
            snapshot.push_rounded_clip(rounded)
            snapshot.append_color(tint, rect)
            snapshot.pop()
        left, top, right, bottom = self._inset
        inner_width = width - left - right
        inner_height = height - top - bottom
        if inner_width <= 0 or inner_height <= 0:
            return
        snapshot.save()
        snapshot.translate(Graphene.Point().init(left, top))
        if self.caption:
            diagrams.draw(snapshot, self._key, inner_width, inner_height,
                          palette, font, self._show_labels)
        else:
            diagrams.draw_placeholder(snapshot, inner_width, inner_height,
                                      palette, font, self._key)
        snapshot.restore()
