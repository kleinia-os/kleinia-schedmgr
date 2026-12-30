#!/usr/bin/env gjs -m
// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// client-test.js — SchedMgr 扩展 DBus 客户端层端到端测试
//
// 由 run.sh 在私有 session 总线上启动，被测服务是仓库唯一一份模拟 daemon
// app/mock-schedmgrd.py（sim 语义与 C daemon 一致，注入接口 io.kleinia.Mock1）。
//
// 复用扩展同源的接口定义（../schedmgr@kleinia.io/dbus.js），覆盖扩展实际消费
// 的那部分契约：Manager1.ListDomains、Sched1 的五字段 ListStrategies、
// PreviousStrategy / LastChangedAt 的变更记账、ApplyStrategy / Stop / Restart、
// StrategyChanged / StrategyFailed 的顺序、属性缓存同步读与错误映射。
// 全绿 exit 0，任一失败 exit 1。

import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import System from 'system';

import {
    BUS_NAME, ROOT_PATH, ManagerProxy, PolicyProxy,
} from '../schedmgr@kleinia.io/dbus.js';

// 测试注入接口（app/mock-schedmgrd.py 独有）：PokeEvent(type, arg) 驱动
// 注入的失败，Mock1 还提供 DumpState 供人工排查
const MockProxy = Gio.DBusProxy.makeProxyWrapper(`
<node>
  <interface name="io.kleinia.Mock1">
    <method name="PokeEvent">
      <arg type="s" direction="in" name="type"/>
      <arg type="s" direction="in" name="arg"/>
    </method>
    <method name="DumpState">
      <arg type="s" direction="out" name="state"/>
    </method>
  </interface>
</node>`);

let failures = 0;
let passes = 0;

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

function errMatches(err, dbusName) {
    return errText(err).includes(dbusName);
}

/** 单出参方法的返回形状兼容（直接值 / [单值] 两种 gjs 形态） */
function unwrapSingle(result) {
    if (!Array.isArray(result))
        return result;
    if (result.length === 0)
        return undefined;
    if (Array.isArray(result[0]) && typeof result[0]?.[0] !== 'string')
        return result[0];
    return result;
}

/** 等待总线名出现，返回连接 */
function waitName(timeoutMs = 10000) {
    return new Promise((resolve, reject) => {
        const watchId = Gio.bus_watch_name(
            Gio.BusType.SESSION, BUS_NAME, Gio.BusNameWatcherFlags.NONE,
            (conn, name, owner) => {
                cleanup();
                resolve({conn, owner});
            },
            () => {});
        const timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
            cleanup();
            reject(new Error(`timeout waiting for ${BUS_NAME} on the session bus`));
            return GLib.SOURCE_REMOVE;
        });
        function cleanup() {
            Gio.bus_unwatch_name(watchId);
            GLib.Source.remove(timerId);
        }
    });
}

function mkProxy(ProxyClass, conn, path, timeoutMs = 5000) {
    return new Promise((resolve, reject) => {
        const timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
            reject(new Error(`proxy init timeout: ${path}`));
            return GLib.SOURCE_REMOVE;
        });
        new ProxyClass(conn, BUS_NAME, path, (proxy, error) => {
            GLib.Source.remove(timerId);
            if (error)
                reject(error);
            else
                resolve(proxy);
        });
    });
}

/** 异步调用代理方法 */
function remote(proxy, method, ...args) {
    return new Promise((resolve, reject) => {
        try {
            proxy[`${method}Remote`](...args, (result, error) => {
                if (error)
                    reject(error);
                else
                    resolve(result);
            });
        } catch (e) {
            reject(e);
        }
    });
}

/** 订阅一个 DBus 信号一次，resolve 信号参数数组 */
function onceSignal(proxy, name, timeoutMs = 5000) {
    return new Promise((resolve, reject) => {
        const id = proxy.connectSignal(name, (p, owner, args) => {
            cleanup();
            resolve(args);
        });
        const timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
            cleanup();
            reject(new Error(`timeout waiting for signal ${name}`));
            return GLib.SOURCE_REMOVE;
        });
        function cleanup() {
            proxy.disconnectSignal(id);
            GLib.Source.remove(timerId);
        }
    });
}

/** 由 g-properties-changed 驱动地等待属性缓存满足谓词（不轮询） */
function waitForProp(proxy, name, pred, timeoutMs = 5000) {
    return new Promise((resolve, reject) => {
        if (pred(proxy[name])) {
            resolve();
            return;
        }
        const handlerId = proxy.connect('g-properties-changed', () => {
            if (pred(proxy[name])) {
                cleanup();
                resolve();
            }
        });
        const timerId = GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => {
            cleanup();
            reject(new Error(`timeout waiting for property ${name}`));
            return GLib.SOURCE_REMOVE;
        });
        function cleanup() {
            proxy.disconnect(handlerId);
            GLib.Source.remove(timerId);
        }
    });
}

async function main() {
    check(GLib.getenv('DBUS_SESSION_BUS_ADDRESS') !== null,
        'session bus address present');

    const {conn} = await waitName();
    check(true, `bus name ${BUS_NAME} appeared`);

    // ---- Manager1 -------------------------------------------------------
    const manager = await mkProxy(ManagerProxy, conn, ROOT_PATH);
    check(manager.Version === 1, 'Manager.Version == 1');
    check(manager.Backend === 'sim', 'Manager.Backend == sim',
        `got ${manager.Backend}`);
    check(typeof manager.KernelRelease === 'string' && manager.KernelRelease.length > 0,
        'Manager.KernelRelease non-empty');

    const domains = unwrapSingle(await remote(manager, 'ListDomains'))
        .map(([path, kind, title]) => ({path, kind, title}));
    check(domains.length === 3, 'ListDomains lists three domains',
        JSON.stringify(domains));
    check(JSON.stringify(domains.map(d => d.kind)) ===
        JSON.stringify(['cpu', 'cache', 'io']),
        'ListDomains order is cpu, cache, io', JSON.stringify(domains));
    check(domains.every(d => d.path.startsWith(`${ROOT_PATH}/`)),
        'domain object paths live under the root object',
        JSON.stringify(domains.map(d => d.path)));
    check(domains.every(d => d.title.length > 0),
        'every domain carries a title msgid',
        JSON.stringify(domains.map(d => d.title)));
    const cpuPath = domains.find(d => d.kind === 'cpu').path;

    // ---- Cpu 域 ----------------------------------------------------------
    const cpu = await mkProxy(PolicyProxy, conn, cpuPath);
    check(cpu.CurrentStrategy === 'scx_agent',
        'Cpu.CurrentStrategy is the prototype world strategy',
        `got ${JSON.stringify(cpu.CurrentStrategy)}`);
    check(cpu.PreviousStrategy === 'scx_bpfland',
        'Cpu.PreviousStrategy records the strategy before the last change',
        `got ${cpu.PreviousStrategy}`);
    const ageSeconds = Math.floor(Date.now() / 1000) - Number(cpu.LastChangedAt);
    check(Number(cpu.LastChangedAt) > 0 && ageSeconds > 600 && ageSeconds < 1200,
        'Cpu.LastChangedAt is roughly fourteen minutes old',
        `age ${ageSeconds}s`);
    check(cpu.Available === true, 'Cpu.Available == true');

    const cpuStrats = unwrapSingle(await remote(cpu, 'ListStrategies'));
    const cpuIds = cpuStrats.map(row => row[0]);
    check(cpuStrats.every(row => row.length === 5),
        'ListStrategies rows carry five fields',
        JSON.stringify(cpuStrats[0]));
    check(['none', 'scx_agent', 'scx_lavd'].every(id => cpuIds.includes(id)),
        'Cpu.ListStrategies lists the catalogue entries', `got ${cpuIds}`);
    const cpuNone = cpuStrats.find(([id]) => id === 'none');
    check(cpuNone[1] === 'System default' && cpuNone[2].includes('EEVDF'),
        'the none entry ships a display name and a description',
        JSON.stringify(cpuNone));
    check(cpuStrats.find(([id]) => id === 'scx_lavd')[1] === 'Fewer stalls',
        'display names come from the catalogue',
        cpuStrats.find(([id]) => id === 'scx_lavd')?.[1]);

    // Apply：信号 + 属性缓存 + 变更记账
    const changedAtBefore = Number(cpu.LastChangedAt);
    const evChanged = onceSignal(cpu, 'StrategyChanged');
    await remote(cpu, 'ApplyStrategy', 'scx_lavd');
    const [sigStrategy, sigParams] = await evChanged;
    check(sigStrategy === 'scx_lavd', 'StrategyChanged.strategy == scx_lavd',
        `got ${sigStrategy}`);
    check(Array.isArray(sigParams) && sigParams.length === 0,
        'StrategyChanged.params == []');
    await waitForProp(cpu, 'CurrentStrategy', v => v === 'scx_lavd');
    check(cpu.CurrentStrategy === 'scx_lavd',
        'Cpu.CurrentStrategy cache == scx_lavd');
    check(cpu.PreviousStrategy === 'scx_agent',
        'a successful apply moves the old strategy to PreviousStrategy',
        `got ${cpu.PreviousStrategy}`);
    check(Number(cpu.LastChangedAt) >= changedAtBefore,
        'a successful apply stamps LastChangedAt',
        `${cpu.LastChangedAt} vs ${changedAtBefore}`);

    // 错误路径：NoSuchStrategy，状态不变
    try {
        await remote(cpu, 'ApplyStrategy', 'bogus');
        check(false, 'ApplyStrategy(bogus) raises NoSuchStrategy');
    } catch (e) {
        check(errMatches(e, 'NoSuchStrategy'),
            'ApplyStrategy(bogus) raises NoSuchStrategy', errText(e));
    }
    check(cpu.CurrentStrategy === 'scx_lavd' && cpu.PreviousStrategy === 'scx_agent',
        'state and bookkeeping unchanged after error');

    // 错误路径：注入的下一次失败 → StrategyFailed + 状态回滚（失败不改记账）
    const mock = await mkProxy(MockProxy, conn, ROOT_PATH);
    await remote(mock, 'PokeEvent', 'fail-next', 'scx_cake');
    const evFailed = onceSignal(cpu, 'StrategyFailed');
    try {
        await remote(cpu, 'ApplyStrategy', 'scx_cake');
        check(false, 'failing ApplyStrategy raises error');
    } catch (e) {
        check(errMatches(e, 'Failed'), 'failing ApplyStrategy raises Failed',
            errText(e));
    }
    const [failStrategy, failReason] = await evFailed;
    check(failStrategy === 'scx_cake', 'StrategyFailed.strategy == scx_cake');
    check(failReason.includes('simulated confirmation failure'),
        'StrategyFailed.reason forwarded', `got ${failReason}`);
    check(cpu.CurrentStrategy === 'scx_lavd', 'CurrentStrategy unchanged after StrategyFailed');
    check(cpu.PreviousStrategy === 'scx_agent',
        'a failed apply leaves PreviousStrategy alone',
        `got ${cpu.PreviousStrategy}`);

    // Stop / Restart：daemon 的 sim 语义——空闲时 Stop 同样成功并重发信号
    await remote(cpu, 'StopStrategy');
    await waitForProp(cpu, 'CurrentStrategy', v => v === '');
    check(cpu.CurrentStrategy === '', 'StopStrategy → CurrentStrategy == ""');
    const evIdleStop = onceSignal(cpu, 'StrategyChanged');
    await remote(cpu, 'StopStrategy');
    await evIdleStop;
    check(true, 'idle StopStrategy succeeds and re-emits StrategyChanged');
    await remote(cpu, 'RestartStrategy');
    await waitForProp(cpu, 'CurrentStrategy', v => v === 'scx_lavd');
    check(cpu.CurrentStrategy === 'scx_lavd', 'RestartStrategy restores scx_lavd');

    // 带参数 apply（仅 Cpu 域有意义）
    await remote(cpu, 'ApplyStrategyWithParams', 'scx_agent', ['-v', '--test']);
    await waitForProp(cpu, 'CurrentStrategy', v => v === 'scx_agent');
    check(cpu.CurrentStrategy === 'scx_agent',
        'ApplyStrategyWithParams → CurrentStrategy == scx_agent');
    check(JSON.stringify(cpu.CurrentParams) === JSON.stringify(['-v', '--test']),
        'CurrentParams cache == ["-v","--test"]',
        `got ${JSON.stringify(cpu.CurrentParams)}`);

    // ---- 切换失败回滚：恢复信号在前、失败信号在后 ------------------------
    // 有策略在运行时，daemon 先发 StrategyChanged(原策略)（恢复），再发
    // StrategyFailed（失败）；客户端在非空 StrategyChanged 上清失败提示，
    // 这个顺序保证失败提示不被恢复信号抹掉。
    {
        const order = [];
        const idChanged = cpu.connectSignal('StrategyChanged',
            (p, _o, args) => order.push(['StrategyChanged', args[0]]));
        const idFailed = cpu.connectSignal('StrategyFailed',
            (p, _o, args) => order.push(['StrategyFailed', args[0]]));
        await remote(mock, 'PokeEvent', 'fail-switch', `${cpuPath} *`);
        let switchError = null;
        try {
            await remote(cpu, 'ApplyStrategy', 'scx_cake');
        } catch (e) {
            switchError = e;
        }
        await new Promise(res => GLib.timeout_add(
            GLib.PRIORITY_DEFAULT, 300, () => {
                res();
                return GLib.SOURCE_REMOVE;
            }));
        cpu.disconnectSignal(idChanged);
        cpu.disconnectSignal(idFailed);
        check(switchError !== null, 'failing switch raises an error');
        check(errText(switchError).includes("previous strategy 'scx_agent' was restored"),
            'switch error merges the rollback outcome', errText(switchError));
        check(order.length >= 2 &&
                order[0][0] === 'StrategyChanged' &&
                order[0][1] === 'scx_agent' &&
                order[1][0] === 'StrategyFailed' &&
                order[1][1] === 'scx_cake',
            'restoration StrategyChanged precedes StrategyFailed',
            JSON.stringify(order));
        check(cpu.CurrentStrategy === 'scx_agent',
            'CurrentStrategy cache is the restored strategy',
            `got ${cpu.CurrentStrategy}`);
        check(cpu.PreviousStrategy === 'scx_lavd',
            'the failed switch leaves the bookkeeping untouched',
            `got ${cpu.PreviousStrategy}`);
        check(String(cpu.StatusMessage ?? '').includes('running again'),
            'StatusMessage reports the restoration', `got ${cpu.StatusMessage}`);
        // 收尾：一次成功操作清掉失败提示（daemon 同语义）
        await remote(cpu, 'ApplyStrategy', 'scx_lavd');
        await waitForProp(cpu, 'StatusMessage', v => v === '');
        check(cpu.StatusMessage === '', 'a successful apply clears the failure notice');
    }

    // ---- 自动模式：Mode / ModeChanged / UseAuto / AutoEnabled / Scene -----
    // mock 与 sim 后端默认一致：AutoEnabled=false、Scene=""、三域 manual；
    // auto 态靠 Mock1 的 auto / scene / mode 注入构造
    {
        check(manager.AutoEnabled === false,
            'Manager.AutoEnabled == false by default (sim)',
            `got ${manager.AutoEnabled}`);
        check(manager.Scene === '',
            'Manager.Scene == "" while no scene is reported',
            `got ${JSON.stringify(manager.Scene)}`);
        check(cpu.Mode === 'manual',
            'Cpu.Mode == manual while the automatic mode is off',
            `got ${cpu.Mode}`);
        try {
            await remote(cpu, 'UseAuto');
            check(false, 'UseAuto is refused while [Auto] Enable is off');
        } catch (e) {
            check(errMatches(e, 'NotSupported') &&
                errText(e).includes('[Auto] Enable=false'),
                'UseAuto is refused while [Auto] Enable is off', errText(e));
        }
        check(cpu.Mode === 'manual',
            'a refused UseAuto leaves Mode alone', `got ${cpu.Mode}`);

        const propsAuto = waitForProp(manager, 'AutoEnabled', v => v === true);
        await remote(mock, 'PokeEvent', 'auto', 'on');
        await propsAuto;
        check(manager.AutoEnabled === true,
            'AutoEnabled follows PropertiesChanged from the daemon');
        check(cpu.Mode === 'manual',
            'turning the switch on does not make a pinned domain automatic',
            `got ${cpu.Mode}`);

        const propsScene = waitForProp(manager, 'Scene', v => v === 'game');
        await remote(mock, 'PokeEvent', 'scene', 'game');
        await propsScene;
        check(manager.Scene === 'game', 'Manager.Scene follows the scene feed',
            `got ${JSON.stringify(manager.Scene)}`);

        // ModeChanged 先于 PropertiesChanged(Mode)：先等信号，再对缓存断言
        const evMode = onceSignal(cpu, 'ModeChanged');
        await remote(mock, 'PokeEvent', 'mode', 'cpu auto');
        const [modeArg] = await evMode;
        check(modeArg === 'auto', 'ModeChanged reports the new mode',
            `got ${modeArg}`);
        await waitForProp(cpu, 'Mode', v => v === 'auto');
        check(cpu.Mode === 'auto', 'Cpu.Mode cache == auto', `got ${cpu.Mode}`);

        // 显式切换把域钉回手动（daemon 的 pin 语义）
        const evPinned = onceSignal(cpu, 'ModeChanged');
        await remote(cpu, 'ApplyStrategy', 'scx_lavd');
        const [pinned] = await evPinned;
        check(pinned === 'manual', 'an explicit apply pins the domain to manual',
            `got ${pinned}`);

        // UseAuto 把域交还给映射表
        const evAuto = onceSignal(cpu, 'ModeChanged');
        await remote(cpu, 'UseAuto');
        const [autoArg] = await evAuto;
        check(autoArg === 'auto', 'UseAuto reports ModeChanged(auto)',
            `got ${autoArg}`);
        await waitForProp(cpu, 'Mode', v => v === 'auto');
        check(cpu.Mode === 'auto', 'UseAuto switches the domain to auto',
            `got ${cpu.Mode}`);

        // 关掉总开关：报告值回到 manual，并照发 ModeChanged
        const evOff = onceSignal(cpu, 'ModeChanged');
        const propsOff = waitForProp(manager, 'AutoEnabled', v => v === false);
        await remote(mock, 'PokeEvent', 'auto', 'off');
        const [offArg] = await evOff;
        await propsOff;
        check(offArg === 'manual' && cpu.Mode === 'manual',
            'turning the switch off reports manual again',
            `${offArg} / ${cpu.Mode}`);
        // 收尾：场景清空、域停在手动，与 mock 默认世界一致
        await remote(mock, 'PokeEvent', 'scene', '-');
        await waitForProp(manager, 'Scene', v => v === '');
        await remote(mock, 'PokeEvent', 'mode', 'cpu manual');
        await waitForProp(cpu, 'Mode', v => v === 'manual');
        check(cpu.Mode === 'manual', 'the world is back on the manual mode',
            `got ${cpu.Mode}`);
    }

    // ---- Cache 域 --------------------------------------------------------
    const cachePath = domains.find(d => d.kind === 'cache').path;
    const cache = await mkProxy(PolicyProxy, conn, cachePath);
    check(cache.Available === true, 'Cache.Available == true (sim)');
    const cacheStrats = unwrapSingle(await remote(cache, 'ListStrategies'));
    const cacheIds = cacheStrats.map(([id]) => id);
    check(['cax_mru', 'cax_lhd', 'cax_s3fifo'].every(id => cacheIds.includes(id)),
        'Cache.ListStrategies == the catalogue set', `got ${cacheIds}`);
    check(cacheStrats.every(row => row.length === 5),
        'Cache.ListStrategies rows carry five fields');
    await remote(cache, 'ApplyStrategy', 'cax_lhd');
    await waitForProp(cache, 'CurrentStrategy', v => v === 'cax_lhd');
    check(cache.CurrentStrategy === 'cax_lhd', 'Cache apply cax_lhd OK');
    await remote(cache, 'ApplyStrategyWithParams', 'cax_mru', ['-x']);
    await waitForProp(cache, 'CurrentStrategy', v => v === 'cax_mru');
    check(JSON.stringify(cache.CurrentParams) === JSON.stringify(['-x']),
        'Cache records ApplyStrategyWithParams args', `got ${cache.CurrentParams}`);
    // 加载器域接受 ApplyStrategy("none")：空闲停止语义，信号照发
    const evCacheNone = onceSignal(cache, 'StrategyChanged');
    await remote(cache, 'ApplyStrategy', 'none');
    const [cacheNoneName] = await evCacheNone;
    check(cacheNoneName === '', 'cache ApplyStrategy(none) → StrategyChanged("")');
    await waitForProp(cache, 'CurrentStrategy', v => v === '');
    check(cache.CurrentStrategy === '', 'cache ApplyStrategy(none) clears the state');

    // ---- Io 全局（iox 策略域）--------------------------------------------
    const ioPath = domains.find(d => d.kind === 'io').path;
    const ioGlobal = await mkProxy(PolicyProxy, conn, ioPath);
    check(ioGlobal.Available === true, 'global Io.Available == true (iox domain)');
    const ioStrats = unwrapSingle(await remote(ioGlobal, 'ListStrategies'));
    const ioIds = ioStrats.map(([id]) => id);
    check(['none', 'iox_fifo', 'iox_wedf', 'iox_merge'].every(id => ioIds.includes(id)),
        'global Io.ListStrategies has the iox set plus none', `got ${ioIds}`);
    const evIox = onceSignal(ioGlobal, 'StrategyChanged');
    await remote(ioGlobal, 'ApplyStrategy', 'iox_wedf');
    const [ioxApplied] = await evIox;
    check(ioxApplied === 'iox_wedf', 'global Io StrategyChanged == iox_wedf');
    await waitForProp(ioGlobal, 'CurrentStrategy', v => v === 'iox_wedf');
    check(ioGlobal.CurrentStrategy === 'iox_wedf', 'global Io cache == iox_wedf');
    await remote(ioGlobal, 'StopStrategy');
    await waitForProp(ioGlobal, 'CurrentStrategy', v => v === '');
    check(ioGlobal.CurrentStrategy === '', 'global Io StopStrategy → ""');
    try {
        await remote(ioGlobal, 'ApplyStrategy', 'iox_bogus');
        check(false, 'global Io ApplyStrategy(bogus) raises NoSuchStrategy');
    } catch (e) {
        check(errMatches(e, 'NoSuchStrategy'),
            'global Io ApplyStrategy(bogus) raises NoSuchStrategy', errText(e));
    }

    console.log(`\nclient-test: ${passes} passed, ${failures} failed`);
}

const loop = new GLib.MainLoop(null, false);
let exitCode = 1;

// 兜底看门狗：只退出主循环；System.exit 统一在 loop.run() 返回后执行一次
const watchdog = GLib.timeout_add_seconds(GLib.PRIORITY_DEFAULT, 120, () => {
    console.error('client-test: WATCHDOG timeout');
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
        console.error(`client-test: FATAL ${errText(e)}`);
    })
    .finally(() => {
        GLib.Source.remove(watchdog);
        loop.quit();
    });

loop.run();
System.exit(exitCode);
