"""Pure-logic tests for calibration trackers, fine-tune edits, and history."""
from __future__ import annotations

import json
import math
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.calibrate import (  # noqa: E402
    CalibrationError, CalibrationHistory, DriftEstimator, ReachTracker,
    CenterStillMonitor, RangeTracker, FinetuneModel, AutoOuterSearch,
    analyze_reach, measure_sticks, model_max_ft, validate_finetune,
)
from ds5.hidproto import normalize_stick  # noqa: E402


class TrackerTests(unittest.TestCase):
    def test_stick_normalization(self):
        self.assertEqual(normalize_stick(128), 0.0)
        self.assertEqual(normalize_stick(0), -1.0)
        self.assertEqual(normalize_stick(255), 1.0)

    def test_center_still_monitor(self):
        mon = CenterStillMonitor()
        t = 0.0
        for _ in range(6):
            t += 0.05
            self.assertFalse(mon.push(t, 0.01, -0.01))
        t += 0.05
        self.assertTrue(mon.push(t, 0.01, -0.01))
        t += 0.05
        self.assertFalse(mon.push(t, 0.5, 0.2))
        mon.reset()
        t = 0.0
        for _ in range(10):
            t += 0.05
            mon.push(t, 0.1, 0.1)
        self.assertTrue(mon.still)

    def test_drift_estimator_and_measure(self):
        est = DriftEstimator()
        t = 0.0
        for _ in range(40):
            t += 0.05
            est.push(t, 0.03, 0.04)
        drift = est.drift
        self.assertIsNotNone(drift)
        self.assertAlmostEqual(drift['mag'], 0.05, places=3)
        est.reset()
        self.assertIsNone(est.drift)
        for _ in range(40):
            t += 0.05
            est.push(t, 0.03, 0.04)
        self.assertIsNotNone(est.drift)
        reach = ReachTracker()
        for angle in range(0, 360, 10):
            rad = math.radians(angle)
            for _ in range(3):
                reach.push(math.cos(rad) * 0.97, math.sin(rad) * 0.97)
        metrics = measure_sticks(est, reach)
        self.assertTrue(metrics['ready'])
        self.assertAlmostEqual(metrics['min'], 0.97, places=2)
        self.assertLessEqual(metrics['drift'], 0.10)

    def test_range_tracker_cycles_and_finish(self):
        rt = RangeTracker()
        rt.feed('L', 0.1, 0.1)
        self.assertEqual(rt.cover['L'], 0.0)
        for _ in range(4):
            for angle in range(0, 360, 5):
                rad = math.radians(angle)
                rt.feed('L', math.cos(rad) * 0.9, math.sin(rad) * 0.9)
                rt.feed('R', math.cos(rad) * 0.9, math.sin(rad) * 0.9)
                if angle % 10 == 0:
                    rt.tick()
        self.assertEqual(rt.circles['L'], 4)
        self.assertEqual(rt.circles['R'], 4)
        self.assertTrue(rt.can_finish(0.0))
        self.assertEqual(rt.lacking(), [])
        rt2 = RangeTracker()
        for angle in range(0, 360, 10):
            rad = math.radians(angle)
            rt2.feed('L', math.cos(rad) * 0.79, math.sin(rad) * 0.79)
        rt2.tick()
        self.assertEqual(rt2.cover['L'], 0.0)
        self.assertFalse(rt2.can_finish(5.0))
        self.assertEqual(rt2.lacking(), ['L', 'R'])
        self.assertTrue(rt2.can_finish(15.0))
        self.assertEqual(rt2.lacking(), ['L', 'R'])
        rt3 = RangeTracker()
        for angle in range(0, 360, 5):
            rad = math.radians(angle)
            rt3.feed('L', math.cos(rad) * 0.9, math.sin(rad) * 0.9)
            rt3.feed('R', math.cos(rad) * 0.9, math.sin(rad) * 0.9)
        rt3.tick()
        self.assertEqual(rt3.circles['L'], 1)
        self.assertEqual(rt3.lacking(), [])

    def test_analyze_reach_shape_thresholds_and_runs(self):
        sectors = [0.97] * 36
        analysis = analyze_reach(sectors)
        self.assertTrue(analysis['ready'])
        self.assertEqual(analysis['shape'], 'circle')
        self.assertEqual(analysis['covered'], 36)
        self.assertEqual(analysis['short'], [])
        self.assertLess(analysis['error'], 5)
        bad = list(sectors)
        bad[5] = 0.90
        analysis = analyze_reach(bad)
        self.assertIn(5, analysis['short'])
        self.assertEqual(len(analysis['runs']), 1)
        self.assertEqual(analysis['runs'][0]['at'], 5)
        self.assertAlmostEqual(analysis['min'], 0.90)
        sparse = [0.97] * 10 + [0.0] * 26
        analysis = analyze_reach(sparse)
        self.assertFalse(analysis['ready'])
        self.assertEqual(analysis['covered'], 10)
        square = []
        for i in range(36):
            angle = (i + 0.5) / 36 * 360
            rad = math.radians(angle)
            r = 1.0 / max(abs(math.cos(rad)), abs(math.sin(rad)))
            square.append(min(r, 1.2))
        analysis = analyze_reach(square)
        self.assertTrue(analysis['ready'])
        self.assertEqual(analysis['shape'], 'square')


class FinetuneTests(unittest.TestCase):
    def test_finetune_model_edits_undo_limits(self):
        values = [32768] * 12
        model = FinetuneModel(values, is_edge=False)
        self.assertFalse(model.is_dirty())
        self.assertTrue(model.adjust(8, 5))
        self.assertEqual(model.values[8], 32773)
        self.assertTrue(model.can_undo())
        self.assertTrue(model.undo())
        self.assertEqual(model.values[8], 32768)
        self.assertTrue(model.redo())
        self.assertEqual(model.values[8], 32773)
        self.assertTrue(model.to_start())
        self.assertFalse(model.is_dirty())
        model.adjust(0, -99999)
        self.assertEqual(model.values[0], 0)
        model.set_value(1, 999999)
        self.assertEqual(model.values[1], 65535)
        model.mark_saved()
        self.assertFalse(model.is_dirty())
        model.adjust(0, 10)
        self.assertTrue(model.is_dirty())
        self.assertTrue(model.to_saved())
        self.assertFalse(model.is_dirty())
        with self.assertRaises(CalibrationError):
            FinetuneModel([1] * 11, is_edge=False)
        edge = FinetuneModel([100] * 12, is_edge=True)
        edge.set_value(0, 5000)
        self.assertEqual(edge.values[0], 4095)
        with self.assertRaises(CalibrationError):
            FinetuneModel([5000] + [0] * 11, is_edge=True)

    def test_finetune_apply_center_and_circularity(self):
        model = FinetuneModel([1000] * 12, is_edge=False)
        self.assertIsNone(model.apply_center(
            'left', {'left': True}, 5, 0.5, 0.0))
        self.assertEqual(model.apply_center(
            'left', {'right': True, 'down': True}, 5, 0.05, 0.05),
            [1000] * 8 + [1005, 1005, 1000, 1000])
        self.assertIsNone(model.apply_circularity(
            'left', {'left': True}, 5, 0.1, 0.0))
        self.assertIsNone(model.apply_circularity(
            'left', {'left': True}, 5, 0.9, 0.5))
        self.assertIsNone(model.apply_circularity(
            'left', {'left': True, 'right': True}, 5, 0.9, 0.1))
        model = FinetuneModel([1000] * 12, is_edge=False)
        model.apply_circularity('left', {'left': True}, 5, -0.9, 0.1)
        self.assertEqual(model.values[0], 995)
        model = FinetuneModel([1000] * 12, is_edge=False)
        model.apply_circularity('left', {'right': True}, 5, -0.9, 0.1)
        self.assertEqual(model.values[0], 1005)
        model = FinetuneModel([1000] * 12, is_edge=False)
        model.apply_circularity('left', {'right': True}, 5, 0.9, 0.1)
        self.assertEqual(model.values[4], 1005)

    def test_auto_outer_search_converges(self):
        model = FinetuneModel([1000] * 12, is_edge=False)
        search = AutoOuterSearch(model, 'left', 0.9, 0.1)
        self.assertTrue(search.active)
        self.assertEqual(search.idx, 4)
        values = list(model.values)
        trace = []
        for _ in range(25):
            value = search.candidate(values)
            if value is None:
                break
            values[search.idx] = int(value)
            trace.append(value)
            axis = min(1.0, value / 1000.0)
            if search.observe(axis):
                break
        self.assertFalse(search.active)
        self.assertLessEqual(abs(values[search.idx] - 990), 2)
        self.assertLessEqual(len(trace), 21)
        self.assertFalse(AutoOuterSearch(model, 'left', 0.1, 0.1).active)

    def test_auto_outer_search_max_20_rounds_trajectory(self):
        model = FinetuneModel([1000] * 12, is_edge=False)
        search = AutoOuterSearch(model, 'left', 0.9, 0.1)
        search.lo = 0
        search.hi = 1 << 20
        values = list(model.values)
        candidates = []
        for _ in range(25):
            value = search.candidate(values)
            if value is None:
                break
            candidates.append(value)
            values[search.idx] = int(value)
            if search.observe(0.0):
                break
        self.assertEqual(len(candidates), 20)
        self.assertFalse(search.active)
        self.assertEqual(search.iter, 20)
        self.assertIsNone(search.candidate(values))


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.base_dir = Path(tempfile.mkdtemp(prefix='ds5-calib-test-'))
        self.addCleanup(shutil.rmtree, str(self.base_dir), True)
        self.history_path = str(self.base_dir / 'history.json')

    def test_history_original_entries_limits_and_corruption(self):
        hist = CalibrationHistory(self.history_path)
        key = 'ABC123'
        base = [1000] * 12
        hist.add_original(key, base, serial=key)
        hist.add_original(key, [2000] * 12, serial=key)
        self.assertEqual(hist.get(key)['original']['values'], base)
        self.assertEqual(hist.get_saved_values(key), base)
        for i in range(60):
            hist.add_entry(key, {'id': f'e{i}', 'ts': i, 'type': 'finetune',
                                 'values': [1000 + i] * 12, 'saved': False})
        entry = hist.get(key)
        self.assertEqual(len(entry['entries']), 50)
        self.assertEqual(entry['entries'][0]['id'], 'e10')
        saved = [1234] * 12
        hist.add_entry(key, {'id': 'save1', 'ts': 999, 'type': 'save',
                             'values': saved, 'saved': True})
        self.assertEqual(hist.get_saved_values(key), saved)
        self.assertTrue(hist.delete_entry(key, 'save1'))
        self.assertFalse(hist.delete_entry(key, 'missing'))
        hist2 = CalibrationHistory(self.history_path)
        self.assertEqual(hist2.get(key)['original']['values'], base)
        self.assertEqual(len(hist2.get(key)['entries']), 49)
        Path(self.history_path).write_text('{bad json', encoding='utf-8')
        hist3 = CalibrationHistory(self.history_path)
        self.assertEqual(hist3.controllers(), {})
        hist3.add_original(key, base)
        hist3.add_entry(key, {'id': 'x', 'values': base, 'saved': False})
        hist3.clear(key)
        self.assertEqual(hist3.get(key)['entries'], [])
        self.assertIsNotNone(hist3.get(key)['original'])

    def test_history_rejects_invalid_values(self):
        hist = CalibrationHistory(self.history_path)
        with self.assertRaises(ValueError):
            hist.add_original('k', [1] * 11)
        with self.assertRaises(ValueError):
            hist.set_saved_values('k', [70000] + [0] * 11)

    def test_history_validation_rejects_bad_entries_and_nan(self):
        base = [1000] * 12
        Path(self.history_path).write_text(json.dumps({
            'version': 1,
            'controllers': {
                'K1': {
                    'serial': 'K1',
                    'original': {'ts': 1, 'values': base, 'note': ''},
                    'entries': [
                        {'id': 'good', 'ts': 2, 'type': 'save',
                         'values': base, 'saved': True},
                        {'id': 'badvals', 'ts': 2, 'values': [1] * 11},
                        {'id': 'badts', 'ts': 'x', 'values': base},
                        {'id': 'badbool', 'ts': 2,
                         'values': [True] + base[1:], 'saved': False},
                    ],
                    'saved_values': base,
                }
            }
        }), encoding='utf-8')
        hist = CalibrationHistory(self.history_path)
        entry = hist.get('K1')
        self.assertIsNotNone(entry)
        ids = [item['id'] for item in entry['entries']]
        self.assertIn('good', ids)
        self.assertNotIn('badvals', ids)
        self.assertNotIn('badts', ids)
        self.assertEqual(os.stat(self.history_path).st_mode & 0o777, 0o600)
        # NaN/Infinity constants in the raw file are rejected outright.
        Path(self.history_path).write_text(
            '{"version":1,"controllers":{"K":{"original":{"ts":NaN,'
            '"values":[1,1,1,1,1,1,1,1,1,1,1,1]}}}}', encoding='utf-8')
        hist2 = CalibrationHistory(self.history_path)
        self.assertEqual(hist2.controllers(), {})

    def test_validate_finetune_and_models(self):
        self.assertTrue(validate_finetune([0] * 12, False))
        self.assertTrue(validate_finetune([65535] * 12, False))
        self.assertFalse(validate_finetune([65536] + [0] * 11, False))
        self.assertTrue(validate_finetune([4095] * 12, True))
        self.assertFalse(validate_finetune([4096] + [0] * 11, True))
        self.assertFalse(validate_finetune([True] + [0] * 11, False))
        self.assertEqual(model_max_ft(False), 65535)
        self.assertEqual(model_max_ft(True), 4095)


class FinetuneIncrementTests(unittest.TestCase):
    def test_set_saved_and_set_values_preserve_undo_redo(self):
        model = FinetuneModel([1000] * 12, is_edge=False)
        model.adjust(0, 5)
        self.assertEqual(model.values[0], 1005)
        self.assertTrue(model.can_undo())
        # set_saved validates and only updates the saved baseline.
        model.set_saved([2000] * 12)
        self.assertEqual(model.saved, [2000] * 12)
        self.assertEqual(model.values[0], 1005)
        self.assertTrue(model.can_undo())
        with self.assertRaises(CalibrationError):
            model.set_saved([1] * 11)
        with self.assertRaises(CalibrationError):
            model.set_saved([70000] + [0] * 11)
        # Failure rollback with record=False leaves undo/redo stacks intact.
        model.set_values([3000] * 12, record=True)
        self.assertTrue(model.can_undo())
        model.set_values([1005] + [1000] * 11, record=False)
        self.assertEqual(model.values[0], 1005)
        self.assertTrue(model.can_undo())
        self.assertTrue(model.undo())
        self.assertEqual(model.values[0], 1005)
        self.assertTrue(model.can_redo())
        self.assertTrue(model.undo())
        self.assertEqual(model.values, [1000] * 12)

    def test_history_memory_commits_before_failed_disk_write(self):
        tmp = tempfile.mkdtemp(prefix='ds5-calib-disk-fail-')
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, 'history.json')
        hist = CalibrationHistory(path)
        key = 'SER1'
        base = [1000] * 12
        hist.add_original(key, base, serial=key)
        import unittest.mock as mock_mod
        with mock_mod.patch.object(hist, '_save_locked',
                                   side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                hist.set_saved_values(key, [2222] * 12)
            self.assertEqual(hist.get_saved_values(key), [2222] * 12)
            with self.assertRaises(OSError):
                hist.add_entry(key, {
                    'id': 'saved-disk-fail', 'ts': 1.0, 'type': 'save',
                    'values': [3333] * 12, 'saved': True, 'note': '',
                })
            entry = hist.get(key)
            self.assertEqual(hist.get_saved_values(key), [3333] * 12)
            self.assertEqual(entry['entries'][-1]['id'], 'saved-disk-fail')


if __name__ == '__main__':
    unittest.main()
