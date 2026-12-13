// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// Bare-gjs stub for resource:///org/gnome/shell/extensions/extension.js.
// The test harness loads extension.js outside GNOME Shell; this stub provides
// the pieces the shell module normally exports. gettext/ngettext are identity
// functions: outside the shell no gettext-domain is bound, so translated
// strings surface as their msgids — exactly what indicator-test.js asserts.
// String.prototype.format is provided by the GNOME Shell environment in
// production (used for the gettext placeholders); the stub emulates the %s
// and %d substitutions the extension actually uses.
export class Extension {
    constructor(props) {
        Object.assign(this, props);
    }
    getSettings() {
        return this._settings;
    }
}

export const gettext = s => s;
export const ngettext = (singular, _plural, n) => (n === 1 ? singular : _plural);

if (!String.prototype.format) {
    String.prototype.format = function (...args) {
        let index = 0;
        return this.replace(/%[sd]/g, match => {
            const value = String(args[index++]);
            return match === '%d' ? String(parseInt(value, 10)) : value;
        });
    };
}
