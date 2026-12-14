// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// extension.js — SchedMgr GNOME Shell 扩展
//
// Quick Settings 面板入口：一个 SystemIndicator（面板象征图标常显）+
// 三个 QuickMenuToggle（CPU Sched / Page Cache / Disk I/O），全部状态由
// io.kleinia.SchedMgr DBus 信号驱动（禁止轮询）。
//
// 另在 session 总线上以 io.kleinia.Desktop / io.kleinia.Focus1 广播焦点与窗口
// 可见性信号（发布逻辑在 focus.js）：窗口源只监听 Mutter 信号，同样禁止轮询。

import GObject from 'gi://GObject';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';

// gettext/ngettext 由 GNOME Shell 的 extension.js 模块按 metadata.json 的
// gettext-domain 绑定（域目录为扩展目录下的 locale/）；域绑定发生在 shell
// 构造 Extension 实例的时机，因此翻译调用只允许出现在运行期代码里
// （方法体内），模块顶层的常量不能提前求值。
import {
    Extension, gettext as _, ngettext as _n,
} from 'resource:///org/gnome/shell/extensions/extension.js';

import {
    BUS_NAME, ROOT_PATH,
    ManagerProxy, PolicyProxy, IoListProxy,
    cpuPath, cachePath, ioPath,
} from './dbus.js';
import {FocusPublisher} from './focus.js';

// daemon 在等待 polkit 授权时可以占用方法调用最长 300 秒：状态变更类调用的
// 客户端超时必须盖过这个上限，否则授权对话还没结束客户端就先报超时了
const APPLY_TIMEOUT_MS = 330000;
// 单个代理 init（属性 GetAll）的守候窗口：无应答的对象只拖住自己对应的域，
// 其余域照常就绪，不被一个挂死的 GetAll 拖满整个默认超时
const PROXY_INIT_TIMEOUT_MS = 5000;
// 授权被拒时 daemon 返回的错误名（其余失败一律是 io.kleinia.Sched1.Failed）
const NOT_AUTHORIZED_ERROR = 'io.kleinia.Sched1.NotAuthorized';
// daemon 对同一对象上并发策略操作的拒绝消息正文
const BUSY_MESSAGE = 'another strategy operation is in progress';

/** CurrentStrategy "" 的展示形式（"" 表示未运行/none） */
function currentLabel(cur) {
    return (!cur || cur === '') ? 'none' : cur;
}

/**
 * 列表里的 "none" 菜单项文案：CPU 域的 none 表示不加载任何 sched_ext 策略、
 * 留在内核默认调度类（EEVDF），因此特化为说明性文案；其它域的 none 就是
 * 字面策略名，直接原样展示。
 */
function strategyItemLabel(name, noneLabel) {
    return name === 'none' ? noneLabel : name;
}

/**
 * gjs 的 *Remote 回调对单出参方法返回 [value] 包装（与独立测试端一致），
 * 这里统一展平为 a(ss) 的 [[name, description], ...] 行数组。
 */
function normalizeStrategies(result) {
    const rows = Array.isArray(result) && Array.isArray(result[0]) &&
        typeof result[0]?.[0] !== 'string'
        ? result[0] : result;
    return rows ?? [];
}

/** 异步 DBus 调用的回调里统一吞错，只记日志，绝不抛回 shell 主循环 */
function warn(context, error) {
    console.warn(`schedmgr: ${context}: ${error?.message ?? error}`);
}

/**
 * 状态变更类方法统一走 330 s 超时；读取类调用继续用代理默认短超时，
 * 走各自的 *Remote 包装。回调统一成 (value, error) 两参。
 */
function policyCall(proxy, method, params, callback) {
    proxy.call(method, params, Gio.DBusCallFlags.NONE, APPLY_TIMEOUT_MS, null,
        (source, result) => {
            let value = null;
            let error = null;
            try {
                value = source.call_finish(result);
            } catch (e) {
                error = e;
            }
            callback(value, error);
        });
}

/**
 * ApplyStrategy 的方法错误 → 用户可读的完整失败原因。授权拒绝与操作在途
 * 是 daemon 明确定义的两类结果，给出各自的说明；其余原样透传 daemon 的
 * 原因（剥掉 GDBus 技术前缀）。
 */
function describeApplyError(error) {
    const raw = String(error?.message ?? error);
    const body = raw.replace(/^GDBus\.Error:[^:]*:\s*/, '');
    if (raw.includes(NOT_AUTHORIZED_ERROR))
        return _('authorization denied: %s').format(body);
    if (body.includes(BUSY_MESSAGE))
        return _('another strategy operation is in progress; wait for it to finish, then try again');
    return body;
}

/** 安全注销：connectSignal 与 connect 两类 id 分别配对注销 */
function disconnectAll(proxy, {dbusIds = [], propIds = []}) {
    for (const id of dbusIds) {
        try {
            proxy.disconnectSignal(id);
        } catch (e) {
            warn('disconnectSignal', e);
        }
    }
    for (const id of propIds) {
        try {
            proxy.disconnect(id);
        } catch (e) {
            warn('disconnect', e);
        }
    }
}

/** 断开一组 [对象, 连接 id]：每个 id 都在它当初连接的那个对象上断开 */
function disconnectPairs(pairs) {
    for (const [object, id] of pairs) {
        try {
            object.disconnect(id);
        } catch (e) {
            warn('disconnect', e);
        }
    }
}

/**
 * SchedMgrService — 总线监听与代理生命周期管理。
 *
 * - 按 GSettings bus-type 用 bus_watch_name 监听 io.kleinia.SchedMgr；
 * - 名称出现时异步创建 5 个固定代理（Manager、Cpu、Cache、Io 的 Sched1
 *   与 Io1）。每个代理的 init 回调与一个守候定时器（5 s）赛跑，先到者
 *   结算该键；全部结算后回调 onReady(bundle)。init 失败或超时的键在
 *   bundle 里缺席，对应域显示 offline；守候超时后才回来的成功 init 会
 *   补进 bundle 并再次触发 onReady（控制器 attach 幂等）；
 * - 名称消失（daemon 退出、名字被抢占、总线不可达）释放代理与 bundle 并
 *   回调 onOffline()，但 name watcher 保持：名称回归时自动重建新一代，
 *   daemon 重启无需任何干预。只有 stop()（扩展禁用）与 restart()（切换
 *   bus-type）才解除监听；
 * - 每一轮名称出现是一个“代”：teardown 使旧代作废，旧代的 init 回调与
 *   守候定时器全部失效，不得触碰新一代的状态；
 * - makeDeviceProxy() 供 Disk I/O 控制器按 Devices 属性增删设备代理。
 */
const PROXY_DEFS = [
    ['manager', ManagerProxy, ROOT_PATH],
    ['cpu', PolicyProxy, cpuPath()],
    ['cache', PolicyProxy, cachePath()],
    ['ioPolicy', PolicyProxy, ioPath()],
    ['ioList', IoListProxy, ioPath()],
];

class SchedMgrService {
    constructor(settings, onReady, onOffline) {
        this._settings = settings;
        this._onReady = onReady;
        this._onOffline = onOffline;

        this._watchId = 0;
        this._connection = null;
        this._generation = null; // 当前代：{bundle, pending, settled, timers}
        this._onlineNotified = false;

        this._busTypeId = settings.connect('changed::bus-type', () => this.restart());
    }

    get connection() {
        return this._connection;
    }

    start() {
        this._watch();
    }

    stop() {
        this._settings.disconnect(this._busTypeId);
        this._teardown(true);
    }

    restart() {
        this._teardown(true);
        this._watch();
    }

    /** 把 bus-type 设置解析成 Gio.BusType（'session' 之外的取值一律按
     *  system 总线处理）；名称监听与类外的总线类型读取都经此进行。 */
    busType() {
        return this._settings.get_string('bus-type') === 'session'
            ? Gio.BusType.SESSION
            : Gio.BusType.SYSTEM;
    }

    _watch() {
        this._watchId = Gio.bus_watch_name(
            this.busType(), BUS_NAME, Gio.BusNameWatcherFlags.NONE,
            this._appeared.bind(this), this._vanished.bind(this));
    }

    /**
     * 释放当前代与全部代理。stopWatching 仅在扩展禁用与切换 bus-type 时为
     * true；名称消失路径保持 watcher，等待名称回归。
     */
    _teardown(stopWatching) {
        if (stopWatching && this._watchId) {
            Gio.bus_unwatch_name(this._watchId);
            this._watchId = 0;
        }
        if (this._generation) {
            for (const timerId of this._generation.timers.splice(0))
                GLib.Source.remove(timerId);
            this._generation = null;
        }
        this._connection = null;
        this._bundle = null;
        if (this._onlineNotified) {
            this._onlineNotified = false;
            this._onOffline();
        }
    }

    _appeared(connection, name, _owner) {
        const gen = {bundle: {}, pending: PROXY_DEFS.length, settled: {}, timers: []};
        this._generation = gen;
        this._connection = connection;
        this._bundle = gen.bundle;
        this._onlineNotified = true;

        for (const [key, ProxyClass, path] of PROXY_DEFS)
            this._initProxy(gen, key, ProxyClass, connection, name, path);
    }

    /**
     * 创建一个代理并结算其 init：init 回调与守候定时器先到者结算，同一键
     * 只计数一次；结算齐后触发一次 onReady。
     */
    _initProxy(gen, key, ProxyClass, connection, name, path) {
        const settle = (proxy, error) => {
            if (this._generation !== gen)
                return; // 旧代的回调：新一代可能正在重建，不得触碰
            if (gen.settled[key]) {
                // 守候定时器已先行结算：晚到的成功 init 补进 bundle 并
                // 重跑 onReady，把缺席的域补挂起来
                if (!error && proxy && gen.bundle[key] !== proxy) {
                    gen.bundle[key] = proxy;
                    this._onReady(gen.bundle);
                }
                return;
            }
            gen.settled[key] = true;
            if (error)
                warn(`proxy init ${path}`, error);
            else
                gen.bundle[key] = proxy;
            if (--gen.pending === 0)
                this._onReady(gen.bundle);
        };

        const timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT,
            PROXY_INIT_TIMEOUT_MS, () => {
                const waiting = gen.timers.indexOf(timerId);
                if (waiting >= 0)
                    gen.timers.splice(waiting, 1);
                if (this._generation === gen && !gen.settled[key]) {
                    gen.settled[key] = true;
                    warn(`proxy init ${path}`,
                        new Error(`no reply within ${PROXY_INIT_TIMEOUT_MS} ms`));
                    if (--gen.pending === 0)
                        this._onReady(gen.bundle);
                }
                return GLib.SOURCE_REMOVE;
            });
        gen.timers.push(timerId);

        try {
            // makeProxyWrapper 的类必须 new（GNOME 51 破坏点），init 全异步
            new ProxyClass(connection, name, path,
                (proxy, error) => settle(proxy, error));
        } catch (e) {
            settle(null, e);
        }
    }

    _vanished(_connection, _name) {
        this._teardown(false);
    }

    /** 为某个设备对象路径创建 Sched1 代理（Disk I/O 控制器用） */
    makeDeviceProxy(path, onInit) {
        if (!this._connection)
            return false;
        try {
            new PolicyProxy(this._connection, BUS_NAME, path,
                (proxy, error) => onInit(proxy, error));
            return true;
        } catch (e) {
            warn(`construct device proxy ${path}`, e);
            return false;
        }
    }
}

/**
 * 探测窗口源用到的 Mutter JS 接口，返回 {focus, windows} 两个“缺失项名称”数组。
 * focus 非空 = 连焦点都发不了，调用方放弃发布；windows 非空 = 窗口列表停用，
 * 降级为只发焦点。
 *
 * 原生类型的方法与 GObject 属性都定义在各自的 prototype 上（notify::属性 随属性
 * 一起由 GObject 提供），GObject 信号经 GType 查询，所以不需要一个活着的窗口
 * 实例就能完成全部探测。
 */
function missingShellInterfaces(display, workspaceManager) {
    const window = Meta.Window.prototype;
    const hasSignal = (type, name) => GObject.signal_lookup(name, type.$gtype) !== 0;
    const checks = {
        focus: [
            ['global.display', display],
            ['global.display.focus_window', 'focus_window' in Meta.Display.prototype],
            ['window.get_gtk_application_id()',
                typeof window.get_gtk_application_id === 'function'],
            ['window.get_wm_class()', typeof window.get_wm_class === 'function'],
            ['window.get_pid()', typeof window.get_pid === 'function'],
            ['window.get_title()', typeof window.get_title === 'function'],
            ['window.fullscreen', 'fullscreen' in window],
        ],
        windows: [
            ['global.display.get_tab_list()',
                typeof Meta.Display.prototype.get_tab_list === 'function'],
            ['Meta.TabList.NORMAL_ALL', Meta.TabList.NORMAL_ALL !== undefined],
            ['global.display window-created',
                hasSignal(Meta.Display, 'window-created')],
            ['global.workspace_manager', workspaceManager],
            ['global.workspace_manager.get_active_workspace()',
                typeof Meta.WorkspaceManager.prototype.get_active_workspace === 'function'],
            ['global.workspace_manager active-workspace-changed',
                hasSignal(Meta.WorkspaceManager, 'active-workspace-changed')],
            ['window.showing_on_its_workspace()',
                typeof window.showing_on_its_workspace === 'function'],
            ['window.minimized', 'minimized' in window],
            ['window.located_on_workspace()',
                typeof window.located_on_workspace === 'function'],
            ['window unmanaged', hasSignal(Meta.Window, 'unmanaged')],
            ['window workspace-changed', hasSignal(Meta.Window, 'workspace-changed')],
        ],
    };
    const missing = list => list.filter(([, ok]) => !ok).map(([name]) => name);
    return {focus: missing(checks.focus), windows: missing(checks.windows)};
}

/**
 * ShellWindowSource — FocusPublisher 的窗口源在 GNOME Shell 里的实现。
 *
 * 把 global.display / global.workspace_manager 的事件收敛成“焦点可能变了”“可见
 * 窗口集合可能变了”两类通知；状态由 FocusPublisher 在合并定时器到期时回读，
 * 本类不在信号回调里缓存窗口。
 *
 * windows=false 是窗口列表停用的降级模式：不维护窗口列表，list_windows()
 * 返回 null；仅跟踪焦点窗口本身，让它的全屏标志仍能进 FocusChanged 载荷。
 */
class ShellWindowSource {
    constructor({windows = true} = {}) {
        this._display = global.display;
        this._workspaceManager = global.workspace_manager;
        this._windows = windows;
        this._nextListenerId = 1;
        this._focusListeners = new Map();   // 连接 id → 回调
        this._windowsListeners = new Map();
        this._shellIds = [];         // global.display / workspace_manager 上的 [对象, 连接 id]
        this._windowIds = new Map(); // Meta.Window → 该窗口上的 [对象, 连接 id] 数组
    }

    get focus_window() {
        return this._display.focus_window;
    }

    /**
     * 当前工作区上已展示且未最小化的普通窗口。
     * showing_on_its_workspace() 回答的是“假如窗口所在的工作区是当前工作区，
     * 它是否可见”，并不包含“在当前工作区上”这一条，而 get_tab_list() 给出的是
     * 所有工作区的窗口，所以还要用 located_on_workspace() 限定到当前工作区
     * （贴在所有工作区上的窗口算在每一个工作区里）。
     */
    list_windows() {
        if (!this._windows)
            return null;
        const active = this._workspaceManager.get_active_workspace();
        return this._display.get_tab_list(Meta.TabList.NORMAL_ALL, null).filter(
            window => window.showing_on_its_workspace() && !window.minimized &&
                window.located_on_workspace(active));
    }

    on_focus_changed(callback) {
        return this._addListener(this._focusListeners, callback);
    }

    on_windows_changed(callback) {
        return this._addListener(this._windowsListeners, callback);
    }

    disconnect(id) {
        if (!this._focusListeners.delete(id))
            this._windowsListeners.delete(id);
    }

    start() {
        this._shellIds = [
            this._connect(this._display, 'notify::focus-window', 'focus change',
                () => this._onFocusChanged()),
        ];
        if (this._windows) {
            // 逐条“连上即入表”：中途任何一步抛错，已连上的仍会被 stop() 回收
            this._shellIds.push(
                this._connect(this._display, 'window-created', 'window created',
                    (_display, window) => {
                        this._track(window);
                        // 新窗口立即进入窗口列表广播，不等下一次焦点切换
                        this._notifyWindows();
                    }));
            this._shellIds.push(
                this._connect(this._workspaceManager, 'active-workspace-changed',
                    'workspace change', () => this._notifyWindows()));
            // 本次 start() 之前就已存在的窗口收不到 window-created，在这里补挂；
            // 焦点窗口不一定在普通窗口列表里，单独再挂一次
            for (const window of
                 this._display.get_tab_list(Meta.TabList.NORMAL_ALL, null))
                this._track(window);
            this._track(this._display.focus_window);
        } else {
            this._track(this._display.focus_window);
        }
    }

    /** 断开全部 Mutter 信号并清空监听者；可重复调用 */
    stop() {
        disconnectPairs(this._shellIds);
        for (const ids of this._windowIds.values())
            disconnectPairs(ids);
        this._shellIds = [];
        this._windowIds.clear();
        this._focusListeners.clear();
        this._windowsListeners.clear();
    }

    /** 连接 Mutter 信号并返回 [对象, 连接 id]；回调抛错只记日志，不传回 shell 主循环 */
    _connect(object, signal, context, handler) {
        const id = object.connect(signal, (...args) => {
            try {
                handler(...args);
            } catch (e) {
                warn(context, e);
            }
        });
        return [object, id];
    }

    _addListener(listeners, callback) {
        const id = this._nextListenerId++;
        listeners.set(id, callback);
        return id;
    }

    _onFocusChanged() {
        // 焦点窗口自己的全屏变化只有它身上的 notify::fullscreen 会报；
        // 降级模式也要挂上，所以这里无条件 track
        this._track(this._display.focus_window);
        this._notifyFocus();
    }

    /** 给窗口挂上窗口级信号；已挂过的窗口不重复挂 */
    _track(window) {
        if (!window || this._windowIds.has(window))
            return;
        const ids = [];
        this._windowIds.set(window, ids);
        // 逐条“连上即入表”：中途任何一步抛错，已连上的仍会在 unmanaged / stop() 里回收
        ids.push(this._connect(window, 'unmanaged', 'window unmanaged',
            () => this._untrack(window)));
        // 全屏标志同时出现在两个载荷里
        ids.push(this._connect(window, 'notify::fullscreen', 'window fullscreen',
            () => {
                this._notifyFocus();
                this._notifyWindows();
            }));
        ids.push(this._connect(window, 'notify::minimized', 'window minimized',
            () => this._notifyWindows()));
        ids.push(this._connect(window, 'workspace-changed', 'window workspace',
            () => this._notifyWindows()));
        // 标题只进 FocusChanged 载荷；发布器按当前焦点窗口回读并去重，
        // 非焦点窗口的标题变化不会产生多余广播
        ids.push(this._connect(window, 'notify::title', 'window title',
            () => this._notifyFocus()));
    }

    _untrack(window) {
        disconnectPairs(this._windowIds.get(window) ?? []);
        this._windowIds.delete(window);
        this._notifyWindows();
    }

    _notifyFocus() {
        for (const callback of this._focusListeners.values())
            callback();
    }

    _notifyWindows() {
        for (const callback of this._windowsListeners.values())
            callback();
    }
}

/** CPU / Page Cache 共用：单域策略列表菜单控制器 */
class DomainController {
    /**
     * @param {QuickSettings.QuickMenuToggle} toggle 所属开关
     * @param {object} opts: {noneLabel, iconName}
     */
    constructor(toggle, {noneLabel, iconName}) {
        this._toggle = toggle;
        this._noneLabel = noneLabel;
        this._iconName = iconName;

        this._proxy = null;
        this._dbusIds = [];
        this._propIds = [];
        this._items = []; // [{name, item}]
        this._failItem = null;
        this._failureText = '';
        this._busy = false;
        this._destroyed = false;
        this._section = new PopupMenu.PopupMenuSection();

        toggle.menu.setHeader(iconName, toggle.title, _('service offline'));
        toggle.menu.addMenuItem(this._section);
        toggle.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        toggle.menu.addSettingsAction(_('Open SchedMgr'),
            'io.kleinia.SchedMgr.desktop');
        this._showOfflineMenu();
    }

    /** 服务就绪：接管代理，做一次属性缓存同步 + 拉策略列表 */
    attach(proxy) {
        this.detach();
        if (!proxy)
            return; // 该域代理 init 失败/超时 → 维持 offline 展示

        this._proxy = proxy;
        this._dbusIds = [
            proxy.connectSignal('StrategyChanged', (p, _owner, args) => {
                const [strategy] = args;
                // 策略失败后 daemon 会补发 StrategyChanged("") 报告卸载，
                // 这类清空不抹掉失败提示；只有非空（确实有策略在跑）才算
                // 恢复，清除失败
                if (strategy)
                    this._clearFailure();
                this._applyState(strategy ?? '');
            }),
            proxy.connectSignal('StrategyFailed', (p, _owner, args) => {
                const [, reason] = args;
                this._showFailure(reason ?? _('strategy failed'));
            }),
        ];
        this._propIds = [
            proxy.connect('g-properties-changed', (p, changed) => {
                const props = changed ? changed.deepUnpack() : {};
                if ('Available' in props || 'StatusMessage' in props)
                    this._refreshStrategies();
                if ('CurrentStrategy' in props)
                    this._syncFromCache();
            }),
        ];
        this._syncFromCache();
        this._refreshStrategies();
    }

    /** 服务离线：清信号，菜单显示单条禁用项 */
    detach() {
        this._busy = false;
        if (this._proxy) {
            disconnectAll(this._proxy,
                {dbusIds: this._dbusIds, propIds: this._propIds});
            this._dbusIds = [];
            this._propIds = [];
            this._proxy = null;
        }
        this._clearFailure();
        this._showOfflineMenu();
    }

    destroy() {
        this._destroyed = true;
        this.detach();
        this._section.destroy();
    }

    _showOfflineMenu() {
        this._items = [];
        this._section.removeAll();
        this._section.addMenuItem(
            new PopupMenu.PopupMenuItem(_('service offline'),
                {reactive: false}));
        this._setSubtitle(_('service offline'));
    }

    /**
     * 属性缓存同步读（同步、无总线调用）：副标题 + 当前项标记。代理只在
     * GetAll 成功后才会被 attach，所以这里读到的 CurrentStrategy 一定是
     * daemon 提供的字符串，不会把缺失的属性缓存误显示成 none。
     */
    _syncFromCache() {
        if (!this._proxy)
            return;
        this._applyState(this._proxy.CurrentStrategy ?? '');
    }

    _applyState(current) {
        if (!this._proxy)
            return;
        // 副标题：失败信息优先，其次 CurrentStrategy（"" → "none"）
        if (!this._failureText)
            this._setSubtitle(currentLabel(current));
        this._updateOrnaments(current);
    }

    _setSubtitle(text) {
        this._toggle.subtitle = text;
        this._toggle.menu.setHeader(this._iconName, this._toggle.title, text);
    }

    /**
     * 展示失败：完整原因同时进菜单（副标题只有一行，会被截断）。提示保持
     * 到下一次成功（非空的 StrategyChanged / 成功的 apply 返回）或用户主动
     * 操作，不设自动回落定时器。
     */
    _showFailure(reason) {
        this._failureText = String(reason ?? _('strategy failed'));
        if (!this._failItem) {
            this._failItem = new PopupMenu.PopupMenuItem(this._failureText,
                {reactive: false});
            this._section.addMenuItem(this._failItem, 0);
        } else {
            this._failItem.label.text = this._failureText;
        }
        this._setSubtitle(`⚠ ${this._failureText}`);
    }

    _clearFailure() {
        if (this._failItem) {
            this._failItem.destroy();
            this._failItem = null;
        }
        this._failureText = '';
    }

    /** 把 busy 状态同步到当前菜单项（apply 在途时整组禁用，返回后恢复） */
    _syncItemSensitivity() {
        for (const {item} of this._items)
            item.setSensitive(!this._busy);
    }

    /** 异步拉取策略列表并重建菜单项（初次加载一次，之后全靠信号） */
    _refreshStrategies() {
        const proxy = this._proxy;
        if (!proxy)
            return;
        // 不可用的域没有可应用策略：不发起读取，直接展示不可用原因
        if (proxy.Available === false) {
            this._rebuildMenu([]);
            return;
        }
        try {
            proxy.ListStrategiesRemote((strategies, error) => {
                if (error) {
                    warn('ListStrategies', error);
                    return;
                }
                if (this._proxy !== proxy)
                    return;
                this._rebuildMenu(normalizeStrategies(strategies));
            });
        } catch (e) {
            warn('ListStrategies call', e);
        }
    }

    _rebuildMenu(strategies) {
        const proxy = this._proxy;
        this._section.removeAll();
        this._failItem = null;
        this._items = [];

        // 失败提示在菜单重建后仍然存活：属性变更（StatusMessage、
        // Available）落在失败提示显示期间时，不得抹掉失败原因行
        if (this._failureText)
            this._showFailure(this._failureText);

        // Available=false：该域当前没有任何可应用策略，只显示一条禁用项
        // 展示不可用原因（StatusMessage）
        if (!proxy || proxy.Available === false) {
            this._section.addMenuItem(new PopupMenu.PopupMenuItem(
                proxy?.StatusMessage || _('not available'), {reactive: false}));
            return;
        }

        for (const entry of strategies) {
            const [name, description] = Array.isArray(entry) ? entry : [entry, ''];
            const item = new PopupMenu.PopupMenuItem(
                strategyItemLabel(name, this._noneLabel));
            item.label.get_accessible?.()?.set_name?.(description || name);
            item.connect('activate', () => this._apply(name));
            this._section.addMenuItem(item);
            this._items.push({name, item});
        }
        this._syncItemSensitivity();
        this._syncFromCache();
    }

    _updateOrnaments(current) {
        const cur = current === '' || current === null ? 'none' : current;
        for (const {name, item} of this._items)
            item.setOrnament(name === cur
                ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
    }

    _apply(name) {
        const proxy = this._proxy;
        if (!proxy || this._busy || this._destroyed)
            return;
        // 用户主动操作：立即收起上一轮失败提示
        this._clearFailure();
        this._syncFromCache();
        this._busy = true;
        this._syncItemSensitivity();
        try {
            // 异步；成功结果一律等 StrategyChanged/属性变更信号，不本地改态
            policyCall(proxy, 'ApplyStrategy', new GLib.Variant('(s)', [name]),
                (_value, error) => {
                    if (this._destroyed || this._proxy !== proxy)
                        return; // 控制器已销毁或代理换代：不得再触碰任何部件
                    // 成功、失败、超时三条路径都先恢复菜单可用
                    this._busy = false;
                    this._syncItemSensitivity();
                    if (error)
                        this._showFailure(describeApplyError(error));
                });
        } catch (e) {
            this._busy = false;
            this._syncItemSensitivity();
            warn('ApplyStrategy call', e);
        }
    }
}

/** 磁盘 I/O：顶部全局状态行 + 每设备 PopupSubMenuMenuItem */
class IoController {
    constructor(toggle) {
        this._toggle = toggle;
        this._service = null;

        this._globalProxy = null;
        this._listProxy = null;
        this._globalDbusIds = [];
        this._globalPropIds = [];
        this._listDbusIds = [];
        this._listPropIds = [];
        this._devices = new Map(); // path → {path, name, proxy, sub, items[], dbusIds[], propIds[], busy, buildSeq}
        this._failItem = null;
        this._failureText = '';
        this._destroyed = false;

        this._statusItem = new PopupMenu.PopupMenuItem(_('service offline'),
            {reactive: false});
        this._section = new PopupMenu.PopupMenuSection();

        toggle.menu.setHeader('drive-harddisk-symbolic', toggle.title,
            _('service offline'));
        toggle.menu.addMenuItem(this._statusItem);
        toggle.menu.addMenuItem(this._section);
        toggle.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        toggle.menu.addSettingsAction(_('Open SchedMgr'),
            'io.kleinia.SchedMgr.desktop');
        this._setSubtitle(_('service offline'));
    }

    /** 服务就绪：接管全局 Io 的 Sched1 与 Io1 两个代理 */
    attach(service, globalProxy, listProxy) {
        this.detach();
        if (!globalProxy || !listProxy)
            return; // 维持 offline 展示

        this._service = service;
        this._globalProxy = globalProxy;
        this._listProxy = listProxy;

        this._globalDbusIds = [
            globalProxy.connectSignal('StrategyChanged', (p, _owner, args) => {
                const [strategy] = args;
                // 策略失败后 daemon 会补发 StrategyChanged("") 报告卸载，
                // 这类清空不抹掉失败提示；只有非空（确实有策略在跑）才算
                // 恢复，清除失败
                if (strategy)
                    this._clearFailure();
                this._updateGlobalStatus();
            }),
            globalProxy.connectSignal('StrategyFailed', (p, _owner, args) => {
                const [, reason] = args;
                this._showFailure(reason ?? _('strategy failed'));
            }),
        ];
        this._globalPropIds = [
            globalProxy.connect('g-properties-changed', (p, changed) => {
                const props = changed ? changed.deepUnpack() : {};
                if ('CurrentStrategy' in props || 'StatusMessage' in props ||
                    'Available' in props)
                    this._updateGlobalStatus();
            }),
        ];
        this._listDbusIds = [
            listProxy.connectSignal('DevicesChanged', () => this._rebuildDevices()),
        ];
        this._listPropIds = [
            listProxy.connect('g-properties-changed', (p, changed) => {
                const props = changed ? changed.deepUnpack() : {};
                if ('Devices' in props)
                    this._rebuildDevices();
            }),
        ];

        this._updateGlobalStatus();
        this._rebuildDevices();
    }

    detach() {
        for (const path of [...this._devices.keys()])
            this._removeDevice(path);
        if (this._globalProxy) {
            disconnectAll(this._globalProxy,
                {dbusIds: this._globalDbusIds, propIds: this._globalPropIds});
            this._globalDbusIds = [];
            this._globalPropIds = [];
            this._globalProxy = null;
        }
        if (this._listProxy) {
            disconnectAll(this._listProxy,
                {dbusIds: this._listDbusIds, propIds: this._listPropIds});
            this._listDbusIds = [];
            this._listPropIds = [];
            this._listProxy = null;
        }
        this._service = null;
        this._clearFailure();
        this._statusItem.label.text = _('service offline');
        this._setSubtitle(_('service offline'));
    }

    destroy() {
        this._destroyed = true;
        this.detach();
        this._section.destroy();
        this._statusItem.destroy();
    }

    _setSubtitle(text) {
        this._toggle.subtitle = text;
        this._toggle.menu.setHeader('drive-harddisk-symbolic', this._toggle.title, text);
    }

    /**
     * 展示失败：完整原因同时进菜单（副标题只有一行，会被截断）。提示保持
     * 到下一次成功或用户主动操作，不设自动回落定时器。
     */
    _showFailure(reason) {
        this._failureText = String(reason ?? _('strategy failed'));
        if (!this._failItem) {
            this._failItem = new PopupMenu.PopupMenuItem(this._failureText,
                {reactive: false});
            // 状态行下方、设备列表上方（section 的第 0 位）
            this._section.addMenuItem(this._failItem, 0);
        } else {
            this._failItem.label.text = this._failureText;
        }
        this._updateGlobalStatus();
    }

    _clearFailure() {
        if (this._failItem) {
            this._failItem.destroy();
            this._failItem = null;
        }
        this._failureText = '';
        this._updateGlobalStatus();
    }

    /** 顶部一行全局状态：Io 对象 CurrentStrategy 或 StatusMessage */
    _updateGlobalStatus() {
        if (!this._globalProxy)
            return;
        const available = this._globalProxy.Available !== false;
        const cur = this._globalProxy.CurrentStrategy ?? '';
        const statusMsg = this._globalProxy.StatusMessage ?? '';
        if (!available)
            this._statusItem.label.text = statusMsg || _('IO policy not available');
        else if (cur !== '')
            this._statusItem.label.text = _('Global IO: %s').format(cur);
        else if (statusMsg !== '')
            this._statusItem.label.text = statusMsg;
        else
            this._statusItem.label.text = _('Global IO: none');

        // 副标题：失败提示优先，其次全局策略名，无全局策略时给设备计数
        const n = this._devices.size;
        this._setSubtitle(this._failureText
            ? `⚠ ${this._failureText}`
            : cur !== '' ? cur
                : (n > 0 ? _n('%d device', '%d devices', n).format(n) : 'none'));
    }

    /** 对比 Devices 属性缓存与现有设备，增删设备代理与子菜单项 */
    _rebuildDevices() {
        if (!this._listProxy)
            return;
        const paths = this._listProxy.Devices ?? [];

        for (const path of paths) {
            if (!this._devices.has(path))
                this._addDevice(path);
        }
        for (const path of [...this._devices.keys()]) {
            if (!paths.includes(path))
                this._removeDevice(path);
        }
        this._updateGlobalStatus();
    }

    _addDevice(path) {
        const name = path.split('/').pop();
        // label 初始为设备名，代理就绪后更新为 "sda — kyber"
        const sub = new PopupMenu.PopupSubMenuMenuItem(name);
        const entry = {
            path, name, proxy: null, sub, items: [], dbusIds: [], propIds: [],
            busy: false, buildSeq: 0,
        };
        this._devices.set(path, entry);
        this._section.addMenuItem(sub);

        const ok = this._service.makeDeviceProxy(path, (proxy, error) => {
            if (error || !proxy) {
                warn(`device proxy ${path}`, error);
                if (this._devices.get(path) === entry)
                    sub.label.text = _('%s — not available').format(name);
                return;
            }
            if (this._devices.get(path) !== entry)
                return; // 等待期间已被移除
            entry.proxy = proxy;
            entry.dbusIds = [
                proxy.connectSignal('StrategyChanged', (p, _o, args) => {
                    const [strategy] = args;
                    // 策略失败后 daemon 会补发 StrategyChanged("") 报告卸载，
                    // 这类清空不抹掉失败提示；非空才算恢复
                    if (strategy)
                        this._clearFailure();
                    this._updateDevice(entry, strategy ?? '');
                }),
                proxy.connectSignal('StrategyFailed', (p, _o, args) => {
                    const [, reason] = args;
                    this._showFailure(
                        _('%s: %s').format(entry.name,
                            reason ?? _('strategy failed')));
                }),
            ];
            entry.propIds = [
                proxy.connect('g-properties-changed', (p, changed) => {
                    const props = changed ? changed.deepUnpack() : {};
                    if ('Available' in props || 'StatusMessage' in props)
                        this._refreshDeviceStrategies(entry);
                    if ('CurrentStrategy' in props)
                        this._updateDevice(entry, proxy.CurrentStrategy ?? '');
                }),
            ];
            this._refreshDeviceStrategies(entry);
        });
        if (!ok)
            this._removeDevice(path);
    }

    /**
     * 按可用性重建设备子菜单：Available=false 的设备没有任何可应用策略，
     * 子菜单只放一条不可用原因，不发起 ListStrategies；可用但带
     * StatusMessage（如 scx_io elevator 在位而全局 iox 策略未运行）时，
     * 原因作为禁用行置于策略项之前。
     */
    _refreshDeviceStrategies(entry) {
        const proxy = entry.proxy;
        if (!proxy)
            return;
        // 序号失效在途的 ListStrategies 回调：菜单重建后旧结果不得再写入
        entry.buildSeq++;
        const seq = entry.buildSeq;
        entry.sub.menu.removeAll();
        entry.items = [];

        if (proxy.Available === false) {
            entry.sub.menu.addMenuItem(new PopupMenu.PopupMenuItem(
                proxy.StatusMessage || _('not available'), {reactive: false}));
            this._updateDevice(entry, proxy.CurrentStrategy ?? '');
            return;
        }
        if (proxy.StatusMessage) {
            entry.sub.menu.addMenuItem(new PopupMenu.PopupMenuItem(
                proxy.StatusMessage, {reactive: false}));
        }

        try {
            proxy.ListStrategiesRemote((strategies, err) => {
                if (err) {
                    warn(`device ListStrategies ${entry.path}`, err);
                    return;
                }
                if (this._destroyed || this._devices.get(entry.path) !== entry ||
                    seq !== entry.buildSeq)
                    return; // 控制器销毁、设备被移除或子菜单已重建：丢弃过期结果
                for (const row of normalizeStrategies(strategies)) {
                    const [sname] = Array.isArray(row) ? row : [row, ''];
                    const item = new PopupMenu.PopupMenuItem(
                        strategyItemLabel(sname, 'none'));
                    item.connect('activate', () => this._applyDevice(entry, sname));
                    entry.sub.menu.addMenuItem(item);
                    entry.items.push({name: sname, item});
                }
                this._syncDeviceItems(entry);
                this._updateDevice(entry, proxy.CurrentStrategy ?? '');
            });
        } catch (e) {
            warn(`device ListStrategies call ${entry.path}`, e);
        }
    }

    /** 把 busy 状态同步到当前设备菜单项（apply 在途时整组禁用，返回后恢复） */
    _syncDeviceItems(entry) {
        for (const {item} of entry.items)
            item.setSensitive(!entry.busy);
    }

    _applyDevice(entry, name) {
        const proxy = entry.proxy;
        if (!proxy || entry.busy || this._destroyed)
            return;
        // 用户主动操作：立即收起上一轮失败提示
        this._clearFailure();
        entry.busy = true;
        this._syncDeviceItems(entry);
        try {
            policyCall(proxy, 'ApplyStrategy', new GLib.Variant('(s)', [name]),
                (_value, error) => {
                    if (this._destroyed || this._devices.get(entry.path) !== entry)
                        return; // 控制器销毁或设备已被移除：不得再触碰任何部件
                    // 成功、失败、超时三条路径都先恢复菜单可用
                    entry.busy = false;
                    this._syncDeviceItems(entry);
                    if (error)
                        this._showFailure(
                            _('%s: %s').format(entry.name,
                                describeApplyError(error)));
                    else
                        this._clearFailure();
                });
        } catch (e) {
            entry.busy = false;
            this._syncDeviceItems(entry);
            warn(`apply call ${entry.path}/${name}`, e);
        }
    }

    _updateDevice(entry, current) {
        const proxy = entry.proxy;
        if (proxy && proxy.Available === false)
            entry.sub.label.text = _('%s — %s').format(entry.name,
                proxy.StatusMessage || _('not available'));
        else
            entry.sub.label.text = _('%s — %s').format(entry.name,
                currentLabel(current));
        const cur = current === '' || current === null ? 'none' : current;
        for (const {name, item} of entry.items)
            item.setOrnament(name === cur
                ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
        this._updateGlobalStatus();
    }

    _removeDevice(path) {
        const entry = this._devices.get(path);
        if (!entry)
            return;
        // 先从 Map 删除，再注销/销毁：中途任何异常都不会留下半删除状态
        this._devices.delete(path);
        if (entry.proxy) {
            disconnectAll(entry.proxy,
                {dbusIds: entry.dbusIds, propIds: entry.propIds});
        }
        entry.sub.destroy();
        this._updateGlobalStatus();
    }
}

const SchedMgrIndicator = GObject.registerClass(
class SchedMgrIndicator extends QuickSettings.SystemIndicator {
    _init(extension) {
        super._init();

        this._service = null;
        this._cpuController = null;
        this._cacheController = null;
        this._ioController = null;

        // 面板象征图标：常显（_addIndicator 初始 visible=false）
        this._icon = this._addIndicator();
        this._icon.gicon = Gio.icon_new_for_string(
            `${extension.path}/icons/kleinia-schedmgr-symbolic.svg`);
        this._icon.visible = true;

        const mkToggle = (title, iconName) => {
            const toggle = new QuickSettings.QuickMenuToggle({
                title,
                iconName,
                toggleMode: false, // 纯菜单按钮，非开关
            });
            this.quickSettingsItems.push(toggle);
            return toggle;
        };

        const cpuToggle = mkToggle(_('CPU Sched'), 'speedometer-symbolic');
        const cacheToggle = mkToggle(_('Page Cache'), 'view-paged-symbolic');
        const ioToggle = mkToggle(_('Disk I/O'), 'drive-harddisk-symbolic');

        this._cpuController = new DomainController(cpuToggle,
            {noneLabel: _('EEVDF · kernel default'),
                iconName: 'speedometer-symbolic'});
        this._cacheController = new DomainController(cacheToggle,
            {noneLabel: 'None', iconName: 'view-paged-symbolic'});
        this._ioController = new IoController(ioToggle);

        const onReady = bundle => {
            try {
                this._cpuController.attach(bundle.cpu);
                this._cacheController.attach(bundle.cache);
                this._ioController.attach(this._service,
                    bundle.ioPolicy, bundle.ioList);
            } catch (e) {
                warn('ready hook', e);
            }
        };
        const onOffline = () => {
            try {
                this._cpuController.detach();
                this._cacheController.detach();
                this._ioController.detach();
            } catch (e) {
                warn('offline hook', e);
            }
        };

        this._service = new SchedMgrService(extension.getSettings(), onReady, onOffline);
        this._service.start();
    }

    destroy() {
        this._service?.stop();
        this._service = null;
        this._cpuController?.destroy();
        this._cacheController?.destroy();
        this._ioController?.destroy();
        this._cpuController = this._cacheController = this._ioController = null;
        // QuickMenuToggle 不是本容器子项（在 QuickSettings grid 中），需单独销毁
        for (const item of this.quickSettingsItems)
            item.destroy();
        this.quickSettingsItems = [];
        super.destroy();
    }

    /** 当前总线类型名（'session' 或 'system'；服务尚未建立时按 'system'
     *  归类），类外读取总线类型一律经此访问器。 */
    busTypeName() {
        return this._service?.busType() === Gio.BusType.SESSION
            ? 'session' : 'system';
    }
});

export default class SchedMgrExtension extends Extension {
    enable() {
        this._indicator = new SchedMgrIndicator(this);
        this._addToQuickSettings(this._indicator);
        console.log(`schedmgr: enabled on ${this._indicator.busTypeName()} bus`);
        this._startFocusPublisher();
    }

    _addToQuickSettings(indicator) {
        // GNOME 45–51：quickSettings 面板按钮（panel.js 里的 QuickSettings 类）
        // 提供公开的 addExternalIndicator(indicator, colSpan)，负责把面板图标
        // 挂进顶部栏、把 quickSettingsItems 摆进快速设置网格
        const quickSettings = Main.panel.statusArea?.quickSettings;
        if (quickSettings &&
            typeof quickSettings.addExternalIndicator === 'function')
            quickSettings.addExternalIndicator(indicator, 1);
        else
            warn('enable', new Error('QuickSettings addExternalIndicator is not available'));
    }

    _removeFromQuickSettings(indicator) {
        // addExternalIndicator 没有对应的移除 API；indicator 及其 grid 子项
        // 已在 SchedMgrIndicator.destroy() 里销毁，这里仅防御性清容器引用。
        const quickSettings = Main.panel.statusArea?.quickSettings;
        if (quickSettings?._indicators?.contains?.(indicator))
            quickSettings._indicators.remove_child(indicator);
    }

    disable() {
        this._removeFromQuickSettings(this._indicator);
        this._indicator?.destroy();
        this._indicator = null;
        this._stopFocusPublisher();
    }

    /**
     * 接口探测 → session 连接 → 发布器占名 → 窗口源接入 Mutter。
     * 中途任何一步失败都整体回收；缺哪个 Mutter 接口在日志里写明。
     */
    _startFocusPublisher() {
        try {
            const unsupported =
                missingShellInterfaces(global.display, global.workspace_manager);
            if (unsupported.focus.length > 0)
                throw new Error(
                    `Mutter interface missing: ${unsupported.focus.join(', ')}`);
            if (unsupported.windows.length > 0)
                warn('focus signals', new Error(
                    `window list disabled, Mutter interface missing: ${unsupported.windows.join(', ')}`));

            this._windowSource = new ShellWindowSource(
                {windows: unsupported.windows.length === 0});
            // 占名内部用的是 GLib 共享的 session 连接，必须传入同一条：
            // 信号只有从持有总线名的那条连接发出，按总线名订阅的一方才收得到
            this._focusPublisher = new FocusPublisher(
                Gio.bus_get_sync(Gio.BusType.SESSION, null), this._windowSource);
            if (!this._focusPublisher.start()) {
                this._stopFocusPublisher();
                return;
            }
            this._windowSource.start();
        } catch (e) {
            warn('focus signals start', e);
            this._stopFocusPublisher();
        }
    }

    /** 先停发布器（注销窗口源连接、释放对象与总线名），再断开窗口源的 Mutter 信号 */
    _stopFocusPublisher() {
        this._focusPublisher?.stop();
        this._focusPublisher = null;
        this._windowSource?.stop();
        this._windowSource = null;
    }
}
