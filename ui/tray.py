"""Dependency-free system tray icon via StatusNotifierItem over D-Bus.

Implements the small subset of org.kde.StatusNotifierItem and
com.canonical.dbusmenu needed for a show/quit menu, so no AppIndicator or
GTK3 bindings are required. Works with KDE Plasma, XFCE, Cinnamon, and
GNOME's AppIndicator extension; when no watcher is running the tray stays
dormant and ``available`` is False.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import gi

gi.require_version('GdkPixbuf', '2.0')
from gi.repository import GdkPixbuf, Gio, GLib  # noqa: E402

APP_ID = 'dev.hpsy.DualSense'
ICON_NAME = 'dev.hpsy.DualSense'
ITEM_PATH = '/StatusNotifierItem'
MENU_PATH = '/StatusNotifierMenu'
WATCHER_PATH = '/StatusNotifierWatcher'
WATCHER_IFACE = 'org.kde.StatusNotifierWatcher'
SNI_IFACE = 'org.kde.StatusNotifierItem'
MENU_IFACE = 'com.canonical.dbusmenu'
WATCHER_NAMES = ('org.kde.StatusNotifierWatcher', 'org.freedesktop.StatusNotifierWatcher')

MENU_ROOT = 0
MENU_SHOW = 1
MENU_SEPARATOR = 2
MENU_QUIT = 3
MENU_REVISION = 1
REGISTRATION_RETRY_DELAYS = (1, 2, 4, 8, 16, 30)
MAX_REGISTRATION_RETRIES = len(REGISTRATION_RETRY_DELAYS)

_ITEM_XML = f"""
<node>
  <interface name="{SNI_IFACE}">
    <property name="Category" type="s" access="read"/>
    <property name="Id" type="s" access="read"/>
    <property name="Title" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="WindowId" type="i" access="read"/>
    <property name="IconName" type="s" access="read"/>
    <property name="IconPixmap" type="a(iiay)" access="read"/>
    <property name="OverlayIconName" type="s" access="read"/>
    <property name="OverlayIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionIconName" type="s" access="read"/>
    <property name="AttentionIconPixmap" type="a(iiay)" access="read"/>
    <property name="AttentionMovieName" type="s" access="read"/>
    <property name="ToolTip" type="(sa(iiay)ss)" access="read"/>
    <property name="ItemIsMenu" type="b" access="read"/>
    <property name="Menu" type="o" access="read"/>
    <method name="Activate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="SecondaryActivate">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="ContextMenu">
      <arg name="x" type="i" direction="in"/>
      <arg name="y" type="i" direction="in"/>
    </method>
    <method name="Scroll">
      <arg name="delta" type="i" direction="in"/>
      <arg name="orientation" type="s" direction="in"/>
    </method>
    <signal name="NewTitle"/>
    <signal name="NewIcon"/>
    <signal name="NewAttentionIcon"/>
    <signal name="NewOverlayIcon"/>
    <signal name="NewToolTip"/>
    <signal name="NewStatus">
      <arg name="status" type="s"/>
    </signal>
    <signal name="NewMenu"/>
  </interface>
</node>
"""

_MENU_XML = f"""
<node>
  <interface name="{MENU_IFACE}">
    <property name="Version" type="u" access="read"/>
    <property name="TextDirection" type="s" access="read"/>
    <property name="Status" type="s" access="read"/>
    <property name="IconThemePath" type="as" access="read"/>
    <method name="GetLayout">
      <arg name="parentId" type="i" direction="in"/>
      <arg name="recursionDepth" type="i" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="revision" type="u" direction="out"/>
      <arg name="layout" type="(ia{{sv}}av)" direction="out"/>
    </method>
    <method name="GetGroupProperties">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="propertyNames" type="as" direction="in"/>
      <arg name="properties" type="a(ia{{sv}})" direction="out"/>
    </method>
    <method name="GetProperty">
      <arg name="id" type="i" direction="in"/>
      <arg name="name" type="s" direction="in"/>
      <arg name="value" type="v" direction="out"/>
    </method>
    <method name="Event">
      <arg name="id" type="i" direction="in"/>
      <arg name="eventId" type="s" direction="in"/>
      <arg name="data" type="v" direction="in"/>
      <arg name="timestamp" type="u" direction="in"/>
    </method>
    <method name="EventGroup">
      <arg name="events" type="a(isvu)" direction="in"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <method name="AboutToShow">
      <arg name="id" type="i" direction="in"/>
      <arg name="needsUpdate" type="b" direction="out"/>
    </method>
    <method name="AboutToShowGroup">
      <arg name="ids" type="ai" direction="in"/>
      <arg name="updatesNeeded" type="ai" direction="out"/>
      <arg name="idErrors" type="ai" direction="out"/>
    </method>
    <signal name="ItemsPropertiesUpdated">
      <arg name="updatedProps" type="a(ia{{sv}})"/>
      <arg name="removedProps" type="a(ias)"/>
    </signal>
    <signal name="LayoutUpdated">
      <arg name="revision" type="u"/>
      <arg name="parent" type="i"/>
    </signal>
    <signal name="ItemActivationRequested">
      <arg name="id" type="i"/>
      <arg name="timestamp" type="u"/>
    </signal>
  </interface>
</node>
"""


def default_icon_dir() -> Path:
    root = Path(__file__).resolve().parent.parent
    return root / 'data' / 'icons' / 'hicolor'


def _pixbuf_to_argb(pixbuf) -> bytes:
    """SNI IconPixmap wants ARGB32 bytes in network (big-endian) order."""
    width = pixbuf.get_width()
    height = pixbuf.get_height()
    n_channels = pixbuf.get_n_channels()
    stride = pixbuf.get_rowstride()
    pixels = pixbuf.get_pixels()
    out = bytearray(width * height * 4)
    pos = 0
    for y in range(height):
        row = y * stride
        for x in range(width):
            off = row + x * n_channels
            r = pixels[off]
            g = pixels[off + 1]
            b = pixels[off + 2]
            a = pixels[off + 3] if n_channels >= 4 else 255
            out[pos] = a
            out[pos + 1] = r
            out[pos + 2] = g
            out[pos + 3] = b
            pos += 4
    return bytes(out)


def load_icon_pixmaps(icon_dir=None):
    """Return [(width, height, argb_bytes), ...] for the tray icon."""
    base = Path(icon_dir) if icon_dir else default_icon_dir()
    pixmaps = []
    for size in (24, 32, 48, 128, 256):
        path = base / f'{size}x{size}' / 'apps' / f'{ICON_NAME}.png'
        try:
            pixbuf = GdkPixbuf.Pixbuf.new_from_file(str(path))
        except GLib.Error:
            continue
        pixmaps.append((
            pixbuf.get_width(),
            pixbuf.get_height(),
            _pixbuf_to_argb(pixbuf),
        ))
    return pixmaps


def _glib_timeout_add(msec, callback):
    add = getattr(GLib, 'timeout_add', None)
    if add is None:
        return None
    try:
        return add(msec, callback)
    except Exception:
        return None


def _glib_source_remove(source_id):
    remove = getattr(GLib, 'source_remove', None)
    if remove is None:
        return
    try:
        remove(source_id)
    except Exception:
        pass


_UNSUPPORTED_DBUS_ERROR_TOKENS = (
    'org.freedesktop.DBus.Error.UnknownProperty',
    'org.freedesktop.DBus.Error.UnknownMethod',
    'org.freedesktop.DBus.Error.UnknownInterface',
    'org.freedesktop.DBus.Error.UnknownObject',
    'org.freedesktop.DBus.Error.NotSupported',
    'UnknownProperty',
    'UnknownMethod',
    'UnknownInterface',
    'NotSupported',
)


def _dbus_error_domain():
    quark_from_string = getattr(GLib, 'quark_from_string', None)
    if callable(quark_from_string):
        try:
            return quark_from_string('g-dbus-error-quark')
        except Exception:
            pass
    return None


def _dbus_error_is_unsupported(exc):
    """True only for D-Bus errors indicating the property/interface is absent.

    Timeouts, ServiceUnknown and other transient/transport errors must not
    be treated as "watcher usable".
    """
    dbus_error = getattr(Gio, 'DBusError', None)
    matches = getattr(exc, 'matches', None)
    domain = _dbus_error_domain()
    if dbus_error is not None and domain is not None and callable(matches):
        for name in ('UNKNOWN_PROPERTY', 'UNKNOWN_METHOD',
                     'UNKNOWN_INTERFACE', 'UNKNOWN_OBJECT',
                     'NOT_SUPPORTED'):
            code = getattr(dbus_error, name, None)
            if code is None:
                continue
            try:
                if exc.matches(domain, code):
                    return True
            except Exception:
                pass
    texts = []
    for attr in ('message',):
        try:
            value = getattr(exc, attr, None)
            if value:
                texts.append(str(value))
        except Exception:
            pass
    try:
        texts.append(str(exc))
    except Exception:
        pass
    text = '\n'.join(texts)
    return any(token in text for token in _UNSUPPORTED_DBUS_ERROR_TOKENS)


def menu_properties(item_id):
    if item_id == MENU_ROOT:
        return {'children-display': GLib.Variant('s', 'submenu')}
    if item_id == MENU_SHOW:
        return {
            'label': GLib.Variant('s', '显示窗口'),
            'enabled': GLib.Variant('b', True),
            'visible': GLib.Variant('b', True),
        }
    if item_id == MENU_SEPARATOR:
        return {
            'type': GLib.Variant('s', 'separator'),
            'visible': GLib.Variant('b', True),
        }
    if item_id == MENU_QUIT:
        return {
            'label': GLib.Variant('s', '退出'),
            'enabled': GLib.Variant('b', True),
            'visible': GLib.Variant('b', True),
        }
    return {}


def _layout_entry(item_id, depth):
    """Return a layout tuple (id, props, children) for GLib.Variant."""
    children = []
    if item_id == MENU_ROOT and depth != 0:
        child_depth = -1 if depth < 0 else depth - 1
        for child in (MENU_SHOW, MENU_SEPARATOR, MENU_QUIT):
            entry = _layout_entry(child, child_depth)
            children.append(GLib.Variant('(ia{sv}av)', entry))
    return (item_id, menu_properties(item_id), children)


class TrayIcon:
    """StatusNotifierItem registered on the session bus."""

    def __init__(self, on_show, on_quit, icon_dir=None, title='DualSense Linux'):
        self._on_show = on_show
        self._on_quit = on_quit
        self.title = title
        self._pixmaps = load_icon_pixmaps(icon_dir)
        self._watchers = set()
        self._registered = set()
        self._host_ok = {}
        self._owned = False
        self._closed = False
        self._host_signal_ids = []
        self._signal_id = None
        self._bus = None
        self._owner_id = None
        self._sni_id = None
        self._menu_id = None
        self._registrations_in_flight = set()
        self._retry_sources = {}
        self._retry_attempts = {}
        self._failed_watchers = set()
        self._name_lost = False
        self.available = False
        try:
            self._bus = Gio.bus_get_sync(Gio.BusType.SESSION, None)
            self._bus_name = f'org.kde.StatusNotifierItem-{os.getpid()}-1'
            sni_info = Gio.DBusNodeInfo.new_for_xml(_ITEM_XML).interfaces[0]
            menu_info = Gio.DBusNodeInfo.new_for_xml(_MENU_XML).interfaces[0]
            self._sni_id = self._bus.register_object(
                ITEM_PATH, sni_info, self._on_item_method,
                self._on_item_get_property, None)
            self._menu_id = self._bus.register_object(
                MENU_PATH, menu_info, self._on_menu_method,
                self._on_menu_get_property, None)
            self._signal_id = self._bus.signal_subscribe(
                'org.freedesktop.DBus', 'org.freedesktop.DBus',
                'NameOwnerChanged', '/org/freedesktop/DBus', None,
                Gio.DBusSignalFlags.NONE, self._on_name_owner_changed)
            self._subscribe_watcher_signals()
            for name in WATCHER_NAMES:
                if self._name_has_owner(name):
                    self._watchers.add(name)
                    self._host_ok[name] = self._query_host_registered(name)
            self._update_available()
            self._owner_id = Gio.bus_own_name_on_connection(
                self._bus, self._bus_name, Gio.BusNameOwnerFlags.NONE,
                self._on_name_acquired, self._on_name_lost)
        except GLib.Error:
            self.close()

    def _subscribe_watcher_signals(self):
        if self._bus is None:
            return
        for member in ('StatusNotifierHostRegistered',
                       'StatusNotifierHostUnregistered'):
            try:
                sid = self._bus.signal_subscribe(
                    None, WATCHER_IFACE, member, WATCHER_PATH, None,
                    Gio.DBusSignalFlags.NONE, self._on_host_status_signal)
            except GLib.Error:
                continue
            self._host_signal_ids.append(sid)
        try:
            sid = self._bus.signal_subscribe(
                None, 'org.freedesktop.DBus.Properties', 'PropertiesChanged',
                WATCHER_PATH, None, Gio.DBusSignalFlags.NONE,
                self._on_watcher_properties_changed)
        except GLib.Error:
            return
        self._host_signal_ids.append(sid)

    def _name_has_owner(self, name):
        try:
            result = self._bus.call_sync(
                'org.freedesktop.DBus', '/org/freedesktop/DBus',
                'org.freedesktop.DBus', 'NameHasOwner',
                GLib.Variant('(s)', (name,)), None,
                Gio.DBusCallFlags.NONE, 1000, None)
            return bool(result.unpack()[0])
        except GLib.Error:
            return False

    def _query_host_registered(self, watcher):
        if self._bus is None:
            return False
        try:
            result = self._bus.call_sync(
                watcher, WATCHER_PATH, 'org.freedesktop.DBus.Properties',
                'Get',
                GLib.Variant('(ss)', (
                    WATCHER_IFACE, 'IsStatusNotifierHostRegistered')),
                None, Gio.DBusCallFlags.NONE, 750, None)
            return bool(result.get_child_value(0).get_variant().get_boolean())
        except (GLib.Error, TypeError, ValueError, AttributeError) as exc:
            # Non-KDE watchers may not implement the property: keep the
            # historical "watcher present means usable" assumption only for
            # unsupported-interface errors.  Timeouts / unavailable services
            # must not be treated as available.
            return _dbus_error_is_unsupported(exc)

    @property
    def pending(self):
        """True while tray registration/ownership is still being established."""
        if self._closed:
            return False
        if getattr(self, '_registrations_in_flight', None):
            return True
        if getattr(self, '_retry_sources', None):
            return True
        if (getattr(self, '_owner_id', None) is not None
                and not self._owned
                and not getattr(self, '_name_lost', False)):
            return True
        if self._owned:
            failed = getattr(self, '_failed_watchers', None) or set()
            for watcher in self._watchers:
                if (watcher not in failed
                        and self._host_ok.get(watcher, False)
                        and watcher not in self._registered):
                    return True
        return False

    @property
    def failed(self):
        """True when tray registration permanently failed or ownership was lost."""
        if self._closed or self.available:
            return False
        if getattr(self, '_name_lost', False):
            return True
        if self.pending:
            return False
        return bool(getattr(self, '_failed_watchers', None))

    def _update_available(self):
        if self._closed or not self._owned:
            self.available = False
            return
        active = self._watchers & self._registered
        self.available = any(
            self._host_ok.get(watcher, False) for watcher in active)

    def _refresh_watcher_hosts(self, reregister=False):
        if self._closed:
            return
        became_available = []
        for watcher in list(self._watchers):
            was_available = self._host_ok.get(watcher, False)
            now_available = self._query_host_registered(watcher)
            self._host_ok[watcher] = now_available
            if now_available and not was_available:
                became_available.append(watcher)
        self._update_available()
        if reregister and self._owned:
            for watcher in became_available:
                self._cancel_registration_retry(watcher)
                self._register_with_watcher(watcher)

    def _on_host_status_signal(self, _conn, _sender, _path, _iface,
                               _signal, _params):
        self._refresh_watcher_hosts(reregister=True)

    def _on_watcher_properties_changed(self, _conn, _sender, _path, _iface,
                                       _signal, params):
        try:
            iface, changed, _invalidated = params.unpack()
        except (TypeError, ValueError):
            return
        if iface != WATCHER_IFACE:
            return
        if 'IsStatusNotifierHostRegistered' not in changed:
            return
        self._refresh_watcher_hosts(reregister=True)

    def _inflight_registrations(self):
        value = getattr(self, '_registrations_in_flight', None)
        if value is None:
            value = set()
            self._registrations_in_flight = value
        return value

    def _retry_state(self):
        sources = getattr(self, '_retry_sources', None)
        if sources is None:
            sources = {}
            self._retry_sources = sources
        attempts = getattr(self, '_retry_attempts', None)
        if attempts is None:
            attempts = {}
            self._retry_attempts = attempts
        return sources, attempts

    def _failed_state(self):
        failed = getattr(self, '_failed_watchers', None)
        if failed is None:
            failed = set()
            self._failed_watchers = failed
        return failed

    def _notify_show_window(self):
        callback = getattr(self, '_on_show', None)
        if callback is None:
            return
        try:
            callback()
        except Exception:
            pass

    def _mark_registration_failed(self, watcher):
        self._failed_state().add(watcher)
        sources, _attempts = self._retry_state()
        source_id = sources.pop(watcher, None)
        if source_id is not None:
            _glib_source_remove(source_id)
        self._update_available()
        print(f'tray: giving up registering with {watcher}',
              file=sys.stderr)
        if not self.available:
            self._notify_show_window()

    def _schedule_registration_retry(self, watcher):
        if self._closed or not self._owned:
            return
        if watcher not in self._watchers:
            return
        sources, attempts = self._retry_state()
        if watcher in sources:
            return
        attempt = attempts.get(watcher, 0) + 1
        if attempt > MAX_REGISTRATION_RETRIES:
            attempts[watcher] = attempt
            self._mark_registration_failed(watcher)
            return
        attempts[watcher] = attempt
        delays = REGISTRATION_RETRY_DELAYS
        delay = delays[min(attempt - 1, len(delays) - 1)]

        def retry():
            current_sources, _attempts = self._retry_state()
            current_sources.pop(watcher, None)
            if self._closed or not self._owned:
                return False
            if watcher not in self._watchers:
                return False
            if watcher not in self._registered:
                self._register_with_watcher(watcher)
            return False

        source_id = _glib_timeout_add(delay * 1000, retry)
        if source_id is not None:
            sources[watcher] = source_id
        else:
            self._mark_registration_failed(watcher)

    def _cancel_registration_retry(self, watcher):
        sources, attempts = self._retry_state()
        source_id = sources.pop(watcher, None)
        if source_id is not None:
            _glib_source_remove(source_id)
        attempts.pop(watcher, None)
        self._failed_state().discard(watcher)

    def _cancel_all_registration_retries(self):
        sources, attempts = self._retry_state()
        for watcher in list(sources):
            source_id = sources.pop(watcher)
            if source_id is not None:
                _glib_source_remove(source_id)
        attempts.clear()
        self._failed_state().clear()

    def _on_name_acquired(self, _conn, _name):
        if self._closed:
            return
        self._name_lost = False
        self._owned = True
        self._failed_state().clear()
        for watcher in list(self._watchers):
            self._host_ok[watcher] = self._query_host_registered(watcher)
        self._update_available()
        for watcher in list(self._watchers):
            self._cancel_registration_retry(watcher)
            self._register_with_watcher(watcher)

    def _on_name_lost(self, _conn, _name):
        if self._closed:
            return
        self._name_lost = True
        self._owned = False
        self._registered.clear()
        self._inflight_registrations().clear()
        self._cancel_all_registration_retries()
        self._update_available()
        self._notify_show_window()

    def _on_name_owner_changed(self, _conn, _sender, _path, _iface,
                               _signal, params):
        try:
            name, _old, new = params.unpack()
        except (TypeError, ValueError):
            return
        if name not in WATCHER_NAMES:
            return
        if new:
            self._cancel_registration_retry(name)
            self._inflight_registrations().discard(name)
            self._watchers.add(name)
            self._registered.discard(name)
            self._host_ok[name] = self._query_host_registered(name)
            self._update_available()
            if self._owned:
                self._register_with_watcher(name)
        else:
            self._cancel_registration_retry(name)
            self._inflight_registrations().discard(name)
            self._watchers.discard(name)
            self._registered.discard(name)
            self._host_ok.pop(name, None)
            self._update_available()

    def _register_with_watcher(self, watcher):
        if self._bus is None or self._closed:
            return
        self._inflight_registrations().add(watcher)
        try:
            self._bus.call(
                watcher, WATCHER_PATH, WATCHER_IFACE,
                'RegisterStatusNotifierItem',
                GLib.Variant('(s)', (self._bus_name,)), None,
                Gio.DBusCallFlags.NONE, 2000, None,
                self._on_registered, watcher)
        except GLib.Error as exc:
            self._inflight_registrations().discard(watcher)
            if not self._closed:
                print(f'tray: register with {watcher} failed: {exc}',
                      file=sys.stderr)
                self._schedule_registration_retry(watcher)

    def _on_registered(self, conn, result, watcher):
        self._inflight_registrations().discard(watcher)
        try:
            conn.call_finish(result)
        except GLib.Error as exc:
            if not self._closed:
                self._registered.discard(watcher)
                self._update_available()
                print(f'tray: register with {watcher} failed: {exc}',
                      file=sys.stderr)
                self._schedule_registration_retry(watcher)
            return
        if self._closed:
            return
        self._cancel_registration_retry(watcher)
        self._registered.add(watcher)
        self._update_available()

    # ---------- StatusNotifierItem ----------
    def _on_item_method(self, conn, sender, path, iface, method, params,
                        invocation):
        if method in ('Activate', 'SecondaryActivate'):
            invocation.return_value(None)
            self._schedule(self._on_show)
        elif method in ('ContextMenu', 'Scroll'):
            invocation.return_value(None)
        else:
            invocation.return_value(None)

    def _on_item_get_property(self, _conn, _sender, _path, _iface, name):
        if name == 'Category':
            return GLib.Variant('s', 'ApplicationStatus')
        if name == 'Id':
            return GLib.Variant('s', APP_ID)
        if name == 'Title':
            return GLib.Variant('s', self.title)
        if name == 'Status':
            return GLib.Variant('s', 'Active')
        if name == 'WindowId':
            return GLib.Variant('i', 0)
        if name == 'IconName':
            return GLib.Variant('s', ICON_NAME)
        if name in ('IconPixmap', 'OverlayIconPixmap', 'AttentionIconPixmap'):
            if name == 'IconPixmap':
                return GLib.Variant('a(iiay)', self._pixmaps)
            return GLib.Variant('a(iiay)', [])
        if name in ('OverlayIconName', 'AttentionIconName',
                    'AttentionMovieName'):
            return GLib.Variant('s', '')
        if name == 'ToolTip':
            return GLib.Variant(
                '(sa(iiay)ss)',
                (ICON_NAME, self._pixmaps, self.title, '点击显示窗口'))
        if name == 'ItemIsMenu':
            return GLib.Variant('b', False)
        if name == 'Menu':
            return GLib.Variant('o', MENU_PATH)
        return None

    # ---------- com.canonical.dbusmenu ----------
    def _on_menu_get_property(self, _conn, _sender, _path, _iface, name):
        if name == 'Version':
            return GLib.Variant('u', 3)
        if name == 'TextDirection':
            return GLib.Variant('s', 'ltr')
        if name == 'Status':
            return GLib.Variant('s', 'normal')
        if name == 'IconThemePath':
            return GLib.Variant('as', [])
        return None

    def _handle_menu_event(self, item_id, event_id):
        if event_id not in ('clicked', 'activated'):
            return
        if item_id == MENU_SHOW:
            self._schedule(self._on_show)
        elif item_id == MENU_QUIT:
            self._schedule(self._on_quit)

    def _on_menu_method(self, _conn, _sender, _path, _iface, method, params,
                        invocation):
        if method == 'GetLayout':
            parent_id = params.get_child_value(0).get_int32()
            depth = params.get_child_value(1).get_int32()
            if parent_id != MENU_ROOT:
                depth = 0
            layout = _layout_entry(parent_id, depth)
            invocation.return_value(
                GLib.Variant('(u(ia{sv}av))', (MENU_REVISION, layout)))
        elif method == 'GetGroupProperties':
            ids = params.get_child_value(0).unpack()
            if not ids:
                ids = [MENU_ROOT, MENU_SHOW, MENU_SEPARATOR, MENU_QUIT]
            rows = [(item_id, menu_properties(item_id)) for item_id in ids]
            invocation.return_value(GLib.Variant('(a(ia{sv}))', (rows,)))
        elif method == 'GetProperty':
            item_id = params.get_child_value(0).get_int32()
            prop_name = params.get_child_value(1).get_string()
            value = menu_properties(item_id).get(prop_name)
            if value is None:
                value = GLib.Variant('s', '')
            invocation.return_value(GLib.Variant('(v)', (value,)))
        elif method == 'Event':
            item_id = params.get_child_value(0).get_int32()
            event_id = params.get_child_value(1).get_string()
            invocation.return_value(None)
            self._handle_menu_event(item_id, event_id)
        elif method == 'EventGroup':
            events = params.get_child_value(0)
            invocation.return_value(GLib.Variant('(ai)', ([],)))
            for idx in range(events.n_children()):
                event = events.get_child_value(idx)
                self._handle_menu_event(
                    event.get_child_value(0).get_int32(),
                    event.get_child_value(1).get_string())
        elif method == 'AboutToShow':
            invocation.return_value(GLib.Variant('(b)', (False,)))
        elif method == 'AboutToShowGroup':
            invocation.return_value(GLib.Variant('(aiai)', ([], [])))
        else:
            invocation.return_value(None)

    def _schedule(self, callback):
        if callback is None:
            return

        def run():
            try:
                callback()
            except Exception:
                pass
            return False

        GLib.idle_add(run)

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.available = False
        self._inflight_registrations().clear()
        self._cancel_all_registration_retries()
        bus = self._bus
        self._bus = None
        if bus is not None:
            signal_ids = [self._signal_id, *self._host_signal_ids]
            for sid in signal_ids:
                if sid is None:
                    continue
                try:
                    bus.signal_unsubscribe(sid)
                except (GLib.Error, TypeError):
                    pass
            for oid in (self._sni_id, self._menu_id):
                if oid is None:
                    continue
                try:
                    bus.unregister_object(oid)
                except (GLib.Error, TypeError):
                    pass
        if self._owner_id is not None:
            try:
                Gio.bus_unown_name(self._owner_id)
            except Exception:
                pass
        self._owner_id = None
        self._sni_id = None
        self._menu_id = None
        self._signal_id = None
        self._host_signal_ids.clear()
        self._watchers.clear()
        self._registered.clear()
        self._host_ok.clear()
        self._owned = False
