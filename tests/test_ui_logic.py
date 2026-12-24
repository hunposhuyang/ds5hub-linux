"""Pure-logic UI tests using a minimal fake gi toolkit (no real GTK)."""
from __future__ import annotations

import contextlib
import io
import os
import sys
import tempfile
import threading
import time
import types
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)


class FakeGlibError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


class FakeActionRow:
    def __init__(self, title=None, subtitle=None, **kwargs):
        self.title = title
        self.subtitle = subtitle
        self.suffixes = []
        self.markup_updates = []
        self.active_widget = None
        self.visible = True

    def set_title_lines(self, *_args):
        pass

    def set_subtitle_lines(self, *_args):
        pass

    def add_suffix(self, widget):
        self.suffixes.append(widget)

    def set_activatable_widget(self, widget):
        self.active_widget = widget

    def set_subtitle(self, text):
        self.subtitle = text

    def set_use_markup(self, value):
        self.markup_updates.append(value)

    def set_visible(self, value):
        self.visible = bool(value)


class FakeSwitch:
    def __init__(self):
        self._active = False
        self.handlers = []

    def set_valign(self, _value):
        pass

    def set_active(self, value):
        value = bool(value)
        if value == self._active:
            return
        self._active = value
        for callback in list(self.handlers):
            callback(self, None)

    def get_active(self):
        return self._active

    def connect(self, signal, callback):
        if signal == 'notify::active':
            self.handlers.append(callback)


class FakeDropDown:
    instances = []

    def __init__(self, strings):
        self.strings = list(strings)
        self.selected = 0
        self.valign = None

    @classmethod
    def new_from_strings(cls, strings):
        dropdown = cls(strings)
        cls.instances.append(dropdown)
        return dropdown

    def set_valign(self, value):
        self.valign = value

    def get_selected(self):
        return self.selected

    def set_selected(self, index):
        self.selected = int(index)

    def get_strings(self):
        return list(self.strings)


class FakeButton:
    def __init__(self, label=None):
        self.label = label
        self.handlers = {}
        self.sensitive = True
        self.visible = True
        self.tooltip = None
        self.css_classes = set()

    def set_valign(self, _value):
        pass

    def set_focus_on_click(self, _value):
        pass

    def set_tooltip_text(self, value):
        self.tooltip = value

    def connect(self, signal, callback):
        self.handlers.setdefault(signal, []).append(callback)

    def set_sensitive(self, value):
        self.sensitive = bool(value)

    def get_sensitive(self):
        return self.sensitive

    def set_visible(self, value):
        self.visible = bool(value)

    def add_css_class(self, name):
        self.css_classes.add(name)

    def remove_css_class(self, name):
        self.css_classes.discard(name)

    def click(self):
        for callback in list(self.handlers.get('clicked', [])):
            callback(self)


class FakeIcon:
    def __init__(self):
        self.visible = True
        self.icon_name = None
        self.css_classes = set()

    def set_valign(self, _value):
        pass

    def set_visible(self, value):
        self.visible = bool(value)

    def set_from_icon_name(self, name):
        self.icon_name = name

    def add_css_class(self, name):
        self.css_classes.add(name)

    def remove_css_class(self, name):
        self.css_classes.discard(name)


class FakeScale:
    def __init__(self, lo=0, hi=100, step=1):
        self.lo = lo
        self.hi = hi
        self.step = step
        self.value = float(lo)
        self.handlers = {}

    @classmethod
    def new_with_range(cls, _orientation, lo, hi, step):
        return cls(lo, hi, step)

    def set_hexpand(self, _value):
        pass

    def set_valign(self, _value):
        pass

    def set_size_request(self, *_args):
        pass

    def set_digits(self, _value):
        pass

    def set_draw_value(self, _value):
        pass

    def set_value(self, value):
        value = float(value)
        if value == self.value:
            return
        self.value = value
        for callback in list(self.handlers.get('value-changed', [])):
            callback(self)

    def get_value(self):
        return self.value

    def connect(self, signal, callback):
        self.handlers.setdefault(signal, []).append(callback)


class FakeEntry:
    def __init__(self):
        self.text = ''
        self.handlers = {}
        self.controller = None

    def set_width_chars(self, _value):
        pass

    def set_max_width_chars(self, _value):
        pass

    def set_alignment(self, _value):
        pass

    def set_valign(self, _value):
        pass

    def set_tooltip_text(self, _value):
        pass

    def set_text(self, text):
        self.text = str(text)

    def get_text(self):
        return self.text

    def connect(self, signal, callback):
        self.handlers.setdefault(signal, []).append(callback)

    def add_controller(self, controller):
        self.controller = controller

    def activate(self):
        for callback in list(self.handlers.get('activate', [])):
            callback(self)

    def leave(self):
        if self.controller is not None:
            self.controller.leave()


class FakeEventControllerFocus:
    def __init__(self):
        self.leave_callbacks = []

    def connect(self, signal, callback):
        if signal == 'leave':
            self.leave_callbacks.append(callback)

    def leave(self):
        for callback in list(self.leave_callbacks):
            callback(self)


class FakeLabel:
    def __init__(self, label=None):
        self.label = label
        self.css_classes = []

    def add_css_class(self, name):
        self.css_classes.append(name)

    def set_valign(self, _value):
        pass


class FakeBox:
    def __init__(self, orientation=None, spacing=0):
        self.orientation = orientation
        self.spacing = spacing
        self.children = []

    def set_valign(self, _value):
        pass

    def append(self, widget):
        self.children.append(widget)


class FakeGroup:
    def __init__(self, title, desc=None):
        self.title = title
        self.desc = desc
        self.children = []

    def add(self, widget):
        self.children.append(widget)


class FakePage:
    def __init__(self):
        self.groups = []

    def add(self, group):
        self.groups.append(group)


class FakeWindow:
    def __init__(self, engine, config):
        self.engine = engine
        self.config = config
        self._page_obj = FakePage()
        self._switch_registry = {}
        self._flush_callbacks = []
        self.apply_calls = 0

    def _page(self):
        return self._page_obj

    def _group(self, page, title, desc=None):
        group = FakeGroup(title, desc)
        page.add(group)
        return group

    def _apply(self):
        self.apply_calls += 1


class FakeStudioEngine:
    def __init__(self):
        self.calls = []
        self.waveform_calls = []
        self.waveform_enabled = False
        self.waveform_assets = []
        self.waveform_status_result = None
        self.waveform_list_result = None
        self.waveform_play_result = None
        self.waveform_stop_result = None

    def studio_event(self, event, variant='default', intensity=1.0, pan=0.0):
        self.calls.append(('event', event, variant, intensity, pan))
        return True

    def studio_layer(self, ident, event=None, variant='default',
                     intensity=1.0, pan=0.0, on=True):
        self.calls.append(
            ('layer', ident, event, variant, intensity, pan, bool(on)))
        return True

    def studio_clear(self):
        self.calls.append(('clear',))
        return True

    def waveform_status(self):
        if self.waveform_status_result is not None:
            return dict(self.waveform_status_result)
        enabled = bool(self.waveform_enabled)
        return {
            'enabled': enabled,
            'bus_enabled': enabled,
            'player_attached': enabled,
            'assets_dir': '',
            'assets_ok': bool(enabled and self.waveform_assets),
            'asset_count': len(self.waveform_assets),
            'library_error': None,
            'player': {
                'voices': 0, 'tails': 0, 'queued': 0, 'playing': 0,
                'started': 0, 'stopped': 0,
                'dropped_waveform_starts': 0, 'dropped_waveforms': 0,
                'dropped_tails': 0, 'queue_overflows': 0, 'errors': 0,
            },
        }

    def waveform_list_assets(self):
        if self.waveform_list_result is not None:
            result = dict(self.waveform_list_result)
            if isinstance(result.get('assets'), list):
                result['assets'] = list(result['assets'])
            return result
        return {
            'ok': True,
            'assets': list(self.waveform_assets),
            'error': None,
        }

    def waveform_play(self, asset_id, **kwargs):
        self.waveform_calls.append(('play', asset_id, dict(kwargs)))
        if self.waveform_play_result is not None:
            return dict(self.waveform_play_result)
        return {'ok': True, 'play_id': 1, 'error': None, 'message': ''}

    def waveform_stop_all(self):
        self.waveform_calls.append(('stop_all',))
        if self.waveform_stop_result is not None:
            return dict(self.waveform_stop_result)
        return {'ok': True, 'play_id': None, 'error': None, 'message': ''}


class FakeMessageDialogButton:
    def __init__(self, label=None):
        self.label = label
        self.css_classes = []

    def add_css_class(self, name):
        self.css_classes.append(name)


class FakeGtkMessageDialog:
    """Only the real Gtk.MessageDialog API (no Adw.ResponseAppearance)."""

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.buttons = []
        self.button_widgets = []
        self.signals = {}
        self.presented = False
        self.closed = False
        self.default_response = None
        dialogs = getattr(type(self), 'dialogs', None)
        if dialogs is not None:
            dialogs.append(self)

    def add_button(self, label, response_id):
        self.buttons.append((label, response_id))
        widget = FakeMessageDialogButton(label)
        self.button_widgets.append(widget)
        return widget

    def set_default_response(self, response_id):
        self.default_response = response_id

    def connect(self, signal, callback):
        self.signals.setdefault(signal, []).append(callback)

    def present(self):
        self.presented = True

    def close(self):
        self.closed = True

    def respond(self, response_id):
        for callback in list(self.signals.get('response', [])):
            callback(self, response_id)


class FakeAdwMessageDialog:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.responses = []
        self.appearances = {}
        self.signals = {}
        self.presented = False
        self.closed = False
        self.default_response = None
        self.close_response = None

    def add_response(self, response_id, label):
        self.responses.append((response_id, label))

    def set_response_appearance(self, response_id, appearance):
        self.appearances[response_id] = appearance

    def set_default_response(self, response_id):
        self.default_response = response_id

    def set_close_response(self, response_id):
        self.close_response = response_id

    def connect(self, signal, callback):
        self.signals.setdefault(signal, []).append(callback)

    def present(self):
        self.presented = True

    def close(self):
        self.closed = True


class FakeApplicationBase:
    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs
        self.quit_calls = 0
        self.base_shutdown_calls = 0

    def quit(self):
        self.quit_calls += 1

    @classmethod
    def do_shutdown(cls, app):
        app.base_shutdown_calls += 1


class FakeWindowBase:
    def __init__(self, *args, **kwargs):
        pass


class FakeGlib:
    Variant = type('Variant', (), {'__init__': lambda self, *a, **k: None})
    Error = FakeGlibError
    PRIORITY_DEFAULT = 0

    def __init__(self):
        self.idle_calls = []
        self.timeouts = []
        self.removed_sources = []
        self.markup_escape_calls = []
        self.quark_calls = []
        self._next_id = 100

    def _next(self):
        self._next_id += 1
        return self._next_id

    def idle_add(self, callback, *args):
        self.idle_calls.append((callback, args))
        return self._next()

    def timeout_add(self, msec, callback):
        source_id = self._next()
        self.timeouts.append((source_id, msec, callback))
        return source_id

    def source_remove(self, source_id):
        self.removed_sources.append(source_id)
        return True

    def unix_signal_add(self, priority, signum, callback):
        return self._next()

    def markup_escape_text(self, text):
        self.markup_escape_calls.append(text)
        return (str(text).replace('&', '&amp;').replace('<', '&lt;')
                .replace('>', '&gt;'))

    def quark_from_string(self, text):
        self.quark_calls.append(text)
        return 152 if text == 'g-dbus-error-quark' else 0


class FakeGtk:
    def __init__(self):
        self.Orientation = types.SimpleNamespace(HORIZONTAL=0)
        self.Align = types.SimpleNamespace(CENTER=0)
        self.ButtonsType = types.SimpleNamespace(NONE=0)
        self.ResponseType = types.SimpleNamespace(
            OK=-5, CANCEL=-6, CLOSE=-7, DELETE_EVENT=-4)
        self.message_dialogs = []
        dialog_cls = type('FakeGtkMessageDialog', (FakeGtkMessageDialog,), {
            'dialogs': self.message_dialogs})
        self.MessageDialog = dialog_cls
        self.Switch = FakeSwitch
        self.Button = FakeButton
        self.DropDown = FakeDropDown
        self.Scale = FakeScale
        self.Entry = FakeEntry
        self.Label = FakeLabel
        self.Box = FakeBox
        self.EventControllerFocus = FakeEventControllerFocus


class FakeConfig:
    def __init__(self, **values):
        self.data = dict(values)
        self.calls = []

    def get(self, key, default=None):
        return self.data.get(key, default)

    def set(self, key, value, save=True):
        self.calls.append((key, value, bool(save)))
        self.data[key] = value

    def reset(self):
        self.data.clear()
        self.calls.append(('__reset__', None, True))


class FakeThread:
    instances = []

    def __init__(self, target=None, daemon=None, name=None):
        self.target = target
        self.daemon = daemon
        self.name = name
        self.started = False
        self.joined = False
        self.alive = False
        FakeThread.instances.append(self)

    def start(self):
        self.started = True
        self.alive = True

    def run(self):
        self.started = True
        self.alive = True
        try:
            self.target()
        finally:
            self.alive = False

    def join(self, timeout=None):
        self.joined = True
        self.alive = False

    def is_alive(self):
        return self.alive


class FakeGILayer(unittest.TestCase):
    adw_message_dialog = False

    def setUp(self):
        self._saved = {name: sys.modules.get(name)
                       for name in ('gi', 'gi.repository', 'ui.app',
                                    'ui.tray', 'ui.haptic_page',
                                    'ui.haptic_metadata')}
        self.glib = FakeGlib()
        self.gtk = FakeGtk()
        adw = types.SimpleNamespace(
            Application=FakeApplicationBase,
            ApplicationWindow=FakeWindowBase,
            ActionRow=FakeActionRow)
        if self.adw_message_dialog:
            adw.MessageDialog = FakeAdwMessageDialog
            adw.ResponseAppearance = types.SimpleNamespace(
                DESTRUCTIVE='destructive', SUGGESTED='suggested')
        self.adw = adw
        fake_repo = types.ModuleType('gi.repository')
        fake_repo.Adw = adw
        fake_repo.Gtk = self.gtk
        fake_repo.GdkPixbuf = types.SimpleNamespace()
        fake_repo.GLib = self.glib
        fake_repo.Gio = types.SimpleNamespace(
            DBusSignalFlags=types.SimpleNamespace(NONE=0),
            DBusCallFlags=types.SimpleNamespace(NONE=0),
            DBusError=types.SimpleNamespace(
                UNKNOWN_PROPERTY=43, UNKNOWN_METHOD=41,
                UNKNOWN_INTERFACE=42, UNKNOWN_OBJECT=44,
                NOT_SUPPORTED=45, NO_REPLY=4))
        fake_gi = types.ModuleType('gi')
        fake_gi.require_version = lambda *args, **kwargs: None
        fake_gi.repository = fake_repo
        for name in ('ui.app', 'ui.tray', 'ui.haptic_page',
                     'ui.haptic_metadata'):
            sys.modules.pop(name, None)
        FakeDropDown.instances = []
        sys.modules['gi'] = fake_gi
        sys.modules['gi.repository'] = fake_repo
        import ui.app as app_mod
        import ui.tray as tray_mod
        self.app_mod = app_mod
        self.tray_mod = tray_mod
        FakeThread.instances = []

    def tearDown(self):
        for name, value in self._saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value

    def _new_app(self, engine=None):
        with mock.patch.object(self.app_mod, 'Config',
                               return_value=FakeConfig()), \
                mock.patch.object(self.app_mod, 'Engine',
                                  return_value=engine or mock.Mock()):
            return self.app_mod.App()


class AppDialogFallbackTests(FakeGILayer):
    adw_message_dialog = False

    def test_adw_dialog_fallback_uses_gtk_path(self):
        seen = []
        dialog = self.app_mod._present_message_dialog(
            'parent', '标题', '正文',
            (('cancel', '取消', None),
             ('go', '执行', 'DESTRUCTIVE')),
            default_response='go', close_response='cancel',
            on_response=lambda dlg, response: seen.append(response))
        self.assertIsNotNone(dialog)
        self.assertEqual(len(self.gtk.message_dialogs), 1)
        self.assertEqual(dialog.kwargs['transient_for'], 'parent')
        self.assertTrue(dialog.kwargs['modal'])
        self.assertEqual(dialog.kwargs['text'], '标题')
        self.assertEqual(dialog.kwargs['secondary_text'], '正文')
        self.assertEqual(dialog.buttons, [('取消', 1), ('执行', 2)])
        self.assertEqual(dialog.default_response, 2)
        self.assertFalse(hasattr(dialog, 'set_response_appearance'))
        self.assertFalse(hasattr(dialog, 'set_close_response'))
        self.assertIn('destructive-action',
                      dialog.button_widgets[1].css_classes)
        self.assertNotIn('destructive-action',
                         dialog.button_widgets[0].css_classes)
        self.assertTrue(dialog.presented)
        dialog.respond(2)
        self.assertEqual(seen, ['go'])
        self.assertTrue(dialog.closed)

    def test_gtk_fallback_maps_close_responses_to_close_response(self):
        seen = []
        dialog = self.app_mod._present_message_dialog(
            'parent', '标题', '正文',
            (('cancel', '取消', None),
             ('configure', '立即配置', 'SUGGESTED')),
            default_response='configure', close_response='later',
            on_response=lambda dlg, response: seen.append(response))
        self.assertIsNotNone(dialog)
        self.assertIn('suggested-action', dialog.button_widgets[1].css_classes)
        # Real Gtk.ResponseType.DELETE_EVENT/CLOSE, Escape-like CANCEL and an
        # arbitrary unknown response all map to close_response.
        for code in (self.gtk.ResponseType.DELETE_EVENT,
                     self.gtk.ResponseType.CLOSE,
                     self.gtk.ResponseType.CANCEL,
                     999):
            dialog.closed = False
            dialog.respond(code)
            self.assertTrue(dialog.closed)
        self.assertEqual(seen, ['later', 'later', 'later', 'later'])
        dialog.respond(1)
        self.assertEqual(seen[-1], 'cancel')
        dialog.respond(2)
        self.assertEqual(seen[-1], 'configure')

        cancel_seen = []
        cancel_dialog = self.app_mod._present_message_dialog(
            'parent', '卸载系统权限？', '正文',
            (('cancel', '取消', None), ('uninstall', '卸载', 'DESTRUCTIVE')),
            default_response='cancel', close_response='cancel',
            on_response=lambda dlg, response: cancel_seen.append(response))
        cancel_dialog.respond(self.gtk.ResponseType.DELETE_EVENT)
        self.assertEqual(cancel_seen, ['cancel'])

    def test_app_dialogs_work_without_adw_message_dialog(self):
        app = self._new_app()
        app.win = mock.Mock()
        dialog = app._present_result_dialog('标题', '正文')
        self.assertIs(app._setup_result_dialog, dialog)
        self.assertEqual(dialog.kwargs['text'], '标题')
        self.assertEqual(dialog.buttons, [('好的', 1)])
        self.assertTrue(dialog.presented)

        callback = mock.Mock()
        stub = types.SimpleNamespace(
            _confirm_dialog=None, _on_uninstall_response=callback)
        self.app_mod.MainWindow._on_uninstall_permissions(stub)
        self.assertIs(stub._confirm_dialog,
                      self.gtk.message_dialogs[-1])
        self.assertEqual(
            [label for label, _rid in stub._confirm_dialog.buttons],
            ['取消', '卸载'])

    def test_setup_prompt_dialog_fallback(self):
        app = self._new_app()
        app.win = mock.Mock()
        with mock.patch.object(
                self.app_mod.appimage, 'should_show_first_run_prompt',
                return_value=True), \
                mock.patch.object(
                    self.app_mod.appimage, 'permission_setup_needed',
                    return_value=True):
            self.assertFalse(app._maybe_show_first_run_prompt())
        dialog = app._setup_dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.kwargs['text'], '首次启动：需要配置系统权限')
        self.assertIn('sudo/管理员密码', dialog.kwargs['secondary_text'])
        self.assertIn('配置', dialog.kwargs['secondary_text'])
        self.assertEqual(
            [label for label, _rid in dialog.buttons],
            ['稍后', '立即配置'])
        self.assertTrue(dialog.presented)

    def test_first_run_prompt_when_permissions_already_configured(self):
        app = self._new_app()
        app.win = mock.Mock()
        with mock.patch.object(
                self.app_mod.appimage, 'should_show_first_run_prompt',
                return_value=True), \
                mock.patch.object(
                    self.app_mod.appimage, 'permission_setup_needed',
                    return_value=False):
            self.assertFalse(app._maybe_show_first_run_prompt())
        dialog = app._setup_dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.kwargs['text'], '欢迎使用 DS5Hub Linux')
        self.assertIn('配置', dialog.kwargs['secondary_text'])
        self.assertIn('感叹号', dialog.kwargs['secondary_text'])
        self.assertNotIn('可以直接连接', dialog.kwargs['secondary_text'])
        self.assertEqual(
            [label for label, _rid in dialog.buttons], ['开始使用'])
        self.assertTrue(dialog.presented)

    def test_first_run_response_marks_once_and_starts_setup_only_when_chosen(self):
        app = self._new_app()
        app.win = mock.Mock()
        with mock.patch.object(
                self.app_mod.appimage, 'should_show_first_run_prompt',
                return_value=True), \
                mock.patch.object(
                    self.app_mod.appimage, 'permission_setup_needed',
                    return_value=True):
            app._maybe_show_first_run_prompt()
        dialog = app._setup_dialog
        with mock.patch.object(
                self.app_mod.appimage, 'mark_first_run_prompted') as mark, \
                mock.patch.object(
                    self.app_mod.appimage, 'mark_prompted') as mark_prompt, \
                mock.patch.object(app, '_start_setup_root') as start:
            app._on_setup_dialog_response(dialog, 'later')
        mark.assert_called_once_with()
        mark_prompt.assert_called_once_with()
        start.assert_not_called()
        self.assertIsNone(app._setup_dialog)
        self.assertTrue(dialog.closed)

        app._setup_dialog = dialog
        with mock.patch.object(
                self.app_mod.appimage, 'mark_first_run_prompted') as mark, \
                mock.patch.object(
                    self.app_mod.appimage, 'mark_prompted') as mark_prompt, \
                mock.patch.object(app, '_start_setup_root') as start:
            app._on_setup_dialog_response(dialog, 'configure')
        mark.assert_called_once_with()
        mark_prompt.assert_called_once_with()
        start.assert_called_once_with()

    def test_upgrade_with_legacy_marker_still_prompts_for_permission_setup(self):
        app = self._new_app()
        app.win = mock.Mock()
        with mock.patch.object(
                self.app_mod.appimage, 'should_show_first_run_prompt',
                return_value=False), \
                mock.patch.object(
                    self.app_mod.appimage, 'should_offer_setup_prompt',
                    return_value=True), \
                mock.patch.object(
                    self.app_mod.appimage, 'permission_setup_needed',
                    return_value=True):
            self.assertFalse(app._maybe_show_first_run_prompt())
        dialog = app._setup_dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.kwargs['text'], '需要配置系统权限')
        self.assertIn('sudo/管理员密码', dialog.kwargs['secondary_text'])
        self.assertEqual(
            [label for label, _rid in dialog.buttons],
            ['稍后', '立即配置'])

    def test_first_run_prompt_skipped_when_not_first_run(self):
        app = self._new_app()
        app.win = mock.Mock()
        with mock.patch.object(
                self.app_mod.appimage, 'should_show_first_run_prompt',
                return_value=False), \
                mock.patch.object(
                    self.app_mod.appimage, 'should_offer_setup_prompt',
                    return_value=False), \
                mock.patch.object(
                    self.app_mod.appimage, 'permission_setup_needed',
                    side_effect=AssertionError('must not check permission')):
            self.assertFalse(app._maybe_show_first_run_prompt())
        self.assertIsNone(app._setup_dialog)

    def test_failure_result_dialog_can_open_config_page(self):
        app = self._new_app()
        app.win = mock.Mock()
        app._show_privileged_result('配置', False, 'boom', hint_on_failure=True)
        dialog = app._setup_result_dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.kwargs.get('text'), '系统权限配置失败')
        self.assertEqual(
            [label for label, _rid in dialog.buttons],
            ['知道了', '打开配置页'])
        with mock.patch.object(app, '_show_config_page') as show:
            dialog.respond(2)
        show.assert_called_once_with()
        self.assertIsNone(app._setup_result_dialog)


class DiagnosticsBadgeTests(FakeGILayer):
    def _win(self):
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win._diag_loading = False
        win._diag_summary = None
        win._diag_error = None
        win._diag_report = None
        win._privileged_busy = False
        win._diag_icons = {
            'driver': FakeIcon(),
            'dependencies': FakeIcon(),
            'permission': FakeIcon(),
        }
        win._warning_button = FakeButton()
        win.row_diag_driver = FakeActionRow(subtitle='')
        win.row_diag_deps = FakeActionRow(subtitle='')
        win.row_diag_perm = FakeActionRow(subtitle='')
        win.btn_diag_detail = FakeButton()
        win.btn_diag_refresh = FakeButton()
        return win

    def _summary(self, *, permission=None, driver=None, dependencies=None):
        return {
            'driver': driver or {'ok': True, 'missing': []},
            'dependencies': dependencies or {'ok': True, 'missing': []},
            'permission': permission or {
                'ok': True, 'missing': [], 'outdated': [],
                'unverified': [],
            },
        }

    def test_warning_badge_reflects_error_warning_and_ok(self):
        win = self._win()
        win._diag_summary = self._summary(permission={
            'ok': False, 'missing': ['udev 规则'], 'outdated': [],
            'unverified': [],
        })
        win._update_diag_rows()
        badge = win._warning_button
        self.assertTrue(badge.visible)
        self.assertIn('error', badge.css_classes)
        self.assertIn('udev 规则', badge.tooltip)
        self.assertIn('配置页', badge.tooltip)
        with mock.patch.object(win, 'show_config_page') as show:
            win._on_config_warning_clicked()
        show.assert_called_once_with()

        win._diag_summary = self._summary(permission={
            'ok': False, 'missing': [], 'outdated': [],
            'unverified': ['sudoers'],
        })
        win._update_diag_rows()
        self.assertTrue(badge.visible)
        self.assertIn('warning', badge.css_classes)
        self.assertNotIn('error', badge.css_classes)
        self.assertIn('未确认', badge.tooltip)

        win._diag_summary = self._summary()
        win._update_diag_rows()
        self.assertFalse(badge.visible)

    def test_diag_row_icons_follow_summary(self):
        win = self._win()
        win._diag_summary = self._summary(
            driver={'ok': False, 'missing': ['vhci-hcd']},
            dependencies={'ok': False, 'missing': ['numpy']},
            permission={'ok': False, 'missing': ['sudoers'],
                        'outdated': [], 'unverified': []})
        win._update_diag_rows()
        for key in ('driver', 'dependencies', 'permission'):
            icon = win._diag_icons[key]
            self.assertTrue(icon.visible)
            self.assertIn('error', icon.css_classes)
            self.assertEqual(icon.icon_name, 'dialog-warning-symbolic')
        self.assertIn('vhci-hcd', win.row_diag_driver.subtitle)
        self.assertIn('numpy', win.row_diag_deps.subtitle)

        win._diag_summary = self._summary(permission={
            'ok': False, 'missing': [], 'outdated': [],
            'unverified': ['sudoers'],
        })
        win._update_diag_rows()
        self.assertFalse(win._diag_icons['driver'].visible)
        self.assertFalse(win._diag_icons['dependencies'].visible)
        self.assertTrue(win._diag_icons['permission'].visible)
        self.assertIn('warning', win._diag_icons['permission'].css_classes)

        win._diag_summary = self._summary()
        win._update_diag_rows()
        for icon in win._diag_icons.values():
            self.assertFalse(icon.visible)

    def test_show_config_page_switches_stack_and_raises_window(self):
        win = self._win()

        class FakeStack:
            name = None

            def set_visible_child_name(self, name):
                self.name = name

        win._stack = FakeStack()
        win.set_visible = mock.Mock()
        win.present = mock.Mock()
        win.show_config_page()
        self.assertEqual(win._stack.name, 'config')
        win.set_visible.assert_called_once_with(True)
        win.present.assert_called_once_with()

    def test_privileged_busy_locks_controls_and_shows_auth_progress(self):
        win = self._win()
        win.btn_setup = FakeButton()
        win.btn_uninstall = FakeButton()
        win.row_perm_progress = FakeActionRow(subtitle='')
        win.row_perm_progress.set_visible(False)
        win.set_privileged_busy(True, '配置')
        self.assertFalse(win.btn_setup.sensitive)
        self.assertFalse(win.btn_uninstall.sensitive)
        self.assertFalse(win.btn_diag_refresh.sensitive)
        self.assertTrue(win.row_perm_progress.visible)
        self.assertIn('管理员密码', win.row_perm_progress.subtitle)

        # Even when busy ends, an in-flight diagnostics refresh keeps the
        # refresh button disabled until that worker completes.
        win._diag_loading = True
        win.set_privileged_busy(False, '配置')
        self.assertTrue(win.btn_setup.sensitive)
        self.assertTrue(win.btn_uninstall.sensitive)
        self.assertFalse(win.btn_diag_refresh.sensitive)
        self.assertFalse(win.row_perm_progress.visible)

        win._diag_loading = False
        win.set_privileged_busy(False, '配置')
        self.assertTrue(win.btn_diag_refresh.sensitive)


class SwitchSyncTests(FakeGILayer):
    def test_duplicate_config_switches_stay_in_sync(self):
        config = FakeConfig(speaker_enabled=True)
        registry = {}
        row1 = self.app_mod._switch_row(
            '扬声器', 'desc', config, 'speaker_enabled', registry=registry)
        row2 = self.app_mod._switch_row(
            '扬声器2', 'desc', config, 'speaker_enabled', registry=registry)
        sw1 = row1.suffixes[0]
        sw2 = row2.suffixes[0]
        self.assertTrue(sw1.get_active())
        self.assertTrue(sw2.get_active())
        sw1.set_active(False)
        self.assertFalse(sw2.get_active())
        self.assertFalse(config.get('speaker_enabled'))
        save_calls = [c for c in config.calls if c[0] == 'speaker_enabled']
        self.assertEqual(len(save_calls), 1)
        sw2.set_active(True)
        self.assertTrue(sw1.get_active())
        self.assertTrue(config.get('speaker_enabled'))

        other = self.app_mod._switch_row(
            '其他', 'desc', config, 'mic_denoise', registry=registry)
        other.suffixes[0].set_active(False)
        self.assertTrue(sw1.get_active())


class NumericDebounceTests(FakeGILayer):
    def _make_row(self, config, on_change, flush_calls):
        row = self.app_mod._numeric_row(
            '音量', 'desc', config, 'speaker_volume', 0, 100, 1,
            on_change=on_change, flush_callbacks=flush_calls)
        box = row.suffixes[0]
        return box.children[0], box.children[1], box.children[2], box.children[3]

    def test_scale_drag_debounces_save_and_apply(self):
        config = FakeConfig(speaker_volume=50)
        on_change = mock.Mock()
        flush_calls = []
        minus, scale, plus, entry = self._make_row(
            config, on_change, flush_calls)
        self.assertEqual(len(flush_calls), 1)
        self.assertEqual(config.calls, [])

        scale.set_value(60)
        scale.set_value(70)
        self.assertEqual(
            config.calls,
            [('speaker_volume', 60, False),
             ('speaker_volume', 70, False)])
        self.assertFalse(on_change.called)
        self.assertEqual(len(self.glib.timeouts), 1)
        source_id, msec, callback = self.glib.timeouts[0]
        self.assertGreaterEqual(msec, 200)
        self.assertLessEqual(msec, 300)
        # Repeating the drag does not schedule duplicate timers.
        scale.set_value(75)
        self.assertEqual(len(self.glib.timeouts), 1)
        callback()
        self.assertEqual(config.calls[-1], ('speaker_volume', 75, True))
        self.assertEqual(on_change.call_count, 1)
        self.assertEqual(entry.get_text(), '75')

    def test_flush_pending_persists_on_close_without_duplicate_apply(self):
        config = FakeConfig(speaker_volume=50)
        on_change = mock.Mock()
        flush_calls = []
        _minus, scale, plus, _entry = self._make_row(
            config, on_change, flush_calls)
        scale.set_value(80)
        self.assertFalse(on_change.called)
        flush_calls[0]()
        self.assertIn(self.glib.timeouts[0][0], self.glib.removed_sources)
        self.assertEqual(config.calls[-1], ('speaker_volume', 80, True))
        self.assertEqual(on_change.call_count, 1)
        saves = [c for c in config.calls if c[2]]
        self.assertEqual(len(saves), 1)
        # Flushing again is idempotent.
        flush_calls[0]()
        self.assertEqual(on_change.call_count, 1)
        self.assertEqual(len([c for c in config.calls if c[2]]), 1)

        # Dragging away and back to the persisted value causes no write/apply.
        scale.set_value(90)
        scale.set_value(80)
        callback = self.glib.timeouts[-1][2]
        callback()
        self.assertEqual(on_change.call_count, 1)
        self.assertEqual(len([c for c in config.calls if c[2]]), 1)

        # A discrete button click applies immediately.
        plus.click()
        self.assertEqual(config.calls[-1], ('speaker_volume', 81, True))
        self.assertEqual(on_change.call_count, 2)


class MarkupTests(FakeGILayer):
    def test_dynamic_subtitle_escapes_or_disables_markup(self):
        plain = types.SimpleNamespace(subtitle='')
        plain.set_subtitle = lambda text: setattr(plain, 'subtitle', text)
        self.app_mod._set_row_subtitle(plain, '坏 <b>&数据</b>')
        self.assertEqual(plain.subtitle, '坏 &lt;b&gt;&amp;数据&lt;/b&gt;')
        self.assertTrue(self.glib.markup_escape_calls)

        row = FakeActionRow()
        self.app_mod._set_row_subtitle(row, '坏 <b>&数据</b>')
        self.assertEqual(row.subtitle, '坏 <b>&数据</b>')
        self.assertEqual(row.markup_updates, [False])

    def test_update_status_uses_safe_subtitle_updates(self):
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win.lbl_dev = FakeActionRow()
        win.lbl_batt = FakeActionRow()
        win.lbl_audio = FakeActionRow()
        win.lbl_sink = FakeActionRow()
        win.lbl_bridge = FakeActionRow()
        win.lbl_mic = FakeActionRow()
        win.btn_sink = FakeButton()
        win.config = FakeConfig(haptics_enabled=True)
        win.engine = types.SimpleNamespace(
            link=None,
            status={
                'audio': True,
                'monitor': False,
                'monitor_error': 'bad <x> & y',
                'haptics': False,
                'error': 'err <z> & q',
                'mic': False,
                'mic_error': '<boom>&',
            })
        self.assertTrue(win._update_status())
        self.assertIn('bad <x> & y', win.lbl_audio.subtitle)
        self.assertEqual(win.lbl_mic.subtitle, '停止 · 错误: <boom>&')
        for row in (win.lbl_dev, win.lbl_batt, win.lbl_audio,
                    win.lbl_sink, win.lbl_bridge, win.lbl_mic):
            self.assertIn(False, row.markup_updates)

    def test_update_status_overview_summary_reflects_connection(self):
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win.lbl_summary = FakeActionRow()
        win.lbl_dev = FakeActionRow()
        win.lbl_batt = FakeActionRow()
        win.lbl_audio = FakeActionRow()
        win.lbl_sink = FakeActionRow()
        win.lbl_bridge = FakeActionRow()
        win.lbl_mic = FakeActionRow()
        win.btn_sink = FakeButton()
        win.config = FakeConfig(haptics_enabled=True)
        win.engine = types.SimpleNamespace(
            link=None,
            status={'battery': None, 'audio': False, 'monitor': False,
                    'haptics': False, 'mic': False})
        self.assertTrue(win._update_status())
        self.assertIn('未连接手柄', win.lbl_summary.subtitle)
        self.assertIn('插上 USB 或蓝牙配对即可开始', win.lbl_summary.subtitle)

        dev = types.SimpleNamespace(
            product=0x0CE6, virtual=True, bus='bt', path='/dev/hidraw9')
        win.engine = types.SimpleNamespace(
            link=types.SimpleNamespace(dev=dev),
            status={'battery': 82, 'audio': True, 'monitor': True,
                    'haptics': True, 'mic': True})
        self.assertTrue(win._update_status())
        self.assertIn('DualSense · 蓝牙(虚拟USB)', win.lbl_summary.subtitle)
        self.assertIn('电量 82%', win.lbl_summary.subtitle)
        self.assertIn('音频与触觉已就绪', win.lbl_summary.subtitle)
        self.assertEqual(win.lbl_summary.markup_updates, [False, False])


class RuntimeStatusUiTests(FakeGILayer):
    @staticmethod
    def _overview(**updates):
        data = {
            'device': {
                'connected': True, 'name': 'DualSense',
                'path': '/dev/hidraw9', 'bus': 'usb', 'virtual': False,
                'is_edge': False, 'product': 0x0CE6, 'battery': 82,
                'kind': 'usb',
            },
            'health': 'ready',
            'error': None,
            'audio': {
                'available': True, 'backend': 'pulse', 'monitor': True,
                'monitor_error': None, 'haptics': True,
            },
            'mic': {
                'active': False, 'level': 0.0, 'input_rms': 0.0,
                'output_rms': 0.0, 'denoise': False, 'gate': False,
                'gate_threshold_db': -80.0, 'strength': 0.3,
                'rnnoise': False, 'rnnoise_available': False, 'error': None,
            },
            'sink': {
                'default_sink': 'alsa_output.usb-DualSense',
                'is_dualsense': True, 'warning': None,
                'restored': False, 'can_switch': False,
            },
            'bridge': {
                'state': 'off', 'warning_kind': None,
                'detail': None, 'mic': None,
            },
            'events': {'port': None, 'error': None},
        }
        data.update(updates)
        return data

    def _window(self, overview, **config):
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win.lbl_summary = FakeActionRow()
        win.lbl_dev = FakeActionRow()
        win.lbl_batt = FakeActionRow()
        win.lbl_audio = FakeActionRow()
        win.lbl_sink = FakeActionRow()
        win.lbl_bridge = FakeActionRow()
        win.lbl_mic = FakeActionRow()
        win.btn_sink = FakeButton()
        win.config = FakeConfig(haptics_enabled=True, **config)
        win.engine = types.SimpleNamespace(
            runtime_status=lambda: types.SimpleNamespace(
                overview=lambda: overview))
        return win

    def test_apply_uses_overview_connection_and_matches_legacy_link_check(self):
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        calls = []
        disconnected = types.SimpleNamespace(
            link=None, status={},
            _apply_speaker=mock.Mock(side_effect=lambda: calls.append('off')))
        win.engine = disconnected
        win._apply()
        self.assertEqual(calls, [])
        disconnected._apply_speaker.assert_not_called()

        dev = types.SimpleNamespace(
            name='DualSense', path='/dev/hidraw1', bus='usb',
            virtual=False, is_edge=False, product=0x0CE6)
        connected = types.SimpleNamespace(
            link=types.SimpleNamespace(dev=dev), status={},
            _apply_speaker=mock.Mock(side_effect=lambda: calls.append('on')))
        win.engine = connected
        win._apply()
        self.assertEqual(calls, ['on'])
        connected._apply_speaker.assert_called_once()

        projection_calls = []

        class ProjectionEngine:
            link = None

            def runtime_status(self):
                return types.SimpleNamespace(
                    overview=lambda: {'device': {'connected': True}})

            def _apply_speaker(self):
                projection_calls.append(True)

        win.engine = ProjectionEngine()
        win._apply()
        self.assertEqual(projection_calls, [True])

    def test_bridge_subtitle_overview_states_and_legacy_mic_summary(self):
        sub = self.app_mod._bridge_status_subtitle
        self.assertEqual(sub({
            'state': 'running', 'warning_kind': None, 'detail': None,
            'mic': {'packets': 7, 'enabled': True}}),
            '运行中（虚拟 USB） · mic 7 包 / 开')
        self.assertEqual(sub({
            'state': 'running', 'warning_kind': None, 'detail': None,
            'mic': {'packets': 3, 'enabled': False}}),
            '运行中（虚拟 USB） · mic 3 包 / 关')
        self.assertEqual(sub({
            'state': 'running', 'warning_kind': None, 'detail': None,
            'mic': None}), '运行中（虚拟 USB）')
        self.assertEqual(sub({
            'state': 'error', 'warning_kind': 'error',
            'detail': 'boom', 'mic': None}), '桥接错误: boom')
        self.assertEqual(sub({
            'state': 'off', 'warning_kind': 'error',
            'detail': 'boom', 'mic': None}), '桥接错误: boom')
        self.assertEqual(sub({
            'state': 'weird', 'warning_kind': None,
            'detail': None, 'mic': None}), '关闭')
        self.assertEqual(sub({
            'state': 'weird', 'warning_kind': 'cleanup',
            'detail': 'x' * 200, 'mic': None}),
            ('桥接清理失败: ' + 'x' * 31 + '…'))
        self.assertLessEqual(len(sub({
            'state': 'usb', 'warning_kind': 'cleanup',
            'detail': 'x' * 200, 'mic': None})), 40)
        self.assertEqual(sub({
            'state': 'error', 'warning_kind': None,
            'detail': None, 'mic': None}), '错误: ')
        legacy = types.SimpleNamespace(
            mic_summary=lambda: {'packets': 3, 'enabled': False})
        self.assertEqual(
            sub({'bridge': 'running'}, legacy),
            '运行中（虚拟 USB） · mic 3 包 / 关')
        self.assertEqual(sub({'bridge': 'weird'}), '关闭')

    def test_update_status_uses_overview_bridge_running_error_off_and_mic(self):
        overview = self._overview(
            mic={
                'active': True, 'level': 0.123, 'input_rms': 0.5,
                'output_rms': 0.2, 'denoise': True, 'gate': True,
                'gate_threshold_db': -35.0, 'strength': 0.7,
                'rnnoise': False, 'rnnoise_available': False, 'error': None,
            },
            bridge={
                'state': 'running', 'warning_kind': None,
                'detail': None,
                'mic': {'packets': 7, 'enabled': True,
                        'stream_active': True},
            })
        win = self._window(overview, mic_rnnoise=True)
        self.assertTrue(win._update_status())
        self.assertEqual(win.lbl_bridge.subtitle,
                         '运行中（虚拟 USB） · mic 7 包 / 开')
        self.assertEqual(
            win.lbl_mic.subtitle,
            '运行 · 降噪: 开 · RNNoise: 不可用 · 门控: -35 dBFS · '
            '电平: 0.123')
        self.assertIn('DualSense · USB', win.lbl_summary.subtitle)
        self.assertIn('电量 82%', win.lbl_summary.subtitle)
        self.assertIn('音频与触觉已就绪', win.lbl_summary.subtitle)

        error_overview = self._overview(
            health='error', error='boom',
            bridge={
                'state': 'error', 'warning_kind': 'driver',
                'detail': '恢复 playstation 驱动失败: 权限不足',
                'mic': None})
        win = self._window(error_overview)
        self.assertTrue(win._update_status())
        self.assertTrue(
            win.lbl_bridge.subtitle.startswith('桥接驱动恢复失败: '))
        self.assertLessEqual(len(win.lbl_bridge.subtitle), 40)
        self.assertIn('有错误需要处理', win.lbl_summary.subtitle)
        self.assertIn('错误: boom', win.lbl_audio.subtitle)

        off_overview = self._overview(bridge={
            'state': 'off', 'warning_kind': 'cleanup',
            'detail': 'x' * 100, 'mic': None})
        win = self._window(off_overview)
        self.assertTrue(win._update_status())
        self.assertTrue(win.lbl_bridge.subtitle.startswith('桥接清理失败: '))
        self.assertLessEqual(len(win.lbl_bridge.subtitle), 40)

        unknown_overview = self._overview(bridge={
            'state': 'mystery', 'warning_kind': None,
            'detail': None, 'mic': None})
        win = self._window(unknown_overview)
        self.assertTrue(win._update_status())
        self.assertEqual(win.lbl_bridge.subtitle, '关闭')

    def test_haptic_page_refresh_uses_projection_and_keeps_labels(self):
        import ui.haptic_page as haptic_page_mod

        page = haptic_page_mod.HapticPage.__new__(
            haptic_page_mod.HapticPage)
        page.window = types.SimpleNamespace(
            get_visible=lambda: True, _stack=None)
        page.config = FakeConfig(
            haptic_preset='default', haptic_intensity=1.0,
            haptic_low_boost=1.0, haptic_detail_boost=1.0)
        page._active_layers = {}
        page._sequence = []
        page._sequence_name = None
        for name in ('row_state', 'row_path', 'row_event', 'row_profile'):
            setattr(page, name, FakeActionRow())
        state = {
            'enabled': False, 'connected': False, 'path_kind': None,
            'state': 'disabled', 'port': None, 'error': None,
            'sample_pos': 0, 'stale_blocks': 0, 'server': None,
            'mixer': None,
        }
        page.engine = types.SimpleNamespace(
            runtime_status=lambda: types.SimpleNamespace(
                haptics=lambda: state))
        page.refresh()
        self.assertEqual(page.row_state.subtitle, '未连接手柄 · 总开关已关闭')
        self.assertEqual(page.row_path.subtitle, '-')
        self.assertEqual(page.row_event.subtitle, '事件服务不可用: 未启用')
        self.assertIn('预设 default', page.row_profile.subtitle)

        state = {
            'enabled': True, 'connected': True,
            'path_kind': 'virtual_usb', 'state': 'running',
            'port': 27832, 'error': None, 'sample_pos': 480,
            'stale_blocks': 0, 'server': None,
            'mixer': {'events': 2, 'layers': 1, 'latency_p50_ms': 1.5},
        }
        page.refresh()
        self.assertEqual(page.row_state.subtitle, '触觉管线运行中')
        self.assertEqual(page.row_path.subtitle, '蓝牙桥接（虚拟 USB）')
        self.assertEqual(
            page.row_event.subtitle,
            '端口 27832 · 事件 2 · 层 1 · 处理延迟 1.50 ms')

        state = {
            'enabled': True, 'connected': True, 'path_kind': 'bt',
            'state': 'stopped', 'port': None, 'error': 'boom',
            'sample_pos': 0, 'stale_blocks': 0, 'server': None,
            'mixer': None,
        }
        page.refresh()
        self.assertEqual(page.row_state.subtitle,
                         '触觉管线未就绪/已停止')
        self.assertEqual(page.row_path.subtitle, '蓝牙直连')
        self.assertEqual(page.row_event.subtitle, '事件服务不可用: boom')

    def test_debug_page_50ms_tick_uses_live_only_and_debug_on_telemetry(self):
        import ui.debug_page as debug_page_mod

        page = debug_page_mod.DebugPage.__new__(
            debug_page_mod.DebugPage)
        page.window = types.SimpleNamespace(
            get_visible=lambda: True, _stack=None)
        live_calls = []
        debug_calls = []

        class View:
            def live(self):
                live_calls.append(1)
                return {
                    'input': None,
                    'counters': {'in_packets': 1},
                    'rates': {'in_packets_per_s': 1},
                    'capture': {'available': False},
                    'time': 10.0,
                    'device': {'connected': True, 'battery': 55},
                }

            def debug(self):
                debug_calls.append(1)
                return {
                    'input': None,
                    'counters': {'in_packets': 2},
                    'rates': {'in_packets_per_s': 2},
                    'capture': {'available': False},
                    'time': 10.1,
                    'device': {'connected': True, 'battery': 55,
                               'name': 'DualSense'},
                    'bridge': {'stream_mode': 'full'},
                    'audio': {}, 'events': {}, 'haptics': {},
                    'calibration': {},
                }

        page.engine = types.SimpleNamespace(runtime_status=lambda: View())
        page._last_telem = time.monotonic()
        page._export_msg = ''
        page._update_live = mock.Mock()
        page._update_telemetry = mock.Mock()
        page._update_capture = mock.Mock()

        self.assertTrue(page._tick())
        self.assertEqual(len(live_calls), 1)
        self.assertEqual(debug_calls, [])
        self.assertEqual(page._update_live.call_count, 1)
        self.assertEqual(page._update_capture.call_count, 1)
        self.assertEqual(page._update_telemetry.call_count, 0)
        self.assertEqual(page._last_snapshot['device']['battery'], 55)

        page._last_telem = time.monotonic() - 1.0
        self.assertTrue(page._tick())
        self.assertEqual(len(live_calls), 2)
        self.assertEqual(len(debug_calls), 1)
        self.assertEqual(page._update_telemetry.call_count, 1)
        telemetry_snap = page._update_telemetry.call_args[0][0]
        self.assertEqual(telemetry_snap['bridge'],
                         {'stream_mode': 'full'})
        # _last_snapshot merges full telemetry fields with fresh live data.
        self.assertEqual(page._last_snapshot['bridge'],
                         {'stream_mode': 'full'})
        self.assertEqual(page._last_snapshot['device']['battery'], 55)
        self.assertIsNone(page._last_snapshot['input'])

    def test_debug_page_live_battery_fallback_to_device(self):
        from collections import deque
        import ui.debug_page as debug_page_mod

        page = debug_page_mod.DebugPage.__new__(
            debug_page_mod.DebugPage)
        page._last_snapshot = None
        for name in ('row_conn', 'row_sticks', 'row_triggers', 'row_buttons',
                     'row_dpad', 'row_touch', 'row_sensors', 'row_battery',
                     'row_input_rate'):
            setattr(page, name, FakeActionRow())
        page._trails = {
            'L': deque(maxlen=4), 'R': deque(maxlen=4)}
        page.stick_areas = {
            side: types.SimpleNamespace(queue_draw=lambda: None)
            for side in ('L', 'R')}
        page._last_snapshot = {
            'input': {
                'bus': 'usb',
                'sticks': {'lx': 128, 'ly': 128, 'rx': 128, 'ry': 128},
                'sticks_norm': {'lx': 0.0, 'ly': 0.0,
                                'rx': 0.0, 'ry': 0.0},
                'l2': 0, 'r2': 0, 'buttons': {}, 'dpad': 0,
                'touchpad': [], 'gyro': (0, 0, 0), 'accel': (0, 0, 0),
                'headphone': False, 'mic_detected': False, 'mute': False,
                'battery': None,
            },
            'device': {'connected': True, 'battery': 55},
            'counters': {'in_packets': 2},
            'rates': {},
        }
        page._update_live(page._last_snapshot)
        self.assertEqual(page.row_battery.subtitle, '55%')
        self.assertEqual(page.row_conn.subtitle, '已连接 · usb · 包 #2')

class HapticPageBuildTests(FakeGILayer):
    def _config(self):
        return FakeConfig(
            haptics_enabled=True, haptic_preset='default',
            haptic_intensity=1.0, haptic_low_boost=1.0,
            haptic_detail_boost=1.0)

    def _build_page(self, engine=None):
        import ui.haptic_page as hp
        engine = engine or FakeStudioEngine()
        window = FakeWindow(engine, self._config())
        page = hp.HapticPage(window)
        return hp, engine, window, page

    def _waveform_engine(self, assets=None):
        engine = FakeStudioEngine()
        engine.waveform_enabled = True
        engine.waveform_assets = list(assets or [{
            'id': 'tone',
            'variants': [{'name': 'default', 'file': 'tone.wav'}],
        }])
        return engine

    @staticmethod
    def _transient_rows(page):
        g3 = page.page.groups[2]
        return g3.children[2:2 + 11]

    @staticmethod
    def _layer_rows(page):
        g3 = page.page.groups[2]
        return g3.children[2 + 11:2 + 11 + 5]

    @staticmethod
    def _find_row(rows, title):
        for row in rows:
            if row.title == title:
                return row
        raise AssertionError(f'row not found: {title!r}')

    def test_build_rows_dropdowns_layers_demo_and_reexports(self):
        hp, engine, window, page = self._build_page()
        import ui.haptic_metadata as metadata
        import ds5.event_proto as proto
        import ds5.haptic_catalog as cat

        self.assertEqual(len(page.page.groups), 4)
        self.assertEqual(
            [g.title for g in page.page.groups],
            ['触觉总开关与状态', '声音触觉体验',
             '事件试听（合成示意，非真实录音）', '演示序列（合成示意）'])
        # Re-exports for compatibility.
        self.assertIs(hp.EVENT_LABELS, metadata.EVENT_LABELS)
        self.assertIs(hp.LAYER_LABELS, metadata.LAYER_LABELS)
        self.assertIs(hp.DEMO_SEQUENCES, metadata.DEMO_SEQUENCES)
        self.assertEqual(hp.TRANSIENT_VARIANTS, proto.TRANSIENT_VARIANTS)
        self.assertEqual(hp.LAYER_VARIANTS, proto.LAYER_VARIANTS)
        self.assertEqual(list(hp.TRANSIENT_VARIANTS),
                         list(cat.DEFAULT_CATALOG.events('transient')))
        self.assertEqual(list(hp.LAYER_VARIANTS),
                         list(cat.DEFAULT_CATALOG.events('layer')))
        self.assertEqual(page._audition_intensity, 0.8)
        self.assertEqual(page._audition_pan, 0.0)

        transient_events = list(cat.DEFAULT_CATALOG.events('transient'))
        rows = self._transient_rows(page)
        self.assertEqual(len(rows), len(transient_events))
        self.assertEqual([r.title for r in rows],
                         [metadata.EVENT_LABELS[e] for e in transient_events])
        for event, row in zip(transient_events, rows):
            with self.subTest(event=event):
                self.assertEqual(row.subtitle, f'{event} · 合成事件')
                self.assertEqual(len(row.suffixes), 1)
                box = row.suffixes[0]
                self.assertIsInstance(box, FakeBox)
                dropdown, button = box.children
                self.assertIsInstance(dropdown, FakeDropDown)
                self.assertEqual(
                    dropdown.get_strings(),
                    list(cat.DEFAULT_CATALOG.variants('transient', event)))
                self.assertEqual(dropdown.valign, self.gtk.Align.CENTER)
                self.assertIsInstance(button, FakeButton)
                self.assertEqual(button.label, '试听')
        self.assertEqual(
            len(FakeDropDown.instances), len(transient_events))

        layer_pairs = [
            (event, variant)
            for event in cat.DEFAULT_CATALOG.events('layer')
            for variant in cat.DEFAULT_CATALOG.variants('layer', event)
        ]
        layer_rows = self._layer_rows(page)
        self.assertEqual(len(layer_rows), len(layer_pairs))
        self.assertEqual(
            [r.title for r in layer_rows],
            [f'{metadata.LAYER_LABELS[e]} · {v}' for e, v in layer_pairs])
        for (event, variant), row in zip(layer_pairs, layer_rows):
            with self.subTest(layer=f'{event}/{variant}'):
                self.assertEqual(row.subtitle, f'{event} · 持续层（合成示意）')
                self.assertEqual(len(row.suffixes), 1)
                switch = row.suffixes[0]
                self.assertIsInstance(switch, FakeSwitch)
                self.assertFalse(switch.get_active())
                self.assertIs(row.active_widget, switch)
        self.assertEqual(
            list(page._layer_switches),
            [f'layer-{e}-{v}' for e, v in layer_pairs])

        demo_row = page.page.groups[3].children[0]
        demo_box = demo_row.suffixes[0]
        labels = [b.label for b in demo_box.children]
        self.assertEqual(labels,
                         [spec['label']
                          for spec in metadata.DEMO_SEQUENCES.values()]
                         + ['停止全部'])
        self.assertTrue(all(isinstance(b, FakeButton)
                            for b in demo_box.children))
        self.assertEqual(engine.calls, [])

    def test_missing_labels_fall_back_to_raw_names(self):
        hp, _engine, _window, _page = self._build_page()
        with mock.patch.object(hp, 'EVENT_LABELS', {}), \
                mock.patch.object(hp, 'LAYER_LABELS', {}):
            _hp2, _engine2, _window2, page2 = self._build_page()
        transient_titles = [r.title for r in self._transient_rows(page2)]
        import ds5.haptic_catalog as cat
        self.assertEqual(transient_titles,
                         list(cat.DEFAULT_CATALOG.events('transient')))
        self.assertEqual(
            self._layer_rows(page2)[0].title,
            'ambience.weather · wind')

    def test_fire_handler_captures_variants_and_audition_defaults(self):
        hp, engine, _window, page = self._build_page()
        rows = self._transient_rows(page)
        row = self._find_row(rows, hp.EVENT_LABELS['weapon.fire'])
        dropdown, button = row.suffixes[0].children
        # Default audition is 0.8/0.0 and default dropdown selection index 0.
        button.click()
        self.assertEqual(engine.calls[-1],
                         ('event', 'weapon.fire', 'pistol', 0.8, 0.0))
        self.assertEqual(page._last_event, 'weapon.fire/pistol')
        self.assertEqual(page._event_hits, 1)

        page._set_audition_intensity(0.6)
        page._set_audition_pan(-0.3)
        dropdown.set_selected(1)
        button.click()
        self.assertEqual(engine.calls[-1],
                         ('event', 'weapon.fire', 'rifle', 0.6, -0.3))
        # Handler uses the variants captured at build time, not the legacy
        # module-level TRANSIENT_VARIANTS table.
        with mock.patch.object(hp, 'TRANSIENT_VARIANTS',
                               {'weapon.fire': ('default',)}):
            dropdown.set_selected(1)
            button.click()
        self.assertEqual(engine.calls[-1],
                         ('event', 'weapon.fire', 'rifle', 0.6, -0.3))
        dropdown.set_selected(99)
        button.click()
        self.assertEqual(engine.calls[-1],
                         ('event', 'weapon.fire', 'default', 0.6, -0.3))
        dropdown.set_selected(-1)
        button.click()
        self.assertEqual(engine.calls[-1],
                         ('event', 'weapon.fire', 'default', 0.6, -0.3))
        # No dropdown (fallback) still fires the default variant.
        handler = page._make_fire_handler('weapon.fire', None)
        before = len(engine.calls)
        handler(None)
        self.assertEqual(engine.calls[before:],
                         [('event', 'weapon.fire', 'default', 0.6, -0.3)])
        # Unknown event in a direct handler falls back to default variant and
        # the engine reports the failure path.
        handler = page._make_fire_handler('no.such.event', dropdown)
        handler(None)
        self.assertEqual(engine.calls[-1],
                         ('event', 'no.such.event', 'default', 0.6, -0.3))

    def test_layer_switches_and_demo_buttons(self):
        hp, engine, _window, page = self._build_page()
        layer_rows = self._layer_rows(page)
        rain_row = self._find_row(
            layer_rows, f"{hp.LAYER_LABELS['ambience.weather']} · rain")
        switch = rain_row.suffixes[0]
        switch.set_active(True)
        ident = 'layer-ambience.weather-rain'
        self.assertEqual(
            engine.calls[-1],
            ('layer', ident, 'ambience.weather', 'rain', 0.5, 0.0, True))
        self.assertIn(ident, page._active_layers)
        switch.set_active(False)
        self.assertEqual(
            engine.calls[-1],
            ('layer', ident, None, 'default', 1.0, 0.0, False))
        self.assertNotIn(ident, page._active_layers)

        # Demo buttons trigger the sequence; time is controlled for determinism.
        engine.calls.clear()
        demo_box = page.page.groups[3].children[0].suffixes[0]
        buttons = {b.label: b for b in demo_box.children}
        with mock.patch.object(hp.time, 'monotonic', return_value=100.0):
            buttons['近战对决'].click()
        self.assertEqual(page._sequence_name, 'melee')
        self.assertEqual(engine.calls,
                         [('clear',),
                          ('event', 'motion.swing', 'blade', 0.7, -0.2)])
        self.assertEqual(len(page._sequence), 3)
        with mock.patch.object(hp.time, 'monotonic', return_value=200.0):
            page._run_sequence_step()
        self.assertIsNone(page._sequence_name)
        self.assertEqual(engine.calls[1:], [
            ('event', 'motion.swing', 'blade', 0.7, -0.2),
            ('event', 'combat.clash', 'steel', 0.85, 0.0),
            ('event', 'combat.parry', 'perfect', 0.8, 0.0),
            ('event', 'combat.hit', 'heavy', 0.9, 0.1),
        ])

        # The rain demo turns a layer on at offset 0; stop-all clears it.
        engine.calls.clear()
        with mock.patch.object(hp.time, 'monotonic', return_value=300.0):
            buttons['脚步与风雨'].click()
        self.assertIn('demo-rain', page._active_layers)
        self.assertIn(
            ('layer', 'demo-rain', 'ambience.weather', 'rain',
             0.5, 0.0, True), engine.calls)
        self.assertEqual(page._sequence_name, 'rain')
        buttons['停止全部'].click()
        self.assertEqual(page._active_layers, {})
        self.assertIsNone(page._sequence_name)
        self.assertEqual(engine.calls[-1], ('clear',))
        self.assertTrue(all(not sw.get_active()
                            for sw in page._layer_switches.values()))


    def test_waveform_row_absent_when_disabled_and_groups_unchanged(self):
        hp, engine, _window, page = self._build_page()
        self.assertEqual(len(page.page.groups), 4)
        self.assertEqual(
            [g.title for g in page.page.groups],
            ['触觉总开关与状态', '声音触觉体验',
             '事件试听（合成示意，非真实录音）', '演示序列（合成示意）'])
        self.assertIsNone(page.row_waveform)
        self.assertFalse(page._waveform_built)
        g2 = page.page.groups[1]
        self.assertFalse(any(
            getattr(child, 'title', None) == '素材试听'
            for child in g2.children))
        self.assertEqual(engine.waveform_calls, [])

    def test_waveform_row_built_in_second_group_when_enabled(self):
        engine = self._waveform_engine([
            {'id': 'tone', 'variants': [
                {'name': 'default', 'file': 'tone.wav'}]},
            {'id': 'loop', 'variants': [
                {'name': 'default', 'file': 'loop.wav'}]},
        ])
        hp, engine, _window, page = self._build_page(engine)
        self.assertEqual(len(page.page.groups), 4)
        g2 = page.page.groups[1]
        row = page.row_waveform
        self.assertIsNotNone(row)
        self.assertIn(row, g2.children)
        self.assertTrue(row.visible)
        self.assertEqual(row.title, '素材试听')
        self.assertIn('素材 2 个', row.subtitle)
        box = row.suffixes[0]
        self.assertIsInstance(box, FakeBox)
        self.assertEqual(len(box.children), 3)
        dropdown, play_btn, stop_btn = box.children
        self.assertIsInstance(dropdown, FakeDropDown)
        self.assertIsInstance(play_btn, FakeButton)
        self.assertIsInstance(stop_btn, FakeButton)
        self.assertEqual(dropdown.get_strings(), ['tone', 'loop'])
        self.assertEqual(play_btn.label, '播放')
        self.assertEqual(stop_btn.label, '停止')
        self.assertTrue(play_btn.get_sensitive())
        self.assertTrue(stop_btn.get_sensitive())
        # The new row lives only inside group 2; group 3 indices are intact.
        self.assertEqual(len(page.page.groups[2].children), 2 + 11 + 5)
        self.assertEqual(engine.waveform_calls, [])

    def test_waveform_play_and_stop_controls_call_engine_api(self):
        engine = self._waveform_engine([
            {'id': 'tone', 'variants': [
                {'name': 'default', 'file': 'tone.wav'}]},
            {'id': 'loop', 'variants': [
                {'name': 'default', 'file': 'loop.wav'}]},
        ])
        _hp, engine, _window, page = self._build_page(engine)
        dropdown = page.waveform_dropdown
        dropdown.set_selected(1)
        page.waveform_play_button.click()
        self.assertEqual(engine.waveform_calls, [('play', 'loop', {})])
        self.assertIn('播放中', page.row_waveform.subtitle)
        self.assertIn('loop', page.row_waveform.subtitle)
        self.assertEqual(page._waveform_last_play_id, 1)

        engine.waveform_play_result = {
            'ok': True, 'play_id': 22, 'error': None, 'message': ''}
        page.waveform_play_button.click()
        self.assertEqual(engine.waveform_calls[-1], ('play', 'loop', {}))
        self.assertIn('22', page.row_waveform.subtitle)

        page.waveform_stop_button.click()
        self.assertEqual(engine.waveform_calls[-1], ('stop_all',))
        self.assertEqual(page.row_waveform.subtitle, '已停止')

        engine.waveform_stop_result = {
            'ok': False, 'play_id': None, 'error': 'asset_disabled',
            'message': 'disabled'}
        page.waveform_stop_button.click()
        self.assertIn('停止失败', page.row_waveform.subtitle)
        self.assertIn('asset_disabled', page.row_waveform.subtitle)

    def test_waveform_play_and_list_errors_are_displayed(self):
        engine = self._waveform_engine()
        _hp, engine, _window, page = self._build_page(engine)
        engine.waveform_play_result = {
            'ok': False, 'play_id': None, 'error': 'asset_dir_missing',
            'message': 'haptic_assets_dir is not configured'}
        page.waveform_play_button.click()
        self.assertIn('播放失败', page.row_waveform.subtitle)
        self.assertIn('asset_dir_missing', page.row_waveform.subtitle)

        engine.waveform_list_result = {
            'ok': False, 'assets': [], 'error': 'asset_manifest_missing'}
        page._refresh_waveform()
        self.assertIn('素材列表错误', page.row_waveform.subtitle)
        self.assertIn('asset_manifest_missing', page.row_waveform.subtitle)
        self.assertEqual(page.waveform_dropdown.get_strings(), [])
        self.assertFalse(page.waveform_play_button.get_sensitive())

    def test_refresh_updates_waveform_row_visibility_and_status(self):
        engine = FakeStudioEngine()
        engine.runtime_status = lambda: types.SimpleNamespace(
            haptics=lambda: {
                'enabled': True, 'connected': True, 'path_kind': 'usb',
                'state': 'running', 'port': None, 'error': None,
                'sample_pos': 0, 'stale_blocks': 0, 'server': None,
                'mixer': {},
            })
        _hp, engine, _window, page = self._build_page(engine)
        self.assertIsNone(page.row_waveform)

        engine.waveform_enabled = True
        engine.waveform_assets = [{
            'id': 'tone',
            'variants': [{'name': 'default', 'file': 'tone.wav'}],
        }]
        engine.waveform_status_result = {
            'enabled': True, 'bus_enabled': True, 'player_attached': True,
            'assets_dir': '/tmp/assets', 'assets_ok': True,
            'asset_count': 1, 'library_error': None,
            'player': {'playing': 2},
        }
        page.refresh()
        self.assertIsNotNone(page.row_waveform)
        self.assertIn(page.row_waveform, page.page.groups[1].children)
        self.assertTrue(page.row_waveform.visible)
        self.assertEqual(page.waveform_dropdown.get_strings(), ['tone'])
        self.assertIn('播放中 2', page.row_waveform.subtitle)

        engine.waveform_status_result = {
            'enabled': False, 'bus_enabled': True, 'player_attached': False,
            'assets_dir': '/tmp/assets', 'assets_ok': False,
            'asset_count': 0, 'library_error': None, 'player': {},
        }
        engine.waveform_enabled = False
        page.refresh()
        self.assertFalse(page.row_waveform.visible)


class CalibrationWorkflowUiTests(FakeGILayer):
    """Thin UI adapter tests replacing the old white-box calibration test."""

    def setUp(self):
        super().setUp()
        for name in ('ui.calibration_runtime', 'ui.calibration_window'):
            sys.modules.pop(name, None)
        import ui.calibration_runtime as runtime_mod
        import ui.calibration_window as cw
        self.runtime_mod = runtime_mod
        self.cw = cw

    def _initial_snapshot(self):
        from ds5.calibration_workflow import CalibrationWorkflow
        wf = CalibrationWorkflow(types.SimpleNamespace(),
                                 types.SimpleNamespace())
        return wf.snapshot()

    def _minimal_window(self, workflow, host=None):
        win = self.cw.CalibrationWindow.__new__(self.cw.CalibrationWindow)
        win._closed = False
        win._force_close = False
        win._rendering = False
        win._buttons = {}
        win._history_rows = []
        win._history_buttons = []
        win._history_sig = None
        win._page_idx = {}
        win._presenter_state = self.cw.initial_state()
        win._render_view = None
        win._workflow = workflow
        win.workflow = workflow
        win._host = host
        return win

    def test_calibration_window_tick_reads_host_once_and_never_debug_snapshot(self):
        from ds5.calibration_workflow import CalibrationWorkflow
        calls = []
        snap_in = {
            'input': {'sticks_norm': {'lx': 0.99, 'ly': 0.1},
                      'ts': 5.0, 'battery': 55, 'dpad': 8},
            'device': {'connected': True},
            'time': 5.0,
        }

        class Engine:
            def __init__(self):
                self.snapshot_calls = 0
                self.debug_input_calls = 0

            def runtime_status(self):
                calls.append('runtime_status')

                class View:
                    def input(inner):
                        calls.append('runtime_input')
                        return snap_in

                return View()

            def debug_input(self):
                self.debug_input_calls += 1
                calls.append('debug_input')
                return snap_in

            def debug_snapshot(self):
                self.snapshot_calls += 1
                raise AssertionError('debug_snapshot must not be called')

        engine = Engine()
        host = self.runtime_mod.EngineCalibrationHost(engine)
        wf = CalibrationWorkflow(host, types.SimpleNamespace())
        page = self._minimal_window(wf, host)
        self.assertTrue(page._tick())
        self.assertEqual(calls.count('runtime_input'), 1)
        self.assertEqual(engine.debug_input_calls, 0)
        self.assertEqual(engine.snapshot_calls, 0)
        self.assertIs(wf._last_snap, snap_in)
        self.assertTrue(wf.snapshot().input_ok)
        # Closed tick returns False without reading the host.
        page._closed = True
        calls.clear()
        self.assertFalse(page._tick())
        self.assertEqual(calls, [])

    def test_engine_calibration_host_input_fallback_chains(self):
        from ui.calibration_runtime import EngineCalibrationHost
        snap = {'input': {'sticks_norm': {}}, 'device': {'connected': True},
                'time': 1.0}
        calls = []

        class RuntimeEngine:
            def runtime_status(self):
                calls.append('runtime_status')

                class View:
                    def input(inner):
                        calls.append('runtime_input')
                        return snap

                return View()

            def debug_input(self):
                calls.append('debug_input')
                return None

            def debug_snapshot(self):
                raise AssertionError('must not call debug_snapshot')

        host = EngineCalibrationHost(RuntimeEngine())
        self.assertIs(host.read_input(), snap)
        self.assertEqual(calls, ['runtime_status', 'runtime_input'])

        class DebugInputEngine:
            def debug_input(self):
                calls.append('debug_input')
                return snap

            def debug_snapshot(self):
                raise AssertionError('must not call debug_snapshot')

        calls.clear()
        host2 = EngineCalibrationHost(DebugInputEngine())
        self.assertIs(host2.read_input(), snap)
        self.assertEqual(calls, ['debug_input'])

        class LegacyEngine:
            link = None
            status = {}

            def debug_snapshot(self):
                raise AssertionError('must not call debug_snapshot')

        host3 = EngineCalibrationHost(LegacyEngine())
        out = host3.read_input()
        self.assertIsNone(out['input'])
        self.assertFalse(out['device']['connected'])
        self.assertIsInstance(out['time'], float)

        # Availability is copied from engine.calibration_availability.
        avail = {'available': True, 'reason': None, 'message': 'USB 直连',
                 'session_active': True}

        class AvailEngine:
            def calibration_availability(self):
                return avail

        host4 = EngineCalibrationHost(AvailEngine())
        got = host4.availability()
        self.assertEqual(got, avail)
        self.assertIsNot(got, avail)
        got['message'] = 'changed'
        self.assertEqual(avail['message'], 'USB 直连')

    def test_gtk_scheduler_mapping_spawn_wake_schedule_cancel(self):
        import threading
        sched = self.runtime_mod.GtkCalibrationScheduler()
        self.assertIsInstance(sched, self.runtime_mod.GtkCalibrationScheduler)
        # wake -> idle_add(wrapper returning False) invoking on_wake.
        seen = []
        self.glib.idle_calls.clear()
        sched.set_on_wake(lambda: seen.append('wake'))
        self.assertTrue(sched.wake())
        self.assertEqual(len(self.glib.idle_calls), 1)
        callback, args = self.glib.idle_calls[-1]
        self.assertFalse(callback(*args))
        self.assertEqual(seen, ['wake'])
        # wake failure returns False, never raises.
        with mock.patch.object(self.glib, 'idle_add',
                               side_effect=RuntimeError('no loop')):
            self.assertFalse(sched.wake())
        # schedule -> timeout_add(ms, one-shot wrapper returning False).
        self.glib.timeouts.clear()
        fired = []
        handle = sched.schedule(0.09, lambda: fired.append('tick'))
        self.assertEqual(len(self.glib.timeouts), 1)
        source_id, msec, wrapper = self.glib.timeouts[0]
        self.assertEqual(msec, 90)
        self.assertEqual(handle, source_id)
        self.assertFalse(wrapper())
        self.assertEqual(fired, ['tick'])
        sched.cancel(handle)
        self.assertIn(source_id, self.glib.removed_sources)
        sched.cancel(None)
        with mock.patch.object(self.glib, 'timeout_add',
                               side_effect=RuntimeError('boom')):
            self.assertIsNone(sched.schedule(0.09, lambda: None))
        # spawn -> daemon worker with on_complete(ok, result_or_exc).
        created = []

        class LocalThread:
            def __init__(self, target=None, daemon=None, name=None):
                self.target = target
                self.daemon = daemon
                self.started = False
                created.append(self)

            def start(self):
                self.started = True
                if self.target is not None:
                    self.target()

        results = []
        with mock.patch.object(self.runtime_mod.threading, 'Thread',
                               LocalThread):
            self.assertTrue(sched.spawn(lambda: 42,
                                        lambda ok, res: results.append((ok, res))))
            self.assertTrue(created[-1].daemon)
            self.assertEqual(results, [(True, 42)])
            results.clear()

            def boom():
                raise RuntimeError('task fail')

            self.assertTrue(sched.spawn(boom,
                                        lambda ok, res: results.append((ok, res))))
            self.assertEqual(results[0][0], False)
            self.assertIsInstance(results[0][1], RuntimeError)
            self.assertEqual(str(results[0][1]), 'task fail')

            class FailingStart(LocalThread):
                def start(self):
                    raise RuntimeError('no threads')

            with mock.patch.object(self.runtime_mod.threading, 'Thread',
                                   FailingStart):
                self.assertFalse(sched.spawn(lambda: 1,
                                             lambda *_a: None))

    def test_calibration_window_render_updates_ft_save_result_row(self):
        from ds5.calibration_workflow import WorkflowEvent
        page = self._minimal_window(types.SimpleNamespace())
        row = self.cw.Adw.ActionRow('保存结果', '-')
        page.ft_save_result = row
        state = page._presenter_state

        self.cw.apply_event(state, WorkflowEvent('saved', {
            'result': {'success': True}, 'pending_reboot': False,
            'is_edge': False, 'history_error': None}))
        page._render()
        self.assertEqual(row.subtitle, '已永久保存')

        self.cw.apply_event(state, WorkflowEvent('operation_failed', {
            'exc': ValueError('boom')}))
        page._render()
        self.assertEqual(row.subtitle, 'boom')

        self.cw.apply_event(state, WorkflowEvent('save_rejected', {
            'reason': 'battery'}))
        page._render()
        self.assertEqual(row.subtitle, '电量低于 30%，充电后才能保存')

        self.cw.apply_event(state, WorkflowEvent('save_rejected', {
            'reason': 'confirm'}))
        page._render()
        self.assertEqual(row.subtitle, '请输入 SAVE 确认')

    def test_calibration_window_pump_workflow_fixed_order(self):
        from ds5.calibration_workflow import WorkflowEvent
        snap = self._initial_snapshot()
        order = []

        class FakeWF:
            def drain_events(self):
                order.append('drain_events')
                return [WorkflowEvent('preflight_ok', {'info': {}})]

            def refresh_availability(self):
                order.append('refresh_availability')
                return {'available': True, 'reason': None,
                        'message': 'USB 直连', 'session_active': True}

            def refresh_history(self):
                order.append('refresh_history')
                return {'available': False, 'key': '', 'entry': None,
                        'entries': []}

            def snapshot(self):
                order.append('snapshot')
                return snap

        page = self._minimal_window(FakeWF())
        mod = self.cw
        originals = {
            name: getattr(mod, name)
            for name in ('apply_event', 'apply_snapshot',
                         'apply_history_view', 'render_state')
        }

        def spy(name, fn):
            def wrapper(*args, **kwargs):
                order.append(name)
                return fn(*args, **kwargs)
            return wrapper

        try:
            for name, fn in originals.items():
                setattr(mod, name, spy(name, fn))
            page._pump_workflow()
        finally:
            for name, fn in originals.items():
                setattr(mod, name, fn)
        self.assertEqual(order, [
            'drain_events', 'apply_event', 'refresh_availability',
            'refresh_history', 'snapshot', 'apply_snapshot',
            'apply_history_view', 'render_state',
        ])

    def test_calibration_window_cleanup_and_close_request(self):
        snap = self._initial_snapshot()

        class FakeWF:
            def __init__(self, unsaved=False):
                self.unsaved = unsaved
                self.closed = 0

            def snapshot(self):
                return types.SimpleNamespace(has_unsaved=self.unsaved)

            def close(self):
                self.closed += 1

        main_window = types.SimpleNamespace()
        page = self._minimal_window(FakeWF(False))
        page.main_window = main_window
        page._timer = 777
        main_window._calibration_window = page
        self.assertFalse(page._on_close_request())
        self.assertTrue(page._closed)
        self.assertEqual(page._workflow.closed, 1)
        self.assertIsNone(main_window._calibration_window)
        self.assertIn(777, self.glib.removed_sources)
        removed_count = len(self.glib.removed_sources)
        page._cleanup()
        self.assertEqual(len(self.glib.removed_sources), removed_count)

        # Unsaved close asks for confirmation; cancel stays open, close cleans.
        self.gtk.message_dialogs.clear()
        page2 = self._minimal_window(FakeWF(True))
        page2.main_window = types.SimpleNamespace()
        page2._timer = 778
        page2.window = mock.Mock()
        self.assertTrue(page2._on_close_request())
        self.assertEqual(len(self.gtk.message_dialogs), 1)
        dialog = self.gtk.message_dialogs[0]
        self.assertEqual(dialog.kwargs['text'], '有未保存的临时校准')
        self.assertEqual([b[0] for b in dialog.buttons],
                         ['继续校准', '仍然关闭'])
        dialog.respond(1)
        self.assertFalse(page2._closed)
        page2._on_close_request()
        dialog = self.gtk.message_dialogs[-1]
        dialog.respond(2)
        self.assertTrue(page2._closed)
        self.assertTrue(page2._force_close)
        self.assertEqual(page2._workflow.closed, 1)
        page2.window.destroy.assert_called_once_with()

    def test_open_calibration_window_reuses_open_existing_window(self):
        existing = types.SimpleNamespace(
            _closed=False,
            window=types.SimpleNamespace(present=mock.Mock()))
        main_window = types.SimpleNamespace(_calibration_window=existing)
        out = self.cw.open_calibration_window(main_window, mock.Mock())
        self.assertIs(out, existing)
        existing.window.present.assert_called_once_with()

    def test_calibration_auto_sequence_through_workflow_sleep_input_order(self):
        from ds5.calibration_workflow import CalibrationWorkflow
        trace = []

        class Sched:
            def spawn(self, task, on_complete):
                try:
                    result = task()
                except Exception as exc:
                    on_complete(False, exc)
                else:
                    on_complete(True, result)
                return True

            def wake(self):
                return True

            def schedule(self, delay, cb):
                return 1

            def cancel(self, handle):
                pass

        class Session:
            def __init__(self):
                self.saved_baseline = [1000] * 12
                self.history = None

            def preflight(self, save_baseline=True):
                return {
                    'is_edge': False, 'serial': 'SER', 'finetune': [1000] * 12,
                    'nvs': {'status': 'locked'}, 'battery': {'percent': 80},
                    'genuine': True, 'board': 'BDM-030', 'color': '',
                    'firmware_date': 'Jan 29 2024', 'old_firmware': False,
                }

            def write_finetune(self, values):
                trace.append(('write', list(values)))

            def sleep(self, seconds):
                trace.append(('sleep', seconds))

        host_input = {
            'input': {'sticks_norm': {'lx': 0.99, 'ly': 0.1},
                      'ts': 1.0, 'l2': 200},
            'device': {'connected': True},
            'time': 1.0,
        }

        class Host:
            def __init__(self):
                self.session = Session()

            def open_session(self):
                return self.session

            def release_session(self, session):
                pass

            def read_input(self):
                trace.append(('input',))
                return host_input

            def availability(self):
                return {'available': True, 'reason': None,
                        'message': 'USB 直连', 'session_active': True}

        host = Host()
        wf = CalibrationWorkflow(host, Sched())
        self.assertTrue(wf.start_preflight())
        wf.drain_completions()
        wf.drain_events()
        wf.set_edit_context('circularity', 5, True)
        trace.clear()
        snap_in = {
            'input': {'sticks_norm': {'lx': 0.99, 'ly': 0.1},
                      'ts': 0.5, 'l2': 200},
            'device': {'connected': True}, 'time': 0.5,
        }
        wf.tick(snap_in)
        wf.drain_completions()
        self.assertFalse(wf.snapshot().auto_running)
        self.assertEqual(trace[0][0], 'write')
        self.assertEqual(trace[1], ('sleep', 0.06))
        self.assertEqual(trace[2], ('input',))


class AsyncAndShutdownTests(FakeGILayer):
    def test_engine_start_runs_in_background_after_activate_and_uninstall(self):
        engine = mock.Mock()
        app = self._new_app(engine)
        app.win = mock.Mock()
        app._desktop_integrated = True
        app._setup_prompt_checked = True
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    self.app_mod.appimage, 'is_appimage', return_value=False):
            app.do_activate()
        self.assertFalse(engine.start.called)
        self.assertEqual(len(FakeThread.instances), 1)
        first_thread = FakeThread.instances[0]
        self.assertTrue(first_thread.daemon)
        self.assertTrue(first_thread.started)
        first_thread.run()
        self.assertTrue(engine.start.called)
        self.assertTrue(self.glib.idle_calls)
        # Dispatch the start worker completion before requesting a restart.
        # Without this the old in-progress flag turned the assertion below
        # into a false positive that reused the stale FakeThread.
        callback, args = self.glib.idle_calls[-1]
        self.assertFalse(callback(*args))
        self.assertFalse(app._engine_start_in_progress)

        engine.start.reset_mock()
        app._uninstall_in_progress = True
        with mock.patch.object(app, '_show_privileged_result'), \
                mock.patch.object(
                    self.app_mod.threading, 'Thread', FakeThread):
            app._on_uninstall_finished(True, 'ok')
        self.assertFalse(engine.start.called)
        self.assertEqual(len(FakeThread.instances), 2)
        start_thread = FakeThread.instances[1]
        self.assertIsNot(start_thread, first_thread)
        self.assertTrue(start_thread.started)
        start_thread.run()
        self.assertTrue(engine.start.called)

    def test_engine_restart_pending_when_requested_during_start(self):
        engine = mock.Mock()
        app = self._new_app(engine)
        app.win = mock.Mock()
        app._desktop_integrated = True
        app._setup_prompt_checked = True
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    self.app_mod.appimage, 'is_appimage', return_value=False):
            app.do_activate()
        first_thread = FakeThread.instances[0]
        first_thread.run()
        self.assertTrue(engine.start.called)
        first_idle = self.glib.idle_calls[-1]

        # An uninstall finishing request arrives before the first start
        # completion idle callback is dispatched.
        engine.start.reset_mock()
        with mock.patch.object(app, '_show_privileged_result'), \
                mock.patch.object(
                    self.app_mod.threading, 'Thread', FakeThread):
            app._on_uninstall_finished(True, 'ok')
        self.assertTrue(app._engine_restart_pending)
        self.assertEqual(len(FakeThread.instances), 1)
        self.assertFalse(engine.start.called)

        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread):
            callback, args = first_idle
            self.assertFalse(callback(*args))
            self.assertFalse(app._engine_restart_pending)
            self.assertEqual(len(FakeThread.instances), 2)
            second_thread = FakeThread.instances[1]
            self.assertIsNot(second_thread, first_thread)
            self.assertTrue(second_thread.started)
            second_thread.run()
        self.assertTrue(engine.start.called)

    def test_quit_signal_forces_exit_during_privileged_operation(self):
        app = self._new_app()
        win = mock.Mock()
        app.win = win
        app._uninstall_in_progress = True
        app._show_operation_in_progress_dialog = mock.Mock()
        self.assertTrue(app._on_quit_signal())
        self.assertTrue(app._quitting)
        win.close.assert_called_once_with()
        self.assertFalse(app._show_operation_in_progress_dialog.called)

    def test_uninstall_waits_for_background_sink_switch(self):
        engine = mock.Mock()
        app = self._new_app(engine)
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win.engine = engine
        win.btn_sink = FakeButton()
        win._sink_switch_in_progress = False
        win._sink_switch_thread = None
        win._update_status = mock.Mock()
        win.get_application = lambda: app
        app.win = win
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread):
            win._on_switch_default_sink()
            sink_thread = FakeThread.instances[0]
            self.assertTrue(sink_thread.alive)
            events = []
            engine.stop.side_effect = (
                lambda: events.append(('stop', sink_thread.joined)))
            with mock.patch.object(
                    self.app_mod.appimage, 'run_uninstall_system',
                    return_value=(True, 'ok')), \
                    mock.patch.object(app, '_show_privileged_result'):
                app._start_uninstall_system()
                uninstall_thread = FakeThread.instances[1]
                self.assertIsNot(uninstall_thread, sink_thread)
                uninstall_thread.run()
        self.assertTrue(sink_thread.joined)
        self.assertEqual(events, [('stop', True)])

    def test_initial_start_during_uninstall_skips_and_restarts_after(self):
        engine = mock.Mock()
        app = self._new_app(engine)
        app.win = mock.Mock()
        app._desktop_integrated = True
        app._setup_prompt_checked = True
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    self.app_mod.appimage, 'is_appimage', return_value=False):
            app.do_activate()
        start_thread = FakeThread.instances[0]
        with mock.patch.object(
                self.app_mod.appimage, 'run_uninstall_system',
                return_value=(True, 'ok')), \
                mock.patch.object(app, '_show_privileged_result'), \
                mock.patch.object(
                    self.app_mod.threading, 'Thread', FakeThread):
            app._start_uninstall_system()
            self.assertTrue(app._uninstall_in_progress)
            self.assertTrue(app._engine_start_cancelled)
            uninstall_thread = FakeThread.instances[1]
            self.assertIsNot(uninstall_thread, start_thread)
            uninstall_thread.run()
            self.assertTrue(engine.stop.called)
            start_thread.run()
            self.assertFalse(engine.start.called)

            callbacks = list(self.glib.idle_calls)
            finished_cb, finished_args = callbacks[0]
            started_cb, started_args = callbacks[1]
            self.assertEqual(finished_cb.__name__, '_on_uninstall_finished')
            self.assertEqual(started_cb.__name__, '_on_engine_started')
            self.assertFalse(finished_cb(*finished_args))
            self.assertTrue(app._engine_restart_pending)
            self.assertEqual(len(FakeThread.instances), 2)
            self.assertFalse(engine.start.called)

            self.assertFalse(started_cb(*started_args))
            self.assertFalse(app._engine_restart_pending)
            self.assertEqual(len(FakeThread.instances), 3)
            new_thread = FakeThread.instances[2]
            self.assertIsNot(new_thread, start_thread)
            self.assertTrue(new_thread.started)
            new_thread.run()
            self.assertTrue(engine.start.called)

    def test_sink_switch_runs_in_background_and_disables_button(self):
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win.engine = mock.Mock()
        win.btn_sink = FakeButton()
        win._sink_switch_in_progress = False
        win._sink_switch_thread = None
        win._update_status = mock.Mock()
        win.get_application = lambda: types.SimpleNamespace(_quitting=False)
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread):
            win._on_switch_default_sink()
            self.assertTrue(win._sink_switch_in_progress)
            self.assertFalse(win.btn_sink.get_sensitive())
            self.assertFalse(win.engine.switch_default_sink.called)
            win._on_switch_default_sink()
            self.assertEqual(len(FakeThread.instances), 1)
            thread = FakeThread.instances[0]
            self.assertTrue(thread.daemon)
            thread.run()
        self.assertTrue(win.engine.switch_default_sink.called)
        callback, args = self.glib.idle_calls[-1]
        self.assertFalse(callback(*args))
        self.assertFalse(win._sink_switch_in_progress)
        self.assertTrue(win.btn_sink.get_sensitive())
        self.assertTrue(win._update_status.called)

    def test_close_request_uses_pending_tray_and_blocks_privileged_op(self):
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win.config = FakeConfig(minimize_to_tray=True)
        win.tray = types.SimpleNamespace(available=False, pending=True)
        win.set_visible = mock.Mock()
        win._flush_callbacks = []
        app = types.SimpleNamespace(
            _quitting=False,
            _privileged_operation_active=lambda: False)
        win.get_application = lambda: app
        self.assertTrue(win._on_close_request())
        win.set_visible.assert_called_once_with(False)

        # No pending registration and no tray: close is not blocked.
        win.tray = types.SimpleNamespace(available=False, pending=False)
        self.assertFalse(win._on_close_request())

        win.config = FakeConfig(minimize_to_tray=False)
        dialog = mock.Mock()
        app._privileged_operation_active = lambda: True
        app._show_operation_in_progress_dialog = dialog
        self.assertTrue(win._on_close_request())
        self.assertTrue(dialog.called)

    def test_request_quit_blocked_during_privileged_operation(self):
        app = self._new_app()
        app.win = mock.Mock()
        app._uninstall_in_progress = True
        app._show_operation_in_progress_dialog = mock.Mock()
        app._request_quit()
        self.assertFalse(app._quitting)
        self.assertFalse(app.win.close.called)
        self.assertTrue(app._show_operation_in_progress_dialog.called)
        app._uninstall_in_progress = False
        app._request_quit()
        self.assertTrue(app._quitting)
        self.assertTrue(app.win.close.called)

    def test_shutdown_flushes_ui_waits_for_privileged_thread_then_stops(self):
        events = []
        engine = mock.Mock()
        app = self._new_app(engine)
        app.win = mock.Mock()
        app.win.flush_pending_values.side_effect = (
            lambda: events.append('flush'))
        app.tray = mock.Mock()

        class PrivThread:
            joined = False
            timeout = 'unset'

            def is_alive(self):
                return True

            def join(self, timeout=None):
                self.joined = True
                self.timeout = timeout
                events.append('join')

        thread = PrivThread()
        app._privileged_thread = thread
        engine.stop.side_effect = (
            lambda: events.append(('stop', thread.joined)))
        app.do_shutdown()
        self.assertEqual(events[:3], ['flush', 'join', ('stop', True)])
        self.assertTrue(app.win.flush_pending_values.called)
        self.assertTrue(app.win.wait_for_background_ops.called)
        self.assertTrue(app.tray.close.called)
        self.assertEqual(app.base_shutdown_calls, 1)
        self.assertIsNotNone(thread.timeout)
        self.assertGreater(thread.timeout, 0)
        self.assertLessEqual(thread.timeout, 5)

    def test_stop_engine_joins_start_thread_before_stop(self):
        events = []
        app = self._new_app()
        app.engine.stop.side_effect = lambda: events.append('stop')

        class StartThread:
            def is_alive(self):
                return True

            def join(self, timeout=None):
                events.append('join')

        app._engine_start_thread = StartThread()
        app._stop_engine()
        self.assertEqual(events, ['join', 'stop'])

    def test_shutdown_cancels_stuck_privileged_thread_and_rejoins(self):
        app = self._new_app()
        app.win = mock.Mock()
        app.tray = mock.Mock()
        joins = []

        class StuckThread:
            def is_alive(self):
                return True

            def join(self, timeout=None):
                joins.append(timeout)

        app._privileged_thread = StuckThread()
        cancel = mock.Mock(return_value=True)
        with mock.patch.object(
                self.app_mod.appimage, 'cancel_active_setup',
                cancel, create=True):
            app.do_shutdown()
        cancel.assert_called_once_with()
        self.assertEqual(len(joins), 2)
        self.assertEqual(
            joins[0], self.app_mod.PRIVILEGED_SHUTDOWN_JOIN_TIMEOUT)
        self.assertGreater(joins[1], 0)
        self.assertLessEqual(
            joins[1], self.app_mod.PRIVILEGED_CANCEL_JOIN_TIMEOUT)
        self.assertTrue(app.engine.stop.called)
        self.assertEqual(app.base_shutdown_calls, 1)

    def test_shutdown_tolerates_missing_or_failing_cancel_interface(self):
        for mode in ('missing', 'failing'):
            app = self._new_app()
            app.win = mock.Mock()
            app.tray = mock.Mock()
            joins = []

            class StuckThread:
                def is_alive(self):
                    return True

                def join(self, timeout=None):
                    joins.append(timeout)

            app._privileged_thread = StuckThread()
            if mode == 'missing':
                context = mock.patch.object(
                    self.app_mod, 'appimage', types.SimpleNamespace())
            else:
                context = mock.patch.object(
                    self.app_mod.appimage, 'cancel_active_setup',
                    side_effect=RuntimeError('cancel boom'), create=True)
            with context:
                app.do_shutdown()
            self.assertEqual(len(joins), 1)
            self.assertTrue(app.engine.stop.called)
            self.assertEqual(app.base_shutdown_calls, 1)

    def test_shutdown_bounds_engine_start_thread_and_background_wait(self):
        app = self._new_app()
        app.tray = mock.Mock()
        joins = []
        waits = []

        class StartThread:
            def is_alive(self):
                return True

            def join(self, timeout=None):
                joins.append(timeout)

        class Win:
            def flush_pending_values(self):
                pass

            def wait_for_background_ops(self, timeout=None):
                waits.append(timeout)

        app.win = Win()
        app._engine_start_thread = StartThread()
        app.do_shutdown()
        self.assertEqual(len(joins), 1)
        self.assertIsNotNone(joins[0])
        self.assertGreater(joins[0], 0)
        self.assertLessEqual(joins[0], self.app_mod.SHUTDOWN_WAIT_BUDGET)
        self.assertEqual(len(waits), 1)
        self.assertIsNotNone(waits[0])
        self.assertGreaterEqual(waits[0], 0)
        self.assertLessEqual(waits[0], self.app_mod.SHUTDOWN_WAIT_BUDGET)
        self.assertTrue(app.engine.stop.called)
        self.assertEqual(app.base_shutdown_calls, 1)

    def test_stop_engine_default_waits_without_timeout(self):
        app = self._new_app()
        joins = []
        waits = []

        class StartThread:
            def is_alive(self):
                return True

            def join(self, timeout=None):
                joins.append(timeout)

        class Win:
            def wait_for_background_ops(self, timeout=None):
                waits.append(timeout)

        app.win = Win()
        app._engine_start_thread = StartThread()
        app._stop_engine()
        self.assertEqual(joins, [None])
        self.assertEqual(waits, [None])
        self.assertTrue(app.engine.stop.called)

    def test_stop_engine_shared_timeout_budget(self):
        app = self._new_app()
        joins = []
        waits = []

        class StartThread:
            def is_alive(self):
                return True

            def join(self, timeout=None):
                joins.append(timeout)

        class Win:
            def wait_for_background_ops(self, timeout=None):
                waits.append(timeout)

        app.win = Win()
        app._engine_start_thread = StartThread()
        with mock.patch.object(
                self.app_mod.time, 'monotonic',
                side_effect=[100.0, 100.0, 101.2]):
            app._stop_engine(timeout=2.0)
        self.assertAlmostEqual(joins[0], 2.0)
        self.assertAlmostEqual(waits[0], 0.8)
        self.assertTrue(app.engine.stop.called)

    def test_stop_engine_timed_runs_blocking_stop_in_background(self):
        engine = mock.Mock()
        stop_started = threading.Event()
        release_stop = threading.Event()

        def slow_stop():
            stop_started.set()
            release_stop.wait(5.0)

        engine.stop.side_effect = slow_stop
        app = self._new_app(engine)
        try:
            started = time.monotonic()
            result = app._stop_engine(timeout=0.05)
            elapsed = time.monotonic() - started
            self.assertFalse(result)
            self.assertLess(elapsed, 0.5)
            self.assertTrue(stop_started.wait(1.0))
            self.assertFalse(app._engine_stopped)
            self.assertTrue(app._engine_stop_pending)
            worker = app._engine_stop_thread
            self.assertIsNotNone(worker)
            self.assertTrue(worker.is_alive())
        finally:
            release_stop.set()
        worker.join(1.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(app._engine_stopped)
        self.assertFalse(app._engine_stop_pending)

    def test_stop_engine_timed_respects_engine_lock_without_blocking(self):
        engine = mock.Mock()
        app = self._new_app(engine)
        app._engine_lock.acquire()
        try:
            started = time.monotonic()
            result = app._stop_engine(timeout=0.05)
            elapsed = time.monotonic() - started
            self.assertFalse(result)
            self.assertLess(elapsed, 0.5)
        finally:
            app._engine_lock.release()
        worker = app._engine_stop_thread
        self.assertIsNotNone(worker)
        worker.join(1.0)
        self.assertFalse(engine.stop.called)
        self.assertFalse(app._engine_stopped)
        self.assertFalse(app._engine_stop_pending)

    def test_shutdown_bounds_hanging_engine_stop_and_marks_pending(self):
        engine = mock.Mock()
        stop_started = threading.Event()
        release_stop = threading.Event()

        def slow_stop():
            stop_started.set()
            release_stop.wait(5.0)

        engine.stop.side_effect = slow_stop
        app = self._new_app(engine)
        app.win = mock.Mock()
        app.tray = mock.Mock()
        try:
            with mock.patch.object(
                    self.app_mod, 'SHUTDOWN_WAIT_BUDGET', 0.05):
                started = time.monotonic()
                app.do_shutdown()
                elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.5)
            self.assertTrue(stop_started.wait(1.0))
            self.assertTrue(app.tray.close.called)
            self.assertEqual(app.base_shutdown_calls, 1)
            self.assertTrue(app._quitting)
            self.assertTrue(app._shutdown_started)
            self.assertFalse(app._engine_restart_pending)
            self.assertFalse(app._engine_start_in_progress)
            self.assertFalse(app._engine_stopped)
            self.assertTrue(app._engine_stop_pending)
        finally:
            release_stop.set()
        worker = app._engine_stop_thread
        self.assertIsNotNone(worker)
        worker.join(1.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(app._engine_stopped)
        self.assertFalse(app._engine_stop_pending)

    def test_restart_application_bounds_engine_stop_wait(self):
        engine = mock.Mock()
        stop_started = threading.Event()
        release_stop = threading.Event()

        def slow_stop():
            stop_started.set()
            release_stop.wait(5.0)

        engine.stop.side_effect = slow_stop
        app = self._new_app(engine)
        try:
            with mock.patch.object(
                    self.app_mod, 'SHUTDOWN_WAIT_BUDGET', 0.05), \
                    mock.patch.object(self.app_mod.os, 'execv') as execv:
                started = time.monotonic()
                app._restart_application()
                elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.5)
            self.assertTrue(stop_started.wait(1.0))
            execv.assert_called_once()
            self.assertTrue(app._quitting)
            self.assertFalse(app._engine_stopped)
        finally:
            release_stop.set()
        worker = app._engine_stop_thread
        self.assertIsNotNone(worker)
        worker.join(1.0)
        self.assertFalse(worker.is_alive())
        self.assertTrue(app._engine_stopped)

    def test_engine_start_thread_failure_resets_flags_and_allows_retry(self):
        engine = mock.Mock()
        app = self._new_app(engine)
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    FakeThread, 'start', side_effect=RuntimeError('no threads')):
            self.assertFalse(app._start_engine_async())
            self.assertFalse(app._engine_start_in_progress)
            self.assertIsNone(app._engine_start_thread)
            self.assertFalse(app._engine_restart_pending)
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread):
            self.assertTrue(app._start_engine_async())
            self.assertTrue(app._engine_start_in_progress)
            thread = FakeThread.instances[-1]
            self.assertTrue(thread.started)
            thread.run()
            cb, args = self.glib.idle_calls[-1]
            self.assertFalse(cb(*args))
            self.assertTrue(engine.start.called)
            self.assertFalse(app._engine_start_in_progress)

    def test_setup_thread_failure_resets_flags_and_allows_retry(self):
        app = self._new_app()
        app.win = mock.Mock()
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    FakeThread, 'start', side_effect=RuntimeError('no threads')):
            app._start_setup_root()
            self.assertFalse(app._setup_in_progress)
            self.assertIsNone(app._privileged_thread)
        dialog = app._setup_result_dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.kwargs.get('text'), '系统权限配置失败')
        self.assertIn(
            '无法启动系统权限配置',
            dialog.kwargs.get('secondary_text', ''))
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    self.app_mod.appimage, 'run_setup_root',
                    return_value=(True, 'ok')):
            app._start_setup_root()
            self.assertTrue(app._setup_in_progress)
            thread = FakeThread.instances[-1]
            self.assertTrue(thread.started)
            thread.run()
            cb, args = self.glib.idle_calls[-1]
            self.assertEqual(cb.__name__, '_on_setup_finished')
            self.assertFalse(cb(*args))
            self.assertFalse(app._setup_in_progress)

    def test_uninstall_thread_failure_resets_flags_and_allows_retry(self):
        engine = mock.Mock()
        app = self._new_app(engine)
        app.win = mock.Mock()
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    FakeThread, 'start', side_effect=RuntimeError('no threads')):
            app._start_uninstall_system()
            self.assertFalse(app._uninstall_in_progress)
            self.assertFalse(app._engine_start_cancelled)
            self.assertIsNone(app._privileged_thread)
        dialog = app._setup_result_dialog
        self.assertIsNotNone(dialog)
        self.assertEqual(dialog.kwargs.get('text'), '系统权限卸载失败')
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    self.app_mod.appimage, 'run_uninstall_system',
                    return_value=(True, 'ok')), \
                mock.patch.object(app, '_show_privileged_result'):
            app._start_uninstall_system()
            self.assertTrue(app._uninstall_in_progress)
            thread = FakeThread.instances[-1]
            self.assertTrue(thread.started)
            thread.run()
            cb, args = self.glib.idle_calls[-1]
            self.assertEqual(cb.__name__, '_on_uninstall_finished')
            self.assertFalse(cb(*args))
            self.assertFalse(app._uninstall_in_progress)

    def test_sink_switch_thread_failure_restores_button_and_allows_retry(self):
        app = self._new_app()
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win.engine = mock.Mock()
        win.btn_sink = FakeButton()
        win._sink_switch_in_progress = False
        win._sink_switch_thread = None
        win._update_status = mock.Mock()
        win.get_application = lambda: app
        app.win = win
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    FakeThread, 'start', side_effect=RuntimeError('no threads')):
            win._on_switch_default_sink()
            self.assertFalse(win._sink_switch_in_progress)
            self.assertIsNone(win._sink_switch_thread)
            self.assertTrue(win.btn_sink.get_sensitive())
            self.assertFalse(win.engine.switch_default_sink.called)
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread):
            win._on_switch_default_sink()
            self.assertTrue(win._sink_switch_in_progress)
            self.assertFalse(win.btn_sink.get_sensitive())
            thread = FakeThread.instances[-1]
            self.assertTrue(thread.started)
            thread.run()
        self.assertTrue(win.engine.switch_default_sink.called)
        cb, args = self.glib.idle_calls[-1]
        self.assertFalse(cb(*args))
        self.assertFalse(win._sink_switch_in_progress)
        self.assertTrue(win.btn_sink.get_sensitive())

    def test_diagnostics_thread_failure_resets_loading_and_allows_retry(self):
        self._new_app()
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win._diag_loading = False
        win._diag_refresh_pending = False
        win._diag_report = None
        win._diag_summary = None
        win._diag_error = None
        win.row_diag_driver = mock.Mock()
        win.row_diag_deps = mock.Mock()
        win.row_diag_perm = mock.Mock()
        win.btn_diag_detail = FakeButton()
        win.btn_diag_refresh = FakeButton()
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    FakeThread, 'start', side_effect=RuntimeError('no threads')):
            win._refresh_diagnostics()
        self.assertFalse(win._diag_loading)
        self.assertIn('no threads', win._diag_error or '')
        self.assertTrue(win.btn_diag_refresh.get_sensitive())
        self.assertFalse(win.btn_diag_detail.get_sensitive())
        with mock.patch.object(
                self.app_mod.threading, 'Thread', FakeThread), \
                mock.patch.object(
                    self.app_mod.diagnostics, 'collect_diagnostics',
                    return_value=({'ok': True}, {'status': 'ok'})):
            win._refresh_diagnostics()
            self.assertTrue(win._diag_loading)
            thread = FakeThread.instances[-1]
            thread.run()
            cb, args = self.glib.idle_calls[-1]
            cb(*args)
        self.assertFalse(win._diag_loading)
        self.assertEqual(win._diag_report, {'ok': True})


class TrayLogicTests(FakeGILayer):
    WATCHER = 'org.kde.StatusNotifierWatcher'

    def _bare_tray(self):
        tray = object.__new__(self.tray_mod.TrayIcon)
        tray._closed = False
        tray._owned = True
        tray._watchers = {self.WATCHER}
        tray._registered = set()
        tray._host_ok = {self.WATCHER: True}
        tray._host_signal_ids = []
        tray._bus = None
        tray._owner_id = 1
        tray._bus_name = 'org.kde.StatusNotifierItem-1-1'
        tray._registrations_in_flight = set()
        tray._retry_sources = {}
        tray._retry_attempts = {}
        tray._failed_watchers = set()
        tray._name_lost = False
        tray._on_show = mock.Mock()
        tray.available = False
        return tray

    def test_query_host_registered_only_falls_back_for_unsupported(self):
        class Result:
            def __init__(self, value):
                self.value = value

            def get_child_value(self, _idx):
                return types.SimpleNamespace(
                    get_variant=lambda: types.SimpleNamespace(
                        get_boolean=lambda: self.value))

        class Bus:
            def __init__(self):
                self.value = True
                self.error = None

            def call_sync(self, *args, **kwargs):
                if self.error is not None:
                    raise self.error
                return Result(self.value)

        tray = self._bare_tray()
        bus = Bus()
        tray._bus = bus
        self.assertTrue(tray._query_host_registered(self.WATCHER))
        bus.value = False
        self.assertFalse(tray._query_host_registered(self.WATCHER))
        bus.error = self.glib.Error(
            'GDBus.Error:org.freedesktop.DBus.Error.UnknownProperty: no')
        self.assertTrue(tray._query_host_registered(self.WATCHER))
        bus.error = self.glib.Error(
            'GDBus.Error:org.freedesktop.DBus.Error.NoReply: timed out')
        self.assertFalse(tray._query_host_registered(self.WATCHER))

    def test_registration_retries_with_backoff_and_clears_pending(self):
        class Bus:
            def __init__(self):
                self.calls = []

            def call(self, *args):
                self.calls.append(args)

        class Conn:
            def __init__(self, error=None):
                self.error = error

            def call_finish(self, _result):
                if self.error is not None:
                    raise self.error

        tray = self._bare_tray()
        bus = Bus()
        tray._bus = bus
        scheduled = []
        removed = []

        def fake_timeout(ms, callback):
            source_id = 900 + len(scheduled)
            scheduled.append((source_id, ms, callback))
            return source_id

        with mock.patch.object(
                self.tray_mod, '_glib_timeout_add',
                side_effect=fake_timeout), \
                mock.patch.object(
                    self.tray_mod, '_glib_source_remove',
                    side_effect=removed.append):
            stderr = io.StringIO()
            with contextlib.redirect_stderr(stderr):
                tray._on_registered(
                    Conn(self.glib.Error('permission denied')),
                    object(), self.WATCHER)
            self.assertIn('register with', stderr.getvalue())
            self.assertEqual(len(scheduled), 1)
            self.assertEqual(scheduled[0][1], 1000)
            self.assertTrue(tray.pending)

            retry_cb = scheduled[0][2]
            retry_cb()
            self.assertEqual(len(bus.calls), 1)
            self.assertTrue(tray.pending)

            with contextlib.redirect_stderr(io.StringIO()):
                tray._on_registered(
                    Conn(self.glib.Error('permission denied')),
                    object(), self.WATCHER)
            self.assertEqual(len(scheduled), 2)
            self.assertEqual(scheduled[1][1], 2000)
            scheduled[1][2]()
            self.assertEqual(len(bus.calls), 2)

            tray._on_registered(Conn(), object(), self.WATCHER)
            self.assertIn(self.WATCHER, tray._registered)
            self.assertTrue(tray.available)
            self.assertFalse(tray.pending)

            # A success that arrives while a retry timer is still pending
            # cancels that timer instead of leaking it.
            tray._registered.clear()
            tray._update_available()
            with contextlib.redirect_stderr(io.StringIO()):
                tray._on_registered(
                    Conn(self.glib.Error('permission denied')),
                    object(), self.WATCHER)
            self.assertEqual(len(scheduled), 3)
            self.assertTrue(tray.pending)
            tray._on_registered(Conn(), object(), self.WATCHER)
            self.assertIn(scheduled[2][0], removed)
            self.assertFalse(tray.pending)

    def test_pending_tracks_ownership_and_startup_registration_race(self):
        tray = self._bare_tray()
        tray._owned = False
        tray._watchers = set()
        tray._registered = set()
        tray._host_ok = {}
        tray._owner_id = 55
        tray._name_lost = False
        self.assertTrue(tray.pending)
        tray._name_lost = True
        self.assertFalse(tray.pending)
        tray._name_lost = False
        tray._owned = True
        tray._watchers = {self.WATCHER}
        tray._host_ok = {self.WATCHER: True}
        self.assertTrue(tray.pending)
        tray._registered = {self.WATCHER}
        self.assertFalse(tray.pending)
        tray._closed = True
        self.assertFalse(tray.pending)

    def _exhaust_registration(self):
        class Bus:
            def __init__(self):
                self.calls = []

            def call(self, *args):
                self.calls.append(args)

        class Conn:
            def __init__(self, error):
                self.error = error

            def call_finish(self, _result):
                raise self.error

        tray = self._bare_tray()
        bus = Bus()
        tray._bus = bus
        scheduled = []
        delays = []

        def fake_timeout(ms, callback):
            source_id = 900 + len(delays)
            scheduled.append((source_id, ms, callback))
            delays.append(ms)
            return source_id

        with mock.patch.object(
                self.tray_mod, '_glib_timeout_add',
                side_effect=fake_timeout), \
                mock.patch.object(
                    self.tray_mod, '_glib_source_remove',
                    side_effect=lambda _sid: None), \
                contextlib.redirect_stderr(io.StringIO()):
            tray._on_registered(
                Conn(self.glib.Error('permission denied')),
                object(), self.WATCHER)
            while scheduled:
                _source_id, _ms, callback = scheduled.pop(0)
                callback()
                tray._on_registered(
                    Conn(self.glib.Error('permission denied')),
                    object(), self.WATCHER)
        return tray, delays, bus

    def test_registration_retries_exhaust_to_failed_and_restore_window(self):
        tray, delays, bus = self._exhaust_registration()
        self.assertEqual(
            len(delays), self.tray_mod.MAX_REGISTRATION_RETRIES)
        self.assertEqual(delays[0], 1000)
        self.assertEqual(delays[-1], 30000)
        self.assertEqual(
            len(bus.calls), self.tray_mod.MAX_REGISTRATION_RETRIES)
        self.assertFalse(tray.available)
        self.assertFalse(tray.pending)
        self.assertTrue(tray.failed)
        self.assertIn(self.WATCHER, tray._failed_watchers)
        tray._on_show.assert_called_once_with()

    def test_close_request_after_tray_failure_does_not_hide(self):
        tray, _delays, _bus = self._exhaust_registration()
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win.config = FakeConfig(minimize_to_tray=True)
        win.tray = tray
        win.set_visible = mock.Mock()
        win._flush_callbacks = []
        win.get_application = lambda: types.SimpleNamespace(
            _quitting=False, _privileged_operation_active=lambda: False)
        self.assertFalse(win._on_close_request())
        win.set_visible.assert_not_called()

    def test_name_lost_restores_window(self):
        app = self._new_app()
        app.win = mock.Mock()
        tray = self._bare_tray()
        tray._registered = {self.WATCHER}
        tray._update_available()
        self.assertTrue(tray.available)
        tray._on_show = app._show_window
        tray._on_name_lost(None, 'name')
        self.assertFalse(tray.available)
        self.assertFalse(tray.pending)
        self.assertTrue(tray.failed)
        app.win.set_visible.assert_called_once_with(True)
        app.win.present.assert_called_once_with()
        # Late callbacks on a closed tray must not re-show the window.
        tray._closed = True
        tray._on_name_lost(None, 'name')
        self.assertEqual(app.win.set_visible.call_count, 1)

    def test_dbus_unsupported_error_uses_real_quark_domain(self):
        class FakeDBusError(Exception):
            def __init__(self, matched, message=''):
                super().__init__(message)
                self.message = message
                self.matched = set(matched)
                self.calls = []

            def matches(self, domain, code):
                self.calls.append((domain, code))
                return (domain, code) in self.matched

        unsupported = FakeDBusError({(152, 43)}, 'no such property')
        self.assertTrue(
            self.tray_mod._dbus_error_is_unsupported(unsupported))
        self.assertIn('g-dbus-error-quark', self.glib.quark_calls)
        self.assertIn((152, 43), unsupported.calls)
        self.assertTrue(all(
            domain != self.tray_mod.Gio.DBusError
            for domain, _code in unsupported.calls))

        transient = FakeDBusError(set(), 'message timed out')
        self.assertFalse(
            self.tray_mod._dbus_error_is_unsupported(transient))
        self.assertTrue(transient.calls)

        fallback = self.glib.Error(
            'GDBus.Error:org.freedesktop.DBus.Error.UnknownProperty: no')
        self.assertTrue(
            self.tray_mod._dbus_error_is_unsupported(fallback))


if __name__ == '__main__':
    unittest.main()
