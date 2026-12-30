#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""mock-schedmgrd.py — io.kleinia.SchedMgr 的模拟 daemon（sim 语义）。

在一条总线上实现 schedmgrd 的完整对外接口，供 GUI、GNOME Shell 扩展与
自动化测试在没有 C daemon 时联调，并额外暴露测试注入接口。

接口面（与 C daemon 的 XML 一致）：
  io.kleinia.Manager1      @ /io/kleinia/SchedMgr
      Version=1 / Backend="sim" / KernelRelease
      AutoEnabled(b) / Scene(s)        [Auto] Enable 与 wident 的主导场景；
                                      sim 后端这两项恒为 false / 空串，只有
                                      mock 的 PokeEvent 能改（见下）
      ListDomains() -> a(sss)   每项 (object_path, kind, title_msgid)，按显示
                                顺序：Cpu, Cache, Io，其后是按 add-domain 创建
                                的资源类型；kind 为 "cpu" / "cache" / "io" /
                                自定义 kind；title 为英文 msgid
  io.kleinia.Sched1        @ /io/kleinia/SchedMgr/Cpu
                             /io/kleinia/SchedMgr/Cache
                             /io/kleinia/SchedMgr/Io      （全局 iox 域）
                             /io/kleinia/SchedMgr/Io/<dev>
                             /io/kleinia/SchedMgr/<Kind>  （add-domain 创建）
      ListStrategies() -> a(sssss)  (id, display_name, description,
                                     suited_for, group)，五字段均为英文 msgid；
                                     目录里没有的策略后四字段为空串。已登记的
                                     按策略目录文件书写顺序，未登记的按扫描顺序
                                     排在后面
      ListStrategyGroups() -> a(ss) 每项 (group, group_description)，按首次
                                     出现顺序；两项都是英文 msgid，目录没有
                                     说明的分组第二项为空串（未登记策略的
                                     空分组也一样）
      ApplyStrategy(s) / ApplyStrategyWithParams(s, as) / StopStrategy() /
      RestartStrategy() / RestoreDefault() / UseAuto()
      属性（只读）：CurrentStrategy(s)、CurrentParams(as)、DefaultStrategy(s)、
                    Description(s)、Available(b)、StatusMessage(s)、
                    PreviousStrategy(s)、LastChangedAt(x)、Mode(s)
                    Mode 只在域对象上（设备对象与 daemon 一样没有自动模式）
      信号：StrategyChanged(s strategy, as params)、
            StrategyFailed(s strategy, s reason)、
            ModeChanged(s mode)
  io.kleinia.Io1          @ /io/kleinia/SchedMgr/Io
      Devices(ao) + DevicesChanged()
  io.kleinia.BlockDevice1 @ /io/kleinia/SchedMgr/Io/<dev>
      Name(s) / Model(s) / SizeBytes(t)；设备对象的 Description 就是它的
      Model（无型号时为空串）
  io.kleinia.Sim1         @ /io/kleinia/SchedMgr（仅 sim 后端）
      Hotplug(s action, s device)         action = add | remove
      SetAvailable(s object, b available)
  io.kleinia.Mock1        @ /io/kleinia/SchedMgr（mock 独有）
      PokeEvent(s type, s arg)
      DumpState() -> s

方法语义（与 C daemon 一一对应）：
  * 信号顺序：StrategyChanged → PropertiesChanged(CurrentStrategy) →
    PropertiesChanged(CurrentParams)；每次属性变更都是恰好携带一个属性的
    独立 PropertiesChanged（PreviousStrategy 与 LastChangedAt 也分两条发）；
    设备对象另有 PropertiesChanged(StatusMessage)。
  * 策略目录：启动时从 GKeyFile 读取（组名 [<Section>.<id>]，Section 为
    Cpu / Cache / Io / Device / Gpu / Net，键 Name / Description /
    SuitedFor / Group）。Gpu 与 Net 是 mock 为 more 态新增的资源类型，
    schedmgrd 会拒绝这两个 Section，因此它们只写在 mock 专用的
    app/mock-strategies.ini 里，启动时并入主目录；两个文件里出现同名组
    即报错。守护进程返回的一切字符串都是未翻译的英文 msgid，mock 不翻译。
    域的已安装策略清单 = 该 Section 在文件中的全部条目（按书写顺序）。
    设备清单 = Device Section 条目，其后并入 Io Section 的 iox_* 条目
    （仅当全局 Io 域 Available）。
  * ApplyStrategy：域/设备不可用 → NotAvailable；策略不在列表 → NoSuchStrategy；
    例外（C12）：三个加载器域（Cpu / Cache / 全局 Io）一律接受 "none"——空闲时
    立即成功、信号行为与空闲 StopStrategy 相同，有策略在运行时等同
    StopStrategy。设备对象的 none 是真实 elevator 名。
  * 变更记账：ApplyStrategy / ApplyStrategyWithParams / StopStrategy /
    RestartStrategy / RestoreDefault 成功后，该对象的 PreviousStrategy =
    调用前的 CurrentStrategy（设备取有效名），LastChangedAt = 当前 Unix 秒；
    失败（含 fail-switch 的回滚路径）不改这两个属性。
  * StopStrategy：设备 = 恢复该设备 DefaultStrategy（无默认值 → NoDefault）；
    其它域即使空闲也成功并把 CurrentStrategy 规约为 ""，信号照发。
  * RestartStrategy：无当前且无最近成功策略 → NotRunning。
  * RestoreDefault：无 DefaultStrategy → NoDefault。
  * 设备 CurrentStrategy 是有效名：raw elevator ≠ scx_io → elevator 名；
    = scx_io → 运行中的全局 iox 名，无加载器时为 "scx_io" 并置 StatusMessage=
    "scx_io scheduler selected but no iox policy is running"。
  * 每对象有操作在途保护：busy-next 注入让下一次变更调用立刻回 Failed，正文
    固定 "another strategy operation is in progress"。

默认世界（原型世界）：
  cpu   全部 CPU 目录条目已安装，当前 scx_agent，PreviousStrategy=scx_bpfland
  cache 全部 Cache 目录条目已安装，当前 cax_s3fifo，PreviousStrategy=""
  io    全部 Io 目录条目已安装，当前 iox_wedf，PreviousStrategy=""
  三个域的 LastChangedAt = 启动时刻 − 14 分钟
  nvme0n1  Model "NVMe SSD"，SizeBytes 1000000000000，elevator scx_io（跟随
           全局 iox，当前有效名 iox_wedf），DefaultStrategy scx_io
  sda      Model "SATA HDD"，SizeBytes 500000000000，elevator mq-deadline，
           DefaultStrategy mq-deadline
  目录里缺少某个 id（例如 cpu 当前策略）时不报错：该策略按未登记策略处理，
  ListStrategies 里后四字段为空串。
  AutoEnabled=false、Scene=""、三个域报告 Mode=manual（与 sim 后端一致），
  域上的存储 Mode 标志也全是 false——要 auto 态先用 auto / scene / mode 注入。

PokeEvent(s type, s arg) 的全部 action：
  hotplug-add <dev>              插入块设备：注册 /Io/<dev> 对象（初始 elevator
                                 none、DefaultStrategy mq-deadline、描述
                                 simulated block device (hotplug)），更新
                                 Devices 并发出 DevicesChanged；名字不在
                                 [A-Za-z0-9_]{1,63} 内或与既有设备重名 → Failed
  hotplug-remove <dev>           拔出设备：注销对象、更新 Devices、发
                                 DevicesChanged；设备不存在 → Failed
  set-devices <spec>             替换整份设备清单。spec 为逗号分隔的设备，
                                 每台设备由 | 分隔字段：
                                 <dev>|<model>|<size_bytes>|<current>[|<default>]
                                 例：set-devices nvme0n1|NVMe SSD|1000000000000|
                                 scx_io,sda|SATA HDD|500000000000|mq-deadline
                                 省略第五段时 DefaultStrategy 取该设备的
                                 current；current 为
                                 iox_* 时按“设备写 scx_io + 全局加载该策略”
                                 处理。发 Devices 与 DevicesChanged
  set-current <domain> <id>      直接把该对象的策略置为 <id>（- 或空串表示
                                 卸载），照常发 StrategyChanged 与属性变更；
                                 不动 PreviousStrategy / LastChangedAt
  set-previous <domain> <id>     置 PreviousStrategy 并发 PropertiesChanged
                                 （- 或空串表示无）
  set-last-changed <domain> <s>  LastChangedAt = 当前 Unix 秒 − <s>
  set-available <domain> <b>     置域/设备可用性，b ∈ true|false|on|off；不可用
                                 时 StatusMessage 用守护进程的不可用文案（CPU
                                 是 sched_ext 未启用，其余为模拟不可用），
                                 Available 与 StatusMessage 各发一条
  availability <cpu|cache|io> <on|off>
                                 同 set-available，参数用 on|off 且只接受三个
                                 加载器域
  add-domain <kind>|<title>|<ids>[|current=<id|none>]
                                 新增资源类型，对象路径取 kind 首字母大写：
                                 add-domain gpu|GPU|gpx_share,none|current=gpx_share
                                 注册 /io/kleinia/SchedMgr/Gpu，<title> 为
                                 ListDomains 的 title msgid，<ids> 为已安装策略
                                 清单。可选第四段 current=<id> 把该策略置为当前
                                 策略（LastChangedAt 取启动时刻减 14 分钟），
                                 current=none 表示系统默认（默认行为）；
                                 不在 <ids> 里的当前策略报错
  add-strategies <domain>|<ids>  往该对象的已安装清单末尾追加策略（目录里没有
                                 的按未登记策略处理）：
                                 add-strategies cpu|scx_layered,scx_mylab
  fail-next <strategy|*>         下一次 Cpu 域 ApplyStrategy（*=任意）在请求被接受
                                 之后失败：发 StrategyFailed 并回 Failed，状态
                                 与变更记账都不变
  fail-switch <path> <strategy|*>
                                 该对象下一次 ApplyStrategy(WithParams) 模拟
                                 “切换后新加载器起不来、原策略回滚”：有策略在
                                 跑时先发 StrategyChanged(原策略) 与属性变更，
                                 再发 StrategyFailed(请求策略, 合并原因)，回
                                 Failed 方法错误；原策略保持运行
  fail-switch-lost <path> <strategy|*>
                                 同上，但回滚也失败：先发 StrategyFailed，随后
                                 StrategyChanged("") 与属性变更（卸载）
  deny-next <path> <msg>         该对象下一次状态变更方法回
                                 io.kleinia.Sched1.NotAuthorized，正文为 <msg>
  busy-next <path>               该对象下一次状态变更方法回 Failed
                                 "another strategy operation is in progress"
  delay-next <path> <ms>         该对象下一次状态变更方法延迟 <ms> 毫秒后再按正常
                                 语义处理
  default <path> <value>         设置 DefaultStrategy 并发 PropertiesChanged；
                                 - 或空串表示清除
  defaults-clear-devices         清空全部设备对象的 DefaultStrategy
  auto <on|off>                  置 Manager1.AutoEnabled 并发 PropertiesChanged；
                                 报告值随之变化的域各发一条 ModeChanged
  scene <id>                     置 Manager1.Scene（wident 的主导场景），
                                 - 或空串表示无主导场景
  mode <domain|all> <auto|manual>
                                 置域的存储 Mode 标志（Enable=false 时报告值
                                 仍恒为 manual）；报告值真的变了才发
                                 ModeChanged 与 PropertiesChanged(Mode)
  vanish                         注销全部服务对象并释放总线名，模拟守护进程消失
                                 （客户端随后对 io.kleinia.SchedMgr 的一切调用失
                                 败）；进程继续运行，Mock1 仍挂在本连接的唯一名
                                 上，用它才能再触发 revive
  revive                         重新注册全部服务对象并重新占用总线名，状态保持
                                 vanish 之前的样子
  <domain> 取域短名（cpu|cache|io）、add-domain 的 kind、设备短名（sda）或
  完整对象路径；<path> 必须是完整对象路径。

DumpState() -> s 返回全部对象状态的 JSON（{"_devices": [...], "<path>": {...}}）。

总线与环境：
  * 默认在会话总线上占名 io.kleinia.SchedMgr；
  * KLEINIA_SCHEDMGR_ADDRESS=<dbus address> 时直连该地址并在其上占名
    （GUI 的 mock 模式与 uitest 的私有总线都经这个钩子接入）；
  * KLEINIA_SCHEDMGR_STRATEGIES=<path> 指定策略目录文件；
  * 未设该变量时依次找 <mock 文件目录>/../daemon/strategies.ini 与
    /usr/share/kleinia/schedmgr/strategies.ini。两个都不存在、或文件无法解析时
    打印错误并以状态 2 退出（不使用内置假数据）；
  * mock 专用的 Gpu / Net 条目固定取自 <mock 文件目录>/mock-strategies.ini
    并并入上一步选中的主目录；该文件缺失即报错退出（不使用内置假数据）。

sim 纪律：只改内存态 + 发信号，绝不触碰真实 sysfs/进程；跳过 polkit。
"""

import json
import os
import platform
import re
import signal as os_signal
import sys
import time

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

BUS_NAME = "io.kleinia.SchedMgr"
ROOT_PATH = "/io/kleinia/SchedMgr"
CPU_PATH = ROOT_PATH + "/Cpu"
CACHE_PATH = ROOT_PATH + "/Cache"
IO_PATH = ROOT_PATH + "/Io"
IO_DEV_PREFIX = IO_PATH + "/"

IFACE_POLICY = "io.kleinia.Sched1"
IFACE_MANAGER = "io.kleinia.Manager1"
IFACE_IO = "io.kleinia.Io1"
IFACE_BLOCK = "io.kleinia.BlockDevice1"
IFACE_SIM = "io.kleinia.Sim1"
IFACE_MOCK = "io.kleinia.Mock1"
ERROR_NS = "io.kleinia.Sched1."

STRATEGIES_ENV = "KLEINIA_SCHEDMGR_STRATEGIES"
STRATEGIES_INSTALLED = "/usr/share/kleinia/schedmgr/strategies.ini"
# mock 专用目录（与 mock-schedmgrd.py 同目录）：只登记 schedmgrd 的目录里
# 没有的 Gpu / Net 资源类型，启动时并入主目录
MOCK_CATALOGUE = "mock-strategies.ini"
CATALOGUE_SECTIONS = ("Cpu", "Cache", "Io", "Device", "Gpu", "Net")
CATALOGUE_KEYS = {"Name": "name", "Description": "description",
                  "SuitedFor": "suited_for", "Group": "group"}

# 与 daemon 的同对象操作在途保护共用同一消息正文（客户端按正文分类）
IN_PROGRESS_MESSAGE = "another strategy operation is in progress"
# 设备 elevator=scx_io 且无全局 iox 加载器运行时的 StatusMessage（daemon 的
# pm_iox_no_loader_message() 同文）
NO_IOX_LOADER_MESSAGE = \
    "scx_io scheduler selected but no iox policy is running"
# 域不可用时的 StatusMessage。CPU 用守护进程真实的 sched_ext 文案（客户端按
# 原型拼出整段说明），其余加载器域用守护进程 Sim1.SetAvailable 的模拟提示。
SIMULATED_UNAVAILABLE_MESSAGE = "simulated unavailability"
CPU_UNAVAILABLE_MESSAGE = "sched_ext is not enabled in this kernel"

# 域 Description 的英文 msgid（守护进程域，客户端翻译）
CPU_DESCRIPTION = "CPU scheduling policy"
CACHE_DESCRIPTION = "Page cache eviction policy"
IO_DESCRIPTION = "Global IO scheduling policy"

# fail-switch 注入复刻的 daemon 合并原因（单行，加载器输出行以 "; " 连接，
# 与 pm_loader_failure_summary 的产物同形）
SWITCH_LOADER_LINES = ("strategy process exited before confirmation "
                       "(exit status 1): Error: Failed to load BPF program; "
                       "Caused by: Invalid argument (os error 22)")

# 原型世界的初始时间戳：启动时刻减 14 分钟
SEED_CHANGED_AGO_SECONDS = 14 * 60

ROOT_XML = """
<node>
  <interface name="io.kleinia.Manager1">
    <method name="ListDomains">
      <arg type="a(sss)" name="domains" direction="out"/>
    </method>
    <property name="Version" type="u" access="read"/>
    <property name="Backend" type="s" access="read"/>
    <property name="KernelRelease" type="s" access="read"/>
    <property name="AutoEnabled" type="b" access="read"/>
    <property name="Scene" type="s" access="read"/>
  </interface>
  <interface name="io.kleinia.Sim1">
    <method name="Hotplug">
      <arg type="s" name="action" direction="in"/>
      <arg type="s" name="device" direction="in"/>
    </method>
    <method name="SetAvailable">
      <arg type="s" name="object" direction="in"/>
      <arg type="b" name="available" direction="in"/>
    </method>
  </interface>
  <interface name="io.kleinia.Mock1">
    <method name="PokeEvent">
      <arg type="s" name="type" direction="in"/>
      <arg type="s" name="arg" direction="in"/>
    </method>
    <method name="DumpState">
      <arg type="s" name="state" direction="out"/>
    </method>
  </interface>
</node>
"""

POLICY_XML = """
<node>
  <interface name="io.kleinia.Sched1">
    <method name="ListStrategies">
      <arg type="a(sssss)" name="strategies" direction="out"/>
    </method>
    <method name="ListStrategyGroups">
      <arg type="a(ss)" name="groups" direction="out"/>
    </method>
    <method name="ApplyStrategy">
      <arg type="s" name="strategy" direction="in"/>
    </method>
    <method name="ApplyStrategyWithParams">
      <arg type="s" name="strategy" direction="in"/>
      <arg type="as" name="args" direction="in"/>
    </method>
    <method name="StopStrategy"/>
    <method name="RestartStrategy"/>
    <method name="RestoreDefault"/>
    <method name="UseAuto"/>
    <property name="CurrentStrategy" type="s" access="read"/>
    <property name="CurrentParams" type="as" access="read"/>
    <property name="DefaultStrategy" type="s" access="read"/>
    <property name="Description" type="s" access="read"/>
    <property name="Available" type="b" access="read"/>
    <property name="StatusMessage" type="s" access="read"/>
    <property name="PreviousStrategy" type="s" access="read"/>
    <property name="LastChangedAt" type="x" access="read"/>
    <property name="Mode" type="s" access="read"/>
    <signal name="StrategyChanged">
      <arg type="s" name="strategy"/>
      <arg type="as" name="params"/>
    </signal>
    <signal name="StrategyFailed">
      <arg type="s" name="strategy"/>
      <arg type="s" name="reason"/>
    </signal>
    <signal name="ModeChanged">
      <arg type="s" name="mode"/>
    </signal>
  </interface>
</node>
"""

IO_XML = """
<node>
  <interface name="io.kleinia.Io1">
    <property name="Devices" type="ao" access="read"/>
    <signal name="DevicesChanged"/>
  </interface>
</node>
"""

DEVICE_XML = """
<node>
  <interface name="io.kleinia.Sched1">
    <method name="ListStrategies">
      <arg type="a(sssss)" name="strategies" direction="out"/>
    </method>
    <method name="ListStrategyGroups">
      <arg type="a(ss)" name="groups" direction="out"/>
    </method>
    <method name="ApplyStrategy">
      <arg type="s" name="strategy" direction="in"/>
    </method>
    <method name="ApplyStrategyWithParams">
      <arg type="s" name="strategy" direction="in"/>
      <arg type="as" name="args" direction="in"/>
    </method>
    <method name="StopStrategy"/>
    <method name="RestartStrategy"/>
    <method name="RestoreDefault"/>
    <property name="CurrentStrategy" type="s" access="read"/>
    <property name="CurrentParams" type="as" access="read"/>
    <property name="DefaultStrategy" type="s" access="read"/>
    <property name="Description" type="s" access="read"/>
    <property name="Available" type="b" access="read"/>
    <property name="StatusMessage" type="s" access="read"/>
    <property name="PreviousStrategy" type="s" access="read"/>
    <property name="LastChangedAt" type="x" access="read"/>
    <signal name="StrategyChanged">
      <arg type="s" name="strategy"/>
      <arg type="as" name="params"/>
    </signal>
    <signal name="StrategyFailed">
      <arg type="s" name="strategy"/>
      <arg type="s" name="reason"/>
    </signal>
  </interface>
  <interface name="io.kleinia.BlockDevice1">
    <property name="Name" type="s" access="read"/>
    <property name="Model" type="s" access="read"/>
    <property name="SizeBytes" type="t" access="read"/>
  </interface>
</node>
"""

# 状态变更方法集合（deny/busy/delay 注入与“在途”判断都用它）
MUTATING_METHODS = ("ApplyStrategy", "ApplyStrategyWithParams", "StopStrategy",
                    "RestartStrategy", "RestoreDefault", "UseAuto")

POLICY_PROP_TYPES = {
    "CurrentStrategy": "s", "CurrentParams": "as", "DefaultStrategy": "s",
    "Description": "s", "Available": "b", "StatusMessage": "s",
    "PreviousStrategy": "s", "LastChangedAt": "x", "Mode": "s",
}

DEVICE_NAME_RE = re.compile(r"[A-Za-z0-9_]{1,63}")
KIND_RE = re.compile(r"[A-Za-z][A-Za-z0-9_]*")


class MockError(Exception):
    """按 DBus API 语义抛出的错误（名字在 io.kleinia.Sched1. 前缀下）。"""

    def __init__(self, short, message):
        super().__init__(message)
        self.name = ERROR_NS + short
        self.message = message


class CatalogueError(Exception):
    """策略目录文件缺失、无法解析或格式不符。"""


class Catalogue(object):
    """策略目录文件的内存视图（主目录 + mock 专用的 Gpu / Net 目录）。

    只保留 mock 需要的东西：每个 Section 的条目 id 顺序与四个元数据键，
    以及按分组名索引的 GroupDescription。组名必须是 [<Section>.<id>]，
    Section ∈ Cpu|Cache|Io|Device|Gpu|Net；其余组名、重复条目（含跨文件）
    与读取失败都显式报错。
    """

    def __init__(self, path, extra=None):
        self.path = path
        self.ids = {section: [] for section in CATALOGUE_SECTIONS}
        self.meta = {}                     # (section, id) -> {key: value}
        self.group_desc = {}               # Group msgid -> GroupDescription
        self._load(path)
        if extra is not None:
            self._load(extra)

    def _load(self, path):
        keyfile = GLib.KeyFile()
        try:
            keyfile.load_from_file(path, GLib.KeyFileFlags.NONE)
        except GLib.Error as err:
            raise CatalogueError("cannot read strategy catalogue %s: %s"
                                 % (path, err.message))
        for group in keyfile.get_groups()[0]:
            section, sep, ident = group.partition(".")
            if not sep or not ident or section not in CATALOGUE_SECTIONS:
                raise CatalogueError(
                    "%s: group [%s] must be [<Section>.<id>] with Section in "
                    "%s" % (path, group, "|".join(CATALOGUE_SECTIONS)))
            if (section, ident) in self.meta:
                raise CatalogueError("%s: duplicate group [%s]"
                                     % (path, group))
            entry = {}
            for key, attr in CATALOGUE_KEYS.items():
                try:
                    entry[attr] = keyfile.get_string(group, key)
                except GLib.Error:
                    entry[attr] = ""
            self.meta[(section, ident)] = entry
            self.ids[section].append(ident)
            try:
                gdesc = keyfile.get_string(group, "GroupDescription")
            except GLib.Error:
                gdesc = ""
            if gdesc:
                if not entry["group"]:
                    raise CatalogueError(
                        "%s: group [%s] has a GroupDescription but no Group"
                        % (path, group))
                known = self.group_desc.get(entry["group"])
                if known is not None and known != gdesc:
                    raise CatalogueError(
                        "%s: two different GroupDescription values for "
                        "group '%s'" % (path, entry["group"]))
                self.group_desc.setdefault(entry["group"], gdesc)

    def group_description(self, group):
        """分组的说明 msgid；目录没登记时为空串。"""
        return self.group_desc.get(group, "")

    def section_ids(self, section):
        return list(self.ids[section])

    def fields(self, sections, ident):
        """返回 (name, description, suited_for, group)；未登记则四个空串。"""
        for section in sections:
            entry = self.meta.get((section, ident))
            if entry is not None:
                return (entry["name"], entry["description"],
                        entry["suited_for"], entry["group"])
        return ("", "", "", "")

    def registered(self, sections, ident):
        return any((section, ident) in self.meta for section in sections)


class SimDomain(object):
    """一个 Sched1 对象（Cpu / Cache / 全局 Io / 每设备 / add-domain）的状态。

    设备对象额外跟踪 raw elevator：CurrentStrategy 是有效名
    （raw ≠ scx_io → raw；raw = scx_io → 运行中的全局 iox 名，无加载器时
    为 "scx_io"）。current 始终镜像有效名，与 daemon 的 current/refresh
    行为对齐。last 记录最近一次成功应用的非空策略（供 RestartStrategy）。
    previous 与 changed_at 只在成功变更时由 MockDaemon 写入。
    """

    def __init__(self, path, kind, title, description, sections, installed,
                 default="", current="", raw=None, model="", size=0):
        self.path = path
        self.kind = kind            # 'cpu' | 'cache' | 'io' | 'device' | 自定义
        self.title = title          # ListDomains 的 title msgid
        self.description = description
        self.sections = tuple(sections)
        self.installed = list(installed)
        self.default = default
        self.current = current      # "" = 未运行/none
        self.params = []
        self.last = ""              # 最近一次成功应用的非空策略
        self.last_params = []
        self.previous = ""          # 最近一次成功变更之前生效的策略
        self.changed_at = 0         # 最近一次成功变更的 Unix 秒
        self.available = True
        self.status = ""
        self.emitted_status = None  # 上次发出的 StatusMessage（联动去重）
        self.auto_on = False        # 存储的 Mode 标志（[cpu] Mode 一类）
        self.raw = raw if raw is not None else \
            (current if kind == "device" else None)
        self.model = model
        self.size = size
        self.app = None

    # -- 策略清单 ---------------------------------------------------------
    def strategy_ids(self):
        """已安装 id：对象自己的扫描顺序；设备另并入全局 iox 条目。"""
        ids = list(self.installed)
        if self.kind == "device" and self.app is not None:
            io = self.app.domains.get(IO_PATH)
            if io is not None and io.available:
                for ident in self.app.catalogue.section_ids("Io"):
                    if ident.startswith("iox_") and ident not in ids:
                        ids.append(ident)
        return ids

    def strategy_rows(self):
        """ListStrategies 的行：已登记的按目录顺序在前，未登记的在后。"""
        ids = self.strategy_ids()
        registered = [i for i in ids if self.registered(i)]
        unknown = [i for i in ids if not self.registered(i)]
        return [(i,) + self.fields(i) for i in registered + unknown]

    def strategy_groups(self):
        """ListStrategyGroups 的行：每个分组 (group, description)，按首次出现顺序。

        group 是英文 msgid（未登记策略为空串，客户端显示为“其他策略”），
        description 是目录登记的 GroupDescription，没有时为空串。
        """
        groups = []
        for row in self.strategy_rows():
            group = row[4]
            if group not in groups:
                groups.append(group)
        return [(g, self.app.catalogue.group_description(g)) for g in groups]

    @property
    def names(self):
        return self.strategy_ids()

    def registered(self, ident):
        return self.app.catalogue.registered(self.sections, ident)

    def fields(self, ident):
        return self.app.catalogue.fields(self.sections, ident)

    # -- 设备有效名 -------------------------------------------------------
    def effective(self):
        if self.kind != "device":
            return self.current
        if self.raw != "scx_io":
            return self.raw
        return self.global_current or "scx_io"

    @property
    def global_current(self):
        io = self.app.domains.get(IO_PATH) if self.app is not None else None
        return io.current if io is not None else ""

    def status_now(self):
        """设备当前 StatusMessage：scx_io elevator 无全局加载器 → 提示。"""
        if self.kind == "device" and self.available and self.raw == "scx_io" \
                and not self.global_current:
            return self.status or NO_IOX_LOADER_MESSAGE
        return self.status

    def props(self):
        props = {
            "CurrentStrategy": self.effective()
            if self.kind == "device" else self.current,
            "CurrentParams": [] if self.kind == "device" else list(self.params),
            "DefaultStrategy": self.default,
            "Description": self.description,
            "Available": self.available,
            "StatusMessage": self.status_now(),
            "PreviousStrategy": self.previous,
            "LastChangedAt": self.changed_at,
        }
        # 设备对象没有 Mode（daemon 的设备 XML 不带自动模式那一段）
        if self.kind != "device":
            props["Mode"] = self.mode()
        return props

    def mode(self):
        """报告的模式：AutoEnabled=false 时恒为 manual（与 daemon 同语义）。

        设备对象不参与自动模式，恒 manual。
        """
        if self.kind == "device" or self.app is None \
                or not self.app.auto_enabled:
            return "manual"
        return "auto" if self.auto_on else "manual"


class BusOwner(object):
    """总线名占有：vanish 时释放、revive 时重新占有（连接始终保持）。"""

    def __init__(self, conn):
        self.conn = conn
        self.owner_id = 0
        self.daemon = None
        self._expected_lost = False

    def own(self):
        self.owner_id = Gio.bus_own_name_on_connection(
            self.conn, BUS_NAME, Gio.BusNameOwnerFlags.NONE,
            self._on_acquired, self._on_lost)

    def release(self):
        if self.owner_id:
            self._expected_lost = True
            Gio.bus_unown_name(self.owner_id)
            self.owner_id = 0

    def _on_acquired(self, conn, name):
        print("mock-schedmgrd: ready on the bus as %s (backend=sim)" % name,
              file=sys.stderr, flush=True)

    def _on_lost(self, conn, name):
        if self._expected_lost:
            self._expected_lost = False
            return
        print("mock-schedmgrd: lost/failed to acquire %s — another instance "
              "running?" % name, file=sys.stderr, flush=True)
        raise SystemExit(1)


class MockDaemon(object):
    def __init__(self, conn, catalogue, owner):
        self.conn = conn
        self.catalogue = catalogue
        self.owner = owner
        self.domains = {}          # path -> SimDomain
        self._domain_order = []    # 参与 ListDomains 的对象（根下的域）
        self._dev_order = []       # 设备路径顺序
        self._regs = {}            # path -> [registration id, ...]（服务对象）
        self._mock_reg = 0         # Mock1 的注册 id（vanish 后仍保留）
        self._vanished = False     # vanish 期间新增的对象留到 revive 再注册
        self._fail_next = None     # (strategy, reason)：cpu 域下一次应用失败
        self._fail_switch = None   # (path, strategy, lost)：下一次切换失败注入
        self._injections = {}      # path -> ("deny"|"busy", 名字, 消息) | ("delay", 毫秒)
        # [Auto] Enable 与场景馈送。sim 后端的配置恒为关闭，这里是 mock 独有
        # 的注入面（PokeEvent auto / scene / mode），供前端联调三种状态
        self.auto_enabled = False
        self.scene = ""
        root_node = Gio.DBusNodeInfo.new_for_xml(ROOT_XML)
        self._root_ifaces = [root_node.lookup_interface(name) for name in
                             (IFACE_MANAGER, IFACE_SIM)]
        self._mock_info = Gio.DBusNodeInfo.new_for_xml(
            ROOT_XML).lookup_interface(IFACE_MOCK)
        self._policy_info = Gio.DBusNodeInfo.new_for_xml(
            POLICY_XML).lookup_interface(IFACE_POLICY)
        self._io_info = Gio.DBusNodeInfo.new_for_xml(
            IO_XML).lookup_interface(IFACE_IO)
        device_node = Gio.DBusNodeInfo.new_for_xml(DEVICE_XML)
        self._device_ifaces = [device_node.lookup_interface(name) for name in
                               (IFACE_POLICY, IFACE_BLOCK)]
        self._seed()
        self.register_all()

    # ------------------------------------------------------------------
    # 初始数据：原型世界（API-SPEC §5）。目录里缺某个 id 不算错误——该策略
    # 按未登记策略处理，后四字段为空串。
    # ------------------------------------------------------------------
    def _seed(self):
        self.domains[CPU_PATH] = SimDomain(
            CPU_PATH, "cpu", "CPU", CPU_DESCRIPTION, ("Cpu",),
            self.catalogue.section_ids("Cpu"),
            default="", current="scx_agent")
        self.domains[CACHE_PATH] = SimDomain(
            CACHE_PATH, "cache", "Page Cache", CACHE_DESCRIPTION, ("Cache",),
            self.catalogue.section_ids("Cache"),
            default="", current="cax_s3fifo")
        self.domains[IO_PATH] = SimDomain(
            IO_PATH, "io", "Disk", IO_DESCRIPTION, ("Io",),
            self.catalogue.section_ids("Io"),
            default="", current="iox_wedf")
        self._domain_order = [CPU_PATH, CACHE_PATH, IO_PATH]
        changed_at = int(time.time()) - SEED_CHANGED_AGO_SECONDS
        self.domains[CPU_PATH].previous = "scx_bpfland"
        for path in self._domain_order:
            self.domains[path].app = self
            self.domains[path].changed_at = changed_at
        self._create_device("nvme0n1", "NVMe SSD", 10 ** 12,
                            current="scx_io", default="scx_io")
        self._create_device("sda", "SATA HDD", 500 * 10 ** 9,
                            current="mq-deadline", default="mq-deadline")

    def _create_device(self, name, model, size, current, default,
                       description=None):
        path = IO_DEV_PREFIX + name
        domain = SimDomain(
            path, "device", model, model if description is None else description,
            ("Device", "Io"), self.catalogue.section_ids("Device"),
            default=default, current=current, raw=current, model=model,
            size=size)
        domain.app = self
        self.domains[path] = domain
        self._dev_order.append(path)
        return domain

    # ------------------------------------------------------------------
    # 对象注册 / 注销（vanish 与 revive 共用）
    # ------------------------------------------------------------------
    def register_all(self):
        """注册 Mock1 与全部服务对象（启动与 revive 共用，可重复调用）。"""
        if self._mock_reg == 0:
            self._mock_reg = self.conn.register_object(
                ROOT_PATH, self._mock_info, self._mock_method, None, None)
        self._regs[ROOT_PATH] = [
            self.conn.register_object(
                ROOT_PATH, iface, self._root_method, self._get_property, None)
            for iface in self._root_ifaces]
        self._regs[IO_PATH] = [
            self.conn.register_object(
                IO_PATH, self._policy_info, self._policy_method,
                self._get_property, None),
            self.conn.register_object(
                IO_PATH, self._io_info, self._io_method, self._get_property,
                None)]
        for path in self._domain_order + self._dev_order:
            self._register_domain(path)
        print("mock-schedmgrd: objects registered (%d domains, %d devices, "
              "catalogue %s)" % (len(self._domain_order), len(self._dev_order),
                                 self.catalogue.path),
              file=sys.stderr, flush=True)

    def unregister_all(self):
        """注销全部服务对象；Mock1 留在连接的唯一名上，revive 靠它触发。"""
        for path, regs in list(self._regs.items()):
            for reg in regs:
                self.conn.unregister_object(reg)
        self._regs = {}
        print("mock-schedmgrd: service objects unregistered", file=sys.stderr,
              flush=True)

    def _register_domain(self, path):
        if self._vanished:
            return                      # revive 时统一注册
        if path == IO_PATH:
            return                      # 已在 register_all 里连同 Io1 注册
        if path.startswith(IO_DEV_PREFIX):
            self._register_device(path)
            return
        self._regs[path] = [self.conn.register_object(
            path, self._policy_info, self._policy_method, self._get_property,
            None)]

    def _register_device(self, path):
        if self._vanished:
            return                      # revive 时统一注册
        self._regs[path] = [self.conn.register_object(
            path, iface, self._policy_method, self._get_property, None)
            for iface in self._device_ifaces]

    def _unregister_object(self, path):
        for reg in self._regs.pop(path, []):
            self.conn.unregister_object(reg)

    # ------------------------------------------------------------------
    # 属性读取（GDBus 自动处理 Properties.Get/GetAll 与 Introspect/Peer）
    # ------------------------------------------------------------------
    def _get_property(self, conn, sender, path, iface, prop):
        if iface == IFACE_MANAGER:
            values = {
                "Version": GLib.Variant("u", 1),
                "Backend": GLib.Variant("s", "sim"),
                "KernelRelease": GLib.Variant("s", platform.release()),
                "AutoEnabled": GLib.Variant("b", self.auto_enabled),
                "Scene": GLib.Variant("s", self.scene),
            }
            return values.get(prop)
        if iface == IFACE_POLICY:
            domain = self.domains.get(path)
            if domain is None:
                return None
            props = domain.props()
            if prop not in props:
                return None
            return GLib.Variant(POLICY_PROP_TYPES[prop], props[prop])
        if iface == IFACE_IO and path == IO_PATH and prop == "Devices":
            return GLib.Variant("ao", list(self._dev_order))
        if iface == IFACE_BLOCK:
            domain = self.domains.get(path)
            if domain is None or domain.kind != "device":
                return None
            values = {
                "Name": GLib.Variant("s", path.rsplit("/", 1)[-1]),
                "Model": GLib.Variant("s", domain.model),
                "SizeBytes": GLib.Variant("t", domain.size),
            }
            return values.get(prop)
        return None

    # ------------------------------------------------------------------
    # 根对象上的方法（Manager1 / Sim1 / Mock1 共用一个分发表）
    # ------------------------------------------------------------------
    def _root_method(self, conn, sender, path, iface, method, params,
                     invocation):
        handlers = {
            IFACE_MANAGER: self._manager_method,
            IFACE_SIM: self._sim_method,
            IFACE_MOCK: self._mock_method,
        }
        handlers[iface](conn, sender, path, iface, method, params, invocation)

    def _manager_method(self, conn, sender, path, iface, method, params,
                        invocation):
        if method == "ListDomains":
            rows = [(p, self.domains[p].kind, self.domains[p].title)
                    for p in self._domain_order]
            invocation.return_value(GLib.Variant("(a(sss))", (rows,)))
            return
        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.UnknownMethod",
            "io.kleinia.Manager1 defines no method %s" % method)

    def _sim_method(self, conn, sender, path, iface, method, params,
                    invocation):
        try:
            if method == "Hotplug":
                action, device = params.unpack()
                action = action.strip()
                if action not in ("add", "remove"):
                    invocation.return_dbus_error(
                        "org.freedesktop.DBus.Error.InvalidArgs",
                        "Hotplug action must be add or remove")
                    return
                self._poke("hotplug-%s" % action, (device or "").strip())
                invocation.return_value(None)
            elif method == "SetAvailable":
                target, available = params.unpack()
                self._set_available(self._resolve_ref(target.strip()),
                                    bool(available))
                invocation.return_value(None)
            else:
                invocation.return_dbus_error(
                    "org.freedesktop.DBus.Error.UnknownMethod",
                    "no such method %s" % method)
        except MockError as err:
            self._log("ERR  sim.%s -> %s: %s" % (method, err.name, err.message))
            invocation.return_dbus_error(err.name, err.message)

    def _io_method(self, conn, sender, path, iface, method, params,
                   invocation):
        invocation.return_dbus_error(
            "org.freedesktop.DBus.Error.UnknownMethod",
            "io.kleinia.Io1 defines no methods (properties + DevicesChanged "
            "only)")

    # ------------------------------------------------------------------
    # Sched1 方法
    # ------------------------------------------------------------------
    def _policy_method(self, conn, sender, path, iface, method, params,
                       invocation):
        domain = self.domains.get(path)
        if domain is None:
            invocation.return_dbus_error(ERROR_NS + "Failed",
                                         "unknown object %s" % path)
            return
        if method in MUTATING_METHODS:
            injected = self._injections.pop(path, None)
            if injected is not None:
                if injected[0] == "delay":
                    self._log("INJECT %s %s delayed %sms"
                              % (self._short(path), method, injected[1]))
                    GLib.timeout_add(injected[1], self._dispatch, domain,
                                     method, params, invocation)
                    return
                self._log("INJECT %s %s -> %s: %s"
                          % (self._short(path), method, injected[1],
                             injected[2]))
                invocation.return_dbus_error(injected[1], injected[2])
                return
        self._dispatch(domain, method, params, invocation)

    def _dispatch(self, domain, method, params, invocation):
        path = domain.path
        try:
            if method == "ListStrategies":
                invocation.return_value(
                    GLib.Variant("(a(sssss))", (domain.strategy_rows(),)))
            elif method == "ListStrategyGroups":
                invocation.return_value(
                    GLib.Variant("(a(ss))", (domain.strategy_groups(),)))
            elif method == "ApplyStrategy":
                (strategy,) = params.unpack()
                self._apply(domain, strategy, [])
                invocation.return_value(None)
            elif method == "ApplyStrategyWithParams":
                strategy, args = params.unpack()
                self._apply(domain, strategy, list(args))
                invocation.return_value(None)
            elif method == "StopStrategy":
                self._stop(domain)
                invocation.return_value(None)
            elif method == "RestartStrategy":
                self._restart(domain)
                invocation.return_value(None)
            elif method == "RestoreDefault":
                self._restore_default(domain)
                invocation.return_value(None)
            elif method == "UseAuto":
                self._use_auto(domain)
                invocation.return_value(None)
            else:
                invocation.return_dbus_error(
                    "org.freedesktop.DBus.Error.UnknownMethod",
                    "no such method %s" % method)
        except MockError as err:
            self._log("ERR  %s %s -> %s: %s"
                      % (self._short(path), method, err.name, err.message))
            invocation.return_dbus_error(err.name, err.message)
        except Exception as err:  # 显式失败：不给客户端留一个永不应答的调用
            import traceback
            self._log("BUG  %s %s\n%s"
                      % (path, method, traceback.format_exc()))
            invocation.return_dbus_error(ERROR_NS + "Failed",
                                         "mock internal error: %s" % err)

    # ------------------------------------------------------------------
    # 应用链：校验 → fail-next 注入 → 生效 → 记账。与 daemon 一致，校验类失败
    # 只回方法错误；被接受的请求失败才发 StrategyFailed。
    # ------------------------------------------------------------------
    def _validate(self, domain, strategy, params):
        if not domain.available:
            raise MockError("NotAvailable", "not available: %s"
                            % (domain.status or domain.description))
        if domain.kind == "device" and params:
            raise MockError("NotSupported",
                            "device objects do not accept strategy parameters")
        if domain.kind in ("cpu", "io", "cache") and strategy == "none" \
                and params:
            raise MockError("NotSupported",
                            "strategy 'none' takes no parameters")
        if domain.kind == "device" and strategy.startswith("iox_") \
                and not self.domains[IO_PATH].available:
            raise MockError("NotAvailable",
                            "kernel lacks iosched_ext (scx_io elevator)")
        # "none" 是三个加载器域的隐含合法值（回到内核默认/停止加载器），
        # 即使不出现在 ListStrategies 里（C12）；设备对象的 none 是真实
        # elevator 名，本来就在列表里
        if strategy not in domain.names and not (
                strategy == "none"
                and domain.kind in ("cpu", "cache", "io")):
            raise MockError("NoSuchStrategy", "no such strategy: %s" % strategy)

    def _apply(self, domain, strategy, params):
        self._validate(domain, strategy, params)
        # 请求通过校验即是一次显式手动选择：与 daemon 一样在校验之后、执行
        # 之前把域固定为 manual（切换失败也照样固定）
        self._pin_manual(domain)
        previous = domain.effective() if domain.kind == "device" \
            else domain.current
        if domain.kind == "cpu" and self._fail_next is not None \
                and self._fail_next[0] in (strategy, "*"):
            _, reason = self._fail_next
            self._fail_next = None
            self._log("INJECT fail-next consumed (%s)" % strategy)
            self._emit_failed(domain, strategy, reason)
            raise MockError("Failed", reason)
        if self._fail_switch is not None \
                and self._fail_switch[0] == domain.path \
                and self._fail_switch[1] in (strategy, "*"):
            lost = self._fail_switch[2]
            self._fail_switch = None
            self._fail_switch_event(domain, strategy, lost)
        self._execute(domain, strategy, params)
        self._record_change(domain, previous)

    def _fail_switch_event(self, domain, strategy, lost):
        """复刻 system 后端的切换失败：有原策略时先恢复（回滚成功）或卸载
        （回滚失败），信号顺序与 daemon 完全一致，方法错误合并两段原因。"""
        path = domain.path
        old = domain.current or "?"
        # 信号顺序与 daemon 一致：StatusMessage 属性先于 StrategyFailed
        # （失败先落状态面，再发失败信号），失败信号先于卸载信号
        # （回滚失败时）或后于恢复信号（回滚成功时），保证客户端的失败
        # 提示不被随后的状态信号抹掉
        if lost:
            if domain.current:
                combined = (
                    "switch to '%s' failed: %s; restoring previous strategy "
                    "'%s' also failed: no such strategy: %s; no strategy is "
                    "running" % (strategy, SWITCH_LOADER_LINES, old, old))
                domain.status = (
                    "Switch to %s failed: %s; restoring %s also failed: "
                    "no such strategy: %s; no strategy is running"
                    % (strategy, SWITCH_LOADER_LINES, old, old))
            else:
                combined = "Strategy '%s' failed: %s" % (
                    strategy, SWITCH_LOADER_LINES)
                domain.status = combined
            self._emit_props(path, IFACE_POLICY, {
                "StatusMessage": GLib.Variant("s", domain.status)})
            self._emit_failed(domain, strategy, combined)
            if domain.current:
                self._set_current(domain, "", [])
                self._sync_devices()
            self._log("INJECT fail-switch-lost consumed (%s on %s)"
                      % (strategy, path))
        else:
            if domain.current:
                restored = domain.current
                restored_params = list(domain.params)
                combined = (
                    "switch to '%s' failed: %s; previous strategy '%s' was "
                    "restored" % (strategy, SWITCH_LOADER_LINES, restored))
                domain.status = ("Switch to %s failed: %s; previous strategy "
                                 "%s is running again"
                                 % (strategy, SWITCH_LOADER_LINES, restored))
                # 恢复信号在前、失败信号在后：客户端在非空 StrategyChanged
                # 上清失败提示，这个顺序保证提示存活
                self._set_current(domain, restored, restored_params)
                if domain.kind in ("cpu", "cache", "io"):
                    self._sync_devices()
                self._emit_props(path, IFACE_POLICY, {
                    "StatusMessage": GLib.Variant("s", domain.status)})
                self._emit_failed(domain, strategy, combined)
            else:
                combined = "Strategy '%s' failed: %s" % (
                    strategy, SWITCH_LOADER_LINES)
                domain.status = combined
                self._emit_props(path, IFACE_POLICY, {
                    "StatusMessage": GLib.Variant("s", domain.status)})
                self._emit_failed(domain, strategy, combined)
            self._log("INJECT fail-switch consumed (%s on %s)"
                      % (strategy, path))
        raise MockError("Failed", combined)

    def _execute(self, domain, strategy, params):
        if domain.kind == "device" and strategy.startswith("iox_"):
            # 全局 iox 是单选事实：先落全局（发全局信号 + 记账 + 联动），设备随后
            # 写 scx_io 并以 iox 名为当前有效名
            io = self.domains[IO_PATH]
            io_previous = io.current
            self._set_current(io, strategy, [])
            self._record_change(io, io_previous)
            domain.raw = "scx_io"
            self._set_current(domain, strategy, None)
            self._sync_devices()
            self._log("APPLY %s <- %s" % (self._short(domain.path), strategy))
            return
        if domain.kind == "device":
            domain.raw = strategy
            self._set_current(domain, strategy, None)
            self._sync_devices()
            self._log("APPLY %s <- %s" % (self._short(domain.path), strategy))
            return
        if domain.kind == "io":
            self._set_current(domain, "" if strategy == "none" else strategy,
                              [])
            self._clear_status(domain)
            self._sync_devices()
            self._log("APPLY Io <- %s" % strategy)
            return
        # cpu / cache 与 add-domain 的资源域："none" = 卸载回内核默认，
        # CurrentStrategy 规约为 ""
        current = "" if strategy == "none" else strategy
        self._set_current(domain, current,
                          list(params) if current else [])
        self._clear_status(domain)
        self._log("APPLY %s <- %s %s"
                  % (self._short(domain.path), strategy, params))

    def _clear_status(self, domain):
        """一次成功收尾会结束上一轮失败提示（daemon 同语义）。"""
        if domain.kind in ("cpu", "cache", "io") and domain.status:
            domain.status = ""
            self._emit_props(domain.path, IFACE_POLICY, {
                "StatusMessage": GLib.Variant("s", "")})

    def _set_current(self, domain, current, params):
        """生效点：先记 last，再按 daemon 顺序发 StrategyChanged →
        PropertiesChanged(CurrentStrategy) → PropertiesChanged(CurrentParams)；
        两条属性变更各自只带一个属性，与 daemon 的单属性发射形状一致。"""
        domain.current = current
        domain.params = list(params) if params else []
        if current:
            domain.last = current
            domain.last_params = list(params) if params else []
        self.conn.emit_signal(
            None, domain.path, IFACE_POLICY, "StrategyChanged",
            GLib.Variant("(sas)", (domain.current, domain.params)))
        self._emit_props(domain.path, IFACE_POLICY, {
            "CurrentStrategy": GLib.Variant("s", domain.current)})
        self._emit_props(domain.path, IFACE_POLICY, {
            "CurrentParams": GLib.Variant("as", domain.params)})

    def _record_change(self, domain, previous):
        """成功变更记账：PreviousStrategy / LastChangedAt 各发一条属性变更。

        设备取有效名作为“调用前的 CurrentStrategy”。失败路径（含回滚）不调
        这里，两个属性因此保持不变。
        """
        domain.previous = previous
        domain.changed_at = int(time.time())
        self._emit_props(domain.path, IFACE_POLICY, {
            "PreviousStrategy": GLib.Variant("s", domain.previous)})
        self._emit_props(domain.path, IFACE_POLICY, {
            "LastChangedAt": GLib.Variant("x", domain.changed_at)})

    def _sync_devices(self):
        """按全局 iox 事实重算每台设备的有效名/StatusMessage 并去重发信号。"""
        for path in self._dev_order:
            domain = self.domains.get(path)
            if domain is None or not domain.available:
                continue
            effective = domain.effective()
            if effective != domain.current:
                self._set_current(domain, effective, None)
            status = domain.status_now()
            if domain.emitted_status != status:
                domain.emitted_status = status
                self._emit_props(path, IFACE_POLICY, {
                    "StatusMessage": GLib.Variant("s", status)})

    def _stop(self, domain):
        if not domain.available:
            raise MockError("NotAvailable", "not available: %s"
                            % (domain.status or domain.description))
        if domain.kind == "device":
            # 设备 Stop = 恢复该设备 DefaultStrategy
            if not domain.default:
                raise MockError("NoDefault",
                                "no default strategy configured for device %s"
                                % self._short(domain.path))
            self._apply(domain, domain.default, [])
            return
        # sim 语义：空闲时 Stop 同样成功，CurrentStrategy 规约 ""，信号照发
        self._pin_manual(domain)
        previous = domain.current
        self._set_current(domain, "", [])
        self._clear_status(domain)
        self._sync_devices()
        self._record_change(domain, previous)
        self._log("STOP  %s" % self._short(domain.path))

    def _restart(self, domain):
        if not domain.available:
            raise MockError("NotAvailable", "not available: %s"
                            % (domain.status or domain.description))
        if domain.current:
            self._apply(domain, domain.current, list(domain.params))
        elif domain.last:
            self._apply(domain, domain.last, list(domain.last_params))
        else:
            raise MockError("NotRunning", "no strategy to restart")

    def _restore_default(self, domain):
        if not domain.available:
            raise MockError("NotAvailable", "not available: %s"
                            % (domain.status or domain.description))
        if not domain.default:
            raise MockError("NoDefault", "no default strategy configured")
        self._apply(domain, domain.default, [])

    # ------------------------------------------------------------------
    # 自动模式（Sched1.Mode / UseAuto / ModeChanged，Manager1.AutoEnabled）
    # ------------------------------------------------------------------
    def _use_auto(self, domain):
        """把该域切回自动：Enable=false 时按 daemon 原文回 NotSupported。"""
        if not self.auto_enabled:
            raise MockError(
                "NotSupported",
                "automatic mode is disabled in the configuration "
                "([Auto] Enable=false); set Enable=true and restart "
                "schedmgrd to use it")
        self._set_auto_mode(domain, True)
        self._log("AUTO  %s" % self._short(domain.path))

    def _pin_manual(self, domain):
        """D-Bus 进来的显式切换把域固定为手动；设备对象固定它所属的 io 域。"""
        target = self.domains.get(IO_PATH) if domain.kind == "device" else domain
        if target is not None:
            self._set_auto_mode(target, False)

    def _set_auto_mode(self, domain, auto_on):
        """改存储的 Mode 标志，报告值真的变了才发 ModeChanged + 属性变更。"""
        before = domain.mode()
        domain.auto_on = auto_on
        self._announce_mode(domain, before)

    def _announce_mode(self, domain, before):
        """报告值从 ``before`` 变成现在的值时发信号。

        顺序与 daemon 一致：先 ModeChanged 再 PropertiesChanged(Mode)；两条
        都在报告值没变时一并省略（Enable=false 时报告值恒为 manual）。
        """
        after = domain.mode()
        if before == after:
            return
        self.conn.emit_signal(None, domain.path, IFACE_POLICY, "ModeChanged",
                              GLib.Variant("(s)", (after,)))
        self._emit_props(domain.path, IFACE_POLICY,
                         {"Mode": GLib.Variant("s", after)})
        self._log("MODE %s -> %s" % (self._short(domain.path), after))

    # ------------------------------------------------------------------
    # Mock1 注入接口
    # ------------------------------------------------------------------
    def _mock_method(self, conn, sender, path, iface, method, params,
                     invocation):
        try:
            if method == "PokeEvent":
                type_, arg = params.unpack()
                self._poke(type_.strip(), (arg or "").strip())
                invocation.return_value(None)
            elif method == "DumpState":
                invocation.return_value(
                    GLib.Variant("(s)", (self.dump_state(),)))
            else:
                invocation.return_dbus_error(
                    "org.freedesktop.DBus.Error.UnknownMethod",
                    "no such method %s" % method)
        except MockError as err:
            self._log("ERR  poke -> %s: %s" % (err.name, err.message))
            invocation.return_dbus_error(err.name, err.message)

    def _resolve_path(self, path):
        domain = self.domains.get(path)
        if domain is None:
            raise MockError("Failed", "no such object '%s'" % path)
        return domain

    def _resolve_ref(self, ref):
        """域短名（cpu|cache|io|kind）/ 设备短名 / 完整对象路径 → SimDomain。"""
        if ref.startswith("/"):
            return self._resolve_path(ref)
        candidates = {"cpu": CPU_PATH, "cache": CACHE_PATH, "io": IO_PATH}
        path = candidates.get(ref)
        if path is None:
            short = IO_DEV_PREFIX + ref
            if short in self.domains:
                path = short
            else:
                for candidate in self._domain_order:
                    if self.domains[candidate].kind == ref:
                        path = candidate
                        break
        if path is None or path not in self.domains:
            raise MockError("Failed", "no such object '%s'" % ref)
        return self.domains[path]

    def _poke(self, type_, arg):
        if type_ == "hotplug-add":
            self._hotplug_add(arg)
        elif type_ == "hotplug-remove":
            self._hotplug_remove(arg)
        elif type_ == "set-devices":
            self._set_devices_spec(arg)
        elif type_ == "set-current":
            self._set_current_poke(arg)
        elif type_ == "set-previous":
            domain, value = self._two_parts(arg, "set-previous <domain> <id>")
            domain.previous = "" if value in ("-", "") else value
            self._emit_props(domain.path, IFACE_POLICY, {
                "PreviousStrategy": GLib.Variant("s", domain.previous)})
            self._log("INJECT set-previous %s <- '%s'"
                      % (self._short(domain.path), domain.previous))
        elif type_ == "set-last-changed":
            domain, value = self._two_parts(
                arg, "set-last-changed <domain> <seconds-ago>")
            try:
                ago = int(value)
            except ValueError:
                raise MockError("Failed",
                                "set-last-changed: seconds-ago must be an "
                                "integer, got '%s'" % value)
            domain.changed_at = int(time.time()) - ago
            self._emit_props(domain.path, IFACE_POLICY, {
                "LastChangedAt": GLib.Variant("x", domain.changed_at)})
            self._log("INJECT set-last-changed %s <- now-%ss"
                      % (self._short(domain.path), ago))
        elif type_ == "set-available":
            domain, value = self._two_parts(
                arg, "set-available <domain> <true|false>")
            self._set_available(domain, self._parse_bool(value, "set-available"))
            self._log("INJECT set-available %s=%s"
                      % (self._short(domain.path), domain.available))
        elif type_ == "availability":
            parts = arg.split()
            if len(parts) != 2 or parts[0] not in ("cpu", "cache", "io") \
                    or parts[1] not in ("on", "off"):
                raise MockError("Failed",
                                "usage: availability <cpu|cache|io> <on|off>")
            domain = self._resolve_ref(parts[0])
            self._set_available(domain, parts[1] == "on")
            self._log("INJECT availability %s" % arg)
        elif type_ == "add-domain":
            self._add_domain(arg)
        elif type_ == "add-strategies":
            self._add_strategies(arg)
        elif type_ == "vanish":
            self._vanished = True
            self.unregister_all()
            self.owner.release()
            self._log("VANISH bus name released; Mock1 stays reachable as %s"
                      % self.conn.get_unique_name())
        elif type_ == "revive":
            self._vanished = False
            self.register_all()
            self.owner.own()
            self._log("REVIVE objects registered, name reclaimed")
        elif type_ == "fail-next":
            self._fail_next = ((arg or "*"),
                               "simulated confirmation failure (%s)" % arg)
            self._log("INJECT fail-next=%s (cpu)" % self._fail_next[0])
        elif type_ in ("fail-switch", "fail-switch-lost"):
            try:
                path, strategy = arg.split(" ", 1)
            except ValueError:
                raise MockError("Failed",
                                "usage: %s <object-path> <strategy|*>" % type_)
            self._resolve_path(path)
            self._fail_switch = (path, strategy or "*",
                                 type_ == "fail-switch-lost")
            self._log("INJECT %s=%s on %s" % (type_, strategy, path))
        elif type_ == "deny-next":
            try:
                path, message = arg.split(" ", 1)
            except ValueError:
                raise MockError("Failed",
                                "usage: deny-next <object-path> <message>")
            self._resolve_path(path)
            self._injections[path] = ("deny", ERROR_NS + "NotAuthorized",
                                      message)
            self._log("INJECT deny-next %s (%s)" % (path, message))
        elif type_ == "busy-next":
            self._resolve_path(arg)
            self._injections[arg] = ("busy", ERROR_NS + "Failed",
                                     IN_PROGRESS_MESSAGE)
            self._log("INJECT busy-next %s" % arg)
        elif type_ == "delay-next":
            try:
                path, ms = arg.rsplit(" ", 1)
                delay_ms = int(ms)
            except ValueError:
                raise MockError("Failed",
                                "usage: delay-next <object-path> <milliseconds>")
            self._resolve_path(path)
            self._injections[path] = ("delay", delay_ms)
            self._log("INJECT delay-next %s %sms" % (path, delay_ms))
        elif type_ == "default":
            domain, value = self._two_parts(arg, "default <object-path> <value>")
            domain.default = "" if value in ("-", "") else value
            self._emit_props(domain.path, IFACE_POLICY, {
                "DefaultStrategy": GLib.Variant("s", domain.default)})
            self._log("INJECT default %s <- '%s'"
                      % (domain.path, domain.default))
        elif type_ == "defaults-clear-devices":
            for path in self._dev_order:
                domain = self.domains.get(path)
                if domain is None:
                    continue
                domain.default = ""
                self._emit_props(path, IFACE_POLICY, {
                    "DefaultStrategy": GLib.Variant("s", "")})
            self._log("INJECT defaults-clear-devices")
        elif type_ == "auto":
            enabled = self._parse_bool(arg, "auto <on|off>")
            if enabled != self.auto_enabled:
                before = {path: self.domains[path].mode()
                          for path in self._domain_order
                          if path in self.domains}
                self.auto_enabled = enabled
                self._emit_props(ROOT_PATH, IFACE_MANAGER, {
                    "AutoEnabled": GLib.Variant("b", self.auto_enabled)})
                # 报告值随总开关变化的域各发一条 ModeChanged（存储的标志不变）
                for path, previous in before.items():
                    self._announce_mode(self.domains[path], previous)
            self._log("INJECT auto enabled=%s" % self.auto_enabled)
        elif type_ == "scene":
            self.scene = "" if arg in ("-", "") else arg
            self._emit_props(ROOT_PATH, IFACE_MANAGER, {
                "Scene": GLib.Variant("s", self.scene)})
            self._log("INJECT scene '%s'" % self.scene)
        elif type_ == "mode":
            parts = arg.split()
            if len(parts) != 2 or parts[1] not in ("auto", "manual"):
                raise MockError("Failed", "usage: mode <domain|all> "
                                          "<auto|manual>")
            refs = ([self.domains[path] for path in self._domain_order]
                    if parts[0] == "all" else [self._resolve_ref(parts[0])])
            for domain in refs:
                if domain.kind == "device":
                    raise MockError("Failed",
                                    "mode: %s is a device, not a domain"
                                    % self._short(domain.path))
                self._set_auto_mode(domain, parts[1] == "auto")
            self._log("INJECT mode %s" % arg)
        else:
            raise MockError("Failed", "unknown poke type '%s' (%s)" % (
                type_, "hotplug-add|hotplug-remove|set-devices|set-current|"
                       "set-previous|set-last-changed|set-available|"
                       "availability|add-domain|add-strategies|vanish|revive|"
                       "fail-next|fail-switch|fail-switch-lost|deny-next|"
                       "busy-next|delay-next|default|defaults-clear-devices|"
                       "auto|scene|mode"))

    # -- 注入用的小工具 ---------------------------------------------------
    def _two_parts(self, arg, usage):
        parts = arg.split(None, 1)
        if len(parts) != 2:
            raise MockError("Failed", "usage: %s" % usage)
        return self._resolve_ref(parts[0]), parts[1].strip()

    @staticmethod
    def _parse_bool(value, usage):
        if value in ("true", "on", "1"):
            return True
        if value in ("false", "off", "0"):
            return False
        raise MockError("Failed", "%s: expected true|false, got '%s'"
                        % (usage, value))

    def _set_available(self, domain, available):
        domain.available = available
        if available:
            domain.status = ""
        elif domain.kind == "cpu":
            domain.status = CPU_UNAVAILABLE_MESSAGE
        else:
            domain.status = SIMULATED_UNAVAILABLE_MESSAGE
        # Available 与 StatusMessage 各发一条独立的 PropertiesChanged
        self._emit_props(domain.path, IFACE_POLICY, {
            "Available": GLib.Variant("b", domain.available)})
        self._emit_props(domain.path, IFACE_POLICY, {
            "StatusMessage": GLib.Variant("s", domain.status)})

    def _hotplug_add(self, name):
        # 与 daemon 的 pm_dev_name_valid 同一合法集合：[A-Za-z0-9_]{1,63}
        #（带 '-' 的名字连对象路径都不合法，必须拒绝）
        if not name or not DEVICE_NAME_RE.fullmatch(name):
            raise MockError("Failed", "invalid device name: %s" % name)
        path = IO_DEV_PREFIX + name
        if path in self.domains:
            raise MockError("Failed", "device already exists: %s" % name)
        self._create_device(name, "", 0, current="none",
                            default="mq-deadline",
                            description="simulated block device (hotplug)")
        self._register_device(IO_DEV_PREFIX + name)
        self._set_devices()
        self._log("HOTPLUG add %s" % name)

    def _hotplug_remove(self, name):
        path = IO_DEV_PREFIX + name
        if path not in self.domains:
            raise MockError("Failed", "no such device: %s" % name)
        self._unregister_object(path)
        del self.domains[path]
        self._dev_order.remove(path)
        self._set_devices()
        self._log("HOTPLUG remove %s" % name)

    def _set_devices_spec(self, spec):
        """set-devices <dev>|<model>|<size>|<current>[|<default>],..."""
        rows = []
        for chunk in spec.split(","):
            fields = [field.strip() for field in chunk.split("|")]
            if len(fields) not in (4, 5) or not fields[0]:
                raise MockError(
                    "Failed",
                    "usage: set-devices "
                    "<dev>|<model>|<size_bytes>|<current>[|<default>],...")
            name, model, size, current = fields[:4]
            # 省略第五段时 DefaultStrategy 取该设备的 current，与原型世界的
            # 两台设备一致
            default = fields[4] if len(fields) == 5 else current
            if not DEVICE_NAME_RE.fullmatch(name):
                raise MockError("Failed", "invalid device name: %s" % name)
            try:
                size_bytes = int(size)
            except ValueError:
                raise MockError("Failed",
                                "set-devices: size of %s must be an integer, "
                                "got '%s'" % (name, size))
            rows.append((name, model, size_bytes, current, default))
        for path in list(self._dev_order):
            self._unregister_object(path)
            del self.domains[path]
        self._dev_order = []
        for name, model, size_bytes, current, default in rows:
            if current.startswith("iox_"):
                # 设备 current 为 iox_* = 写 scx_io 并拉起该全局策略
                self._set_current(self.domains[IO_PATH], current, [])
                self._create_device(name, model, size_bytes, current="scx_io",
                                    default=default)
            else:
                self._create_device(name, model, size_bytes, current=current,
                                    default=default)
            self._register_device(IO_DEV_PREFIX + name)
        self._set_devices()
        self._log("INJECT set-devices %s" % ",".join(r[0] for r in rows))

    def _set_current_poke(self, arg):
        domain, value = self._two_parts(arg, "set-current <domain> <id>")
        current = "" if value in ("-",) else value
        if domain.kind == "device":
            domain.raw = current
            self._set_current(domain, domain.effective(), None)
            self._sync_devices()
        else:
            self._set_current(domain, current, [])
            if domain.kind == "io":
                self._sync_devices()
        self._log("INJECT set-current %s <- '%s'"
                  % (self._short(domain.path), current))

    def _add_domain(self, arg):
        parts = arg.split("|")
        if len(parts) not in (3, 4):
            raise MockError(
                "Failed", "usage: add-domain <kind>|<title>|<id1,id2,...>"
                "[|current=<id|none>]")
        kind, title, id_list = [part.strip() for part in parts[:3]]
        if not KIND_RE.fullmatch(kind):
            raise MockError("Failed", "invalid domain kind: %s" % kind)
        segment = kind[0].upper() + kind[1:]
        path = ROOT_PATH + "/" + segment
        if path in self.domains:
            raise MockError("Failed", "object already exists: %s" % path)
        installed = [i.strip() for i in id_list.split(",") if i.strip()]
        current = ""
        if len(parts) == 4:
            key, sep, value = parts[3].strip().partition("=")
            if not sep or key.strip() != "current":
                raise MockError(
                    "Failed", "usage: add-domain <kind>|<title>|<id1,id2,...>"
                    "[|current=<id|none>]")
            value = value.strip()
            current = "" if value in ("", "none") else value
            if current and current not in installed:
                raise MockError("Failed", "current strategy is not installed: "
                                "%s" % current)
        sections = (segment,) if segment in CATALOGUE_SECTIONS else ()
        domain = SimDomain(path, kind, title or kind, "", sections, installed,
                           current=current)
        domain.app = self
        if current:
            domain.last = current
            domain.changed_at = int(time.time()) - SEED_CHANGED_AGO_SECONDS
        self.domains[path] = domain
        self._domain_order.append(path)
        self._register_domain(path)
        self._log("INJECT add-domain %s -> %s (%d strategies, current '%s')"
                  % (kind, path, len(installed), current))

    def _add_strategies(self, arg):
        parts = arg.split("|", 1)
        if len(parts) != 2 or not parts[1].strip():
            raise MockError("Failed",
                            "usage: add-strategies <domain>|<id1,id2,...>")
        domain = self._resolve_ref(parts[0].strip())
        added = []
        for ident in parts[1].split(","):
            ident = ident.strip()
            if ident and ident not in domain.installed:
                domain.installed.append(ident)
                added.append(ident)
        self._log("INJECT add-strategies %s += %s"
                  % (self._short(domain.path), ",".join(added)))

    def dump_state(self):
        data = {"_devices": list(self._dev_order),
                "_catalogue": self.catalogue.path}
        for path, domain in self.domains.items():
            entry = domain.props()
            entry["Kind"] = domain.kind
            entry["Title"] = domain.title
            entry["Installed"] = domain.strategy_ids()
            if domain.kind == "device":
                entry["Model"] = domain.model
                entry["SizeBytes"] = domain.size
                entry["RawStrategy"] = domain.raw
            data[path] = entry
        return json.dumps(data, indent=1, sort_keys=True)

    # ------------------------------------------------------------------
    # 信号发送
    # ------------------------------------------------------------------
    def _emit_props(self, path, iface, props):
        self.conn.emit_signal(None, path, "org.freedesktop.DBus.Properties",
                              "PropertiesChanged",
                              GLib.Variant("(sa{sv}as)", (iface, props, [])))

    def _emit_failed(self, domain, strategy, reason):
        self.conn.emit_signal(None, domain.path, IFACE_POLICY, "StrategyFailed",
                              GLib.Variant("(ss)", (strategy, reason)))

    def _set_devices(self):
        self._emit_props(IO_PATH, IFACE_IO,
                         {"Devices": GLib.Variant("ao", list(self._dev_order))})
        self.conn.emit_signal(None, IO_PATH, IFACE_IO, "DevicesChanged",
                              GLib.Variant("()", ()))

    @staticmethod
    def _short(path):
        return path.rsplit("/", 1)[-1]

    @staticmethod
    def _log(msg):
        print("mock-schedmgrd: %s" % msg, file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# 策略目录定位、总线接入与主循环
# ---------------------------------------------------------------------------
_DAEMON = None  # 防 GC
_OWNER = None


def locate_catalogue():
    """按 环境变量 → 源码树 ../daemon/strategies.ini → 安装路径 依次查找。"""
    configured = os.environ.get(STRATEGIES_ENV, "").strip()
    if configured:
        if not os.path.isfile(configured):
            raise CatalogueError("%s=%s does not exist"
                                 % (STRATEGIES_ENV, configured))
        return os.path.realpath(configured)
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [os.path.join(here, os.pardir, "daemon", "strategies.ini"),
                  STRATEGIES_INSTALLED]
    for candidate in candidates:
        if os.path.isfile(candidate):
            return os.path.realpath(candidate)
    raise CatalogueError(
        "strategy catalogue not found; set %s, or provide one of: %s"
        % (STRATEGIES_ENV, ", ".join(os.path.normpath(c) for c in candidates)))


def _connect():
    address = os.environ.get("KLEINIA_SCHEDMGR_ADDRESS", "").strip()
    if not address:
        return Gio.bus_get_sync(Gio.BusType.SESSION, None)
    # 直连指定地址的总线（GUI 的 mock 模式经同一钩子接入）
    return Gio.DBusConnection.new_for_address_sync(
        address,
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT
        | Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION,
        None, None)


def main():
    global _DAEMON, _OWNER
    try:
        # Gpu / Net（mock 为 more 态新增的资源类型）只在 mock 专用目录里，
        # 与主目录合并后 mock 才认识它们；schedmgrd 的目录不包含这两节
        catalogue = Catalogue(
            locate_catalogue(),
            os.path.join(os.path.dirname(os.path.abspath(__file__)),
                         MOCK_CATALOGUE))
    except CatalogueError as err:
        print("mock-schedmgrd: %s" % err, file=sys.stderr, flush=True)
        return 2
    address = os.environ.get("KLEINIA_SCHEDMGR_ADDRESS", "").strip()
    try:
        conn = _connect()
    except GLib.Error as err:
        print("mock-schedmgrd: cannot connect to %s: %s"
              % (address or "the session bus", err.message),
              file=sys.stderr, flush=True)
        return 1
    owner = BusOwner(conn)
    _DAEMON = MockDaemon(conn, catalogue, owner)
    owner.daemon = _DAEMON
    _OWNER = owner
    owner.own()
    loop = GLib.MainLoop()
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, os_signal.SIGTERM,
                         lambda *_: loop.quit())
    GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, os_signal.SIGINT,
                         lambda *_: loop.quit())
    try:
        loop.run()
    finally:
        owner.release()
    return 0


if __name__ == "__main__":
    if "--help" in sys.argv or "-h" in sys.argv:
        print(__doc__)
        sys.exit(0)
    sys.exit(main())
