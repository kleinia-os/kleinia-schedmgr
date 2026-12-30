#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""present.py — 域与策略的显示名、说明、分组与概览文案。

守护进程只在目录登记过策略时提供名称与说明，其余一律由界面回退：

  * 没有显示名 → 加载器 id（``scx_bpfland`` 一类）；
  * 没有说明 → “这个策略没有附带说明。”；
  * 没有分组 → “其他策略”，排在最后；
  * 分组没有说明 → 不显示说明行；
  * 没有运行策略（``current`` 为空或 ``none``）→ 优先用目录里 ``none``
    的显示名，目录没有时用“系统默认”。

资源页的卡片、菜单与页脚也用这里的函数取名，保证同一策略在各处
写法一致。``strategy`` 参数既接受目录里的 ``Strategy``，也接受 id 字符串。
"""

from i18n import _, daemon_  # noqa: E402

from kleinia_ui.format import count_classes, count_switched  # noqa: E402

_SYSTEM_DEFAULT = ("", "none")

_DOMAIN_ICONS = {
    "cpu": "power-profile-balanced-symbolic",
    "cache": "drive-multidisk-symbolic",
    "io": "drive-harddisk-symbolic",
    "gpu": "video-x-generic-symbolic",
    "net": "network-wireless-symbolic",
}


def domain_icon(kind):
    """域在侧栏使用的符号图标；未知类型用可执行文件占位。"""
    return _DOMAIN_ICONS.get(kind, "application-x-executable-symbolic")


def _strategy_id(strategy):
    return strategy.id if hasattr(strategy, "id") else strategy


def _lookup(domain, strategy_id):
    for strategy in domain.strategies:
        if strategy.id == strategy_id:
            return strategy
    return None


def strategy_name(domain, strategy):
    """策略的显示名；未登记名称时退回加载器 id。"""
    strategy_id = _strategy_id(strategy)
    if strategy_id in _SYSTEM_DEFAULT:
        entry = _lookup(domain, "none")
        if entry is not None and entry.name:
            return entry.name
        return _("System default")
    entry = _lookup(domain, strategy_id)
    if entry is not None and entry.name:
        return entry.name
    return strategy_id


def current_name(domain):
    """域当前策略的显示名；不可用域与没有运行策略时都是“系统默认”。"""
    if not domain.available:
        return _("System default")
    return strategy_name(domain, domain.current or "none")


def strategy_description(domain, strategy):
    """策略说明；目录没有提供时给出统一回退文案。"""
    entry = _lookup(domain, _strategy_id(strategy))
    if entry is not None and entry.description:
        return entry.description
    return _("This policy has no description.")


def mode_text(mode, scene):
    """域的模式文案，与 ``schedmgr status`` 的 ``Mode:`` 列逐字一致。

    msgid 属于守护进程的 kleinia-schedmgrd 域（与 CLI 同一批条目，走
    ``daemon_()``），因此两端在任一语言下措辞相同。``mode`` 不是 "auto"
    时为手动；``scene`` 是 wident 报告的主导场景，空串表示没有主导场景或
    wident 不在——守护进程此时照常按映射表里的 desktop 条目生效，所以
    "自动 · 场景：无" 的含义是"在自动模式下、没有跟随某个具体场景"。
    """
    if mode != "auto":
        return daemon_("manual")
    if scene:
        return daemon_("auto · scene: %s") % scene
    return daemon_("auto · scene: none")


def group_name(group):
    """分组名；空分组归入“其他策略”。"""
    return group or _("Other policies")


def group_description(domain, group):
    """分组的说明；目录没有登记时为空串（界面不显示说明行）。"""
    for key, description in domain.groups:
        if key == group:
            return description
    return ""


def headline(domains):
    """概览大标题：已换策略的资源类数量，或“全部使用系统默认”。"""
    switched = count_switched(domains)
    if switched == 0:
        return _("Everything uses the system default")
    return count_classes(switched)


def subtitle(domains):
    """概览副标题：全部默认 / 部分默认 / 全部已换三种说法。"""
    switched = count_switched(domains)
    if switched == 0:
        return _("Choose a policy to change how the system allocates resources.")
    remaining = [domain.title for domain in domains
                 if not (domain.available and domain.current not in _SYSTEM_DEFAULT)]
    if not remaining:
        return _("Turn any of them off to go back to the system default.")
    return _("%s use the system default.") % _(", ").join(remaining)
