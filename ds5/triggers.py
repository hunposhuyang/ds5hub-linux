"""Adaptive-trigger effect encoders and feel presets.

Effect formats: 0x05 off, 0x21 feedback zones, 0x25 weapon, 0x26 vibration.
Presets are starting points for per-trigger sliders; '声音震动' follows sound.
"""

SOUND = '声音震动'
OFF = '关闭'

PRESETS = {
    SOUND:      dict(kind=None),
    OFF:        dict(kind='off'),
    '轻阻力':   dict(kind='feedback', start=0, strength=3),
    '重阻力':   dict(kind='feedback', start=0, strength=7),
    '后段阻力': dict(kind='feedback', start=50, strength=6),
    '渐重':     dict(kind='slope', start=10, strength=8),
    '枪械扳机': dict(kind='weapon', start=30, end=60, strength=6),
    '连发震动': dict(kind='vibration', start=20, strength=6, freq=20),
}
NAMES = tuple(PRESETS)
PARAMS = ('start', 'strength', 'end', 'freq')
DEFAULTS = dict(start=0, strength=5, end=60, freq=20)
RANGES = dict(start=(0, 90), strength=(1, 8), end=(20, 80), freq=(5, 60))


def key(param, side):
    return f'trig_{param}_{side}'


def preset_key(side):
    return f'trig_preset_{side}'


def scene_defaults():
    """Config keys for both triggers, as stored per scene."""
    d = {}
    for side in 'LR':
        d[preset_key(side)] = SOUND
        for p in PARAMS:
            d[key(p, side)] = DEFAULTS[p]
    return d


def values_for(name):
    """The slider values a preset starts from."""
    v = dict(DEFAULTS)
    v.update({p: x for p, x in PRESETS.get(name, {}).items() if p in PARAMS})
    return v


def uses(name):
    """Which sliders matter for this preset."""
    kind = PRESETS.get(name, {}).get('kind')
    if kind in (None, 'off'):
        return ()
    return ('start', 'strength') + (('end',) if kind == 'weapon' else ('freq',) if kind == 'vibration' else ())


def effect_off():
    return bytes([0x05] + [0] * 10)


def effect_vibration(amplitude, frequency, start_zone=0):
    """0x26 vibration: zones start_zone..9, 3-bit amplitude per zone, frequency in byte 9."""
    if amplitude <= 0:
        return effect_off()
    amplitude = max(1, min(8, int(amplitude)))
    zones = list(range(max(0, min(9, start_zone)), 10))
    mask = 0
    packed = 0
    for z in zones:
        mask |= 1 << z
        packed |= (amplitude - 1) << (3 * z)
    e = bytearray(11)
    e[0] = 0x26
    e[1:3] = mask.to_bytes(2, 'little')
    e[3:7] = (packed & 0xFFFFFFFF).to_bytes(4, 'little')
    e[9] = max(1, min(255, int(frequency)))
    return bytes(e)


def effect_feedback(strength, start_zone=0):
    """0x21 feedback: continuous resistance from start_zone to the end."""
    if strength <= 0:
        return effect_off()
    strength = max(1, min(8, int(strength)))
    mask = 0
    packed = 0
    for z in range(max(0, min(9, start_zone)), 10):
        mask |= 1 << z
        packed |= (strength - 1) << (3 * z)
    e = bytearray(11)
    e[0] = 0x21
    e[1:3] = mask.to_bytes(2, 'little')
    e[3:7] = (packed & 0xFFFFFFFF).to_bytes(4, 'little')
    return bytes(e)


def effect_zones(strengths):
    """0x21 feedback with per-zone strengths (10 zones, 0 = free)."""
    mask = 0
    packed = 0
    for z, s in enumerate(list(strengths)[:10]):
        s = max(0, min(8, int(s)))
        if s:
            mask |= 1 << z
            packed |= (s - 1) << (3 * z)
    if not mask:
        return effect_off()
    e = bytearray(11)
    e[0] = 0x21
    e[1:3] = mask.to_bytes(2, 'little')
    e[3:7] = (packed & 0xFFFFFFFF).to_bytes(4, 'little')
    return bytes(e)


def effect_weapon(start_zone=3, end_zone=6, strength=6):
    """0x25 weapon: resistance from start_zone that snaps at end_zone."""
    start = max(2, min(7, int(start_zone)))
    end = max(start + 1, min(8, int(end_zone)))
    mask = (1 << start) | (1 << end)
    e = bytearray(11)
    e[0] = 0x25
    e[1:3] = mask.to_bytes(2, 'little')
    e[3] = max(0, min(7, int(strength) - 1))
    return bytes(e)


def _zone(pct):
    return max(0, min(9, int(round(float(pct) / 10))))


def effect(cfg, side):
    """Effect bytes for one trigger, or None when it should follow the sound."""
    name = cfg.get(preset_key(side), SOUND)
    kind = PRESETS.get(name, {}).get('kind')
    if kind is None:
        return None
    if kind == 'off':
        return effect_off()
    get = lambda p: cfg.get(key(p, side), values_for(name)[p])
    lo, hi = RANGES['strength']
    strength = max(lo, min(hi, int(round(float(get('strength'))))))
    start = _zone(get('start'))
    if kind == 'feedback':
        return effect_feedback(strength, start)
    if kind == 'slope':
        n = 10 - start
        return effect_zones([0] * start + [max(1, round(1 + (strength - 1) * i / max(1, n - 1))) for i in range(n)])
    if kind == 'weapon':
        return effect_weapon(max(2, start), max(_zone(get('end')), max(2, start) + 1), strength)
    lo, hi = RANGES['freq']
    return effect_vibration(strength, max(lo, min(hi, int(round(float(get('freq')))))), start)


def effects(cfg):
    return effect(cfg, 'L'), effect(cfg, 'R')


def effect_name(e):
    """Short description of trigger effect bytes."""
    if not e or e[0] in (0x00, 0x05):
        return '-'
    return {0x21: '阻力', 0x25: '枪械', 0x26: '震动'}.get(e[0], f'0x{e[0]:02x}')
