// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// focus.js — 焦点与窗口可见性信号发布（io.kleinia.Focus1）
//
// 在 session 总线上持有 io.kleinia.Desktop，向 /io/kleinia/Desktop 广播两个
// 边沿触发的信号（纯信号接口，没有方法与属性）：
//   FocusChanged(s app_id, u pid, s title, b fullscreen)  焦点窗口变化
//   WindowsChanged(a(ub) windows)                        已显示窗口的整体替换列表
// 手写的接口 XML 与发布逻辑都只依赖 gi://，窗口全部经“窗口源”抽象取得，
// 因此可同时被 GNOME Shell 扩展（extension.js）和独立 gjs 测试
// （test/focus-test.js）导入。窗口标题只用于匹配，这里不做脱敏。

import Gio from 'gi://Gio';
import GLib from 'gi://GLib';

export const FOCUS_BUS_NAME = 'io.kleinia.Desktop';
export const FOCUS_OBJECT_PATH = '/io/kleinia/Desktop';

const FOCUS_INTERFACE = 'io.kleinia.Focus1';

/** 对象 /io/kleinia/Desktop — io.kleinia.Focus1 */
export const FOCUS_XML = `
<node>
  <interface name="io.kleinia.Focus1">
    <signal name="FocusChanged">
      <arg type="s" name="app_id"/>
      <arg type="u" name="pid"/>
      <arg type="s" name="title"/>
      <arg type="b" name="fullscreen"/>
    </signal>
    <signal name="WindowsChanged">
      <arg type="a(ub)" name="windows"/>
    </signal>
  </interface>
</node>`;

const COALESCE_MS = 50; // 连续变化只发最终状态：一次性定时器的合并窗口（非轮询）
const NO_FOCUS = ['', 0, '', false]; // 没有焦点窗口时的 FocusChanged 载荷

/** 异步回调与定时器里统一吞错，只记日志，绝不抛回 shell 主循环 */
function warn(context, error) {
    console.warn(`schedmgr: ${context}: ${error?.message ?? error}`);
}

/** pid 归一化：未知（0、负数、缺失）一律为 0 */
function normalizedPid(pid) {
    return pid > 0 ? pid : 0;
}

/**
 * 焦点窗口 → FocusChanged 载荷 [app_id, pid, title, fullscreen]。
 * app_id 依次取 GTK 应用 id、WM class，都没有时为空串；pid 未知时为 0，
 * title 没有时为空串。
 */
function focusPayload(window) {
    const appId = window.get_gtk_application_id() || window.get_wm_class() || '';
    return [appId, normalizedPid(window.get_pid()), window.get_title() || '',
        window.fullscreen === true];
}

/**
 * 窗口数组 → WindowsChanged 载荷 [[pid, fullscreen], ...]，同应用的多个窗口各占一项。
 * 窗口源给出的顺序取决于最近使用情况（切一次焦点就会变），这里按内容排序，
 * 使载荷以及“与上次是否相同”的比较只取决于窗口集合本身。
 */
function windowsPayload(windows) {
    return windows
        .map(window => [normalizedPid(window.get_pid()), window.fullscreen === true])
        .sort((a, b) => a[0] - b[0] || Number(b[1]) - Number(a[1]));
}

/**
 * FocusPublisher — 占名、导出对象并发布焦点状态。
 *
 * 窗口源（source）契约：
 *   focus_window            当前焦点窗口；没有焦点窗口（例如只剩桌面）时为 null
 *   list_windows()          已显示的普通窗口数组，没有时为空数组；
 *                           返回 null 表示窗口源不支持窗口列表
 *   on_focus_changed(cb)    登记“焦点可能变了”回调 cb()，返回连接 id
 *   on_windows_changed(cb)  登记“可见窗口集合可能变了”回调 cb()，返回连接 id
 *   disconnect(id)          注销上面两个方法返回的连接 id
 * 回调不带参数：发布器在合并定时器到期时才回读窗口源，因此不会持有事件发生
 * 那一刻的窗口对象。窗口对象需提供 get_gtk_application_id()、get_wm_class()、
 * get_pid()、get_title() 与 fullscreen 属性。
 *
 * 两个信号都是边沿触发：内容与上次发出的相同就不发。拿到总线名之后先把当前
 * 状态各发一次（没有焦点窗口时为 FocusChanged("", 0, "", false)），之后只在
 * 变化时发。list_windows() 返回 null 的窗口源永不触发 WindowsChanged。
 */
export class FocusPublisher {
    /**
     * @param {Gio.DBusConnection} connection session 总线连接。占名走
     *   Gio.bus_own_name(SESSION)，内部用的是 GLib 共享的 session 连接，所以
     *   这里必须传入 Gio.bus_get_sync(Gio.BusType.SESSION, null) 得到的同一条：
     *   信号只有从持有总线名的那条连接发出，按总线名订阅的一方才收得到
     * @param {object} source 窗口源
     */
    constructor(connection, source) {
        this._connection = connection;
        this._source = source;
        this._nameOwnerId = 0;
        this._registrationId = 0;
        this._sourceIds = [];
        this._timerId = 0;
        this._ownsName = false;
        this._lastFocus = null;   // 上次发出的 FocusChanged 载荷（JSON），null = 未发过
        this._lastWindows = null; // 上次发出的 WindowsChanged 载荷（JSON）
    }

    /** 占名、导出对象、接上窗口源；任一步失败都整体收摊并返回 false */
    start() {
        try {
            // register_object 要的是 Gio.DBusInterfaceInfo；纯信号接口没有方法与
            // 属性，三个回调一律传 null（必须是 null，undefined 不被接受）
            this._registrationId = this._connection.register_object(
                FOCUS_OBJECT_PATH,
                Gio.DBusNodeInfo.new_for_xml(FOCUS_XML)
                    .lookup_interface(FOCUS_INTERFACE),
                null, null, null);
            this._nameOwnerId = Gio.bus_own_name(
                Gio.BusType.SESSION, FOCUS_BUS_NAME, Gio.BusNameOwnerFlags.NONE,
                () => {}, () => this._onNameAcquired(), () => this._onNameLost());
            // 逐条“登记即入表”：第二步抛错时，第一步登记的连接仍能被 stop() 注销
            this._sourceIds.push(
                this._source.on_focus_changed(() => this._schedule()));
            this._sourceIds.push(
                this._source.on_windows_changed(() => this._schedule()));
        } catch (e) {
            warn('focus publisher start', e);
            this.stop();
        }
        return this._nameOwnerId !== 0;
    }

    /** 成对注销定时器、窗口源连接、对象注册与总线名；可重复调用 */
    stop() {
        this._ownsName = false;
        if (this._timerId) {
            GLib.Source.remove(this._timerId);
            this._timerId = 0;
        }
        for (const id of this._sourceIds) {
            try {
                this._source.disconnect(id);
            } catch (e) {
                warn('focus window source disconnect', e);
            }
        }
        this._sourceIds = [];
        if (this._registrationId) {
            try {
                this._connection.unregister_object(this._registrationId);
            } catch (e) {
                warn('focus object unregister', e);
            }
            this._registrationId = 0;
        }
        if (this._nameOwnerId) {
            Gio.bus_unown_name(this._nameOwnerId);
            this._nameOwnerId = 0;
        }
        this._lastFocus = null;
        this._lastWindows = null;
    }

    _onNameAcquired() {
        this._ownsName = true;
        this._schedule();
    }

    _onNameLost() {
        // 名字拿不到（已被其它进程持有）、被抢占或连接断开都会走到这里：
        // 无论哪种原因都没有资格再发信号，整体收摊。不自动重试，重新发布
        // 需要用户重新启用扩展（enable 会重走一遍占名流程）
        warn('focus publisher bus name', new Error(
            `${FOCUS_BUS_NAME} could not be owned (already owned, preempted or ` +
            'connection lost); focus signals stopped until the extension is re-enabled'));
        this.stop();
    }

    /** 安排一次合并发布；合并窗口内已有定时器在等就不重复安排 */
    _schedule() {
        if (this._timerId || !this._ownsName)
            return;
        this._timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, COALESCE_MS,
            () => this._flush());
    }

    /** 定时器到期：回读窗口源的当前状态，变了才发；发完定时器即移除 */
    _flush() {
        this._timerId = 0;
        try {
            this._publishFocus();
            this._publishWindows();
        } catch (e) {
            warn('focus publisher flush', e);
        }
        return GLib.SOURCE_REMOVE;
    }

    _publishFocus() {
        const window = this._source.focus_window;
        const payload = window ? focusPayload(window) : NO_FOCUS;
        const key = JSON.stringify(payload);
        if (key === this._lastFocus)
            return;
        this._emit('FocusChanged', new GLib.Variant('(susb)', payload));
        this._lastFocus = key;
    }

    _publishWindows() {
        const windows = this._source.list_windows();
        if (windows === null)
            return; // 窗口源不支持窗口列表：降级为只发焦点
        const rows = windowsPayload(windows);
        const key = JSON.stringify(rows);
        if (key === this._lastWindows)
            return;
        this._emit('WindowsChanged', new GLib.Variant('(a(ub))', [rows]));
        this._lastWindows = key;
    }

    _emit(signal, params) {
        this._connection.emit_signal(null, FOCUS_OBJECT_PATH, FOCUS_INTERFACE,
            signal, params);
    }
}
