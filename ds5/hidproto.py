"""DualSense wire-format builders and parsers (USB, Bluetooth, BT audio stream)."""
from __future__ import annotations

import zlib

# Report IDs and fixed wire sizes.
USB_INPUT_ID = 0x01
USB_OUTPUT_ID = 0x02
BT_INPUT_ID = 0x31
BT_OUTPUT_ID = 0x31
BT_STREAM_ID = 0x36
BT_AUDIO_CONTROL_ID = 0x32
BT_HAPTICS_ONLY_ID = BT_AUDIO_CONTROL_ID

USB_INPUT = USB_INPUT_ID
USB_OUTPUT = USB_OUTPUT_ID
BT_INPUT = BT_INPUT_ID
BT_OUTPUT = BT_OUTPUT_ID
BT_STREAM = BT_STREAM_ID
BT_HAPTICS_ONLY = BT_HAPTICS_ONLY_ID

USB_INPUT_SIZE = 64
USB_OUTPUT_SIZE = 63
BT_INPUT_SIZE = 78
BT_OUTPUT_SIZE = 78
BT_STREAM_SIZE = 398
BT_HAPTICS_ONLY_SIZE = 142
COMMON_SIZE = 47

# CRC32 seeds (kernel hid-playstation and BT feature select).
CRC_SEED_INPUT = 0xA1
CRC_SEED_OUTPUT = 0xA2
CRC_SEED_FEATURE = 0xA3
CRC_SEED_BT_FEATURE_SELECT = 0x53

# Output report valid flags.
VALID_FLAG0_COMPATIBLE_VIBRATION = 0x01
VALID_FLAG0_HAPTICS_SELECT = 0x02
VALID_FLAG0_RIGHT_TRIGGER = 0x04
VALID_FLAG0_LEFT_TRIGGER = 0x08
VALID_FLAG0_HEADPHONE_VOLUME = 0x10
VALID_FLAG0_HEADSET_VOLUME = VALID_FLAG0_HEADPHONE_VOLUME
VALID_FLAG0_SPEAKER_VOLUME = 0x20
VALID_FLAG0_MIC_VOLUME = 0x40
VALID_FLAG0_AUDIO_CONTROL = 0x80

VALID_FLAG1_MIC_MUTE_LED = 0x01
VALID_FLAG1_POWER_SAVE_CONTROL = 0x02
VALID_FLAG1_LIGHTBAR_CONTROL = 0x04
VALID_FLAG1_RELEASE_LEDS = 0x08
VALID_FLAG1_PLAYER_LEDS = 0x10
VALID_FLAG1_AUDIO_CONTROL2 = 0x80

VALID_FLAG2_LIGHTBAR_SETUP = 0x02
VALID_FLAG2_COMPATIBLE_VIBRATION2 = 0x04

# Offsets inside the 47-byte common output block.
COMMON_OFFSETS = {
    'valid_flag0': 0,
    'valid_flag1': 1,
    'motor_right': 2,
    'motor_left': 3,
    'headphone_volume': 4,
    'speaker_volume': 5,
    'mic_volume': 6,
    'audio_control': 7,
    'mute_button_led': 8,
    'power_save_control': 9,
    'audio_control2': 37,
    'valid_flag2': 38,
    'lightbar_setup': 41,
    'led_brightness': 42,
    'player_leds': 43,
    'lightbar_red': 44,
    'lightbar_green': 45,
    'lightbar_blue': 46,
}

RIGHT_EFFECT_OFFSET = 10
LEFT_EFFECT_OFFSET = 21
EFFECT_SIZE = 11


def crc32_for(seed: int, data: bytes | bytearray | memoryview) -> bytes:
    """Return CRC32(seed byte + report without its last 4 bytes) as little-endian bytes."""
    raw = bytes(data)
    if len(raw) < 4:
        raise ValueError('report must include a 4-byte CRC tail')
    crc = zlib.crc32(bytes((seed & 0xFF,)) + raw[:-4]) & 0xFFFFFFFF
    return crc.to_bytes(4, 'little')


def _u8(value: int) -> int:
    value = int(value)
    if not 0 <= value <= 0xFF:
        raise ValueError(f'byte value out of range: {value}')
    return value


def _effect_bytes(effect: bytes | bytearray | memoryview) -> bytes:
    raw = bytes(effect)
    if len(raw) != EFFECT_SIZE:
        raise ValueError(f'trigger effect must be {EFFECT_SIZE} bytes, got {len(raw)}')
    return raw


def _build_common(**fields) -> bytearray:
    unknown = set(fields) - set(COMMON_OFFSETS) - {'right_effect', 'left_effect'}
    if unknown:
        raise TypeError(f'unknown output field(s): {", ".join(sorted(unknown))}')

    common = bytearray(COMMON_SIZE)
    for name, value in fields.items():
        if name in ('right_effect', 'left_effect'):
            continue
        if value is None:
            continue
        common[COMMON_OFFSETS[name]] = _u8(value)

    right = fields.get('right_effect')
    if right is not None:
        common[RIGHT_EFFECT_OFFSET:RIGHT_EFFECT_OFFSET + EFFECT_SIZE] = _effect_bytes(right)
        common[COMMON_OFFSETS['valid_flag0']] |= VALID_FLAG0_RIGHT_TRIGGER

    left = fields.get('left_effect')
    if left is not None:
        common[LEFT_EFFECT_OFFSET:LEFT_EFFECT_OFFSET + EFFECT_SIZE] = _effect_bytes(left)
        common[COMMON_OFFSETS['valid_flag0']] |= VALID_FLAG0_LEFT_TRIGGER

    return common


def usb_output(**fields) -> bytearray:
    """Build a 63-byte USB output report 0x02 from common fields and trigger effects."""
    out = bytearray(USB_OUTPUT_SIZE)
    out[0] = USB_OUTPUT_ID
    out[1:1 + COMMON_SIZE] = _build_common(**fields)
    return out


def bt_output(seq: int, **fields) -> bytearray:
    """Build a signed 78-byte Bluetooth output report 0x31."""
    common = _build_common(**fields)
    out = bytearray(BT_OUTPUT_SIZE)
    out[0] = BT_OUTPUT_ID
    out[1] = (int(seq) & 0x0F) << 4
    out[2] = 0x10
    out[3:3 + COMMON_SIZE] = common
    out[74:78] = crc32_for(CRC_SEED_OUTPUT, out)
    return out


_UNSET = object()

# Stream config block layout: bytes 5..8 keep their historical fill value;
# byte 9 is the controller audio buffer depth (upstream ds5-native
# BufferDepth), roughly 50-75 ms at 0x40, 40 ms at 0x20 and 28 ms at 0x10.
STREAM_CONFIG_FILL = 0x40
STREAM_DEFAULT_LATENCY = 0x20


class StreamReport:
    """Builder for 398-byte Bluetooth 0x36 audio/haptics stream packets.

    Layout verified against SAxense / DS5_Bridge / DS5Dongle captures:
      [2:11]    config block 0x91 len 7: mask (0xFE, or 0xFF with mic),
                4x fill (0x40), buffer depth at byte 9, audio packet counter
      [11:76]   state block 0x90 len 63: 47-byte common state + 16 zero bytes
      [76:142]  haptics block 0x92 len 64: 64-byte S8 stereo 3 kHz PCM
      [142:344] speaker block 0x93 len 200: 200-byte Opus frame
      [394:398] CRC32 (seed 0xA2)

    ``latency`` (and the per-build override) sets only config payload byte 9,
    the controller audio buffer depth. The instance keeps packet and audio
    sequence counters; each build advances them unless an explicit value is
    supplied.
    """

    def __init__(self, common47=None, latency=STREAM_DEFAULT_LATENCY,
                 audio_seq=0, haptics64=None, opus200=None, seq=0):
        self.common47 = common47
        self.latency = latency
        self.audio_seq = audio_seq
        self.haptics64 = haptics64
        self.opus200 = opus200
        self.seq = seq

    def build(self, common47=_UNSET, latency=_UNSET, audio_seq=_UNSET,
              haptics64=_UNSET, opus200=_UNSET, seq=_UNSET, mic=False) -> bytearray:
        common = self.common47 if common47 is _UNSET else common47
        common = bytes(common) if common is not None else bytes(COMMON_SIZE)
        if len(common) != COMMON_SIZE:
            raise ValueError(f'common47 must be {COMMON_SIZE} bytes')

        lat = self.latency if latency is _UNSET else latency
        lat = _u8(lat)

        if audio_seq is _UNSET:
            audio = _u8(self.audio_seq)
            self.audio_seq = (audio + 1) & 0xFF
        else:
            audio = _u8(audio_seq)
            self.audio_seq = (int(audio_seq) + 1) & 0xFF

        if seq is _UNSET:
            packet_seq = int(self.seq) & 0x0F
            self.seq = (packet_seq + 1) & 0x0F
        else:
            packet_seq = int(seq) & 0x0F
            self.seq = (packet_seq + 1) & 0x0F

        haptics = self.haptics64 if haptics64 is _UNSET else haptics64
        opus = self.opus200 if opus200 is _UNSET else opus200

        # Validate optional audio blocks before building.
        raw_haptics = None
        if haptics is not None:
            raw_haptics = bytes(haptics)
            if len(raw_haptics) != 64:
                raise ValueError('haptics64 must be 64 bytes')
        raw_opus = None
        if opus is not None:
            raw_opus = bytes(opus)
            if len(raw_opus) != 200:
                raise ValueError('opus200 must be 200 bytes')

        out = bytearray(BT_STREAM_SIZE)
        out[0] = BT_STREAM_ID
        out[1] = packet_seq << 4

        # Config block 0x91 at bytes 2..10 (9 bytes: id, len, 7 payload).
        # Only byte 9 is the controller audio buffer depth; bytes 5..8 keep
        # their historical 0x40 fill so the depth change stays isolated.
        out[2] = 0x91
        out[3] = 0x07
        out[4] = 0xFE | (1 if mic else 0)
        out[5:9] = bytes((STREAM_CONFIG_FILL,)) * 4
        out[9] = lat
        out[10] = audio

        # State block 0x90 at bytes 11..75 (65 bytes: id, len, 63 payload).
        out[11] = 0x90
        out[12] = 0x3F
        out[13:13 + COMMON_SIZE] = common
        # bytes 60..75 stay zero (16 bytes of padding)

        # Audio blocks keep fixed offsets: haptics at 76, speaker at 142.
        if raw_haptics is not None:
            out[76] = 0x92
            out[77] = 0x40
            out[78:142] = raw_haptics
        elif raw_opus is not None:
            # Keep the haptics block present (silence) so the speaker block
            # remains at its fixed offset 142.
            out[76] = 0x92
            out[77] = 0x40

        if raw_opus is not None:
            out[142] = 0x93  # internal speaker; 0x96 is the headphone jack
            out[143] = 0xC8
            out[144:344] = raw_opus

        out[394:398] = crc32_for(CRC_SEED_OUTPUT, out)
        return out

    def build_haptics_only(self, haptics64, latency=_UNSET,
                           audio_seq=_UNSET, seq=_UNSET, mic=False):
        """Build a 142-byte BT 0x32 haptics-only report.

        The compact audio-control block (0x91 len 4) and packet counter share
        the same audio sequence as 0x36 stream reports, so switching between
        full audio and haptics-only keeps the controller's audio counter
        continuous.  Layout matches DS5Dongle v0.8's tested 0x32 packet.
        """
        raw_haptics = bytes(haptics64)
        if len(raw_haptics) != 64:
            raise ValueError('haptics64 must be 64 bytes')

        lat = self.latency if latency is _UNSET else latency
        lat = _u8(lat)

        if audio_seq is _UNSET:
            audio = _u8(self.audio_seq)
            self.audio_seq = (audio + 1) & 0xFF
        else:
            audio = _u8(audio_seq)
            self.audio_seq = (int(audio_seq) + 1) & 0xFF

        if seq is _UNSET:
            packet_seq = int(self.seq) & 0x0F
            self.seq = (packet_seq + 1) & 0x0F
        else:
            packet_seq = int(seq) & 0x0F
            self.seq = (packet_seq + 1) & 0x0F

        out = bytearray(BT_HAPTICS_ONLY_SIZE)
        out[0] = BT_HAPTICS_ONLY_ID
        out[1] = packet_seq << 4
        out[2] = 0x91
        out[3] = 0x04
        out[4] = 0x66 | (1 if mic else 0)
        out[5] = lat
        out[6] = lat
        out[7] = audio
        out[8] = 0x92
        out[9] = 0x40
        out[10:74] = raw_haptics
        out[138:142] = crc32_for(CRC_SEED_OUTPUT, out)
        return out

    pack = build
    to_bytes = build

    def __call__(self, *args, **kwargs):
        return self.build(*args, **kwargs)

    def __bytes__(self):
        return bytes(self.build())


_BUTTON0 = (
    ('square', 0x10), ('cross', 0x20), ('circle', 0x40), ('triangle', 0x80),
)
_BUTTON1 = (
    ('l1', 0x01), ('r1', 0x02), ('l2', 0x04), ('r2', 0x08),
    ('create', 0x10), ('options', 0x20), ('l3', 0x40), ('r3', 0x80),
)
_BUTTON2 = (
    ('ps', 0x01), ('touchpad', 0x02), ('mute', 0x04),
    # DualSense Edge extra buttons (bits stay 0 on standard DualSense).
    ('fn1', 0x10), ('fn2', 0x20),
    ('paddle_left', 0x40), ('paddle_right', 0x80),
)


def _s16(data: bytes, offset: int) -> int:
    return int.from_bytes(data[offset:offset + 2], 'little', signed=True)


def _parse_touch_point(raw: bytes, offset: int) -> dict:
    contact = raw[offset]
    active = not bool(contact & 0x80)
    x = ((raw[offset + 2] & 0x0F) << 8) | raw[offset + 1]
    y = (raw[offset + 3] << 4) | (raw[offset + 2] >> 4)
    return {
        'active': active,
        'id': contact & 0x7F,
        'x': x if active else 0,
        'y': y if active else 0,
    }


def _parse_input(data: bytes | bytearray | memoryview, base: int) -> dict:
    raw = bytes(data)
    if len(raw) < base + 63:
        raise ValueError('input report is too short')
    b0, b1, b2 = raw[base + 7], raw[base + 8], raw[base + 9]
    buttons = {}
    for name, mask in _BUTTON0:
        buttons[name] = bool(b0 & mask)
    for name, mask in _BUTTON1:
        buttons[name] = bool(b1 & mask)
    for name, mask in _BUTTON2:
        buttons[name] = bool(b2 & mask)
    hat = b0 & 0x0F
    status0 = raw[base + 52]
    status1 = raw[base + 53]
    status2 = raw[base + 54]
    return {
        'l2': raw[base + 4],
        'r2': raw[base + 5],
        'seq': raw[base + 6],
        'buttons': buttons,
        'dpad': hat if hat < 8 else None,
        'sticks': {
            'lx': raw[base],
            'ly': raw[base + 1],
            'rx': raw[base + 2],
            'ry': raw[base + 3],
        },
        'gyro': (
            _s16(raw, base + 15),
            _s16(raw, base + 17),
            _s16(raw, base + 19),
        ),
        'accel': (
            _s16(raw, base + 21),
            _s16(raw, base + 23),
            _s16(raw, base + 25),
        ),
        'timestamp': int.from_bytes(raw[base + 27:base + 31], 'little'),
        'touchpad': [
            _parse_touch_point(raw, base + 32),
            _parse_touch_point(raw, base + 36),
        ],
        'battery': battery_status_byte(status0)[0],
        'battery_raw': status0,
        'headphone': bool(status1 & 0x01),
        'mic_detected': bool(status1 & 0x02),
        'mute': bool(status1 & 0x04),
        'status2': status2,
    }


def parse_input_usb(data: bytes | bytearray | memoryview) -> dict:
    """Parse a 64-byte USB input report 0x01."""
    raw = bytes(data)
    if len(raw) < USB_INPUT_SIZE:
        raise ValueError('USB input report is too short')
    if raw[0] != USB_INPUT_ID:
        raise ValueError(
            f'expected USB input report id 0x{USB_INPUT_ID:02x}, got 0x{raw[0]:02x}')
    return _parse_input(raw, 1)


def parse_input_bt(data: bytes | bytearray | memoryview) -> dict:
    """Parse a 78-byte Bluetooth input report 0x31 (common block at byte 2)."""
    raw = bytes(data)
    if len(raw) < BT_INPUT_SIZE:
        raise ValueError('Bluetooth input report is too short')
    if raw[0] != BT_INPUT_ID:
        raise ValueError(
            f'expected Bluetooth input report id 0x{BT_INPUT_ID:02x}, got 0x{raw[0]:02x}')
    return _parse_input(raw, 2)


def battery_status_byte(status: int) -> tuple[int, str]:
    """Decode DualSense status byte: low nibble capacity 0..10, high nibble state."""
    status = int(status) & 0xFF
    level = status & 0x0F
    state = status >> 4
    if state == 0x2:
        return 100, 'full'
    if state == 0x0:
        return min(level * 10 + 5, 100), 'discharging'
    if state == 0x1:
        return min(level * 10 + 5, 100), 'charging'
    if state in (0xA, 0xB):
        return 0, 'not_charging'
    return 0, 'unknown'


def battery(report, offset: int | None = None, bt: bool | None = None) -> tuple[int, str]:
    """Parse battery from a report (USB byte 53, BT byte 54) or a raw status byte."""
    if isinstance(report, int):
        return battery_status_byte(report)
    data = bytes(report)
    if offset is None:
        if bt is None:
            bt = data[:1] == bytes((BT_INPUT_ID,)) or len(data) == BT_INPUT_SIZE
        offset = 54 if bt else 53
    if len(data) <= offset:
        raise ValueError('input report is too short for battery status')
    return battery_status_byte(data[offset])


def _round2_half_up(value: float) -> float:
    """Match the calibration reference's round-to-2-decimals (half up)."""
    scaled = value * 100.0
    rounded = int(scaled + 0.5) if scaled >= 0 else -int(-scaled + 0.5)
    return rounded / 100.0


def normalize_stick(raw: int) -> float:
    """Raw 0..255 stick value -> normalized -1..1, rounded to two decimals."""
    return _round2_half_up((float(raw) - 127.5) / 128.0)


_STICK_KEYS = ('lx', 'ly', 'rx', 'ry')


def normalize_sticks(sticks: dict) -> dict:
    """Normalize a raw stick dict; missing values stay 0.0."""
    out = {}
    for key in _STICK_KEYS:
        raw = sticks.get(key) if isinstance(sticks, dict) else None
        try:
            raw = int(raw)
        except (TypeError, ValueError):
            raw = 128
        out[key] = normalize_stick(raw)
    return out


def parse_common_output(common: bytes | bytearray | memoryview) -> dict:
    """Decode a 47-byte common output block into named fields (read-only)."""
    raw = bytes(common)
    if len(raw) != COMMON_SIZE:
        raise ValueError(f'common output block must be {COMMON_SIZE} bytes')
    off = COMMON_OFFSETS
    return {
        'valid_flag0': raw[off['valid_flag0']],
        'valid_flag1': raw[off['valid_flag1']],
        'motor_right': raw[off['motor_right']],
        'motor_left': raw[off['motor_left']],
        'headphone_volume': raw[off['headphone_volume']],
        'speaker_volume': raw[off['speaker_volume']],
        'mic_volume': raw[off['mic_volume']],
        'audio_control': raw[off['audio_control']],
        'mute_button_led': raw[off['mute_button_led']],
        'power_save_control': raw[off['power_save_control']],
        'audio_control2': raw[off['audio_control2']],
        'valid_flag2': raw[off['valid_flag2']],
        'lightbar_setup': raw[off['lightbar_setup']],
        'led_brightness': raw[off['led_brightness']],
        'player_leds': raw[off['player_leds']],
        'lightbar_rgb': (
            raw[off['lightbar_red']],
            raw[off['lightbar_green']],
            raw[off['lightbar_blue']],
        ),
        'right_trigger_effect': raw[
            RIGHT_EFFECT_OFFSET:RIGHT_EFFECT_OFFSET + EFFECT_SIZE].hex(),
        'left_trigger_effect': raw[
            LEFT_EFFECT_OFFSET:LEFT_EFFECT_OFFSET + EFFECT_SIZE].hex(),
        'raw': raw.hex(),
    }


def common_from_report(report: bytes | bytearray | memoryview):
    """Extract the 47-byte common block from a DualSense output/stream report.

    Returns None when the report does not contain a common block (e.g. the
    142-byte 0x32 haptics-only report).
    """
    raw = bytes(report)
    if not raw:
        return None
    report_id = raw[0]
    if report_id == USB_OUTPUT_ID and len(raw) >= 1 + COMMON_SIZE:
        return raw[1:1 + COMMON_SIZE]
    if report_id == BT_OUTPUT_ID and len(raw) >= 3 + COMMON_SIZE:
        return raw[3:3 + COMMON_SIZE]
    if report_id == BT_STREAM_ID and len(raw) >= 13 + COMMON_SIZE:
        return raw[13:13 + COMMON_SIZE]
    return None
