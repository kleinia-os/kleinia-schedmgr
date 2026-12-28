// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// Bare-gjs stub for resource:///org/gnome/shell/ui/popupMenu.js: plain JS
// stand-ins recording the menu structure the extension builds (items, their
// sensitivity/ornament state and destroy order), so indicator-test.js can
// assert on menu content without a real shell.
export const Ornament = {NONE: 0, CHECK: 1, DASH: 2};

class Base {
    constructor() {
        this.children = [];
        this.destroyed = false;
        this.signals = new Map();
    }
    connect(sig, cb) {
        const set = this.signals.get(sig) ?? new Set();
        set.add(cb);
        this.signals.set(sig, set);
        return cb;
    }
    emit(sig, ...args) {
        for (const cb of this.signals.get(sig) ?? [])
            cb(this, ...args);
    }
    destroy() {
        this.destroyed = true;
        for (const c of this.children)
            c.destroy?.();
        this.children = [];
    }
}

export class PopupMenuSection extends Base {
    addMenuItem(item, position) {
        if (position === undefined)
            this.children.push(item);
        else
            this.children.splice(position, 0, item);
    }
    removeAll() {
        this.children = [];
    }
}

export class PopupMenuItem extends Base {
    constructor(text, params = {}) {
        super();
        this.text = text;
        this.accessibleName = null;
        this.label = {text, get_accessible: () => this};
        this.reactive = params.reactive !== false;
        this.sensitive = this.reactive;
        this.ornament = Ornament.NONE;
    }
    setSensitive(s) {
        this.sensitive = s;
    }
    setOrnament(o) {
        this.ornament = o;
    }
    set_name(name) {
        this.accessibleName = name;
    }
}

export class PopupSubMenuMenuItem extends Base {
    constructor(text) {
        super();
        this.text = text;
        this.label = {text};
        this.reactive = true;
        this.sensitive = true;
        this.menu = new PopupMenuSection();
    }
}

export class PopupSeparatorMenuItem extends Base {}
