#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
# install-dev.sh — 编译 schemas、生成翻译并安装到本机开发扩展目录
# （$HOME/.local/share/gnome-shell/extensions/；用 HOME=... 重定向即可装到别处）
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC="$HERE/schedmgr@kleinia.io"
REPO="$(cd "$HERE/.." && pwd)"
DEST="$HOME/.local/share/gnome-shell/extensions/schedmgr@kleinia.io"

die() { echo "install-dev: ERROR: $*" >&2; exit 1; }

command -v glib-compile-schemas >/dev/null || die "glib-compile-schemas not found (install libglib2.0-bin)"
[ -d "$SRC/schemas" ] || die "$SRC/schemas not found"
[ -f "$REPO/app/locale/gen-translations.py" ] || die "$REPO/app/locale/gen-translations.py not found (run this script from a full repository checkout)"

# 扩展的 gettext 域 kleinia-schedmgr 与 schema 编译结果都是运行所需输入：
# 统一走 app/locale/gen-translations.py 一次生成全部三个域，失败即中止
glib-compile-schemas "$SRC/schemas" || die "glib-compile-schemas failed for $SRC/schemas"
(cd "$REPO/app" && python3 locale/gen-translations.py) \
    || die "translation generation failed (cd app && python3 locale/gen-translations.py)"
[ -f "$SRC/locale/zh_CN/LC_MESSAGES/kleinia-schedmgr.mo" ] \
    || die "$SRC/locale/zh_CN/LC_MESSAGES/kleinia-schedmgr.mo was not produced by app/locale/gen-translations.py"

mkdir -p "$DEST"
rm -rf "$DEST"/{*.js,metadata.json,schemas,icons,locale}
cp -a "$SRC"/. "$DEST"/
# 与打包布局一致：扩展目录内的文件统一 0644（扩展不含可执行文件）
find "$DEST" -type f -exec chmod 0644 {} +

[ -f "$DEST/schemas/gschemas.compiled" ] || die "$DEST/schemas/gschemas.compiled missing after install"
[ -f "$DEST/locale/zh_CN/LC_MESSAGES/kleinia-schedmgr.mo" ] || die "$DEST/locale/zh_CN/LC_MESSAGES/kleinia-schedmgr.mo missing after install"

echo "schedmgr@kleinia.io installed to $DEST"
echo "enable with:  gnome-extensions enable schedmgr@kleinia.io"
