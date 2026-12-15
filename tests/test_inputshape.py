"""Tests for ds5.inputshape.

Pure tests cover deadzone math, input_event packing and /proc discovery
parsing.  The hardware test only creates and destroys the uinput device; it
never starts InputShaper (so it never grabs the user's real controller).
"""

import os
import struct
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ds5 import inputshape as ins  # noqa: E402


FAKE_PROC = """\
I: Bus=0003 Vendor=054c Product=0ce6 Version=0111
N: Name="Sony Interactive Entertainment DualSense Wireless Controller"
P: Phys=
S: Sysfs=/devices/virtual/input/input55
U: Uniq=d4:2f:4b:5c:48:3f
H: Handlers=event16 js0
B: PROP=0
B: EV=1b

I: Bus=0003 Vendor=054c Product=0ce6 Version=0111
N: Name="Sony Interactive Entertainment DualSense Wireless Controller Motion Sensors"
H: Handlers=event17 js1
B: PROP=40

I: Bus=0003 Vendor=054c Product=0ce6 Version=0111
N: Name="Sony Interactive Entertainment DualSense Wireless Controller Touchpad"
H: Handlers=event18 mouse2
B: PROP=5

I: Bus=0003 Vendor=054c Product=0ce6 Version=0111
N: Name="Sony Interactive Entertainment DualSense Wireless Controller Headset Jack"
H: Handlers=event19 Headphone Jack Headset Mic Jack
B: PROP=0

I: Bus=0003 Vendor=054c Product=0ce6 Version=0111
N: Name="DualSense Virtual Controller"
H: Handlers=event30
B: PROP=0

I: Bus=0011 Vendor=0001 Product=0001 Version=ab41
N: Name="AT Translated Set 2 keyboard"
H: Handlers=sysrq kbd event0 leds
B: PROP=0
"""


class TestDeadzoneMath(unittest.TestCase):
    MIN = -32768
    MAX = 32767
    CENTER = 0

    def apply(self, value, dz=0.08):
        return ins.apply_to_value(value, self.CENTER, self.MIN, self.MAX, dz)

    def test_center_maps_to_zero(self):
        self.assertEqual(self.apply(0), 0)
        self.assertEqual(self.apply(0, 0.0), 0)

    def test_inside_deadzone_maps_to_zero(self):
        # 2000 / 32767 ~= 0.061, inside the default 0.08 deadzone.
        for value in (-2000, -1500, -500, 0, 500, 1500, 2000):
            self.assertEqual(self.apply(value), 0, value)

    def test_edges_map_to_full_scale(self):
        self.assertEqual(self.apply(self.MAX), self.MAX)
        self.assertEqual(self.apply(self.MIN), self.MIN)
        for dz in (0.0, 0.08, 0.16):
            self.assertEqual(self.apply(self.MAX, dz), self.MAX)
            self.assertEqual(self.apply(self.MIN, dz), self.MIN)

    def test_just_outside_deadzone_is_small_positive(self):
        # Just past 0.08 * 32767 (~2621); output must be positive but tiny.
        out = self.apply(2625)
        self.assertGreater(out, 0)
        self.assertLess(out, 20)
        self.assertLess(self.apply(-2625), 0)
        self.assertGreater(self.apply(-2625), -20)

    def test_monotonic(self):
        prev = -10**9
        for value in range(self.MIN, self.MAX + 1, 257):
            out = self.apply(value)
            self.assertGreaterEqual(out, prev, value)
            prev = out
        self.assertEqual(prev, self.MAX)

    def test_zero_deadzone_is_identity(self):
        for value in (self.MIN, -12345, -1, 0, 1, 12345, self.MAX):
            self.assertEqual(self.apply(value, 0.0), value)

    def test_deadzone_fraction_from_percent(self):
        self.assertAlmostEqual(ins.deadzone_fraction_from_percent(100), 0.08)
        self.assertAlmostEqual(ins.deadzone_fraction_from_percent(0), 0.0)
        self.assertAlmostEqual(ins.deadzone_fraction_from_percent(200), 0.16)
        self.assertAlmostEqual(ins.deadzone_fraction_from_percent(-50), 0.0)
        self.assertAlmostEqual(ins.deadzone_fraction_from_percent(999), 0.16)
        self.assertAlmostEqual(ins.deadzone_fraction_from_percent("bad"), 0.0)

    def test_generic_center(self):
        self.assertEqual(ins.apply_to_value(100, 100, 0, 200, 0.1), 100)
        self.assertEqual(ins.apply_to_value(0, 100, 0, 200, 0.1), 0)
        self.assertEqual(ins.apply_to_value(200, 100, 0, 200, 0.1), 200)

    def test_zero_to_255_axis_center_and_edges(self):
        # Actual hid-playstation evdev range observed in the wild.
        self.assertEqual(ins.apply_to_value(128, 128, 0, 255, 0.08), 128)
        self.assertEqual(ins.apply_to_value(129, 128, 0, 255, 0.08), 128)
        self.assertEqual(ins.apply_to_value(0, 128, 0, 255, 0.08), 0)
        self.assertEqual(ins.apply_to_value(255, 128, 0, 255, 0.08), 255)

    def test_radial_deadzone(self):
        zero = ins.apply_radial_deadzone(
            0, 0, 0, self.MIN, self.MAX, 0, self.MIN, self.MAX, 0.08
        )
        self.assertEqual(zero, (0, 0))

        inside = ins.apply_radial_deadzone(
            1500, 1500, 0, self.MIN, self.MAX, 0, self.MIN, self.MAX, 0.08
        )
        self.assertEqual(inside, (0, 0))

        edge_x = ins.apply_radial_deadzone(
            self.MAX, 0, 0, self.MIN, self.MAX, 0, self.MIN, self.MAX, 0.08
        )
        self.assertEqual(edge_x, (self.MAX, 0))

        diagonal = ins.apply_radial_deadzone(
            16384, 16384, 0, self.MIN, self.MAX, 0, self.MIN, self.MAX, 0.08
        )
        self.assertGreater(diagonal[0], 0)
        self.assertGreater(diagonal[1], 0)
        self.assertAlmostEqual(diagonal[0], diagonal[1], delta=2)


class TestInputEventPacking(unittest.TestCase):
    def test_struct_size_matches_ctypes_and_kernel_layout(self):
        expected = 2 * struct.calcsize("@l") + 2 + 2 + 4
        self.assertEqual(ins.INPUT_EVENT_SIZE, expected)
        self.assertEqual(ins.INPUT_EVENT_SIZE, ins.ctypes.sizeof(ins.InputEvent))

    def test_pack_roundtrip(self):
        data = ins.pack_input_event(12, 34, ins.EV_ABS, ins.ABS_X, -32768)
        self.assertEqual(len(data), ins.INPUT_EVENT_SIZE)
        sec, usec, etype, code, value = ins.INPUT_EVENT_STRUCT.unpack(data)
        self.assertEqual((sec, usec, etype, code, value),
                         (12, 34, ins.EV_ABS, ins.ABS_X, -32768))

    def test_pack_ctypes_layout(self):
        data = ins.pack_input_event(5, 6, ins.EV_KEY, 0x130, 1)
        ev = ins.InputEvent.from_buffer_copy(data)
        self.assertEqual(ev.time.tv_sec, 5)
        self.assertEqual(ev.time.tv_usec, 6)
        self.assertEqual(ev.type, ins.EV_KEY)
        self.assertEqual(ev.code, 0x130)
        self.assertEqual(ev.value, 1)

    def test_pack_negative_and_positive_ranges(self):
        for value in (-32768, -1, 0, 1, 32767):
            data = ins.pack_input_event(0, 0, ins.EV_ABS, ins.ABS_Y, value)
            self.assertEqual(
                ins.INPUT_EVENT_STRUCT.unpack(data)[-1], value
            )


class TestDeviceDiscovery(unittest.TestCase):
    def test_parse_fake_proc(self):
        devs = ins.parse_input_devices(FAKE_PROC)
        self.assertEqual(devs, {
            "pad": "/dev/input/event16",
            "motion": "/dev/input/event17",
            "touchpad": "/dev/input/event18",
            "jack": "/dev/input/event19",
        })

    def test_virtual_device_is_not_a_physical_pad(self):
        text = (
            'N: Name="DualSense Virtual Controller"\n'
            'H: Handlers=event30\n\n'
        )
        self.assertEqual(ins.parse_input_devices(text), {
            "pad": None, "motion": None, "touchpad": None, "jack": None,
        })

    def test_missing_nodes_are_none(self):
        text = (
            'N: Name="Sony Interactive Entertainment DualSense Wireless Controller"\n'
            'H: Handlers=js0\n\n'
        )
        devs = ins.parse_input_devices(text)
        self.assertIsNone(devs["pad"])
        self.assertIsNone(devs["motion"])
        self.assertIsNone(devs["touchpad"])
        self.assertIsNone(devs["jack"])

    def test_unreadable_proc_returns_none_fields(self):
        devs = ins.find_dualsense_evdevs("/nonexistent/proc/bus/input/devices")
        self.assertEqual(devs, {
            "pad": None, "motion": None, "touchpad": None, "jack": None,
        })


def _hardware_ready():
    devs = ins.find_dualsense_evdevs()
    pad = devs.get("pad")
    return bool(
        pad
        and os.access(pad, os.R_OK)
        and os.access("/dev/uinput", os.W_OK)
    )


_HARDWARE_READY = _hardware_ready()
_HARDWARE_REASON = (
    "no readable DualSense evdev pad or writable /dev/uinput present"
)


@unittest.skipUnless(_HARDWARE_READY, _HARDWARE_REASON)
class TestUinputHardware(unittest.TestCase):
    def test_uinput_device_created_shows_up_and_is_destroyed(self):
        shaper = ins.InputShaper()
        try:
            found = False
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                with open("/proc/bus/input/devices", encoding="utf-8",
                          errors="replace") as handle:
                    if "DualSense Virtual" in handle.read():
                        found = True
                        break
                time.sleep(0.02)
            self.assertTrue(found, "virtual dualsense absent from /proc")
        finally:
            shaper.stop()

        gone = False
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            with open("/proc/bus/input/devices", encoding="utf-8",
                      errors="replace") as handle:
                if "DualSense Virtual" not in handle.read():
                    gone = True
                    break
            time.sleep(0.02)
        self.assertTrue(gone, "virtual dualsense still present after stop()")


if __name__ == "__main__":
    unittest.main()
