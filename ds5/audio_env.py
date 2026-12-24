"""Shared host-environment sanitization for audio subprocesses.

Standard-library only so lightweight probes and the full audio module agree on
which loader/Python overrides are stripped before spawning system tools.
"""
from __future__ import annotations

import os

# Environment variables injected by AppImage/Python wrappers that break
# system audio tools.  Keep this tuple in sync with audio_probe/audio users;
# it is the single source of truth.
STRIPPED_ENV_KEYS = (
    'LD_LIBRARY_PATH',
    'LD_PRELOAD',
    'LD_AUDIT',
    'GCONV_PATH',
    'LOCPATH',
    'PYTHONPATH',
    'PYTHONHOME',
    'GI_TYPELIB_PATH',
    'GSETTINGS_SCHEMA_DIR',
    'GDK_PIXBUF_MODULE_FILE',
    'PYTHONSAFEPATH',
    'DS5_LIB_DIR',
)


def host_env(env=None):
    """Copy *env* (or ``os.environ``) and strip library/Python overrides."""
    result = dict(os.environ if env is None else env)
    for key in STRIPPED_ENV_KEYS:
        result.pop(key, None)
    result['LC_ALL'] = 'C'
    return result
