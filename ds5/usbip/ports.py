"""Backend hook ports, the device backend and lazy UAC state ownership.

The port mixins are plain mixins (not separate objects and never cached bound
methods): a backend subclass may override any hook, an instance may patch a
method, and the server calls the declared methods directly.  ``UacPort`` also
provides the UAC orchestration methods used by the server; those are not part
of the eleven hook surface and are never forwarded by the duck adapter.
"""

from __future__ import annotations

import threading
from typing import Any

from .uac import UacControlState, coerce_audio_value

# Module-level lock used for the lazy UAC state initialization.  Subclasses
# that forget to call super().__init__() still get exactly one isolated state.
_INIT_LOCK = threading.Lock()


class BackendHookError(Exception):
    """Wrap an exception raised by a backend hook with the hook name."""

    def __init__(self, hook: str, cause: BaseException) -> None:
        super().__init__(str(cause))
        self.hook = hook
        self.cause = cause

    def __str__(self) -> str:
        return str(self.cause)


class HidPort:
    """HID interrupt and feature-report hooks."""

    def on_hid_out(self, report: bytes) -> None:
        """Host sent an output report (0x02) on interrupt EP 0x03."""
        return None

    def take_hid_in(self, maxlen: int) -> bytes | None:
        """Return the next input report (0x01) for interrupt EP 0x84."""
        return None

    def get_feature_report(self, report_id: int, length: int) -> bytes | None:
        """HID feature GET_REPORT; return None to stall."""
        return None

    def set_feature_report(self, report_id: int, data: bytes) -> bool:
        """HID feature SET_REPORT; return True to ACK, False to stall."""
        return False


class UacPort:
    """UAC1 audio-control hooks, orchestration and state access."""

    def _get_uac_state(self) -> UacControlState:
        state = self.__dict__.get("_uac_state")
        if state is None:
            with _INIT_LOCK:
                state = self.__dict__.get("_uac_state")
                if state is None:
                    state = UacControlState()
                    self.__dict__["_uac_state"] = state
        return state

    @property
    def uac_state(self) -> UacControlState:
        return self._get_uac_state()

    def __getattr__(self, name: str) -> Any:
        # Allow direct access to the private lazy attribute on backends that
        # did not call DeviceBackend.__init__() (e.g. test subclasses).
        if name == "_uac_state":
            return self._get_uac_state()
        raise AttributeError(name)

    def on_alt_setting(self, interface: int, alternate: int) -> None:
        """Host selected an alternate setting for interface 0..3."""
        return None

    def on_audio_control(
        self, unit: int, selector: int, channel: int, value: int
    ) -> Any:
        """UAC1 SET_CUR/GET_CUR on feature unit 2 or 5."""
        return None

    def get_audio_control(self, unit: int, selector: int, channel: int) -> Any:
        """Optional GET_CUR override; return None to use the stored value."""
        return None

    def uac_set_cur(
        self, unit: int, selector: int, channel: int, value: int
    ) -> None:
        """Run the on_audio_control hook then commit *value* to the state."""
        try:
            self.on_audio_control(unit, selector, channel, value)
        except Exception as exc:
            raise BackendHookError("on_audio_control", exc) from exc
        self.uac_state.set((unit, selector, channel), value)
        return None

    def uac_get_cur(self, unit: int, selector: int, channel: int) -> int:
        """Resolve a UAC1 GET_CUR value through hooks and stored state."""
        state = self.uac_state
        key = (unit, selector, channel)
        base = state.get_optional(key)
        if base is None:
            base = 0
        value = base
        try:
            got = self.get_audio_control(unit, selector, channel)
        except Exception as exc:
            raise BackendHookError("get_audio_control", exc) from exc
        if got is not None:
            try:
                value = coerce_audio_value(selector, got)
            except (TypeError, ValueError):
                pass
        try:
            ret = self.on_audio_control(unit, selector, channel, value)
        except Exception as exc:
            raise BackendHookError("on_audio_control", exc) from exc
        if ret is not None:
            try:
                coerced = coerce_audio_value(selector, ret)
            except (TypeError, ValueError):
                pass
            else:
                value = coerced
                state.set(key, value)
        return value


class IsoPort:
    """Isochronous audio endpoint hooks."""

    def on_iso_out(self, frames: bytes) -> None:
        """Host sent 4ch S16LE 48 kHz audio on ISO OUT EP 0x01."""
        return None

    def submit_iso_out(self, frames: bytes) -> None:
        """Queue or run an ISO OUT frame for EP 0x01."""
        self.on_iso_out(frames)

    def fill_iso_in(self, max_bytes: int) -> bytes:
        """Return 2ch S16LE 48 kHz microphone audio for ISO IN EP 0x82."""
        return bytes(max(0, max_bytes))

    def fill_iso_in_packets(self, sizes: list[int]) -> Any:
        """Optional per-packet ISO IN fill; return None to use fill_iso_in."""
        return None


class DeviceBackend(HidPort, UacPort, IsoPort):
    """Callback interface for the emulated DualSense."""

    def __init__(self) -> None:
        # Eager initialization for normal backends; UacPort also supports
        # subclasses that never call super().__init__().
        self.__dict__["_uac_state"] = UacControlState()


class _DuckBackendAdapter(DeviceBackend):
    """Adapt a duck-typed backend object to the DeviceBackend hook surface.

    Each hook resolves the wrapped object's attribute at call time.  A
    missing attribute or an explicit ``None`` uses the DeviceBackend default
    implementation; a non-None non-callable attribute is invoked anyway so the
    resulting TypeError is caught by the server hook boundary.

    ``submit_iso_out`` with no wrapped override falls back to the default
    implementation, which calls ``self.on_iso_out`` inline (and therefore
    forwards to the wrapped object's ``on_iso_out`` if present).  This is the
    one intentional convergence for duck objects that implement only
    ``on_iso_out``.

    ``uac_set_cur``/``uac_get_cur`` are *not* forwarded; the adapter inherits
    them and uses its own UacControlState while forwarding the audio-control
    hooks.
    """

    def __init__(self, target: Any) -> None:
        super().__init__()
        self._target = target

    # -- HidPort ----------------------------------------------------------
    def on_hid_out(self, report: bytes) -> None:
        fn = getattr(self._target, "on_hid_out", None)
        if fn is None:
            return super().on_hid_out(report)
        return fn(report)

    def take_hid_in(self, maxlen: int) -> bytes | None:
        fn = getattr(self._target, "take_hid_in", None)
        if fn is None:
            return super().take_hid_in(maxlen)
        return fn(maxlen)

    def get_feature_report(self, report_id: int, length: int) -> bytes | None:
        fn = getattr(self._target, "get_feature_report", None)
        if fn is None:
            return super().get_feature_report(report_id, length)
        return fn(report_id, length)

    def set_feature_report(self, report_id: int, data: bytes) -> bool:
        fn = getattr(self._target, "set_feature_report", None)
        if fn is None:
            return super().set_feature_report(report_id, data)
        return fn(report_id, data)

    # -- UacPort ----------------------------------------------------------
    def on_alt_setting(self, interface: int, alternate: int) -> None:
        fn = getattr(self._target, "on_alt_setting", None)
        if fn is None:
            return super().on_alt_setting(interface, alternate)
        return fn(interface, alternate)

    def on_audio_control(
        self, unit: int, selector: int, channel: int, value: int
    ) -> Any:
        fn = getattr(self._target, "on_audio_control", None)
        if fn is None:
            return super().on_audio_control(unit, selector, channel, value)
        return fn(unit, selector, channel, value)

    def get_audio_control(self, unit: int, selector: int, channel: int) -> Any:
        fn = getattr(self._target, "get_audio_control", None)
        if fn is None:
            return super().get_audio_control(unit, selector, channel)
        return fn(unit, selector, channel)

    # -- IsoPort ----------------------------------------------------------
    def on_iso_out(self, frames: bytes) -> None:
        fn = getattr(self._target, "on_iso_out", None)
        if fn is None:
            return super().on_iso_out(frames)
        return fn(frames)

    def submit_iso_out(self, frames: bytes) -> None:
        fn = getattr(self._target, "submit_iso_out", None)
        if fn is None:
            return super().submit_iso_out(frames)
        return fn(frames)

    def fill_iso_in(self, max_bytes: int) -> bytes:
        fn = getattr(self._target, "fill_iso_in", None)
        if fn is None:
            return super().fill_iso_in(max_bytes)
        return fn(max_bytes)

    def fill_iso_in_packets(self, sizes: list[int]) -> Any:
        fn = getattr(self._target, "fill_iso_in_packets", None)
        if fn is None:
            return super().fill_iso_in_packets(sizes)
        return fn(sizes)
