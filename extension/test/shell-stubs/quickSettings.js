// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// Bare-gjs stub for resource:///org/gnome/shell/ui/quickSettings.js:
// GObject-based stand-ins for QuickMenuToggle / SystemIndicator recording
// subtitle and menu-header writes (indicator-test.js counts writes that
// land after destroy to assert the disable-time guards).
import GObject from 'gi://GObject';

class MenuStub {
    constructor() {
        this.header = null;
        this.children = [];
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
    addSettingsAction(label, desktop) {
        this.children.push({settings: label, desktop});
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

const SystemIndicator = GObject.registerClass(
class SystemIndicator extends GObject.Object {
    _init() {
        super._init();
        this.quickSettingsItems = [];
        this.indicators = [];
        this.destroyed = false;
    }
    _addIndicator() {
        const icon = {visible: false, gicon: null};
        this.indicators.push(icon);
        return icon;
    }
    destroy() {
        this.destroyed = true;
    }
});

export {QuickMenuToggle, SystemIndicator};
