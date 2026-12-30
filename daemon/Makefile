# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 The Kleinia Authors
#
# schedmgrd / schedmgr — kleinia policy manager daemon (GLib/GDBus only).
#
# Targets:
#   all    build schedmgrd and schedmgr
#   check  build and run the g_test unit tests (test-core); test-core links
#          the D-Bus layer, the sim backend and the scene decision module as
#          well, because the automatic mode, its Mode announcements and the
#          pure decision helpers live there
#   clean  remove build artifacts
#
# json-c parses the system state wident publishes; the CLI does not need it,
# so only the daemon and the unit tests link it.

CC        ?= gcc
PKGCONFIG ?= pkg-config
CFLAGS    ?= -O2 -g -Wall -Wextra
CFLAGS    += -std=gnu11 $(shell $(PKGCONFIG) --cflags gio-2.0 glib-2.0)
LDLIBS    := $(shell $(PKGCONFIG) --libs gio-2.0 glib-2.0)
JSON_CFLAGS := $(shell $(PKGCONFIG) --cflags json-c)
JSON_LIBS   := $(shell $(PKGCONFIG) --libs json-c)

DAEMON_SRC = schedmgrd.c schedmgr-core.c dbus-server.c backend-sim.c backend-system.c scene-auto.c
HEADERS    = schedmgr-core.h scene-auto.h

all: schedmgrd schedmgr

schedmgrd: $(DAEMON_SRC) $(HEADERS)
	$(CC) $(CFLAGS) $(JSON_CFLAGS) -o $@ $(DAEMON_SRC) $(LDLIBS) $(JSON_LIBS)

schedmgr: schedmgr.c schedmgr-core.c $(HEADERS)
	$(CC) $(CFLAGS) -o $@ schedmgr.c schedmgr-core.c $(LDLIBS)

test-core: test-core.c schedmgr-core.c dbus-server.c backend-sim.c scene-auto.c $(HEADERS)
	$(CC) $(CFLAGS) $(JSON_CFLAGS) -o $@ test-core.c schedmgr-core.c dbus-server.c backend-sim.c scene-auto.c $(LDLIBS) $(JSON_LIBS)

check: test-core
	./test-core

clean:
	rm -f schedmgrd schedmgr test-core

.PHONY: all check clean
