// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// Bare-gjs stub for resource:///org/gnome/shell/ui/quickSettings.js:
// GObject-based stand-ins for QuickMenuToggle / SystemIndicator recording
// subtitle, menu-header and indicator writes (indicator-test.js counts writes
// that land after destroy to assert the disable-time guards).
import GObject from 'gi://GObject';

class MenuStub {
    constructor() {
        this.header = null;
        this.children = [];
        this.signals = new Map();
    }
    setHeader(icon, title, subtitle) {
        this.header = {icon, title, subtitle};
    }
    addMenuItem(item, position) {
        if (position === undefined)
            this.children.push(item);
        else
            this.children.splice(position, 0, item);
    }
    connect(sig, cb) {
        const set = this.signals.get(sig) ?? new Set();
        set.add(cb);
        this.signals.set(sig, set);
        return cb;
    }
    disconnect(id) {
        for (const set of this.signals.values())
            set.delete(id);
    }
    emit(sig, ...args) {
        for (const cb of [...(this.signals.get(sig) ?? [])])
            cb(this, ...args);
    }
    /** 模拟用户展开该开关的菜单 */
    open() {
        this.emit('open-state-changed', this, true);
    }
}

const QuickMenuToggle = GObject.registerClass(
class QuickMenuToggle extends GObject.Object {
    _init(props = {}) {
        super._init();
        this.title = props.title ?? '';
        this.iconName = props.iconName ?? '';
        this.toggleMode = props.toggleMode ?? false;
        this.subtitle = '';
        this.menu = new MenuStub();
        this.destroyed = false;
    }
    destroy() {
        this.destroyed = true;
    }
});

/** 顶栏图标：St.Icon 的最小替身（gicon / visible / reactive / 按键信号） */
class PanelIconStub {
    constructor() {
        this.gicon = null;
        this.visible = false;
        this.reactive = false;
        this.destroyed = false;
        this.signals = new Map();
    }
    connect(sig, cb) {
        const set = this.signals.get(sig) ?? new Set();
        set.add(cb);
        this.signals.set(sig, set);
        return cb;
    }
    /** 返回事件是否被吃掉（与 Clutter.EVENT_STOP 一致用 true 表示） */
    emit(sig, ...args) {
        let stopped = false;
        for (const cb of [...(this.signals.get(sig) ?? [])]) {
            if (cb(this, ...args))
                stopped = true;
        }
        return stopped;
    }
    destroy() {
        this.destroyed = true;
        this.visible = false;
    }
}

const SystemIndicator = GObject.registerClass(
class SystemIndicator extends GObject.Object {
    _init() {
        super._init();
        this.quickSettingsItems = [];
        this.indicators = [];
        this.destroyed = false;
    }
    _addIndicator() {
        const icon = new PanelIconStub();
        this.indicators.push(icon);
        return icon;
    }
    destroy() {
        this.destroyed = true;
    }
});

export {QuickMenuToggle, SystemIndicator};
