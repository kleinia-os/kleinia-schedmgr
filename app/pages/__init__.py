#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""pages — 调度管理器的各个一级页面。

根页（概览）由 :mod:`pages.overview` 提供；资源页在同一个包里按域
分别构建，窗口通过 ``window.page_for()`` 惰性创建并缓存。
"""
