// SPDX-License-Identifier: Apache-2.0
// Copyright (c) 2026 The Kleinia Authors
// prefs.js — SchedMgr 扩展偏好设置（libadwaita 风格）
//
// 仅一项设置：DBus bus-type（system 生产 / session 开发联调 mock-schedmgrd）。

import Adw from 'gi://Adw';
import Gtk from 'gi://Gtk';
import GLib from 'gi://GLib';

// gettext 由 GNOME Shell 的 prefs.js 模块按 metadata.json 的 gettext-domain
// 绑定（域目录为扩展目录下的 locale/）；域绑定发生在 shell 构造
// ExtensionPreferences 实例的时机，fillPreferencesWindow() 在其之后运行，
// 因此翻译调用全部在该方法体内求值。
import {ExtensionPreferences, gettext as _} from 'resource:///org/gnome/Shell/Extensions/js/extensions/prefs.js';

const BUS_CHOICES = ['system', 'session'];

export default class SchedMgrPreferences extends ExtensionPreferences {
    fillPreferencesWindow(window) {
        const settings = this.getSettings();

        const page = new Adw.PreferencesPage({
            title: 'SchedMgr',
            icon_name: 'preferences-system-symbolic',
        });

        const busGroup = new Adw.PreferencesGroup({
            title: _('Connection'),
            description: _('Where to reach the schedmgr daemon (io.kleinia.SchedMgr)'),
        });
        page.add(busGroup);

        const busRow = new Adw.ComboRow({
            title: _('DBus Bus'),
            subtitle: _('Use the session bus to develop against mock-schedmgrd; changes apply immediately'),
            model: new Gtk.StringList({strings: BUS_CHOICES}),
        });
        const initial = BUS_CHOICES.indexOf(settings.get_string('bus-type'));
        busRow.selected = initial >= 0 ? initial : 0;
        busRow.connect('notify::selected', () => {
            const value = BUS_CHOICES[busRow.selected];
            if (settings.get_string('bus-type') !== value)
                settings.set_string('bus-type', value);
        });
        settings.connect('changed::bus-type', () => {
            const idx = BUS_CHOICES.indexOf(settings.get_string('bus-type'));
            if (idx >= 0 && busRow.selected !== idx)
                busRow.selected = idx;
        });
        busGroup.add(busRow);

        const aboutGroup = new Adw.PreferencesGroup({title: _('About')});
        aboutGroup.add(new Adw.ActionRow({
            title: _('Extension'),
            subtitle: _('schedmgr@kleinia.io — Kleinia policy manager'),
        }));
        aboutGroup.add(new Adw.ActionRow({
            title: _('Daemon'),
            subtitle: _('io.kleinia.SchedMgr on the selected bus'),
        }));
        aboutGroup.add(new Adw.ActionRow({
            title: _('DBus interfaces'),
            subtitle: 'io.kleinia.Manager1 / Sched1 / Io1',
        }));
        page.add(aboutGroup);

        window.add(page);
    }
}
