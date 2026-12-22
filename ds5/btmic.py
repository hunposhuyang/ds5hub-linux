"""Bluetooth DualSense microphone: enable via the 0x32 config report and decode the
71-byte Opus frames the controller sends in input report 0x31 (byte 1 low nibble = 2).

Protocol from DualSense Companion / LinuxAudio4Dualsense5 / dualwave.
"""
import threading
import time

import numpy as np

from . import hidproto
from .btcodec import OpusDecoder

MIC_REPORT_TYPE = 2
MIC_CTL_REPORT = hidproto.BT_AUDIO_CONTROL_ID
MIC_CTL_SIZE = 142
MIC_PAYLOAD = 71
MIC_FRAME = 480
MIC_IN_RATE = 48000


def mic_control_report(seq: int, enable: bool) -> bytes:
    """142-byte BT report 0x32 turning the microphone stream on or off."""
    body = bytearray([MIC_CTL_REPORT, (int(seq) & 0x0F) << 4, 0x80 | 0x11, 0x01,
                      0x02 | (1 if enable else 0)])
    body.extend(bytes(MIC_CTL_SIZE - 4 - len(body)))
    body.extend(hidproto.crc32_for(hidproto.CRC_SEED_OUTPUT, bytes(body) + b'\x00' * 4))
    return bytes(body)


class MicStream:
    """Opus mic packets -> 48 kHz mono int16 ring with an adaptive jitter buffer."""

    PREBUFFER = 720         # 15 ms initial playout target
    MIN_PREBUFFER = 480     # 10 ms
    MAX_PREBUFFER = 2400    # 50 ms
    UNDERRUN_STEP = 240     # +5 ms on underrun
    RECOVERY_STEP = 120     # -2.5 ms after a stable interval
    RECOVERY_PACKETS = 50   # ~0.5 s of stable packets per recovery step
    MAX_BUFFER = 4800       # 100 ms hard limit
    FADE_FRAMES = 48        # 1 ms edge fade on underrun/resume

    def __init__(self):
        self._lock = threading.Lock()
        self._closed = False
        self._decoder = None
        self._buf = np.zeros(0, dtype=np.int16)
        self._last_counter = None
        self._playing = False
        self._target = self.PREBUFFER
        self._stable_packets = 0
        self._fade_in = False
        self.packets = 0
        self.lost = 0
        self.underruns = 0
        self.dropped = 0
        self.last_packet_at = 0.0
        self.peak = 0.0
        self.pcm_peak = 0.0
        self.decode_error = None
        self.last_error = None

    @property
    def target_frames(self):
        with self._lock:
            return self._target

    @property
    def buffered_frames(self):
        with self._lock:
            return int(self._buf.size)

    def _close_decoder_locked(self):
        old_decoder = self._decoder
        self._decoder = None
        if old_decoder is not None:
            closer = getattr(old_decoder, 'close', None)
            if callable(closer):
                try:
                    closer()
                except Exception:
                    pass

    def close(self):
        """Release the owned Opus decoder under the stream lock.

        Thread-safe and idempotent: a concurrent ``packet()``/``read()``
        serializes on the same lock, and a second ``close()`` is a no-op.
        """
        with self._lock:
            self._closed = True
            self._close_decoder_locked()

    def reset(self):
        with self._lock:
            self._closed = False
            self._close_decoder_locked()
            self._buf = np.zeros(0, dtype=np.int16)
            self._last_counter = None
            self._playing = False
            self._target = self.PREBUFFER
            self._stable_packets = 0
            self._fade_in = False
            self.packets = 0
            self.lost = 0
            self.underruns = 0
            self.dropped = 0
            self.last_packet_at = 0.0
            self.peak = 0.0
            self.pcm_peak = 0.0
            self.decode_error = None
            self.last_error = None

    def _decode(self, packet: bytes):
        try:
            if self._closed:
                return None
            if self._decoder is None:
                self._decoder = OpusDecoder()
            arr = self._decoder.decode(packet)   # (2, n) float32
        except Exception as exc:
            self.decode_error = str(exc)
            self.last_error = str(exc)
            return None
        if arr is None or arr.size == 0:
            return None
        self.decode_error = None
        self.last_error = None
        mono = (arr[0].astype(np.float32) + arr[1].astype(np.float32)) * 0.5
        pcm = np.clip(mono * 32767.0, -32768, 32767).astype(np.int16)
        if pcm.size:
            self.peak = float(np.abs(pcm).max())
            self.pcm_peak = max(self.pcm_peak * 0.999, self.peak)
        return pcm

    def packet(self, counter: int, data: bytes):
        chunks = []
        with self._lock:
            if self._last_counter is not None:
                lost = (counter - self._last_counter - 1) & 0xFF
                if 0 < lost < 5:
                    for _ in range(lost):
                        pcm = self._decode(b'')
                        if pcm is not None:
                            chunks.append(pcm)
                        self.lost += 1
            self._last_counter = counter
            pcm = self._decode(bytes(data))
            if pcm is not None:
                chunks.append(pcm)
            if chunks:
                block = np.concatenate(chunks)
                self._buf = np.concatenate((self._buf, block)) if self._buf.size else block
                excess = self._buf.size - self.MAX_BUFFER
                if excess > 0:
                    self._buf = self._buf[excess:]
                    self.dropped += int(excess)
            self.packets += 1
            self.last_packet_at = time.monotonic()
            self._stable_packets += 1
            if self._stable_packets >= self.RECOVERY_PACKETS:
                self._stable_packets = 0
                if self._target > self.MIN_PREBUFFER:
                    self._target = max(self.MIN_PREBUFFER,
                                       self._target - self.RECOVERY_STEP)

    def _fade_edges(self, arr: np.ndarray, fade_in: bool) -> np.ndarray:
        count = min(int(arr.size), self.FADE_FRAMES)
        if count <= 1:
            return arr
        ramp = np.linspace(0.0, 1.0, count, dtype=np.float32) if fade_in \
            else np.linspace(1.0, 0.0, count, dtype=np.float32)
        out = arr.copy()
        if fade_in:
            out[:count] = np.rint(out[:count].astype(np.float32) * ramp).astype(np.int16)
        else:
            out[-count:] = np.rint(out[-count:].astype(np.float32) * ramp).astype(np.int16)
        return out

    def read(self, n: int) -> np.ndarray:
        n = int(n)
        if n <= 0:
            return np.zeros(0, dtype=np.int16)
        with self._lock:
            resuming = False
            if not self._playing:
                if self._buf.size < self._target:
                    return np.zeros(n, dtype=np.int16)
                self._playing = True
                resuming = self._fade_in
                self._fade_in = False
            out = self._buf[:n].copy()
            self._buf = self._buf[n:]
            if out.size < n:
                self._playing = False
                self._fade_in = True
                self.underruns += 1
                self._stable_packets = 0
                self._target = min(self.MAX_PREBUFFER,
                                   self._target + self.UNDERRUN_STEP)
                if out.size:
                    out = self._fade_edges(out, False)
                pad = np.zeros(n - out.size, dtype=np.int16)
                out = np.concatenate((out, pad)) if out.size else pad
            elif resuming:
                out = self._fade_edges(out, True)
            return out

    def has_signal(self, window=0.5) -> bool:
        return (self.last_packet_at > 0.0
                and (time.monotonic() - self.last_packet_at) < window)
