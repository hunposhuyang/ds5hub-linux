"""Local TCP event server for host-driven DualSense haptics.

The server speaks newline-delimited JSON over a loopback-only TCP socket.  Each
accepted connection is an independent session identified by an incrementing
session id.  Validated commands are placed on a bounded, thread-safe inbox for
the host engine to consume.
"""
from __future__ import annotations

import json
import math
import os
import select
import socket
import threading
import time
from collections import deque

from .event_proto import (
    DEFAULT_PORT,
    EVENT_BURST,
    EVENT_RATE_HZ,
    GLOBAL_EVENT_BURST,
    GLOBAL_EVENT_RATE_HZ,
    HEARTBEAT_TIMEOUT,
    HELLO_TIMEOUT,
    LEASE_MS,
    MAX_CLIENTS,
    MAX_LINE_BYTES,
    Control,
    Event,
    Layer,
    Ping,
    ProtocolError,
    SessionClosed,
    decode_json_line,
    make_error,
    make_pong,
    make_welcome,
    parse_command,
    parse_hello,
)

_BIND_HOST = '127.0.0.1'
_POLL_TIMEOUT = 0.1
_ACCEPT_POLL_TIMEOUT = 0.1
_MAX_PENDING_ERRORS = 1


class EventInbox:
    """Bounded, thread-safe FIFO of ``(session_id, command)`` items.

    When full, the oldest queued item is discarded to make room for the new
    one and the number of such drops is exposed via :attr:`dropped`.
    """

    def __init__(self, maxsize: int = 512):
        maxsize = int(maxsize)
        if maxsize < 1:
            raise ValueError('maxsize must be >= 1')
        self._maxsize = maxsize
        self._items = deque()
        self._dropped = 0
        self._lock = threading.Lock()

    def _put(self, session_id: int, command) -> bool:
        """Append an item; returns True if an old item was evicted."""
        with self._lock:
            evicted = len(self._items) >= self._maxsize
            if evicted:
                self._items.popleft()
                self._dropped += 1
            self._items.append((session_id, command))
            return evicted

    def put(self, session_id: int, command) -> bool:
        """Append an item without blocking, dropping the oldest when full."""
        self._put(session_id, command)
        return True

    def put_detailed(self, session_id: int, command) -> bool:
        """Like :meth:`put` but returns True when the oldest item was dropped."""
        return self._put(session_id, command)

    def put_close(self, session_id: int) -> bool:
        """Queue a :class:`SessionClosed` marker for ``session_id``."""
        return self.put(session_id, SessionClosed())

    def drain(self, max_items: int = 64) -> list[tuple[int, object]]:
        """Pop and return up to ``max_items`` oldest items (FIFO)."""
        try:
            limit = int(max_items)
        except (TypeError, ValueError):
            return []
        if limit <= 0:
            return []
        out: list[tuple[int, object]] = []
        with self._lock:
            count = min(limit, len(self._items))
            for _ in range(count):
                out.append(self._items.popleft())
        return out

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def empty(self) -> bool:
        with self._lock:
            return not self._items

    def qsize(self) -> int:
        with self._lock:
            return len(self._items)

    @property
    def dropped(self) -> int:
        with self._lock:
            return self._dropped

    @property
    def maxsize(self) -> int:
        return self._maxsize


class _TokenBucket:
    """Small monotonic-clock token bucket with optional paired consumption."""

    def __init__(self, rate: float, capacity: float):
        self.rate = max(0.0, float(rate))
        self.capacity = max(1.0, float(capacity))
        self._tokens = self.capacity
        self._last = time.monotonic()
        self._lock = threading.Lock()

    def _refill_locked(self, now: float) -> None:
        elapsed = now - self._last
        if elapsed > 0.0:
            self._last = now
            if self.rate > 0.0:
                self._tokens = min(self.capacity, self._tokens + elapsed * self.rate)

    def try_consume(self, now: float | None = None) -> bool:
        if now is None:
            now = time.monotonic()
        with self._lock:
            self._refill_locked(now)
            if self._tokens >= 1.0:
                self._tokens -= 1.0
                return True
            return False

    def try_consume_pair(self, other: '_TokenBucket',
                         now: float | None = None) -> bool:
        """Consume one token from ``self`` and ``other`` atomically.

        Lock ordering is always first the per-client bucket, then the global
        bucket, so no cycle can form.
        """
        if now is None:
            now = time.monotonic()
        with self._lock:
            self._refill_locked(now)
            if self._tokens < 1.0:
                return False
            with other._lock:
                other._refill_locked(now)
                if other._tokens < 1.0:
                    return False
                other._tokens -= 1.0
            self._tokens -= 1.0
            return True


class _ClientConn:
    __slots__ = ('sid', 'sock', 'thread', 'hello_done')

    def __init__(self, sid: int, sock: socket.socket):
        self.sid = sid
        self.sock = sock
        self.thread: threading.Thread | None = None
        self.hello_done = False


class EventServer:
    """Loopback-only JSON Lines event server feeding an :class:`EventInbox`.

    Trust model: any local process can reach the loopback port; messages are
    strictly validated and can only affect synthesized grip haptics.
    """

    def __init__(self, inbox, host: str = '127.0.0.1', port=None,
                 lease_ms: int = LEASE_MS,
                 hello_timeout: float = HELLO_TIMEOUT,
                 heartbeat_timeout: float = HEARTBEAT_TIMEOUT,
                 max_clients: int = MAX_CLIENTS,
                 event_rate_hz: float = EVENT_RATE_HZ,
                 event_burst: float = EVENT_BURST,
                 send_rate_limit_per_s: float = 2.0,
                 ping_rate_hz: float = 5.0,
                 ping_burst: float = 5.0,
                 rate_strike_limit: int = 24,
                 global_event_rate_hz: float = GLOBAL_EVENT_RATE_HZ,
                 global_event_burst: float = GLOBAL_EVENT_BURST,
                 scheduler_enabled: bool = False):
        self._inbox = inbox
        # Only loopback binds are permitted; host is accepted for API symmetry.
        self._host = _BIND_HOST
        self._config_port = self._resolve_port(port)
        self._lease_ms = int(lease_ms)
        self._hello_timeout = max(0.0, float(hello_timeout))
        self._heartbeat_timeout = max(0.0, float(heartbeat_timeout))
        self._max_clients = max(0, int(max_clients))
        self._event_rate_hz = float(event_rate_hz)
        self._event_burst = float(event_burst)
        self._send_rate_limit_per_s = max(0.0, float(send_rate_limit_per_s))
        self._ping_rate_hz = max(0.0, float(ping_rate_hz))
        self._ping_burst = max(1.0, float(ping_burst))
        self._rate_strike_limit = max(1, int(rate_strike_limit))
        self._scheduler_enabled = bool(scheduler_enabled)
        self._recv_chunk = min(65536, max(1024, MAX_LINE_BYTES + 1))

        self._lock = threading.RLock()
        self._lifecycle_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._listen: socket.socket | None = None
        self._accept_thread: threading.Thread | None = None
        self._bound_port: int | None = None
        self._running = False
        self._clients: dict[int, _ClientConn] = {}
        self._next_sid = 1
        self._received = 0
        self._drops = 0
        self._queue_drops = 0
        self._rate_limited = 0
        self._errors = 0
        self._error: str | None = None

        global_burst = max(1.0, float(global_event_burst))
        self._global_event_bucket = _TokenBucket(global_event_rate_hz, global_burst)

    @staticmethod
    def _resolve_port(port) -> int:
        if port is None:
            raw = os.environ.get('DUALSENSE_EVENT_PORT')
            if raw is None or raw.strip() == '':
                return DEFAULT_PORT
            try:
                candidate = int(raw.strip())
            except (TypeError, ValueError):
                return DEFAULT_PORT
            if not 0 <= candidate <= 65535:
                return DEFAULT_PORT
            return candidate
        try:
            candidate = int(port)
        except (TypeError, ValueError):
            return DEFAULT_PORT
        if not 0 <= candidate <= 65535:
            return DEFAULT_PORT
        return candidate

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        bound = self._bound_port
        if bound is not None:
            return bound
        return self._config_port

    @property
    def running(self) -> bool:
        with self._lock:
            return self._running

    def start(self) -> bool:
        """Bind and start accepting connections.  Returns False on failure."""
        with self._lifecycle_lock:
            with self._lock:
                if self._running:
                    return True
                stop_event = threading.Event()
                self._stop_event = stop_event
                self._error = None
                self._bound_port = None
                self._listen = None
                self._accept_thread = None

            sock = None
            try:
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                sock.bind((self._host, self._config_port))
                sock.listen(max(5, self._max_clients * 2))
                # Non-blocking accept avoids a select/accept race where a
                # reset connection leaves accept() blocked forever (and
                # stop() closing the fd fails to wake it).
                sock.setblocking(False)
                bound_port = int(sock.getsockname()[1])
            except Exception as exc:  # bind failure must not escape start()
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
                with self._lock:
                    self._running = False
                    self._bound_port = None
                    self._errors += 1
                    self._error = f'failed to listen on {self._host}:{self._config_port}: {exc}'
                return False

            accept_thread = threading.Thread(
                target=self._accept_loop,
                args=(sock, stop_event),
                daemon=True,
                name='event-server-accept',
            )
            with self._lock:
                self._listen = sock
                self._bound_port = bound_port
                self._accept_thread = accept_thread
                self._running = True
            try:
                accept_thread.start()
            except Exception as exc:
                try:
                    sock.close()
                except OSError:
                    pass
                with self._lock:
                    self._listen = None
                    self._bound_port = None
                    self._accept_thread = None
                    self._running = False
                    self._errors += 1
                    self._error = f'failed to start accept thread: {exc}'
                return False
            return True

    def stop(self, timeout: float = 1.5) -> None:
        """Stop the server, close all sessions, and release the port safely."""
        try:
            tmo = float(timeout)
        except (TypeError, ValueError):
            tmo = 1.5
        if not math.isfinite(tmo):
            tmo = 1.5
        tmo = max(0.0, tmo)
        with self._lifecycle_lock:
            with self._lock:
                self._running = False
                self._stop_event.set()
                listen = self._listen
                self._listen = None
                accept_thread = self._accept_thread
                self._accept_thread = None
                clients = list(self._clients.values())

            if listen is not None:
                try:
                    listen.close()
                except OSError:
                    pass

            # Unblock client reads; handlers notice shutdown/stop quickly.
            for client in clients:
                try:
                    client.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            deadline = time.monotonic() + tmo
            current = threading.current_thread()
            if accept_thread is not None and accept_thread is not current:
                remaining_time = deadline - time.monotonic()
                try:
                    accept_thread.join(max(0.0, remaining_time))
                except RuntimeError:
                    pass
            for client in clients:
                thread = client.thread
                if thread is None or thread is current:
                    continue
                remaining_time = deadline - time.monotonic()
                try:
                    thread.join(max(0.0, remaining_time))
                except RuntimeError:
                    pass

            with self._lock:
                remaining = list(self._clients.values())
            for client in remaining:
                try:
                    client.sock.close()
                except OSError:
                    pass
                self._finalize_client(client.sid)

            with self._lock:
                self._bound_port = None

    def status(self) -> dict:
        with self._lock:
            return {
                'running': bool(self._running),
                'port': int(self.port),
                'clients': len(self._clients),
                'received': int(self._received),
                'drops': int(self._drops),
                'queue_drops': int(self._queue_drops),
                'rate_limited': int(self._rate_limited),
                'errors': int(self._errors),
                'error': self._error,
            }

    # ------------------------------------------------------------------ internals

    def _inc_received(self) -> None:
        with self._lock:
            self._received += 1

    def _inc_drops(self) -> None:
        with self._lock:
            self._drops += 1

    def _inc_queue_drops(self) -> None:
        with self._lock:
            self._queue_drops += 1

    def _inc_rate_limited(self) -> None:
        with self._lock:
            self._rate_limited += 1

    def _inc_errors(self) -> None:
        with self._lock:
            self._errors += 1

    def _record_error(self, msg) -> None:
        with self._lock:
            self._errors += 1
            self._error = str(msg)

    @staticmethod
    def _encode_outbound(payload) -> bytes:
        if isinstance(payload, (bytes, bytearray)):
            data = bytes(payload)
        elif isinstance(payload, str):
            data = payload.encode('utf-8')
        else:
            data = json.dumps(
                payload, separators=(',', ':'), ensure_ascii=False, allow_nan=False
            ).encode('utf-8')
            data += b'\n'
            return data
        if not data.endswith(b'\n'):
            data += b'\n'
        return data

    def _send_payload(self, conn: socket.socket, payload) -> bool:
        try:
            conn.sendall(self._encode_outbound(payload))
            return True
        except (OSError, TypeError, ValueError):
            return False

    def _send_error(self, conn: socket.socket, error_bucket: _TokenBucket,
                    code: str, msg: str, force: bool = False) -> bool | None:
        """Send an error reply subject to the per-connection error limiter.

        Returns True/False for send success, or None when the reply was
        suppressed by the limiter.
        """
        if not force and not error_bucket.try_consume():
            return None
        return self._send_payload(conn, make_error(code, msg))

    def _finalize_client(self, sid: int) -> None:
        with self._lock:
            client = self._clients.pop(sid, None)
            if client is None:
                return
        try:
            client.sock.close()
        except OSError:
            pass
        if client.hello_done:
            self._inbox.put_close(sid)

    def _accept_loop(self, listen: socket.socket, stop_event: threading.Event) -> None:
        try:
            while not stop_event.is_set():
                try:
                    readable, _, _ = select.select([listen], [], [], _ACCEPT_POLL_TIMEOUT)
                except (OSError, ValueError):
                    if stop_event.is_set():
                        break
                    self._inc_errors()
                    time.sleep(0.05)
                    continue
                if stop_event.is_set():
                    break
                if not readable:
                    continue
                try:
                    conn, _addr = listen.accept()
                except (BlockingIOError, InterruptedError, socket.timeout):
                    continue
                except OSError:
                    if stop_event.is_set():
                        break
                    self._inc_errors()
                    time.sleep(0.05)
                    continue

                if stop_event.is_set():
                    try:
                        conn.close()
                    except OSError:
                        pass
                    break

                try:
                    conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass

                with self._lock:
                    at_capacity = len(self._clients) >= self._max_clients
                if at_capacity:
                    self._inc_errors()
                    try:
                        conn.settimeout(0.2)
                        self._send_payload(
                            conn, make_error('rate_limited', 'too many clients')
                        )
                    except OSError:
                        pass
                    finally:
                        try:
                            conn.close()
                        except OSError:
                            pass
                    continue

                with self._lock:
                    if stop_event.is_set():
                        try:
                            conn.close()
                        except OSError:
                            pass
                        break
                    sid = self._next_sid
                    self._next_sid += 1
                    client = _ClientConn(sid, conn)
                    thread = threading.Thread(
                        target=self._client_entry,
                        args=(client,),
                        daemon=True,
                        name=f'event-client-{sid}',
                    )
                    client.thread = thread
                    self._clients[sid] = client
                try:
                    thread.start()
                except Exception as exc:
                    self._record_error(
                        f'failed to start client thread {sid}: {exc}')
                    try:
                        conn.close()
                    except OSError:
                        pass
                    with self._lock:
                        self._clients.pop(sid, None)
        except Exception as exc:  # keep accept failures observable, never crash silently
            try:
                listen.close()
            except OSError:
                pass
            with self._lock:
                if not stop_event.is_set():
                    self._errors += 1
                    self._error = f'accept loop failed: {exc}'
                    self._running = False

    def _client_entry(self, client: _ClientConn) -> None:
        try:
            self._handle_client(client)
        except Exception as exc:
            self._record_error(
                f'client session {client.sid} failed: '
                f'{type(exc).__name__}: {exc}')
        finally:
            try:
                client.sock.close()
            except OSError:
                pass
            self._finalize_client(client.sid)

    def _handle_hello(self, conn: socket.socket, sid: int, line: bytes,
                      error_bucket: _TokenBucket) -> bool:
        """Validate the first line and send welcome.  Returns True on success."""
        try:
            obj = decode_json_line(line)
            hello = parse_hello(obj)
        except ProtocolError as exc:
            self._inc_errors()
            self._send_error(conn, error_bucket, exc.code, exc.msg, force=True)
            return False
        advertised = None
        if (self._scheduler_enabled
                and 'due_sample' in hello.capabilities):
            advertised = ['due_sample']
        if not self._send_payload(
                conn, make_welcome(sid, self._lease_ms,
                                   max_clients=self._max_clients,
                                   max_line=MAX_LINE_BYTES,
                                   capabilities=advertised)):
            return False
        return True

    def _enqueue(self, sid: int, cmd) -> None:
        put_detailed = getattr(self._inbox, 'put_detailed', None)
        if put_detailed is not None:
            evicted = bool(put_detailed(sid, cmd))
            if evicted:
                self._inc_queue_drops()
            self._inc_received()
            return
        if not self._inbox.put(sid, cmd):
            self._inc_queue_drops()
        else:
            self._inc_received()

    def _reject_rate_limited(self, conn: socket.socket, error_bucket: _TokenBucket,
                      abuse: dict, msg: str, outcome: str) -> str:
        self._inc_rate_limited()
        self._inc_drops()
        abuse['strikes'] += 1
        result = self._send_error(conn, error_bucket, 'rate_limited', msg)
        if result is False or abuse['strikes'] >= self._rate_strike_limit:
            return 'close'
        return outcome

    def _process_command(self, conn: socket.socket, sid: int, line: bytes,
                         client_bucket: _TokenBucket,
                         error_bucket: _TokenBucket,
                         ping_bucket: _TokenBucket,
                         abuse: dict) -> str:
        """Process one post-handshake line.

        Returns 'valid' (refresh heartbeat), 'error' (non-fatal parse error),
        or 'close' (fatal error, abuse limit, or send failure).
        """
        try:
            obj = decode_json_line(line)
            cmd = parse_command(obj)
        except ProtocolError as exc:
            self._inc_errors()
            abuse['strikes'] += 1
            result = self._send_error(
                conn, error_bucket, exc.code, exc.msg, force=bool(exc.fatal)
            )
            if (exc.fatal or result is False
                    or abuse['strikes'] >= self._rate_strike_limit):
                return 'close'
            return 'error'

        if (isinstance(cmd, Event) and cmd.due_sample is not None
                and not self._scheduler_enabled):
            self._inc_errors()
            abuse['strikes'] += 1
            result = self._send_error(
                conn, error_bucket, 'bad_request',
                'due_sample is not enabled')
            if result is False or abuse['strikes'] >= self._rate_strike_limit:
                return 'close'
            return 'error'

        if isinstance(cmd, Ping):
            if not ping_bucket.try_consume():
                return self._reject_rate_limited(
                    conn, error_bucket, abuse, 'ping rate limit exceeded', 'error'
                )
            if not self._send_payload(conn, make_pong()):
                return 'close'
            return 'valid'

        if isinstance(cmd, (Event, Layer)):
            if not client_bucket.try_consume_pair(self._global_event_bucket):
                return self._reject_rate_limited(
                    conn, error_bucket, abuse, 'event rate limit exceeded', 'valid'
                )
            self._enqueue(sid, cmd)
            return 'valid'

        if isinstance(cmd, Control):
            if not client_bucket.try_consume():
                return self._reject_rate_limited(
                    conn, error_bucket, abuse, 'control rate limit exceeded', 'error'
                )
            self._enqueue(sid, cmd)
            return 'valid'

        # parse_command currently only yields the classes above; be defensive.
        self._inc_errors()
        result = self._send_error(
            conn, error_bucket, 'bad_request', 'unsupported command'
        )
        if result is False:
            return 'close'
        return 'error'

    def _handle_client(self, client: _ClientConn) -> None:
        sid = client.sid
        conn = client.sock
        try:
            conn.settimeout(_POLL_TIMEOUT)
        except (OSError, ValueError) as exc:
            self._record_error(f'client {sid} socket setup failed: {exc}')
            try:
                conn.close()
            except OSError:
                pass
            return

        error_capacity = max(_MAX_PENDING_ERRORS, self._send_rate_limit_per_s)
        error_bucket = _TokenBucket(self._send_rate_limit_per_s, error_capacity)
        client_bucket = _TokenBucket(self._event_rate_hz, self._event_burst)
        ping_bucket = _TokenBucket(self._ping_rate_hz, self._ping_burst)
        abuse = {'strikes': 0}

        buf = bytearray()
        hello_done = False
        hello_deadline = time.monotonic() + self._hello_timeout
        last_active = time.monotonic()
        closing = False

        while not closing and not self._stop_event.is_set():
            now = time.monotonic()
            if not hello_done:
                if now >= hello_deadline:
                    break
            elif now >= last_active + self._heartbeat_timeout:
                break

            try:
                chunk = conn.recv(self._recv_chunk)
            except socket.timeout:
                continue
            except OSError:
                break
            if not chunk:
                break
            buf.extend(chunk)

            while not closing:
                if self._stop_event.is_set():
                    closing = True
                    break
                newline = buf.find(b'\n')
                if newline < 0:
                    if len(buf) > MAX_LINE_BYTES:
                        self._inc_errors()
                        self._send_error(
                            conn, error_bucket, 'too_large',
                            f'line exceeds {MAX_LINE_BYTES} bytes', force=True,
                        )
                        closing = True
                    break
                if newline > MAX_LINE_BYTES:
                    self._inc_errors()
                    self._send_error(
                        conn, error_bucket, 'too_large',
                        f'line exceeds {MAX_LINE_BYTES} bytes', force=True,
                    )
                    buf.clear()
                    closing = True
                    break

                line = bytes(buf[:newline])
                del buf[:newline + 1]
                if not line.strip():
                    continue

                if not hello_done:
                    if time.monotonic() >= hello_deadline:
                        closing = True
                        break
                    if not self._handle_hello(conn, sid, line, error_bucket):
                        closing = True
                        break
                    hello_done = True
                    client.hello_done = True
                    last_active = time.monotonic()
                else:
                    outcome = self._process_command(
                        conn, sid, line, client_bucket, error_bucket,
                        ping_bucket, abuse
                    )
                    if outcome == 'close':
                        closing = True
                        break
                    if outcome == 'valid':
                        last_active = time.monotonic()
                    if time.monotonic() >= last_active + self._heartbeat_timeout:
                        closing = True
                        break

        # Handler cleanup happens in _client_entry's finally block.
