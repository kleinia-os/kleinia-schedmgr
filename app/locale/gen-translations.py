#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
"""gen-translations.py — 三个 gettext 域的翻译生成与编译（无 msgfmt 也能跑）。

不依赖 gettext 工具链（不要求构建环境安装 msgfmt/xgettext），本脚本自实现
三件事（行为对齐 gettext 工具链）：

  1. **抽取**：按域从源码抽取翻译调用（等价 xgettext --keyword=_）：
       * io.kleinia.SchedMgr    —— app/ 目录下全部 ``*.py``（递归，含子包；开发
         工具 mock-schedmgrd.py / uitest.py / uisnap.py、本脚本自身与测试文件
         除外），``_("...")``、复数 ``_n("...", "...", n)``，ast 解析；
       * kleinia-schedmgrd      —— daemon/ 的 C 源码，``_("...")``，先剥注释
         再正则匹配（glib/gi18n.h 的 gettext 包装宏）；外加策略目录
         daemon/strategies.ini 与 mock 专用的 app/mock-strategies.ini 的
         元数据键（这些键的值本身就是 msgid）；
       * kleinia-schedmgr      —— extension/schedmgr@kleinia.io/ 的 JS 源码，
         ``_("...")`` 与复数 ``_n("...", "...", n)``，先剥注释再正则匹配
         （GNOME Shell 45+ 的 gettext / ngettext 导出）。
     约束：翻译调用的串实参必须是单行普通字符串字面量（不用反引号模板、
     不跨行拼接），否则本脚本显式报错退出。
  2. **写 POT / 合并 PO**：每个域生成 <域>.pot（msgstr 为空），并把
     zh_CN.po 重写为与最新 msgid 清单同步（保留既有译文，新串置空待译，
     源串消失的译文剔除）；复数条目写成 msgid_plural / msgstr[0] 形式。
  3. **编译 MO**：极简 MO 编译器（GNU MO 格式：magic 0x950412de + 原文/译文
     偏移表 + NUL 结尾串）；复数条目的键为 msgid + NUL + msgid_plural，
     值为各复数形式按 NUL 连接（zh_CN nplurals=1，只有 msgstr[0]），与
     msgfmt 的输出布局一致。

.mo 是构建产物（.gitignore 已排除），在打包阶段由本脚本产出。

用法：
  python3 locale/gen-translations.py            # 全流程；有缺译/多余时 rc=1
  python3 locale/gen-translations.py --check    # 只检查，不改任何文件
"""

import ast
import fnmatch
import os
import re
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.dirname(HERE)
REPO_DIR = os.path.dirname(APP_DIR)

# 每个翻译调用点到其所在源文件根目录的相对路径（写进 #: 位置注释）
DOM_APP = "io.kleinia.SchedMgr"
DOM_DAEMON = "kleinia-schedmgrd"
DOM_EXT = "kleinia-schedmgr"

DOMAINS = [
    {
        "domain": DOM_APP,
        "kind": "python",
        "root": APP_DIR,
        # 界面模块会拆到 app/pages/、app/widgets/、app/kleinia_ui/ 等子包，
        # 漏掉任何一个都会让它的条目从 .pot 里消失、在 --check 里变成
        # obsolete，所以 app 域按目录自动发现
        "discover": "python",
        "locale_dir": HERE,
    },
    {
        "domain": DOM_DAEMON,
        "kind": "c",
        "root": os.path.join(REPO_DIR, "daemon"),
        "sources": ["schedmgrd.c", "schedmgr.c", "schedmgr-core.c",
                    "dbus-server.c", "backend-sim.c", "backend-system.c"],
        "gkey_files": [
            ("strategies.ini",
             ("Name", "Description", "SuitedFor", "Group",
              "GroupDescription")),
            # mock 为 more 态新增的 Gpu / Net 资源类型（schedmgrd 拒绝这两个
            # Section，因此它们单独成文件、只由 mock-schedmgrd.py 合并读取）
            ("../app/mock-strategies.ini",
             ("Name", "Description", "SuitedFor", "Group",
              "GroupDescription")),
        ],
        # mock 的 more 态新建显卡与网络两个资源域，它们的 ListDomains 标题
        # msgid 是 PokeEvent add-domain 的运行参数（app/uisnap.py），源码里
        # 没有相应的 gettext 调用，单独登记；译文与策略元数据同在
        # daemon/locale/zh_CN.po
        "literal_msgids": [
            ("GPU", "app/uisnap.py"),
            ("Network", "app/uisnap.py"),
        ],
        "locale_dir": os.path.join(REPO_DIR, "daemon", "locale"),
    },
    {
        "domain": DOM_EXT,
        "kind": "js",
        "root": os.path.join(REPO_DIR, "extension", "schedmgr@kleinia.io"),
        "sources": ["extension.js", "prefs.js"],
        "locale_dir": os.path.join(REPO_DIR, "extension",
                                   "schedmgr@kleinia.io", "locale"),
    },
]

PO_HEADER = (
    "Project-Id-Version: %s 1.0\n"
    "Report-Msgid-Bugs-To: kleinia@kleinia.io\n"
    "POT-Creation-Date: 2026-10-28 23:59+0800\n"
    "Language: zh_CN\n"
    "MIME-Version: 1.0\n"
    "Content-Type: text/plain; charset=UTF-8\n"
    "Content-Transfer-Encoding: 8bit\n"
    "Plural-Forms: nplurals=1; plural=0;\n"
    "X-Generator: locale/gen-translations.py\n"
)


# app 域自动发现时排除的文件：开发工具、本脚本自身
APP_EXCLUDED = {
    "mock-schedmgrd.py",
    "uitest.py",
    "uisnap.py",
    "locale/gen-translations.py",
}
# 以及测试文件（相对路径的 basename 匹配）
APP_EXCLUDED_PATTERNS = ("*-test.py", "test_*.py")


def discover_python_sources(src_root):
    """递归列出 app 目录下全部 ``*.py``（相对路径、排序），排除开发工具、
    本脚本自身与测试文件；一个都没发现时显式报错。"""
    found = []
    for dirpath, dirnames, filenames in os.walk(src_root):
        dirnames.sort()
        for name in sorted(filenames):
            if not name.endswith(".py"):
                continue
            rel = os.path.relpath(os.path.join(dirpath, name),
                                  src_root).replace(os.sep, "/")
            if rel in APP_EXCLUDED:
                continue
            if any(fnmatch.fnmatch(name, pat)
                   for pat in APP_EXCLUDED_PATTERNS):
                continue
            found.append(rel)
    if not found:
        raise SystemExit("gen-translations: 在 %s 下没有发现任何 Python 源文件"
                         "（自动发现失败）" % src_root)
    return found


# ---------------------------------------------------------------------------
# 1. 抽取
# ---------------------------------------------------------------------------
def _unescape(s, path, line):
    """字符串字面量的转义还原；遇到不认识的转义显式报错，保证抽取可靠。"""
    out = []
    i = 0
    table = {"n": "\n", "t": "\t", '"': '"', "'": "'", "\\": "\\"}
    while i < len(s):
        c = s[i]
        if c == "\\":
            if i + 1 >= len(s) or s[i + 1] not in table:
                raise SystemExit("gen-translations: %s:%d — 不支持的转义序列"
                                 % (path, line))
            out.append(table[s[i + 1]])
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def extract_python(src_root, sources):
    """Python：ast 遍历 ``_("...")`` 与复数 ``_n("...", "...", n)``
    （串实参必须为字符串常量）。"""
    entries = {}   # msgid -> [(relpath, line), ...]
    plurals = {}   # msgid -> msgid_plural
    for src in sources:
        path = os.path.join(src_root, src)
        if not os.path.isfile(path):
            raise SystemExit("gen-translations: missing source file: %s"
                             % path)
        try:
            tree = ast.parse(open(path, encoding="utf-8").read(),
                             filename=src)
        except SyntaxError as err:
            raise SystemExit("gen-translations: %s:%d — 无法解析：%s"
                             % (src, err.lineno or 0, err.msg))
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if not (isinstance(func, ast.Name) and
                    func.id in ("_", "_n")):
                continue
            args = node.args[:2] if func.id == "_n" else node.args[:1]
            if len(args) < (2 if func.id == "_n" else 1) or \
                    not all(isinstance(a, ast.Constant) and
                            isinstance(a.value, str) for a in args):
                raise SystemExit("gen-translations: %s:%d — %s() 的串实参必须"
                                 "是字符串常量"
                                 % (src, node.lineno, func.id))
            msgid = args[0].value
            entries.setdefault(msgid, []).append((src, node.lineno))
            if func.id == "_n":
                if msgid in plurals and plurals[msgid] != args[1].value:
                    raise SystemExit("gen-translations: %s:%d — %r 的复数形"
                                     "不一致" % (src, node.lineno, msgid))
                plurals[msgid] = args[1].value
    return entries, plurals


def _strip_line_comments(text, line_comment, block_open, block_close,
                         quote_chars):
    """通用注释剥离：字符串字面量（quote_chars，含 \\ 转义）保持原样，
    行注释/块注释整体替换为空格（保留换行，行号不漂移）。"""
    out = []
    i = 0
    n = len(text)
    quote = None            # 当前所处的引号字符，None = 在代码里
    while i < n:
        c = text[i]
        if quote:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(text[i + 1])
                i += 2
                continue
            if c == quote:
                quote = None
            i += 1
            continue
        if c in quote_chars:
            quote = c
            out.append(c)
            i += 1
            continue
        if text.startswith(line_comment, i):
            while i < n and text[i] != "\n":
                out.append(" " if text[i] != "\n" else "\n")
                i += 1
            continue
        if text.startswith(block_open, i):
            end = text.find(block_close, i + len(block_open))
            if end < 0:
                end = n
            for ch in text[i:end + len(block_close)]:
                out.append(ch if ch == "\n" else " ")
            i = end + len(block_close)
            continue
        out.append(c)
        i += 1
    return "".join(out)


# C 源码里的 ``_("...")`` 与静态表的 no-op 标记 ``N_("...")``
# （glib/gi18n.h 的 gettext 宏；单行字面量）
C_GETTEXT_RE = re.compile(
    r'(?<![A-Za-z0-9_])N?_\s*\(\s*"((?:\\.|[^"\\])*)"\s*\)')
# JS 里的 ``_("...")`` 与 ``_n("...", "...", n)``（GNOME Shell 的 gettext /
# ngettext 导出；单行普通字面量）
JS_GETTEXT_RE = re.compile(
    r"""(?<![\w$.])_\s*\(\s*(?P<q>['"])(?P<s>(?:\\.|(?!(?P=q)).)*)(?P=q)\s*\)""")
JS_NGETTEXT_RE = re.compile(
    r"""(?<![\w$.])_n\s*\(\s*(?P<q1>['"])(?P<s1>(?:\\.|(?!(?P=q1)).)*)(?P=q1)
\s*,\s*(?P<q2>['"])(?P<s2>(?:\\.|(?!(?P=q2)).)*)(?P=q2)\s*,""",
    re.VERBOSE)


def _line_of(text, pos):
    return text.count("\n", 0, pos) + 1


def extract_c(src_root, sources):
    entries = {}
    for src in sources:
        path = os.path.join(src_root, src)
        if not os.path.isfile(path):
            raise SystemExit("gen-translations: missing source file: %s"
                             % path)
        text = _strip_line_comments(open(path, encoding="utf-8").read(),
                                    "//", "/*", "*/", '"')
        for m in C_GETTEXT_RE.finditer(text):
            msgid = _unescape(m.group(1), src, _line_of(text, m.start()))
            entries.setdefault(msgid, []).append(
                (src, _line_of(text, m.start())))
    return entries, {}


def extract_js(src_root, sources):
    entries = {}
    plurals = {}
    for src in sources:
        path = os.path.join(src_root, src)
        if not os.path.isfile(path):
            raise SystemExit("gen-translations: missing source file: %s"
                             % path)
        text = _strip_line_comments(open(path, encoding="utf-8").read(),
                                    "//", "/*", "*/", "'\"`")
        for m in JS_NGETTEXT_RE.finditer(text):
            line = _line_of(text, m.start())
            msgid = _unescape(m.group("s1"), src, line)
            msgid_plural = _unescape(m.group("s2"), src, line)
            entries.setdefault(msgid, []).append((src, line))
            if msgid in plurals and plurals[msgid] != msgid_plural:
                raise SystemExit("gen-translations: %s:%d — %r 的复数形不一"
                                 "致" % (src, line, msgid))
            plurals[msgid] = msgid_plural
        for m in JS_GETTEXT_RE.finditer(text):
            line = _line_of(text, m.start())
            msgid = _unescape(m.group("s"), src, line)
            entries.setdefault(msgid, []).append((src, line))
    return entries, plurals


def extract_gkey(src_root, files):
    """GKeyFile：策略目录 daemon/strategies.ini 里列出的键，其值本身就是
    守护进程域的 msgid（组名只决定分区与顺序，不参与翻译）。"""
    entries = {}
    for name, keys in files:
        path = os.path.join(src_root, name)
        if not os.path.isfile(path):
            raise SystemExit("gen-translations: missing source file: %s"
                             % path)
        for lineno, raw in enumerate(open(path, encoding="utf-8"), 1):
            line = raw.strip()
            if not line or line[0] in "#;":
                continue
            if line.startswith("["):
                if not line.endswith("]"):
                    raise SystemExit("gen-translations: %s:%d — 组名缺少 ]"
                                     % (name, lineno))
                continue
            key, sep, value = line.partition("=")
            if not sep:
                raise SystemExit("gen-translations: %s:%d — 不是 key=value"
                                 % (name, lineno))
            value = value.strip()
            if key.strip() in keys and value:
                entries.setdefault(value, []).append((name, lineno))
    return entries


EXTRACTORS = {"python": extract_python, "c": extract_c, "js": extract_js}


def extract(spec):
    sources = spec.get("sources", [])
    if spec.get("discover") == "python":
        sources = discover_python_sources(spec["root"])
    entries, plurals = EXTRACTORS[spec["kind"]](spec["root"], sources)
    if spec.get("gkey_files"):
        for msgid, places in extract_gkey(spec["root"],
                                          spec["gkey_files"]).items():
            entries.setdefault(msgid, []).extend(places)
    for msgid, path in spec.get("literal_msgids", ()):
        entries.setdefault(msgid, []).append((path, 0))
    return entries, plurals


# ---------------------------------------------------------------------------
# 2. PO 读写（支持多行字符串、标准转义与复数条目）
# ---------------------------------------------------------------------------
def _escape(s):
    return s.replace("\\", "\\\\").replace('"', '\\"') \
            .replace("\n", "\\n").replace("\t", "\\t")


def _unescape_po(s):
    out = []
    i = 0
    while i < len(s):
        c = s[i]
        if c == "\\" and i + 1 < len(s):
            nxt = s[i + 1]
            out.append({"n": "\n", "t": "\t", '"': '"', "\\": "\\"}.get(
                nxt, "\\" + nxt))
            i += 2
        else:
            out.append(c)
            i += 1
    return "".join(out)


def _inner(quoted):
    """取 PO 引号串的内部内容（已去掉首尾引号，转义序列保留待统一 unescape）。"""
    s = quoted.strip()
    if len(s) >= 2 and s.startswith('"') and s.endswith('"'):
        return s[1:-1]
    return s


def parse_po(path):
    """解析 PO → (header_msgstr, {msgid: msgstr[0]}, {msgid: msgid_plural})。
    多行字符串已拼接。"""
    if not os.path.isfile(path):
        return "", {}, {}
    lines = open(path, encoding="utf-8").read().splitlines()

    header = ""
    table = {}
    plurals = {}
    state = None        # None | "id" | "plural" | "str"
    forms = []          # msgstr 各复数形式的当前积累（按 [n] 索引）
    cur_form = 0        # 续行当前追加的复数形式下标
    cur_id = []
    cur_plural = []

    def flush():
        nonlocal header, state, forms, cur_form, cur_id, cur_plural
        if state == "str":
            msgid = _unescape_po("".join(cur_id))
            msgstr = _unescape_po("".join(forms[0])) if forms else ""
            if msgid == "":
                header = msgstr
            else:
                table[msgid] = msgstr
                if cur_plural:
                    plurals[msgid] = _unescape_po("".join(cur_plural))
        state, forms, cur_form, cur_id, cur_plural = None, [], 0, [], []

    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("msgid_plural "):
            state = "plural"
            cur_plural = [_inner(stripped[13:])] if stripped[13:].strip() \
                else []
            continue
        if stripped.startswith("msgid "):
            flush()
            state = "id"
            cur_id = [_inner(stripped[6:])] if stripped[6:].strip() else []
            continue
        if stripped.startswith("msgstr["):
            idx = int(stripped[7:stripped.index("]")])
            state = "str"
            cur_form = idx
            rest = stripped[stripped.index("]") + 1:].strip()
            while len(forms) <= idx:
                forms.append([])
            forms[idx] = [_inner(rest)] if rest else []
            continue
        if stripped.startswith("msgstr "):
            state = "str"
            cur_form = 0
            rest = stripped[7:].strip()
            forms = [[_inner(rest)] if rest else []]
            continue
        if stripped.startswith('"'):
            if state == "id":
                cur_id.append(_inner(stripped))
            elif state == "plural":
                cur_plural.append(_inner(stripped))
            elif state == "str":
                forms[cur_form].append(_inner(stripped))
    flush()
    return header, table, plurals


def _format_str_block(keyword, value):
    """把 keyword + 转义串写成 PO 行；长串（如 header）按 \\n 拆多行。"""
    escaped = _escape(value)
    if "\\n" in escaped:
        parts = escaped.split("\\n")
        out = ['%s ""' % keyword]
        for i, part in enumerate(parts):
            chunk = part + ("\\n" if i < len(parts) - 1 else "")
            if chunk:
                out.append('"%s"' % chunk)
        return out
    return ['%s "%s"' % (keyword, escaped)]


def write_catalog(path, entries, plurals, header, translated, title_lines):
    """entries: {msgid: [(file,line),...]}，plurals: {msgid: msgid_plural}；
    按 msgid 排序写 PO/POT。"""
    out = list(title_lines)
    out.extend(_format_str_block("msgstr", header))
    for msgid in sorted(entries):
        out.append("")
        out.append("#: " + " ".join(
            "%s:%d" % r if r[1] else r[0] for r in entries[msgid]))
        out.append('msgid "%s"' % _escape(msgid))
        if msgid in plurals:
            out.append('msgid_plural "%s"' % _escape(plurals[msgid]))
            out.append('msgstr[0] "%s"' % _escape(translated.get(msgid, "")))
        else:
            out.append('msgstr "%s"' % _escape(translated.get(msgid, "")))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(out) + "\n")


# ---------------------------------------------------------------------------
# 3. 极简 MO 编译器（GNU MO：0x950412de，小端偏移表）
# ---------------------------------------------------------------------------
def compile_mo(catalog, plural_catalog):
    """catalog: {msgid: msgstr}，plural_catalog: {msgid: (msgid_plural, [msgstr...])}。

    header 条目不能省：Python gettext / glibc dgettext 都靠它声明的
    Content-Type charset 解码译文（缺省按 ASCII，UTF-8 中文会解码失败）。
    复数条目按 msgfmt 的布局存储：键 = msgid + NUL + msgid_plural，值 = 各
    复数形式按 NUL 连接；glibc 与 Python 的 ngettext 都按该复合键查找。
    """
    pairs = [(k, v) for k, v in catalog.items() if v]
    for msgid, (msgid_plural, forms) in plural_catalog.items():
        present = [f for f in forms if f]
        if present:
            pairs.append((msgid + "\0" + msgid_plural, "\0".join(present)))
    pairs.sort()
    n = len(pairs)
    ids = b""
    strs = b""
    offsets = []
    for msgid, msgstr in pairs:
        ib = msgid.encode("utf-8")
        sb = msgstr.encode("utf-8")
        offsets.append((len(ids), len(ib), len(strs), len(sb)))
        ids += ib + b"\0"
        strs += sb + b"\0"
    keystart = 7 * 4 + 16 * n
    valuestart = keystart + len(ids)
    koffsets = b""
    voffsets = b""
    for o1, l1, o2, l2 in offsets:
        koffsets += struct.pack("<II", l1, o1 + keystart)
        voffsets += struct.pack("<II", l2, o2 + valuestart)
    output = struct.pack("<Iiiiiii",
                         0x950412de, 0, n, 7 * 4, 7 * 4 + n * 8, 0, 0)
    output += koffsets + voffsets + ids + strs
    return output


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
def process(spec, check_only):
    domain = spec["domain"]
    locale_dir = spec["locale_dir"]
    po_path = os.path.join(locale_dir, "zh_CN.po")
    pot_path = os.path.join(locale_dir, "%s.pot" % domain)
    mo_path = os.path.join(locale_dir, "zh_CN", "LC_MESSAGES", "%s.mo"
                           % domain)

    entries, plurals = extract(spec)
    header, translated, po_plurals = parse_po(po_path)
    _, pot_translated, _ = parse_po(pot_path)

    missing = sorted(m for m in entries if not translated.get(m))
    extra = sorted(m for m in translated if m not in entries)
    stale = sorted(m for m in pot_translated if m not in entries)
    stale += sorted(m for m in entries if m not in pot_translated)
    print("gen-translations: %s: %d msgid(s); zh_CN.po: %d translated, "
          "%d missing, %d obsolete, %d template-drift"
          % (domain, len(entries), len(entries) - len(missing),
             len(missing), len(extra), len(stale)))
    for m in missing:
        print("  MISSING: %r" % m[:72])
    for m in extra:
        print("  OBSOLETE: %r" % m[:72])
    for m in stale:
        print("  TEMPLATE-STALE: %r" % m[:72])

    ok = not missing and not extra and not stale
    if check_only:
        return ok

    os.makedirs(locale_dir, exist_ok=True)
    pot_lines = ["# %s — translation template (POT)." % domain,
                 "# Generated by locale/gen-translations.py; edit zh_CN.po,",
                 "# never this file.", ""]
    po_lines = ["# %s — Simplified Chinese translations." % domain,
                "# 中文译文；由 locale/gen-translations.py 与源码同步合并，",
                "# 译文请直接编辑本文件。", ""]
    write_catalog(pot_path, entries, plurals, PO_HEADER % domain, {},
                  pot_lines)
    write_catalog(po_path, entries, plurals, header or PO_HEADER % domain,
                  translated, po_lines)
    os.makedirs(os.path.dirname(mo_path), exist_ok=True)
    # 复数条目只以复合键进 MO（与 msgfmt 一致）；普通条目排除它们避免歧义
    full = {m: t for m, t in translated.items()
            if m in entries and m not in plurals}
    full[""] = header or PO_HEADER % domain      # header 条目进 MO（charset 声明）
    plural_forms = {m: (plurals[m], [translated.get(m, "")])
                    for m in plurals if m in entries}
    with open(mo_path, "wb") as fh:
        fh.write(compile_mo(full, plural_forms))
    print("gen-translations: %s: wrote %s, zh_CN.po, %s"
          % (domain, os.path.basename(pot_path),
             os.path.relpath(mo_path, locale_dir)))
    return ok


def main():
    check_only = "--check" in sys.argv[1:]
    ok = True
    for spec in DOMAINS:
        ok = process(spec, check_only) and ok
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
