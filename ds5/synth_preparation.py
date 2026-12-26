"""Explicit preparation product for the deterministic haptic event synth.

This module owns the control-thread preparation of the NumPy/SciPy dependent
state used by :mod:`ds5.event_synth`:

* loading the SciPy ``signal`` API through an injectable ``signal_loader``
  (defaults to the real ``scipy.signal``);
* snapshotting the current transient/layer recipe tables through an injectable
  ``recipes_provider`` (defaults to the live ``ds5.event_synth`` tables);
* pre-building every SOS filter (band-pass pair and the two low-pass orders)
  and every seed-independent transient modal/window table.

The result is a :class:`PreparedSynth`: an immutable, reusable preparation
product that :class:`ds5.event_synth.HapticSynth` consumes through constructor
injection.  With a prepared synth the audio hot path only performs table
lookups and ``sosfilt`` calls; it never imports SciPy, builds filters or
builds modal/window tables.

This module is deliberately stdlib-only at import time.  NumPy and SciPy are
imported only inside :func:`prepare` (or the build helpers), so importing
``ds5.synth_preparation`` or an idle/no-event synth path never pulls SciPy in.
Preparation failures (missing SciPy, a broken injected loader/provider, a
malformed recipe table) return ``None`` without mutating any global state;
:func:`prepare` with ``strict=True`` re-raises the underlying error instead.
"""
from __future__ import annotations

import threading
from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Optional

DEFAULT_RATE = 48000
LOWPASS_HZ = 340.0
TRANSIENT_LOWPASS_ORDER = 6
LAYER_LOWPASS_ORDER = 4
BANDPASS_ORDER = 4


@dataclass(frozen=True, slots=True, eq=False)
class PreparedSynth:
    """Immutable per-rate preparation state consumed by ``HapticSynth``.

    All mappings/arrays are read-only snapshots.  The recipe tables are copied
    at preparation time, so later monkeypatching of the live module tables
    cannot leak into an already-prepared synth; call :func:`prepare` again
    (or inject a new product) to pick up changed tables.
    """

    rate: int
    signal: Any
    butter: Any
    catalog: Any
    transient_recipes: Mapping
    layer_recipes: Mapping
    transient_bases: Mapping
    bandpass_filters: Mapping
    lowpass_filters: Mapping
    _sosfilt_fn: Any
    _resolve_recipe: Any
    _transient_kind: str
    _layer_kind: str

    def sosfilt(self, sos, x, **kwargs):
        """Run the prepared ``sosfilt`` using the internal writable SOS copy.

        Public filter tables expose read-only arrays; SciPy's C implementation
        requires a writable SOS buffer, so the prepared product keeps a private
        writable twin and swaps it in by identity with no per-call copy.
        """
        return self._sosfilt_fn(sos, x, **kwargs)

    # -- recipe resolution (no imports, no builds) ------------------------
    def resolve_transient(self, event, variant):
        return self._resolve_recipe(
            self._transient_kind, event, variant, self.catalog,
            self.transient_recipes, 'transient')

    def resolve_layer(self, event, variant):
        return self._resolve_recipe(
            self._layer_kind, event, variant, self.catalog,
            self.layer_recipes, 'layer')

    # -- prepared table lookups (no imports, no builds) -------------------
    def transient_base(self, recipe):
        try:
            return self.transient_bases[recipe]
        except KeyError:
            raise KeyError(
                f'no prepared transient base for recipe {recipe!r}') from None

    def bandpass_sos(self, lo, hi, order=BANDPASS_ORDER):
        key = (float(lo), float(hi), int(order))
        try:
            return self.bandpass_filters[key]
        except KeyError:
            raise KeyError(
                f'no prepared band-pass filter for {key!r}') from None

    def lowpass_sos(self, hz=LOWPASS_HZ, order=LAYER_LOWPASS_ORDER):
        key = (float(hz), int(order))
        try:
            return self.lowpass_filters[key]
        except KeyError:
            raise KeyError(
                f'no prepared low-pass filter for {key!r}') from None

    def recipes(self, kind: Optional[str] = None):
        """Return the prepared recipe mapping (or one kind's mapping)."""
        if kind is None:
            return {
                'transient': self.transient_recipes,
                'layer': self.layer_recipes,
            }
        if kind == self._transient_kind:
            return self.transient_recipes
        if kind == self._layer_kind:
            return self.layer_recipes
        raise ValueError(f'unknown recipe kind {kind!r}')


# ---------------------------------------------------------------------------
# Dependency resolution / builders


def _event_synth_module():
    from . import event_synth
    return event_synth


def _coerce_rate(rate) -> Optional[int]:
    if isinstance(rate, bool):
        return None
    try:
        value = int(rate)
    except (TypeError, ValueError, OverflowError):
        return None
    if value <= 0:
        return None
    return value


def _unpack_recipes(result, default_catalog):
    catalog = default_catalog
    if isinstance(result, tuple):
        if len(result) == 2:
            transient, layer = result
        elif len(result) == 3:
            transient, layer, catalog = result
        else:
            raise ValueError('recipes_provider must return (transient, layer)')
    elif isinstance(result, Mapping) and 'transient' in result and 'layer' in result:
        transient = result['transient']
        layer = result['layer']
        catalog = result.get('catalog', catalog)
    elif (hasattr(result, 'transient_recipes')
          and hasattr(result, 'layer_recipes')):
        transient = result.transient_recipes
        layer = result.layer_recipes
        catalog = getattr(result, 'catalog', catalog)
    else:
        raise TypeError(
            'recipes_provider must return (transient, layer) or an object '
            'defining transient_recipes/layer_recipes')
    if not isinstance(transient, Mapping) or not isinstance(layer, Mapping):
        raise TypeError('recipe tables must be mappings')
    return transient, layer, catalog


def _resolve_dependencies(recipes_provider, es):
    if recipes_provider is None:
        return (es._TRANSIENT_RECIPES, es._LAYER_RECIPES,
                es.DEFAULT_CATALOG)
    result = (recipes_provider()
              if callable(recipes_provider) else recipes_provider)
    return _unpack_recipes(result, es.DEFAULT_CATALOG)


def _freeze_array(value):
    setflags = getattr(value, 'setflags', None)
    if callable(setflags):
        try:
            setflags(write=False)
        except Exception:
            pass
    return value


def _split_filter_array(value):
    """Return ``(public_readonly_view, writable_internal_copy)``."""
    if hasattr(value, 'copy') and hasattr(value, 'setflags'):
        public = value.copy()
        _freeze_array(public)
        return public, value
    return _freeze_array(value), value


def build_bandpass_sos(butter, rate, lo, hi, order=BANDPASS_ORDER):
    """Build one band-pass SOS exactly like the legacy cached helper."""
    nyq = float(rate) / 2.0
    lo = max(10.0, min(float(lo), nyq * 0.80))
    hi = max(lo + 10.0, min(float(hi), nyq * 0.92))
    return butter(int(order), [lo, hi], btype='bandpass', fs=float(rate),
                  output='sos')


def build_lowpass_sos(butter, rate, hz=LOWPASS_HZ,
                      order=LAYER_LOWPASS_ORDER):
    """Build one low-pass SOS exactly like the legacy cached helper."""
    nyq = float(rate) / 2.0
    hz = max(20.0, min(float(hz), nyq * 0.90))
    return butter(int(order), hz, btype='low', fs=float(rate), output='sos')


def build_transient_base(recipe, rate, *, tail_s=None, smooth_attack=None):
    """Build the seed-independent modal waveform and edge window for *recipe*.

    This is the exact legacy ``_transient_base`` computation, moved out of the
    render hot path into the preparation stage.  Returned arrays are read-only.
    """
    import numpy as np

    if tail_s is None or smooth_attack is None:
        es = _event_synth_module()
        if tail_s is None:
            tail_s = es._TAIL_S
        if smooth_attack is None:
            smooth_attack = es._smooth_attack
    rate = int(rate)
    n = max(1, int(round(float(recipe.dur) * rate)))
    t = np.arange(n, dtype=np.float64) / float(rate)
    modal = np.zeros(n, dtype=np.float64)
    for freq, amp, tau in recipe.modes:
        f = min(max(float(freq), 20.0), rate * 0.45)
        tau = max(float(tau), 1e-4)
        modal += float(amp) * np.exp(-t / tau) * np.sin(2.0 * np.pi * f * t)
    attack = smooth_attack(t, float(recipe.attack))
    dur = max(float(recipe.dur), 1.0 / rate)
    tail = min(tail_s, dur * 0.25)
    if tail > 0.0:
        tail_env = smooth_attack(np.maximum(0.0, dur - t), tail)
    else:
        tail_env = np.ones(n, dtype=np.float64)
    win = attack * tail_env
    wsum = float(np.sum(win))
    if wsum <= 1e-12:
        win = np.ones(n, dtype=np.float64)
        wsum = float(n)
    t.setflags(write=False)
    modal.setflags(write=False)
    win.setflags(write=False)
    return t, modal, win, wsum


def _make_prepared_sosfilt(sosfilt_fn, writable_filters):
    """Bind ``sosfilt_fn`` with the private writable twin lookup table."""
    def prepared_sosfilt(sos, x, **kwargs):
        writable = writable_filters.get(id(sos))
        if writable is not None:
            sos = writable
        else:
            flags = getattr(sos, 'flags', None)
            if flags is not None and not getattr(flags, 'writeable', True):
                sos = sos.copy()
        return sosfilt_fn(sos, x, **kwargs)
    return prepared_sosfilt


def _build_prepared(rate, es, transient_snapshot, layer_snapshot, catalog,
                    signal_loader):
    import numpy as np

    if signal_loader is None:
        from scipy import signal
    elif callable(signal_loader):
        signal = signal_loader()
    else:
        signal = signal_loader
    butter = getattr(signal, 'butter', None)
    sosfilt = getattr(signal, 'sosfilt', None)
    if not callable(butter) or not callable(sosfilt):
        raise TypeError('signal provider must define callable butter/sosfilt')

    lowpass_hz = float(es._LOWPASS_HZ)
    transient_lp_order = int(es._TRANSIENT_LOWPASS_ORDER)
    layer_lp_order = int(es._LAYER_LOWPASS_ORDER)

    lowpass_filters = {}
    writable_filters = {}

    def _register_filter(table, key, sos_value):
        if key in table:
            return
        public, writable = _split_filter_array(sos_value)
        table[key] = public
        writable_filters[id(public)] = writable

    for order in (transient_lp_order, layer_lp_order):
        key = (lowpass_hz, order)
        if key not in lowpass_filters:
            _register_filter(lowpass_filters, key,
                             build_lowpass_sos(butter, rate, lowpass_hz, order))

    # Warm the SciPy signal path once during preparation (legacy prewarm did
    # the same probe); this is outside the audio hot path.
    probe_key = (lowpass_hz, transient_lp_order)
    probe = writable_filters[id(lowpass_filters[probe_key])]
    sosfilt(probe, np.zeros(2, dtype=np.float64))

    bandpass_filters = {}
    for recipe in transient_snapshot.values():
        key = (float(recipe.noise_lo), float(recipe.noise_hi),
               BANDPASS_ORDER)
        if key not in bandpass_filters:
            _register_filter(
                bandpass_filters, key,
                build_bandpass_sos(butter, rate, key[0], key[1], key[2]))
    for recipe in layer_snapshot.values():
        key = (float(recipe.lo), float(recipe.hi), BANDPASS_ORDER)
        if key not in bandpass_filters:
            _register_filter(
                bandpass_filters, key,
                build_bandpass_sos(butter, rate, key[0], key[1], key[2]))

    tail_s = float(es._TAIL_S)
    smooth_attack = es._smooth_attack
    transient_bases = {}
    for recipe in transient_snapshot.values():
        try:
            if recipe in transient_bases:
                continue
        except TypeError as exc:
            raise TypeError('transient recipes must be hashable') from exc
        transient_bases[recipe] = build_transient_base(
            recipe, rate, tail_s=tail_s, smooth_attack=smooth_attack)

    return PreparedSynth(
        rate=rate,
        signal=signal,
        butter=butter,
        catalog=catalog,
        transient_recipes=MappingProxyType(dict(transient_snapshot)),
        layer_recipes=MappingProxyType(dict(layer_snapshot)),
        transient_bases=MappingProxyType(dict(transient_bases)),
        bandpass_filters=MappingProxyType(dict(bandpass_filters)),
        lowpass_filters=MappingProxyType(dict(lowpass_filters)),
        _sosfilt_fn=_make_prepared_sosfilt(sosfilt, writable_filters),
        _resolve_recipe=es._resolve_recipe,
        _transient_kind=es.TRANSIENT_KIND,
        _layer_kind=es.LAYER_KIND,
    )


_CACHE_LOCK = threading.Lock()
_PREPARED_PRODUCTS = {}


def _table_fingerprint(mapping):
    try:
        items = frozenset(mapping.items())
        hash(items)
    except TypeError:
        return None
    return items


def _cache_key(rate, transient, layer, catalog, signal_loader):
    transient_fp = _table_fingerprint(transient)
    layer_fp = _table_fingerprint(layer)
    if transient_fp is None or layer_fp is None:
        return None
    loader_key = ('default',) if signal_loader is None else (
        'custom', id(signal_loader))
    return (rate, transient_fp, layer_fp, id(catalog), loader_key)


def prepare(rate=DEFAULT_RATE, recipes_provider=None, signal_loader=None,
            strict=False):
    """Build/reuse the immutable preparation product for *rate*.

    * recipes_provider: zero-argument callable returning
      ``(transient_recipes, layer_recipes)`` (optionally a third catalog
      item), or that tuple/mapping/object directly; defaults to the live
      ``ds5.event_synth`` recipe tables, read on every call.
    * signal_loader: zero-argument callable returning a ``scipy.signal``-like
      object with ``butter``/``sosfilt``, or that object directly; defaults
      to importing ``scipy.signal`` lazily.
    * strict: when false (default), invalid rates and dependency/build
      failures return ``None`` without mutating global state.  When true the
      failure (``ValueError`` for an invalid rate, otherwise the original
      exception) is raised.

    Repeated calls with the same rate, recipe contents and loader are
    idempotent: they return the same :class:`PreparedSynth` instance without
    re-importing SciPy or rebuilding filter/base tables.  Changing the recipe
    tables (including in-place monkeypatching) changes the cache key and
    builds a fresh product.
    """
    if not isinstance(strict, bool):
        strict = bool(strict)
    r = _coerce_rate(rate)
    if r is None:
        if strict:
            raise ValueError('rate must be a positive integer')
        return None
    if (signal_loader is not None and not callable(signal_loader)
            and not (hasattr(signal_loader, 'butter')
                     and hasattr(signal_loader, 'sosfilt'))):
        if strict:
            raise TypeError(
                'signal_loader must be callable or a signal provider')
        return None
    try:
        es = _event_synth_module()
        transient, layer, catalog = _resolve_dependencies(
            recipes_provider, es)
        transient_snapshot = dict(transient)
        layer_snapshot = dict(layer)
        key = _cache_key(r, transient_snapshot, layer_snapshot, catalog,
                         signal_loader)
        with _CACHE_LOCK:
            if key is not None:
                entry = _PREPARED_PRODUCTS.get(key)
                if entry is not None:
                    return entry[0]
            prepared = _build_prepared(
                r, es, transient_snapshot, layer_snapshot, catalog,
                signal_loader)
            if key is not None:
                # Keep the loader alive alongside the product so its id in
                # the cache key cannot be reused by a later object.
                _PREPARED_PRODUCTS[key] = (prepared, signal_loader)
            return prepared
    except Exception:
        if strict:
            raise
        return None


def clear_prepared_cache():
    """Drop cached prepared products (intended for tests/tooling)."""
    with _CACHE_LOCK:
        _PREPARED_PRODUCTS.clear()


__all__ = [
    'PreparedSynth',
    'prepare',
    'clear_prepared_cache',
    'build_bandpass_sos',
    'build_lowpass_sos',
    'build_transient_base',
    'DEFAULT_RATE',
    'LOWPASS_HZ',
    'TRANSIENT_LOWPASS_ORDER',
    'LAYER_LOWPASS_ORDER',
    'BANDPASS_ORDER',
]
