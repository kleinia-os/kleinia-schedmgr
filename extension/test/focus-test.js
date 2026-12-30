#!/usr/bin/env gjs -m
// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// focus-test.js — io.kleinia.Focus1 焦点与窗口可见性信号发布测试
//
// 在私有 session 总线里跑（同目录 run.sh 负责建总线）：
//   gjs -m focus-test.js
//
// 用假窗口源驱动扩展同源的 FocusPublisher（../schedmgr@kleinia.io/focus.js），
// 按总线名订阅并接收 FocusChanged / WindowsChanged，断言线上签名、载荷与边沿
// 触发行为（含 50 ms 合并、wident 出现后的重发、stop() 成对注销、总线名冲突）。
// 全绿 exit 0，任一失败 exit 1，看门狗超时 exit 2。

import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import System from 'system';

import {
    FOCUS_BUS_NAME, FOCUS_OBJECT_PATH, FocusPublisher, WIDENT_BUS_NAME,
} from '../schedmgr@kleinia.io/focus.js';

const SETTLE_MS = 100; // 比 50 ms 合并窗口长：等到此刻合并定时器必然已经发完
const DBUS = 'org.freedesktop.DBus';
const DBUS_PATH = '/org/freedesktop/DBus';
const FOCUS_INTERFACE = 'io.kleinia.Focus1';

let failures = 0;
let passes = 0;

const focusEvents = [];   // 每项：FocusChanged 的 [app_id, pid, title, fullscreen]
const windowsEvents = []; // 每项：WindowsChanged 的 [[pid, fullscreen], ...]
const probes = [];        // until() 挂上的一次性谓词
const wireTypes = new Set(); // 收到的每个信号的“名字 线上类型字符串”

function check(cond, label, extra = '') {
    if (cond) {
        passes++;
        console.log(`PASS ${label}`);
    } else {
        failures++;
        console.log(`FAIL ${label}${extra ? `  [${extra}]` : ''}`);
    }
}

function errText(err) {
    return String(err?.message ?? err);
}

const last = events => events[events.length - 1];
const same = (actual, expected) => JSON.stringify(actual) === JSON.stringify(expected);
const shown = JSON.stringify;

function sleep(ms) {
    return new Promise(resolve => GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => {
        resolve();
        return GLib.SOURCE_REMOVE;
    }));
}

/** 等谓词成立（由信号回调驱动，不轮询）；超时则 reject */
function until(predicate, what, timeoutMs = 5000) {
    return new Promise((resolve, reject) => {
        const probe = () => {
            if (!predicate())
                return;
            drop();
            resolve();
        };
        const timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
            drop();
            reject(new Error(`timeout waiting for ${what}`));
            return GLib.SOURCE_REMOVE;
        });
        function drop() {
            const at = probes.indexOf(probe);
            if (at >= 0)
                probes.splice(at, 1);
            GLib.Source.remove(timerId);
        }
        probes.push(probe);
        probe();
    });
}

/** 假窗口：只带 FocusPublisher 与窗口源会读的成员 */
class FakeWindow {
    constructor({gtkAppId = null, wmClass = null, pid = 0, title = null,
                 fullscreen = false, workspace = 0} = {}) {
        this.gtkAppId = gtkAppId;
        this.wmClass = wmClass;
        this.pid = pid;
        this.title = title;
        this.fullscreen = fullscreen;
        this.workspace = workspace;
        this.minimized = false;
    }

    get_gtk_application_id() {
        return this.gtkAppId;
    }

    get_wm_class() {
        return this.wmClass;
    }

    get_pid() {
        return this.pid;
    }

    get_title() {
        return this.title;
    }

    showing_on_its_workspace() {
        return true;
    }

    located_on_workspace(workspace) {
        return this.workspace === workspace;
    }
}

/**
 * 假窗口源：与 extension.js 里 ShellWindowSource 同一契约。
 * windows 按最近使用排序（模仿 get_tab_list），list_windows() 的过滤条件与
 * ShellWindowSource.list_windows() 相同。focus、add、remove、minimize、
 * setFullscreen、switchWorkspace、fireFocus、fireWindows 是测试驱动方法。
 */
class FakeWindowSource {
    constructor() {
        this.windows = [];
        this.focus_window = null;
        this.activeWorkspace = 0;
        this.windowsSupported = true;
        this._listeners = new Map(); // 连接 id → {kind, callback}
        this._nextId = 1;
    }

    get listenerCount() {
        return this._listeners.size;
    }

    list_windows() {
        if (!this.windowsSupported)
            return null;
        return this.windows.filter(window =>
            window.showing_on_its_workspace() && !window.minimized &&
            window.located_on_workspace(this.activeWorkspace));
    }

    on_focus_changed(callback) {
        return this._add('focus', callback);
    }

    on_windows_changed(callback) {
        return this._add('windows', callback);
    }

    disconnect(id) {
        this._listeners.delete(id);
    }

    _add(kind, callback) {
        const id = this._nextId++;
        this._listeners.set(id, {kind, callback});
        return id;
    }

    fireFocus() {
        this._fire('focus');
    }

    fireWindows() {
        this._fire('windows');
    }

    _fire(kind) {
        for (const {kind: want, callback} of this._listeners.values())
            if (want === kind)
                callback();
    }

    /** 焦点挪到 window（null = 没有焦点窗口）；列表顺序随之变成最近使用优先 */
    focus(window) {
        this.focus_window = window;
        if (window)
            this.windows = [window, ...this.windows.filter(w => w !== window)];
        this.fireFocus();
    }

    /** 新窗口出现（对应 window-created） */
    add(window) {
        this.windows.push(window);
        this.fireWindows();
    }

    /** 窗口关闭（对应 unmanaged） */
    remove(window) {
        this.windows = this.windows.filter(w => w !== window);
        this.fireWindows();
    }

    minimize(window, minimized = true) {
        window.minimized = minimized;
        this.fireWindows();
    }

    /** 全屏标志变化：窗口上的 notify::fullscreen 同时影响焦点与窗口列表 */
    setFullscreen(window, fullscreen) {
        window.fullscreen = fullscreen;
        this.fireFocus();
        this.fireWindows();
    }

    switchWorkspace(index) {
        this.activeWorkspace = index;
        this.fireWindows();
    }
}

/** 总线名当前的所有者；没有所有者（GetNameOwner 报错）时为空串 */
function nameOwner(conn) {
    try {
        const [owner] = conn.call_sync(DBUS, DBUS_PATH, DBUS, 'GetNameOwner',
            new GLib.Variant('(s)', [FOCUS_BUS_NAME]), null,
            Gio.DBusCallFlags.NONE, 5000, null).deepUnpack();
        return owner;
    } catch (e) {
        return '';
    }
}

/** 先订阅 NameOwnerChanged 再做会让出总线名的操作，等总线名被释放 */
function waitNameReleased(conn, name = FOCUS_BUS_NAME, timeoutMs = 5000) {
    return new Promise((resolve, reject) => {
        const subId = conn.signal_subscribe(DBUS, DBUS, 'NameOwnerChanged',
            DBUS_PATH, name, Gio.DBusSignalFlags.NONE,
            (_c, _sender, _path, _iface, _signal, params) => {
                if (params.deepUnpack()[2] === '')
                    finish(true);
            });
        const timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
            finish(false);
            return GLib.SOURCE_REMOVE;
        });
        function finish(released) {
            conn.signal_unsubscribe(subId);
            GLib.Source.remove(timerId);
            if (released)
                resolve();
            else
                reject(new Error(`timeout: ${name} not released`));
        }
    });
}

/** 在给定连接上占住总线名，拿到名之后 resolve 出 owner id（用来扮演别的进程） */
function ownName(connection, name = FOCUS_BUS_NAME, timeoutMs = 5000) {
    return new Promise((resolve, reject) => {
        const timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
            reject(new Error(`timeout: ${name} not acquired`));
            return GLib.SOURCE_REMOVE;
        });
        const ownerId = Gio.bus_own_name_on_connection(connection,
            name, Gio.BusNameOwnerFlags.NONE,
            () => {
                GLib.Source.remove(timerId);
                resolve(ownerId);
            },
            () => {
                GLib.Source.remove(timerId);
                reject(new Error(`${name} lost on the other connection`));
            });
    });
}

/**
 * 发布方连接上的 /io/kleinia/Desktop 是否还导出着 io.kleinia.Focus1。
 * 注销后 Introspect 仍会应答，只是接口列表变空，所以要看接口在不在。
 */
function focusInterfaceExported(conn, destination) {
    try {
        return signalSignatures(conn, destination).hasFocusInterface;
    } catch (e) {
        return false;
    }
}

/** 线上内省出的 {hasFocusInterface, 信号名: [参数类型...]}：取自总线，不取自 FOCUS_XML */
function signalSignatures(conn, destination) {
    const [xml] = conn.call_sync(destination, FOCUS_OBJECT_PATH,
        'org.freedesktop.DBus.Introspectable', 'Introspect', null, null,
        Gio.DBusCallFlags.NONE, 5000, null).deepUnpack();
    const signatures = {hasFocusInterface:
        xml.includes(`<interface name="${FOCUS_INTERFACE}">`)};
    for (const [, name, body] of
         xml.matchAll(/<signal name="([^"]+)">([\s\S]*?)<\/signal>/g))
        signatures[name] = [...body.matchAll(/<arg type="([^"]+)"/g)]
            .map(([, type]) => type);
    return signatures;
}

async function main() {
    check(GLib.getenv('DBUS_SESSION_BUS_ADDRESS') !== null,
        'session bus address present');

    // 占名用的就是 GLib 共享的 session 连接（FocusPublisher 的构造契约）
    const conn = Gio.bus_get_sync(Gio.BusType.SESSION, null);
    const uniqueName = conn.get_unique_name();

    // 订阅方先于发布方就位，才收得到初始状态。按总线名订阅，即消费者一侧的做法；
    // 不用 DBusProxy 是因为代理对尚无所有者的总线名会发起激活请求。
    const subId = conn.signal_subscribe(FOCUS_BUS_NAME, FOCUS_INTERFACE, null,
        FOCUS_OBJECT_PATH, null, Gio.DBusSignalFlags.NONE,
        (_c, _sender, _path, _iface, signal, params) => {
            wireTypes.add(`${signal} ${params.get_type_string()}`);
            if (signal === 'FocusChanged')
                focusEvents.push(params.deepUnpack());
            else if (signal === 'WindowsChanged')
                windowsEvents.push(params.deepUnpack()[0]);
            for (const probe of [...probes])
                probe();
        });

    const editor = new FakeWindow({gtkAppId: 'org.example.Editor', pid: 4242,
        title: 'notes.txt'});
    const terminal = new FakeWindow({wmClass: 'kitty', pid: 777,
        title: 'build — 终端'});
    const other = new FakeWindow({gtkAppId: 'org.example.Other', pid: 99,
        title: 'other workspace', workspace: 1});
    const source = new FakeWindowSource();
    source.windows = [editor, terminal, other];
    source.focus_window = editor;

    // ---- 初始状态 ----------------------------------------------------------
    check(nameOwner(conn) === '', 'bus name has no owner before the publisher starts');
    const publisher = new FocusPublisher(conn, source);
    check(publisher.start(), 'FocusPublisher.start() succeeds');
    await until(() => focusEvents.length >= 1, 'initial FocusChanged');
    await until(() => windowsEvents.length >= 1, 'initial WindowsChanged');
    check(same(focusEvents[0], ['org.example.Editor', 4242, 'notes.txt', false]),
        'initial FocusChanged carries the focused window', shown(focusEvents[0]));
    check(focusEvents[0].length === 4 && typeof focusEvents[0][0] === 'string' &&
          typeof focusEvents[0][1] === 'number' &&
          typeof focusEvents[0][2] === 'string' &&
          typeof focusEvents[0][3] === 'boolean',
        'FocusChanged args arrive as [string, number, string, boolean]',
        focusEvents[0].map(v => typeof v).join(','));
    check(same(windowsEvents[0], [[777, false], [4242, false]]),
        'initial WindowsChanged lists the active workspace, sorted by pid',
        shown(windowsEvents[0]));

    const signatures = signalSignatures(conn, uniqueName);
    check(signatures.hasFocusInterface, 'Introspect advertises io.kleinia.Focus1');
    check(same(signatures.FocusChanged, ['s', 'u', 's', 'b']),
        'Introspect advertises FocusChanged(s app_id, u pid, s title, b fullscreen)',
        shown(signatures.FocusChanged));
    check(same(signatures.WindowsChanged, ['a(ub)']),
        'Introspect advertises WindowsChanged(a(ub))', shown(signatures.WindowsChanged));

    // ---- 切到另一个窗口 ----------------------------------------------------
    source.focus(terminal);
    await until(() => focusEvents.length >= 2, 'FocusChanged #2');
    check(same(last(focusEvents), ['kitty', 777, 'build — 终端', false]),
        'focus switch: app_id falls back to wm_class, non-ASCII title intact',
        shown(last(focusEvents)));
    await sleep(SETTLE_MS);
    check(windowsEvents.length === 1,
        'most-recently-used reordering alone emits no WindowsChanged',
        `got ${windowsEvents.length}`);

    // ---- 全屏属性变化 ------------------------------------------------------
    source.setFullscreen(terminal, true);
    await until(() => focusEvents.length >= 3, 'FocusChanged #3');
    await until(() => windowsEvents.length >= 2, 'WindowsChanged #2');
    check(same(last(focusEvents), ['kitty', 777, 'build — 终端', true]),
        'fullscreen on the focused window re-sends FocusChanged',
        shown(last(focusEvents)));
    check(same(last(windowsEvents), [[777, true], [4242, false]]),
        'fullscreen updates the WindowsChanged row', shown(last(windowsEvents)));

    source.setFullscreen(editor, true);
    await until(() => windowsEvents.length >= 3, 'WindowsChanged #3');
    check(same(last(windowsEvents), [[777, true], [4242, true]]),
        'fullscreen on a background window updates WindowsChanged',
        shown(last(windowsEvents)));
    await sleep(SETTLE_MS);
    check(focusEvents.length === 3,
        'fullscreen on a background window emits no FocusChanged',
        `got ${focusEvents.length}`);

    source.fireFocus();
    source.fireWindows();
    await sleep(SETTLE_MS);
    check(focusEvents.length === 3 && windowsEvents.length === 3,
        'notifications that change nothing emit nothing');

    // ---- 失焦到桌面 --------------------------------------------------------
    source.focus(null);
    await until(() => focusEvents.length >= 4, 'FocusChanged #4');
    check(same(last(focusEvents), ['', 0, '', false]),
        'focus lost to the desktop sends FocusChanged("", 0, "", false)',
        shown(last(focusEvents)));
    source.focus(null);
    await sleep(SETTLE_MS);
    check(focusEvents.length === 4, 'staying unfocused emits nothing',
        `got ${focusEvents.length}`);

    // ---- 窗口列表增减、最小化、跨工作区 ----------------------------------
    const video = new FakeWindow({gtkAppId: 'io.mpv.Mpv', pid: 2020,
        title: 'movie.mkv', fullscreen: true});
    source.add(video);
    await until(() => windowsEvents.length >= 4, 'WindowsChanged #4');
    check(same(last(windowsEvents), [[777, true], [2020, true], [4242, true]]),
        'a new window joins the list', shown(last(windowsEvents)));

    source.minimize(video);
    await until(() => windowsEvents.length >= 5, 'WindowsChanged #5');
    check(same(last(windowsEvents), [[777, true], [4242, true]]),
        'a minimized window leaves the list', shown(last(windowsEvents)));

    source.minimize(video, false);
    await until(() => windowsEvents.length >= 6, 'WindowsChanged #6');
    check(same(last(windowsEvents), [[777, true], [2020, true], [4242, true]]),
        'an unminimized window rejoins the list', shown(last(windowsEvents)));

    source.add(new FakeWindow({gtkAppId: 'org.example.Editor', pid: 4242,
        title: 'second.txt'}));
    await until(() => windowsEvents.length >= 7, 'WindowsChanged #7');
    check(same(last(windowsEvents),
        [[777, true], [2020, true], [4242, true], [4242, false]]),
        'two windows of one app take two rows', shown(last(windowsEvents)));

    source.remove(video);
    await until(() => windowsEvents.length >= 8, 'WindowsChanged #8');
    check(same(last(windowsEvents), [[777, true], [4242, true], [4242, false]]),
        'a closed window leaves the list', shown(last(windowsEvents)));

    editor.workspace = 1;
    source.fireWindows();
    await until(() => windowsEvents.length >= 9, 'WindowsChanged #9');
    check(same(last(windowsEvents), [[777, true], [4242, false]]),
        'a window moved to another workspace leaves the list',
        shown(last(windowsEvents)));

    source.switchWorkspace(1);
    await until(() => windowsEvents.length >= 10, 'WindowsChanged #10');
    check(same(last(windowsEvents), [[99, false], [4242, true]]),
        "switching workspace swaps in that workspace's windows",
        shown(last(windowsEvents)));

    source.switchWorkspace(0);
    await until(() => windowsEvents.length >= 11, 'WindowsChanged #11');
    check(same(last(windowsEvents), [[777, true], [4242, false]]),
        'switching back restores the previous list', shown(last(windowsEvents)));

    // ---- 取不到的标识 ------------------------------------------------------
    source.focus(new FakeWindow({title: 'no id', workspace: 1}));
    await until(() => focusEvents.length >= 5, 'FocusChanged #5');
    check(same(last(focusEvents), ['', 0, 'no id', false]),
        'window without gtk application id or wm class: app_id "" and pid 0',
        shown(last(focusEvents)));

    // ---- 快速连切三次只发一次 ---------------------------------------------
    const before = focusEvents.length;
    source.focus(editor);
    source.focus(terminal);
    source.focus(other);
    await sleep(SETTLE_MS);
    check(focusEvents.length === before + 1,
        'three quick focus switches coalesce into one FocusChanged',
        `got ${focusEvents.length - before}`);
    check(same(last(focusEvents), ['org.example.Other', 99, 'other workspace', false]),
        'the coalesced FocusChanged carries the final state',
        shown(last(focusEvents)));
    await sleep(SETTLE_MS);
    check(focusEvents.length === before + 1,
        'no further FocusChanged follows the coalesced one',
        `got ${focusEvents.length - before}`);
    check(windowsEvents.length === 11,
        'focus switches never emit WindowsChanged', `got ${windowsEvents.length}`);

    // ---- stop() ------------------------------------------------------------
    const released = waitNameReleased(conn);
    publisher.stop();
    await released;
    check(true, 'stop() releases the bus name');
    check(nameOwner(conn) === '', 'bus name has no owner after stop()');
    check(source.listenerCount === 0,
        'stop() disconnects both window source listeners',
        `left ${source.listenerCount}`);
    source.focus(editor);
    source.fireWindows();
    await sleep(SETTLE_MS);
    check(focusEvents.length === before + 1 && windowsEvents.length === 11,
        'no signals arrive after stop()');
    check(!focusInterfaceExported(conn, uniqueName),
        'stop() unregisters the object');
    check(nameOwner(conn) === '',
        'events after stop() do not re-own the bus name');
    publisher.stop();
    check(true, 'stop() may be called twice');

    // ---- 窗口源不支持窗口列表：降级为只发焦点 ----------------------------
    const degraded = new FakeWindowSource();
    degraded.windowsSupported = false;
    degraded.focus_window = editor;
    const only = new FocusPublisher(conn, degraded);
    check(only.start(), 'publisher starts with a window source without window list');
    await until(() => focusEvents.length >= before + 2, 'degraded initial FocusChanged');
    check(same(last(focusEvents), ['org.example.Editor', 4242, 'notes.txt', true]),
        'degraded source still publishes focus', shown(last(focusEvents)));
    degraded.focus(terminal);
    await until(() => focusEvents.length >= before + 3, 'degraded FocusChanged #2');
    await sleep(SETTLE_MS);
    check(windowsEvents.length === 11,
        'degraded source never emits WindowsChanged', `got ${windowsEvents.length}`);

    // ---- 同一条连接上的第二个发布器起不来 --------------------------------
    // 下一步的输出里会多出一行 "An object is already exported" 警告，属于预期
    const dupSource = new FakeWindowSource();
    const dup = new FocusPublisher(conn, dupSource);
    check(!dup.start(), 'a second publisher on the same connection cannot start');
    check(dupSource.listenerCount === 0,
        'the failed second publisher leaves no window source listeners',
        `left ${dupSource.listenerCount}`);

    // ---- 总线名被另一条连接占着：发布器自行收摊 -------------------------
    const releasedOnce = waitNameReleased(conn);
    only.stop();
    await releasedOnce;
    const squatter = Gio.DBusConnection.new_for_address_sync(
        GLib.getenv('DBUS_SESSION_BUS_ADDRESS'),
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
        Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, null, null);
    const squatterOwner = await ownName(squatter);
    // 下一步的输出里会多出一行 "io.kleinia.Desktop could not be owned
    // (already owned, preempted or connection lost); focus signals stopped
    // until the extension is re-enabled" 警告，属于预期（与 focus.js 的
    // 占名失败文案一致）
    const blockedSource = new FakeWindowSource();
    blockedSource.focus_window = editor;
    const blocked = new FocusPublisher(conn, blockedSource);
    check(blocked.start(),
        'publisher starts even while the bus name is owned elsewhere');
    await sleep(SETTLE_MS);
    check(blockedSource.listenerCount === 0,
        'a publisher that cannot get the bus name tears itself down',
        `left ${blockedSource.listenerCount}`);
    blockedSource.focus(terminal);
    await sleep(SETTLE_MS);
    check(focusEvents.length === before + 3 && windowsEvents.length === 11,
        'the publisher without the bus name emits nothing');
    check(nameOwner(conn) === squatter.get_unique_name(),
        'the other connection keeps the bus name');
    check(!focusInterfaceExported(conn, uniqueName),
        'the torn-down publisher unregisters its object');

    // ---- 名字腾出后新的发布器可以占名（对应扩展 disable/enable）--------
    const releasedTwice = waitNameReleased(conn);
    Gio.bus_unown_name(squatterOwner);
    squatter.close_sync(null);
    await releasedTwice;
    const fresh = new FocusPublisher(conn, degraded);
    check(fresh.start(), 'a fresh publisher takes the bus name once it is free');
    await until(() => focusEvents.length >= before + 4, 'restarted FocusChanged');
    check(same(last(focusEvents), ['kitty', 777, 'build — 终端', true]),
        'the restarted publisher publishes the current state again',
        shown(last(focusEvents)));
    const releasedFinally = waitNameReleased(conn);
    fresh.stop();
    await releasedFinally;
    check(nameOwner(conn) === '', 'no bus name is left behind at the end');

    // ---- io.kleinia.Wident 出现时按当前状态重发一次 ----------------------
    // 私有总线被当作系统总线注入：发布器在 session 总线上广播，在注入的连接上
    // 盯 wident。延迟取短值，发布器自己的 50 ms 合并窗口不变。
    const WIDENT_DELAY_MS = 300;
    const systemSide = Gio.DBusConnection.new_for_address_sync(
        GLib.getenv('DBUS_SESSION_BUS_ADDRESS'),
        Gio.DBusConnectionFlags.AUTHENTICATION_CLIENT |
        Gio.DBusConnectionFlags.MESSAGE_BUS_CONNECTION, null, null);
    const resendSource = new FakeWindowSource();
    editor.workspace = 0; // 前面把它挪到了工作区 1，这里要它回到当前工作区的窗口列表里
    resendSource.windows = [editor, terminal];
    resendSource.focus_window = terminal;
    const resendPublisher = new FocusPublisher(conn, resendSource,
        {systemConnection: systemSide, resendDelayMs: WIDENT_DELAY_MS});
    const resendFocusBase = focusEvents.length;
    const resendWindowsBase = windowsEvents.length;
    check(resendPublisher.start(), 'a publisher watching wident starts');
    await until(() => focusEvents.length >= resendFocusBase + 1,
        'initial FocusChanged of the wident-watching publisher');
    await until(() => windowsEvents.length >= resendWindowsBase + 1,
        'initial WindowsChanged of the wident-watching publisher');
    await sleep(SETTLE_MS);

    // 此刻焦点与窗口列表都没有变化：只有越过“内容相同就不发”的重发才会再来信号
    const widentOwner = await ownName(systemSide, WIDENT_BUS_NAME);
    await sleep(Math.floor(WIDENT_DELAY_MS / 3));
    check(focusEvents.length === resendFocusBase + 1 &&
          windowsEvents.length === resendWindowsBase + 1,
        'nothing is resent before the delay elapses',
        `focus ${focusEvents.length - resendFocusBase}, ` +
        `windows ${windowsEvents.length - resendWindowsBase}`);
    await until(() => focusEvents.length >= resendFocusBase + 2,
        'FocusChanged resent when io.kleinia.Wident appears');
    await until(() => windowsEvents.length >= resendWindowsBase + 2,
        'WindowsChanged resent when io.kleinia.Wident appears');
    check(same(last(focusEvents), ['kitty', 777, 'build — 终端', true]),
        'the resent FocusChanged carries the current focus window',
        shown(last(focusEvents)));
    check(same(last(windowsEvents), [[777, true], [4242, true]]),
        'the resent WindowsChanged carries the current window list',
        shown(last(windowsEvents)));
    await sleep(SETTLE_MS * 2);
    check(focusEvents.length === resendFocusBase + 2 &&
          windowsEvents.length === resendWindowsBase + 2,
        'one appearance resends exactly once',
        `focus ${focusEvents.length - resendFocusBase}, ` +
        `windows ${windowsEvents.length - resendWindowsBase}`);

    const widentGone = waitNameReleased(systemSide, WIDENT_BUS_NAME);
    Gio.bus_unown_name(widentOwner);
    await widentGone;
    await sleep(WIDENT_DELAY_MS + SETTLE_MS * 2);
    check(focusEvents.length === resendFocusBase + 2 &&
          windowsEvents.length === resendWindowsBase + 2,
        'the name going away resends nothing',
        `focus ${focusEvents.length - resendFocusBase}, ` +
        `windows ${windowsEvents.length - resendWindowsBase}`);

    // 重发定时器在等的时候禁用：定时器随 stop() 一起移除
    const widentBack = await ownName(systemSide, WIDENT_BUS_NAME);
    const releasedResend = waitNameReleased(conn);
    resendPublisher.stop();
    await releasedResend;
    await sleep(WIDENT_DELAY_MS + SETTLE_MS * 2);
    check(focusEvents.length === resendFocusBase + 2 &&
          windowsEvents.length === resendWindowsBase + 2,
        'stop() drops a pending resend',
        `focus ${focusEvents.length - resendFocusBase}, ` +
        `windows ${windowsEvents.length - resendWindowsBase}`);
    check(resendSource.listenerCount === 0,
        'the stopped publisher leaves no window source listeners',
        `left ${resendSource.listenerCount}`);

    const widentReleasedAgain = waitNameReleased(systemSide, WIDENT_BUS_NAME);
    Gio.bus_unown_name(widentBack);
    await widentReleasedAgain;
    const widentAfterStop = await ownName(systemSide, WIDENT_BUS_NAME);
    await sleep(WIDENT_DELAY_MS + SETTLE_MS * 2);
    check(focusEvents.length === resendFocusBase + 2 &&
          windowsEvents.length === resendWindowsBase + 2,
        'a stopped publisher resends nothing when io.kleinia.Wident appears',
        `focus ${focusEvents.length - resendFocusBase}, ` +
        `windows ${windowsEvents.length - resendWindowsBase}`);
    Gio.bus_unown_name(widentAfterStop);
    systemSide.close_sync(null);

    conn.signal_unsubscribe(subId);
    check(same([...wireTypes].sort(),
        ['FocusChanged (susb)', 'WindowsChanged (a(ub))']),
        'every received signal has the contract wire signature', shown([...wireTypes]));

    console.log(`\nfocus-test: ${passes} passed, ${failures} failed`);
}

const loop = new GLib.MainLoop(null, false);
let exitCode = 1;

// 兜底看门狗：只退出主循环；System.exit 统一在 loop.run() 返回后执行一次
const watchdog = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 120, () => {
    console.error('focus-test: WATCHDOG timeout');
    exitCode = 2;
    loop.quit();
    return GLib.SOURCE_REMOVE;
});

main()
    .then(() => {
        exitCode = failures > 0 ? 1 : 0;
    })
    .catch(e => {
        exitCode = 1;
        console.error(`focus-test: FATAL ${errText(e)}`);
    })
    .finally(() => {
        GLib.Source.remove(watchdog);
        loop.quit();
    });

loop.run();
System.exit(exitCode);
