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
MIC_CTL_REPORT = 0x32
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
    """Opus mic packets -> 48 kHz mono int16 ring with a small playout buffer."""

    PREBUFFER = 2400       # 50 ms
    MAX_BUFFER = 9600      # 200 ms

    def __init__(self):
        self._lock = threading.Lock()
        self._decoder = None
        self._buf = np.zeros(0, dtype=np.int16)
        self._last_counter = None
        self._playing = False
        self.packets = 0
        self.lost = 0
        self.underruns = 0
        self.last_packet_at = 0.0
        self.peak = 0.0
        self.pcm_peak = 0.0

    def reset(self):
        with self._lock:
            self._buf = np.zeros(0, dtype=np.int16)
            self._last_counter = None
            self._playing = False
            self.packets = 0
            self.lost = 0
            self.underruns = 0

    def _decode(self, packet: bytes):
        if self._decoder is None:
            self._decoder = OpusDecoder()
        try:
            arr = self._decoder.decode(packet)   # (2, n) float32
        except Exception:
            return None
        if arr is None or arr.size == 0:
            return None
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
            self.packets += 1
            self.last_packet_at = time.monotonic()

    def read(self, n: int) -> np.ndarray:
        n = int(n)
        with self._lock:
            if not self._playing and self._buf.size < self.PREBUFFER:
                return np.zeros(n, dtype=np.int16)
            self._playing = True
            out = self._buf[:n]
            self._buf = self._buf[n:]
            if out.size < n:
                self._playing = False
                self.underruns += 1
                pad = np.zeros(n - out.size, dtype=np.int16)
                out = np.concatenate((out, pad)) if out.size else pad
            return out.copy()

    def has_signal(self, window=0.5) -> bool:
        return (time.monotonic() - self.last_packet_at) < window
