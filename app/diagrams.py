#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""diagrams.py — 调度策略示意图：几何定义与 GTK4 自绘。

每张图是一套固定几何语言的组合，画布为 320×124 逻辑单位，等比缩放到控件
实际宽度：

  * 蓝块 = 被优先处理，灰块 = 其他，虚线框 = 被移出；
  * 块圆角 4（数字块 5、分组框 8/10），核心标记为 19×19 描边方框加 7×7
    小方块，磁盘为 26×32 描边方框加半径 4.5 的圆；
  * 线宽 1.4，虚线 3.5/3（移出的块）与 2/3（合并切线）；核心高亮线宽 2。

模块只描述几何，颜色全部由调用方按主题算好后传入（``Palette``），字号
由控件 Pango 上下文里的字体描述按比例换算，因此深浅色主题、系统字体与
缩放都能跟随。

文字分三档，尺寸取自原型的 CSS 字号并以原型正文 14.667px 为基准：

  * 图上标签：10.5px、字重 600、dim 色；
  * 数字块数字：13px、字重 700，蓝块上用背景色（与白字等效）、灰块上用
    前景色；
  * 占位图名称：13px、字重 700、等宽族。

标签文案经 gettext；caption 同时用于详情页说明与无障碍名称。没有示意图
的策略走 ``draw_placeholder``（斜纹底 + 居中的名称块）。
"""

import math
from typing import NamedTuple

import gi

gi.require_version("Gtk", "4.0")
try:
    gi.require_version("Adw", "1.0")
except ValueError:  # 新版 typelib 注册的版本号是 "1"，旧的是 "1.0"
    gi.require_version("Adw", "1")

from gi.repository import Adw, Gdk, Graphene, Gsk, Pango, PangoCairo

import i18n

_ = i18n._

CANVAS_WIDTH = 320.0
CANVAS_HEIGHT = 124.0

# 原型正文 14.667px（11pt @96dpi）。图上字号按与它的比例换算，不写死像素。
_BODY_PX = 14.667


# ---------------------------------------------------------------------------
# 颜色
# ---------------------------------------------------------------------------
class Palette(NamedTuple):
    """一张图用到的全部颜色，全部由主题推导，不含固定色值。

    accent        强调色（蓝块、高亮线、高亮核心与引脚）
    grey          灰块：前景色 20% 不透明
    line          普通连线：前景色 10% 不透明
    dim           dim 色（描边核心、普通文字、移出虚线）：前景色 55% 不透明
    cut           合并切线：背景色 50% 不透明
    on_accent_fg  蓝块上的数字：主题的 accent_fg_color
    fg            数字块在灰块上的数字：普通前景色
    """

    accent: Gdk.RGBA
    grey: Gdk.RGBA
    line: Gdk.RGBA
    dim: Gdk.RGBA
    cut: Gdk.RGBA
    on_accent_fg: Gdk.RGBA
    fg: Gdk.RGBA


def _rgba(source, alpha):
    """复制一个 Gdk.RGBA 并把不透明度设为 alpha。"""
    return Gdk.RGBA(source.red, source.green, source.blue, alpha)


def _lookup(widget, names):
    """从控件所在主题取命名颜色；主题缺少全部候选名时显式报错。"""
    context = widget.get_style_context()
    for name in names:
        found, colour = context.lookup_color(name)
        if found:
            return colour
    raise RuntimeError("diagrams: 主题缺少命名颜色 %s" % "/".join(names))


def _accent_color(widget):
    """系统强调色的普通色。

    Adw 1.6 起由 StyleManager 给出；更早的版本没有该接口，此时取主题的
    accent_bg_color（同一强调色）。
    """
    manager = Adw.StyleManager.get_default()
    getter = getattr(manager, "get_accent_color_rgba", None)
    if getter is not None:
        try:
            return getter()
        except TypeError:
            return getter(manager.get_accent_color())
    return _lookup(widget, ("accent_bg_color", "theme_selected_bg_color"))


def palette_from_widget(widget):
    """按控件当前主题算出绘图用色。"""
    fg = widget.get_color()
    bg = _lookup(widget, ("window_bg_color", "theme_bg_color"))
    return Palette(
        accent=_accent_color(widget),
        grey=_rgba(fg, 0.20),
        line=_rgba(fg, 0.10),
        dim=_rgba(fg, 0.55),
        cut=_rgba(bg, 0.5),
        on_accent_fg=_lookup(widget, ("accent_fg_color", "theme_selected_fg_color")),
        fg=_rgba(fg, 1.0),
    )


# ---------------------------------------------------------------------------
# 几何：与原型 dia.js 一一对应的积木
#
# 绘制操作先收集成列表再统一画，顺序即叠放顺序（后画的在上）。
# ---------------------------------------------------------------------------
_Y = (10, 40, 70, 100)


class _Canvas:
    """收集一张图的绘制操作。坐标单位为 320×124 逻辑单位。"""

    def __init__(self):
        self.ops = []

    def fill(self, x, y, w, h, rx, kind):
        self.ops.append(("fill", float(x), float(y), float(w), float(h),
                         float(rx), kind))

    def block(self, x, y, w, kind="g", h=16, rx=4):
        """``b()``：一块，默认高 16、圆角 4；``kind='x'`` 为移出虚线框。"""
        if kind == "x":
            self.stroke_rect(x, y, w, h, rx, "x")
        else:
            self.fill(x, y, w, h, rx, kind)

    def stroke_rect(self, x, y, w, h, rx, kind):
        self.ops.append(("round", float(x), float(y), float(w), float(h),
                         float(rx), kind))

    def circle(self, cx, cy, r, kind):
        self.ops.append(("circle", float(cx), float(cy), float(r), kind))

    def path(self, segments, kind):
        self.ops.append(("path", segments, kind))

    def line(self, x1, y1, x2, y2, kind="line"):
        self.path((("M", x1, y1), ("L", x2, y2)), kind)

    def cubic(self, x1, y1, x2, y2, kind="line"):
        """``cv()``：中点控制的三次贝塞尔。"""
        mx = (x1 + x2) / 2.0
        self.path((("M", x1, y1), ("C", mx, y1, mx, y2, x2, y2)), kind)

    def text(self, x, y, string, anchor="start"):
        self.ops.append(("text", float(x), float(y), string, anchor))


def _core(cv, y, on=False):
    """一个核心 + 它的运行队列标记。"""
    cv.stroke_rect(13, y - 1.5, 19, 19, 5, "core_on" if on else "core")
    cv.fill(19, y + 4.5, 7, 7, 1.5, "pin_on" if on else "pin")


def _lanes(cv):
    for y in _Y:
        _core(cv, y)
        cv.line(40, y + 8, 308, y + 8)


def _cells(cv, y, count, emit, h=28):
    """一排 ``count`` 个 25 宽的块，起点 16，步长 29.3。"""
    for i in range(count):
        emit(i, 16 + i * 29.3, y, h)


def _num(cv, x, y, w, label, kind):
    """磁盘请求编号块：高 30、圆角 5，数字居中。"""
    cv.fill(x, y, w, 30, 5, kind)
    cv.ops.append(("text", x + w / 2.0, y + 20, label, "middle",
                   "num_on" if kind == "a" else "num"))


def _disk(cv, y):
    cv.stroke_rect(13, y - 1, 26, 32, 5, "core")
    cv.circle(26, y + 12, 4.5, "pin")


# ---------------------------------------------------------------------------
# 32 张图
# ---------------------------------------------------------------------------
def _scx_agent(cv):
    _lanes(cv)
    for i, (p, q) in enumerate(((52, 40), (44, 0), (70, 34), (36, 46))):
        x = 48
        cv.block(x, _Y[i], p, "a")
        x += p + 4
        if q:
            cv.block(x, _Y[i], q, "a")
            x += q + 4
        cv.block(x, _Y[i], 46, "g")
        cv.block(x + 50, _Y[i], 30 if i % 2 else 58, "g")


def _none(cv):
    _lanes(cv)
    for i, y in enumerate(_Y):
        for j in range(7):
            cv.block(48 + j * 35, y, 31, "a" if j % 3 == i % 3 else "g")


def _cax_s3fifo(cv):
    cv.text(16, 16, _("Watched"))
    _cells(cv, 22, 3,
           lambda i, x, y, h, cv=cv: cv.block(x, y, 25,
                                              "a" if i == 1 else "g", h))
    cv.line(62, 53, 62, 70, "line_ar")
    _cells(cv, 74, 10,
           lambda i, x, y, h, cv=cv: cv.block(x, y, 25,
                                              "a" if i < 4 else "g", h))
    cv.text(16, 118, _("Kept long"))
    cv.block(118, 22, 25, "x", 28)
    cv.text(150, 40, _("Used once, evicted"))


def _cax_mru(cv):
    cv.text(16, 30, _("Just used"))
    cv.text(304, 30, _("Long unused"), "end")

    def emit(i, x, y, h):
        if i == 0:
            cv.block(x, y + 22, 25, "x", h)
        else:
            cv.block(x, y, 25, "a" if i > 5 else "g", h)

    _cells(cv, 56, 10, emit)
    cv.line(16, 48, 304, 48)


def _cax_lhd(cv):
    heights = (62, 40, 84, 28, 70, 14, 52, 90, 36, 58)

    def emit(i, x, _y, _h):
        height = heights[i]
        kind = "x" if height == 14 else ("a" if height > 55 else "g")
        cv.block(x, 108 - height, 25, kind, height)

    _cells(cv, 0, 10, emit)


def _cache_none(cv):
    cv.text(16, 30, _("Just used"))
    cv.text(304, 30, _("Long unused"), "end")

    def emit(i, x, y, h):
        if i == 9:
            cv.block(x, y + 22, 25, "x", h)
        else:
            cv.block(x, y, 25, "a" if i < 4 else "g", h)

    _cells(cv, 56, 10, emit)
    cv.line(16, 48, 304, 48)


def _iox_wedf(cv):
    _disk(cv, 46)
    for i, (label, kind) in enumerate((("4", "a"), ("2", "a"), ("1", "g"),
                                       ("3", "g"), ("5", "g"))):
        _num(cv, 54 + i * 50, 46, 42, label, kind)
    cv.text(54, 100, _("Expiring soon"))
    cv.text(154, 100, _("Time left"))
    cv.line(54, 86, 146, 86, "line_on")
    cv.line(154, 86, 296, 86)


def _iox_fifo(cv):
    _disk(cv, 46)
    for i, label in enumerate("12345"):
        _num(cv, 54 + i * 50, 46, 42, label, "g" if i else "a")


def _iox_merge(cv):
    _disk(cv, 46)
    cv.block(54, 46, 104, "a", 30)
    for i in range(3):
        cv.line(80 + i * 26, 50, 80 + i * 26, 72, "cut")
    for y in (24, 48, 74, 98):
        cv.cubic(164, 61, 196, y)
    for y in (15, 39, 65, 89):
        cv.block(202, y, 24, "g", 18)
        cv.block(232, y, 24, "g", 18)


def _scx_bpfland(cv):
    for j, y in enumerate((24, 76)):
        _core(cv, y + 2)
        cv.line(40, y + 10, 308, y + 10)
        rows = ((12, "a"), (20, "a"), (92, "g"), (70, "g")) if j else \
               ((16, "a"), (12, "a"), (18, "a"), (74, "g"), (60, "g"))
        x = 48
        for w, kind in rows:
            cv.block(x, y, w, kind, 20)
            x += w + 4


def _scx_lavd(cv):
    _core(cv, 88)
    for i, height in enumerate((92, 80, 66, 42, 34, 26, 20, 14)):
        cv.block(48 + i * 32.5, 108 - height, 26,
                 "a" if i < 3 else "g", height)
    cv.line(44, 112, 308, 112)


def _scx_cosmos(cv):
    _lanes(cv)
    for i, count in enumerate((3, 5, 2, 4)):
        for j in range(count):
            cv.block(48 + j * 50, _Y[i], 44, "a" if i == 1 else "g")


def _scx_eevdf(cv):
    for i, (x, w) in enumerate(((40, 70), (62, 130), (50, 176), (96, 150),
                                (84, 206))):
        cv.block(x, 6 + i * 23, w, "g" if i else "a", 15)
        cv.line(x + w + 5, 3 + i * 23, x + w + 5, 24 + i * 23, "line_ar")
    _core(cv, 4, True)


def _scx_flash(cv):
    _core(cv, 52)
    for i, w in enumerate((12, 18, 28, 40, 48)):
        cv.stroke_rect(48 + i * 53, 42, 48, 40, 5, "x")
        cv.block(48 + i * 53, 42, w, "a" if i < 2 else "g", 40)


def _scx_cake(cv):
    _lanes(cv)
    for i, row in enumerate(((90, 60), (70, 96), (), (120, 40))):
        x = 48
        for w in row:
            cv.block(x, _Y[i], w, "g")
            x += w + 4
    _core(cv, 70, True)
    cv.block(48, 70, 62, "a")


def _scx_p2dq(cv):
    cv.block(16, 54, 34, "a")
    cv.cubic(54, 62, 112, 26, "line_ar")
    cv.cubic(54, 62, 112, 98, "line_on")
    for i in range(5):
        cv.block(120 + i * 36, 16, 32, "g", 20)
    cv.block(120, 88, 32, "g", 20)
    cv.block(156, 88, 32, "a", 20)
    cv.stroke_rect(113, 8, 195, 36, 8, "core")
    cv.stroke_rect(113, 80, 195, 36, 8, "core_on")


def _scx_rusty(cv):
    for j, x in enumerate((8, 166)):
        cv.stroke_rect(x, 8, 146, 108, 10, "core")
        for i, y in enumerate((24, 54, 84)):
            count = 4 if not j else (2 if i == 0 else 1)
            for k in range(count):
                cv.block(x + 12 + k * 31, y - 4, 27, "g", 22)
    cv.block(209, 50, 27, "a", 22)
    cv.cubic(142, 91, 206, 61, "line_on")


def _scx_beerland(cv):
    _lanes(cv)
    for i, count in enumerate((4, 5, 0, 3)):
        for j in range(count):
            cv.block(48 + j * 44, _Y[i], 40, "g")
    cv.block(48, 70, 40, "a")
    cv.path((("M", 268, 48), ("C", 292, 48, 292, 78, 262, 78),
             ("L", 96, 78)), "line_on")


def _scx_pandemonium(cv):
    for i, height in enumerate((92, 74, 82, 58, 64, 46, 40, 34, 36, 34)):
        cv.block(16 + i * 29.3, 112 - height, 25,
                 "a" if i > 6 else "g", height)
    cv.path((("M", 12, 70), ("L", 308, 70)), "x")


def _scx_mlfq(cv):
    for i, w in enumerate((28, 56, 112, 224)):
        cv.block(48, _Y[i], w, "g" if i else "a")
        _core(cv, _Y[i])
    cv.path((("M", 296, 108), ("C", 318, 108, 318, 18, 292, 18),
             ("L", 86, 18)), "line_on")


def _scx_flow(cv):
    cv.block(16, 20, 44, "a", 24)
    cv.cubic(64, 32, 112, 62, "line_on")
    cv.block(118, 50, 44, "a", 24)
    cv.cubic(166, 62, 214, 92, "line_on")
    cv.block(220, 80, 44, "a", 24)
    cv.block(118, 8, 90, "g", 24)
    cv.block(212, 8, 70, "g", 24)
    cv.block(16, 86, 120, "g", 24)


def _cax_mglru(cv):
    for g in range(4):
        cv.stroke_rect(12 + g * 75, 28, 70, 72, 8, "core")
        for i in range(4):
            x = 21 + g * 75 + (i % 2) * 28
            y = 36 + (i >> 1) * 30
            if g == 3 and i > 1:
                cv.block(x, y, 24, "x", 25)
            else:
                cv.block(x, y, 24, "g" if g else "a", 25)
    cv.text(12, 18, _("Newest"))
    cv.text(307, 18, _("Oldest"), "end")


def _cax_sampling(cv):
    picked = (3, 8, 12, 17, 21, 26)
    for row, y in enumerate((14, 48, 82)):
        def emit(i, x, y, h, row=row):
            k = row * 10 + i
            if k == 17:
                cv.block(x, y, 25, "x", h)
            else:
                cv.block(x, y, 25, "a" if k in picked else "g", h)

        _cells(cv, y, 10, emit)


def _cax_get_scan(cv):
    cv.text(16, 16, _("Normal use"))
    _cells(cv, 22, 10,
           lambda i, x, y, h, cv=cv: cv.block(x, y, 25,
                                              "a" if i < 8 else "g", h))
    cv.text(16, 70, _("Bulk scan"))
    _cells(cv, 76, 10,
           lambda i, x, y, h, cv=cv: cv.block(x, y, 25,
                                              "x" if i > 5 else "g", h))


def _cax_fifo(cv):
    cv.text(16, 30, _("Just read"))
    cv.text(304, 30, _("Read earliest"), "end")

    def emit(i, x, y, h):
        if i == 9:
            cv.block(x, y + 22, 25, "x", h)
        else:
            cv.block(x, y, 25, "a" if i in (1, 4, 7, 8) else "g", h)

    _cells(cv, 56, 10, emit)
    cv.line(16, 48, 304, 48)


def _iox_sp_edf(cv):
    _disk(cv, 46)
    for i in range(5):
        cv.block(54 + i * 22, 46, 18, "a", 30)
    cv.block(166, 46, 66, "g", 30)
    cv.block(236, 46, 66, "g", 30)


def _iox_prio(cv):
    _disk(cv, 46)
    cv.text(74, 14, _("Reads and small requests"))
    cv.text(74, 118, _("Large writes"))
    cv.cubic(44, 61, 72, 36, "line_on")
    cv.cubic(44, 61, 72, 88)
    for i in range(5):
        cv.block(76 + i * 46, 24, 42, "a", 26)
        cv.block(76 + i * 46, 76, 42, "g", 26)


def _iox_mq_deadline(cv):
    classes = ((_("Realtime"), 2), (_("Normal"), 4), (_("Idle"), 3))
    for r, (name, count) in enumerate(classes):
        cv.text(16, 28 + r * 38, name)
        cv.line(58, 24 + r * 38, 308, 24 + r * 38)
        for i in range(count):
            cv.block(62 + i * 60, 12 + r * 38, 54, "g" if r else "a", 24)


def _iox_kyber(cv):
    _disk(cv, 46)
    for i in range(3):
        cv.block(54 + i * 42, 46, 38, "a", 30)
    cv.line(186, 24, 186, 100, "line_on")
    for i in range(3):
        cv.block(196 + i * 38, 46, 34, "x", 30)
    cv.text(186, 16, _("Concurrency limit"), "middle")


def _iox_bfq(cv):
    _disk(cv, 46)
    for g, name in enumerate((_("App A"), _("App B"), _("App C"))):
        cv.text(56 + g * 86, 34, name)
        for i in range(2):
            cv.block(56 + g * 86 + i * 39, 46, 35, "g" if g else "a", 30)


def _iox_none(cv):
    _disk(cv, 46)
    for i in range(5):
        cv.stroke_rect(54 + i * 50, 46, 42, 30, 5, "x")


def _io_none(cv):
    _disk(cv, 16)
    _disk(cv, 76)
    for j, y in enumerate((16, 76)):
        for i in range(5):
            _num(cv, 54 + i * 50, y, 42, str(i + 1), "g" if i else "a")


# ---------------------------------------------------------------------------
# 文案
# ---------------------------------------------------------------------------
_CAPTIONS = {
    "scx_agent": _("Blue is the system agent, which gets more time"),
    "none": _("Every task gets a short turn in rotation"),
    "cax_s3fifo": _("New data is watched first and kept long once reused"),
    "cax_mru": _("The most recently used pages leave first"),
    "cax_lhd": _("Each page is scored and the lowest score leaves first"),
    "cache_none": _("Pages unused for the longest time leave first"),
    "iox_wedf": _("Requests that expire soonest are handled first"),
    "iox_fifo": _("Requests are handled in arrival order"),
    "iox_merge": _("Counts which neighbouring requests can be merged"),
    "scx_bpfland": _("Tasks that run only briefly go first"),
    "scx_lavd": _("Tasks most sensitive to latency go first"),
    "scx_cosmos": _("Tasks stay on the core they ran on"),
    "scx_eevdf": _("The earliest virtual deadline runs first"),
    "scx_flash": _("Tasks that yield early go first"),
    "scx_cake": _("An idle core is filled at once"),
    "scx_p2dq": _("Compares two core groups and picks the idler one"),
    "scx_rusty": _("Cores are grouped into zones and balanced when busy"),
    "scx_beerland": _("Each core queues alone and helps only when idle"),
    "scx_pandemonium": _("Wait time is held under the target automatically"),
    "scx_mlfq": _("The longer a task runs, the lower its level"),
    "scx_flow": _("A woken task keeps the score of its waker"),
    "cax_mglru": _("Eviction starts from the oldest generation"),
    "cax_sampling": _("Samples pages and evicts the least used"),
    "cax_get_scan": _("Pages read by a scan are evicted first"),
    "cax_fifo": _("The earliest read page leaves first, whatever its use"),
    "iox_sp_edf": _("Small requests go first, large ones still get a turn"),
    "iox_prio": _("Reads and small requests take the fast lane"),
    "iox_mq_deadline": _("Three classes first, then deadline and position"),
    "iox_kyber": _("When it slows down, fewer requests run at once"),
    "iox_bfq": _("Each app takes its turn with one budget"),
    "iox_none": _("No request is accepted"),
    "io_none": _("Each disk orders its own requests"),
}

_BUILDERS = {
    "scx_agent": _scx_agent,
    "none": _none,
    "cax_s3fifo": _cax_s3fifo,
    "cax_mru": _cax_mru,
    "cax_lhd": _cax_lhd,
    "cache_none": _cache_none,
    "iox_wedf": _iox_wedf,
    "iox_fifo": _iox_fifo,
    "iox_merge": _iox_merge,
    "scx_bpfland": _scx_bpfland,
    "scx_lavd": _scx_lavd,
    "scx_cosmos": _scx_cosmos,
    "scx_eevdf": _scx_eevdf,
    "scx_flash": _scx_flash,
    "scx_cake": _scx_cake,
    "scx_p2dq": _scx_p2dq,
    "scx_rusty": _scx_rusty,
    "scx_beerland": _scx_beerland,
    "scx_pandemonium": _scx_pandemonium,
    "scx_mlfq": _scx_mlfq,
    "scx_flow": _scx_flow,
    "cax_mglru": _cax_mglru,
    "cax_sampling": _cax_sampling,
    "cax_get_scan": _cax_get_scan,
    "cax_fifo": _cax_fifo,
    "iox_sp_edf": _iox_sp_edf,
    "iox_prio": _iox_prio,
    "iox_mq_deadline": _iox_mq_deadline,
    "iox_kyber": _iox_kyber,
    "iox_bfq": _iox_bfq,
    "iox_none": _iox_none,
    "io_none": _io_none,
}

DIAGRAM_KEYS = frozenset(_BUILDERS)


def caption(key):
    """图的说明文字（已翻译）；没有对应图时返回空串。

    译文在模块导入时随 ``_CAPTIONS`` 一起定下来（那时 gettext 已就绪）。
    """
    return _CAPTIONS.get(key, "")


# ---------------------------------------------------------------------------
# 绘制
# ---------------------------------------------------------------------------
_FILL_COLOUR = {
    "a": lambda p: p.accent,
    "g": lambda p: p.grey,
    "pin": lambda p: p.dim,
    "pin_on": lambda p: p.accent,
}

_STROKE = {
    # kind: (线宽, 虚线, 颜色)
    "core": (1.4, (), lambda p: p.dim),
    "core_on": (2.0, (), lambda p: p.accent),
    "line": (1.4, (), lambda p: p.line),
    "line_on": (1.4, (), lambda p: p.accent),
    "line_ar": (1.4, (), lambda p: p.dim),
    "x": (1.4, (3.5, 3.0), lambda p: p.dim),
    "cut": (1.4, (2.0, 3.0), lambda p: p.cut),
}

_TEXT_STYLE = {
    # style: (字号与正文字号的比例, 字重, 取色)
    "label": (10.5 / _BODY_PX, Pango.Weight.SEMIBOLD, lambda p: p.dim),
    "num": (13.0 / _BODY_PX, Pango.Weight.BOLD, lambda p: p.fg),
    "num_on": (13.0 / _BODY_PX, Pango.Weight.BOLD, lambda p: p.on_accent_fg),
    "name": (13.0 / _BODY_PX, Pango.Weight.BOLD, lambda p: p.fg),
}


def _font(font, style, scale):
    """按比例缩放字体描述：原型字号相对正文字号的比例 × 画布缩放。

    不写死像素或点数，只按控件自己的字体大小等比换算，因此系统字体与
    缩放变化时图内文字跟着变。
    """
    ratio, weight, _colour = _TEXT_STYLE[style]
    description = font.copy()
    description.set_size(max(1, int(round(font.get_size() * ratio * scale))))
    description.set_weight(weight)
    return description


def _layout_cache(font, scale):
    context = PangoCairo.FontMap.get_default().create_context()
    layouts = {}
    for style in _TEXT_STYLE:
        layouts[style] = Pango.Layout(context)
        layouts[style].set_font_description(_font(font, style, scale))
    return layouts


def _add_text(layout, string):
    layout.set_text(string, -1)
    return layout


def _draw_text(snapshot, op, layouts, palette, scale, offset_y):
    _tag, x, y, string, anchor = op[:5]
    style = op[5] if len(op) > 5 else "label"
    layout = _add_text(layouts[style], string)
    width = layout.get_size()[0] / Pango.SCALE
    if anchor == "middle":
        offset = width / 2.0
    elif anchor == "end":
        offset = width
    else:
        offset = 0.0
    baseline = layout.get_baseline() / Pango.SCALE
    snapshot.save()
    snapshot.translate(Graphene.Point().init(x * scale - offset,
                                             offset_y + y * scale - baseline))
    snapshot.append_layout(layout, _TEXT_STYLE[style][2](palette))
    snapshot.restore()


def _build_path(segments):
    builder = Gsk.PathBuilder.new()
    for segment in segments:
        command = segment[0]
        if command == "M":
            builder.move_to(segment[1], segment[2])
        elif command == "L":
            builder.line_to(segment[1], segment[2])
        elif command == "C":
            builder.cubic_to(segment[1], segment[2], segment[3], segment[4],
                             segment[5], segment[6])
        else:
            raise ValueError("diagrams: 未知路径指令 %r" % (command,))
    return builder.to_path()


def _draw_shape(snapshot, op, palette):
    tag = op[0]
    if tag == "fill":
        _, x, y, w, h, rx, kind = op
        rect = Graphene.Rect().init(x, y, w, h)
        rounded = Gsk.RoundedRect()
        rounded.init_from_rect(rect, rx)
        snapshot.push_rounded_clip(rounded)
        snapshot.append_color(_FILL_COLOUR[kind](palette), rect)
        snapshot.pop()
    elif tag == "round":
        _, x, y, w, h, rx, kind = op
        rect = Graphene.Rect().init(x, y, w, h)
        rounded = Gsk.RoundedRect()
        rounded.init_from_rect(rect, rx)
        builder = Gsk.PathBuilder.new()
        builder.add_rounded_rect(rounded)
        _stroke(snapshot, builder.to_path(), kind, palette)
    elif tag == "circle":
        _, cx, cy, radius, kind = op
        builder = Gsk.PathBuilder.new()
        builder.add_circle(Graphene.Point().init(cx, cy), radius)
        snapshot.append_fill(builder.to_path(), Gsk.FillRule.WINDING,
                             _FILL_COLOUR[kind](palette))
    elif tag == "path":
        _stroke(snapshot, _build_path(op[1]), op[2], palette)
    else:
        raise ValueError("diagrams: 未知绘制操作 %r" % (tag,))


def _stroke(snapshot, path, kind, palette):
    width, dash, colour = _STROKE[kind]
    stroke = Gsk.Stroke.new(width)
    if dash:
        stroke.set_dash(list(dash))
    snapshot.append_stroke(path, stroke, colour(palette))


def _paint(snapshot, ops, width, height, palette, font, show_labels):
    scale = width / CANVAS_WIDTH
    if scale <= 0 or height <= 0:
        return
    offset_y = (height - CANVAS_HEIGHT * scale) / 2.0
    layouts = _layout_cache(font, scale) if show_labels else {}
    snapshot.push_clip(Graphene.Rect().init(0, 0, width, height))
    for op in ops:
        if op[0] == "text":
            if not show_labels:
                continue
            _draw_text(snapshot, op, layouts, palette, scale, offset_y)
            continue
        snapshot.save()
        snapshot.translate(Graphene.Point().init(0, offset_y))
        snapshot.scale(scale, scale)
        _draw_shape(snapshot, op, palette)
        snapshot.restore()
    snapshot.pop()


def draw(snapshot, key, width, height, palette, font, show_labels):
    """把 ``key`` 对应的示意图画进 ``snapshot``。

    画布按 320×124 等比缩放到 ``width``，上下多出的高度里居中；未知 key
    抛 KeyError（占位图走 :func:`draw_placeholder`）。
    """
    builder = _BUILDERS[key]
    canvas = _Canvas()
    builder(canvas)
    _paint(snapshot, canvas.ops, width, height, palette, font, show_labels)


def draw_placeholder(snapshot, width, height, palette, font, text):
    """没有示意图时的占位图：45° 斜纹底 + 居中的名称块。"""
    scale = width / CANVAS_WIDTH
    if scale <= 0 or height <= 0:
        return
    step = 8.0 * math.sqrt(2.0)
    snapshot.push_clip(Graphene.Rect().init(0, 0, width, height))
    stripe = Gsk.Stroke.new(1.0 * scale)
    builder = Gsk.PathBuilder.new()
    x = -height
    while x < width:
        builder.move_to(x, height)
        builder.line_to(x + height, 0)
        x += step * scale
    snapshot.append_stroke(builder.to_path(), stripe, palette.line)
    if text:
        layout = _add_text(_layout_for(font, "name", scale), text)
        layout.set_width(int(max(0.0, width - 32.0 * scale) * Pango.SCALE))
        layout.set_ellipsize(Pango.EllipsizeMode.END)
        text_width = min(layout.get_size()[0] / Pango.SCALE,
                         max(0.0, width - 32.0 * scale))
        line_height = layout.get_size()[1] / Pango.SCALE
        pad_x = 9.0 * scale
        pad_y = 3.0 * scale
        chip = Graphene.Rect().init((width - text_width - 2 * pad_x) / 2.0,
                                    (height - line_height - 2 * pad_y) / 2.0,
                                    text_width + 2 * pad_x,
                                    line_height + 2 * pad_y)
        chip_round = Gsk.RoundedRect()
        chip_round.init_from_rect(chip, 6.0 * scale)
        snapshot.push_rounded_clip(chip_round)
        snapshot.append_color(palette.on_accent_fg, chip)
        snapshot.pop()
        snapshot.save()
        snapshot.translate(Graphene.Point().init(chip.origin.x + pad_x,
                                                 chip.origin.y + pad_y))
        snapshot.append_layout(layout, palette.fg)
        snapshot.restore()
    snapshot.pop()


def _layout_for(font, style, scale):
    """单档字体描述的 Pango 布局（等宽族用于占位图的名称）。"""
    context = PangoCairo.FontMap.get_default().create_context()
    layout = Pango.Layout(context)
    description = _font(font, style, scale)
    description.set_family("monospace")
    layout.set_font_description(description)
    return layout
