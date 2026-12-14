#!/usr/bin/env gjs -m
// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// indicator-test.js — 扩展指示器（extension.js）的行为回归，跑在 run.sh
// 准备的私有 session 总线上，被测服务是仓库唯一一份模拟 daemon
// app/mock-schedmgrd.py（本测试自己拉起/停止它，以便演练 daemon 重启）。
//
// 覆盖：
//   * daemon 退出后总线名消失、重新出现时指示器自动恢复（名称监听保持，
//     不因 vanished 永久注销）；
//   * 失败提示保持到下一次成功（无自动回落定时器），非空策略切换清除；
//   * 授权拒绝与操作在途的错误分类文案；
//   * disable 之后再到达的回调不写入已销毁的部件。
//
// 通过 shell-stubs.gresource.xml 编译出的桩模块加载 extension.js（运行环境
// 等效 GNOME Shell 的 resource:// 布局；gettext 未绑定域，断言使用英文
// msgid）。本文件由 run.sh 调起：run.sh 自动发现 Mutter typelib（gi://Meta）
// 并经 GI_TYPELIB_PATH 提供给 gjs，找不到时整个 run.sh 以失败退出并给出
// 安装指引，本文件不运行；宿主环境就绪时全绿 rc=0，任一失败 rc=1。

import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import System from 'system';

const EXT_DIR = GLib.getenv('PROBE_EXT_DIR');
const MOCK_PATH = GLib.getenv('MOCK_PATH');
const CPU_PATH = '/io/kleinia/SchedMgr/Cpu';
const OFFLINE = 'service offline';
const NOT_AUTHORIZED_PREFIX = '⚠ authorization denied: ';
const BUSY_PREFIX = '⚠ another strategy operation is in progress;';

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
const watchdog = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 90, () => {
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
        'io.kleinia.SchedMgr', '/io/kleinia/SchedMgr', 'io.kleinia.Mock1',
        'PokeEvent', new GLib.Variant('(ss)', [type, arg]), null,
        Gio.DBusCallFlags.NONE, 2000, null);
}

/** 自己管理 mock 进程：客户端测试的 mock 由 run.sh 拥有，这里需要完整
 * 的启停控制来演练 daemon 重启。 */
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

async function main() {
    // 先注册 shell 桩 gresource：extension.js 的 resource:// 静态导入在模块
    // 加载时立即解析，桩必须先于 import 就位
    Gio.resources_register(Gio.resource_load(GLib.getenv('PROBE_GRESOURCE')));

    const settings = Gio.Settings.new('org.gnome.shell.extensions.schedmgr');
    settings.set_string('bus-type', 'session');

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
    const cpu = indicator._cpuController;
    const io = indicator._ioController;

    // ---- 初始在线 ------------------------------------------------------
    await until(() => cpu._proxy !== null && cpu._items.length > 0,
        'cpu domain online');
    await until(() => io._devices.size === 3, 'three sim devices listed');
    check(cpu._toggle.subtitle === 'none', 'cpu subtitle none while idle',
        cpu._toggle.subtitle);
    check(cpu._toggle.menu.header.subtitle === 'none',
        'menu header mirrors the subtitle');

    // ---- 错误分类：授权拒绝 -------------------------------------------
    poke('deny-next', `${CPU_PATH} the polkit test refused`);
    cpu._apply('scx_central');
    await until(() => cpu._toggle.subtitle.startsWith(NOT_AUTHORIZED_PREFIX),
        'denied apply shows the authorization-denied text');
    check(cpu._failItem !== null &&
        cpu._failItem.label.text.startsWith('authorization denied:'),
        'failure menu item carries the denied reason',
        cpu._failItem?.label.text);
    check(cpu._items.every(({item}) => item.sensitive),
        'menu items usable again after the error');

    // ---- 错误分类：操作在途 -------------------------------------------
    poke('busy-next', CPU_PATH);
    cpu._apply('scx_central');
    await until(() => cpu._toggle.subtitle.startsWith(BUSY_PREFIX),
        'in-flight rejection shows the busy text');
    check(cpu._toggle.subtitle.includes('another strategy operation'),
        'busy text names the in-progress condition', cpu._toggle.subtitle);

    // ---- 失败提示保持到下一次成功 -------------------------------------
    poke('fail-next', 'scx_central');
    cpu._apply('scx_central');
    await until(() => cpu._toggle.subtitle.startsWith('⚠ simulated'),
        'injected apply failure is displayed');
    const persistMark = cpu._toggle.subtitle;
    // 旧实现 4 秒即自动回落；提示保持超过该窗口才算"保持到下一次成功"
    await sleep(4500);
    check(cpu._toggle.subtitle === persistMark,
        'failure notice persists (no auto-fade timer)', cpu._toggle.subtitle);
    cpu._apply('scx_simple');
    await until(() => !cpu._toggle.subtitle.startsWith('⚠'),
        'next successful strategy switch clears the failure');
    await until(() => cpu._toggle.subtitle === 'scx_simple',
        'subtitle shows the running strategy after success',
        cpu._toggle.subtitle);

    // ---- 切换失败回滚：恢复信号先行，失败提示存活（不被恢复信号抹掉）----
    // fail-switch 复刻 daemon 的回滚顺序：StrategyChanged(原策略) →
    // StrategyFailed(合并原因)。DomainController 只在非空 StrategyChanged
    // 上清失败提示，因此这里断言：失败提示出现、菜单项挂着原因、且原因里
    // 带有恢复说明（原策略重新运行）。
    poke('fail-switch', `${CPU_PATH} *`);
    cpu._apply('scx_central');
    await until(() => cpu._toggle.subtitle.startsWith('⚠') &&
            cpu._toggle.subtitle.includes("previous strategy 'scx_simple' was restored"),
        'switch-failure notice carries the restoration outcome',
        cpu._toggle.subtitle);
    await until(() => cpu._failItem !== null &&
            cpu._failItem.label.text.includes('Caused by: Invalid argument'),
        'failure menu item quotes the loader lines',
        cpu._failItem?.label.text);
    check(cpu._proxy?.CurrentStrategy === 'scx_simple',
        'restored strategy is reflected in the property cache',
        cpu._proxy?.CurrentStrategy);
    // 下一次成功操作清掉失败提示，副标题回到正在运行的策略
    cpu._apply('scx_simple');
    await until(() => !cpu._toggle.subtitle.startsWith('⚠') &&
            cpu._toggle.subtitle === 'scx_simple',
        'next success clears the rollback failure notice',
        cpu._toggle.subtitle);

    // ---- daemon 重启：名字消失 → offline → 重现 → 自动恢复 ------------
    await stopMock(mock);
    await until(() => cpu._proxy === null &&
        cpu._toggle.subtitle === OFFLINE,
        'offline after daemon exit');
    check(io._toggle.subtitle === OFFLINE, 'io toggle offline as well',
        io._toggle.subtitle);
    mock = await startMock();
    await until(() => cpu._proxy !== null && cpu._items.length > 0,
        'cpu domain recovers after daemon restart (watcher kept)');
    check(cpu._toggle.subtitle === 'none',
        'cpu subtitle restored after restart', cpu._toggle.subtitle);
    await until(() => io._devices.size === 3, 'devices rebuilt after restart');

    // ---- disable 之后：迟到的回调不得写已销毁的部件 --------------------
    const ioToggle = io._toggle;
    let postDestroyWrites = 0;
    const origSetHeader = ioToggle.menu.setHeader.bind(ioToggle.menu);
    ioToggle.menu.setHeader = (icon, title, subtitle) => {
        if (ioToggle.destroyed)
            postDestroyWrites++;
        origSetHeader(icon, title, subtitle);
    };
    poke('delay-next', `${CPU_PATH} 800`);
    cpu._apply('scx_agent');   // 在途调用（800ms 后 mock 才应答）
    ext.disable();
    check(cpu._toggle.destroyed && ioToggle.destroyed,
        'disable destroyed both toggles');
    check(indicator._service === null || indicator._service._watchId === 0,
        'disable released the name watcher');
    await sleep(1200);   // mock 应答与信号都会在窗口内到达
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
