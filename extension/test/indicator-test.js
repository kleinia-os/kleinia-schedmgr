#!/usr/bin/env gjs -m
// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// indicator-test.js — 扩展指示器（extension.js）的行为回归，跑在 run.sh
// 准备的私有 session 总线上，被测服务是仓库唯一一份模拟 daemon
// app/mock-schedmgrd.py（本测试自己拉起/停止它，以便演练 daemon 重启）。
//
// 覆盖：
//   * 开关集合 = Manager1.ListDomains 的结果（注入 add-domain 后同步增开关）；
//   * 每个开关最多 5 个策略项 + 固定的「Sched Manager settings…」，末项就是它；
//   * 策略项的可见文字是守护进程给的显示名（目录没有显示名才退回 id）；
//   * hidden-resources 里列出的 kind 不显示开关；
//   * 顶栏不常驻：只有 StrategyFailed 时出现提示图标，点开对应资源页，
//     打开过开关菜单或该域随后成功变更即消失；
//   * daemon 重启恢复、错误分类文案、失败提示保持到下一次成功、disable 清理。
//
// 通过 shell-stubs.gresource.xml 编译出的桩模块加载 extension.js（运行环境
// 等效 GNOME Shell 的 resource:// 布局；gettext 未绑定域，断言使用英文 msgid，
// 守护进程串经 dgettext 同样原样返回 msgid）。本文件由 run.sh 调起：run.sh
// 自动发现 Mutter typelib（gi://Meta）并经 GI_TYPELIB_PATH 提供给 gjs，找不到
// 时整个 run.sh 以失败退出并给出安装指引，本文件不运行；宿主环境就绪时全绿
// rc=0，任一失败 rc=1。

import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import System from 'system';

import {ManagerProxy, PolicyProxy, ROOT_PATH} from '../schedmgr@kleinia.io/dbus.js';

const EXT_DIR = GLib.getenv('PROBE_EXT_DIR');
const MOCK_PATH = GLib.getenv('MOCK_PATH');
const SETTINGS_ITEM = 'Sched Manager settings…';
const OFFLINE = 'Service offline';
const MAX_STRATEGY_ITEMS = 5;

let passes = 0;
let failures = 0;
function check(cond, label, extra = '') {
    if (cond) {
        passes++;
        console.log(`PASS ${label}`);
    } else {
        failures++;
        console.log(`FAIL ${label}${extra ? `  [${extra}]` : ''}`);
    }
}

const sleep = ms => new Promise(res => GLib.timeout_add(
    GLib.PRIORITY_DEFAULT, ms, () => {
        res();
        return GLib.SOURCE_REMOVE;
    }));
async function until(pred, label, timeoutMs = 15000) {
    const t0 = Date.now();
    while (!pred()) {
        if (Date.now() - t0 > timeoutMs)
            throw new Error(`timeout: ${label}`);
        await sleep(25);
    }
}

const loop = new GLib.MainLoop(null, false);
const watchdog = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 120, () => {
    console.error('indicator-test: WATCHDOG timeout');
    loop.quit();
    return GLib.SOURCE_REMOVE;
});

function nameOwned() {
    try {
        const res = Gio.DBus.session.call_sync(
            'org.freedesktop.DBus', '/org/freedesktop/DBus',
            'org.freedesktop.DBus', 'NameHasOwner',
            new GLib.Variant('(s)', ['io.kleinia.SchedMgr']), null,
            Gio.DBusCallFlags.NONE, 2000, null);
        return res.deepUnpack()[0];
    } catch (e) {
        return false;
    }
}

function poke(type, arg) {
    Gio.DBus.session.call_sync(
        'io.kleinia.SchedMgr', ROOT_PATH, 'io.kleinia.Mock1',
        'PokeEvent', new GLib.Variant('(ss)', [type, arg]), null,
        Gio.DBusCallFlags.NONE, 2000, null);
}

/** 直接问守护进程要域清单与策略清单（断言用，与被测代码互不干扰） */
function listDomains() {
    const proxy = new ManagerProxy(Gio.DBus.session, 'io.kleinia.SchedMgr', ROOT_PATH);
    return new Promise((resolve, reject) => {
        proxy.ListDomainsRemote((result, error) => {
            if (error) {
                reject(error);
                return;
            }
            const rows = Array.isArray(result?.[0]?.[0]) ? result[0] : result;
            resolve(rows.map(([path, kind, title]) => ({path, kind, title})));
        });
    });
}

function listStrategies(path) {
    const proxy = new PolicyProxy(Gio.DBus.session, 'io.kleinia.SchedMgr', path);
    return new Promise((resolve, reject) => {
        proxy.ListStrategiesRemote((result, error) => {
            if (error) {
                reject(error);
                return;
            }
            const rows = Array.isArray(result?.[0]?.[0]) ? result[0] : result;
            resolve(rows.map(([id, name, description]) => ({id, name, description})));
        });
    });
}

/** 自己管理 mock 进程：需要完整的启停控制来演练 daemon 重启 */
async function startMock() {
    const proc = Gio.Subprocess.new(
        [GLib.find_program_in_path('python3') ?? 'python3', MOCK_PATH],
        Gio.SubprocessFlags.STDOUT_SILENCE | Gio.SubprocessFlags.STDERR_SILENCE);
    await until(() => nameOwned(), 'mock claims io.kleinia.SchedMgr');
    return proc;
}
function stopMock(proc) {
    // gjs 的 GLib 命名空间没有暴露 SIGTERM 常量（undefined 会被 send_signal
    // 当成 0 = 空操作），这里用 POSIX 信号编号 15
    proc.send_signal(15);
    proc.wait(null);
    return until(() => !nameOwned(), 'bus name released after mock exit');
}

/** 菜单里的条目数：策略项 + 固定的设置项（分隔线不算条目） */
function menuEntries(entry) {
    const settings = entry.toggle.menu.children.at(-1)?.text === SETTINGS_ITEM ? 1 : 0;
    return entry.controller.items.length + settings;
}

async function main() {
    // 先注册 shell 桩 gresource：extension.js 的 resource:// 静态导入在模块
    // 加载时立即解析，桩必须先于 import 就位
    Gio.resources_register(Gio.resource_load(GLib.getenv('PROBE_GRESOURCE')));

    const settings = Gio.Settings.new('org.gnome.shell.extensions.schedmgr');
    settings.set_string('bus-type', 'session');
    settings.set_strv('hidden-resources', []);

    // 先拉起 mock（代理为“已在总线上的名字”创建时，gjs 1.90 的
    // makeProxyWrapper init 回调存在不派发的黑洞，名称晚于 watcher 出现
    // 才是受支持路径——与生产 shell 中的时序一致）
    let mock = await startMock();

    const extModule = await import(`file://${EXT_DIR}/extension.js`);
    const ext = new extModule.default({
        path: EXT_DIR,
        uuid: 'schedmgr@kleinia.io',
        metadata: {name: 'SchedMgr'},
        _settings: settings,
    });
    ext.enable();

    const indicator = ext._indicator;
    const cpuEntry = () => indicator._controllers.get('cpu');

    // ---- 开关集合 = ListDomains -----------------------------------------
    const domains = await listDomains();
    check(domains.length === 3, 'mock world lists three domains',
        JSON.stringify(domains));
    await until(() => indicator._controllers.size === domains.length &&
        cpuEntry()?.controller.items.length > 0, 'a toggle per domain is online');
    check(indicator.quickSettingsItems.length === domains.length,
        'one QuickMenuToggle per ListDomains entry',
        `${indicator.quickSettingsItems.length} toggles`);
    check(indicator.indicators.length === 0,
        'no panel icon while nothing needs attention');

    const cpuDomain = domains.find(domain => domain.kind === 'cpu');
    const cpuToggle = cpuEntry().toggle;
    check(cpuToggle.title === cpuDomain.title,
        'toggle title is the translated domain title', cpuToggle.title);
    check(cpuToggle.iconName === 'power-profile-balanced-symbolic',
        'cpu toggle uses the cpu icon', cpuToggle.iconName);

    // ---- 策略项：≤5 个显示名 + 固定的设置项 ------------------------------
    const strategies = await listStrategies(cpuDomain.path);
    const nameOf = id => strategies.find(s => s.id === id)?.name || id;
    const items = cpuEntry().controller.items.map(({item}) => item);
    check(items.length <= MAX_STRATEGY_ITEMS, 'at most five strategy items',
        `${items.length}`);
    check(items.length > 0, 'strategy items present');
    const labels = items.map(item => item.label.text);
    check(labels.every(text => strategies.some(s => (s.name || s.id) === text)),
        'every label matches a catalogue display name', JSON.stringify(labels));
    check(labels.every(text =>
        !strategies.some(s => s.id === text && s.name !== '')),
        'no bare loader id is shown while a display name exists',
        JSON.stringify(labels));
    check(labels.filter(text => text === nameOf('scx_agent')).length === 1,
        'current strategy appears once', JSON.stringify(labels));
    check(menuEntries(cpuEntry()) <= MAX_STRATEGY_ITEMS + 1,
        'menu has at most five strategy items plus the settings item',
        `${menuEntries(cpuEntry())} entries`);
    check(cpuToggle.menu.children.at(-1).text === SETTINGS_ITEM,
        'the last entry is the settings item',
        cpuToggle.menu.children.at(-1)?.text);
    const current = cpuEntry().controller.proxy.CurrentStrategy;
    check(cpuToggle.subtitle === nameOf(current),
        'subtitle is the current strategy display name', cpuToggle.subtitle);
    const checked = items.filter(item => item.ornament !== 0)
        .map(item => item.label.text);
    check(checked.length === 1 && checked[0] === nameOf(current),
        'only the current strategy carries the check mark',
        JSON.stringify(checked));

    // 说明只进无障碍名称，绝不做可见文字
    const described = items.filter(item =>
        strategies.some(s => s.description && item.accessibleName === s.description));
    check(described.length === items.length,
        'descriptions go to the accessible name only',
        `${described.length}/${items.length}`);

    // ---- 模式行与「切回自动」 -------------------------------------------
    // 菜单第一行是该域的模式/场景，与桌面应用、schedmgr status 同一措辞；
    // 自动模式在配置里开着且该域已被钉为手动时，策略项之后才有「切回自动」
    const modeItem = () => cpuEntry().controller._modeItem;
    const autoItem = () => cpuEntry().controller._autoItem;
    check(modeItem()?.text === 'manual',
        'the first menu line is the mode ("manual" while [Auto] Enable is off)',
        modeItem()?.text);
    check(cpuToggle.menu.children[0].children[0] === modeItem(),
        'the mode line sits above the strategy items');
    check(autoItem() === null,
        'no "Switch back to automatic" item while the automatic mode is off');

    poke('auto', 'on');
    poke('scene', 'game');
    poke('mode', 'cpu auto');
    await until(() => modeItem()?.text === 'auto · scene: game',
        'the mode line follows AutoEnabled + the scene feed', 10000);
    check(autoItem() === null,
        'no "Switch back to automatic" item while the domain is already auto');

    poke('mode', 'cpu manual');
    await until(() => autoItem() !== null,
        'pinning the domain adds the "Switch back to automatic" item', 10000);
    check(modeItem()?.text === 'manual', 'the mode line reads manual after a pin',
        modeItem()?.text);
    check(cpuToggle.menu.children.at(-1).text === SETTINGS_ITEM,
        'the settings item stays last with the auto item present',
        cpuToggle.menu.children.at(-1)?.text);
    autoItem().emit('activate', autoItem());
    await until(() => cpuEntry().controller.proxy.Mode === 'auto',
        'activating the item calls UseAuto on the daemon', 10000);
    await until(() => autoItem() === null,
        'the item disappears once the domain is automatic again', 10000);
    check(modeItem()?.text === 'auto · scene: game',
        'the mode line returns to auto + scene', modeItem()?.text);

    poke('auto', 'off');
    await until(() => modeItem()?.text === 'manual' && autoItem() === null,
        'turning the switch off drops the item and reads manual again', 10000);
    poke('scene', '-');
    poke('mode', 'cpu manual');

    // ---- hidden-resources：被隐藏的 kind 不显示开关 -----------------------
    settings.set_strv('hidden-resources', ['cache']);
    await until(() => indicator._controllers.size === domains.length - 1 &&
        !indicator._controllers.has('cache'),
        'hidden-resources removes the cache toggle');
    check(indicator.quickSettingsItems.length === domains.length - 1,
        'hidden toggle also leaves quickSettingsItems');
    settings.set_strv('hidden-resources', []);
    await until(() => indicator._controllers.size === domains.length,
        'clearing hidden-resources brings the toggle back');

    // ---- 错误分类：授权拒绝 -------------------------------------------
    const cpuPath = cpuDomain.path;
    const cpu = cpuEntry().controller;
    poke('deny-next', `${cpuPath} the polkit test refused`);
    cpu._apply(cpu._items[0].id);
    await until(() => cpuToggle.subtitle.startsWith('⚠ authorization denied: '),
        'denied apply shows the authorization-denied text', 15000);
    check(indicator.indicators.length === 1 && indicator._warning?.visible === true,
        'a failed apply raises the attention icon');
    check(cpu._items.every(({item}) => item.sensitive),
        'menu items usable again after the error');

    // ---- 提示图标：点击打开对应资源页 -----------------------------------
    let opened = null;
    indicator._openAttentionPage = () => {
        opened = indicator._attention.at(-1);
    };
    const icon = indicator._warning;
    check(icon.emit('button-press-event', null) === true,
        'the attention icon consumes its click');
    check(opened === 'cpu', 'the icon opens the failed domain page', String(opened));
    check(String(icon.gicon?.to_string?.() ?? icon.gicon)
        .includes('dialog-warning-symbolic'), 'the icon is the warning icon',
    String(icon.gicon));

    // ---- 打开过开关菜单即收起提示 --------------------------------------
    cpuToggle.menu.open();
    check(indicator._warning === null && icon.destroyed,
        'opening the toggle menu dismisses the attention icon');
    await until(() => !cpuToggle.subtitle.startsWith('⚠'),
        'a menu open clears the failure notice');

    // ---- 失败提示保持到下一次成功 -------------------------------------
    const failing = cpu._items[1].id;
    const other = cpu._items.find(({id}) => id !== cpu._items[0].id &&
        id !== failing)?.id;
    poke('fail-next', failing);
    cpu._apply(failing);
    await until(() => cpuToggle.subtitle.startsWith('⚠'),
        'injected apply failure is displayed');
    const persistMark = cpuToggle.subtitle;
    // 旧实现 4 秒即自动回落；提示保持超过该窗口才算“保持到下一次成功”
    await sleep(4500);
    check(cpuToggle.subtitle === persistMark,
        'failure notice persists (no auto-fade timer)', cpuToggle.subtitle);
    cpu._apply(other);
    await until(() => !cpuToggle.subtitle.startsWith('⚠'),
        'next successful strategy switch clears the failure');
    check(indicator._warning === null,
        'a successful switch also dismisses the attention icon');

    // ---- add-domain：新增资源类型同步增开关 ----------------------------
    poke('add-domain', 'gpu|GPU|gpx_share,nex_fq');
    cpuToggle.menu.open(); // 用户操作触发一次 ListDomains
    await until(() => indicator._controllers.size === 4,
        'the injected domain gets its own toggle');
    const gpuEntry = indicator._controllers.get('gpu');
    check(gpuEntry?.toggle.title === 'GPU',
        'the new toggle is titled by its domain title', gpuEntry?.toggle.title);
    check(gpuEntry?.toggle.iconName === 'application-x-executable-symbolic',
        'an unknown kind falls back to the generic icon',
        gpuEntry?.toggle.iconName);
    await until(() => gpuEntry.controller.items.length === 2,
        'the new domain lists its installed strategies');
    // gpx_share 在模拟目录里有显示名；nex_fq 哪个目录都没有 → 回退到加载器 id，
    // 这是唯一允许出现 id 的情况
    check(JSON.stringify(gpuEntry.controller.items.map(({item}) => item.label.text)) ===
        JSON.stringify(['Share by window', 'nex_fq']),
        'nameless strategies fall back to the loader id',
        JSON.stringify(gpuEntry.controller.items.map(({item}) => item.label.text)));
    check(menuEntries(gpuEntry) === 3,
        'the new toggle stays within five items plus the settings item',
        `${menuEntries(gpuEntry)} entries`);

    // ---- daemon 重启：名字消失 → 离线 → 重现 → 自动恢复 ----------------
    await stopMock(mock);
    await until(() => cpuEntry()?.controller.proxy == null &&
        cpuToggle.subtitle === OFFLINE, 'offline after daemon exit');
    check(indicator._warning === null && indicator._attention.length === 0,
        'attention state cleared while offline');
    mock = await startMock();
    await until(() => cpuEntry()?.controller.proxy != null &&
        cpuEntry().controller.items.length > 0,
        'cpu domain recovers after daemon restart (watcher kept)');
    check(cpuToggle.subtitle === nameOf('scx_agent'),
        'subtitle restored after restart', cpuToggle.subtitle);
    await until(() => indicator._controllers.size === 3,
        'the domain set is re-enumerated after restart');

    // ---- disable 之后：迟到的回调不得写已销毁的部件 --------------------
    const ioToggle = indicator._controllers.get('io').toggle;
    let postDestroyWrites = 0;
    const origSetHeader = ioToggle.menu.setHeader.bind(ioToggle.menu);
    ioToggle.menu.setHeader = (iconName, title, subtitle) => {
        if (ioToggle.destroyed)
            postDestroyWrites++;
        origSetHeader(iconName, title, subtitle);
    };
    poke('delay-next', `${cpuPath} 800`);
    cpu._apply(cpu._items[0].id); // 在途调用（800ms 后 mock 才应答）
    ext.disable();
    check(cpuToggle.destroyed && ioToggle.destroyed,
        'disable destroyed both toggles');
    check(indicator._service === null || indicator._service._watchId === 0,
        'disable released the name watcher');
    await sleep(1200); // mock 应答与信号都会在窗口内到达
    check(postDestroyWrites === 0,
        'no writes to destroyed toggles after disable',
        `${postDestroyWrites} writes`);

    mock.send_signal(15);
    mock.wait(null);
}

main()
    .then(() => {
        console.log(`\nindicator-test: ${passes} passed, ${failures} failed`);
    })
    .catch(e => {
        failures++;
        console.error(`indicator-test: FATAL ${e?.message ?? e}`);
    })
    .finally(() => {
        GLib.Source.remove(watchdog);
        loop.quit();
    });

loop.run();
System.exit(failures > 0 ? 1 : 0);
