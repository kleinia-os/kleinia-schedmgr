#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""connection.py — 连接与失败横幅的状态（kleinia-ui 共享层）。

窗口持有两个 :class:`BannerState`（连接横幅、失败横幅），每个页面把
自己的 ``Adw.Banner`` 绑到同一份状态上，于是换页时横幅不会丢失，
状态变化也只在一处发生。

状态对象上的回调不是 GObject 属性，切换时整体替换：

  * 连接横幅：``set(title, button_label, on_button)``，例如
    “已断开” + “重试”；
  * 失败横幅：``set(title, detail_label=…, on_detail=…)``，例如
    “没能换成“交互优先”，已恢复“系统智能体优先”” + “详情”。

``Adw.Banner`` 自带的关闭按钮会先把 ``revealed`` 置回，再把状态清空；
两个方向都由 :func:`bind_connection_banner` /
:func:`bind_failure_banner` 接好。
"""

import gi

gi.require_version("Adw", "1")

from gi.repository import Adw, GObject  # noqa: E402


class BannerState(GObject.Object):
    """一条横幅的标题、按钮文字、按钮回调与可见性。"""

    __gtype_name__ = "KleiniaBannerState"

    title = GObject.Property(type=str, default="")
    button_label = GObject.Property(type=str, default="")
    detail_label = GObject.Property(type=str, default="")
    visible = GObject.Property(type=bool, default=False)

    def __init__(self):
        super().__init__()
        self.on_button = None
        self.on_detail = None

    def set(self, title, button_label="", on_button=None,
            detail_label="", on_detail=None):
        self.on_button = on_button
        self.on_detail = on_detail
        self.title = title
        self.button_label = button_label
        self.detail_label = detail_label
        self.visible = True

    def clear(self):
        self.on_button = None
        self.on_detail = None
        self.visible = False

    def invoke(self):
        """执行当前按钮的回调（连接横幅优先，失败横幅次之）。"""
        callback = self.on_button or self.on_detail
        if callback is not None:
            callback()


def _bind_common(banner, state):
    state.bind_property("title", banner, "title",
                        GObject.BindingFlags.SYNC_CREATE)
    state.bind_property("visible", banner, "revealed",
                        GObject.BindingFlags.SYNC_CREATE)
    banner.connect("notify::revealed", _on_revealed_changed, state)


def _on_revealed_changed(banner, _pspec, state):
    if state.visible and not banner.get_revealed():
        state.clear()


def bind_connection_banner(banner, state):
    """把连接横幅绑到 ``state``（标题、按钮文字、可见性、按钮回调）。"""
    _bind_common(banner, state)
    state.bind_property("button-label", banner, "button-label",
                        GObject.BindingFlags.SYNC_CREATE)
    banner.connect("button-clicked", lambda _banner: state.invoke())


def bind_failure_banner(banner, state):
    """把失败横幅绑到 ``state``；“详情”按钮由 ``detail_label`` 命名。"""
    _bind_common(banner, state)
    state.bind_property("detail-label", banner, "button-label",
                        GObject.BindingFlags.SYNC_CREATE)
    banner.connect("button-clicked", lambda _banner: state.invoke())
