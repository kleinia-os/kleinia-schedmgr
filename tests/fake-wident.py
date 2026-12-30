#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""fake-wident.py — 假 wident 发布者（测试用）。

在私有 session 总线上持有 io.kleinia.Wident，于 /io/kleinia/Wident 上用
io.kleinia.Classify1 应答 GetSystemState/ListScenarios/ListSubjects，并用
附加的 io.kleinia.Wident.Control1 接受测试指令：

  SetState(s scenario, t revision)  设置主导场景（空串 = 无主导场景）与修订号
  EmitSystemChanged()              按当前状态发一次 SystemChanged
  SetReplyDelay(u ms)              GetSystemState 应答前等待的毫秒数（快照在
                                   请求到达时取样，因此可造出"过期快照"）
  ReturnNull(b)                    GetSystemState 改答 JSON 的 null
  DropName(u ms)                   放弃总线名，ms 毫秒后重新持有（0 = 不再持有）

SystemState 的形状按契约版本 3：dominant{scenario,unit,stable_ms} 或 null，
revision 为单调计数器。就绪时向 stderr 追加一行 "fake-wident ready"，测试据此
等它拿到总线名。

用法：python3 tests/fake-wident.py
"""

import json
import sys

import gi

gi.require_version("Gio", "2.0")
gi.require_version("GLib", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

BUS_NAME = "io.kleinia.Wident"
PATH = "/io/kleinia/Wident"
IFACE = "io.kleinia.Classify1"
CONTROL_IFACE = "io.kleinia.Wident.Control1"

NODE_XML = """<node>
  <interface name="io.kleinia.Classify1">
    <method name="ListSubjects"><arg type="as" direction="out"/></method>
    <method name="ListScenarios"><arg type="a(ss)" direction="out"/></method>
    <method name="GetSystemState"><arg type="s" direction="out"/></method>
    <property name="SchemaVersion" type="u" access="read"/>
    <signal name="SystemChanged">
      <arg type="s"/><arg type="t"/>
    </signal>
  </interface>
  <interface name="io.kleinia.Wident.Control1">
    <method name="SetState">
      <arg type="s" direction="in"/><arg type="t" direction="in"/>
    </method>
    <method name="EmitSystemChanged"/>
    <method name="SetReplyDelay"><arg type="u" direction="in"/></method>
    <method name="ReturnNull"><arg type="b" direction="in"/></method>
    <method name="DropName"><arg type="u" direction="in"/></method>
  </interface>
</node>"""

STATE = {
    "scenario": None,      # dominant.scenario, None = no dominant scene
    "revision": 0,
    "delay_ms": 0,
    "null_reply": False,
}
OWNER = {"id": 0}
CONN = {"conn": None}


def log(msg):
    sys.stderr.write("fake-wident: %s\n" % msg)
    sys.stderr.flush()


def state_json(scenario, revision):
    dominant = None
    if scenario:
        dominant = {"scenario": scenario, "unit": "app-sim", "stable_ms": 3000}
    return json.dumps({
        "schema": 3,
        "dominant": dominant,
        "focus": None,
        "subjects": [],
        "tasks": [],
        "sources": {},
        "rules": {},
        "revision": revision,
    }, sort_keys=True)


def handle_classify(conn, sender, path, iface, method, params, inv):
    if method == "GetSystemState":
        # the snapshot is taken when the request arrives: a delay then
        # produces a reply that can be older than a SystemChanged sent while
        # the call was in flight
        snapshot = (STATE["scenario"], STATE["revision"], STATE["null_reply"],
                    STATE["delay_ms"])

        def reply():
            scenario, revision, null_reply, _delay = snapshot
            text = "null" if null_reply else state_json(scenario, revision)
            log("GetSystemState -> %s" % text)
            inv.return_value(GLib.Variant("(s)", (text,)))
            return GLib.SOURCE_REMOVE

        GLib.timeout_add(max(int(snapshot[3]), 1), reply)
        return
    if method == "ListScenarios":
        inv.return_value(GLib.Variant("(a(ss))", ([("desktop", "kleinia"),
                                                  ("work", "kleinia")],)))
        return
    if method == "ListSubjects":
        inv.return_value(GLib.Variant("(as)", ([],)))
        return
    inv.return_dbus_error("io.kleinia.Wident.Unknown", "unknown method " + method)


def handle_control(conn, sender, path, iface, method, params, inv):
    if method == "SetState":
        scenario, revision = params.unpack()
        STATE["scenario"] = scenario or None
        STATE["revision"] = int(revision)
        log("SetState scenario=%s revision=%d"
            % (STATE["scenario"], STATE["revision"]))
        inv.return_value(None)
        return
    if method == "EmitSystemChanged":
        text = state_json(STATE["scenario"], STATE["revision"])
        log("SystemChanged %s" % text)
        CONN["conn"].emit_signal(None, PATH, IFACE, "SystemChanged",
                                 GLib.Variant("(st)", (text, GLib.get_monotonic_time())))
        inv.return_value(None)
        return
    if method == "SetReplyDelay":
        STATE["delay_ms"] = int(params.unpack()[0])
        log("reply delay %d ms" % STATE["delay_ms"])
        inv.return_value(None)
        return
    if method == "ReturnNull":
        STATE["null_reply"] = bool(params.unpack()[0])
        log("null reply %s" % STATE["null_reply"])
        inv.return_value(None)
        return
    if method == "DropName":
        down_ms = int(params.unpack()[0])

        def reown():
            log("re-owning %s" % BUS_NAME)
            OWNER["id"] = Gio.bus_own_name(
                Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.NONE,
                None, lambda *a: log("name acquired"), None)
            return GLib.SOURCE_REMOVE

        if OWNER["id"]:
            Gio.bus_unown_name(OWNER["id"])
            OWNER["id"] = 0
        log("released %s for %d ms" % (BUS_NAME, down_ms))
        if down_ms > 0:
            GLib.timeout_add(down_ms, reown)
        inv.return_value(None)
        return
    inv.return_dbus_error("io.kleinia.Wident.Unknown", "unknown method " + method)


def get_property(conn, sender, path, iface, name):
    if iface == IFACE and name == "SchemaVersion":
        return GLib.Variant("u", 3)
    raise KeyError(name)


def main():
    conn = Gio.bus_get_sync(Gio.BusType.SESSION, None)
    CONN["conn"] = conn
    node = Gio.DBusNodeInfo.new_for_xml(NODE_XML)
    for iface_name, handler in ((IFACE, handle_classify),
                                (CONTROL_IFACE, handle_control)):
        conn.register_object(PATH, node.lookup_interface(iface_name),
                             handler, get_property, None)
    OWNER["id"] = Gio.bus_own_name(
        Gio.BusType.SESSION, BUS_NAME, Gio.BusNameOwnerFlags.NONE,
        lambda *a: log("name acquired"), None, None)
    log("ready")
    GLib.MainLoop().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
