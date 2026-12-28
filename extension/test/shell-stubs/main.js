// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// Bare-gjs stub for resource:///org/gnome/shell/ui/main.js: just the
// quick-settings panel surface the extension touches at enable()/disable()
// plus the grid entry point late toggles are inserted through.
const quickSettingsStub = {
    added: [],
    menu: {
        items: [],
        addItem(item, colSpan) {
            this.items.push({item, colSpan});
        },
    },
    addExternalIndicator(indicator, colSpan) {
        this.added.push({indicator, colSpan});
    },
    _indicators: {contains: () => false, remove_child: () => {}},
};
export const main = {quickSettingsStub};
export const panel = {statusArea: {quickSettings: quickSettingsStub}};
