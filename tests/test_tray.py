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

    def test_query_host_registered_and_fallback(self):
        from gi.repository import GLib  # noqa: E402

        tray = _bare_tray()
        bus = _FakeBus()
        tray._bus = bus

        bus.host_registered = True
        self.assertTrue(tray._query_host_registered(WATCHER))
        bus.host_registered = False
        self.assertFalse(tray._query_host_registered(WATCHER))
        bus.query_error = GLib.Error('property unsupported')
        self.assertTrue(tray._query_host_registered(WATCHER))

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
            Application=FakeApplication, ApplicationWindow=FakeWindow)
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
