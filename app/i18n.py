#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""i18n.py — io.kleinia.SchedMgr 的 gettext 初始化（GNOME 标准方案）。

约定：
  * 源串一律英文，用 ``_()`` 包裹；翻译放 ``locale/<lang>/LC_MESSAGES/``。
  * 应用域名 = 应用 id ``io.kleinia.SchedMgr``；daemon 返回的所有人类可读
    字符串（域标题、Description/StatusMessage、策略元数据）归属
    ``kleinia-schedmgrd`` 域，用 ``daemon_()`` 翻译。
  * localedir 解析为一条按优先级排列的逐条目回退链：
      1. 环境变量 KLEINIA_SCHEDMGR_LOCALEDIR 指定的目录（测试/定制用，
         应用域与 daemon 域共用）；
      2. 源码目录（应用域为 app/locale，daemon 域为 ../daemon/locale）——
         仅当其中存在当前语言、该域的 .mo；开发树里的译文可能包含系统
         已装旧版尚没有的新字符串，优先取源码目录，否则新增字符串全部
         回退英文、中文界面中英混排；
      3. /usr/share/locale（安装位置；packaging 把 .mo 装到这里，安装版
         运行目录下没有源码 locale/，链上只有这一级）。
    某条字符串由链上第一个拥有它的目录提供，全链都没有的条目显示英文
    源串；找不到任何目录/语言时回退 NullTranslations（同样直显英文源串），
    任何情况下不抛异常，单个目录的 .mo 损坏时跳过该级。
  * 语言选择完全由环境（LANGUAGE / LC_ALL / LC_MESSAGES / LANG）驱动——
    gettext 只做字符串解析，不依赖系统是否生成了对应 locale（无 zh_CN
    locale 的机器上 LANG=zh_CN.UTF-8 依然切中文）。
  * ``_ = 应用域翻译对象.gettext``、``_n = …ngettext``、``daemon_ =
    daemon 域翻译对象.gettext``；同时对 C 运行时 ``bindtextdomain`` /
    ``textdomain`` 做同等绑定（当前无 C 控件本地化需求，仅为 GNOME 惯例
    与未来扩展）。

注意：daemon 经 DBus 返回的字符串是英文 msgid，本模块不改变它们，只提供
翻译函数；调用方负责在装入界面状态前翻译。桌面文件的 Name/Comment 用
Name[zh_CN]/Comment[zh_CN] 静态双语，不经 gettext。
"""

import gettext
import os

DOMAIN = "io.kleinia.SchedMgr"
DAEMON_DOMAIN = "kleinia-schedmgrd"

_APP_DIR = os.path.dirname(os.path.abspath(__file__))

# 源码目录下的 locale/（应用域与 daemon 域各一处）
_SOURCE_LOCALEDIR = os.path.join(_APP_DIR, "locale")
_DAEMON_SOURCE_LOCALEDIR = os.path.normpath(
    os.path.join(_APP_DIR, os.pardir, "daemon", "locale"))

# 系统安装位置（packaging/install-destdir.sh 装入 <prefix>/share/locale）
_SYSTEM_LOCALEDIR = "/usr/share/locale"


def _candidate_localedirs(domain, source_localedir):
    """按优先级返回候选 localedir 列表：环境变量 > 源码目录 > 系统目录。"""
    dirs = []
    env_dir = os.environ.get("KLEINIA_SCHEDMGR_LOCALEDIR", "").strip()
    if env_dir:
        dirs.append(env_dir)
    # 源码目录里存在该域当前语言的文件才参与解析；安装版运行目录下没有
    # 源码 locale/，此级自然缺席，只剩系统目录
    try:
        if gettext.find(domain, source_localedir) is not None:
            dirs.append(source_localedir)
    except Exception:
        pass
    dirs.append(_SYSTEM_LOCALEDIR)
    return dirs


def _init_translation(domain, source_localedir):
    """按候选顺序构建逐条目回退链，返回 (translation, 链首 localedir)。

    每个存在该域当前语言 .mo 的候选目录成为链上一级，靠前的级优先提供
    译文，后面的级只补前面缺失的条目；找不到任何目录时返回
    NullTranslations。
    """
    translation = None
    localedir = None
    for candidate in _candidate_localedirs(domain, source_localedir):
        try:
            found = gettext.find(domain, candidate)
        except Exception:
            found = None
        if not found:
            continue
        try:
            level = gettext.translation(domain, candidate)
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


TRANSLATION, LOCALEDIR = _init_translation(DOMAIN, _SOURCE_LOCALEDIR)
TRANSLATION_DAEMON, DAEMON_LOCALEDIR = _init_translation(
    DAEMON_DOMAIN, _DAEMON_SOURCE_LOCALEDIR)

# C 运行时绑定（失败不影响 Python 侧 _）
try:
    if LOCALEDIR is not None:
        gettext.bindtextdomain(DOMAIN, LOCALEDIR)
    if DAEMON_LOCALEDIR is not None:
        gettext.bindtextdomain(DAEMON_DOMAIN, DAEMON_LOCALEDIR)
    gettext.textdomain(DOMAIN)
except Exception:
    pass

_ = TRANSLATION.gettext
_n = TRANSLATION.ngettext
daemon_ = TRANSLATION_DAEMON.gettext


def translation_active():
    """当前语言是否有可用应用域翻译（False = 英文源串直显）。测试用。

    注意 GNUTranslations 是 NullTranslations 的子类，须按精确类型判断。
    """
    return type(TRANSLATION) is not gettext.NullTranslations


def daemon_translation_active():
    """当前语言是否有可用 daemon 域翻译（False = 英文 msgid 直显）。测试用。"""
    return type(TRANSLATION_DAEMON) is not gettext.NullTranslations
