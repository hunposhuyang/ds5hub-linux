"""Tests for the loopback JSON Lines event server (no hardware needed)."""
import errno
import json
import os
import socket
import sys
import threading
import time
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.event_proto import (  # noqa: E402
    DEFAULT_PORT,
    GLOBAL_EVENT_BURST,
    MAX_CLIENTS,
    MAX_LINE_BYTES,
    PROTOCOL_VERSION,
    Control,
    Event,
    Layer,
    Ping,
    SessionClosed,
)
from ds5.event_server import EventInbox, EventServer, _ClientConn  # noqa: E402


class _Conn:
    """Tiny JSON Lines client with bounded socket timeouts."""

    def __init__(self, port, timeout=2.0):
        self.sock = socket.create_connection(('127.0.0.1', port), timeout=timeout)
        self.sock.settimeout(timeout)
        self._buf = bytearray()

    def close(self):
        sock = self.sock
        self.sock = None
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False

    def send_raw(self, data):
        if isinstance(data, str):
            data = data.encode('utf-8')
        self.sock.sendall(data)

    def send_obj(self, obj):
        raw = json.dumps(obj, separators=(',', ':')).encode('utf-8') + b'\n'
        self.send_raw(raw)

    def recv_line(self, timeout=2.0):
        deadline = time.monotonic() + timeout
        while True:
            newline = self._buf.find(b'\n')
            if newline >= 0:
                raw = bytes(self._buf[:newline])
                del self._buf[:newline + 1]
                return json.loads(raw.decode('utf-8'))
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('timed out waiting for JSON line')
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(4096)
            except socket.timeout as exc:
                raise TimeoutError('timed out waiting for JSON line') from exc
            except (ConnectionResetError, BrokenPipeError) as exc:
                raise EOFError('connection closed') from exc
            if not chunk:
                raise EOFError('connection closed')
            self._buf.extend(chunk)

    def expect_eof(self, timeout=2.0):
        if self._buf:
            raise AssertionError(f'unexpected buffered data: {bytes(self._buf)!r}')
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError('timed out waiting for connection close')
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(1024)
            except socket.timeout as exc:
                raise AssertionError('timed out waiting for connection close') from exc
            except (ConnectionResetError, BrokenPipeError):
                return
            except OSError as exc:
                if exc.errno in (errno.ECONNRESET, errno.EPIPE):
                    return
                raise
            if not chunk:
                return
            raise AssertionError(f'unexpected data before close: {chunk!r}')


class EventInboxTests(unittest.TestCase):
    def test_put_drop_oldest_drain_close_and_clear(self):
        inbox = EventInbox(maxsize=2)
        self.assertTrue(inbox.empty())
        self.assertEqual(inbox.qsize(), 0)
        self.assertEqual(inbox.dropped, 0)

        self.assertTrue(inbox.put(1, Ping()))
        self.assertTrue(inbox.put(1, Event('ui.tick', 'default', 0.5, 0.0)))
        self.assertEqual(inbox.qsize(), 2)
        self.assertEqual(inbox.dropped, 0)

        # Full: oldest item is discarded and counted.
        self.assertTrue(inbox.put(2, Control('clear')))
        self.assertEqual(inbox.qsize(), 2)
        self.assertEqual(inbox.dropped, 1)

        first = inbox.drain(1)
        self.assertEqual(len(first), 1)
        self.assertEqual(first[0][0], 1)
        self.assertIsInstance(first[0][1], Event)

        # FIFO: the second put survives, the dropped Ping does not.
        rest = inbox.drain(10)
        self.assertEqual(len(rest), 1)
        self.assertEqual(rest[0][0], 2)
        self.assertIsInstance(rest[0][1], Control)
        self.assertEqual(rest[0][1].op, 'clear')
        self.assertEqual(inbox.drain(10), [])
        self.assertTrue(inbox.empty())

        self.assertTrue(inbox.put_close(7))
        items = inbox.drain(10)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0][0], 7)
        self.assertIsInstance(items[0][1], SessionClosed)

        inbox.put(3, Ping())
        inbox.clear()
        self.assertTrue(inbox.empty())
        self.assertEqual(inbox.qsize(), 0)

        self.assertFalse(inbox.put_detailed(1, Ping()))
        self.assertFalse(inbox.put_detailed(1, Ping()))
        before = inbox.dropped
        self.assertTrue(inbox.put_detailed(1, Ping()))
        self.assertEqual(inbox.dropped, before + 1)


class EventServerTests(unittest.TestCase):
    def _start(self, **kwargs):
        inbox = kwargs.pop('inbox', None)
        if inbox is None:
            inbox = EventInbox()
        server = EventServer(inbox, port=kwargs.pop('port', 0), **kwargs)
        ok = server.start()
        self.assertTrue(ok, f'start failed: {server.status()}')
        return inbox, server

    def _hello(self, conn, name='test-client'):
        conn.send_obj({'type': 'hello', 'v': PROTOCOL_VERSION, 'client': name})
        welcome = conn.recv_line()
        self.assertEqual(welcome.get('type'), 'welcome')
        self.assertEqual(welcome.get('v'), PROTOCOL_VERSION)
        self.assertIsInstance(welcome.get('sid'), int)
        self.assertGreaterEqual(welcome['sid'], 1)
        self.assertIsInstance(welcome.get('lease_ms'), int)
        self.assertIsInstance(welcome.get('limits'), dict)
        return welcome

    def _expect_error(self, conn, code):
        msg = conn.recv_line()
        self.assertEqual(msg.get('type'), 'error')
        self.assertEqual(msg.get('code'), code)
        self.assertIsInstance(msg.get('msg'), str)
        return msg

    def _wait_items(self, inbox, predicate, timeout=2.0):
        collected = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            batch = inbox.drain(64)
            if batch:
                collected.extend(batch)
                if predicate(collected):
                    return collected
            time.sleep(0.01)
        self.fail(f'timed out waiting for inbox items; got {collected!r}')

    def _wait_status(self, server, predicate, timeout=2.0):
        last = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            last = server.status()
            if predicate(last):
                return last
            time.sleep(0.01)
        self.fail(f'timed out waiting for status; last={last!r}')

    def test_01_hello_welcome_fields(self):
        _, server = self._start(lease_ms=4321)
        try:
            self.assertTrue(server.start())  # idempotent while running
            self.assertTrue(server.status()['running'])
            with _Conn(server.port) as conn:
                conn.send_obj({'type': 'hello', 'v': PROTOCOL_VERSION,
                               'client': 'Client.valid-name_1'})
                welcome = conn.recv_line()
                self.assertEqual(welcome['type'], 'welcome')
                self.assertEqual(welcome['v'], PROTOCOL_VERSION)
                self.assertEqual(welcome['sid'], 1)
                self.assertEqual(welcome['lease_ms'], 4321)
                self.assertEqual(welcome['limits'],
                                 {'max_clients': MAX_CLIENTS,
                                  'max_line': MAX_LINE_BYTES})
                st = server.status()
                self.assertTrue(st['running'])
                self.assertEqual(st['port'], server.port)
                self.assertEqual(st['clients'], 1)
                self.assertEqual(st['received'], 0)
                self.assertEqual(st['errors'], 0)
                self.assertIsNone(st['error'])
        finally:
            server.stop()

    def test_02_handshake_rejects_non_hello_bad_version_and_bad_client(self):
        _, server = self._start()
        try:
            with _Conn(server.port) as conn:
                conn.send_obj({'type': 'ping'})
                self._expect_error(conn, 'bad_request')
                conn.expect_eof()

            with _Conn(server.port) as conn:
                conn.send_obj({'type': 'hello', 'v': PROTOCOL_VERSION + 1,
                               'client': 'valid'})
                self._expect_error(conn, 'bad_version')
                conn.expect_eof()

            with _Conn(server.port) as conn:
                conn.send_obj({'type': 'hello', 'v': PROTOCOL_VERSION,
                               'client': 'bad client!'})
                self._expect_error(conn, 'bad_request')
                conn.expect_eof()

            with _Conn(server.port) as conn:
                conn.send_raw(b'{not-json}\n')
                self._expect_error(conn, 'bad_json')
                conn.expect_eof()
        finally:
            server.stop()

    def test_03_hello_timeout_closes_connection(self):
        _, server = self._start(hello_timeout=0.2)
        try:
            with _Conn(server.port) as conn:
                started = time.monotonic()
                conn.expect_eof(timeout=1.5)
                self.assertLess(time.monotonic() - started, 1.5)
        finally:
            server.stop()

    def test_04_ping_pong_and_blank_lines(self):
        _, server = self._start()
        try:
            with _Conn(server.port) as conn:
                self._hello(conn)
                conn.send_raw(b'\n   \n')
                conn.send_obj({'type': 'ping'})
                pong = conn.recv_line()
                self.assertEqual(pong, {'type': 'pong'})
        finally:
            server.stop()

    def test_05_event_and_layer_are_enqueued(self):
        inbox, server = self._start()
        try:
            with _Conn(server.port) as conn:
                sid = self._hello(conn)['sid']
                conn.send_obj({
                    'type': 'event', 'event': 'weapon.fire', 'variant': 'rifle',
                    'intensity': 0.75, 'pan': -0.5, 'seq': 42,
                })
                items = self._wait_items(inbox, lambda got: len(got) >= 1)
                self.assertEqual(len(items), 1)
                item_sid, cmd = items[0]
                self.assertEqual(item_sid, sid)
                self.assertIsInstance(cmd, Event)
                self.assertEqual(cmd.event, 'weapon.fire')
                self.assertEqual(cmd.variant, 'rifle')
                self.assertAlmostEqual(cmd.intensity, 0.75)
                self.assertAlmostEqual(cmd.pan, -0.5)
                self.assertEqual(cmd.seq, 42)

                conn.send_obj({
                    'type': 'layer', 'id': 'weather1', 'on': True,
                    'event': 'ambience.weather', 'variant': 'rain',
                    'intensity': 0.3, 'pan': 0.2,
                })
                items = self._wait_items(inbox, lambda got: len(got) >= 1)
                self.assertEqual(len(items), 1)
                item_sid, cmd = items[0]
                self.assertEqual(item_sid, sid)
                self.assertIsInstance(cmd, Layer)
                self.assertEqual(cmd.id, 'weather1')
                self.assertTrue(cmd.on)
                self.assertEqual(cmd.event, 'ambience.weather')
                self.assertEqual(cmd.variant, 'rain')
                self.assertAlmostEqual(cmd.intensity, 0.3)
                self.assertAlmostEqual(cmd.pan, 0.2)

                st = self._wait_status(server, lambda s: s['received'] >= 2)
                self.assertEqual(st['received'], 2)
        finally:
            server.stop()

    def test_06_control_enqueued_and_disconnect_puts_session_closed(self):
        inbox, server = self._start()
        try:
            conn = _Conn(server.port)
            try:
                sid = self._hello(conn)['sid']
                conn.send_obj({'type': 'control', 'op': 'clear'})
                items = self._wait_items(inbox, lambda got: len(got) >= 1)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0][0], sid)
                self.assertIsInstance(items[0][1], Control)
                self.assertEqual(items[0][1].op, 'clear')
            finally:
                conn.close()

            items = self._wait_items(
                inbox,
                lambda got: any(s == sid and isinstance(c, SessionClosed)
                                for s, c in got),
            )
            closes = [s for s, c in items if isinstance(c, SessionClosed)]
            self.assertEqual(closes, [sid])

            # Exactly one close marker per closed session.
            time.sleep(0.05)
            self.assertEqual(
                [s for s, c in inbox.drain(64) if isinstance(c, SessionClosed)],
                [],
            )
            st = self._wait_status(server, lambda s: s['clients'] == 0)
            self.assertEqual(st['clients'], 0)
        finally:
            server.stop()

    def test_07_invalid_json_unknown_clamped_and_too_large(self):
        inbox, server = self._start()
        try:
            with _Conn(server.port) as conn:
                sid = self._hello(conn)['sid']

                conn.send_obj({'type': 'event', 'event': 'no.such.event'})
                self._expect_error(conn, 'unsupported_name')
                conn.send_obj({'type': 'ping'})
                self.assertEqual(conn.recv_line(), {'type': 'pong'})

                conn.send_obj({'type': 'bogus'})
                self._expect_error(conn, 'bad_request')
                conn.send_obj({'type': 'ping'})
                self.assertEqual(conn.recv_line(), {'type': 'pong'})

                conn.send_obj({
                    'type': 'event', 'event': 'impact', 'variant': 'default',
                    'intensity': 9.5, 'pan': -9.5,
                })
                items = self._wait_items(inbox, lambda got: len(got) >= 1)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0][0], sid)
                cmd = items[0][1]
                self.assertIsInstance(cmd, Event)
                self.assertEqual(cmd.intensity, 1.0)
                self.assertEqual(cmd.pan, -1.0)

                conn.send_raw(b'{not-json}\n')
                self._expect_error(conn, 'bad_json')
                conn.expect_eof()

            with _Conn(server.port) as conn:
                self._hello(conn)
                conn.send_raw(b'x' * (MAX_LINE_BYTES + 1))
                self._expect_error(conn, 'too_large')
                conn.expect_eof()
        finally:
            server.stop()

    def test_08_event_rate_limit_burst_and_global_status(self):
        inbox, server = self._start(
            event_rate_hz=5, event_burst=2, send_rate_limit_per_s=100.0,
        )
        try:
            with _Conn(server.port) as conn:
                sid = self._hello(conn)['sid']
                payload = b''.join(
                    json.dumps({
                        'type': 'event', 'event': 'ui.tick', 'variant': 'move',
                        'intensity': 0.5, 'pan': 0.0, 'seq': i,
                    }, separators=(',', ':')).encode('utf-8') + b'\n'
                    for i in range(5)
                )
                conn.send_raw(payload)

                errors = [conn.recv_line() for _ in range(3)]
                self.assertEqual([e.get('type') for e in errors], ['error'] * 3)
                self.assertEqual([e.get('code') for e in errors],
                                 ['rate_limited'] * 3)

                items = self._wait_items(inbox, lambda got: len(got) >= 2)
                self.assertEqual(len(items), 2)
                self.assertTrue(all(s == sid for s, _ in items))
                self.assertTrue(all(isinstance(c, Event) for _, c in items))
                self.assertEqual(sorted(c.seq for _, c in items), [0, 1])

                st = self._wait_status(
                    server,
                    lambda s: s['received'] >= 2 and s['rate_limited'] >= 3,
                )
                self.assertEqual(st['received'], 2)
                self.assertEqual(st['rate_limited'], 3)
                self.assertGreaterEqual(st['drops'], 3)

                # Rate limiting does not tear down the connection.
                conn.send_obj({'type': 'ping'})
                self.assertEqual(conn.recv_line(), {'type': 'pong'})
        finally:
            server.stop()

    def test_09_error_replies_are_rate_limited(self):
        inbox, server = self._start(
            event_rate_hz=5, event_burst=1, send_rate_limit_per_s=1.0,
        )
        try:
            with _Conn(server.port) as conn:
                self._hello(conn)
                payload = b''.join(
                    json.dumps({
                        'type': 'event', 'event': 'ui.tick', 'variant': 'move',
                        'intensity': 0.5, 'pan': 0.0, 'seq': i,
                    }, separators=(',', ':')).encode('utf-8') + b'\n'
                    for i in range(5)
                )
                conn.send_raw(payload)

                first = conn.recv_line()
                self.assertEqual(first.get('type'), 'error')
                self.assertEqual(first.get('code'), 'rate_limited')
                # Further over-limit errors are suppressed by the limiter.
                with self.assertRaises(TimeoutError):
                    conn.recv_line(timeout=0.2)

                conn.send_obj({'type': 'ping'})
                self.assertEqual(conn.recv_line(), {'type': 'pong'})

                items = self._wait_items(inbox, lambda got: len(got) >= 1)
                self.assertEqual(len(items), 1)
                self.assertIsInstance(items[0][1], Event)
                st = self._wait_status(
                    server, lambda s: s['rate_limited'] >= 4,
                )
                self.assertEqual(st['received'], 1)
                self.assertGreaterEqual(st['rate_limited'], 4)
                self.assertGreaterEqual(st['drops'], 4)
        finally:
            server.stop()

    def test_10_multiple_clients_have_independent_sessions(self):
        inbox, server = self._start()
        try:
            with _Conn(server.port) as c1, _Conn(server.port) as c2:
                sid1 = self._hello(c1, 'client-one')['sid']
                sid2 = self._hello(c2, 'client-two')['sid']
                self.assertEqual(sid1, 1)
                self.assertEqual(sid2, 2)
                self.assertEqual(server.status()['clients'], 2)

                c1.send_obj({'type': 'event', 'event': 'ui.tick',
                             'variant': 'move', 'intensity': 0.5, 'pan': 0.0,
                             'seq': 11})
                c2.send_obj({'type': 'event', 'event': 'ui.tick',
                             'variant': 'move', 'intensity': 0.5, 'pan': 0.0,
                             'seq': 22})
                items = self._wait_items(inbox, lambda got: len(got) >= 2)
                self.assertEqual(len(items), 2)
                by_sid = {s: c for s, c in items}
                self.assertEqual(set(by_sid), {sid1, sid2})
                self.assertEqual(by_sid[sid1].seq, 11)
                self.assertEqual(by_sid[sid2].seq, 22)

                c1.close()
                items = self._wait_items(
                    inbox,
                    lambda got: any(s == sid1 and isinstance(c, SessionClosed)
                                    for s, c in got),
                )
                self.assertEqual(
                    [s for s, c in items if isinstance(c, SessionClosed)],
                    [sid1],
                )
                time.sleep(0.05)
                extra = inbox.drain(64)
                self.assertFalse(any(
                    isinstance(c, SessionClosed) and s == sid2 for s, c in extra
                ))
                self.assertFalse(any(
                    isinstance(c, SessionClosed) and s == sid1 for s, c in extra
                ))

                # Closing c1 leaves c2 fully operational.
                c2.send_obj({'type': 'ping'})
                self.assertEqual(c2.recv_line(), {'type': 'pong'})
                c2.close()
                self._wait_items(
                    inbox,
                    lambda got: any(s == sid2 and isinstance(c, SessionClosed)
                                    for s, c in got),
                )
        finally:
            server.stop()

    def test_11_max_clients_rejects_extra_connections(self):
        _, server = self._start(max_clients=1)
        try:
            with _Conn(server.port) as first:
                self._hello(first, 'first')
                with _Conn(server.port) as second:
                    self._expect_error(second, 'rate_limited')
                    second.expect_eof()
                self.assertEqual(server.status()['clients'], 1)
                first.send_obj({'type': 'ping'})
                self.assertEqual(first.recv_line(), {'type': 'pong'})
        finally:
            server.stop()

    def test_12_heartbeat_timeout_closes_idle_connection(self):
        _, server = self._start(hello_timeout=2.0, heartbeat_timeout=0.25)
        try:
            with _Conn(server.port) as conn:
                self._hello(conn)
                started = time.monotonic()
                conn.expect_eof(timeout=1.5)
                self.assertLess(time.monotonic() - started, 1.5)
        finally:
            server.stop()

    def test_13_stop_closes_clients_puts_close_and_releases_port(self):
        inbox, server = self._start()
        port = server.port
        conn = _Conn(port)
        try:
            sid = self._hello(conn)['sid']
            server.stop()

            st = server.status()
            self.assertFalse(st['running'])
            self.assertEqual(st['clients'], 0)
            conn.expect_eof(timeout=1.5)

            items = inbox.drain(64)
            closes = [s for s, c in items if isinstance(c, SessionClosed)]
            self.assertEqual(closes, [sid])

            # Repeated stop is safe and does not duplicate close markers.
            server.stop()
            server.stop()
            self.assertEqual(
                [s for s, c in inbox.drain(64) if isinstance(c, SessionClosed)],
                [],
            )

            # Port is released: connecting to the old port fails.
            with self.assertRaises(OSError):
                probe = socket.create_connection(('127.0.0.1', port), timeout=0.5)
                probe.close()

            # The same server can start again on a fresh ephemeral port.
            self.assertTrue(server.start(), server.status())
            try:
                self.assertNotEqual(server.port, 0)
                with _Conn(server.port) as conn2:
                    welcome = self._hello(conn2, 'restarted')
                    self.assertGreaterEqual(welcome['sid'], 1)
            finally:
                server.stop()
        finally:
            conn.close()
            server.stop()

    def test_14_port_conflict_returns_false_without_raising(self):
        blocker = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server = None
        try:
            blocker.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            blocker.bind(('127.0.0.1', 0))
            blocker.listen(1)
            busy_port = blocker.getsockname()[1]

            server = EventServer(EventInbox(), port=busy_port)
            self.assertFalse(server.start())
            st = server.status()
            self.assertFalse(st['running'])
            self.assertEqual(st['port'], busy_port)
            self.assertIsNotNone(st['error'])
            self.assertIsInstance(st['error'], str)
            # stop on a failed/never-started server is harmless.
            server.stop()
            server.stop()
        finally:
            blocker.close()
            if server is not None:
                server.stop()

    def test_15_env_port_resolution_and_explicit_override(self):
        with mock.patch.dict(os.environ, {'DUALSENSE_EVENT_PORT': '41234'},
                             clear=False):
            self.assertEqual(EventServer(EventInbox()).port, 41234)
            self.assertEqual(EventServer(EventInbox(), port=0).port, 0)
        with mock.patch.dict(os.environ, {'DUALSENSE_EVENT_PORT': 'not-a-port'},
                             clear=False):
            self.assertEqual(EventServer(EventInbox()).port, DEFAULT_PORT)
        with mock.patch.dict(os.environ, {'DUALSENSE_EVENT_PORT': '99999'},
                             clear=False):
            self.assertEqual(EventServer(EventInbox()).port, DEFAULT_PORT)
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(EventServer(EventInbox()).port, DEFAULT_PORT)


    def test_16_unauthenticated_disconnect_emits_no_session_closed(self):
        inbox, server = self._start()
        try:
            conn = _Conn(server.port)
            conn.close()
            self._wait_status(server, lambda s: s['clients'] == 0)
            time.sleep(0.05)
            self.assertEqual(
                [s for s, c in inbox.drain(64) if isinstance(c, SessionClosed)],
                [],
            )
        finally:
            server.stop()

    def test_17_ping_and_control_are_rate_limited(self):
        inbox, server = self._start(
            event_rate_hz=0.001, event_burst=1,
            ping_rate_hz=0.001, ping_burst=1,
            send_rate_limit_per_s=100.0, rate_strike_limit=5,
        )
        try:
            with _Conn(server.port) as conn:
                self._hello(conn)
                conn.send_obj({'type': 'control', 'op': 'clear'})
                items = self._wait_items(inbox, lambda got: len(got) >= 1)
                self.assertIsInstance(items[0][1], Control)
                conn.send_obj({'type': 'control', 'op': 'clear'})
                self._expect_error(conn, 'rate_limited')

                conn.send_obj({'type': 'ping'})
                self.assertEqual(conn.recv_line(), {'type': 'pong'})
                conn.send_obj({'type': 'ping'})
                self._expect_error(conn, 'rate_limited')
        finally:
            server.stop()

    def test_18_global_event_burst_limits_across_clients(self):
        inbox, server = self._start(
            event_rate_hz=100, event_burst=10,
            global_event_rate_hz=0.001, global_event_burst=2,
            send_rate_limit_per_s=100.0, rate_strike_limit=20,
        )
        try:
            with _Conn(server.port) as c1, _Conn(server.port) as c2:
                self._hello(c1, 'burst-one')
                self._hello(c2, 'burst-two')
                payload = b''.join(
                    json.dumps({'type': 'event', 'event': 'ui.tick',
                                'variant': 'move', 'intensity': 0.5,
                                'seq': i}, separators=(',', ':')).encode('utf-8') + b'\n'
                    for i in range(2)
                )
                c1.send_raw(payload)
                c2.send_raw(payload)
                st = self._wait_status(
                    server,
                    lambda s: s['received'] >= 2 and s['rate_limited'] >= 2,
                )
                self.assertEqual(st['received'], 2)
                self.assertGreaterEqual(st['rate_limited'], 2)
                items = inbox.drain(64)
                self.assertEqual(len(items), 2)
        finally:
            server.stop()

    def test_19_inbox_queue_drops_are_reported(self):
        inbox = EventInbox(maxsize=1)
        _, server = self._start(inbox=inbox)
        try:
            with _Conn(server.port) as conn:
                self._hello(conn)
                conn.send_obj({'type': 'event', 'event': 'ui.tick',
                               'variant': 'move', 'intensity': 0.5})
                conn.send_obj({'type': 'event', 'event': 'ui.tick',
                               'variant': 'move', 'intensity': 0.6})
                st = self._wait_status(
                    server,
                    lambda s: s['received'] >= 2 and s['queue_drops'] >= 1,
                )
                self.assertGreaterEqual(st['queue_drops'], 1)
                self.assertGreaterEqual(inbox.dropped, 1)
        finally:
            server.stop()

    def test_20_default_global_burst_capacity_is_bounded(self):
        server = EventServer(EventInbox())
        self.assertEqual(server._global_event_bucket.capacity,
                         float(GLOBAL_EVENT_BURST))

    def test_21_repeated_invalid_commands_close_abusive_connection(self):
        _, server = self._start(send_rate_limit_per_s=100.0,
                                rate_strike_limit=2)
        try:
            with _Conn(server.port) as conn:
                self._hello(conn)
                conn.send_obj({'type': 'bogus'})
                self._expect_error(conn, 'bad_request')
                conn.send_obj({'type': 'bogus'})
                self._expect_error(conn, 'bad_request')
                conn.expect_eof()
        finally:
            server.stop()

    def test_22_host_argument_cannot_escape_loopback(self):
        server = EventServer(EventInbox(), host='0.0.0.0', port=0)
        self.assertEqual(server.host, '127.0.0.1')
        self.assertTrue(server.start())
        try:
            with _Conn(server.port) as conn:
                self._hello(conn)
        finally:
            server.stop()


    def test_23_listen_socket_nonblocking_and_stop_reaps_accept_thread(self):
        _, server = self._start()
        listen = server._listen
        accept_thread = server._accept_thread
        try:
            self.assertIsNotNone(listen)
            self.assertEqual(listen.gettimeout(), 0.0)
            self.assertFalse(listen.getblocking())
            self.assertTrue(accept_thread.is_alive())
        finally:
            server.stop()
        self.assertFalse(accept_thread.is_alive())
        self.assertFalse(server.status()['running'])

    def test_24_accept_loop_handles_blocking_io_without_errors(self):
        server = EventServer(EventInbox(), port=0)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(('127.0.0.1', 0))
        sock.listen(5)
        sock.setblocking(False)
        stop_event = threading.Event()
        selected = threading.Event()
        calls = {'n': 0}

        def fake_select(read, write, exc, timeout):
            calls['n'] += 1
            if calls['n'] >= 3:
                selected.set()
            return ([sock], [], [])

        try:
            with mock.patch('ds5.event_server.select.select',
                            side_effect=fake_select):
                thread = threading.Thread(
                    target=server._accept_loop, args=(sock, stop_event),
                    daemon=True)
                thread.start()
                self.assertTrue(selected.wait(1.5))
                stop_event.set()
                thread.join(1.5)
            self.assertFalse(thread.is_alive())
            self.assertEqual(server.status()['errors'], 0)
        finally:
            sock.close()

    def test_25_client_thread_start_failure_cleans_up_client(self):
        server = EventServer(EventInbox(), port=0)
        stop_event = threading.Event()

        class FakeConn:
            def __init__(self):
                self.closed = False
                self.sockopts = []

            def setsockopt(self, *args):
                self.sockopts.append(args)

            def close(self):
                self.closed = True

        conn = FakeConn()

        class FakeListen:
            def accept(self):
                return conn, ('127.0.0.1', 12345)

            def close(self):
                pass

        listen = FakeListen()

        class FakeThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                stop_event.set()
                raise RuntimeError('cannot start client thread')

        with mock.patch('ds5.event_server.select.select',
                        return_value=([listen], [], [])), \
                mock.patch('ds5.event_server.threading.Thread', FakeThread):
            server._accept_loop(listen, stop_event)
        self.assertTrue(conn.closed)
        st = server.status()
        self.assertEqual(st['clients'], 0)
        self.assertGreaterEqual(st['errors'], 1)
        self.assertIn('failed to start client thread', st['error'] or '')

    def test_26_client_entry_handler_exception_cleans_up_and_records(self):
        inbox = EventInbox()
        server = EventServer(inbox, port=0)

        class FakeConn:
            def __init__(self):
                self.closed = 0

            def close(self):
                self.closed += 1

        sock = FakeConn()
        client = _ClientConn(7, sock)
        client.hello_done = True
        server._clients[7] = client
        with mock.patch.object(server, '_handle_client',
                               side_effect=RuntimeError('handler boom')):
            server._client_entry(client)
        self.assertGreaterEqual(sock.closed, 1)
        self.assertNotIn(7, server._clients)
        st = server.status()
        self.assertGreaterEqual(st['errors'], 1)
        self.assertEqual(st['clients'], 0)
        self.assertIn('handler boom', st['error'] or '')
        items = inbox.drain(10)
        self.assertTrue(any(
            sid == 7 and isinstance(cmd, SessionClosed)
            for sid, cmd in items))

    def test_27_handle_client_settimeout_failure_cleans_up(self):
        inbox = EventInbox()
        server = EventServer(inbox, port=0)

        class BadSock:
            def __init__(self):
                self.closed = 0

            def settimeout(self, timeout):
                raise OSError(9, 'bad fd')

            def close(self):
                self.closed += 1

        sock = BadSock()
        client = _ClientConn(3, sock)
        server._clients[3] = client
        server._client_entry(client)
        self.assertGreaterEqual(sock.closed, 1)
        self.assertNotIn(3, server._clients)
        st = server.status()
        self.assertEqual(st['clients'], 0)
        self.assertEqual(st['errors'], 1)
        self.assertIn('socket setup failed', st['error'] or '')

    def test_28_welcome_limits_reflect_configured_max_clients(self):
        _, server = self._start(max_clients=2)
        try:
            with _Conn(server.port) as conn:
                conn.send_obj({'type': 'hello', 'v': PROTOCOL_VERSION,
                               'client': 'configured'})
                welcome = conn.recv_line()
                self.assertEqual(welcome['limits'], {
                    'max_clients': 2,
                    'max_line': MAX_LINE_BYTES,
                })
                self.assertEqual(server.status()['clients'], 1)
        finally:
            server.stop()

    def test_29_stop_timeout_validation_and_repeated_lifecycle(self):
        _, server = self._start()
        try:
            for timeout in ('bad', None, float('nan'), float('inf'),
                            -5.0, 0):
                self.assertTrue(server.start(), server.status())
                with _Conn(server.port) as conn:
                    self._hello(conn)
                    started = time.monotonic()
                    server.stop(timeout=timeout)
                    elapsed = time.monotonic() - started
                    self.assertFalse(server.status()['running'])
                    self.assertEqual(server.status()['clients'], 0)
                    self.assertLess(elapsed, 2.0)
                    conn.expect_eof(timeout=1.5)
                # Repeated stop with the same invalid/edge timeout is safe.
                server.stop(timeout=timeout)
        finally:
            server.stop()

    def test_30_accept_thread_start_failure_cleans_up(self):
        server = EventServer(EventInbox(), port=0)
        real_socket = socket.socket
        created = []

        class TrackingSocket:
            def __init__(self, *args, **kwargs):
                self._sock = real_socket(*args, **kwargs)
                self.closed = False
                created.append(self)

            def __getattr__(self, name):
                return getattr(self._sock, name)

            def close(self):
                self.closed = True
                return self._sock.close()

        class BadThread:
            def __init__(self, *args, **kwargs):
                pass

            def start(self):
                raise RuntimeError('accept thread boom')

        try:
            with mock.patch('ds5.event_server.socket.socket',
                            TrackingSocket),                     mock.patch('ds5.event_server.threading.Thread',
                               BadThread):
                self.assertFalse(server.start())
            st = server.status()
            self.assertFalse(st['running'])
            self.assertEqual(st['clients'], 0)
            self.assertGreaterEqual(st['errors'], 1)
            self.assertIn('failed to start accept thread', st['error'] or '')
            self.assertTrue(created)
            self.assertTrue(created[0].closed)
        finally:
            server.stop()


class EventServerSchedulerTests(unittest.TestCase):
    def _start(self, **kwargs):
        inbox = kwargs.pop('inbox', None)
        if inbox is None:
            inbox = EventInbox()
        server = EventServer(inbox, port=kwargs.pop('port', 0), **kwargs)
        ok = server.start()
        self.assertTrue(ok, f'start failed: {server.status()}')
        return inbox, server

    def _hello(self, conn, *, capabilities=None, name='test-client'):
        obj = {'type': 'hello', 'v': PROTOCOL_VERSION, 'client': name}
        if capabilities is not None:
            obj['capabilities'] = capabilities
        conn.send_obj(obj)
        welcome = conn.recv_line()
        self.assertEqual(welcome.get('type'), 'welcome')
        return welcome

    def _wait_items(self, inbox, predicate, timeout=2.0):
        collected = []
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            batch = inbox.drain(64)
            if batch:
                collected.extend(batch)
                if predicate(collected):
                    return collected
            time.sleep(0.01)
        self.fail(f'timed out waiting for inbox items; got {collected!r}')

    def _wait_status(self, server, predicate, timeout=2.0):
        last = None
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            last = server.status()
            if predicate(last):
                return last
            time.sleep(0.01)
        self.fail(f'timed out waiting for status; last={last!r}')

    def test_31_disabled_default_welcome_shape_and_no_capability(self):
        _, server = self._start()
        try:
            legacy_welcome = {
                'type': 'welcome', 'v': PROTOCOL_VERSION, 'sid': 1,
                'lease_ms': 1000,
                'limits': {'max_clients': MAX_CLIENTS,
                           'max_line': MAX_LINE_BYTES},
            }
            with _Conn(server.port) as conn:
                welcome = self._hello(conn, name='legacy-client')
                self.assertEqual(welcome, legacy_welcome)
                self.assertNotIn('capabilities', welcome)
            with _Conn(server.port) as conn:
                # New client requesting capability against default/disabled
                # server gets the exact legacy welcome (no capability).
                welcome = self._hello(
                    conn, capabilities=['due_sample'], name='new-client')
                self.assertEqual(welcome, {**legacy_welcome, 'sid': 2})
                self.assertNotIn('capabilities', welcome)
                # Unknown capabilities don't alter the old shape either.
            with _Conn(server.port) as conn:
                welcome = self._hello(
                    conn, capabilities=['future_cap'], name='future-client')
                self.assertEqual(welcome, {**legacy_welcome, 'sid': 3})
                self.assertNotIn('capabilities', welcome)
        finally:
            server.stop()

    def test_32_enabled_advertises_due_only_when_requested(self):
        _, server = self._start(scheduler_enabled=True)
        try:
            with _Conn(server.port) as conn:
                welcome = self._hello(
                    conn, capabilities=['due_sample'], name='due-client')
                self.assertEqual(welcome['capabilities'], ['due_sample'])
                self.assertEqual(welcome['limits'], {
                    'max_clients': MAX_CLIENTS,
                    'max_line': MAX_LINE_BYTES,
                })
            with _Conn(server.port) as conn:
                welcome = self._hello(conn, name='old-client')
                self.assertNotIn('capabilities', welcome)
            with _Conn(server.port) as conn:
                welcome = self._hello(
                    conn, capabilities=['future_cap'], name='future-client')
                self.assertNotIn('capabilities', welcome)
            with _Conn(server.port) as conn:
                welcome = self._hello(
                    conn, capabilities='due_sample', name='bad-caps-client')
                self.assertNotIn('capabilities', welcome)
        finally:
            server.stop()

    def test_33_disabled_rejects_due_without_enqueue_or_token_use(self):
        inbox, server = self._start(
            event_rate_hz=0.001, event_burst=1,
            send_rate_limit_per_s=100.0, rate_strike_limit=20,
        )
        try:
            with _Conn(server.port) as conn:
                self._hello(conn)
                conn.send_obj({
                    'type': 'event', 'event': 'ui.tick',
                    'variant': 'move', 'intensity': 0.5,
                    'due_sample': 0,
                })
                err = conn.recv_line()
                self.assertEqual(err, {
                    'type': 'error', 'code': 'bad_request',
                    'msg': 'due_sample is not enabled',
                })
                # Not enqueued and no token consumed: the next normal event
                # still passes the burst=1 per-connection limiter.
                self.assertEqual(inbox.drain(64), [])
                conn.send_obj({
                    'type': 'event', 'event': 'ui.tick',
                    'variant': 'move', 'intensity': 0.5, 'seq': 42,
                })
                items = self._wait_items(
                    inbox, lambda got: len(got) >= 1)
                self.assertEqual(len(items), 1)
                self.assertEqual(items[0][1].seq, 42)
                self.assertIsNone(items[0][1].due_sample)
                # Non-fatal: connection remains usable and a ping replies.
                conn.send_obj({'type': 'ping'})
                self.assertEqual(conn.recv_line(), {'type': 'pong'})
                st = self._wait_status(
                    server, lambda s: s['received'] >= 1)
                self.assertEqual(st['received'], 1)
                self.assertEqual(st['rate_limited'], 0)
                self.assertEqual(st['drops'], 0)
                self.assertGreaterEqual(st['errors'], 1)

            # Explicit due_sample: null is equivalent to an old event and is
            # accepted even with the scheduler disabled.
            with _Conn(server.port) as conn:
                self._hello(conn)
                conn.send_obj({
                    'type': 'event', 'event': 'ui.tick',
                    'variant': 'move', 'due_sample': None, 'seq': 7,
                })
                items = self._wait_items(
                    inbox,
                    lambda got: any(isinstance(c, Event) and c.seq == 7
                                    for _, c in got))
                event_items = [(sid, c) for sid, c in items
                               if isinstance(c, Event)]
                self.assertEqual(len(event_items), 1)
                self.assertEqual(event_items[0][1].seq, 7)
                self.assertIsNone(event_items[0][1].due_sample)
        finally:
            server.stop()

    def test_34_enabled_accepts_due_events_and_keeps_token_semantics(self):
        inbox, server = self._start(scheduler_enabled=True)
        try:
            with _Conn(server.port) as conn:
                welcome = self._hello(
                    conn, capabilities=['due_sample'])
                self.assertEqual(welcome['capabilities'], ['due_sample'])
                conn.send_obj({
                    'type': 'event', 'event': 'weapon.fire',
                    'variant': 'pistol', 'intensity': 0.8, 'pan': 0.1,
                    'seq': 3, 'due_sample': 1234,
                })
                items = self._wait_items(
                    inbox, lambda got: len(got) >= 1)
                self.assertEqual(len(items), 1)
                cmd = items[0][1]
                self.assertIsInstance(cmd, Event)
                self.assertEqual(cmd.seq, 3)
                self.assertEqual(cmd.due_sample, 1234)
                self.assertEqual(cmd.event, 'weapon.fire')
                st = self._wait_status(
                    server, lambda s: s['received'] >= 1)
                self.assertEqual(st['received'], 1)
                self.assertEqual(st['errors'], 0)
                self.assertEqual(st['rate_limited'], 0)
        finally:
            server.stop()


if __name__ == '__main__':
    unittest.main()
