# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
#
# Unified build interface: just build / test / package.
# All build artifacts land in ./build-out/ (gitignored).

default: build

# Package version: the host-side git version (tag, or short sha until the
# first tag exists). A same-named environment variable overrides it — the OCI
# image builds below hand the version in this way, because the image build
# context excludes .git and git describe cannot run inside the container
version := env_var_or_default("version", `git describe --tags --always 2>/dev/null || echo 0.1.0`)

# Build the daemon and CLI into ./build-out/
build:
	make -C daemon all
	mkdir -p build-out
	cp daemon/schedmgrd daemon/schedmgr build-out/

# Full test matrix, every entry fails hard when its prerequisites are
# missing (no silent skips):
#   daemon check          g_test unit tests
#   tests/e2e-sim.sh      sim-backend e2e (CLI + gdbus monitor + gjs
#                         cross-client) on a private session bus
#   tests/daemon-contract.py   polkit authorization contract against a fake
#                         polkit authority (needs PyGObject)
#   tests/system-idle.sh  system-backend state.ini discipline on a synthetic
#                         sysfs root (needs gcc)
#   extension/test/run.sh extension gjs tests (needs gjs + a private bus;
#                         indicator-test additionally needs the Mutter
#                         typelib — run.sh discovers it in the standard
#                         mutter library dirs and fails hard when absent)
#   tests/client-sim.py   schedmgr-client contract against the sim daemon
#                         (needs the just-built daemon)
#   gen-translations.py --check   translation completeness for all domains
#   tests/ui-lint.py      static scan of the GUI sources for colour, font
#                         size, spacing and deprecated-widget violations
#   app/uitest.py x2      GUI regression in C and zh_CN locales (needs GTK4,
#                         libadwaita and Xvfb; .mo files are not in git, so
#                         they are regenerated before the check)
test: build
	make -C daemon check
	tests/e2e-sim.sh
	python3 tests/daemon-contract.py
	bash tests/system-idle.sh
	bash extension/test/run.sh
	python3 tests/client-sim.py
	cd app && python3 locale/gen-translations.py
	cd app && python3 locale/gen-translations.py --check
	python3 tests/ui-lint.py
	cd app && GDK_BACKEND=x11 LANG=C.UTF-8 xvfb-run -a -s "-screen 0 1920x1080x24 -dpi 96" python3 -I uitest.py
	cd app && GDK_BACKEND=x11 LANG=zh_CN.UTF-8 xvfb-run -a -s "-screen 0 1920x1080x24 -dpi 96" python3 -I uitest.py

# Export window screenshots plus widget geometry for review and diffing:
# build-out/snapshots/zh_CN/<theme>/<page>.<state>.{png,json} for every page
# and state in light + dark, and the same in C light under snapshots/C/.
# The mode states (auto / manual / off) are repeated at 1920×1080 for both
# locales, because that is the desktop size the mode line has to fit.
# Needs GTK4, libadwaita and Xvfb; resource pages absent from the tree are
# recorded as skipped.
snapshots: build
	rm -rf build-out/snapshots
	cd app && GDK_BACKEND=x11 LANG=zh_CN.UTF-8 xvfb-run -a -s "-screen 0 1920x1080x24 -dpi 96" python3 -I uisnap.py --all --theme both --out ../build-out/snapshots/zh_CN
	cd app && GDK_BACKEND=x11 LANG=C.UTF-8 xvfb-run -a -s "-screen 0 1920x1080x24 -dpi 96" python3 -I uisnap.py --all --out ../build-out/snapshots/C
	cd app && GDK_BACKEND=x11 LANG=C.UTF-8 xvfb-run -a -s "-screen 0 1920x1080x24 -dpi 96" python3 -I uisnap.py --width 640 --height 480 --all --out ../build-out/snapshots/C/640x480
	cd app && GDK_BACKEND=x11 LANG=zh_CN.UTF-8 xvfb-run -a -s "-screen 0 2200x1400x24 -dpi 96" python3 -I uisnap.py --width 1920 --height 1080 --states overview.default,cpu.default,cache.default,io.default,cpu.auto,cpu.manual,cpu.off,cache.auto,cache.manual,cache.off,io.auto,io.manual,io.off --out ../build-out/snapshots/zh_CN/1920x1080
	cd app && GDK_BACKEND=x11 LANG=C.UTF-8 xvfb-run -a -s "-screen 0 2200x1400x24 -dpi 96" python3 -I uisnap.py --width 1920 --height 1080 --states cpu.auto,cpu.manual,cpu.off,cache.auto,cache.manual,cache.off,io.auto,io.manual,io.off --out ../build-out/snapshots/C/1920x1080

# Package the daemon + GNOME app + shell extension into an RPM.
# packaging/install-destdir.sh stages the full tree under ./build-out/stage/
# (fresh each run) which dist/nfpm.yaml packs; schemas and .mo are regenerated
# up front so stale local artifacts never leak into the package
# (version is rendered from git into a transient root-level config)
package: build
	rm -rf build-out/stage
	glib-compile-schemas extension/schedmgr@kleinia.io/schemas
	cd app && python3 locale/gen-translations.py
	DESTDIR="$PWD/build-out/stage" PREFIX=/usr SYSCONFDIR=/etc ./packaging/install-destdir.sh
	sed "s/{{"{{PKG_VERSION}}"}}/{{version}}/" dist/nfpm.yaml > .nfpm.rendered.yaml
	nfpm pkg -f .nfpm.rendered.yaml -p rpm -t build-out/
	rm -f .nfpm.rendered.yaml

# Build the OCI image (embeds the RPM via dist/Containerfile) into the local
# store; the passed version makes the in-image RPM match this image tag
image:
	podman build -f dist/Containerfile --build-arg version={{version}} -t localhost/kleinia/kleinia-schedmgr:{{version}} .

# Build the RPM-carrier OCI image (FROM scratch carrying /rpms/*.rpm) consumed
# by the kleinia assembly repo — same rpm-in-oci contract as kleinia-installer;
# the passed version makes the carried RPM identical in version to the
# host-side build-out packages of this commit
artifact:
	podman build -f dist/Containerfile --target artifacts --build-arg version={{version}} -t localhost/kleinia/kleinia-schedmgr:rpm .

# Publish the artifact image ($KLN_REGISTRY contract, default ghcr.io/<owner>)
push:
	bash scripts/push.sh

clean:
	make -C daemon clean
	rm -rf build-out
