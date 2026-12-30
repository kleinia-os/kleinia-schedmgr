// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// extension.js — SchedMgr GNOME Shell 扩展
//
// Quick Settings 外壳入口：受控对象由守护进程 Manager1.ListDomains() 决定，
// 每个资源类型一个 QuickMenuToggle（最多 5 个策略项 + 固定的设置项），全部
// 状态由 io.kleinia.SchedMgr 信号驱动（禁止轮询）。顶栏只在收到 StrategyFailed
// 时出现一个提示图标，其余时间不占位；设备列表、表单与图表一概不进 Shell。
//
// 另在 session 总线上以 io.kleinia.Desktop / io.kleinia.Focus1 广播焦点与窗口
// 可见性信号（发布逻辑在 focus.js）：窗口源只监听 Mutter 信号，同样禁止轮询。

import GObject from 'gi://GObject';
import Gio from 'gi://Gio';
import GLib from 'gi://GLib';
import Meta from 'gi://Meta';
import Gettext from 'gettext';

import * as Main from 'resource:///org/gnome/shell/ui/main.js';
import * as PopupMenu from 'resource:///org/gnome/shell/ui/popupMenu.js';
import * as QuickSettings from 'resource:///org/gnome/shell/ui/quickSettings.js';

// gettext 由 GNOME Shell 的 extension.js 模块按 metadata.json 的
// gettext-domain 绑定（域目录为扩展目录下的 locale/）；域绑定发生在 shell
// 构造 Extension 实例的时机，因此翻译调用只允许出现在运行期代码里
// （方法体内），模块顶层的常量不能提前求值。
import {
    Extension, gettext as _,
} from 'resource:///org/gnome/shell/extensions/extension.js';

import {BUS_NAME, ROOT_PATH, ManagerProxy, PolicyProxy} from './dbus.js';
import {FocusPublisher} from './focus.js';

// 守护进程返回的人类可读字符串（域标题、策略显示名/说明、StatusMessage）
// 都是未翻译的英文 msgid，归属这个 gettext 域，由客户端在本进程的区域里
// 用 dgettext 翻译；缺译文时 dgettext 原样返回 msgid。
const DAEMON_DOMAIN = 'kleinia-schedmgrd';
// 每个开关最多列出的策略项数（设计规范原型 D：≤5 个选项 + 固定的设置项）
const MAX_STRATEGY_ITEMS = 5;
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

/** 守护进程字符串 → 本进程语言；空串保持空串（调用方据此走回退文案） */
function daemonText(msgid) {
    const text = String(msgid ?? '');
    return text === '' ? '' : Gettext.dgettext(DAEMON_DOMAIN, text);
}

/** 资源类型的图标：三种已知类型各有固定的 Adwaita 符号图标，其余用通用图标 */
function domainIconName(kind) {
    switch (kind) {
    case 'cpu':
        return 'power-profile-balanced-symbolic';
    case 'cache':
        return 'drive-multidisk-symbolic';
    case 'io':
        return 'drive-harddisk-symbolic';
    default:
        return 'application-x-executable-symbolic';
    }
}

/** 开关标题：域标题 msgid 翻译后；守护进程没给标题时退回 kind */
function domainTitle(domain) {
    return daemonText(domain.title) || domain.kind;
}

/** 定位到桌面应用该资源页的命令行（应用侧参数 --page <kind>） */
function domainPageCommand(kind) {
    return `kleinia-schedmgr --page ${kind}`;
}

/**
 * 拉起桌面应用并定位到该资源页。不经 .desktop 文件的通用入口：通用入口只能
 * 打开首页，Shell 侧要能直接跳到用户正在看的那一类资源。
 */
function openSchedMgrPage(kind) {
    const command = domainPageCommand(kind);
    try {
        const appInfo = Gio.AppInfo.create_from_commandline(command, null,
            Gio.AppInfoCreateFlags.NONE);
        if (!appInfo)
            throw new Error(`no AppInfo for command line "${command}"`);
        appInfo.launch(null, (source, result) => {
            try {
                source.launch_finish(result);
            } catch (e) {
                warn(`launch ${command}`, e);
            }
        });
    } catch (e) {
        warn(`launch ${command}`, e);
    }
}

/**
 * 策略的可见文字：目录里的显示名（Name，翻译后）优先；目录没有显示名时才
 * 退回加载器 id。none 的显示名同样来自目录（即「系统默认」），目录缺这一条
 * 时用客户端的通用名称。
 */
function strategyLabel(entry) {
    const name = daemonText(entry?.name);
    if (name !== '')
        return name;
    return entry?.id === 'none' ? _('System default') : String(entry?.id ?? '');
}

/** CurrentStrategy "" 对应的条目 id：未运行就是策略目录里的 none */
function currentId(current) {
    return current && current !== '' ? String(current) : 'none';
}

/**
 * 模式与场景的一行文字，与桌面应用的模式行、`schedmgr status` 的 `Mode:`
 * 列逐字相同（msgid 相同，只是各用自己进程的 gettext 域）。Scene 是 wident
 * 最近报告的主导场景，空串表示没有主导场景或 wident 不在——守护进程此时
 * 照常按映射表里的 desktop 条目生效。
 */
function modeLabel(proxy, manager) {
    const mode = String(proxy?.Mode ?? 'manual');
    if (mode !== 'auto')
        return _('manual');
    const scene = String(manager?.Scene ?? '');
    return scene !== '' ? _('auto · scene: %s').format(scene)
        : _('auto · scene: none');
}

/**
 * 单出参方法的返回形状兼容：gjs 的 *Remote 回调对 a(...) 的返回值可能多包一
 * 层（[行数组]），也可能直接给出行数组；这里统一展平成行数组。
 */
function unwrapRows(result) {
    if (!Array.isArray(result))
        return [];
    if (Array.isArray(result[0]) && typeof result[0]?.[0] !== 'string')
        return result[0];
    return result;
}

/** ListDomains → [{path, kind, title}] */
function normalizeDomains(result) {
    return unwrapRows(result).map(row => ({
        path: String(row?.[0] ?? ''),
        kind: String(row?.[1] ?? ''),
        title: String(row?.[2] ?? ''),
    })).filter(domain => domain.path !== '' && domain.kind !== '');
}

/** ListStrategies → [{id, name, description}]（五字段取前三个，目录顺序） */
function normalizeStrategies(result) {
    return unwrapRows(result).map(row => ({
        id: String(row?.[0] ?? ''),
        name: String(row?.[1] ?? ''),
        description: String(row?.[2] ?? ''),
    })).filter(entry => entry.id !== '');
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
 * SchedMgrService — 总线监听、域枚举与代理生命周期管理。
 *
 * - 按 GSettings bus-type 用 bus_watch_name 监听 io.kleinia.SchedMgr；
 * - 名称出现时先建 Manager 代理并调用 ListDomains()，再按返回的 object_path
 *   逐个建 Sched1 代理。每个代理的 init 与一个守候定时器（5 s）赛跑，先到者
 *   结算；任一域结算（成功或失败）后回调 onDomains(domains)，缺席的域以
 *   proxy=null 出现，由控制器显示为不可用；
 * - ListDomains 没有变更信号：refreshDomains() 重新枚举一次，按结果增删域
 *   代理，由用户在开关菜单里的操作触发，不做定时轮询；
 * - 名称消失（daemon 退出、名字被抢占、总线不可达）释放全部代理并回调
 *   onOffline()，但 name watcher 保持：名称回归时自动重建，daemon 重启无需
 *   任何干预。只有 stop()（扩展禁用）与 restart()（切换 bus-type）才解除监听；
 * - 每一轮名称出现是一个“代”：teardown 使旧代作废，旧代的 init 回调与守候
 *   定时器全部失效，不得触碰新一代的状态。
 */
class SchedMgrService {
    constructor(settings, {onDomains, onOffline}) {
        this._settings = settings;
        this._onDomains = onDomains;
        this._onOffline = onOffline;

        this._watchId = 0;
        this._connection = null;
        this._generation = null;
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

    /** 重新向守护进程要一次域列表；离线或 Manager 代理尚未就绪时返回 false */
    refreshDomains() {
        const gen = this._generation;
        if (!gen || !gen.manager)
            return false;
        this._listDomains(gen);
        return true;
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
        if (this._onlineNotified) {
            this._onlineNotified = false;
            this._onOffline();
        }
    }

    _appeared(connection, name, _owner) {
        const gen = {connection, name, manager: null, domains: new Map(), timers: []};
        this._generation = gen;
        this._connection = connection;
        this._onlineNotified = true;

        this._initProxy(gen, ManagerProxy, ROOT_PATH, (proxy, error) => {
            if (this._generation !== gen)
                return; // 旧代的回调：新一代可能正在重建，不得触碰
            if (!proxy) {
                warn('manager proxy', error ?? new Error('no proxy'));
                return; // 枚举不了域：保持无开关，等名称下一次出现
            }
            gen.manager = proxy;
            this._listDomains(gen);
        });
    }

    /**
     * 取一次 ListDomains：按返回的 object_path 增删域条目，新条目各建一个
     * Sched1 代理；每次结算都回调 onDomains，把当前域清单交给控制器。
     */
    _listDomains(gen) {
        const manager = gen.manager;
        if (!manager)
            return;
        manager.ListDomainsRemote((result, error) => {
            if (this._generation !== gen)
                return;
            if (error) {
                warn('ListDomains', error);
                return;
            }
            const domains = normalizeDomains(result);
            const wanted = new Set(domains.map(domain => domain.path));
            for (const path of [...gen.domains.keys()]) {
                if (!wanted.has(path))
                    gen.domains.delete(path); // 守护进程撤下的资源类型
            }
            for (const domain of domains) {
                const entry = gen.domains.get(domain.path);
                if (entry) {
                    entry.kind = domain.kind;
                    entry.title = domain.title;
                    continue;
                }
                gen.domains.set(domain.path, {...domain, proxy: null});
                this._initProxy(gen, PolicyProxy, domain.path, (proxy, initError) => {
                    if (this._generation !== gen)
                        return;
                    const slot = gen.domains.get(domain.path);
                    if (!slot)
                        return; // 代理就绪前该域已被撤下
                    slot.proxy = proxy;
                    if (initError)
                        warn(`domain proxy ${domain.path}`, initError);
                    this._emitDomains(gen);
                });
            }
            this._emitDomains(gen);
        });
    }

    /** 把当前域清单交回控制器（顺序与 ListDomains 一致） */
    _emitDomains(gen) {
        if (this._generation !== gen)
            return;
        this._onDomains([...gen.domains.values()].map(entry => ({
            path: entry.path,
            kind: entry.kind,
            title: entry.title,
            proxy: entry.proxy,
            manager: gen.manager,
        })));
    }

    /**
     * 创建一个代理并结算其 init：init 回调与守候定时器先到者结算，同一代理
     * 只回调一次；旧代与已结算后的迟到答复一律丢弃。
     */
    _initProxy(gen, ProxyClass, path, callback) {
        let settled = false;
        const settle = (proxy, error) => {
            if (settled)
                return;
            settled = true;
            const waiting = gen.timers.indexOf(timerId);
            if (waiting >= 0)
                gen.timers.splice(waiting, 1);
            if (this._generation !== gen)
                return;
            callback(proxy, error);
        };

        const timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT,
            PROXY_INIT_TIMEOUT_MS, () => {
                settle(null, new Error(`no reply within ${PROXY_INIT_TIMEOUT_MS} ms`));
                return GLib.SOURCE_REMOVE;
            });
        gen.timers.push(timerId);

        try {
            // makeProxyWrapper 的类必须 new（GNOME 51 破坏点），init 全异步
            new ProxyClass(gen.connection, gen.name, path,
                (proxy, error) => settle(proxy, error));
        } catch (e) {
            settle(null, e);
        }
    }

    _vanished(_connection, _name) {
        this._teardown(false);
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
/**
 * DomainController — 一个资源类型的开关：策略菜单 + 固定的设置项。
 *
 * 菜单只有一组策略项：最多 MAX_STRATEGY_ITEMS 个（当前策略、默认策略，再按
 * 目录顺序补齐已登记策略，去重），可见文字一律是策略显示名；说明只进菜单项
 * 的无障碍名称。分隔线之后是固定的「Sched Manager settings…」，点击后用
 * `kleinia-schedmgr --page <kind>` 打开桌面应用对应页。Shell 里不做设备
 * 列表、表单或图表。
 *
 * 状态全部来自 DBus 信号与属性缓存（禁止轮询）。副标题优先级：
 * 失败原因 > 域不可用（StatusMessage）> 当前策略显示名 > 服务离线。
 *
 * 菜单第一行是该域的模式/场景（与桌面应用、`schedmgr status` 同一措辞），
 * 策略项之后是「切回自动」——只在自动模式开着（Manager1.AutoEnabled）且
 * 该域当前是手动时出现，调用 Sched1.UseAuto()。两条状态都跟着
 * Sched1.ModeChanged / PropertiesChanged(Mode) 与 Manager1 的
 * PropertiesChanged(AutoEnabled|Scene) 更新。
 */
class DomainController {
    /**
     * @param {QuickSettings.QuickMenuToggle} toggle 所属开关
     * @param {object} opts: {kind, iconName, title, onAttention, onMenuOpened}
     */
    constructor(toggle, {kind, iconName, title, onAttention, onMenuOpened}) {
        this._toggle = toggle;
        this._kind = kind;
        this._iconName = iconName;
        this._title = title;
        this._onAttention = onAttention;
        this._onMenuOpened = onMenuOpened;

        this._proxy = null;
        this._manager = null;  // Manager1 代理：AutoEnabled / Scene 的来源
        this._dbusIds = [];
        this._propIds = [];
        this._managerIds = [];
        this._strategies = []; // [{id, name, description}]，目录顺序
        this._items = [];      // [{id, item}]
        this._modeItem = null; // 菜单第一行的模式/场景状态
        this._autoItem = null; // 「切回自动」，不适用时不进菜单
        this._failureText = '';
        this._busy = false;
        this._destroyed = false;

        this._section = new PopupMenu.PopupMenuSection();
        toggle.menu.addMenuItem(this._section);
        toggle.menu.addMenuItem(new PopupMenu.PopupSeparatorMenuItem());
        this._settingsItem = new PopupMenu.PopupMenuItem(
            _('Sched Manager settings…'));
        this._settingsItem.connect('activate',
            () => openSchedMgrPage(this._kind));
        toggle.menu.addMenuItem(this._settingsItem);

        this._menuId = toggle.menu.connect('open-state-changed', (_menu, open) => {
            if (!open)
                return;
            // 用户已经看到失败：提示图标收起；同时借这次操作刷新域清单
            this._clearFailure();
            this._onAttention?.(false);
            this._onMenuOpened?.();
        });

        this._showOfflineMenu();
    }

    get proxy() {
        return this._proxy;
    }

    get items() {
        return this._items;
    }

    /** 域标题随 ListDomains 更新（标题是翻译后的域标题） */
    setTitle(title) {
        if (title === this._title)
            return;
        this._title = title;
        this._toggle.title = title;
        this._syncHeader();
    }

    /**
     * 服务就绪：接管代理，做一次属性缓存同步 + 拉策略列表。
     *
     * manager 是同一代里的 Manager1 代理（AutoEnabled / Scene）；模式行与
     * 「切回自动」是否出现都由它与本域的 Mode 共同决定。
     */
    attach(proxy, manager) {
        this.detach();
        if (!proxy) {
            this._showUnavailable();
            return;
        }

        this._proxy = proxy;
        this._manager = manager ?? null;
        this._dbusIds = [
            proxy.connectSignal('ModeChanged', () => this._rebuildMenu()),
            proxy.connectSignal('StrategyChanged', (p, _owner, args) => {
                const [strategy] = args;
                // 策略失败后 daemon 会补发 StrategyChanged("") 报告卸载，
                // 这类清空不抹掉失败提示；只有非空（确实有策略在跑）才算
                // 恢复，清除失败
                if (strategy) {
                    this._clearFailure();
                    this._onAttention?.(false);
                }
                this._syncState();
            }),
            proxy.connectSignal('StrategyFailed', (p, _owner, args) => {
                const [, reason] = args;
                this._showFailure(reason);
            }),
        ];
        this._propIds = [
            proxy.connect('g-properties-changed', (p, changed) => {
                const props = changed ? changed.deepUnpack() : {};
                if ('CurrentStrategy' in props)
                    this._syncState();
                if ('Available' in props || 'StatusMessage' in props)
                    this._refreshStrategies();
                // Mode 与 DefaultStrategy 都只影响菜单自身的构造
                if ('DefaultStrategy' in props || 'Mode' in props)
                    this._rebuildMenu();
            }),
        ];
        if (this._manager) {
            this._managerIds = [
                this._manager.connect('g-properties-changed', (p, changed) => {
                    const props = changed ? changed.deepUnpack() : {};
                    // AutoEnabled 决定「切回自动」是否出现，Scene 只改模式行文字
                    if ('AutoEnabled' in props || 'Scene' in props)
                        this._rebuildMenu();
                }),
            ];
        }
        this._refreshStrategies();
        this._syncState();
    }

    /** 服务离线：清信号，菜单只剩设置项，副标题显示服务离线 */
    detach() {
        this._busy = false;
        if (this._proxy) {
            disconnectAll(this._proxy,
                {dbusIds: this._dbusIds, propIds: this._propIds});
            this._dbusIds = [];
            this._propIds = [];
            this._proxy = null;
        }
        if (this._manager) {
            disconnectAll(this._manager, {propIds: this._managerIds});
            this._managerIds = [];
            this._manager = null;
        }
        this._modeItem = null;
        this._autoItem = null;
        this._clearFailure();
        this._strategies = [];
        this._showOfflineMenu();
    }

    destroy() {
        this._destroyed = true;
        this.detach();
        try {
            this._toggle.menu.disconnect(this._menuId);
        } catch (e) {
            warn('disconnect menu', e);
        }
        this._section.destroy();
        this._settingsItem.destroy();
    }

    _showOfflineMenu() {
        this._section.removeAll();
        this._items = [];
        this._setSubtitle(_('Service offline'));
    }

    /** 守护进程在线但该域代理起不来：开关留着，标明不可用 */
    _showUnavailable() {
        this._section.removeAll();
        this._items = [];
        this._setSubtitle(_('Not available'));
    }

    _setSubtitle(text) {
        this._toggle.subtitle = text;
        this._syncHeader();
    }

    _syncHeader() {
        this._toggle.menu.setHeader(this._iconName, this._title,
            this._toggle.subtitle);
    }

    /**
     * 展示失败：原因进副标题（一行，会被截断），同时让顶栏出现提示图标，
     * 点击直接打开该资源页。提示保持到下一次成功或用户打开菜单/主动操作，
     * 不设自动回落定时器。
     */
    _showFailure(reason) {
        this._failureText = String(reason ?? '') || _('strategy failed');
        this._syncState();
        this._onAttention?.(true);
    }

    _clearFailure() {
        if (!this._failureText)
            return;
        this._failureText = '';
        this._syncState();
    }

    /** 副标题 + 勾选标记：失败原因优先，其次不可用原因，最后当前策略 */
    _syncState() {
        const proxy = this._proxy;
        if (!proxy)
            return;
        const current = currentId(proxy.CurrentStrategy);
        this._updateOrnaments(current);
        if (proxy.Available === false) {
            this._setSubtitle(daemonText(proxy.StatusMessage) || _('Not available'));
            return;
        }
        if (this._failureText) {
            this._setSubtitle(`⚠ ${this._failureText}`);
            return;
        }
        this._setSubtitle(strategyLabel(this._entry(current)));
    }

    /** 目录里查条目；查不到的按未登记处理（只有 id，没有显示名与说明） */
    _entry(id) {
        return this._strategies.find(entry => entry.id === id) ??
            {id, name: '', description: ''};
    }

    /** 把 busy 状态同步到当前菜单项（apply 在途时整组禁用，返回后恢复） */
    _syncItemSensitivity() {
        for (const {item} of this._items)
            item.setSensitive(!this._busy);
        this._autoItem?.setSensitive(!this._busy);
    }

    /** 异步拉取策略列表（初次加载一次，之后靠属性变更重建） */
    _refreshStrategies() {
        const proxy = this._proxy;
        if (!proxy)
            return;
        // 不可用的域没有可应用策略：不发起读取，直接按不可用重建
        if (proxy.Available === false) {
            this._strategies = [];
            this._rebuildMenu();
            return;
        }
        try {
            proxy.ListStrategiesRemote((result, error) => {
                if (error) {
                    warn(`ListStrategies ${this._kind}`, error);
                    return;
                }
                if (this._destroyed || this._proxy !== proxy)
                    return; // 控制器已销毁或代理换代：丢弃过期结果
                this._strategies = normalizeStrategies(result);
                this._rebuildMenu();
            });
        } catch (e) {
            warn(`ListStrategies call ${this._kind}`, e);
        }
    }

    /**
     * 选项选取：当前策略 → 默认策略 → 目录顺序补齐已登记策略，去重后最多
     * MAX_STRATEGY_ITEMS 个。只列目录里存在的策略：未登记的 id 无法给出
     * 显示名，不进菜单。
     */
    _selection() {
        const proxy = this._proxy;
        const chosen = [];
        const add = id => {
            if (!id || chosen.includes(id))
                return;
            if (this._strategies.some(entry => entry.id === id))
                chosen.push(id);
        };
        add(currentId(proxy?.CurrentStrategy));
        add(String(proxy?.DefaultStrategy ?? ''));
        for (const entry of this._strategies)
            add(entry.id);
        return chosen.slice(0, MAX_STRATEGY_ITEMS);
    }

    /**
     * 重建菜单：第一行是模式/场景状态（不可点），随后是策略项，策略项之后
     * 按需给一个「切回自动」。设备与策略项都不改这条状态行的位置与文字。
     */
    _rebuildMenu() {
        const proxy = this._proxy;
        this._section.removeAll();
        this._items = [];
        this._modeItem = null;
        this._autoItem = null;

        if (proxy) {
            this._modeItem = new PopupMenu.PopupMenuItem(
                modeLabel(proxy, this._manager), {reactive: false});
            this._section.addMenuItem(this._modeItem);
        }
        if (proxy && proxy.Available !== false) {
            for (const id of this._selection()) {
                const entry = this._entry(id);
                const item = new PopupMenu.PopupMenuItem(strategyLabel(entry));
                const description = daemonText(entry.description);
                if (description)
                    item.label.get_accessible?.()?.set_name(description);
                item.connect('activate', () => this._apply(id));
                this._section.addMenuItem(item);
                this._items.push({id, item});
            }
            if (this._canUseAuto(proxy)) {
                this._autoItem = new PopupMenu.PopupMenuItem(
                    _('Switch back to automatic'));
                this._autoItem.connect('activate', () => this._useAuto());
                this._section.addMenuItem(this._autoItem);
            }
        }
        this._syncItemSensitivity();
        this._syncState();
    }

    /**
     * 「切回自动」的出现条件：自动模式在配置里开着，且该域已被某次显式切换
     * 固定为手动。AutoEnabled=false 时 daemon 的 UseAuto 一律拒绝，已处于
     * auto 的域也没有可切回去的东西，两种情况都不给这一项。
     */
    _canUseAuto(proxy) {
        return this._manager?.AutoEnabled === true
            && String(proxy.Mode ?? 'manual') !== 'auto';
    }

    /** 把该域交还给映射表（Sched1.UseAuto）；结果一律等 ModeChanged 回来 */
    _useAuto() {
        const proxy = this._proxy;
        if (!proxy || this._busy || this._destroyed)
            return;
        this._clearFailure();
        this._onAttention?.(false);
        this._busy = true;
        this._syncItemSensitivity();
        try {
            policyCall(proxy, 'UseAuto', null, (_value, error) => {
                if (this._destroyed || this._proxy !== proxy)
                    return; // 控制器已销毁或代理换代：不得再触碰任何部件
                this._busy = false;
                this._syncItemSensitivity();
                if (error)
                    this._showFailure(describeApplyError(error));
                else
                    this._onAttention?.(false);
            });
        } catch (e) {
            this._busy = false;
            this._syncItemSensitivity();
            warn('UseAuto call', e);
        }
    }

    _updateOrnaments(current) {
        for (const {id, item} of this._items)
            item.setOrnament(id === current
                ? PopupMenu.Ornament.CHECK : PopupMenu.Ornament.NONE);
    }

    _apply(id) {
        const proxy = this._proxy;
        if (!proxy || this._busy || this._destroyed)
            return;
        // 用户主动操作：立即收起上一轮失败提示
        this._clearFailure();
        this._onAttention?.(false);
        this._busy = true;
        this._syncItemSensitivity();
        try {
            // 异步；成功结果一律等 StrategyChanged/属性变更信号，不本地改态
            policyCall(proxy, 'ApplyStrategy', new GLib.Variant('(s)', [id]),
                (_value, error) => {
                    if (this._destroyed || this._proxy !== proxy)
                        return; // 控制器已销毁或代理换代：不得再触碰任何部件
                    // 成功、失败、超时三条路径都先恢复菜单可用
                    this._busy = false;
                    this._syncItemSensitivity();
                    if (error)
                        this._showFailure(describeApplyError(error));
                    else
                        this._onAttention?.(false);
                });
        } catch (e) {
            this._busy = false;
            this._syncItemSensitivity();
            warn('ApplyStrategy call', e);
        }
    }
}

const SchedMgrIndicator = GObject.registerClass(
class SchedMgrIndicator extends QuickSettings.SystemIndicator {
    _init(extension) {
        super._init();

        this._settings = extension.getSettings();
        this._controllers = new Map(); // kind → {toggle, controller}
        this._domains = [];            // 最近一次 ListDomains 的结果
        this._attention = [];          // 需要用户注意的 kind，按发生顺序
        this._warning = null;

        // 顶栏不常驻：_addIndicator() 只在收到 StrategyFailed 时调用，
        // 没有待处理状态时整个 indicator 盒子不可见
        this._hiddenId = this._settings.connect('changed::hidden-resources',
            () => this._applyDomains(this._domains));

        this._service = new SchedMgrService(this._settings, {
            onDomains: domains => this._applyDomains(domains),
            onOffline: () => this._offline(),
        });
        this._service.start();
    }

    /**
     * 让开关集合与 ListDomains 一致：新增域加开关，撤下的域删开关，
     * hidden-resources 里列出的 kind 不显示（桌面应用的「在快速设置中显示」
     * 联动）。保留中的开关只更新标题与代理。
     */
    _applyDomains(domains) {
        this._domains = domains;
        try {
            const hidden = this._settings.get_strv('hidden-resources');
            const visible = domains.filter(domain => !hidden.includes(domain.kind));
            for (const kind of [...this._controllers.keys()]) {
                if (!visible.some(domain => domain.kind === kind))
                    this._removeToggle(kind);
            }
            for (const domain of visible) {
                const entry = this._controllers.get(domain.kind);
                if (!entry) {
                    this._addToggle(domain);
                    continue;
                }
                entry.controller.setTitle(domainTitle(domain));
                if (entry.controller.proxy !== domain.proxy)
                    entry.controller.attach(domain.proxy, domain.manager);
            }
        } catch (e) {
            warn('apply domains', e);
        }
    }

    /** 服务离线：开关留着（标明服务离线），提示图标收起 */
    _offline() {
        this._attention = [];
        this._clearWarning();
        for (const {controller} of this._controllers.values()) {
            try {
                controller.detach();
            } catch (e) {
                warn('detach on offline', e);
            }
        }
    }

    _addToggle(domain) {
        const iconName = domainIconName(domain.kind);
        const title = domainTitle(domain);
        const toggle = new QuickSettings.QuickMenuToggle({
            title,
            iconName,
            toggleMode: false, // 纯菜单按钮，非开关
        });
        const controller = new DomainController(toggle, {
            kind: domain.kind,
            iconName,
            title,
            onAttention: attention => this._setAttention(domain.kind, attention),
            onMenuOpened: () => this._service?.refreshDomains(),
        });
        this._controllers.set(domain.kind, {toggle, controller});
        this.quickSettingsItems.push(toggle);
        this._insertItem(toggle);
        controller.attach(domain.proxy, domain.manager);
    }

    /**
     * 开关晚于 addExternalIndicator 才出现（域清单是异步读到的），必须自己
     * 插进快速设置网格；QuickSettingsMenu.addItem 是网格的公开入口。
     */
    _insertItem(toggle) {
        const menu = Main.panel.statusArea?.quickSettings?.menu;
        if (menu?.addItem) {
            menu.addItem(toggle, 1);
            return;
        }
        warn('add quick settings item',
            new Error('QuickSettings menu addItem is not available'));
    }

    _removeToggle(kind) {
        const entry = this._controllers.get(kind);
        if (!entry)
            return;
        this._controllers.delete(kind);
        const index = this.quickSettingsItems.indexOf(entry.toggle);
        if (index >= 0)
            this.quickSettingsItems.splice(index, 1);
        try {
            entry.controller.destroy();
        } catch (e) {
            warn('destroy controller', e);
        }
        entry.toggle.destroy();
    }

    /** 记录/撤销某个域“需要用户注意”的状态，决定顶栏提示图标的去留 */
    _setAttention(kind, attention) {
        const index = this._attention.indexOf(kind);
        if (attention && index < 0)
            this._attention.push(kind);
        else if (!attention && index >= 0)
            this._attention.splice(index, 1);
        if (this._attention.length === 0)
            this._clearWarning();
        else
            this._showWarning();
    }

    /**
     * 顶栏提示图标：只在有失败要处理时出现，点击直接打开对应资源页。
     * 图标自己吃掉按键，不让点击落到面板按钮上打开整个快速设置。
     */
    _showWarning() {
        if (!this._warning) {
            const icon = this._addIndicator();
            icon.gicon = Gio.icon_new_for_string('dialog-warning-symbolic');
            icon.reactive = true;
            icon.connect('button-press-event', () => {
                this._openAttentionPage();
                return true;
            });
            this._warning = icon;
        }
        this._warning.visible = true;
    }

    _clearWarning() {
        if (!this._warning)
            return;
        // 先收起再销毁：SystemIndicator 靠子项的 visible 决定整个盒子是否占位
        this._warning.visible = false;
        this._warning.destroy();
        this._warning = null;
    }

    _openAttentionPage() {
        const kind = this._attention[this._attention.length - 1];
        if (!kind)
            return;
        openSchedMgrPage(kind);
    }

    destroy() {
        this._settings.disconnect(this._hiddenId);
        this._service?.stop();
        this._service = null;
        for (const kind of [...this._controllers.keys()])
            this._removeToggle(kind);
        this._clearWarning();
        // QuickMenuToggle 不是本容器子项（在 QuickSettings 网格中），需单独销毁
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
        // 挂进顶部栏、把当时的 quickSettingsItems 摆进快速设置网格；之后才出现
        // 的开关由 SchedMgrIndicator._insertItem 逐个补进网格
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
     * 发布器在 start() 里同时盯上系统总线的 io.kleinia.Wident（见 focus.js），
     * stop() 时连同监视与重发定时器一起收掉，启用/禁用与这里同一条路径。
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
