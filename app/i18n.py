#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""i18n.py — io.kleinia.SchedMgr 的 gettext 初始化（GNOME 标准方案）。

约定：
  * 源串一律英文，用 ``_()`` 包裹；翻译放 ``locale/<lang>/LC_MESSAGES/``。
  * 域名 = 应用 id ``io.kleinia.SchedMgr``。
  * localedir 解析为一条按优先级排列的逐条目回退链：
      1. 环境变量 KLEINIA_SCHEDMGR_LOCALEDIR 指定的目录（测试/定制用）；
      2. 源码目录 app/locale（仅当其中存在当前语言的 .mo；开发树里的译文
         可能包含系统已装旧版尚没有的新字符串，优先取源码目录，否则新增
         字符串全部回退英文、中文界面中英混排）；
      3. /usr/share/locale（安装位置；packaging 把 .mo 装到这里，安装版
         运行目录下没有 locale/ 子目录，链上只有这一级）。
    某条字符串由链上第一个拥有它的目录提供，全链都没有的条目显示英文
    源串；找不到任何目录/语言时回退 NullTranslations（同样直显英文源串），
    任何情况下不抛异常，单个目录的 .mo 损坏时跳过该级。
  * 语言选择完全由环境（LANGUAGE / LC_ALL / LC_MESSAGES / LANG）驱动——
    gettext 只做字符串解析，不依赖系统是否生成了对应 locale（无 zh_CN
    locale 的机器上 LANG=zh_CN.UTF-8 依然切中文）。
  * ``_ = 翻译对象.gettext``（等价 gettext.gettext 绑定域后）；同时对 C 运行时
    ``bindtextdomain/textdomain`` 做同等绑定（当前无 C 控件本地化需求，仅为
    GNOME 惯例与未来扩展）。

注意：daemon 经 DBus 返回的 Description/StatusMessage 属于数据面，不在本
i18n 范围内（mock-schedmgrd.py 的字符串保持原样）。桌面文件的 Name/Comment
用 Name[zh_CN]/Comment[zh_CN] 静态双语，不经 gettext。
"""

import gettext
import os

DOMAIN = "io.kleinia.SchedMgr"

# 源码目录（本文件所在目录）下的 locale/
_SOURCE_LOCALEDIR = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                 "locale")

# 系统安装位置（packaging/install-destdir.sh 装入 <prefix>/share/locale）
_SYSTEM_LOCALEDIR = "/usr/share/locale"


def _candidate_localedirs():
    """按优先级返回候选 localedir 列表：环境变量 > 源码目录 > 系统目录。"""
    dirs = []
    env_dir = os.environ.get("KLEINIA_SCHEDMGR_LOCALEDIR", "").strip()
    if env_dir:
        dirs.append(env_dir)
    # 源码目录里存在当前语言的目录文件才参与解析；安装版运行目录下没有
    # locale/，此级自然缺席，只剩系统目录
    try:
        if gettext.find(DOMAIN, _SOURCE_LOCALEDIR) is not None:
            dirs.append(_SOURCE_LOCALEDIR)
    except Exception:
        pass
    dirs.append(_SYSTEM_LOCALEDIR)
    return dirs


def _init_translation():
    """按候选顺序构建逐条目回退链，返回 (translation, 链首 localedir)。

    每个存在当前语言 .mo 的候选目录成为链上一级，靠前的级优先提供译文，
    后面的级只补前面缺失的条目；找不到任何目录时返回 NullTranslations。
    """
    translation = None
    localedir = None
    for candidate in _candidate_localedirs():
        try:
            found = gettext.find(DOMAIN, candidate)
        except Exception:
            found = None
        if not found:
            continue
        try:
            level = gettext.translation(DOMAIN, candidate)
        except Exception:
            continue  # 损坏的 mo 等：跳过该级，继续接后面的候选目录
        if translation is None:
            translation = level
            localedir = candidate
        else:
            # add_fallback 把新一级挂到链尾，靠前的候选目录保持整体靠前
            translation.add_fallback(level)
    if translation is None:
        return gettext.NullTranslations(), None
    return translation, localedir


TRANSLATION, LOCALEDIR = _init_translation()

# C 运行时绑定（失败不影响 Python 侧 _）
try:
    if LOCALEDIR is not None:
        gettext.bindtextdomain(DOMAIN, LOCALEDIR)
    gettext.textdomain(DOMAIN)
except Exception:
    pass

_ = TRANSLATION.gettext


def translation_active():
    """当前语言是否有可用翻译（False = 英文源串直显）。测试用。

    注意 GNUTranslations 是 NullTranslations 的子类，须按精确类型判断。
    """
    return type(TRANSLATION) is not gettext.NullTranslations
