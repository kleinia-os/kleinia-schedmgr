#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
# Stage-install Kleinia Sched Manager into DESTDIR.
#   DESTDIR=/tmp/stage PREFIX=/usr SYSCONFDIR=/etc ./install-destdir.sh
# Every component is required: a missing input (daemon build, app file,
# extension directory, schema, translation) aborts the staging with an
# explicit error instead of producing a silently incomplete package.
# SKIP_DAEMON=1 opts out of the daemon step explicitly.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
DESTDIR="${DESTDIR:-}"
PREFIX="${PREFIX:-/usr}"
SYSCONFDIR="${SYSCONFDIR:-/etc}"
SYSTEMD_UNIT_DIR="${SYSTEMD_UNIT_DIR:-/usr/lib/systemd/system}"

dst() { # dst <relative-path>
    local d="$DESTDIR/$1"
    mkdir -p "$d" && printf '%s\n' "$d"
}

die() { echo "install-destdir: ERROR: $*" >&2; exit 1; }
note() { echo "install-destdir:    $*" >&2; }

[ -n "$DESTDIR" ] || die "DESTDIR is empty; refusing to touch the live system (refusing empty DESTDIR is intentional)."

# --- 1. daemon (schedmgrd + schedmgr) --------------------------------------
if [ "${SKIP_DAEMON:-0}" != "1" ]; then
    if [ ! -x "$ROOT/daemon/schedmgrd" ] || [ ! -x "$ROOT/daemon/schedmgr" ]; then
        make -C "$ROOT/daemon" all || die "daemon build failed"
    fi
    install -m 0755 "$ROOT/daemon/schedmgrd"    "$(dst "$PREFIX/bin")/schedmgrd"
    install -m 0755 "$ROOT/daemon/schedmgr" "$(dst "$PREFIX/bin")/schedmgr"
    # the daemon refuses to start without its strategy catalog
    [ -f "$ROOT/daemon/strategies.ini" ] \
        || die "daemon/strategies.ini missing — schedmgrd cannot start without its strategy catalog"
    install -m 0644 "$ROOT/daemon/strategies.ini" \
            "$(dst "$PREFIX/share/kleinia/schedmgr")/strategies.ini"
    # the scene table [Auto] Table points at; schedmgrd refuses to start with
    # Enable=true when it is absent
    [ -f "$ROOT/daemon/scene-policies.ini" ] \
        || die "daemon/scene-policies.ini missing — [Auto] Table must ship with the package"
    install -m 0644 "$ROOT/daemon/scene-policies.ini" \
            "$(dst "$PREFIX/share/kleinia/schedmgr")/scene-policies.ini"
else
    note "SKIP_DAEMON=1 — skipping daemon"
fi

# --- 2. DBus / systemd / polkit / config ----------------------------------
install -m 0644 "$HERE/io.kleinia.SchedMgr.conf" \
        "$(dst "$PREFIX/share/dbus-1/system.d")/io.kleinia.SchedMgr.conf"
install -m 0644 "$HERE/io.kleinia.SchedMgr.service" \
        "$(dst "$PREFIX/share/dbus-1/system-services")/io.kleinia.SchedMgr.service"
install -m 0644 "$ROOT/dist/systemd/kleinia-schedmgrd.service" \
        "$(dst "$SYSTEMD_UNIT_DIR")/kleinia-schedmgrd.service"
install -m 0644 "$HERE/io.kleinia.schedmgr.policy" \
        "$(dst "$PREFIX/share/polkit-1/actions")/io.kleinia.schedmgr.policy"

conf_dir="$(dst "$SYSCONFDIR/kleinia")"
if [ -e "$conf_dir/schedmgr.conf" ]; then
    die "$SYSCONFDIR/kleinia/schedmgr.conf already exists in DESTDIR; stage trees must be fresh (the packaging recipe removes build-out/stage before staging)"
fi
install -m 0644 "$HERE/schedmgr.conf" "$conf_dir/schedmgr.conf"
install -d "$(dst "/var/lib/kleinia/schedmgr")"

# license text ships verbatim from the repository root
[ -f "$ROOT/LICENSE" ] || die "LICENSE not found at repository root"
lic_dir="$(dst "$PREFIX/share/licenses/kleinia-schedmgr")"
install -m 0644 "$ROOT/LICENSE" "$lic_dir/LICENSE"

# --- 3. translations (.mo are build artifacts produced by
#        app/locale/gen-translations.py for all three domains) -------------
app_src="$ROOT/app"
ext_src="$ROOT/extension/schedmgr@kleinia.io"
[ -d "$app_src/locale" ] || die "app/locale not found; translations are a packaging input"
if ! ls "$app_src"/locale/*/LC_MESSAGES/*.mo \
        "$ROOT/daemon"/locale/*/LC_MESSAGES/*.mo \
        "$ext_src"/locale/*/LC_MESSAGES/*.mo >/dev/null 2>&1; then
    note "compiled .mo incomplete — running app/locale/gen-translations.py"
    (cd "$app_src" && python3 locale/gen-translations.py) \
        || die "translation generation failed (cd app && python3 locale/gen-translations.py)"
fi
mo_langs=""
install_system_locale_mos() { # <source locale-dir>
    for mo in "$1"/*/LC_MESSAGES/*.mo; do
        [ -f "$mo" ] || continue
        lang="$(basename "$(dirname "$(dirname "$mo")")")"
        dom="$(basename "$mo" .mo)"
        install -m 0644 "$mo" \
            "$(dst "$PREFIX/share/locale/$lang/LC_MESSAGES")/$dom.mo"
        mo_langs="$mo_langs $lang/$dom"
    done
}
# app domain (io.kleinia.SchedMgr) and daemon domain (kleinia-schedmgrd)
# both install into the system locale tree; the extension domain
# (kleinia-schedmgr) ships its .mo inside the extension directory
# (staged with the extension below)
install_system_locale_mos "$app_src/locale"
install_system_locale_mos "$ROOT/daemon/locale"
[ -n "$mo_langs" ] || die "no .mo staged from app/locale or daemon/locale; expected <lang>/LC_MESSAGES/<domain>.mo from app/locale/gen-translations.py"
for req in "$PREFIX/share/locale/zh_CN/LC_MESSAGES/io.kleinia.SchedMgr.mo" \
           "$PREFIX/share/locale/zh_CN/LC_MESSAGES/kleinia-schedmgrd.mo"; do
    [ -f "$DESTDIR/$req" ] || die "missing required translation $req — app/locale/gen-translations.py did not produce it"
done

# --- 4. GNOME Shell extension ---------------------------------------------
if [ ! -d "$ext_src" ]; then
    die "extension/schedmgr@kleinia.io missing — the package ships the GNOME Shell extension"
fi
# make sure schemas are compiled before staging
if [ ! -f "$ext_src/schemas/gschemas.compiled" ]; then
    glib-compile-schemas "$ext_src/schemas" \
        || die "glib-compile-schemas failed for $ext_src/schemas"
fi
[ -d "$ext_src/locale/zh_CN/LC_MESSAGES" ] \
    || die "extension locale missing: $ext_src/locale/zh_CN/LC_MESSAGES (extension gettext domain kleinia-schedmgr is not built)"
[ -f "$ext_src/locale/zh_CN/LC_MESSAGES/kleinia-schedmgr.mo" ] \
    || die "missing $ext_src/locale/zh_CN/LC_MESSAGES/kleinia-schedmgr.mo — app/locale/gen-translations.py did not produce it"
ext_dst="$(dst "$PREFIX/share/gnome-shell/extensions")/schedmgr@kleinia.io"
if [ -e "$ext_dst" ]; then
    die "$PREFIX/share/gnome-shell/extensions/schedmgr@kleinia.io already exists in DESTDIR; stage trees must be fresh"
fi
mkdir -p "$ext_dst"
cp -a "$ext_src/." "$ext_dst/"
# only the compiled catalog ships: the .po/.pot sources stay out of the
# package, same as the app and daemon domains
rm -f "$ext_dst"/locale/*.po "$ext_dst"/locale/*.pot
# package files must be mode 0644 regardless of the mode they carry in the
# working tree (the extension ships no executables)
find "$ext_dst" -type f -exec chmod 0644 {} +

# --- 5. SchedMgr app (Python/PyGObject) --------------------------------------
if [ ! -d "$app_src" ]; then
    die "app/ missing — the package ships the SchedMgr GUI app"
fi
app_dst="$(dst "$PREFIX/share/kleinia-schedmgr")"
mkdir -p "$app_dst"
[ -f "$app_src/main.py" ] || die "app/main.py not found"
# every app module ships; the mock daemon, the UI test harness and the
# snapshot exporter stay dev-only tools
for f in "$app_src"/*.py; do
    b="$(basename "$f")"
    [ "$b" = "mock-schedmgrd.py" ] && continue
    [ "$b" = "uitest.py" ] && continue
    [ "$b" = "uisnap.py" ] && continue
    install -m 0644 "$f" "$app_dst/$b"
done
# the interface is split into packages; each ships its modules only
for pkg in pages kleinia_ui widgets; do
    [ -d "$app_src/$pkg" ] || die "app/$pkg missing — the SchedMgr GUI is split into packages"
    install -d "$app_dst/$pkg"
    for f in "$app_src/$pkg"/*.py; do
        install -m 0644 "$f" "$app_dst/$pkg/$(basename "$f")"
    done
done
if [ -f "$app_src/kleinia-schedmgr" ]; then
    install -m 0755 "$app_src/kleinia-schedmgr" "$(dst "$PREFIX/bin")/kleinia-schedmgr"
else
    die "app/kleinia-schedmgr launcher not found; the package ships the repository's launcher"
fi
# desktop entry (prefer final file, else build from .in)
apps_dst="$(dst "$PREFIX/share/applications")"
if [ -f "$app_src/io.kleinia.SchedMgr.desktop" ]; then
    install -m 0644 "$app_src/io.kleinia.SchedMgr.desktop" "$apps_dst/io.kleinia.SchedMgr.desktop"
elif [ -f "$app_src/io.kleinia.SchedMgr.desktop.in" ]; then
    sed -e "s|@prefix@|$PREFIX|g" "$app_src/io.kleinia.SchedMgr.desktop.in" \
        > "$apps_dst/io.kleinia.SchedMgr.desktop"
    chmod 0644 "$apps_dst/io.kleinia.SchedMgr.desktop"
else
    die "app has neither io.kleinia.SchedMgr.desktop nor io.kleinia.SchedMgr.desktop.in; the package ships a desktop entry"
fi
# icons: original artwork, unconditionally (a missing icon file is a
# packaging error, not an optional extra)
for icon in io.kleinia.SchedMgr-symbolic.svg icons/io.kleinia.SchedMgr.svg; do
    [ -f "$app_src/$icon" ] || die "app icon missing: app/$icon"
done
install -m 0644 "$app_src/io.kleinia.SchedMgr-symbolic.svg" \
    "$(dst "$PREFIX/share/icons/hicolor/scalable/apps")/io.kleinia.SchedMgr-symbolic.svg"
install -m 0644 "$app_src/icons/io.kleinia.SchedMgr.svg" \
    "$(dst "$PREFIX/share/icons/hicolor/scalable/apps")/io.kleinia.SchedMgr.svg"


echo "install-destdir: staged under $DESTDIR (prefix $PREFIX); locales:$mo_langs"
