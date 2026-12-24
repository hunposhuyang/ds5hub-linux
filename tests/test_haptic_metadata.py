"""Tests for GTK-free haptic metadata and catalog coverage validation."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5.haptic_catalog import (  # noqa: E402
    DEFAULT_CATALOG,
    EventSpec,
    HapticCatalog,
)
from ui import haptic_metadata as meta  # noqa: E402


class MetadataSnapshotTests(unittest.TestCase):
    def test_labels_demo_exact_copy(self):
        self.assertEqual(meta.EVENT_LABELS, {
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
        })
        self.assertEqual(list(meta.EVENT_LABELS), [
            'weapon.fire', 'combat.parry', 'combat.block', 'combat.clash',
            'combat.hit', 'motion.footstep', 'motion.swing', 'motion.land',
            'motion.bow_release', 'ui.tick', 'impact'])
        self.assertEqual(meta.LAYER_LABELS, {
            'ambience.weather': '天气环境',
            'motion.bow_draw': '拉弓蓄力',
        })
        self.assertEqual(list(meta.LAYER_LABELS),
                         ['ambience.weather', 'motion.bow_draw'])
        self.assertEqual(list(meta.DEMO_SEQUENCES), ['fps', 'rain', 'melee'])
        self.assertEqual(
            [spec['label'] for spec in meta.DEMO_SEQUENCES.values()],
            ['FPS 爆发', '脚步与风雨', '近战对决'])
        self.assertEqual(
            meta.DEMO_SEQUENCES['fps']['actions'][0],
            (0.0, 'event', ('weapon.fire', 'rifle', 0.9, 0.0)))
        self.assertEqual(
            meta.DEMO_SEQUENCES['rain']['actions'][0],
            (0.0, 'layer_on',
             ('demo-rain', 'ambience.weather', 'rain', 0.5, 0.0)))
        self.assertEqual(
            meta.DEMO_SEQUENCES['rain']['actions'][-2:],
            ((2.2, 'layer_off', ('demo-rain',)),
             (2.35, 'clear', ())))

    def test_validate_default_catalog_returns_empty_list(self):
        errors = meta.validate_catalog(DEFAULT_CATALOG)
        self.assertIsInstance(errors, list)
        self.assertEqual(errors, [])
        self.assertTrue(all(isinstance(e, str) for e in errors))

    def test_metadata_import_has_no_gi_numpy_scipy_or_event_stack(self):
        script = r"""
import json, sys
root = sys.argv[1]
sys.path.insert(0, root)
import ui.haptic_metadata as meta
forbidden = sorted(
    name for name in sys.modules
    if name in ('gi', 'gi.repository', 'numpy', 'scipy', 'scipy.signal',
                'ds5.event_proto', 'ds5.event_synth', 'ds5.engine')
    or name == 'ui.haptic_page' or name.startswith('ui.haptic_page.'))
print(json.dumps({
    'forbidden': forbidden,
    'labels': len(meta.EVENT_LABELS),
    'layers': len(meta.LAYER_LABELS),
    'errors': meta.validate_catalog(
        __import__('ds5.haptic_catalog', fromlist=['DEFAULT_CATALOG']).DEFAULT_CATALOG),
}))
"""
        env = os.environ.copy()
        old = env.get('PYTHONPATH', '')
        env['PYTHONPATH'] = _ROOT + (os.pathsep + old if old else '')
        proc = subprocess.run(
            [sys.executable, '-c', script, _ROOT], cwd=_ROOT, env=env,
            capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0,
                         f'stdout={proc.stdout}\nstderr={proc.stderr}')
        result = json.loads(proc.stdout.strip().splitlines()[-1])
        self.assertEqual(result['forbidden'], [])
        self.assertEqual(result['labels'], 11)
        self.assertEqual(result['layers'], 2)
        self.assertEqual(result['errors'], [])


class ValidateCatalogTests(unittest.TestCase):
    def test_bidirectional_label_coverage(self):
        labels = dict(meta.EVENT_LABELS)
        labels.pop('impact')
        labels['ghost'] = '幽灵'
        layer_labels = dict(meta.LAYER_LABELS)
        layer_labels.pop('motion.bow_draw')
        layer_labels['ghost.layer'] = '幽灵层'
        with mock.patch.object(meta, 'EVENT_LABELS', labels), \
                mock.patch.object(meta, 'LAYER_LABELS', layer_labels):
            errors = meta.validate_catalog(DEFAULT_CATALOG)
        self.assertIsInstance(errors, list)
        joined = '\n'.join(errors)
        self.assertIn('impact', joined)
        self.assertIn('ghost', joined)
        self.assertIn('motion.bow_draw', joined)
        self.assertIn('ghost.layer', joined)
        # Wrong-kind labels are also rejected as unexpected extras.
        with mock.patch.object(
                meta, 'EVENT_LABELS',
                dict(meta.EVENT_LABELS, **{'ambience.weather': '错类'})), \
                mock.patch.object(meta, 'LAYER_LABELS', {}):
            errors = meta.validate_catalog(DEFAULT_CATALOG)
        joined = '\n'.join(errors)
        self.assertIn('ambience.weather', joined)
        self.assertIn('motion.bow_draw', joined)

    def test_demo_reference_validation(self):
        def check(actions, needle):
            demo = {'bad': {'label': '坏', 'actions': tuple(actions)}}
            with mock.patch.object(meta, 'DEMO_SEQUENCES', demo):
                errors = meta.validate_catalog(DEFAULT_CATALOG)
            self.assertIsInstance(errors, list)
            self.assertTrue(any(needle in e for e in errors),
                            f'missing {needle!r} in {errors!r}')

        check([(0.0, 'event', ('nope', 'default', 0.5, 0.0))], 'nope')
        check([(0.0, 'event', ('weapon.fire', 'nope', 0.5, 0.0))], 'nope')
        check([(0.0, 'event', ('ambience.weather', 'rain', 0.5, 0.0))],
              'ambience.weather')
        check([(0.0, 'layer_on',
                ('d', 'nope', 'default', 0.5, 0.0))], 'nope')
        check([(0.0, 'layer_on',
                ('d', 'ambience.weather', 'nope', 0.5, 0.0))], 'nope')
        check([(0.0, 'layer_off', ('unknown-layer',))], 'unknown-layer')
        check([(0.0, 'layer_on',
                ('bad/id', 'ambience.weather', 'rain', 0.5, 0.0))], 'bad/id')
        check([(0.0, 'event', ('weapon.fire', 'pistol', 2.0, 0.0))],
              'intensity')
        check([(0.0, 'event', ('weapon.fire', 'pistol', 0.5, 2.0))], 'pan')
        check([(0.0, 'bogus', ())], 'bogus')
        # Extra/long demo layer ids are rejected too.
        check([(0.0, 'layer_on',
                ('a' * 33, 'ambience.weather', 'rain', 0.5, 0.0))],
              'layer id')

    def test_generated_layer_ids_unique_and_length_checked(self):
        long_event = 'ambience.very_long_event_name_1234567890'
        custom = HapticCatalog((
            EventSpec('layer', long_event, ('default',),
                      intensity_default=0.4),
        ))
        with mock.patch.object(meta, 'EVENT_LABELS', {}), \
                mock.patch.object(meta, 'LAYER_LABELS',
                                  {long_event: '长事件'}), \
                mock.patch.object(meta, 'DEMO_SEQUENCES', {}):
            errors = meta.validate_catalog(custom)
        self.assertIsInstance(errors, list)
        self.assertTrue(any('exceeds' in e for e in errors), errors)
        self.assertTrue(any('layer-' in e for e in errors), errors)

        collision = HapticCatalog((
            EventSpec('layer', 'a-b', ('c', 'default'),
                      intensity_default=0.4),
            EventSpec('layer', 'a', ('b-c', 'default'),
                      intensity_default=0.4),
        ))
        labels = {'a-b': '甲', 'a': '乙'}
        with mock.patch.object(meta, 'EVENT_LABELS', {}), \
                mock.patch.object(meta, 'LAYER_LABELS', labels), \
                mock.patch.object(meta, 'DEMO_SEQUENCES', {}):
            errors = meta.validate_catalog(collision)
        self.assertIsInstance(errors, list)
        self.assertTrue(any('collision' in e for e in errors), errors)
        self.assertTrue(any('layer-a-b-c' in e for e in errors), errors)


if __name__ == '__main__':
    unittest.main(verbosity=2)
