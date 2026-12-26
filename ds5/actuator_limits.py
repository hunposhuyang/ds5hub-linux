"""Shared standard-library limits for actuator profiles and compensation.

This module is the single source for the numeric bounds shared by
``ds5.actuator_profiles`` (schema/storage/selection) and
``ds5.actuator_compensation`` (48 kHz host-domain DSP).  It imports only the
standard library so offline tools and read-only status paths never pull in
NumPy or audio dependencies (ADR-0018).
"""
from __future__ import annotations

SAMPLE_RATE = 48000

# Per-channel filter/delay structure limits.
MAX_BIQUADS = 4
MAX_BIQUADS_USB = MAX_BIQUADS
MAX_BIQUADS_BT = 2
MAX_FIR_TAPS = 128
MAX_DELAY_SAMPLES = 1024
MIN_GAIN_DB = -24.0
MAX_GAIN_DB = 12.0
POLE_LIMIT = 1.0 - 1e-6

# Configurable boost/headroom bounds (ADR-0018).
HARD_MAX_BOOST_DB = 6.0
DEFAULT_CONFIG_MAX_BOOST_DB = 6.0
DEFAULT_HEADROOM_DB = 3.0
MAX_CONFIG_BOOST_DB = 12.0
MAX_CONFIG_HEADROOM_DB = 12.0

__all__ = [
    'SAMPLE_RATE',
    'MAX_BIQUADS',
    'MAX_BIQUADS_USB',
    'MAX_BIQUADS_BT',
    'MAX_FIR_TAPS',
    'MAX_DELAY_SAMPLES',
    'MIN_GAIN_DB',
    'MAX_GAIN_DB',
    'POLE_LIMIT',
    'HARD_MAX_BOOST_DB',
    'DEFAULT_CONFIG_MAX_BOOST_DB',
    'DEFAULT_HEADROOM_DB',
    'MAX_CONFIG_BOOST_DB',
    'MAX_CONFIG_HEADROOM_DB',
]
