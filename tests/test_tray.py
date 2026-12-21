"""Tests for tray-related config defaults and UI text constraints."""
from __future__ import annotations

import ast
import contextlib
import io
import os
import signal
import sys
import tempfile
import types
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.config import Config, DEFAULTS  # noqa: E402

APP_PY = os.path.join(_ROOT, 'ui', 'app.py')
MAX_DESC_CHARS = 40


def _has_gi():
    try:
        import gi
        gi.require_version('GdkPixbuf', '2.0')
        from gi.repository import GLib  # noqa: F401
        return True
    except Exception:
        return False


def _call_name(node):
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _str_constant(node):
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


class TrayConfigTests(unittest.TestCase):
    def test_minimize_to_tray_default_is_false(self):
        self.assertIn('minimize_to_tray', DEFAULTS)
        self.assertIs(DEFAULTS['minimize_to_tray'], False)

    def test_minimize_to_tray_config_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'config.json')
            cfg = Config(path=path)
            self.assertIs(cfg.get('minimize_to_tray'), False)
            cfg.set('minimize_to_tray', True)
            self.assertIs(Config(path=path).get('minimize_to_tray'), True)


class AppDescriptionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(APP_PY, encoding='utf-8') as f:
            cls.tree = ast.parse(f.read())

    def test_all_description_literals_within_limit(self):
        checked = 0
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            name = _call_name(node)
            if name in ('_switch_row', '_combo_row', '_numeric_row'):
                text = _str_constant(node.args[1]) if len(node.args) > 1 else None
            elif name == '_group':
                text = _str_constant(node.args[2]) if len(node.args) > 2 else None
            elif name == '_desc':
                texts = [s for s in map(_str_constant, node.args) if s is not None]
                for text in texts:
                    checked += 1
                    self.assertLessEqual(
                        len(text), MAX_DESC_CHARS,
                        f'line {node.lineno}: {text}')
                continue
            else:
                continue
            if text is None:
                continue
            checked += 1
            self.assertLessEqual(
                len(text), MAX_DESC_CHARS, f'line {node.lineno}: {text}')
        self.assertGreater(checked, 0)

    def test_minimize_switch_row_present(self):
        found = False
        for node in ast.walk(self.tree):
            if not isinstance(node, ast.Call):
                continue
            if _call_name(node) != '_switch_row' or len(node.args) < 4:
                continue
            key = _str_constant(node.args[3])
            if key != 'minimize_to_tray':
                continue
            title = _str_constant(node.args[0])
            subtitle = _str_constant(node.args[1])
            self.assertEqual(title, '关闭时最小化到托盘')
            self.assertIsNotNone(subtitle)
            self.assertLessEqual(len(subtitle), MAX_DESC_CHARS)
            found = True
        self.assertTrue(found)


@unittest.skipUnless(_has_gi(), 'PyGObject not available')
class TrayLayoutTests(unittest.TestCase):
    def test_layout_entry_builds_valid_menu_variant(self):
        from gi.repository import GLib  # noqa: E402
        from ui.tray import MENU_REVISION, _layout_entry  # noqa: E402

        entry = _layout_entry(0, -1)
        variant = GLib.Variant('(u(ia{sv}av))', (MENU_REVISION, entry))
        revision, root = variant.unpack()
        self.assertEqual(revision, MENU_REVISION)
        self.assertEqual(root[0], 0)
        self.assertEqual([child[0] for child in root[2]], [1, 2, 3])
        self.assertEqual(root[2][0][1]['label'], '显示窗口')
        self.assertEqual(root[2][2][1]['label'], '退出')


class _FakeConn:
    def __init__(self, error=None):
        self.error = error

    def call_finish(self, _result):
        if self.error is not None:
            raise self.error


class _FakeParams:
    def __init__(self, value):
        self._value = value

    def unpack(self):
        return self._value


class _FakeBus:
    def __init__(self, watchers=(), host_registered=True, query_error=None):
        self.watchers = set(watchers)
        self.host_registered = host_registered
        self.query_error = query_error
        self.calls = []
        self.signal_subscriptions = []
        self.unsubscribed = []
        self.unregistered = []
        self._next_id = 100

    def _next(self):
        self._next_id += 1
        return self._next_id

    def register_object(self, *_args):
        return self._next()

    def signal_subscribe(self, sender, iface, member, path, _arg0, _flags,
                         callback):
        sid = self._next()
        self.signal_subscriptions.append(
            (sid, sender, iface, member, path, callback))
        return sid

    def call_sync(self, service, path, iface, method, params, _reply_type,
                  _flags, _timeout, _cancellable):
        from gi.repository import GLib  # noqa: E402

        args = params.unpack()
        if service == 'org.freedesktop.DBus' and method == 'NameHasOwner':
            return GLib.Variant('(b)', (args[0] in self.watchers,))
        if (iface == 'org.freedesktop.DBus.Properties'
                and method == 'Get'):
            if self.query_error is not None:
                raise self.query_error
            return GLib.Variant(
                '(v)', (GLib.Variant('b', self.host_registered),))
        raise AssertionError((service, path, iface, method, args))

    def call(self, service, path, iface, method, params, _reply_type, _flags,
             _timeout, _cancellable, callback, user_data):
        self.calls.append({
            'service': service,
            'path': path,
            'iface': iface,
            'method': method,
            'args': params.unpack(),
            'callback': callback,
            'user_data': user_data,
        })

    def signal_unsubscribe(self, sid):
        self.unsubscribed.append(sid)

    def unregister_object(self, oid):
        self.unregistered.append(oid)
        return True


@contextlib.contextmanager
def _patched_tray_bus(bus, owner_id=77):
    import ui.tray as tray_mod  # noqa: E402

    unown_calls = []

    def fake_unown(oid):
        unown_calls.append(oid)

    with mock.patch.object(tray_mod.Gio, 'bus_get_sync', return_value=bus), \
         mock.patch.object(
             tray_mod.Gio, 'bus_own_name_on_connection',
             return_value=owner_id), \
         mock.patch.object(
             tray_mod.Gio, 'bus_unown_name', side_effect=fake_unown), \
         mock.patch.object(
             tray_mod, 'load_icon_pixmaps', return_value=[]):
        yield unown_calls


def _bare_tray():
    import ui.tray as tray_mod  # noqa: E402

    tray = object.__new__(tray_mod.TrayIcon)
    tray._closed = False
    tray._owned = True
    tray._watchers = set()
    tray._registered = set()
    tray._host_ok = {}
    tray._host_signal_ids = []
    tray._bus = None
    tray.available = False
    return tray


WATCHER = 'org.kde.StatusNotifierWatcher'
WATCHER_IFACE = 'org.kde.StatusNotifierWatcher'
WATCHER_PATH = '/StatusNotifierWatcher'


@unittest.skipUnless(_has_gi(), 'PyGObject not available')
class TrayAvailableTests(unittest.TestCase):
    def test_available_requires_watcher_host_and_registration(self):
        from ui.tray import TrayIcon  # noqa: F401

        tray = _bare_tray()
        tray._update_available()
        self.assertFalse(tray.available)

        tray._watchers.add(WATCHER)
        tray._update_available()
        self.assertFalse(tray.available)

        tray._host_ok[WATCHER] = True
        tray._update_available()
        self.assertFalse(tray.available)

        tray._registered.add(WATCHER)
        tray._owned = False
        tray._update_available()
        self.assertFalse(tray.available)

        tray._owned = True
        tray._update_available()
        self.assertTrue(tray.available)

        tray._host_ok[WATCHER] = False
        tray._update_available()
        self.assertFalse(tray.available)

        tray._closed = True
        tray._host_ok[WATCHER] = True
        tray._update_available()
        self.assertFalse(tray.available)

    def test_dbus_error_domain_matches_real_glib_error(self):
        from gi.repository import Gio, GLib  # noqa: E402
        from ui.tray import _dbus_error_is_unsupported  # noqa: E402

        domain = GLib.quark_from_string('g-dbus-error-quark')
        unsupported = GLib.Error.new_literal(
            domain, 'no such property', Gio.DBusError.UNKNOWN_PROPERTY)
        self.assertTrue(_dbus_error_is_unsupported(unsupported))
        transient = GLib.Error.new_literal(
            domain, 'message timed out', Gio.DBusError.NO_REPLY)
        self.assertFalse(_dbus_error_is_unsupported(transient))

    def test_query_host_registered_and_fallback(self):
        from gi.repository import GLib  # noqa: E402

        tray = _bare_tray()
        bus = _FakeBus()
        tray._bus = bus

        bus.host_registered = True
        self.assertTrue(tray._query_host_registered(WATCHER))
        bus.host_registered = False
        self.assertFalse(tray._query_host_registered(WATCHER))
        bus.query_error = GLib.Error(
            'GDBus.Error:org.freedesktop.DBus.Error.UnknownProperty: '
            'no such property')
        self.assertTrue(tray._query_host_registered(WATCHER))
        bus.query_error = GLib.Error(
            'GDBus.Error:org.freedesktop.DBus.Error.NoReply: '
            'message timed out')
        self.assertFalse(tray._query_host_registered(WATCHER))

        tray._bus = None
        self.assertFalse(tray._query_host_registered(WATCHER))

    def test_registration_success_and_failure(self):
        from gi.repository import GLib  # noqa: E402

        tray = _bare_tray()
        tray._watchers.add(WATCHER)
        tray._host_ok[WATCHER] = True

        stderr = io.StringIO()
        conn = _FakeConn(error=GLib.Error('permission denied'))
        with contextlib.redirect_stderr(stderr):
            tray._on_registered(conn, object(), WATCHER)
        self.assertFalse(tray.available)
        self.assertNotIn(WATCHER, tray._registered)
        warning = stderr.getvalue()
        self.assertIn(f'tray: register with {WATCHER} failed:', warning)
        self.assertIn('permission denied', warning)

        tray._on_registered(_FakeConn(), object(), WATCHER)
        self.assertIn(WATCHER, tray._registered)
        self.assertTrue(tray.available)

    def test_host_signals_update_available_and_reregister(self):
        from ui.tray import TrayIcon  # noqa: F401

        bus = _FakeBus(watchers={WATCHER}, host_registered=False)
        with _patched_tray_bus(bus):
            tray = TrayIcon(lambda: None, lambda: None)
            self.assertFalse(tray.available)
            self.assertEqual(tray._host_ok[WATCHER], False)
            tray._on_name_acquired(bus, tray._bus_name)
            self.assertEqual(len(bus.calls), 1)
            self.assertEqual(bus.calls[0]['service'], WATCHER)
            bus.calls[0]['callback'](
                _FakeConn(), object(), bus.calls[0]['user_data'])
            self.assertFalse(tray.available)

            bus.host_registered = True
            tray._on_host_status_signal(
                bus, None, WATCHER_PATH, WATCHER_IFACE,
                'StatusNotifierHostRegistered', None)
            self.assertTrue(tray.available)
            self.assertEqual(len(bus.calls), 2)

            bus.host_registered = False
            tray._on_host_status_signal(
                bus, None, WATCHER_PATH, WATCHER_IFACE,
                'StatusNotifierHostUnregistered', None)
            self.assertFalse(tray.available)
            self.assertEqual(len(bus.calls), 2)

            bus.host_registered = True
            params = _FakeParams((
                WATCHER_IFACE,
                {'IsStatusNotifierHostRegistered': True},
                []))
            tray._on_watcher_properties_changed(
                bus, None, WATCHER_PATH, 'org.freedesktop.DBus.Properties',
                'PropertiesChanged', params)
            self.assertTrue(tray.available)
            self.assertEqual(len(bus.calls), 3)

    def test_lifecycle_signal_watcher_restart_and_cleanup(self):
        from gi.repository import GLib  # noqa: E402
        from ui.tray import TrayIcon  # noqa: E402

        bus = _FakeBus(watchers={WATCHER}, host_registered=True)
        with _patched_tray_bus(bus) as unown_calls:
            tray = TrayIcon(lambda: None, lambda: None)
            self.assertFalse(hasattr(tray, '_registration_ids'))
            self.assertFalse(tray.available)
            self.assertEqual(tray._watchers, {WATCHER})

            subs = {
                (sender, iface, member, path)
                for _sid, sender, iface, member, path, _cb
                in bus.signal_subscriptions
            }
            self.assertIn(
                (None, WATCHER_IFACE, 'StatusNotifierHostRegistered',
                 WATCHER_PATH), subs)
            self.assertIn(
                (None, WATCHER_IFACE, 'StatusNotifierHostUnregistered',
                 WATCHER_PATH), subs)
            self.assertEqual(len(tray._host_signal_ids), 3)

            tray._on_name_acquired(bus, tray._bus_name)
            self.assertFalse(tray.available)
            self.assertEqual(len(bus.calls), 1)
            call = bus.calls[-1]
            call['callback'](_FakeConn(), object(), call['user_data'])
            self.assertTrue(tray.available)

            # Existing watcher disappears: state is cleared, available False.
            gone = GLib.Variant('(sss)', (WATCHER, ':1.1', ''))
            tray._on_name_owner_changed(
                bus, None, '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                'NameOwnerChanged', gone)
            self.assertFalse(tray.available)
            self.assertNotIn(WATCHER, tray._watchers)
            self.assertNotIn(WATCHER, tray._registered)
            self.assertNotIn(WATCHER, tray._host_ok)

            # Watcher restarts: re-query host and re-register.
            bus.calls.clear()
            arrived = GLib.Variant('(sss)', (WATCHER, '', ':1.2'))
            tray._on_name_owner_changed(
                bus, None, '/org/freedesktop/DBus', 'org.freedesktop.DBus',
                'NameOwnerChanged', arrived)
            self.assertIn(WATCHER, tray._watchers)
            self.assertFalse(tray.available)
            self.assertEqual(len(bus.calls), 1)
            call = bus.calls[-1]
            call['callback'](_FakeConn(), object(), call['user_data'])
            self.assertTrue(tray.available)

            tray._on_name_lost(bus, tray._bus_name)
            self.assertFalse(tray.available)

            signal_ids = {tray._signal_id, *tray._host_signal_ids}
            object_ids = {tray._sni_id, tray._menu_id}
            tray.close()
            self.assertFalse(tray.available)
            self.assertEqual(set(bus.unsubscribed), signal_ids)
            self.assertEqual(set(bus.unregistered), object_ids)
            self.assertEqual(unown_calls, [77])
            self.assertFalse(tray._watchers)
            self.assertFalse(tray._registered)
            self.assertFalse(tray._host_ok)
            self.assertFalse(tray._host_signal_ids)
            self.assertTrue(tray._closed)

            # Closing twice is a no-op and does not leak duplicate calls.
            tray.close()
            self.assertEqual(len(bus.unsubscribed), len(signal_ids))
            self.assertEqual(len(bus.unregistered), len(object_ids))
            self.assertEqual(len(unown_calls), 1)


class AppSignalTests(unittest.TestCase):
    def setUp(self):
        self._saved = {name: sys.modules.get(name)
                       for name in ('gi', 'gi.repository', 'ui.app', 'ui.tray')}
        self.signal_calls = []
        self.idle_calls = []
        self.timeout_calls = []
        self.removed_sources = []
        outer = self

        class FakeApplication:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.quit_calls = 0
                self.base_shutdown_calls = 0

            def quit(self):
                self.quit_calls += 1

            @classmethod
            def do_shutdown(cls, app):
                app.base_shutdown_calls += 1

        class FakeWindow:
            def __init__(self, *args, **kwargs):
                pass

        self.message_dialogs = []

        class FakeMessageDialog:
            def __init__(self, **kwargs):
                self.kwargs = kwargs
                self.responses = []
                self.presented = False
                self.closed = False
                outer.message_dialogs.append(self)

            def add_response(self, *args):
                self.responses.append(args)

            def set_response_appearance(self, *args):
                pass

            def set_default_response(self, *args):
                pass

            def set_close_response(self, *args):
                pass

            def connect(self, *args):
                pass

            def present(self):
                self.presented = True

            def close(self):
                self.closed = True

        def unix_signal_add(priority, signum, callback):
            outer.signal_calls.append((priority, signum, callback))
            return len(outer.signal_calls)

        def idle_add(callback, *args):
            outer.idle_calls.append((callback, args))
            return len(outer.idle_calls)

        def timeout_add(interval, callback, *args):
            outer.timeout_calls.append((interval, callback, args))
            return 100 + len(outer.timeout_calls)

        def source_remove(source_id):
            outer.removed_sources.append(source_id)
            return True

        fake_glib = types.SimpleNamespace(
            PRIORITY_DEFAULT=0,
            unix_signal_add=unix_signal_add,
            idle_add=idle_add,
            timeout_add=timeout_add,
            source_remove=source_remove,
        )
        fake_repo = types.ModuleType('gi.repository')
        fake_repo.Adw = types.SimpleNamespace(
            Application=FakeApplication, ApplicationWindow=FakeWindow,
            MessageDialog=FakeMessageDialog)
        fake_repo.Gtk = types.SimpleNamespace()
        fake_repo.GdkPixbuf = types.SimpleNamespace()
        fake_repo.Gio = types.SimpleNamespace()
        fake_repo.GLib = fake_glib
        fake_gi = types.ModuleType('gi')
        fake_gi.require_version = lambda *a, **kw: None
        fake_gi.repository = fake_repo
        for name in ('gi', 'gi.repository', 'ui.app', 'ui.tray'):
            sys.modules.pop(name, None)
        sys.modules['gi'] = fake_gi
        sys.modules['gi.repository'] = fake_repo
        import ui.app as app_mod
        self.app_mod = app_mod
        self.fake_glib = fake_glib
        self.FakeWindow = FakeWindow
        self.engine = mock.Mock()
        self.app = self._new_app(self.engine)

    def _new_app(self, engine=None):
        with mock.patch.object(self.app_mod, 'Config',
                               return_value=mock.Mock()), \
                mock.patch.object(self.app_mod, 'Engine',
                                  return_value=engine or mock.Mock()):
            return self.app_mod.App()

    def tearDown(self):
        for name, value in self._saved.items():
            if value is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = value

    def test_registers_sigterm_sigint_sighup_and_quits_normally(self):
        app = self.app
        app._install_signal_handlers()
        self.assertEqual([s for _p, s, _cb in self.signal_calls],
                         [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
        self.assertEqual(len(app._signal_sources), 3)
        # Installing twice must not register duplicate sources.
        app._install_signal_handlers()
        self.assertEqual(len(self.signal_calls), 3)
        win = mock.Mock()
        app.win = win
        callback = self.signal_calls[0][2]
        # Signal sources stay installed (return True) until do_shutdown.
        self.assertTrue(callback())
        self.assertTrue(app._quitting)
        self.assertEqual(win.close.call_count, 1)
        # A second signal during cleanup is handled idempotently.
        self.assertTrue(callback())
        self.assertEqual(win.close.call_count, 1)
        # With no window the app quits directly.
        app2 = self._new_app()
        app2.win = None
        app2._on_quit_signal()
        app2._on_quit_signal()
        self.assertTrue(app2._quitting)
        self.assertEqual(app2.quit_calls, 1)

    def test_quit_signal_forces_exit_during_privileged_operation(self):
        app = self.app
        win = mock.Mock()
        app.win = win
        app._uninstall_in_progress = True
        app._show_operation_in_progress_dialog = mock.Mock()
        self.assertTrue(app._on_quit_signal())
        self.assertTrue(app._quitting)
        win.close.assert_called_once_with()
        self.assertFalse(app._show_operation_in_progress_dialog.called)

    def test_shutdown_join_privileged_thread_is_bounded(self):
        app = self.app
        app.win = mock.Mock()
        app.tray = mock.Mock()
        timeouts = []

        class StuckPrivilegedThread:
            def is_alive(self):
                return True

            def join(self, timeout=None):
                timeouts.append(timeout)

        app._privileged_thread = StuckPrivilegedThread()
        app.do_shutdown()
        self.assertEqual(len(timeouts), 1)
        self.assertIsNotNone(timeouts[0])
        self.assertGreater(timeouts[0], 0)
        self.assertLessEqual(timeouts[0], 5)
        self.assertTrue(app.tray.close.called)
        self.assertEqual(app.base_shutdown_calls, 1)

    def test_handle_signal_sync_first_quits_then_repeat_hard_exits(self):
        app = self.app
        win = mock.Mock()
        app.win = win
        exit_mock = mock.Mock()
        with mock.patch.object(self.app_mod.os, '_exit', exit_mock), \
                mock.patch.object(
                    self.app_mod.appimage, 'cancel_active_setup',
                    return_value=False, create=True):
            app._handle_signal_sync(signal.SIGTERM)
            self.assertTrue(app._quitting)
            self.assertEqual(win.close.call_count, 1)
            exit_mock.assert_not_called()

            app._handle_signal_sync(signal.SIGTERM)
            self.assertEqual(win.close.call_count, 1)
            exit_mock.assert_called_once_with(128 + signal.SIGTERM)

    def test_python_signal_handler_escalates_repeated_signal(self):
        app = self.app
        win = mock.Mock()
        app.win = win
        installed = {}

        def fake_signal(sig, handler):
            installed[sig] = handler
            return signal.SIG_DFL

        with mock.patch.object(
                self.app_mod.signal, 'signal',
                side_effect=fake_signal), \
                mock.patch.object(
                    self.app_mod.signal, 'getsignal',
                    return_value=signal.SIG_DFL), \
                mock.patch.object(
                    self.app_mod.os, '_exit', mock.Mock()) as exit_mock, \
                mock.patch.object(
                    self.app_mod.appimage, 'cancel_active_setup',
                    return_value=False, create=True):
            app._install_signal_handlers()
            self.assertIn(signal.SIGTERM, installed)
            handler = installed[signal.SIGTERM]
            handler(signal.SIGTERM, None)
            self.assertTrue(app._quitting)
            self.assertEqual(win.close.call_count, 1)
            exit_mock.assert_not_called()
            handler(signal.SIGTERM, None)
            exit_mock.assert_called_once_with(128 + signal.SIGTERM)

    def test_fallback_signal_handler_escalates_second_signal(self):
        app = self.app
        win = mock.Mock()
        app.win = win
        self.fake_glib.unix_signal_add = None
        installed = {}

        def fake_signal(sig, handler):
            installed[sig] = handler
            return signal.SIG_DFL

        with mock.patch.object(
                self.app_mod.signal, 'signal',
                side_effect=fake_signal), \
                mock.patch.object(
                    self.app_mod.signal, 'getsignal',
                    return_value=signal.SIG_DFL), \
                mock.patch.object(
                    self.app_mod.os, '_exit', mock.Mock()) as exit_mock, \
                mock.patch.object(
                    self.app_mod.appimage, 'cancel_active_setup',
                    return_value=False, create=True):
            app._install_signal_handlers()
            handler = installed[signal.SIGINT]
            handler(signal.SIGINT, None)
            self.assertEqual(app._pending_quit_signal, signal.SIGINT)
            self.assertFalse(app._quitting)
            self.assertFalse(win.close.called)
            exit_mock.assert_not_called()
            handler(signal.SIGINT, None)
            exit_mock.assert_called_once_with(128 + signal.SIGINT)

    def test_shutdown_cancels_stuck_privileged_thread(self):
        app = self.app
        app.tray = mock.Mock()
        joins = []

        class StuckPrivilegedThread:
            def is_alive(self):
                return True

            def join(self, timeout=None):
                joins.append(timeout)

        app._privileged_thread = StuckPrivilegedThread()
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
        self.assertTrue(app.tray.close.called)
        self.assertEqual(app.base_shutdown_calls, 1)

    def test_signal_source_removal_is_idempotent_and_restores_handlers(self):
        app = self.app
        installed = {}
        previous = {
            signal.SIGTERM: 'prev-term',
            signal.SIGINT: 'prev-int',
            signal.SIGHUP: 'prev-hup',
        }

        def fake_getsignal(sig):
            return installed.get(sig, previous[sig])

        def fake_signal(sig, handler):
            installed[sig] = handler

        with mock.patch.object(
                self.app_mod.signal, 'signal',
                side_effect=fake_signal), \
                mock.patch.object(
                    self.app_mod.signal, 'getsignal',
                    side_effect=fake_getsignal):
            app._install_signal_handlers()
            app._install_signal_handlers()
            self.assertEqual(len(self.signal_calls), 3)
            self.assertEqual(set(installed), set(previous))
            sources = list(app._signal_sources)
            app._remove_signal_sources()
            self.assertEqual(
                sorted(self.removed_sources), sorted(sources))
            self.assertEqual(app._signal_sources, [])
            self.assertEqual(installed, previous)
            removed_count = len(self.removed_sources)
            app._remove_signal_sources()
            self.assertEqual(len(self.removed_sources), removed_count)
            self.assertEqual(installed, previous)

    def test_fallback_signal_handler_sets_flag_and_timeout_polls(self):
        app = self.app
        self.fake_glib.unix_signal_add = None
        installed = {}
        with mock.patch.object(
                self.app_mod.signal, 'signal',
                side_effect=lambda sig, handler: installed.setdefault(sig, handler)):
            app._install_signal_handlers()
        self.assertEqual(set(installed), {signal.SIGTERM, signal.SIGINT, signal.SIGHUP})
        self.assertEqual(len(self.timeout_calls), 1)
        self.assertIn(100 + 1, app._signal_sources)
        app.win = mock.Mock()
        installed[signal.SIGTERM](signal.SIGTERM, None)
        # The fallback handler only records the signal; no GLib call.
        self.assertEqual(self.idle_calls, [])
        self.assertEqual(app._pending_quit_signal, signal.SIGTERM)
        self.assertFalse(app._quitting)
        _interval, poll, _args = self.timeout_calls[0]
        self.assertTrue(poll())
        self.assertTrue(app._quitting)
        self.assertTrue(app.win.close.called)
        self.assertIsNone(app._pending_quit_signal)

    def test_bridge_subtitle_shows_short_warning_in_off_and_usb_states(self):
        text_off = self.app_mod._bridge_status_subtitle({
            'bridge': 'off',
            'bridge_error': '原始错误；恢复 playstation 驱动失败: 权限不足',
        })
        self.assertIn('桥接', text_off)
        self.assertLessEqual(len(text_off), MAX_DESC_CHARS)
        text_cleanup = self.app_mod._bridge_status_subtitle({
            'bridge': 'off',
            'bridge_cleanup_errors': ['恢复原始蓝牙输入节点权限失败: denied'],
            'bridge_error': 'boom',
        })
        self.assertIn('清理', text_cleanup)
        self.assertLessEqual(len(text_cleanup), MAX_DESC_CHARS)
        text_driver = self.app_mod._bridge_status_subtitle({
            'bridge': 'usb',
            'bridge_driver_error': '恢复 playstation 驱动失败: 权限不足',
            'bridge_error': '恢复 playstation 驱动失败: 权限不足',
        })
        self.assertIn('USB', text_driver)
        self.assertIn('驱动', text_driver)
        self.assertLessEqual(len(text_driver), MAX_DESC_CHARS)
        text_clean_usb = self.app_mod._bridge_status_subtitle({
            'bridge': 'usb', 'bridge_error': None,
            'bridge_cleanup_errors': [],
        })
        self.assertEqual(text_clean_usb, 'USB 直连，无需桥接')
        self.assertEqual(
            self.app_mod._bridge_status_subtitle({'bridge': 'off'}),
            '关闭')
        self.assertLessEqual(
            len(self.app_mod._bridge_warning_text({
                'bridge_cleanup_errors': ['x' * 200]})),
            MAX_DESC_CHARS)

    def test_shutdown_stops_engine_and_closes_tray_even_on_error(self):
        app = self.app
        app.tray = mock.Mock()
        app.do_shutdown()
        self.assertTrue(self.engine.stop.called)
        self.assertTrue(app.tray.close.called)
        self.assertEqual(app.base_shutdown_calls, 1)
        # Engine stop errors must not skip tray/base shutdown.
        engine2 = mock.Mock()
        engine2.stop.side_effect = RuntimeError('stop boom')
        app2 = self._new_app(engine2)
        app2.tray = mock.Mock()
        app2.do_shutdown()
        self.assertTrue(app2.engine.stop.called)
        self.assertTrue(app2.tray.close.called)
        self.assertEqual(app2.base_shutdown_calls, 1)

    def test_shutdown_removes_installed_signal_sources(self):
        app = self.app
        app._install_signal_handlers()
        sources = list(app._signal_sources)
        self.assertTrue(sources)
        app.do_shutdown()
        self.assertEqual(sorted(self.removed_sources), sorted(sources))
        self.assertEqual(app._signal_sources, [])

    def test_diag_status_texts_are_short_for_all_states(self):
        texts = self.app_mod._diag_status_texts()
        self.assertTrue(all(len(v) <= MAX_DESC_CHARS
                            for v in texts.values()))
        summary = {
            'driver': {'ok': True, 'missing': []},
            'dependencies': {'ok': True, 'missing': []},
            'permission': {'ok': True, 'missing': [], 'outdated': []},
        }
        texts = self.app_mod._diag_status_texts(summary)
        self.assertIn('正常', texts['driver'])
        self.assertIn('正常', texts['dependencies'])
        self.assertEqual(texts['permission'], '已配置')
        summary = {
            'driver': {'ok': False, 'missing': ['hid-playstation']},
            'dependencies': {'ok': False,
                             'missing': ['numpy', 'scipy', 'gi', 'pactl']},
            'permission': {'ok': False,
                           'missing': ['udev 规则', '权限 helper', 'sudoers'],
                           'outdated': ['vhci 权限']},
        }
        texts = self.app_mod._diag_status_texts(summary)
        self.assertTrue(all(len(v) <= MAX_DESC_CHARS
                            for v in texts.values()))
        summary['permission'] = {
            'ok': True, 'missing': [], 'outdated': [],
            'unverified': ['sudoers'],
        }
        texts = self.app_mod._diag_status_texts(summary)
        self.assertIn('未确认', texts['permission'])
        self.assertLessEqual(len(texts['permission']), MAX_DESC_CHARS)
        texts = self.app_mod._diag_status_texts(error='line1\nline2' + 'x' * 200)
        self.assertTrue(all(len(v) <= MAX_DESC_CHARS
                            for v in texts.values()))
        self.assertIn('检测失败', texts['driver'])
        self.assertNotIn('\n', texts['driver'])

    def test_diagnostics_warning_state_severity(self):
        state_fn = self.app_mod._diagnostics_warning_state
        ok_summary = {
            'driver': {'ok': True, 'missing': []},
            'dependencies': {'ok': True, 'missing': []},
            'permission': {'ok': True, 'missing': [], 'outdated': []},
        }
        self.assertIsNone(state_fn(ok_summary))
        missing = dict(ok_summary)
        missing['permission'] = {
            'ok': False, 'missing': ['udev 规则'], 'outdated': [],
            'unverified': [],
        }
        severity, message = state_fn(missing)
        self.assertEqual(severity, 'error')
        self.assertIn('配置页', message)
        outdated = dict(ok_summary)
        outdated['permission'] = {
            'ok': False, 'missing': [], 'outdated': ['sudoers'],
            'unverified': [],
        }
        severity, message = state_fn(outdated)
        self.assertEqual(severity, 'error')
        unverified = dict(ok_summary)
        unverified['permission'] = {
            'ok': False, 'missing': [], 'outdated': [],
            'unverified': ['sudoers'],
        }
        severity, message = state_fn(unverified)
        self.assertEqual(severity, 'warning')
        self.assertIn('未确认', message)
        bad_driver = dict(ok_summary)
        bad_driver['driver'] = {'ok': False, 'missing': ['vhci-hcd']}
        severity, message = state_fn(bad_driver)
        self.assertEqual(severity, 'error')
        self.assertIn('驱动', message)
        severity, message = state_fn(error='boom\nline')
        self.assertEqual(severity, 'warning')
        self.assertIn('检测失败', message)

    def test_setup_finished_refreshes_without_rewriting_first_run_marker(self):
        app = self.app
        app.win = mock.Mock()
        app._setup_in_progress = True
        with mock.patch.object(
                self.app_mod.appimage, 'mark_first_run_prompted') as mark:
            app._on_setup_finished(True, 'done')
        mark.assert_not_called()
        self.assertFalse(app._setup_in_progress)
        self.assertTrue(app.win._refresh_diagnostics.called)
        dialog = app._setup_result_dialog
        self.assertEqual(dialog.kwargs.get('heading'), '系统权限配置完成')
        self.assertTrue(dialog.presented)
        self.assertEqual(
            dialog.responses, [('ok', '好的')])

    def test_uninstall_system_worker_reports_and_refreshes(self):
        app = self.app
        app.win = mock.Mock()
        with mock.patch.object(
                self.app_mod.appimage, 'run_uninstall_system',
                return_value=(True, 'ok')) as run, \
                mock.patch.object(
                    self.app_mod.appimage, 'mark_first_run_prompted') as mark, \
                mock.patch.object(self.app_mod.threading, 'Thread') as thread_cls:
            app._start_uninstall_system()
            self.assertTrue(app._uninstall_in_progress)
            thread_cls.return_value.start.assert_called_once()
            target = thread_cls.call_args.kwargs['target']
            target()
            run.assert_called_once_with()
            self.assertTrue(self.idle_calls)
            callback, args = self.idle_calls[-1]
            callback(*args)
            # Engine restart is asynchronous; run its worker explicitly.
            self.assertFalse(app.engine.start.called)
            start_target = thread_cls.call_args.kwargs['target']
            start_target()
        self.assertTrue(app.engine.stop.called)
        self.assertFalse(app._uninstall_in_progress)
        self.assertTrue(app.engine.start.called)
        mark.assert_not_called()
        self.assertTrue(app.win._refresh_diagnostics.called)
        dialog = app._setup_result_dialog
        self.assertEqual(dialog.kwargs.get('heading'), '系统权限卸载完成')
        self.assertEqual(dialog.kwargs.get('body'), '系统级权限配置已移除。')

    def test_reset_config_and_restart_reexecs_ui(self):
        app = self.app
        with mock.patch.object(self.app_mod.os, 'execv') as execv:
            app._reset_config_and_restart()
        app.config.reset.assert_called_once_with()
        self.assertTrue(app.engine.stop.called)
        execv.assert_called_once()
        _filename, argv = execv.call_args[0]
        self.assertEqual(argv[-2:], ['-m', 'ui.app'])
        self.assertTrue(app._quitting)

    def test_reset_config_blocked_during_privileged_operation(self):
        app = self.app
        app.win = mock.Mock()
        app._uninstall_in_progress = True
        with mock.patch.object(self.app_mod.os, 'execv') as execv:
            app._reset_config_and_restart()
        app.config.reset.assert_not_called()
        execv.assert_not_called()
        self.assertEqual(
            app._setup_result_dialog.kwargs.get('heading'), '操作进行中')

    def test_reset_config_failure_shows_dialog_without_restart(self):
        app = self.app
        app.win = mock.Mock()
        app.config.reset.side_effect = OSError('readonly')
        with mock.patch.object(self.app_mod.os, 'execv') as execv:
            app._reset_config_and_restart()
        execv.assert_not_called()
        self.assertEqual(
            app._setup_result_dialog.kwargs.get('heading'), '重置配置失败')
        self.assertIn('readonly',
                      app._setup_result_dialog.kwargs.get('body', ''))

    def test_restart_exec_failure_falls_back_to_quit(self):
        app = self.app
        with mock.patch.object(
                self.app_mod.os, 'execv', side_effect=OSError('nope')):
            app._restart_application()
        self.assertEqual(app.quit_calls, 1)

    def test_diagnostics_refresh_while_loading_is_queued(self):
        win = self.app_mod.MainWindow.__new__(self.app_mod.MainWindow)
        win._diag_loading = True
        win._diag_refresh_pending = False
        win._refresh_diagnostics()
        self.assertTrue(win._diag_refresh_pending)
        win._diag_loading = False
        win._diag_report = {'stale': True}
        win._diag_summary = {'stale': True}
        win._diag_error = None
        with mock.patch.object(win, '_update_diag_rows'), \
                mock.patch.object(win, '_refresh_diagnostics') as again:
            win._on_diagnostics_done(None, None, 'boom')
        again.assert_called_once_with()
        self.assertFalse(win._diag_refresh_pending)
        self.assertIsNone(win._diag_report)
        self.assertIsNone(win._diag_summary)
        self.assertEqual(win._diag_error, 'boom')


@unittest.skipUnless(_has_gi(), 'PyGObject not available')
class TrayPixbufTests(unittest.TestCase):
    def test_pixbuf_to_argb_byte_order(self):
        from gi.repository import GdkPixbuf, GLib  # noqa: E402
        from ui.tray import _pixbuf_to_argb  # noqa: E402

        rgba = bytes([
            255, 0, 0, 255,
            0, 255, 0, 128,
            0, 0, 255, 0,
            1, 2, 3, 4,
        ])
        pixbuf = GdkPixbuf.Pixbuf.new_from_bytes(
            GLib.Bytes.new(rgba), GdkPixbuf.Colorspace.RGB, True, 8,
            2, 2, 8)
        self.assertEqual(_pixbuf_to_argb(pixbuf), bytes([
            255, 255, 0, 0,
            128, 0, 255, 0,
            0, 0, 0, 255,
            4, 1, 2, 3,
        ]))


if __name__ == '__main__':
    unittest.main()
