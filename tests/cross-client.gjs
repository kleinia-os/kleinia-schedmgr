#!/usr/bin/env gjs -m
// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// 交叉验证：扩展端 dbus.js 的代理定义（XML/wrapper）+ 原始 DBus 调用
// → 对接真实 C schedmgrd（--backend=sim，会话总线）。
// 由 tests/e2e-sim.sh 在私有总线上随 daemon 一起调用。
// 前置：schedmgrd --session --backend=sim 已在同一会话总线上运行。
// 注：gjs 的 *Remote 方法必须传回调（无回调返回 undefined，不是 Promise），
//     回调 result 为 out 参数数组（单出参即 [value]）——探针实测。
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import {
    BUS_NAME, ROOT_PATH, cpuPath, cachePath, ioPath, ioDevicePath,
    ManagerProxy, PolicyProxy, IoListProxy,
} from '../extension/schedmgr@kleinia.io/dbus.js';

const loop = GLib.MainLoop.new(null, false);
let pass = 0, fail = 0;
const ok = (cond, msg) => {
    if (cond) { pass++; print(`ok:   ${msg}`); }
    else { fail++; print(`FAIL: ${msg}`); }
};
const sleep = ms => new Promise(r =>
    GLib.timeout_add(GLib.PRIORITY_DEFAULT, ms, () => { r(); return GLib.SOURCE_REMOVE; }));
const bus = Gio.DBus.session;

/** 包装 *Remote 回调风格为 Promise；resolve 值为 out 参数数组 */
const call = (obj, method, ...args) => new Promise((res, rej) => {
    obj[`${method}Remote`](...args, (result, error) => (error ? rej(error) : res(result)));
});

const initProxy = (Ctor, path) => new Promise((res, rej) => {
    new Ctor(bus, BUS_NAME, path, (proxy, err) => (err ? rej(err) : res(proxy)));
});

const waitSignal = (iface, name, timeoutMs = 3000) =>
    new Promise(res => {
        const id = bus.signal_subscribe(BUS_NAME, iface, name, null, null,
            Gio.DBusSignalFlags.NONE, (conn, sender, path, ifaceName, signalName, params) => {
                bus.signal_unsubscribe(id);
                res(params.deepUnpack());
            });
        GLib.timeout_add(GLib.PRIORITY_DEFAULT, timeoutMs, () => { res(null); return GLib.SOURCE_REMOVE; });
    });

const errName = e => {
    try {
        const rn = Gio.DBusError.get_remote_error(e);
        return rn ?? String(e);
    } catch { return String(e); }
};

const hotplug = (action, dev) => bus.call_sync(BUS_NAME, ROOT_PATH, 'io.kleinia.Sim1',
    'Hotplug', GLib.Variant.new('(ss)', [action, dev]), null,
    Gio.DBusCallFlags.NONE, -1, null);

/** raw property read; the extension proxies do not cache the newer
 *  properties, and their values are what this test asserts on */
const prop = (path, iface, name) => bus.call_sync(BUS_NAME, path,
    'org.freedesktop.DBus.Properties', 'Get',
    GLib.Variant.new('(ss)', [iface, name]), null,
    Gio.DBusCallFlags.NONE, -1, null).recursiveUnpack()[0];
const callRaw = (path, iface, method, params = null) => bus.call_sync(BUS_NAME,
    path, iface, method, params, null, Gio.DBusCallFlags.NONE, -1, null);

async function main() {
    // 1) Manager1（扩展代理路径）
    const mgr = await initProxy(ManagerProxy, ROOT_PATH);
    ok(mgr.Version === 1, `Manager1.Version == 1 (got ${mgr.Version})`);
    ok(mgr.Backend === 'sim', `Manager1.Backend == sim (got ${mgr.Backend})`);

    // 2) CPU 域策略发现（EEVDF + scx_* 命名）
    const cpu = await initProxy(PolicyProxy, cpuPath());
    const strategies = (await call(cpu, 'ListStrategies'))[0];
    const names = strategies.map(sd => sd[0]);
    ok(names.includes('none'), `cpu strategies include none (${JSON.stringify(names)})`);
    ok(names.includes('scx_agent') && names.includes('scx_central'), 'cpu strategies include scx_agent/scx_central');
    const noneDesc = strategies.find(sd => sd[0] === 'none')[2];
    // 只依赖策略名与描述的存在性（描述文案可翻译，不作为断言依据）
    ok(typeof noneDesc === 'string' && noneDesc.length > 0, `none has a non-empty description ("${noneDesc}")`);

    // 2b) 五元组与目录元数据（显示名/说明/适合用途/分组）
    ok(strategies.every(sd => sd.length === 5),
        `ListStrategies returns (id, name, description, suited, group) tuples`);
    const agent = strategies.find(sd => sd[0] === 'scx_agent');
    ok(agent && agent[1] === 'System agents first' && agent[3] === 'Agents' && agent[4] === 'Desktop',
        `scx_agent metadata (${JSON.stringify(agent)})`);
    const simple = strategies.find(sd => sd[0] === 'scx_simple');
    ok(simple && simple[1] === '' && simple[4] === '',
        `unregistered catalog entry keeps empty metadata (${JSON.stringify(simple)})`);

    // 2c) Manager1.ListDomains 的显示顺序与标题 msgid
    const domains = callRaw(ROOT_PATH, 'io.kleinia.Manager1', 'ListDomains')
        .deepUnpack()[0];
    ok(domains.length === 3 &&
        domains[0][1] === 'cpu' && domains[0][2] === 'CPU' &&
        domains[1][1] === 'cache' && domains[1][2] === 'Page Cache' &&
        domains[2][1] === 'io' && domains[2][2] === 'Disk',
        `ListDomains order/titles (${JSON.stringify(domains)})`);

    // 3) 带参应用 + StrategyChanged + 属性缓存
    const sigP = waitSignal('io.kleinia.Sched1', 'StrategyChanged');
    await call(cpu, 'ApplyStrategyWithParams', 'scx_simple', ['-v']);
    const sig = await sigP;
    ok(sig !== null && sig[0] === 'scx_simple', `StrategyChanged == scx_simple (got ${JSON.stringify(sig)})`);
    await sleep(300);
    ok(cpu.CurrentStrategy === 'scx_simple', `cached CurrentStrategy == scx_simple (got '${cpu.CurrentStrategy}')`);

    // 3b) 变更历史：一次成功切换后，PreviousStrategy 是切换前生效的策略
    const beforeApply = prop(cpuPath(), 'io.kleinia.Sched1', 'CurrentStrategy');
    await call(cpu, 'ApplyStrategy', 'scx_agent');
    await sleep(300);
    const previous = prop(cpuPath(), 'io.kleinia.Sched1', 'PreviousStrategy');
    ok(previous === beforeApply,
        `PreviousStrategy == '${beforeApply}' (got '${previous}')`);
    const changedAt = prop(cpuPath(), 'io.kleinia.Sched1', 'LastChangedAt');
    ok(Number(changedAt) > 0, `LastChangedAt is stamped (got ${changedAt})`);

    // 4) 错误映射
    try {
        await call(cpu, 'ApplyStrategy', 'definitely-not-a-strategy');
        ok(false, 'bogus apply should raise');
    } catch (e) {
        ok(errName(e).includes('NoSuchStrategy'), `bogus apply -> NoSuchStrategy (got ${errName(e)})`);
    }
    await call(cpu, 'StopStrategy');
    await sleep(300);
    ok(cpu.CurrentStrategy === '', `after Stop CurrentStrategy == "" (got '${cpu.CurrentStrategy}')`);

    // 5) Cache 域（cax_* 策略集）
    const cache = await initProxy(PolicyProxy, cachePath());
    ok(cache.Available === true, `cache Available in sim (got ${cache.Available})`);
    const cacheStrategies = (await call(cache, 'ListStrategies'))[0].map(sd => sd[0]);
    ok(cacheStrategies.includes('cax_mru') && cacheStrategies.includes('cax_s3fifo'),
        `cache strategies include cax_mru/cax_s3fifo (${JSON.stringify(cacheStrategies)})`);
    const cacheSigP = waitSignal('io.kleinia.Sched1', 'StrategyChanged');
    await call(cache, 'ApplyStrategy', 'cax_mru');
    const cacheSig = await cacheSigP;
    ok(cacheSig !== null && cacheSig[0] === 'cax_mru', `cache StrategyChanged == cax_mru`);
    await sleep(300);
    ok(cache.CurrentStrategy === 'cax_mru', `cache CurrentStrategy == cax_mru (got '${cache.CurrentStrategy}')`);

    // 6) IO 全局域（iox 策略域）
    const ioGlobal = await initProxy(PolicyProxy, ioPath());
    ok(ioGlobal.Available === true, `global Io Available in sim (got ${ioGlobal.Available})`);
    const ioStrategies = (await call(ioGlobal, 'ListStrategies'))[0].map(sd => sd[0]);
    ok(ioStrategies.includes('none') && ioStrategies.includes('iox_fifo'),
        `global Io strategies include none/iox_fifo (${JSON.stringify(ioStrategies)})`);
    await call(ioGlobal, 'ApplyStrategy', 'iox_wedf');
    await sleep(300);
    ok(ioGlobal.CurrentStrategy === 'iox_wedf', `global Io CurrentStrategy == iox_wedf (got '${ioGlobal.CurrentStrategy}')`);

    // 7) IO 设备：组合列表 + iox 有效名 + native 还原
    const ioList = await initProxy(IoListProxy, ioPath());
    const devices = ioList.Devices || [];
    ok(devices.length >= 3, `Io1.Devices >= 3 (got ${devices.length})`);
    const sdaPath = ioDevicePath('sda');
    ok(devices.includes(sdaPath), `Devices includes ${sdaPath}`);
    const sda = await initProxy(PolicyProxy, sdaPath);
    const origCurrent = sda.CurrentStrategy;
    // BlockDevice1：名称/型号/容量
    const devName = prop(sdaPath, 'io.kleinia.BlockDevice1', 'Name');
    const devModel = prop(sdaPath, 'io.kleinia.BlockDevice1', 'Model');
    const devSize = prop(sdaPath, 'io.kleinia.BlockDevice1', 'SizeBytes');
    ok(devName === 'sda' && devModel === 'SATA SSD 512G' && Number(devSize) > 0,
        `BlockDevice1 metadata (${devName}, ${devModel}, ${devSize} bytes)`);
    const devStrategies = (await call(sda, 'ListStrategies'))[0].map(sd => sd[0]);
    ok(devStrategies.includes('scx_io') && devStrategies.includes('iox_fifo') && devStrategies.includes('mq-deadline'),
        `sda combined list has native + iox (${JSON.stringify(devStrategies)})`);
    // 全局已在 iox_wedf：设备选 iox_fifo → 全局切换 + 设备有效名跟随
    await call(sda, 'ApplyStrategy', 'iox_fifo');
    await sleep(300);
    ok(sda.CurrentStrategy === 'iox_fifo', `sda effective name == iox_fifo (got '${sda.CurrentStrategy}')`);
    ok(ioGlobal.CurrentStrategy === 'iox_fifo', `global policy followed to iox_fifo (got '${ioGlobal.CurrentStrategy}')`);
    // 还原 native
    await call(sda, 'ApplyStrategy', origCurrent);
    await sleep(300);
    ok(sda.CurrentStrategy === origCurrent, `sda restored to ${origCurrent} (got '${sda.CurrentStrategy}')`);

    // 8) Sim1.Hotplug → DevicesChanged → Devices 更新
    const devChangedP = waitSignal('io.kleinia.Io1', 'DevicesChanged');
    hotplug('remove', 'sda');
    const dc = await devChangedP;
    ok(dc !== null, 'received DevicesChanged signal');
    await sleep(300);
    ok(!(ioList.Devices || []).includes(sdaPath), 'sda removed from Devices');
    hotplug('add', 'sda');
    await sleep(300);
    ok((ioList.Devices || []).includes(sdaPath), 'sda re-added to Devices');

    print(`cross-client: ${pass} passed, ${fail} failed`);
    loop.quit();
}

main().catch(e => {
    print(`cross-client: FATAL ${e}`);
    fail++;
    loop.quit();
});
GLib.timeout_add(GLib.PRIORITY_DEFAULT, 30000, () => {
    print('cross-client: FATAL global timeout');
    fail++;
    loop.quit();
    return GLib.SOURCE_REMOVE;
});
loop.run();
imports.system.exit(fail > 0 ? 1 : 0);
