"""Tests for tray-related config defaults and UI text constraints."""
from __future__ import annotations

import ast
import contextlib
import io
import os
import sys
import tempfile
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
