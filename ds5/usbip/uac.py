"""UAC1 audio-control constants, value codecs, state and gain math.

This module intentionally depends only on the Python standard library.  The
server, the backend ports and :class:`ds5.bridge.BridgeBackend` share the
same definitions through it.
"""

from __future__ import annotations

import threading
from typing import Any

UAC_MUTE = 0x01
UAC_VOLUME = 0x02
UAC_PLAYBACK_UNIT = 2
UAC_MIC_UNIT = 5
UAC_AUDIO_UNITS = (UAC_PLAYBACK_UNIT, UAC_MIC_UNIT)
# (min, max, resolution) for volume controls in signed Q8.8 dB.
UAC_VOLUME_RANGES = {
    UAC_PLAYBACK_UNIT: (-25600, 0, 256),
    UAC_MIC_UNIT: (0, 12288, 122),
}
UAC_SAMPLING_FREQ = 48000


def decode_audio_value(selector: int, raw: bytes) -> int:
    if selector == UAC_MUTE:
        if len(raw) < 1:
            raise ValueError("mute value is 1 byte")
        return 1 if raw[0] else 0
    if selector == UAC_VOLUME:
        if len(raw) < 2:
            raise ValueError("volume value is 2 bytes")
        return int.from_bytes(raw[:2], "little", signed=True)
    raise ValueError("unsupported UAC selector")


def encode_audio_value(selector: int, value: Any) -> bytes:
    if selector == UAC_MUTE:
        return bytes((1 if int(value) else 0,))
    if selector == UAC_VOLUME:
        return int(value).to_bytes(2, "little", signed=True)
    raise ValueError("unsupported UAC selector")


def coerce_audio_value(selector: int, value: Any) -> int:
    if isinstance(value, (bytes, bytearray)):
        return decode_audio_value(selector, bytes(value))
    if isinstance(value, bool):
        return int(value)
    return int(value)


# Legacy private names kept as aliases for callers that spell out the old
# server helper names.
_decode_audio_value = decode_audio_value
_encode_audio_value = encode_audio_value
_coerce_audio_value = coerce_audio_value


def speaker_gain(mute: Any, volume: Any) -> float:
    """Convert a UAC mute/volume pair to linear speaker gain.

    ``volume`` is signed Q8.8 dB clamped to [-100, 0] dB; mute (any truthy
    value) yields 0.0.
    """
    if mute:
        return 0.0
    db = max(-100.0, min(0.0, float(volume) / 256.0))
    return 10.0 ** (db / 20.0)


def mic_gain(mute: Any, volume: Any) -> float:
    """Convert a UAC mute/volume pair to linear microphone gain.

    ``volume`` is signed Q8.8 dB clamped to [0, 48] dB; mute (any truthy
    value) yields 0.0.
    """
    if mute:
        return 0.0
    db = max(0.0, min(48.0, float(volume) / 256.0))
    return 10.0 ** (db / 20.0)


_MISSING = object()


class UacControlState:
    """Thread-safe owner of UAC current-control values.

    Keys are ``(unit, selector, channel)`` tuples mapping to ints.  The state
    starts empty, performs no range validation and exposes no versioning or
    listener machinery.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[tuple[int, int, int], int] = {}

    @staticmethod
    def _key(
        unit: Any,
        selector: Any = None,
        channel: Any = None,
    ) -> tuple[Any, Any, Any]:
        if (
            selector is None
            and channel is None
            and isinstance(unit, tuple)
            and len(unit) == 3
        ):
            return unit
        return (unit, selector, channel)

    def get(
        self,
        unit: Any,
        selector: Any = None,
        channel: Any = None,
        default: Any = 0,
    ) -> Any:
        # Support both get(key, default) and get(unit, selector, channel).
        if (
            isinstance(unit, tuple)
            and len(unit) == 3
            and channel is None
            and selector is not None
            and default == 0
        ):
            key = unit
            actual_default = selector
        else:
            key = self._key(unit, selector, channel)
            actual_default = default
        with self._lock:
            return self._values.get(key, actual_default)

    def get_optional(
        self,
        unit: Any,
        selector: Any = None,
        channel: Any = None,
    ) -> Any:
        key = self._key(unit, selector, channel)
        with self._lock:
            return self._values.get(key)

    def set(
        self,
        unit: Any,
        selector: Any = None,
        channel: Any = None,
        value: Any = _MISSING,
    ) -> None:
        # Support both set(key, value) and set(unit, selector, channel, value).
        if isinstance(unit, tuple) and len(unit) == 3 and channel is None:
            if value is _MISSING and selector is not None:
                key = unit
                actual_value = selector
            elif selector is None and value is not _MISSING:
                key = unit
                actual_value = value
            else:
                key = (unit, selector, channel)
                actual_value = value
        else:
            key = (unit, selector, channel)
            actual_value = value
        if actual_value is _MISSING:
            raise TypeError("UacControlState.set() missing value")
        with self._lock:
            self._values[key] = actual_value

    def snapshot(self) -> dict[tuple[Any, Any, Any], Any]:
        with self._lock:
            return dict(self._values)

    def read_mute_volume(self, unit: int, channel: int = 0) -> tuple[int, int]:
        """Read mute and volume for *unit* in one lock acquisition."""
        with self._lock:
            return (
                self._values.get((unit, UAC_MUTE, channel), 0),
                self._values.get((unit, UAC_VOLUME, channel), 0),
            )

    def speaker_gain(self) -> float:
        mute, volume = self.read_mute_volume(UAC_PLAYBACK_UNIT, 0)
        return speaker_gain(mute, volume)

    def mic_gain(self) -> float:
        mute, volume = self.read_mute_volume(UAC_MIC_UNIT, 0)
        return mic_gain(mute, volume)
