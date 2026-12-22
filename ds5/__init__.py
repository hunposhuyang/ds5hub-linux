"""DualSense Linux package metadata and USB identifiers."""
import os

VID = 0x054C
PID_DUALSENSE = 0x0CE6
PID_EDGE = 0x0DF2
PIDS = (PID_DUALSENSE, PID_EDGE)

_DEFAULT_VERSION = '0.2.0'


def _read_version():
    # Source checkout: <repo>/ds5/__init__.py -> <repo>/VERSION
    # AppImage/AppDir: usr/share/dualsense-linux/ds5/__init__.py ->
    #                  usr/share/dualsense-linux/VERSION
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(root, 'VERSION'), encoding='utf-8') as f:
            version = f.read().strip()
    except OSError:
        return _DEFAULT_VERSION
    return version or _DEFAULT_VERSION


__version__ = _read_version()
