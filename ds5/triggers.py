"""Adaptive-trigger wire helpers.

The Linux hid-playstation driver sends adaptive-trigger effects through the
DualSense output reports. This module keeps only the off effect used when the
engine releases the device.
"""


def effect_off():
    return bytes([0x05] + [0] * 10)
