#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""format.py — 时间与计数文案的格式化（kleinia-ui 共享层）。

所有返回值都是已翻译的完整短语，调用方直接放进标签：

  * :func:`changed_phrase` —— 策略换上的时间，四种精度：刚刚 / 今天
    HH:MM / 昨天 HH:MM / 日期。``ts`` 是 Unix UTC 秒；``0`` 表示未知，
    返回空串。日期格式串本身经 gettext 翻译（英文 ``%b %-d``，中文
    ``%-m月%-d日``），不用手拼“几月几日”。
  * :func:`count_classes` —— 概览标题里的“%d 类资源换了策略”，用
    ngettext 处理单复数。
  * :func:`count_switched` —— 已换成非系统默认策略的可用域数量。

时间比较按本地时区进行：同一日历日内是“今天”，前一日是“昨天”，
其余显示日期；未来时间（时钟偏差）按“刚刚”处理。
"""

import gi

gi.require_version("GLib", "2.0")

from gi.repository import GLib  # noqa: E402

from i18n import _, _n  # noqa: E402

_JUST_NOW_SECONDS = 60


def _same_day(a, b):
    return (a.get_year() == b.get_year()
            and a.get_month() == b.get_month()
            and a.get_day_of_month() == b.get_day_of_month())


def changed_phrase(ts, now=None):
    """把 ``last_changed_at`` 换成“今天 14:06 换上”一类的短语。"""
    if not ts:
        return ""
    when = GLib.DateTime.new_from_unix_local(int(ts))
    now = now or GLib.DateTime.new_now_local()
    if now.difference(when) < _JUST_NOW_SECONDS * 1000000:
        return _("Switched on just now")
    if _same_day(when, now):
        return _("Switched on today at %s") % when.format("%H:%M")
    if _same_day(when, now.add_days(-1)):
        return _("Switched on yesterday at %s") % when.format("%H:%M")
    return _("Switched on %s") % when.format(_("%b %-d"))


def count_classes(n):
    """概览大标题：换过策略的资源类数量。"""
    return _n("%d resource class switched policy",
              "%d resource classes switched policy", n) % n


def count_switched(domains):
    """可用且当前策略不是系统默认的域数量。"""
    return sum(1 for domain in domains
               if domain.available and domain.current not in ("", "none"))
