#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""ui-lint.py — UI 代码的静态规范检查（无第三方依赖）。

扫描 ``app/`` 下参与界面的模块（main.py、window.py、present.py、
pages/*.py、kleinia_ui/*.py、widgets/*.py、diagrams.py），跳过客户端、
mock 守护进程、测试与截图工具及 gettext 封装。规则：

  1. 颜色字面量：十六进制 ``#rgb``/``#rrggbb``、``rgb(``/``rgba(``、
     ``Gdk.RGBA`` 直接带常量参数（数值或颜色名）。颜色只能来自样式表。
  2. 字号与字体名字面量：``set_font_size`` / ``set_font_name`` /
     ``set_absolute_size`` / ``font-size`` / ``font_family=`` /
     ``Pango.AttrSize``。``FontDescription.set_size()`` 只允许出现在
     diagrams.py（示意图像素几何要按比例缩放），且参数必须是表达式。
  3. 间距六档：``set_margin_top|bottom|start|end(N)``、``set_spacing(N)``、
     ``set_margin(N)`` 的 N 只能是 0 或 2/4/6/12/18/24/36/48。
     变量传参不在静态检查范围内；``set_size_request`` 不受约束
     （示意图列宽等固定尺寸）。
  4. 弃用组件：``Adw.PreferencesWindow``、``Adw.MessageDialog``、
     ``AdwPreferencesWindow``、``gtk_widget_override``。

违例按 ``文件:行: 规则: 说明`` 打印；有任何违例即以退出码 1 结束，
没有违例时退出码 0。``suggested-action`` 的数量与 AT-SPI 角色/名称属于
运行时检查，由界面回归测试覆盖，不在静态扫描范围内。
"""

import ast
import os
import sys

APP_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(
    __file__))), "app")

SKIP_FILES = {
    "schedmgr-client.py",
    "mock-schedmgrd.py",
    "uitest.py",
    "uisnap.py",
    "i18n.py",
}

TOP_LEVEL = ("main.py", "window.py", "present.py", "diagrams.py")
PACKAGES = ("pages", "kleinia_ui", "widgets")

SPACING_VALUES = {0, 2, 4, 6, 12, 18, 24, 36, 48}
DEPRECATED_NAMES = {"gtk_widget_override"}

FONT_SIZE_CALLS = {"set_font_size", "set_font_name", "set_absolute_size"}
MARGIN_CALLS = {"set_margin_top", "set_margin_bottom", "set_margin_start",
                "set_margin_end", "set_spacing", "set_margin"}


def source_files():
    files = []
    for name in TOP_LEVEL:
        path = os.path.join(APP_DIR, name)
        if os.path.isfile(path):
            files.append(path)
    for package in PACKAGES:
        directory = os.path.join(APP_DIR, package)
        if not os.path.isdir(directory):
            continue
        for name in sorted(os.listdir(directory)):
            if name.endswith(".py") and name not in SKIP_FILES:
                files.append(os.path.join(directory, name))
    return files


def dotted(node):
    """``Adw.PreferencesWindow`` 形式的 Attribute 链 → 点号字符串。"""
    parts = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if isinstance(current, ast.Name):
        parts.append(current.id)
    return ".".join(reversed(parts))


def constant_int(node):
    if isinstance(node, ast.Constant) and type(node.value) is int:
        return node.value
    return None


def call_name(node):
    if isinstance(node, ast.Call):
        return dotted(node.func)
    return ""


class Lint(ast.NodeVisitor):
    def __init__(self, path, tree):
        self.path = path
        self.display = os.path.relpath(path, os.path.dirname(APP_DIR))
        self.tree = tree
        self.violations = []
        self.is_diagrams = os.path.basename(path) == "diagrams.py"

    def report(self, node, rule, message):
        self.violations.append((self.display, node.lineno, rule, message))

    def run(self):
        self.visit(self.tree)
        return self.violations

    # -- 规则 1：颜色字面量 ------------------------------------------------
    def visit_Constant(self, node):
        if not isinstance(node.value, str):
            return
        text = node.value
        if "#" in text and _looks_like_hex(text):
            self.report(node, "color", "hex colour literal %r; take colours "
                                     "from the stylesheet" % text)
        elif "rgb(" in text or "rgba(" in text:
            self.report(node, "color", "rgb() colour literal %r; take "
                                       "colours from the stylesheet" % text)
        elif "font-size" in text:
            self.report(node, "font", "font-size in %r bypasses the "
                                      "stylesheet" % text)

    def visit_Call(self, node):
        name = call_name(node)
        short = name.rsplit(".", 1)[-1]
        # 规则 1：Gdk.RGBA 直接带常量参数
        if name == "Gdk.RGBA" or name == "Gdk.RGBA.parse":
            arguments = list(node.args) + [kw.value for kw in node.keywords]
            if any(isinstance(argument, ast.Constant)
                   for argument in arguments):
                self.report(node, "color",
                            "Gdk.RGBA built from a literal; take colours "
                            "from the stylesheet")
        # 规则 2：字号与字体名
        if short in FONT_SIZE_CALLS:
            self.report(node, "font", "%s() sets a font size or family "
                                     "outside the stylesheet" % short)
        # FontDescription.set_size 常写成 description.set_size(...)，
        # 接收者名字不固定，按方法名判定；该名字在本树只用于字体描述。
        if short == "set_size":
            if not self.is_diagrams:
                self.report(node, "font",
                            "FontDescription.set_size() outside diagrams.py")
            elif node.args and isinstance(node.args[0], ast.Constant):
                self.report(node, "font",
                            "FontDescription.set_size() must scale an "
                            "expression, not a fixed number")
        for keyword in node.keywords:
            if keyword.arg == "font_family":
                self.report(node, "font", "font_family= bypasses the "
                                          "stylesheet font settings")
        # 规则 3：间距六档
        if short in MARGIN_CALLS:
            values = list(node.args) + [kw.value for kw in node.keywords
                                        if kw.arg in (None, "margin",
                                                      "spacing")]
            for argument in values:
                value = constant_int(argument)
                if value is not None and value not in SPACING_VALUES:
                    self.report(node, "spacing",
                                "%s(%d) is not one of the six spacing steps"
                                % (short, value))
                    break
        self.generic_visit(node)

    # -- 规则 2 / 4：属性引用 ----------------------------------------------
    def visit_Attribute(self, node):
        name = dotted(node)
        if name == "Pango.AttrSize":
            self.report(node, "font", "Pango.AttrSize sets a fixed font size")
        if name in ("Adw.PreferencesWindow", "Adw.MessageDialog"):
            self.report(node, "deprecated",
                        "%s is deprecated; use AdwAlertDialog or a plain "
                        "window" % name)
        if node.attr in DEPRECATED_NAMES:
            self.report(node, "deprecated", "%s is deprecated" % node.attr)
        self.generic_visit(node)

    def visit_Name(self, node):
        if node.id in DEPRECATED_NAMES:
            self.report(node, "deprecated", "%s is deprecated" % node.id)


_HEX_DIGITS = set("0123456789abcdefABCDEF")


def _looks_like_hex(text):
    """字符串里出现 ``#`` 后跟 3–8 个十六进制数字（CSS 颜色的形状）。"""
    for index, char in enumerate(text):
        if char != "#":
            continue
        length = 0
        while (index + 1 + length < len(text)
               and text[index + 1 + length] in _HEX_DIGITS):
            length += 1
        if 3 <= length <= 8:
            return True
    return False


def main():
    files = source_files()
    if not files:
        print("ui-lint: no UI sources found under %s" % APP_DIR,
              file=sys.stderr)
        return 2
    violations = []
    for path in files:
        try:
            with open(path, encoding="utf-8") as handle:
                tree = ast.parse(handle.read(), filename=path)
        except SyntaxError as err:
            print("%s:%s: syntax: %s" % (os.path.relpath(path, APP_DIR),
                                        err.lineno, err.msg))
            violations.append((path, err.lineno, "syntax", err.msg))
            continue
        violations.extend(Lint(path, tree).run())
    for path, line, rule, message in sorted(violations,
                                            key=lambda item: (item[0],
                                                              item[1])):
        print("%s:%d: %s: %s" % (path, line, rule, message))
    if violations:
        print("ui-lint: %d violation(s)" % len(violations), file=sys.stderr)
        return 1
    print("ui-lint: %d file(s) clean" % len(files))
    return 0


if __name__ == "__main__":
    sys.exit(main())
