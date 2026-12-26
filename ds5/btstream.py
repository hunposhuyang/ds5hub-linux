"""Bluetooth DualSense stream policy and pipeline state (ADR-0005).

``BtStreamPipeline`` owns the stream policy layer for the Bluetooth 0x36
audio/haptics stream and the 0x32 haptics-only fallback:

* 8-bit ``audio_seq`` (the 4-bit packet ``seq`` stays on the transport);
* silence-gate thresholds and FULL/HAPTICS/IDLE mode with hold windows;
* pending Opus/haptic queues and drop-oldest accounting;
* codec orchestration (``SpeakerReservoir`` / ``HapticDownsampler``) and
  codec resets on idle/mode boundaries;
* the ``haptics_only_available`` degrade flag, 0x32 -> 0x36 fallback
  decision and deterministic 0x32 retry backoff;
* stream counters exposed through ``snapshot()`` / ``metrics()``.

The pipeline never sleeps, never touches the Bluetooth transport and never
calls back into ``BridgeBackend`` while holding its internal lock.  The
backend driver supplies ``now`` and executes the actual write transaction
(both phases) under ``ioctl_lock``; codec/report encoding stays outside the
pipeline state lock.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass, replace
import logging
import threading

import numpy as np

from . import hidproto
from .btcodec import HapticDownsampler, SpeakerReservoir
from .timebase import BT_PACKET_PERIOD_S

log = logging.getLogger(__name__)

STREAM_PERIOD = BT_PACKET_PERIOD_S
STREAM_MODE_IDLE = 'idle'
STREAM_MODE_HAPTICS = 'haptics'
STREAM_MODE_FULL = 'full'

WRITE_KIND_FULL = 'full'
WRITE_KIND_HAPTICS_ONLY = 'haptics_only'

WRITE_STATUS_OK = 'ok'
WRITE_STATUS_SHORT = 'short'
WRITE_STATUS_ERROR = 'error'


def scale_s16(samples, gain):
    """Scale S16 samples by a gain snapshot (existing bridge semantics)."""
    if gain == 1.0:
        return samples
    if gain <= 0.0:
        return np.zeros_like(samples, dtype=np.int16)
    scaled = np.rint(samples.astype(np.float32) * float(gain))
    return np.clip(scaled, -32768, 32767).astype(np.int16)


def s16_peak(samples):
    """Return the absolute S16 peak of a sample array (0 for empty)."""
    if samples.size == 0:
        return 0
    lo = int(samples.min())
    hi = int(samples.max())
    return hi if hi >= -lo else -lo


def parse_iso_out_frames(frames):
    """Parse one raw 4-channel S16 ISO OUT block.

    Returns an ``(n, 4)`` view with any trailing partial frame dropped, or
    ``None`` when the block has fewer than four samples.  Odd byte lengths
    still raise ``ValueError`` from ``np.frombuffer`` (recorded by the
    backend as an ``iso_out_errors`` increment).
    """
    arr = np.frombuffer(frames, dtype='<i2')
    n = len(arr) // 4
    if n == 0:
        return None
    return arr[:n * 4].reshape(n, 4)


@dataclass(frozen=True)
class StreamTicket:
    """Packets reserved before the stream driver sleeps."""

    opus: bytes | None
    haptic: bytes | None
    generation: int


@dataclass(frozen=True)
class StreamSendPlan:
    """Write specification decided at the serialized write point."""

    kind: str
    opus: bytes | None
    haptic: bytes | None
    common47: bytes
    mic: bool
    audio_seq: int | None = None
    generation: int = 0


@dataclass(frozen=True)
class StreamWriteResult:
    """Explicit transport write result returned by the backend."""

    status: str = WRITE_STATUS_OK
    detail: str = ''

    @property
    def ok(self) -> bool:
        return self.status == WRITE_STATUS_OK


class BtStreamPipeline:
    """Deep module owning Bluetooth stream policy/state (ADR-0005)."""

    MAX_PENDING_PACKETS = 3
    # Silence gating: stop the 0x36 stream after 300 ms without any signal,
    # and use the 142-byte 0x32 haptics-only report after 2 s without speaker
    # audio while haptics remain active (matches DS5Dongle's tested timings).
    AUDIO_SILENCE_HANGOVER = 0.300
    SPEAKER_SILENCE_HANGOVER = 2.0
    STREAM_SILENCE_LEVEL = 2
    # HapticDownsampler truncates (sum of 15 samples) / 3840 to S8, so raw
    # peaks <= 255 are mathematically guaranteed to produce an all-zero
    # 64-byte haptic payload.
    HAPTIC_SILENCE_LEVEL = 255
    # After a 0x32 haptics-only write failure, retry after a deterministic
    # exponential backoff matching the bridge lifecycle bounds.
    HAPTICS_ONLY_RETRY_INITIAL = 5.0
    HAPTICS_ONLY_RETRY_MAX = 60.0

    _SCALAR_FIELDS = (
        'mode', 'generation', 'audio_seq', 'activity_started',
        'audio_active_until', 'speaker_active_until',
        'haptics_only_available',
        'haptics_only_backoff', 'haptics_only_retry_at',
        'haptics_only_last_failure_at', 'haptics_only_recovered_at',
        'haptics_only_last_error', 'haptics_only_recoveries',
        'haptics_only_retries',
        'opus_count', 'haptic_count', 'opus_discarded', 'opus_drops',
        'haptic_drops', 'stream_packets_full', 'stream_packets_haptics_only',
        'stream_idle_transitions', 'stream_errors',
        'haptics_only_write_errors', 'iso_out_drops', 'iso_out_errors',
        'bt_write_errors', 'spk_peak', 'hap_in_peak',
    )
    _PENDING_FIELDS = ('opus_pending', 'haptic_pending')

    def __init__(self, *, reservoir=None, downsampler=None,
                 stream_builder=None, haptics_only_builder=None,
                 haptic_silence_level=None, max_pending_packets=None,
                 latency_byte=None):
        self._lock = threading.Lock()
        if reservoir is None:
            reservoir = SpeakerReservoir()
        if downsampler is None:
            downsampler = HapticDownsampler()
        self._reservoir = reservoir
        self._downsampler = downsampler
        self._stream_builder = stream_builder or hidproto.stream_report
        self._haptics_only_builder = (
            haptics_only_builder or hidproto.haptics_only_report)
        if haptic_silence_level is None:
            haptic_silence_level = self.HAPTIC_SILENCE_LEVEL
        if max_pending_packets is None:
            max_pending_packets = self.MAX_PENDING_PACKETS
        if latency_byte is None:
            latency_byte = hidproto.STREAM_DEFAULT_LATENCY
        self._haptic_silence_level = self._coerce_int_option(
            haptic_silence_level, 'haptic_silence_level',
            minimum=0, maximum=32767)
        self.MAX_PENDING_PACKETS = self._coerce_int_option(
            max_pending_packets, 'max_pending_packets',
            minimum=1, maximum=8)
        latency_byte = self._coerce_int_option(
            latency_byte, 'latency_byte', minimum=0, maximum=255)
        if latency_byte not in (16, 32, 64):
            raise ValueError(
                f'latency_byte must be one of (16, 32, 64), got {latency_byte}')
        self._latency_byte = latency_byte

        self._mode = STREAM_MODE_IDLE
        self._generation = 0
        self._audio_seq = 0
        self._activity_started = False
        self._audio_active_until = 0.0
        self._speaker_active_until = 0.0
        self._haptics_only_available = True
        self._haptics_only_backoff = float(self.HAPTICS_ONLY_RETRY_INITIAL)
        self._haptics_only_retry_at = 0.0
        self._haptics_only_last_failure_at = 0.0
        self._haptics_only_recovered_at = 0.0
        self._haptics_only_last_error = ''
        self._haptics_only_recoveries = 0
        self._haptics_only_retries = 0
        self._haptics_only_recovery_pending = False
        self._opus_pending = deque()
        self._haptic_pending = deque()
        self._opus_count = 0
        self._haptic_count = 0
        self._opus_discarded = 0
        self._opus_drops = 0
        self._haptic_drops = 0
        self._stream_packets_full = 0
        self._stream_packets_haptics_only = 0
        self._stream_idle_transitions = 0
        self._stream_errors = 0
        self._haptics_only_write_errors = 0
        self._iso_out_drops = 0
        self._iso_out_errors = 0
        self._bt_write_errors = 0
        self._spk_peak = 0.0
        self._hap_in_peak = 0.0

    @staticmethod
    def _coerce_int_option(value, name, *, minimum, maximum=None):
        if isinstance(value, (bool, np.bool_)) or not isinstance(
                value, (int, np.integer)):
            raise ValueError(f'{name} must be an integer, got {value!r}')
        number = int(value)
        if number < minimum or (maximum is not None and number > maximum):
            if maximum is None:
                raise ValueError(f'{name} must be >= {minimum}, got {number}')
            raise ValueError(
                f'{name} must be in {minimum}..{maximum}, got {number}')
        return number

    # --- public observation / deterministic test seams ---
    def metrics(self):
        """Return a scalar snapshot of stream state and counters."""
        with self._lock:
            return self._metrics_locked()

    def snapshot(self):
        """Return scalar state/counters plus copies of the pending queues."""
        with self._lock:
            data = self._metrics_locked()
            data.update({
                'opus_pending': list(self._opus_pending),
                'haptic_pending': list(self._haptic_pending),
            })
            return data

    def pending_lengths(self):
        """Lightweight snapshot of the pending Opus/haptic queue lengths."""
        with self._lock:
            return len(self._opus_pending), len(self._haptic_pending)

    def mode_snapshot(self):
        """Explicit read-only stream-mode seam (ADR-0005 policy unchanged).

        Returns the currently stored normalized mode without evaluating hold
        windows, mutating queues/counters or consuming a packet.
        """
        with self._lock:
            return self._mode

    @property
    def mode(self):
        """Read-only public stream mode (``idle``/``haptics``/``full``)."""
        return self.mode_snapshot()

    def iso_out_error_count(self):
        """Lightweight snapshot of the ISO OUT error counter."""
        with self._lock:
            return self._iso_out_errors

    def restore(self, state=None, **fields):
        """Restore policy state from a snapshot (deterministic test/tool seam).

        Production code mutates state through ``observe_block``,
        ``prepare_write``, ``render``, ``on_write_failure``,
        ``record_send``, ``record_stream_error``, ``record_iso_out_error``,
        ``record_iso_out_drop``, ``record_bt_write_error``, ``clear`` and
        ``close``.  Tests and offline tools use this seam to seed or rewind
        deterministic scenarios without touching private fields.
        """
        data = dict(state or {})
        data.update(fields)
        allowed = set(self._SCALAR_FIELDS) | set(self._PENDING_FIELDS) | {
            'opus_pending_len', 'haptic_pending_len'}
        unknown = set(data) - allowed
        if unknown:
            raise TypeError(
                'unknown stream state field(s): ' + ', '.join(sorted(unknown)))
        with self._lock:
            if 'mode' in data:
                mode = data['mode']
                if mode not in (STREAM_MODE_IDLE, STREAM_MODE_HAPTICS,
                                STREAM_MODE_FULL):
                    raise ValueError(f'invalid stream mode: {mode!r}')
                self._mode = mode
            if 'generation' in data:
                self._generation = int(data['generation'])
            if 'audio_seq' in data:
                self._audio_seq = int(data['audio_seq']) & 0xFF
            if 'activity_started' in data:
                self._activity_started = bool(data['activity_started'])
            if 'audio_active_until' in data:
                self._audio_active_until = float(data['audio_active_until'])
            if 'speaker_active_until' in data:
                self._speaker_active_until = float(
                    data['speaker_active_until'])
            if 'haptics_only_available' in data:
                available = bool(data['haptics_only_available'])
                self._haptics_only_available = available
                self._haptics_only_recovery_pending = not available
                if available:
                    if 'haptics_only_retry_at' not in data:
                        self._haptics_only_retry_at = 0.0
                    if 'haptics_only_backoff' not in data:
                        self._haptics_only_backoff = float(
                            self.HAPTICS_ONLY_RETRY_INITIAL)
                elif 'haptics_only_retry_at' not in data:
                    # Legacy/partial degraded snapshots must still schedule a
                    # retry deadline instead of staying degraded forever.
                    backoff = (
                        float(data['haptics_only_backoff'])
                        if 'haptics_only_backoff' in data
                        else self._haptics_only_backoff)
                    last_failure = (
                        float(data['haptics_only_last_failure_at'])
                        if 'haptics_only_last_failure_at' in data
                        else self._haptics_only_last_failure_at)
                    self._haptics_only_retry_at = (
                        max(0.0, last_failure) + backoff)
            if 'haptics_only_backoff' in data:
                self._haptics_only_backoff = float(
                    data['haptics_only_backoff'])
            if 'haptics_only_retry_at' in data:
                self._haptics_only_retry_at = float(
                    data['haptics_only_retry_at'])
            if 'haptics_only_last_failure_at' in data:
                self._haptics_only_last_failure_at = float(
                    data['haptics_only_last_failure_at'])
            if 'haptics_only_recovered_at' in data:
                self._haptics_only_recovered_at = float(
                    data['haptics_only_recovered_at'])
            if 'haptics_only_last_error' in data:
                self._haptics_only_last_error = str(
                    data['haptics_only_last_error'])[:240]
            if 'opus_pending' in data:
                self._opus_pending = deque(data['opus_pending'])
            if 'haptic_pending' in data:
                self._haptic_pending = deque(data['haptic_pending'])
            for key in (
                    'opus_count', 'haptic_count', 'opus_discarded',
                    'opus_drops', 'haptic_drops', 'stream_packets_full',
                    'stream_packets_haptics_only', 'stream_idle_transitions',
                    'stream_errors', 'haptics_only_write_errors',
                    'haptics_only_recoveries', 'haptics_only_retries',
                    'iso_out_drops', 'iso_out_errors', 'bt_write_errors'):
                if key in data:
                    setattr(self, '_' + key, int(data[key]))
            if 'spk_peak' in data:
                self._spk_peak = float(data['spk_peak'])
            if 'hap_in_peak' in data:
                self._hap_in_peak = float(data['hap_in_peak'])

    def _metrics_locked(self):
        return {
            'mode': self._mode,
            'generation': self._generation,
            'audio_seq': self._audio_seq,
            'activity_started': self._activity_started,
            'audio_active_until': self._audio_active_until,
            'speaker_active_until': self._speaker_active_until,
            'haptics_only_available': self._haptics_only_available,
            'haptics_only_backoff': self._haptics_only_backoff,
            'haptics_only_retry_at': self._haptics_only_retry_at,
            'haptics_only_last_failure_at': (
                self._haptics_only_last_failure_at),
            'haptics_only_recovered_at': self._haptics_only_recovered_at,
            'haptics_only_last_error': self._haptics_only_last_error,
            'haptics_only_recoveries': self._haptics_only_recoveries,
            'haptics_only_retries': self._haptics_only_retries,
            'opus_pending_len': len(self._opus_pending),
            'haptic_pending_len': len(self._haptic_pending),
            'opus_count': self._opus_count,
            'haptic_count': self._haptic_count,
            'opus_discarded': self._opus_discarded,
            'opus_drops': self._opus_drops,
            'haptic_drops': self._haptic_drops,
            'stream_packets_full': self._stream_packets_full,
            'stream_packets_haptics_only': self._stream_packets_haptics_only,
            'stream_idle_transitions': self._stream_idle_transitions,
            'stream_errors': self._stream_errors,
            'haptics_only_write_errors': self._haptics_only_write_errors,
            'iso_out_drops': self._iso_out_drops,
            'iso_out_errors': self._iso_out_errors,
            'bt_write_errors': self._bt_write_errors,
            'spk_peak': self._spk_peak,
            'hap_in_peak': self._hap_in_peak,
        }

    # --- public policy operations ---
    def observe_block(self, frames, gain, now):
        """Process one ISO OUT block of raw 4-channel S16 frames.

        ``gain`` is the backend's single per-block speaker gain snapshot.
        The pipeline scales speaker channels, evaluates the silence gate,
        updates mode/windows/queues and feeds the codecs.  Codec feeds and
        resets run outside the pipeline state lock, matching the legacy
        ``on_iso_out`` behavior.  Production callers parse once through
        ``parse_iso_out_frames`` and call ``observe_parsed_block``.
        """
        arr = parse_iso_out_frames(frames)
        if arr is None:
            return
        self.observe_parsed_block(arr, gain, now)

    def observe_parsed_block(self, arr, gain, now):
        """Process an already parsed ``(n, 4)`` ISO OUT block.

        ``gain`` is the backend's single per-block speaker gain snapshot.
        The backend uses this entry point after its lightweight parse/gain
        precheck so the hot path does not parse the frames twice.
        """
        left = scale_s16(arr[:, 0], gain)
        right = scale_s16(arr[:, 1], gain)
        hap_left = arr[:, 2]
        hap_right = arr[:, 3]
        speaker_peak = max(s16_peak(left), s16_peak(right))
        hap_peak = max(s16_peak(hap_left), s16_peak(hap_right))
        spk_sample = float(speaker_peak) / 32768.0
        hap_sample = float(hap_peak) / 32768.0
        speaker_active = speaker_peak > int(self.STREAM_SILENCE_LEVEL)
        haptic_active = hap_peak > int(self._haptic_silence_level)
        with self._lock:
            self._maybe_rearm_haptics_only_locked(now)
            self._spk_peak = max(self._spk_peak * 0.995, spk_sample)
            self._hap_in_peak = max(self._hap_in_peak * 0.995, hap_sample)
            # Preserve the legacy first-block path for startup/tests;
            # subsequent silent blocks follow the hangover state machine.
            first_block = not self._activity_started
            if first_block:
                self._activity_started = True
            if speaker_active:
                self._speaker_active_until = (
                    now + float(self.SPEAKER_SILENCE_HANGOVER))
            if speaker_active or haptic_active:
                self._audio_active_until = (
                    now + float(self.AUDIO_SILENCE_HANGOVER))
            audio_active = first_block or now <= self._audio_active_until
            speaker_window = first_block or now <= self._speaker_active_until
            old_mode = self._mode
            became_idle = False
            reset_reservoir = False
            if audio_active:
                full_mode = (speaker_window
                             or not self._haptics_only_available)
                new_mode = (STREAM_MODE_FULL if full_mode
                            else STREAM_MODE_HAPTICS)
                if new_mode != old_mode:
                    if (new_mode == STREAM_MODE_FULL
                            and old_mode == STREAM_MODE_HAPTICS):
                        # Do not emit stale Opus silence from the
                        # haptics-only period as the first full packet.
                        if self._opus_pending:
                            self._opus_discarded += len(self._opus_pending)
                        self._opus_pending.clear()
                    elif (new_mode == STREAM_MODE_HAPTICS
                          and old_mode != STREAM_MODE_HAPTICS):
                        if self._opus_pending:
                            self._opus_discarded += len(self._opus_pending)
                        self._opus_pending.clear()
                    if (new_mode == STREAM_MODE_HAPTICS
                            or old_mode == STREAM_MODE_HAPTICS):
                        reset_reservoir = True
                    self._mode = new_mode
                    self._generation += 1
            else:
                if old_mode != STREAM_MODE_IDLE:
                    became_idle = True
                    if self._opus_pending:
                        self._opus_discarded += len(self._opus_pending)
                    self._opus_pending.clear()
                    self._haptic_pending.clear()
                    self._stream_idle_transitions += 1
                    self._mode = STREAM_MODE_IDLE
                    self._generation += 1
            feed_opus = (audio_active
                         and self._mode != STREAM_MODE_HAPTICS)
        if not audio_active:
            if became_idle:
                self._reset_stream_codecs()
            return
        if reset_reservoir:
            # Haptics-only mode skips Opus encoding entirely; reset the
            # speaker reservoir at the mode boundary so a later resume
            # starts from a clean, phase-aligned block.
            self._reset_stream_codec(self._reservoir)
        opus = self._reservoir.feed(left, right) if feed_opus else []
        haptic = self._downsampler.feed(hap_left, hap_right)
        with self._lock:
            for packet in opus:
                self._enqueue_opus_locked(packet)
            for payload in haptic:
                self._enqueue_haptic_locked(payload)

    def _enqueue_opus_locked(self, packet):
        if len(self._opus_pending) >= self.MAX_PENDING_PACKETS:
            self._opus_pending.popleft()
            self._opus_drops += 1
        self._opus_pending.append(packet)

    def _enqueue_haptic_locked(self, payload):
        if len(self._haptic_pending) >= self.MAX_PENDING_PACKETS:
            self._haptic_pending.popleft()
            self._haptic_drops += 1
        self._haptic_pending.append(payload)

    def enqueue_opus(self, packet):
        """Append one Opus payload with the normal drop-oldest policy.

        Deterministic test/tool seam; production queues are fed through
        ``observe_block``.
        """
        with self._lock:
            self._enqueue_opus_locked(packet)

    def enqueue_haptic(self, payload):
        """Append one haptic payload with the normal drop-oldest policy.

        Deterministic test/tool seam; production queues are fed through
        ``observe_block``.
        """
        with self._lock:
            self._enqueue_haptic_locked(payload)

    def reserve(self):
        """Pop the next stream packet(s) before the driver sleeps."""
        with self._lock:
            haptics_only = (
                self._mode == STREAM_MODE_HAPTICS
                and self._haptics_only_available)
            if haptics_only:
                if self._opus_pending:
                    self._opus_discarded += len(self._opus_pending)
                    self._opus_pending.clear()
                opus = None
                haptic = (self._haptic_pending.popleft()
                          if self._haptic_pending else None)
            else:
                opus = (self._opus_pending.popleft()
                        if self._opus_pending else None)
                haptic = (self._haptic_pending.popleft()
                          if self._haptic_pending else None)
            if opus is None and haptic is None:
                return None
            return StreamTicket(
                opus=opus, haptic=haptic,
                generation=self._generation)

    def prepare_write(self, ticket, *, common47, mic):
        """Refresh stored mode/generation at the serialized write point.

        Compares only the stored mode/generation (never recomputes hold
        windows from ``now``), performs the stale-packet conversion/discard
        accounting and returns a send plan or ``None`` when the ticket became
        idle.  ``common47`` and ``mic`` are the backend's first snapshot and
        are carried on the plan so a fallback 0x36 write shares them.
        """
        common = bytes(common47) if common47 is not None else bytes(
            hidproto.COMMON_SIZE)
        with self._lock:
            mode_now = self._mode
            gen_now = self._generation
            haptics_ok = (
                mode_now == STREAM_MODE_HAPTICS
                and self._haptics_only_available)
            opus = ticket.opus
            haptic = ticket.haptic
            if gen_now != ticket.generation:
                # A mode transition happened while we waited to serialize the
                # write. Drop/convert stale packets instead of emitting 0x36
                # after idle/haptics-only.
                if mode_now == STREAM_MODE_IDLE:
                    opus = None
                    haptic = None
                elif haptics_ok and opus is not None:
                    self._opus_discarded += 1
                    opus = None
            send_haptics_only = bool(
                haptics_ok and haptic is not None and opus is None)
            if opus is None and haptic is None:
                return None
            kind = (WRITE_KIND_HAPTICS_ONLY if send_haptics_only
                    else WRITE_KIND_FULL)
            return StreamSendPlan(
                kind=kind, opus=opus, haptic=haptic,
                common47=common, mic=bool(mic), generation=gen_now)

    def _maybe_rearm_haptics_only_locked(self, now):
        if (not self._haptics_only_available
                and (self._haptics_only_retry_at <= 0.0
                     or now >= self._haptics_only_retry_at)):
            self._haptics_only_available = True
            self._haptics_only_retry_at = 0.0
            self._haptics_only_retries += 1
            log.info('haptics-only retry window elapsed at %.3f; '
                     're-enabling 0x32 probe', float(now))

    def _build_report(self, plan, *, seq, audio_seq):
        if plan.kind == WRITE_KIND_HAPTICS_ONLY:
            if self._latency_byte == hidproto.STREAM_DEFAULT_LATENCY:
                return self._haptics_only_builder(
                    haptics64=plan.haptic, seq=seq, mic=plan.mic,
                    audio_seq=audio_seq)
            return self._haptics_only_builder(
                haptics64=plan.haptic, seq=seq, mic=plan.mic,
                audio_seq=audio_seq, latency=self._latency_byte)
        if self._latency_byte == hidproto.STREAM_DEFAULT_LATENCY:
            return self._stream_builder(
                common47=plan.common47, haptics64=plan.haptic,
                opus200=plan.opus, seq=seq, mic=plan.mic,
                audio_seq=audio_seq)
        return self._stream_builder(
            common47=plan.common47, haptics64=plan.haptic,
            opus200=plan.opus, seq=seq, mic=plan.mic,
            audio_seq=audio_seq, latency=self._latency_byte)

    def render(self, plan, *, seq):
        """Build the wire report for *plan* and advance 8-bit audio_seq.

        In production the backend calls this while holding ``ioctl_lock``
        (see ``BridgeBackend.stream_step``), so report encoding stays
        serialized with 4-bit packet ``seq`` allocation and the BT write; the
        pipeline state lock is held only around ``audio_seq``, not while
        building the report.

        Ordering matches the legacy builder exactly: 0x36 advances audio_seq
        before building (so a builder error still consumes it); 0x32 builds
        first and advances only after a successful build.  A plan that already
        carries ``audio_seq`` (the 0x36 fallback retry of a failed 0x32
        attempt) reuses that value without advancing again.
        """
        if plan.audio_seq is not None:
            audio_seq = plan.audio_seq & 0xFF
            report = self._build_report(plan, seq=seq, audio_seq=audio_seq)
            return report, replace(plan, audio_seq=audio_seq)
        if plan.kind == WRITE_KIND_HAPTICS_ONLY:
            with self._lock:
                audio_seq = self._audio_seq
            report = self._build_report(plan, seq=seq, audio_seq=audio_seq)
            with self._lock:
                self._audio_seq = (audio_seq + 1) & 0xFF
            return report, replace(plan, audio_seq=audio_seq)
        with self._lock:
            audio_seq = self._audio_seq
            self._audio_seq = (audio_seq + 1) & 0xFF
        report = self._build_report(plan, seq=seq, audio_seq=audio_seq)
        return report, replace(plan, audio_seq=audio_seq)

    def on_write_failure(self, plan, result, *, now):
        """Decide fallback after a failed write.

        ``now`` is the caller's monotonic timestamp for this failure and is
        required so the retry deadline is deterministic.

        Only the 0x32 haptics-only plan falls back: the pipeline records the
        failure (reason/time), degrades haptics-only and schedules a
        deterministic exponential retry (issue #12), then returns a 0x36 plan
        that reuses the attempted 4-bit ``seq`` and 8-bit ``audio_seq``
        (issue #11) with the same first common/mic snapshot.

        If the stored mode/generation changed while the 0x32 write was in
        flight (for example a silent block switched the mode to IDLE), the
        plan is stale: the failure is still recorded/degraded, the consumed
        ``audio_seq`` is released, and ``None`` is returned so no stale
        fallback report is written and IDLE is not overridden (issue #13).
        Returns ``None`` when *result* succeeded or the plan was already 0x36.
        """
        if result.ok or plan.kind != WRITE_KIND_HAPTICS_ONLY:
            return None
        failure_now = float(now)
        with self._lock:
            delay = self._haptics_only_backoff
            self._haptics_only_write_errors += 1
            self._haptics_only_available = False
            self._haptics_only_retry_at = failure_now + delay
            self._haptics_only_backoff = min(
                delay * 2.0, float(self.HAPTICS_ONLY_RETRY_MAX))
            self._haptics_only_last_failure_at = failure_now
            self._haptics_only_recovery_pending = True
            detail = str(getattr(result, 'detail', '') or '')
            status = str(getattr(result, 'status', '') or WRITE_STATUS_ERROR)
            error = f'{status}: {detail}' if detail else status
            self._haptics_only_last_error = error[:240]
            mode_now = self._mode
            gen_now = self._generation
            stale = (mode_now == STREAM_MODE_IDLE
                     or gen_now != plan.generation)
            if stale:
                if mode_now == STREAM_MODE_HAPTICS:
                    # The current mode can no longer select haptics-only.
                    self._mode = STREAM_MODE_FULL
                    self._generation += 1
                if (plan.audio_seq is not None
                        and self._audio_seq
                        == ((plan.audio_seq + 1) & 0xFF)):
                    self._audio_seq = plan.audio_seq & 0xFF
                fallback = None
            else:
                self._mode = STREAM_MODE_FULL
                self._generation += 1
                fallback = StreamSendPlan(
                    kind=WRITE_KIND_FULL, opus=None, haptic=plan.haptic,
                    common47=plan.common47, mic=plan.mic,
                    audio_seq=plan.audio_seq,
                    generation=self._generation)
        if stale:
            log.warning(
                '0x32 haptics-only write failed (%s); stale plan dropped '
                'after mode change (mode=%s), retry in %.1fs',
                error, mode_now, delay)
        else:
            log.warning(
                '0x32 haptics-only write failed (%s); falling back to 0x36, '
                'retry in %.1fs', error, delay)
        return fallback

    def record_send(self, plan, *, now=None):
        """Account for a successfully written stream report."""
        recovered_at = None
        with self._lock:
            if plan.opus is not None:
                self._opus_count += 1
            if plan.haptic is not None:
                self._haptic_count += 1
            if plan.kind == WRITE_KIND_HAPTICS_ONLY:
                self._stream_packets_haptics_only += 1
                if self._haptics_only_recovery_pending:
                    self._haptics_only_recovery_pending = False
                    self._haptics_only_recoveries += 1
                    recovered_at = (
                        float(now) if now is not None
                        else self._haptics_only_last_failure_at)
                    self._haptics_only_recovered_at = recovered_at
                    self._haptics_only_retry_at = 0.0
                    self._haptics_only_backoff = float(
                        self.HAPTICS_ONLY_RETRY_INITIAL)
            else:
                self._stream_packets_full += 1
        if recovered_at is not None:
            log.info('0x32 haptics-only recovered at %.3f', recovered_at)

    def record_stream_error(self):
        with self._lock:
            self._stream_errors += 1

    def record_iso_out_error(self):
        with self._lock:
            self._iso_out_errors += 1

    def record_iso_out_drop(self):
        with self._lock:
            self._iso_out_drops += 1

    def record_bt_write_error(self):
        with self._lock:
            self._bt_write_errors += 1

    def clear(self):
        """Drop queued stream packets (matches stop_all cleanup)."""
        with self._lock:
            self._opus_pending.clear()
            self._haptic_pending.clear()

    def _reset_stream_codec(self, codec):
        reset = getattr(codec, 'reset', None)
        if callable(reset):
            try:
                reset()
            except Exception:
                pass

    def _reset_stream_codecs(self):
        """Reset codec resampler/ring state after an idle gap."""
        for codec in (self._reservoir, self._downsampler):
            self._reset_stream_codec(codec)

    def close(self):
        """Close the owned codecs in reservoir -> downsampler order."""
        for codec in (self._reservoir, self._downsampler):
            self._close_stream_codec(codec)

    @staticmethod
    def _close_stream_codec(codec):
        if codec is None:
            return
        close_fn = getattr(codec, 'close', None)
        if callable(close_fn):
            try:
                close_fn()
            except Exception:
                pass
            return
        # Defensive fallback matching the legacy backend cleanup path.
        rnnoise = getattr(codec, '_rnnoise', None)
        if rnnoise is not None:
            rn_close = getattr(rnnoise, 'close', None)
            if callable(rn_close):
                try:
                    rn_close()
                except Exception:
                    pass
