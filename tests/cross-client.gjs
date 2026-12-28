#!/usr/bin/env gjs -m
// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// 交叉验证：扩展端 dbus.js 的代理定义（ManagerProxy / PolicyProxy）+ 原始 DBus
// 调用 → 对接真实 C schedmgrd（--backend=sim，会话总线）。
// 由 tests/e2e-sim.sh 在私有总线上随 daemon 一起调用。
// 前置：schedmgrd --session --backend=sim 已在同一会话总线上运行。
//
// 覆盖的是扩展实际使用的代理面：Manager1.ListDomains 给出域清单（a(sss)），
// 每个域用 PolicyProxy 读 ListStrategies（a(sssss)）、PreviousStrategy 与
// LastChangedAt，并在切换后确认变更记账；设备对象与加载器域同一套 Sched1
// 接口，所以设备也直接建 PolicyProxy。ListStrategyGroups（a(ss)）是 daemon
// 提供、扩展本身不用的一段：dbus.js 的 POLICY_XML 没有声明它，因此这里经同
// 一个代理对象按接口名调用，不另建代理。
import GLib from 'gi://GLib';
import Gio from 'gi://Gio';
import {
    BUS_NAME, ROOT_PATH, ManagerProxy, PolicyProxy,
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

/** 代理构造函数：makeProxyWrapper 返回的构造函数必须 new */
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

/** dbus.js 的 POLICY_XML 没有 ListStrategyGroups，经同一代理按接口名调用 */
const groupsOf = async proxy => {
    const reply = proxy.call_sync('ListStrategyGroups', null,
        Gio.DBusCallFlags.NONE, -1, null);
    return reply.deepUnpack()[0];
};

const errName = e => {
    try {
        const rn = Gio.DBusError.get_remote_error(e);
        return rn ?? String(e);
    } catch { return String(e); }
};

const callRaw = (path, iface, method, params = null) => bus.call_sync(BUS_NAME,
    path, iface, method, params, null, Gio.DBusCallFlags.NONE, -1, null);

/** 分组按首次出现顺序排列，与 ListStrategies 的 group 字段一致 */
const groupOrder = strategies => {
    const order = [];
    for (const [, , , , group] of strategies)
        if (!order.includes(group)) order.push(group);
    if (order.includes('')) {
        order.splice(order.indexOf(''), 1);
        order.push('');
    }
    return order;
};

async function main() {
    // 1) Manager1：域清单（a(sss)）与后端信息
    const mgr = await initProxy(ManagerProxy, ROOT_PATH);
    ok(mgr.Version === 1, `Manager1.Version == 1 (got ${mgr.Version})`);
    ok(mgr.Backend === 'sim', `Manager1.Backend == sim (got ${mgr.Backend})`);

    const tuple = await mgr.ListDomainsAsync();
    const domains = tuple[0];
    ok(Array.isArray(domains) && domains.length === 3,
        `ListDomains returns 3 domains (${JSON.stringify(domains)})`);
    ok(domains.every(entry => entry.length === 3),
        'ListDomains rows are (object_path, kind, title) triples');
    const byKind = Object.fromEntries(domains.map(([path, kind, title]) => [kind, { path, title }]));
    ok(byKind.cpu?.path === `${ROOT_PATH}/Cpu` && byKind.cpu.title === 'CPU'
        && byKind.cache?.path === `${ROOT_PATH}/Cache` && byKind.cache.title === 'Page Cache'
        && byKind.io?.path === `${ROOT_PATH}/Io` && byKind.io.title === 'Disk',
        `domain paths and titles (${JSON.stringify(domains)})`);

    // 2) 每个域的 PolicyProxy：ListStrategies 五元组、分组、变更记账
    const proxies = {};
    const strategiesByKind = {};
    for (const [path, kind] of domains.map(([path, kind]) => [path, kind])) {
        const proxy = await initProxy(PolicyProxy, path);
        proxies[kind] = proxy;
        const [strategies] = await proxy.ListStrategiesAsync();
        strategiesByKind[kind] = strategies;
        ok(Array.isArray(strategies) && strategies.length > 0,
            `${kind}: ListStrategies returns rows (${strategies.length})`);
        ok(strategies.every(row => row.length === 5),
            `${kind}: rows are (id, name, description, suited, group) tuples`);
        const ids = strategies.map(row => row[0]);
        ok(new Set(ids).size === ids.length, `${kind}: strategy ids are unique`);
        if (kind !== 'cache')
            ok(ids.includes('none'), `${kind}: strategies include none`);
        ok(typeof proxy.PreviousStrategy === 'string',
            `${kind}: PreviousStrategy is a string (got ${JSON.stringify(proxy.PreviousStrategy)})`);
        ok(Number.isInteger(proxy.LastChangedAt),
            `${kind}: LastChangedAt is an integer (got ${proxy.LastChangedAt})`);
        const groups = await groupsOf(proxy);
        ok(Array.isArray(groups) && groups.every(pair => pair.length === 2),
            `${kind}: ListStrategyGroups returns (group, description) pairs`);
        ok(JSON.stringify(groups.map(([group]) => group)) === JSON.stringify(groupOrder(strategies)),
            `${kind}: groups follow first appearance, empty group last`);
        ok(groups.every(([group]) => typeof group === 'string'),
            `${kind}: group names are strings`);
    }

    // 3) 目录元数据（显示名 / 说明 / 用途 / 分组）
    const cpu = strategiesByKind.cpu;
    const agent = cpu.find(row => row[0] === 'scx_agent');
    ok(agent && agent[1] === 'System agents first' && agent[3] === 'Agents'
        && agent[4] === 'Desktop',
        `scx_agent metadata (${JSON.stringify(agent)})`);
    const simple = cpu.find(row => row[0] === 'scx_simple');
    ok(simple && simple[1] === '' && simple[4] === '',
        `unregistered catalog entry keeps empty metadata (${JSON.stringify(simple)})`);
    const cpuGroups = await groupsOf(proxies.cpu);
    ok(cpuGroups.length > 1 && cpuGroups.every(([group, description]) =>
        typeof group === 'string' && typeof description === 'string'),
        `cpu groups keep their (group, description) shape (${JSON.stringify(cpuGroups)})`);

    // 4) 设备对象：与加载器域同一套 Sched1 接口
    const devicePath = `${byKind.io.path}/nvme0n1`;
    const device = await initProxy(PolicyProxy, devicePath);
    const [deviceStrategies] = await device.ListStrategiesAsync();
    const deviceIds = deviceStrategies.map(row => row[0]);
    const deviceCurrent = device.CurrentStrategy;
    ok(typeof deviceCurrent === 'string' && deviceIds.includes(deviceCurrent),
        `device ${devicePath} CurrentStrategy names one of its strategies (got '${deviceCurrent}')`);
    ok(deviceIds.includes('scx_io') && deviceIds.includes('mq-deadline'),
        `device list mixes scx_io and native elevators (${JSON.stringify(deviceIds)})`);

    // 5) 一次真实切换：信号、PreviousStrategy 与 LastChangedAt 记账
    const before = proxies.cpu.CurrentStrategy;
    const changed = waitSignal('io.kleinia.Sched1', 'StrategyChanged');
    await proxies.cpu.ApplyStrategyAsync('scx_simple');
    const signal = await changed;
    ok(signal !== null && signal[0] === 'scx_simple',
        `StrategyChanged == scx_simple (got ${JSON.stringify(signal)})`);
    await sleep(300);
    ok(proxies.cpu.CurrentStrategy === 'scx_simple',
        `cached CurrentStrategy == scx_simple (got '${proxies.cpu.CurrentStrategy}')`);
    ok(proxies.cpu.PreviousStrategy === before,
        `PreviousStrategy == '${before}' after the switch (got '${proxies.cpu.PreviousStrategy}')`);
    ok(Number.isInteger(proxies.cpu.LastChangedAt) && proxies.cpu.LastChangedAt > 0,
        `LastChangedAt is stamped on a confirmed change (got ${proxies.cpu.LastChangedAt})`);

    // 6) 错误映射：未登记的策略回 NoSuchStrategy
    try {
        await proxies.cpu.ApplyStrategyAsync('definitely-not-a-strategy');
        ok(false, 'bogus apply should raise');
    } catch (e) {
        ok(errName(e).includes('NoSuchStrategy'),
            `bogus apply -> NoSuchStrategy (got ${errName(e)})`);
    }

    // 7) 设备切换：设备写 scx_io，全局策略跟随
    const deviceSignal = waitSignal('io.kleinia.Sched1', 'StrategyChanged');
    await device.ApplyStrategyAsync('scx_io');
    ok(await deviceSignal !== null, 'device ApplyStrategy emits StrategyChanged');
    await sleep(300);
    ok(device.CurrentStrategy === 'scx_io' || device.CurrentStrategy.startsWith('iox_'),
        `device stays on the unified policy (got '${device.CurrentStrategy}')`);

    // 8) 还原：CPU 回到切换前的策略，设备回到原来的电梯
    await proxies.cpu.ApplyStrategyAsync(before || 'none');
    await device.ApplyStrategyAsync(deviceCurrent);
    await sleep(300);
    ok(proxies.cpu.CurrentStrategy === before,
        `cpu restored to '${before}' (got '${proxies.cpu.CurrentStrategy}')`);
    ok(device.CurrentStrategy === deviceCurrent,
        `device restored to '${deviceCurrent}' (got '${device.CurrentStrategy}')`);

    // 9) 原始 DBus 调用与代理看到的属性一致
    const rawCurrent = callRaw(byKind.cache.path, 'org.freedesktop.DBus.Properties', 'Get',
        GLib.Variant.new('(ss)', ['io.kleinia.Sched1', 'CurrentStrategy']))
        .recursiveUnpack()[0];
    ok(rawCurrent === proxies.cache.CurrentStrategy,
        `raw property read matches the proxy ('${rawCurrent}')`);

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
