"""GTK-free display metadata and catalog coverage validation for the haptic UI.

Only the stdlib-only :mod:`ds5.haptic_catalog` leaf is imported here; the
runtime UI falls back to raw event names when a label is missing, while
:func:`validate_catalog` is a build/test-time check for complete, non-ambiguous
metadata.
"""
from __future__ import annotations

import math

from ds5.haptic_catalog import (
    DEFAULT_CATALOG,
    LAYER_KIND,
    MAX_LAYER_ID_LEN,
    TRANSIENT_KIND,
    sanitize_layer_id,
)

EVENT_LABELS = {
    'weapon.fire': '武器开火',
    'combat.parry': '格挡/弹反',
    'combat.block': '防御',
    'combat.clash': '兵刃相撞',
    'combat.hit': '击中',
    'motion.footstep': '脚步',
    'motion.swing': '挥动',
    'motion.land': '落地',
    'motion.bow_release': '放箭',
    'ui.tick': '界面提示',
    'impact': '冲击',
}

LAYER_LABELS = {
    'ambience.weather': '天气环境',
    'motion.bow_draw': '拉弓蓄力',
}

# Relative-time demo scripts: (offset_s, kind, payload)
DEMO_SEQUENCES = {
    'fps': {
        'label': 'FPS 爆发',
        'actions': (
            (0.00, 'event', ('weapon.fire', 'rifle', 0.9, 0.0)),
            (0.14, 'event', ('weapon.fire', 'rifle', 0.8, 0.0)),
            (0.28, 'event', ('weapon.fire', 'rifle', 0.85, 0.0)),
            (0.42, 'event', ('weapon.fire', 'smg', 0.7, -0.2)),
            (0.56, 'event', ('weapon.fire', 'smg', 0.7, 0.2)),
            (0.78, 'event', ('combat.hit', 'heavy', 0.9, 0.0)),
            (1.15, 'event', ('impact', 'explosion', 0.8, 0.0)),
        ),
    },
    'rain': {
        'label': '脚步与风雨',
        'actions': (
            (0.00, 'layer_on', ('demo-rain', 'ambience.weather', 'rain', 0.5, 0.0)),
            (0.25, 'event', ('motion.footstep', 'grass', 0.7, -0.25)),
            (0.70, 'event', ('motion.footstep', 'stone', 0.7, 0.25)),
            (1.15, 'event', ('motion.footstep', 'wood', 0.75, -0.2)),
            (1.60, 'event', ('motion.footstep', 'water', 0.7, 0.2)),
            (2.20, 'layer_off', ('demo-rain',)),
            (2.35, 'clear', ()),
        ),
    },
    'melee': {
        'label': '近战对决',
        'actions': (
            (0.00, 'event', ('motion.swing', 'blade', 0.7, -0.2)),
            (0.22, 'event', ('combat.clash', 'steel', 0.85, 0.0)),
            (0.55, 'event', ('combat.parry', 'perfect', 0.8, 0.0)),
            (0.82, 'event', ('combat.hit', 'heavy', 0.9, 0.1)),
        ),
    },
}


def _finite_number(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    try:
        return math.isfinite(float(value))
    except (OverflowError, ValueError):
        return False


def _catalog_sets(catalog):
    transient = set(catalog.events(TRANSIENT_KIND))
    layer = set(catalog.events(LAYER_KIND))
    return transient, layer


def _validate_labels(catalog, errors):
    transient, layer = _catalog_sets(catalog)
    for label_name, labels, expected in (
        ('EVENT_LABELS', EVENT_LABELS, transient),
        ('LAYER_LABELS', LAYER_LABELS, layer),
    ):
        if not isinstance(labels, dict):
            errors.append(f'{label_name} must be a dict')
            continue
        keys = set(labels)
        for event in sorted(expected - keys, key=str):
            errors.append(f'{label_name}: missing label for {event}')
        for event in sorted(keys - expected, key=str):
            errors.append(f'{label_name}: unexpected label for {event}')
        for event, label in labels.items():
            if not isinstance(label, str) or not label:
                errors.append(f'{label_name}: empty label for {event}')


def _validate_demo(catalog, errors):
    transient, layer = _catalog_sets(catalog)
    for seq_name, spec in DEMO_SEQUENCES.items():
        if not isinstance(spec, dict):
            errors.append(f'DEMO_SEQUENCES[{seq_name}]: must be a dict')
            continue
        label = spec.get('label')
        if not isinstance(label, str) or not label:
            errors.append(f'DEMO_SEQUENCES[{seq_name}]: missing label')
        actions = spec.get('actions')
        if not isinstance(actions, (tuple, list)):
            errors.append(f'DEMO_SEQUENCES[{seq_name}]: missing actions')
            continue
        # Collect layer_on identifiers first so layer_off references may be
        # checked independently of ordering.
        layer_idents = set()
        for action in actions:
            if (isinstance(action, (tuple, list)) and len(action) == 3
                    and action[1] == 'layer_on'):
                payload = action[2]
                if isinstance(payload, (tuple, list)) and payload:
                    try:
                        layer_idents.add(payload[0])
                    except TypeError:
                        pass
        for index, action in enumerate(actions):
            prefix = f'DEMO_SEQUENCES[{seq_name}] action {index}'
            if not isinstance(action, (tuple, list)) or len(action) != 3:
                errors.append(f'{prefix}: must be (offset, kind, payload)')
                continue
            offset, kind, payload = action
            if not _finite_number(offset):
                errors.append(f'{prefix}: offset must be a finite number')
            if kind == 'event':
                if not isinstance(payload, (tuple, list)) or len(payload) != 4:
                    errors.append(
                        f'{prefix}: event payload must be '
                        '(event, variant, intensity, pan)')
                    continue
                event, variant, intensity, pan = payload
                if event not in transient:
                    errors.append(f'{prefix}: unknown event reference {event!r}')
                elif (not isinstance(variant, str)
                      or variant not in catalog.variants(TRANSIENT_KIND, event)):
                    errors.append(
                        f'{prefix}: unknown variant reference '
                        f'{event}/{variant}')
                if not _finite_number(intensity) or not 0.0 <= float(intensity) <= 1.0:
                    errors.append(f'{prefix}: invalid intensity {intensity!r}')
                if not _finite_number(pan) or not -1.0 <= float(pan) <= 1.0:
                    errors.append(f'{prefix}: invalid pan {pan!r}')
            elif kind == 'layer_on':
                if not isinstance(payload, (tuple, list)) or len(payload) != 5:
                    errors.append(
                        f'{prefix}: layer_on payload must be '
                        '(id, event, variant, intensity, pan)')
                    continue
                ident, event, variant, intensity, pan = payload
                if (not isinstance(ident, str) or not ident
                        or len(ident) > MAX_LAYER_ID_LEN
                        or sanitize_layer_id(ident) != ident):
                    errors.append(f'{prefix}: invalid layer id {ident!r}')
                if event not in layer:
                    errors.append(f'{prefix}: unknown layer event reference {event!r}')
                elif (not isinstance(variant, str)
                      or variant not in catalog.variants(LAYER_KIND, event)):
                    errors.append(
                        f'{prefix}: unknown layer variant reference '
                        f'{event}/{variant}')
                if not _finite_number(intensity) or not 0.0 <= float(intensity) <= 1.0:
                    errors.append(f'{prefix}: invalid intensity {intensity!r}')
                if not _finite_number(pan) or not -1.0 <= float(pan) <= 1.0:
                    errors.append(f'{prefix}: invalid pan {pan!r}')
            elif kind == 'layer_off':
                if not isinstance(payload, (tuple, list)) or len(payload) != 1:
                    errors.append(f'{prefix}: layer_off payload must be (id,)')
                    continue
                ident = payload[0]
                if ident not in layer_idents:
                    errors.append(
                        f'{prefix}: unknown layer_off reference {ident!r}')
            elif kind == 'clear':
                if not isinstance(payload, (tuple, list)):
                    errors.append(f'{prefix}: clear payload must be a tuple')
            else:
                errors.append(f'{prefix}: unknown action kind {kind!r}')


def _validate_layer_ids(catalog, errors):
    seen = {}
    for spec in catalog.all_specs():
        if spec.kind != LAYER_KIND:
            continue
        for variant in spec.variants:
            ident = f'layer-{spec.name}-{variant}'
            if not ident or len(ident) > MAX_LAYER_ID_LEN:
                errors.append(
                    f'generated layer id {ident!r} for {spec.name}/{variant} '
                    f'exceeds {MAX_LAYER_ID_LEN} characters')
            if ident in seen:
                previous = seen[ident]
                errors.append(
                    f'generated layer id collision {ident!r} between '
                    f'{previous[0]}/{previous[1]} and {spec.name}/{variant}')
            else:
                seen[ident] = (spec.name, variant)


def validate_catalog(catalog=None):
    """Return a list of metadata/reference errors for ``catalog`` ([] if ok)."""
    if catalog is None:
        catalog = DEFAULT_CATALOG
    errors = []
    _validate_labels(catalog, errors)
    _validate_demo(catalog, errors)
    _validate_layer_ids(catalog, errors)
    return errors


__all__ = [
    'EVENT_LABELS', 'LAYER_LABELS', 'DEMO_SEQUENCES', 'validate_catalog',
]
