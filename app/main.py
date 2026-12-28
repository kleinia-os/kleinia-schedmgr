#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""main.py — io.kleinia.SchedMgr 应用入口（Adw.Application）。

命令行选项：

  --session       连接会话总线（默认 system 总线）；
                  KLEINIA_SCHEDMGR_BUS=session 环境变量等效
  --page KIND     就绪后直接打开该类型的资源页（cpu / cache / io）；
                  未知类型在 stderr 报错并以退出码 2 结束
"""

import os
import sys

import gi

try:
    gi.require_version("Adw", "1.0")
except ValueError:  # 新 typelib 注册的 Adw 版本号可能是 "1" 而不是 "1.0"，两种都试
    gi.require_version("Adw", "1")
gi.require_version("Gtk", "4.0")
from gi.repository import Adw, Gio, GLib  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import i18n  # noqa: E402,F401  （gettext 初始化：尽早于 window/pages 导入）
from window import SchedMgrWindow  # noqa: E402

APP_ID = "io.kleinia.SchedMgr"

RESOURCE_KINDS = ("cpu", "cache", "io")


class SchedMgrApplication(Adw.Application):
    def __init__(self, bus_type=Gio.BusType.SYSTEM):
        super().__init__(
            application_id=APP_ID,
            flags=(Gio.ApplicationFlags.NON_UNIQUE
                   | Gio.ApplicationFlags.HANDLES_COMMAND_LINE))
        self._bus_type = bus_type
        self._page = None
        self.add_main_option(
            "session", 0, GLib.OptionFlags.NONE, GLib.OptionArg.NONE,
            "Connect to the session bus", None)
        self.add_main_option(
            "page", ord("p"), GLib.OptionFlags.NONE, GLib.OptionArg.STRING,
            "Open a resource page", "KIND")

    def do_handle_local_options(self, options):
        if options.contains("session"):
            self._bus_type = Gio.BusType.SESSION
        if options.contains("page"):
            kind = options.lookup_value("page", GLib.VariantType.new("s"))
            kind = kind.get_string() if kind is not None else ""
            if kind not in RESOURCE_KINDS:
                print("error: unknown resource kind '%s'" % kind,
                      file=sys.stderr)
                return 2
            self._page = kind
        return -1

    def do_command_line(self, _command_line):
        self.activate()
        return 0

    def do_activate(self):
        win = self.props.active_window
        if win is None:
            win = SchedMgrWindow(self, self._bus_type)
        win.present()
        if self._page is not None:
            win.show_page(self._page)


def main():
    bus_type = Gio.BusType.SYSTEM
    if os.environ.get("KLEINIA_SCHEDMGR_BUS", "").strip().lower() == "session":
        bus_type = Gio.BusType.SESSION
    app = SchedMgrApplication(bus_type=bus_type)
    sys.exit(app.run(sys.argv))


if __name__ == "__main__":
    main()
