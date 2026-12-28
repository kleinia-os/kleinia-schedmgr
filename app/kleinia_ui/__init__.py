#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""kleinia_ui — 调度管理器内共用的界面基础层。

模块划分：

  * :mod:`kleinia_ui.format` —— 相对时间短语与计数文案；
  * :mod:`kleinia_ui.state_view` —— 五状态容器（加载 / 空 / 错误 / 不可用 / 正常）；
  * :mod:`kleinia_ui.connection` —— 连接与失败横幅的状态对象及其与
    ``Adw.Banner`` 的绑定。

这一层按 kleinia-ui 的组件名组织，供应用内各页面共用；迁出为独立包时
接口保持不变。
"""

from . import connection, format, state_view  # noqa: F401
