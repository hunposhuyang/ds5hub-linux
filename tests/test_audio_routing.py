"""Contract tests for the stdlib-only default-output routing module."""
from __future__ import annotations

import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

_ROOT = str(Path(__file__).resolve().parents[1])
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import audio  # noqa: E402
from ds5 import audio_routing as routing  # noqa: E402
from ds5 import mic as mic_mod  # noqa: E402


class FakeClock:
    def __init__(self, now=100.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, delta):
        self.now += float(delta)


class FakeCommands:
    def __init__(self, default='', sinks=(), set_result=True,
                 default_error=None, list_error=None, set_error=None):
        self.default = default
        self.sinks = list(sinks)
        self.set_result = set_result
        self.default_error = default_error
        self.list_error = list_error
        self.set_error = set_error
        self.default_calls = 0
        self.list_calls = 0
        self.set_calls = []
        self.calls = []
        self.default_gate = None
        self.list_gate = None
        self.set_gate = None
        self.on_default = None
        self.on_list = None
        self.on_set = None

    @staticmethod
    def _block(gate, entered, release):
        if gate is not None:
            entered.set()
            gate.wait(2.0)

    def default_sink(self):
        self.default_calls += 1
        self.calls.append(('default_sink',))
        if self.default_gate is not None:
            self.default_gate[0].set()
            self.default_gate[1].wait(2.0)
        if self.default_error is not None:
            raise self.default_error
        if self.on_default is not None:
            self.on_default()
        return self.default

    def list_sinks(self):
        self.list_calls += 1
        self.calls.append(('list_sinks',))
        if self.list_gate is not None:
            self.list_gate[0].set()
            self.list_gate[1].wait(2.0)
        if self.list_error is not None:
            raise self.list_error
        if self.on_list is not None:
            self.on_list()
        return list(self.sinks)

    def set_default_sink(self, name):
        self.set_calls.append(name)
        self.calls.append(('set_default_sink', name))
        if self.set_gate is not None:
            self.set_gate[0].set()
            self.set_gate[1].wait(2.0)
        if self.set_error is not None:
            raise self.set_error
        if self.on_set is not None:
            self.on_set()
        if not self.set_result or (self.sinks and name not in self.sinks):
            return False
        self.default = name
        return True


def _clock(now=100.0):
    return FakeClock(now)


class PureHelperTests(unittest.TestCase):
    def test_virtual_mic_sink_detection(self):
        self.assertTrue(routing.is_virtual_mic_sink('ds5-mic-dn'))
        self.assertTrue(routing.is_virtual_mic_sink('ds5-mic-dn-extra'))
        self.assertFalse(routing.is_virtual_mic_sink(None))
        self.assertFalse(routing.is_virtual_mic_sink(''))
        self.assertFalse(routing.is_virtual_mic_sink('builtin'))
        self.assertTrue(routing.is_virtual_mic_sink(
            'custom', active_names=('custom',)))
        self.assertTrue(routing.is_virtual_mic_sink(
            'custom2', virtual_names=('custom2',)))

    def test_dualsense_text_and_sink_detection(self):
        for text in ('usb-DualSense-controller', 'DualSense Edge',
                     'alsa_output.054c_0ce6', 'usb-054c-0df2'):
            self.assertTrue(routing.looks_like_dualsense(text), text)
        for text in ('', None, 'builtin', '054c-only', 'hdmi-0ce6'):
            self.assertFalse(routing.looks_like_dualsense(text), repr(text))

        self.assertTrue(routing.is_dualsense_sink('custom-output',
                                                 'custom-output'))
        self.assertFalse(routing.is_dualsense_sink('other', 'custom-output'))
        self.assertFalse(routing.is_dualsense_sink(
            'ds5-mic-dn', 'ds5-mic-dn'))
        self.assertFalse(routing.is_dualsense_sink(
            'custom-mic', 'custom-mic', virtual_names=('custom-mic',)))
        self.assertTrue(routing.is_dualsense_sink('usb-DualSense'))

    def test_select_restore_default_sink(self):
        self.assertEqual(routing.select_restore_default_sink(
            'builtin', 'ds5-mic-dn', ['ds5-mic-dn', 'hdmi']), 'builtin')
        self.assertEqual(routing.select_restore_default_sink(
            '   ', '   ', [' ', 'builtin']), 'builtin')
        self.assertEqual(routing.select_restore_default_sink(
            'prev', 'virtual', (name for name in ('a', 'b'))), 'prev')
        self.assertEqual(routing.select_restore_default_sink(
            '', 'ds5-mic-dn', ['ds5-mic-dn-x', 'other']), 'other')
        self.assertEqual(routing.select_restore_default_sink(
            '', 'ds5-mic-dn', ()), '')

    def test_select_switch_default_sink_ordering(self):
        sinks = ['hdmi-sink', 'pci-sink', 'builtin-sink',
                 'ds-sink', 'ds5-mic-dn']
        self.assertEqual(routing.select_switch_default_sink(sinks),
                         'pci-sink')
        self.assertEqual(routing.select_switch_default_sink(
            sinks, prior='builtin-sink'), 'builtin-sink')
        self.assertEqual(routing.select_switch_default_sink(
            sinks, prior='ds-sink', output_sink='ds-sink'), 'pci-sink')
        self.assertEqual(routing.select_switch_default_sink(
            sinks, prior='ds-sink', allow_dualsense=True,
            output_sink='ds-sink'), 'ds-sink')
        self.assertIsNone(routing.select_switch_default_sink(
            ['ds5-mic-dn', 'ds-sink'], output_sink='ds-sink'))
        self.assertEqual(routing.select_switch_default_sink(
            ['ds5-mic-dn', 'ds-sink'], allow_dualsense=True,
            output_sink='ds-sink'), 'ds-sink')
        self.assertEqual(routing.select_switch_default_sink(
            ['ds5-mic-dn'], allow_dualsense=True,
            output_sink='custom-sink'), 'custom-sink')
        self.assertIsNone(routing.select_switch_default_sink(
            ['ds5-mic-dn'], allow_dualsense=True,
            output_sink='ds5-mic-dn'))
        self.assertEqual(routing.select_switch_default_sink(
            ['  hdmi  ', 'hdmi', 'pci'], allow_dualsense=True), 'pci')
        self.assertEqual(routing.select_switch_default_sink(
            ['custom-v', 'builtin'], allow_dualsense=True,
            active_names=('custom-v',)), 'builtin')

    def test_choose_virtual_target_exact_mic_semantics(self):
        self.assertEqual(routing.choose_virtual_target(
            'gone-sink', 'ds5-mic-dn',
            ['builtin-sink', 'ds5-mic-dn']), 'builtin-sink')
        self.assertEqual(routing.choose_virtual_target(
            'builtin-sink', 'ds5-mic-dn',
            ['builtin-sink', 'ds5-mic-dn']), 'builtin-sink')
        self.assertEqual(routing.choose_virtual_target(
            'usb-DualSense', 'ds5-mic-dn', ['usb-DualSense']),
            'usb-DualSense')
        self.assertEqual(routing.choose_virtual_target(
            'ds5-mic-dn', 'ds5-mic-dn',
            ['ds5-mic-dn', 'builtin-sink']), 'builtin-sink')
        self.assertEqual(routing.choose_virtual_target(
            '  prev  ', 'virtual', []), 'prev')
        self.assertEqual(routing.choose_virtual_target(
            '', 'virtual', [' virtual ', 'other']), 'other')

    def test_resolve_monitor_plan_pure_and_audio_wrapper(self):
        plan = routing.resolve_monitor_plan(
            'ds-sink', 'hdmi-sink', lambda _n: 8)
        self.assertEqual(plan.target, 'hdmi-sink')
        self.assertEqual(plan.channels, 2)
        self.assertIsNone(plan.channel_map)
        self.assertFalse(plan.is_dualsense)

        plan = routing.resolve_monitor_plan(
            'usb-DualSense', 'usb-DualSense', lambda _n: 4)
        self.assertEqual(plan.target, 'usb-DualSense')
        self.assertEqual(plan.channels, 4)
        self.assertEqual(plan.channel_map,
                         routing.DEFAULT_4CH_CHANNEL_MAP)
        self.assertTrue(plan.is_dualsense)

        with self.assertRaises(routing.MonitorPlanError) as ctx:
            routing.resolve_monitor_plan('ds', '', lambda _n: 4)
        self.assertEqual(
            str(ctx.exception), '无法确定默认输出 sink（系统音频监听不可用）')

        with self.assertRaises(routing.MonitorPlanError) as ctx:
            routing.resolve_monitor_plan(
                'usb-DualSense', 'usb-DualSense', lambda _n: 2)
        self.assertEqual(
            str(ctx.exception),
            '无法以 4 声道采集系统监听 usb-DualSense'
            '（检测到 2 声道，拒绝 2 声道下混）')

        # audio.py wraps the same text in AudioError.
        with self.assertRaises(audio.AudioError) as ctx:
            audio.resolve_monitor_plan(
                'usb-DualSense', 'usb-DualSense', lambda _n: 2)
        self.assertEqual(
            str(ctx.exception),
            '无法以 4 声道采集系统监听 usb-DualSense'
            '（检测到 2 声道，拒绝 2 声道下混）')
        wrapped = audio.resolve_monitor_plan(
            'usb-DualSense', 'usb-DualSense', lambda _n: 4)
        self.assertIsInstance(wrapped, audio.MonitorPlan)
        self.assertEqual(audio.DEFAULT_4CH_CHANNEL_MAP,
                         routing.DEFAULT_4CH_CHANNEL_MAP)
        with self.assertRaises(audio.AudioError):
            audio.resolve_monitor_plan('sink', None, lambda _n: 4)

    def test_warning_and_window_constants(self):
        self.assertEqual(routing.WARNING_DUALSENSE,
                         '系统立体声会上混到后声道并与触觉叠加')
        self.assertEqual(routing.WARNING_VIRTUAL_MIC,
                         '默认输出是虚拟麦克风，系统声音会无声')
        self.assertEqual(routing.DEFAULT_SINK_RESTORE_WINDOW, 3.0)
        self.assertEqual(routing.VIRTUAL_RETRY_INTERVAL, 1.0)
        self.assertEqual(routing.ERROR_NO_VIRTUAL_TARGET,
                         '无法恢复默认输出：没有可用的输出设备')


class AdapterTests(unittest.TestCase):
    class _Backend:
        def __init__(self):
            self.default = 'builtin'
            self.sinks = ['builtin', 'ds']
            self.set_result = True

        def default_sink(self):
            return self.default

        def list_sinks(self):
            return self.sinks

        def set_default_sink(self, name):
            if not self.set_result:
                return False
            self.default = name
            return True

    def test_backend_commands_missing_and_callable_behavior(self):
        class Missing:
            pass

        commands = routing.BackendSinkCommands(Missing())
        self.assertEqual(commands.default_sink(), '')
        self.assertEqual(commands.list_sinks(), [])
        self.assertFalse(commands.set_default_sink('x'))

        backend = self._Backend()
        commands = routing.BackendSinkCommands(backend)
        self.assertEqual(commands.default_sink(), 'builtin')
        self.assertEqual(commands.list_sinks(), ['builtin', 'ds'])
        self.assertTrue(commands.set_default_sink('ds'))
        self.assertEqual(backend.default, 'ds')

        backend.set_result = False
        self.assertFalse(commands.set_default_sink('builtin'))

    def test_backend_commands_propagate_exceptions(self):
        class Bad:
            def default_sink(self):
                raise RuntimeError('read boom')

            def list_sinks(self):
                raise RuntimeError('list boom')

            def set_default_sink(self, name):
                raise RuntimeError('set boom')

        commands = routing.BackendSinkCommands(Bad())
        with self.assertRaises(RuntimeError):
            commands.default_sink()
        with self.assertRaises(RuntimeError):
            commands.list_sinks()
        with self.assertRaises(RuntimeError):
            commands.set_default_sink('x')

    def test_audio_module_commands_look_up_dynamically(self):
        commands = routing.AudioModuleSinkCommands()
        with mock.patch.object(audio, 'pactl_default_sink',
                               return_value='builtin') as default_fn, \
                mock.patch.object(audio, 'list_pulse_sinks',
                                  return_value=['builtin']) as list_fn, \
                mock.patch.object(audio, 'set_pulse_default_sink',
                                  return_value=True) as set_fn:
            self.assertEqual(commands.default_sink(), 'builtin')
            self.assertEqual(commands.list_sinks(), ['builtin'])
            self.assertTrue(commands.set_default_sink('builtin'))
        default_fn.assert_called_once_with()
        list_fn.assert_called_once_with()
        set_fn.assert_called_once_with('builtin')

    def test_mic_module_commands_look_up_dynamically(self):
        commands = routing.MicModuleSinkCommands()
        with mock.patch.object(mic_mod, 'pactl_default_sink',
                               return_value='mic-prev') as default_fn, \
                mock.patch.object(mic_mod, 'list_pulse_sinks',
                                  return_value=['mic-prev']) as list_fn, \
                mock.patch.object(mic_mod, 'set_pulse_default_sink',
                                  return_value=True) as set_fn:
            self.assertEqual(commands.default_sink(), 'mic-prev')
            self.assertEqual(commands.list_sinks(), ['mic-prev'])
            self.assertTrue(commands.set_default_sink('mic-prev'))
        default_fn.assert_called_once_with()
        list_fn.assert_called_once_with()
        set_fn.assert_called_once_with('mic-prev')


class BaselineAndGuardTests(unittest.TestCase):
    def test_capture_baseline_only_updates_default_and_normal_baseline(self):
        cfg = routing.AudioRouting(clock=_clock())
        commands = FakeCommands(default='builtin-sink')
        snap = cfg.capture_baseline(commands)
        self.assertTrue(snap.fresh)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertEqual(snap.baseline, 'builtin-sink')
        self.assertEqual(commands.calls, [('default_sink',)])

        ds = cfg.capture_baseline(
            FakeCommands(default='usb-DualSense-controller'))
        self.assertEqual(ds.default_sink, 'usb-DualSense-controller')
        self.assertEqual(ds.baseline, 'builtin-sink')
        self.assertFalse(ds.is_dualsense)

        cfg2 = routing.AudioRouting(clock=_clock())
        virt = cfg2.capture_baseline(
            FakeCommands(default='custom-mic'),
            virtual_names=('custom-mic',))
        self.assertEqual(virt.default_sink, 'custom-mic')
        self.assertEqual(virt.baseline, '')

    def test_capture_baseline_filters_dualsense_virtual_and_exact_output(self):
        for default in ('usb-DualSense-controller', 'alsa_output.054c_0ce6'):
            with self.subTest(default=default):
                cfg = routing.AudioRouting(clock=_clock())
                snap = cfg.capture_baseline(FakeCommands(default=default))
                self.assertEqual(snap.default_sink, default)
                self.assertEqual(snap.baseline, '')
                armed = cfg.activate_output(('dev', 'usb', True))
                self.assertTrue(armed.restore_pending)
                self.assertEqual(armed.restore_prior, '')

        # Exact controller output sink (non-DualSense text) is excluded.
        cfg = routing.AudioRouting(clock=_clock())
        snap = cfg.capture_baseline(FakeCommands(default='ds-sink'),
                                    output_sink='ds-sink')
        self.assertEqual(snap.default_sink, 'ds-sink')
        self.assertEqual(snap.baseline, '')
        armed = cfg.activate_output(('dev', 'usb', True))
        self.assertEqual(armed.restore_prior, '')

        # Stored output sink is used when output_sink is not passed.
        stored = routing.AudioRouting(clock=_clock())
        stored.observe(FakeCommands(default='builtin-sink'),
                       output_sink='ds-sink', wait=True)
        snap = stored.capture_baseline(FakeCommands(default='ds-sink'))
        self.assertEqual(snap.baseline, 'builtin-sink')
        snap = stored.observe(FakeCommands(default='ds-sink',
                                           sinks=['builtin-sink', 'ds-sink']),
                              wait=True)
        self.assertTrue(snap.is_dualsense)
        self.assertEqual(snap.baseline, 'builtin-sink')

        # virtual_names and active claims are never adopted or restored.
        cfg_v = routing.AudioRouting(clock=_clock())
        snap = cfg_v.capture_baseline(
            FakeCommands(default='custom-mic'),
            virtual_names=('custom-mic',))
        self.assertEqual(snap.default_sink, 'custom-mic')
        self.assertEqual(snap.baseline, '')
        self.assertEqual(
            cfg_v.activate_output(('dev', 'usb', True)).restore_prior, '')

        cfg_c = routing.AudioRouting(clock=_clock())
        cfg_c.capture_baseline(FakeCommands(default='custom-mic'))
        cfg_c.claim_virtual_sink('custom-mic', 'builtin-sink')
        self.assertEqual(
            cfg_c.activate_output(('dev', 'usb', True)).restore_prior, '')

        cfg_ds = routing.AudioRouting(clock=_clock())
        cfg_ds._baseline = 'usb-DualSense'
        self.assertEqual(
            cfg_ds.activate_output(('dev', 'usb', True)).restore_prior, '')

    def test_capture_baseline_empty_and_error_leave_state(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        snap = cfg.capture_baseline(FakeCommands(default=''))
        self.assertTrue(snap.fresh)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertEqual(snap.baseline, 'builtin-sink')

        err = cfg.capture_baseline(
            FakeCommands(default='x', default_error=RuntimeError('boom')))
        self.assertTrue(err.fresh)
        self.assertEqual(err.default_sink, 'builtin-sink')
        self.assertEqual(err.baseline, 'builtin-sink')

    def test_capture_baseline_busy_wait_false_skips_io(self):
        cfg = routing.AudioRouting(clock=_clock())
        gate = (threading.Event(), threading.Event())
        commands = FakeCommands(default='builtin-sink')
        commands.default_gate = gate
        thread = threading.Thread(
            target=cfg.observe, args=(commands,), kwargs={'wait': True},
            daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        try:
            snap = cfg.capture_baseline(FakeCommands(default='other'),
                                        wait=False)
            self.assertFalse(snap.fresh)
            self.assertEqual(snap.default_sink, '')
            self.assertEqual(snap.baseline, '')
        finally:
            gate[1].set()
            thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())

    def test_activate_output_arm_guard_and_manual(self):
        clock = _clock(200.0)
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        snap = cfg.activate_output(('dev0', 'usb', True))
        self.assertFalse(snap.fresh)
        self.assertTrue(snap.restore_pending)
        self.assertEqual(snap.restore_prior, 'builtin-sink')
        self.assertEqual(snap.restore_deadline, 203.0)
        self.assertEqual(snap.default_sink, 'builtin-sink')  # five keys kept

        clock.advance(1.0)
        snap = cfg.activate_output(('dev0', 'usb', True))
        self.assertEqual(snap.restore_deadline, 203.0)

        snap = cfg.activate_output(('dev1', 'usb', True))
        self.assertEqual(snap.restore_deadline, 204.0)

        # Baseline matching a custom controller output is not restorable.
        cfg2 = routing.AudioRouting(clock=clock)
        cfg2.capture_baseline(FakeCommands(default='custom-out'))
        snap = cfg2.activate_output(('dev', 'usb', True),
                                    output_sink='custom-out')
        self.assertTrue(snap.restore_pending)
        self.assertEqual(snap.restore_prior, '')

        # Manual DualSense choice clears pending on a new device key.
        clock2 = _clock(10.0)
        cfg3 = routing.AudioRouting(clock=clock2)
        cfg3.observe(FakeCommands(default='usb-DualSense',
                                  sinks=['builtin-sink', 'usb-DualSense']),
                     wait=True)
        self.assertTrue(cfg3.snapshot().manual_dualsense)
        snap = cfg3.activate_output(('b', 'usb', True))
        self.assertFalse(snap.restore_pending)
        self.assertEqual(snap.restore_prior, '')
        self.assertEqual(snap.restore_deadline, 0.0)

    def test_deactivate_preserves_baseline_manual_and_claims(self):
        clock = _clock()
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        token = cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        cfg.activate_output(('dev', 'usb', True))
        snap = cfg.deactivate_output()
        self.assertFalse(snap.fresh)
        self.assertEqual(snap.default_sink, '')
        self.assertFalse(snap.is_dualsense)
        self.assertIsNone(snap.warning)
        self.assertFalse(snap.restored)
        self.assertFalse(snap.can_switch)
        self.assertIsNone(snap.switch_target)
        self.assertFalse(snap.restore_pending)
        self.assertEqual(snap.restore_deadline, 0.0)
        self.assertEqual(snap.restore_prior, '')
        self.assertEqual(snap.baseline, 'builtin-sink')
        self.assertFalse(snap.manual_dualsense)
        self.assertEqual(snap.active_claim_names, ('ds5-mic-dn',))
        self.assertEqual(cfg.mic_error('ds5-mic-dn'), None)
        self.assertEqual(cfg.virtual_target('ds5-mic-dn'), '')
        self.assertEqual(token, 1)

        # Manual DualSense choice is preserved while pending is cleared.
        cfg2 = routing.AudioRouting(clock=clock)
        cfg2.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg2.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        cfg2.observe(FakeCommands(default='usb-DualSense',
                                  sinks=['builtin-sink', 'usb-DualSense']),
                     wait=True)
        self.assertTrue(cfg2.snapshot().manual_dualsense)
        snap2 = cfg2.deactivate_output()
        self.assertTrue(snap2.manual_dualsense)
        self.assertEqual(snap2.baseline, 'builtin-sink')
        self.assertFalse(snap2.restore_pending)
        self.assertEqual(snap2.active_claim_names, ('ds5-mic-dn',))

    def test_output_sink_argument_sentinel_clears_and_preserves_stored(self):
        def configured():
            cfg = routing.AudioRouting(clock=_clock())
            cfg.capture_baseline(FakeCommands(default='builtin-sink'),
                                 output_sink='ds-sink')
            self.assertEqual(cfg._output_sink, 'ds-sink')
            cfg.claim_virtual_sink('v1', 'builtin-sink')
            return cfg

        # Omitted output_sink reuses the stored value on every entry point.
        cfg = configured()
        cfg.activate_output(('dev', 'usb', True))
        self.assertEqual(cfg._output_sink, 'ds-sink')
        cfg.observe(FakeCommands(default='builtin-sink',
                                 sinks=['builtin-sink']), wait=True)
        self.assertEqual(cfg._output_sink, 'ds-sink')
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        self.assertEqual(cfg._output_sink, 'ds-sink')
        cfg.switch_default(FakeCommands(default='builtin-sink',
                                        sinks=['builtin-sink']))
        self.assertEqual(cfg._output_sink, 'ds-sink')
        cfg.ensure_virtual_sink(
            FakeCommands(default='builtin-sink', sinks=['builtin-sink']),
            'v1', wait=True)
        self.assertEqual(cfg._output_sink, 'ds-sink')

        # Explicit None and '' clear the stored value instead.
        for value in (None, ''):
            with self.subTest(output_sink=value):
                calls = (
                    ('capture_baseline', lambda c: c.capture_baseline(
                        FakeCommands(default='builtin-sink'),
                        output_sink=value)),
                    ('activate_output', lambda c: c.activate_output(
                        ('dev', 'usb', True), output_sink=value)),
                    ('observe', lambda c: c.observe(
                        FakeCommands(default='builtin-sink',
                                     sinks=['builtin-sink']),
                        output_sink=value, wait=True)),
                    ('switch_default', lambda c: c.switch_default(
                        FakeCommands(default='builtin-sink',
                                     sinks=['builtin-sink']),
                        output_sink=value)),
                    ('ensure_virtual_sink', lambda c: c.ensure_virtual_sink(
                        FakeCommands(default='builtin-sink',
                                     sinks=['builtin-sink']),
                        'v1', output_sink=value, wait=True)),
                )
                for label, call in calls:
                    with self.subTest(method=label):
                        target = configured()
                        call(target)
                        self.assertEqual(target._output_sink, '')

        # Clearing removes the exact-output-sink DualSense classification.
        cleared = configured()
        snap = cleared.observe(
            FakeCommands(default='ds-sink', sinks=['builtin-sink', 'ds-sink']),
            output_sink=None, wait=True)
        self.assertFalse(snap.is_dualsense)

        # deactivate_output also clears the stored output sink.
        deactivated = configured()
        deactivated.deactivate_output()
        self.assertEqual(deactivated._output_sink, '')

    def test_reset_status_fields_only_clears_published_five(self):
        clock = _clock()
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        cfg.activate_output(('dev', 'usb', True))
        cfg.observe(FakeCommands(default='ds5-mic-dn',
                                 sinks=['builtin-sink', 'ds5-mic-dn']),
                    wait=True)
        before = cfg.snapshot()
        self.assertEqual(before.default_sink, 'builtin-sink')
        self.assertTrue(before.restored)
        snap = cfg.reset_status_fields()
        self.assertFalse(snap.fresh)
        self.assertEqual(snap.default_sink, '')
        self.assertFalse(snap.is_dualsense)
        self.assertIsNone(snap.warning)
        self.assertFalse(snap.restored)
        self.assertFalse(snap.can_switch)
        self.assertIsNone(snap.switch_target)
        self.assertEqual(snap.baseline, before.baseline)
        self.assertEqual(snap.manual_dualsense, before.manual_dualsense)
        self.assertEqual(snap.restore_pending, before.restore_pending)
        self.assertEqual(snap.restore_deadline, before.restore_deadline)
        self.assertEqual(snap.restore_prior, before.restore_prior)
        self.assertEqual(snap.active_claim_names, before.active_claim_names)


class ObserveTests(unittest.TestCase):
    def test_observe_op_busy_wait_false_returns_stale_snapshot(self):
        cfg = routing.AudioRouting(clock=_clock())
        gate = (threading.Event(), threading.Event())
        slow = FakeCommands(default='builtin-sink')
        slow.default_gate = gate
        thread = threading.Thread(
            target=cfg.observe, args=(slow,), kwargs={'wait': True},
            daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        fast = FakeCommands(default='ds5-mic-dn')
        try:
            snap = cfg.observe(fast, wait=False)
            self.assertFalse(snap.fresh)
            self.assertEqual(fast.default_calls, 0)
            self.assertEqual(snap.default_sink, '')
        finally:
            gate[1].set()
            thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())

    def test_read_only_accessors_do_not_block_on_inflight_pactl(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        gate = (threading.Event(), threading.Event())
        slow = FakeCommands(default='builtin-sink')
        slow.default_gate = gate
        thread = threading.Thread(
            target=cfg.observe, args=(slow,), kwargs={'wait': True},
            daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        try:
            start = time.monotonic()
            cfg.snapshot()
            cfg.mic_error('ds5-mic-dn')
            cfg.virtual_target('ds5-mic-dn')
            cfg.active_claim_names()
            cfg.current_default(FakeCommands(default='hdmi'))
            self.assertLess(time.monotonic() - start, 0.5)
        finally:
            gate[1].set()
            thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())

    def test_observe_normal_updates_baseline_and_claims_without_list(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.claim_virtual_sink('ds5-mic-dn', 'old')
        cfg._set_claim_error('ds5-mic-dn', 'old error')
        commands = FakeCommands(default='hdmi-sink',
                                sinks=['hdmi-sink', 'ds5-mic-dn'])
        snap = cfg.observe(commands, wait=True)
        self.assertTrue(snap.fresh)
        self.assertEqual(commands.calls, [('default_sink',)])
        self.assertEqual(snap.default_sink, 'hdmi-sink')
        self.assertEqual(snap.baseline, 'hdmi-sink')
        self.assertFalse(snap.manual_dualsense)
        self.assertIsNone(snap.warning)
        self.assertFalse(snap.restored)
        self.assertFalse(snap.can_switch)
        self.assertEqual(cfg.virtual_target('ds5-mic-dn'), 'hdmi-sink')
        self.assertEqual(cfg.mic_error('ds5-mic-dn'), 'old error')

    def test_observe_empty_and_read_error_reset_five_keys(self):
        clock = _clock()
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn')
        cfg._set_claim_error('ds5-mic-dn', 'mic error')
        cfg.activate_output(('dev', 'usb', True))
        clock.advance(4.0)  # pending window expired
        commands = FakeCommands(default='', default_error=RuntimeError('x'))
        snap = cfg.observe(commands, wait=True)
        self.assertTrue(snap.fresh)
        self.assertEqual(snap.default_sink, '')
        self.assertFalse(snap.is_dualsense)
        self.assertIsNone(snap.warning)
        self.assertFalse(snap.restored)
        self.assertFalse(snap.can_switch)
        self.assertFalse(snap.restore_pending)
        self.assertEqual(cfg.mic_error('ds5-mic-dn'), 'mic error')
        self.assertEqual(snap.baseline, 'builtin-sink')

    def test_observe_ds_manual_warning_and_pending_restore(self):
        clock = _clock(100.0)
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.activate_output(('dev', 'usb', True))
        commands = FakeCommands(default='usb-DualSense',
                                sinks=['builtin-sink', 'usb-DualSense'])
        snap = cfg.observe(commands, wait=True)
        self.assertTrue(snap.fresh)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertFalse(snap.is_dualsense)
        self.assertIsNone(snap.warning)
        self.assertTrue(snap.restored)
        self.assertFalse(snap.can_switch)
        self.assertFalse(snap.restore_pending)
        self.assertFalse(snap.manual_dualsense)
        self.assertEqual(commands.default, 'builtin-sink')

        # No pending: manual choice, warning, switch target computed.
        cfg2 = routing.AudioRouting(clock=clock)
        commands2 = FakeCommands(default='usb-DualSense',
                                 sinks=['builtin-sink', 'usb-DualSense'])
        snap = cfg2.observe(commands2, wait=True)
        self.assertEqual(snap.default_sink, 'usb-DualSense')
        self.assertTrue(snap.is_dualsense)
        self.assertEqual(snap.warning, routing.WARNING_DUALSENSE)
        self.assertFalse(snap.restored)
        self.assertTrue(snap.can_switch)
        self.assertEqual(snap.switch_target, 'builtin-sink')
        self.assertTrue(snap.manual_dualsense)
        self.assertEqual(commands2.set_calls, [])

    def test_observe_ds_expired_window_and_failed_restore(self):
        clock = _clock(100.0)
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.activate_output(('dev', 'usb', True))
        clock.advance(4.0)
        commands = FakeCommands(default='usb-DualSense',
                                sinks=['builtin-sink', 'usb-DualSense'])
        snap = cfg.observe(commands, wait=True)
        self.assertEqual(snap.default_sink, 'usb-DualSense')
        self.assertEqual(commands.set_calls, [])
        self.assertTrue(snap.manual_dualsense)
        self.assertFalse(snap.restore_pending)
        self.assertTrue(snap.can_switch)

        cfg2 = routing.AudioRouting(clock=_clock())
        cfg2.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg2.activate_output(('dev', 'usb', True))
        failing = FakeCommands(default='usb-DualSense',
                               sinks=['builtin-sink', 'usb-DualSense'],
                               set_result=False)
        snap = cfg2.observe(failing, wait=True)
        self.assertEqual(failing.set_calls, ['builtin-sink'])
        self.assertEqual(snap.default_sink, 'usb-DualSense')
        self.assertTrue(snap.manual_dualsense)
        self.assertFalse(snap.restore_pending)
        self.assertTrue(snap.can_switch)
        self.assertEqual(snap.warning, routing.WARNING_DUALSENSE)

    def test_observe_unclaimed_virtual_restores_baseline(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn',
                                       'ds-sink'])
        snap = cfg.observe(commands, wait=True)
        self.assertTrue(snap.fresh)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertFalse(snap.is_dualsense)
        self.assertIsNone(snap.warning)
        self.assertTrue(snap.restored)
        self.assertFalse(snap.can_switch)
        self.assertEqual(commands.set_calls, ['builtin-sink'])
        self.assertEqual(cfg.mic_error(), None)

    def test_observe_unclaimed_virtual_warning_and_switch_fallback(self):
        cfg = routing.AudioRouting(clock=_clock())
        commands = FakeCommands(default='custom-mic',
                                sinks=['custom-mic', 'usb-DualSense'])
        snap = cfg.observe(commands, virtual_names=('custom-mic',), wait=True)
        self.assertEqual(snap.default_sink, 'custom-mic')
        self.assertFalse(snap.is_dualsense)
        self.assertEqual(snap.warning, routing.WARNING_VIRTUAL_MIC)
        self.assertFalse(snap.restored)
        self.assertTrue(snap.can_switch)
        self.assertEqual(snap.switch_target, 'usb-DualSense')
        self.assertEqual(commands.set_calls, [])

    def test_observe_unclaimed_virtual_skips_ds_baseline(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        # Even a manually injected DS baseline is excluded for this path.
        cfg._baseline = 'usb-DualSense'
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn',
                                       'usb-DualSense'])
        snap = cfg.observe(commands, wait=True)
        self.assertEqual(commands.set_calls, [])
        self.assertEqual(snap.default_sink, 'ds5-mic-dn')
        self.assertEqual(snap.warning, routing.WARNING_VIRTUAL_MIC)
        self.assertTrue(snap.can_switch)
        self.assertEqual(snap.switch_target, 'usb-DualSense')

    def test_observe_claim_path_success_attempts_every_call(self):
        clock = _clock(50.0)
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn'])
        snap = cfg.observe(commands, wait=True)
        self.assertTrue(snap.fresh)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertTrue(snap.restored)
        self.assertFalse(snap.is_dualsense)
        self.assertIsNone(snap.warning)
        self.assertEqual(snap.baseline, 'builtin-sink')
        self.assertEqual(snap.active_claim_names, ('ds5-mic-dn',))
        self.assertEqual(commands.set_calls, ['builtin-sink'])
        self.assertEqual(cfg.mic_error('ds5-mic-dn'), None)
        self.assertEqual(cfg.virtual_target('ds5-mic-dn'), 'builtin-sink')

        # Within the Mic ensure retry interval observe still attempts restore.
        commands.default = 'ds5-mic-dn'
        clock.advance(0.2)
        snap = cfg.observe(commands, wait=True)
        self.assertTrue(snap.fresh)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertTrue(snap.restored)
        self.assertEqual(commands.set_calls,
                         ['builtin-sink', 'builtin-sink'])

    def test_observe_claim_ignores_retry_at_and_failure_can_switch(self):
        clock = _clock(50.0)
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn'])
        self.assertTrue(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=True, wait=True))
        clock.advance(0.2)  # still inside the 1s ensure retry interval
        failing = FakeCommands(
            default='ds5-mic-dn',
            sinks=['builtin-sink', 'ds5-mic-dn'], set_result=False)
        snap = cfg.observe(failing, wait=True)
        self.assertTrue(snap.fresh)
        self.assertEqual(failing.set_calls, ['builtin-sink'])
        self.assertEqual(snap.default_sink, 'ds5-mic-dn')
        self.assertTrue(snap.is_dualsense is False)
        self.assertEqual(snap.warning, routing.WARNING_VIRTUAL_MIC)
        self.assertFalse(snap.restored)
        self.assertTrue(snap.can_switch)
        self.assertEqual(snap.switch_target, 'builtin-sink')
        self.assertEqual(cfg.mic_error('ds5-mic-dn'),
                         '恢复默认输出失败: builtin-sink')
        # Only ensure(force=False) is throttled by retry_at.
        throttled = FakeCommands(
            default='ds5-mic-dn',
            sinks=['builtin-sink', 'ds5-mic-dn'])
        self.assertFalse(cfg.ensure_virtual_sink(
            throttled, 'ds5-mic-dn', force=False, wait=True))
        self.assertEqual(throttled.default_calls, 0)
        self.assertTrue(cfg.ensure_virtual_sink(
            throttled, 'ds5-mic-dn', force=True, wait=True))
        self.assertEqual(throttled.default_calls, 1)

    def test_observe_claim_success_refreshes_ensure_retry_at(self):
        clock = _clock(50.0)
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn'])
        self.assertTrue(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=True, wait=True))
        clock.advance(1.5)  # ensure retry window elapsed
        resume = FakeCommands(default='ds5-mic-dn',
                              sinks=['builtin-sink', 'ds5-mic-dn'])
        snap = cfg.observe(resume, wait=True)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertTrue(snap.restored)
        self.assertEqual(resume.set_calls, ['builtin-sink'])
        # observe success set retry_at=now+1.0 for subsequent Mic ensure.
        throttled = FakeCommands(default='ds5-mic-dn',
                                 sinks=['builtin-sink', 'ds5-mic-dn'])
        self.assertFalse(cfg.ensure_virtual_sink(
            throttled, 'ds5-mic-dn', force=False, wait=True))
        self.assertEqual(throttled.default_calls, 0)
        clock.advance(1.0)
        self.assertTrue(cfg.ensure_virtual_sink(
            throttled, 'ds5-mic-dn', force=False, wait=True))
        self.assertEqual(throttled.default_calls, 1)

    def test_observe_claim_success_retry_at_uses_post_io_clock(self):
        clock = _clock(10.0)
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn'])
        commands.on_set = lambda: clock.advance(1.2)
        snap = cfg.observe(commands, wait=True)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertTrue(snap.restored)
        # Commit time (post-SET) is 11.2, so retry_at is 12.2, not 11.0.
        second = FakeCommands(default='ds5-mic-dn',
                              sinks=['builtin-sink', 'ds5-mic-dn'])
        clock.advance(0.5)  # 11.7: pre-IO retry_at would already be expired
        self.assertFalse(cfg.ensure_virtual_sink(
            second, 'ds5-mic-dn', force=False, wait=True))
        self.assertEqual(second.default_calls, 0)
        clock.advance(0.5)  # 12.2
        self.assertTrue(cfg.ensure_virtual_sink(
            second, 'ds5-mic-dn', force=False, wait=True))
        self.assertEqual(second.default_calls, 1)

    def test_observe_claim_failure_can_switch_uses_effective_output_sink(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.activate_output(('dev', 'usb', True), output_sink='ds-sink')
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['ds-sink', 'hdmi-sink'],
                                set_result=False)
        snap = cfg.observe(commands, wait=True)
        self.assertEqual(commands.set_calls, ['ds-sink'])
        self.assertEqual(snap.default_sink, 'ds5-mic-dn')
        self.assertEqual(snap.warning, routing.WARNING_VIRTUAL_MIC)
        self.assertFalse(snap.restored)
        self.assertTrue(snap.can_switch)
        # ds-sink is classified as DualSense via the stored output sink.
        self.assertEqual(snap.switch_target, 'hdmi-sink')
        self.assertEqual(cfg.mic_error('ds5-mic-dn'),
                         '恢复默认输出失败: ds-sink')

    def test_observe_read_io_clock_advance_expires_pending(self):
        clock = _clock(0.0)
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.activate_output(('dev', 'usb', True))  # deadline 3.0
        clock.advance(2.9)
        commands = FakeCommands(default='usb-DualSense',
                                sinks=['builtin-sink', 'usb-DualSense'])
        commands.on_default = lambda: clock.advance(0.2)  # 2.9 -> 3.1
        snap = cfg.observe(commands, wait=True)
        self.assertTrue(snap.fresh)
        self.assertEqual(commands.set_calls, [])
        self.assertEqual(snap.default_sink, 'usb-DualSense')
        self.assertTrue(snap.is_dualsense)
        self.assertEqual(snap.warning, routing.WARNING_DUALSENSE)
        self.assertFalse(snap.restored)
        self.assertFalse(snap.restore_pending)
        self.assertTrue(snap.manual_dualsense)
        self.assertTrue(snap.can_switch)
        self.assertEqual(snap.baseline, 'builtin-sink')

    def test_observe_claim_path_ds_target_semantics(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn',
                                       'usb-DualSense'])
        snap = cfg.observe(commands, wait=True)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertEqual(snap.baseline, 'builtin-sink')

        cfg2 = routing.AudioRouting(clock=_clock())
        cfg2.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg2.claim_virtual_sink('ds5-mic-dn', 'usb-DualSense')
        snap = cfg2.observe(
            FakeCommands(default='ds5-mic-dn',
                         sinks=['builtin-sink', 'ds5-mic-dn',
                                'usb-DualSense']),
            wait=True)
        self.assertEqual(snap.default_sink, 'usb-DualSense')
        self.assertTrue(snap.is_dualsense)
        self.assertEqual(snap.warning, routing.WARNING_DUALSENSE)
        self.assertFalse(snap.restored)
        self.assertTrue(snap.can_switch)
        self.assertEqual(snap.switch_target, 'builtin-sink')
        self.assertTrue(snap.manual_dualsense)
        self.assertEqual(snap.baseline, 'builtin-sink')
        self.assertEqual(cfg2.mic_error('ds5-mic-dn'), None)

    def test_observe_claim_path_failures_and_error_texts(self):
        # No candidate output.
        cfg = routing.AudioRouting(clock=_clock())
        cfg.claim_virtual_sink('ds5-mic-dn', 'gone')
        snap = cfg.observe(
            FakeCommands(default='ds5-mic-dn', sinks=['ds5-mic-dn']),
            wait=True)
        self.assertEqual(cfg.mic_error('ds5-mic-dn'),
                         '无法恢复默认输出：没有可用的输出设备')
        self.assertEqual(snap.default_sink, 'ds5-mic-dn')
        self.assertFalse(snap.is_dualsense)
        self.assertEqual(snap.warning, routing.WARNING_VIRTUAL_MIC)
        self.assertFalse(snap.restored)
        self.assertFalse(snap.can_switch)
        self.assertEqual(snap.virtual_error,
                         '无法恢复默认输出：没有可用的输出设备')

        # set returns False.
        cfg2 = routing.AudioRouting(clock=_clock())
        cfg2.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn'],
                                set_result=False)
        snap = cfg2.observe(commands, wait=True)
        self.assertEqual(cfg2.mic_error('ds5-mic-dn'),
                         '恢复默认输出失败: builtin-sink')
        self.assertEqual(cfg2.virtual_target('ds5-mic-dn'), 'builtin-sink')
        self.assertTrue(snap.can_switch)

        # set raises an exception.
        cfg3 = routing.AudioRouting(clock=_clock())
        cfg3.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands3 = FakeCommands(default='ds5-mic-dn',
                                 sinks=['builtin-sink', 'ds5-mic-dn'],
                                 set_error=RuntimeError('denied'))
        cfg3.observe(commands3, wait=True)
        self.assertEqual(cfg3.mic_error('ds5-mic-dn'),
                         '恢复默认输出失败: builtin-sink: denied')

        # list_sinks raises: treated as [] and previous is still attempted.
        cfg4 = routing.AudioRouting(clock=_clock())
        cfg4.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands4 = FakeCommands(default='ds5-mic-dn',
                                 list_error=RuntimeError('pactl gone'))
        snap4 = cfg4.observe(commands4, wait=True)
        self.assertEqual(commands4.set_calls, ['builtin-sink'])
        self.assertEqual(snap4.default_sink, 'builtin-sink')
        self.assertTrue(snap4.restored)
        self.assertIsNone(cfg4.mic_error('ds5-mic-dn'))

        # list_sinks raises and set fails: only the set error is recorded.
        cfg5 = routing.AudioRouting(clock=_clock())
        cfg5.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands5 = FakeCommands(default='ds5-mic-dn',
                                 list_error=RuntimeError('pactl gone'),
                                 set_result=False)
        snap5 = cfg5.observe(commands5, wait=True)
        self.assertEqual(commands5.set_calls, ['builtin-sink'])
        self.assertEqual(snap5.warning, routing.WARNING_VIRTUAL_MIC)
        self.assertEqual(cfg5.mic_error('ds5-mic-dn'),
                         '恢复默认输出失败: builtin-sink')

    def test_observe_claim_release_and_replace_during_io_abort(self):
        # Release while set is blocked: no commit, fresh=False.
        cfg = routing.AudioRouting(clock=_clock())
        token = cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        gate = (threading.Event(), threading.Event())
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn'])
        commands.set_gate = gate
        results = []

        def run():
            results.append(cfg.observe(commands, wait=True))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        cfg.release_virtual_sink('ds5-mic-dn', token)
        gate[1].set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        snap = results[0]
        self.assertFalse(snap.fresh)
        self.assertEqual(snap.default_sink, '')
        self.assertIsNone(cfg.mic_error('ds5-mic-dn'))
        self.assertEqual(cfg.virtual_target('ds5-mic-dn'), '')
        self.assertFalse(snap.restored)

        # Replace claim token while set is blocked: also abort.
        cfg2 = routing.AudioRouting(clock=_clock())
        old = cfg2.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        gate2 = (threading.Event(), threading.Event())
        commands2 = FakeCommands(default='ds5-mic-dn',
                                 sinks=['builtin-sink', 'ds5-mic-dn'])
        commands2.set_gate = gate2
        results2 = []

        def run2():
            results2.append(cfg2.observe(commands2, wait=True))

        thread2 = threading.Thread(target=run2, daemon=True)
        thread2.start()
        self.assertTrue(gate2[0].wait(1.0))
        new_token = cfg2.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        self.assertNotEqual(old, new_token)
        gate2[1].set()
        thread2.join(timeout=2.0)
        self.assertFalse(thread2.is_alive())
        self.assertFalse(results2[0].fresh)
        self.assertEqual(cfg2.virtual_target('ds5-mic-dn'), '')
        self.assertFalse(results2[0].restored)

    def test_observe_epoch_reset_during_io_aborts(self):
        cfg = routing.AudioRouting(clock=_clock())
        gate = (threading.Event(), threading.Event())
        commands = FakeCommands(default='builtin-sink')
        commands.default_gate = gate
        results = []

        def run():
            results.append(cfg.observe(commands, wait=True))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        cfg.reset_status_fields()
        gate[1].set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertFalse(results[0].fresh)
        self.assertEqual(cfg.snapshot().default_sink, '')
        self.assertEqual(cfg.snapshot().baseline, '')

    def test_observe_released_claim_falls_back_to_unclaimed_policy(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        token = cfg.claim_virtual_sink('custom-mic', 'builtin-sink')
        cfg.release_virtual_sink('custom-mic', token)
        commands = FakeCommands(default='custom-mic',
                                sinks=['builtin-sink', 'custom-mic'])
        snap = cfg.observe(commands, virtual_names=('custom-mic',), wait=True)
        self.assertTrue(snap.fresh)
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertTrue(snap.restored)
        self.assertEqual(commands.set_calls, ['builtin-sink'])


class EnsureAndClaimTests(unittest.TestCase):
    def test_claim_lookup_multi_and_release_semantics(self):
        cfg = routing.AudioRouting(clock=_clock())
        t1 = cfg.claim_virtual_sink('v1', 'a')
        t2 = cfg.claim_virtual_sink('v2', 'b')
        self.assertEqual(cfg.active_claim_names(), ('v1', 'v2'))
        cfg._set_claim_error('v1', 'e1')
        cfg._set_claim_error('v2', 'e2')
        self.assertIsNone(cfg.mic_error())
        self.assertEqual(cfg.virtual_target(), '')
        self.assertEqual(cfg.mic_error('v1'), 'e1')
        self.assertEqual(cfg.mic_error('v2'), 'e2')
        self.assertEqual(cfg.virtual_target('v1'), '')
        # Snapshot is not specific before any claim observation/release.
        snap = cfg.snapshot()
        self.assertIsNone(snap.virtual_error)
        self.assertEqual(snap.virtual_target, '')

        # Wrong token is a no-op; release retains error/target.
        cfg.release_virtual_sink('v2', t1)
        self.assertEqual(cfg.active_claim_names(), ('v1', 'v2'))
        cfg.release_virtual_sink('v2', t2)
        self.assertEqual(cfg.active_claim_names(), ('v1',))
        self.assertEqual(cfg.mic_error('v2'), 'e2')
        self.assertEqual(cfg.virtual_target('v2'), '')
        snap = cfg.snapshot()
        self.assertEqual(snap.virtual_error, 'e2')
        cfg.release_virtual_sink('v2', t2)  # idempotent
        self.assertEqual(cfg.mic_error('v2'), 'e2')
        # Single retained inactive claim resolves via name=None.
        cfg2 = routing.AudioRouting(clock=_clock())
        token = cfg2.claim_virtual_sink('only', 'x')
        cfg2._set_claim_error('only', 'kept')
        cfg2.release_virtual_sink('only', token)
        self.assertEqual(cfg2.mic_error(), 'kept')
        self.assertEqual(cfg2.virtual_target(), '')
        self.assertEqual(cfg2.active_claim_names(), ())
        snap = cfg2.snapshot()
        self.assertEqual(snap.virtual_error, 'kept')
        self.assertEqual(snap.virtual_target, '')

    def test_ensure_missing_inactive_and_busy(self):
        cfg = routing.AudioRouting(clock=_clock())
        commands = FakeCommands(default='builtin-sink')
        self.assertFalse(cfg.ensure_virtual_sink(commands, ''))
        self.assertFalse(cfg.ensure_virtual_sink(commands, 'missing'))
        self.assertEqual(commands.calls, [])
        token = cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        cfg.release_virtual_sink('ds5-mic-dn', token)
        self.assertFalse(cfg.ensure_virtual_sink(commands, 'ds5-mic-dn'))
        self.assertEqual(commands.calls, [])

        # wait=False skips while another operation holds the op lock.
        gate = (threading.Event(), threading.Event())
        slow = FakeCommands(default='builtin-sink')
        slow.default_gate = gate
        thread = threading.Thread(
            target=cfg.observe, args=(slow,), kwargs={'wait': True},
            daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        token2 = cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        try:
            self.assertFalse(cfg.ensure_virtual_sink(
                FakeCommands(default='ds5-mic-dn'), 'ds5-mic-dn',
                force=True, wait=False))
        finally:
            gate[1].set()
            thread.join(timeout=2.0)
        self.assertTrue(token2)

    def test_ensure_success_normal_ds_and_error_table(self):
        clock = _clock(10.0)
        cfg = routing.AudioRouting(clock=clock)
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn'])
        self.assertTrue(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=True, wait=True))
        snap = cfg.snapshot()
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertFalse(snap.is_dualsense)
        self.assertIsNone(snap.warning)
        self.assertTrue(snap.restored)
        self.assertFalse(snap.can_switch)
        self.assertFalse(snap.manual_dualsense)
        self.assertEqual(snap.baseline, 'builtin-sink')
        self.assertEqual(cfg.virtual_target('ds5-mic-dn'), 'builtin-sink')
        self.assertIsNone(cfg.mic_error('ds5-mic-dn'))

        # DS target returns True and follows DS publication semantics.
        cfg_ds = routing.AudioRouting(clock=_clock())
        cfg_ds.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg_ds.claim_virtual_sink('ds5-mic-dn', 'usb-DualSense')
        commands_ds = FakeCommands(
            default='ds5-mic-dn',
            sinks=['builtin-sink', 'ds5-mic-dn', 'usb-DualSense'])
        self.assertTrue(cfg_ds.ensure_virtual_sink(
            commands_ds, 'ds5-mic-dn', force=True, wait=True))
        snap = cfg_ds.snapshot()
        self.assertEqual(snap.default_sink, 'usb-DualSense')
        self.assertTrue(snap.is_dualsense)
        self.assertEqual(snap.warning, routing.WARNING_DUALSENSE)
        self.assertFalse(snap.restored)
        self.assertTrue(snap.can_switch)
        self.assertEqual(snap.switch_target, 'builtin-sink')
        self.assertTrue(snap.manual_dualsense)
        self.assertEqual(snap.baseline, 'builtin-sink')
        self.assertIsNone(cfg_ds.mic_error('ds5-mic-dn'))
        self.assertEqual(cfg_ds.virtual_target('ds5-mic-dn'),
                         'usb-DualSense')

        # Error table: no target / set false / set exception / outer.
        cases = [
            (FakeCommands(default='ds5-mic-dn', sinks=['ds5-mic-dn']),
             '无法恢复默认输出：没有可用的输出设备'),
            (FakeCommands(default='ds5-mic-dn',
                          sinks=['builtin-sink', 'ds5-mic-dn'],
                          set_result=False),
             '恢复默认输出失败: builtin-sink'),
            (FakeCommands(default='ds5-mic-dn',
                          sinks=['builtin-sink', 'ds5-mic-dn'],
                          set_error=RuntimeError('denied')),
             '恢复默认输出失败: builtin-sink: denied'),
        ]
        for cmds, expected in cases:
            with self.subTest(expected=expected):
                r = routing.AudioRouting(clock=_clock())
                r.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
                self.assertFalse(r.ensure_virtual_sink(
                    cmds, 'ds5-mic-dn', force=True, wait=True))
                self.assertEqual(r.mic_error('ds5-mic-dn'), expected)

    def test_ensure_list_and_default_read_failures_do_not_write_errors(self):
        # list_sinks raises: treated as [] and previous is still restored.
        cfg = routing.AudioRouting(clock=_clock())
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn',
                                list_error=RuntimeError('pactl gone'))
        self.assertTrue(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=True, wait=True))
        self.assertEqual(commands.set_calls, ['builtin-sink'])
        self.assertIsNone(cfg.mic_error('ds5-mic-dn'))
        snap = cfg.snapshot()
        self.assertEqual(snap.default_sink, 'builtin-sink')
        self.assertTrue(snap.restored)
        self.assertEqual(snap.baseline, 'builtin-sink')

        # list_sinks raises and set fails: only the set error is recorded.
        cfg2 = routing.AudioRouting(clock=_clock())
        cfg2.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands2 = FakeCommands(default='ds5-mic-dn',
                                 list_error=RuntimeError('pactl gone'),
                                 set_result=False)
        self.assertFalse(cfg2.ensure_virtual_sink(
            commands2, 'ds5-mic-dn', force=True, wait=True))
        self.assertEqual(commands2.set_calls, ['builtin-sink'])
        self.assertEqual(cfg2.mic_error('ds5-mic-dn'),
                         '恢复默认输出失败: builtin-sink')

        # default_sink raises: treated as empty, no error written.
        cfg3 = routing.AudioRouting(clock=_clock())
        cfg3.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg3.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands3 = FakeCommands(default='ds5-mic-dn',
                                 default_error=RuntimeError('read gone'))
        self.assertFalse(cfg3.ensure_virtual_sink(
            commands3, 'ds5-mic-dn', force=True, wait=True))
        self.assertEqual(commands3.default_calls, 1)
        self.assertEqual(commands3.set_calls, [])
        self.assertIsNone(cfg3.mic_error('ds5-mic-dn'))
        self.assertEqual(cfg3.virtual_target('ds5-mic-dn'), '')
        snap3 = cfg3.snapshot()
        self.assertEqual(snap3.default_sink, 'builtin-sink')
        self.assertFalse(snap3.restored)
        self.assertEqual(snap3.baseline, 'builtin-sink')

    def test_ensure_retry_at_uses_post_io_clock(self):
        for force in (True, False):
            with self.subTest(force=force):
                clock = _clock(10.0)
                cfg = routing.AudioRouting(clock=clock)
                cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
                commands = FakeCommands(
                    default='ds5-mic-dn',
                    sinks=['builtin-sink', 'ds5-mic-dn'])
                commands.on_set = lambda: clock.advance(1.2)
                self.assertTrue(cfg.ensure_virtual_sink(
                    commands, 'ds5-mic-dn', force=force, wait=True))
                self.assertEqual(commands.default_calls, 1)
                second = FakeCommands(
                    default='ds5-mic-dn',
                    sinks=['builtin-sink', 'ds5-mic-dn'])
                clock.advance(0.5)
                self.assertFalse(cfg.ensure_virtual_sink(
                    second, 'ds5-mic-dn', force=False, wait=True))
                self.assertEqual(second.default_calls, 0)
                clock.advance(0.5)
                self.assertTrue(cfg.ensure_virtual_sink(
                    second, 'ds5-mic-dn', force=False, wait=True))
                self.assertEqual(second.default_calls, 1)

    def test_ensure_output_sink_override_and_stored_semantics(self):
        cfg = routing.AudioRouting(clock=_clock(10.0))
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn', 'ds-sink')
        commands = FakeCommands(
            default='ds5-mic-dn', sinks=['builtin-sink', 'ds-sink'])
        self.assertTrue(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=True, wait=True,
            output_sink='ds-sink'))
        snap = cfg.snapshot()
        self.assertEqual(snap.default_sink, 'ds-sink')
        self.assertTrue(snap.is_dualsense)
        self.assertEqual(snap.warning, routing.WARNING_DUALSENSE)
        self.assertFalse(snap.restored)
        self.assertTrue(snap.can_switch)
        self.assertEqual(snap.switch_target, 'builtin-sink')
        self.assertTrue(snap.manual_dualsense)
        self.assertEqual(snap.baseline, 'builtin-sink')
        # The explicit override is stored for later observe/ensure calls.
        observed = cfg.observe(
            FakeCommands(default='ds-sink',
                         sinks=['builtin-sink', 'ds-sink']),
            wait=True)
        self.assertTrue(observed.is_dualsense)
        self.assertEqual(observed.baseline, 'builtin-sink')

    def test_ensure_throttle_force_and_mismatch_branches(self):
        clock = _clock(0.0)
        cfg = routing.AudioRouting(clock=clock)
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn'],
                                set_result=False)
        self.assertFalse(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=False, wait=True))
        first_reads = commands.default_calls
        self.assertEqual(first_reads, 1)
        clock.advance(0.5)
        self.assertFalse(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=False, wait=True))
        self.assertEqual(commands.default_calls, first_reads)
        # force bypasses throttle and refreshes retry_at.
        clock.advance(0.1)
        self.assertFalse(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=True, wait=True))
        self.assertEqual(commands.default_calls, first_reads + 1)
        clock.advance(0.95)
        self.assertFalse(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=False, wait=True))
        self.assertEqual(commands.default_calls, first_reads + 1)
        clock.advance(0.1)
        self.assertFalse(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=False, wait=True))
        self.assertEqual(commands.default_calls, first_reads + 2)

        # Current becomes a normal sink: clears error and follows selection.
        commands.default = 'hdmi-sink'
        self.assertFalse(cfg.ensure_virtual_sink(
            commands, 'ds5-mic-dn', force=True, wait=True))
        self.assertIsNone(cfg.mic_error('ds5-mic-dn'))
        self.assertEqual(cfg.virtual_target('ds5-mic-dn'), 'hdmi-sink')

        # Current becomes another virtual sink: keeps error.
        cfg2 = routing.AudioRouting(clock=_clock())
        cfg2.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        cfg2.ensure_virtual_sink(
            FakeCommands(default='ds5-mic-dn',
                         sinks=['builtin-sink', 'ds5-mic-dn'],
                         set_result=False),
            'ds5-mic-dn', force=True)
        err = cfg2.mic_error('ds5-mic-dn')
        self.assertIsNotNone(err)
        self.assertFalse(cfg2.ensure_virtual_sink(
            FakeCommands(default='ds5-mic-dn-other'),
            'ds5-mic-dn', force=True, wait=True))
        self.assertEqual(cfg2.mic_error('ds5-mic-dn'), err)
        self.assertFalse(cfg2.ensure_virtual_sink(
            FakeCommands(default=''), 'ds5-mic-dn', force=True, wait=True))
        self.assertEqual(cfg2.mic_error('ds5-mic-dn'), err)

    def test_ensure_release_replace_epoch_during_io_abort(self):
        # Release during set abort: no error/target/retry commit.
        cfg = routing.AudioRouting(clock=_clock())
        token = cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        gate = (threading.Event(), threading.Event())
        commands = FakeCommands(default='ds5-mic-dn',
                                sinks=['builtin-sink', 'ds5-mic-dn'])
        commands.set_gate = gate
        results = []

        def run():
            results.append(cfg.ensure_virtual_sink(
                commands, 'ds5-mic-dn', force=True, wait=True))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        cfg.release_virtual_sink('ds5-mic-dn', token)
        gate[1].set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertFalse(results[0])
        self.assertIsNone(cfg.mic_error('ds5-mic-dn'))
        self.assertEqual(cfg.virtual_target('ds5-mic-dn'), '')
        snap = cfg.snapshot()
        self.assertEqual(snap.default_sink, '')
        self.assertFalse(snap.restored)

        # Replace token during set abort.
        cfg2 = routing.AudioRouting(clock=_clock())
        cfg2.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        gate2 = (threading.Event(), threading.Event())
        commands2 = FakeCommands(default='ds5-mic-dn',
                                 sinks=['builtin-sink', 'ds5-mic-dn'])
        commands2.set_gate = gate2
        results2 = []

        def run2():
            results2.append(cfg2.ensure_virtual_sink(
                commands2, 'ds5-mic-dn', force=True, wait=True))

        thread2 = threading.Thread(target=run2, daemon=True)
        thread2.start()
        self.assertTrue(gate2[0].wait(1.0))
        new_token = cfg2.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        self.assertTrue(new_token)
        gate2[1].set()
        thread2.join(timeout=2.0)
        self.assertFalse(thread2.is_alive())
        self.assertFalse(results2[0])
        self.assertIsNone(cfg2.mic_error('ds5-mic-dn'))
        self.assertEqual(cfg2.virtual_target('ds5-mic-dn'), '')

        # Epoch bump during list abort.
        cfg3 = routing.AudioRouting(clock=_clock())
        cfg3.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        gate3 = (threading.Event(), threading.Event())
        commands3 = FakeCommands(default='ds5-mic-dn',
                                 sinks=['builtin-sink', 'ds5-mic-dn'])
        commands3.list_gate = gate3
        results3 = []

        def run3():
            results3.append(cfg3.ensure_virtual_sink(
                commands3, 'ds5-mic-dn', force=True, wait=True))

        thread3 = threading.Thread(target=run3, daemon=True)
        thread3.start()
        self.assertTrue(gate3[0].wait(1.0))
        cfg3.deactivate_output()
        gate3[1].set()
        thread3.join(timeout=2.0)
        self.assertFalse(thread3.is_alive())
        self.assertFalse(results3[0])
        self.assertIsNone(cfg3.mic_error('ds5-mic-dn'))

    def test_multiple_custom_claims_do_not_restore_to_each_other(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.claim_virtual_sink('custom-v1', 'builtin-sink')
        cfg.claim_virtual_sink('custom-v2', 'builtin-sink')
        commands = FakeCommands(default='custom-v1',
                                sinks=['custom-v2', 'builtin-sink',
                                       'custom-v1'])
        self.assertTrue(cfg.ensure_virtual_sink(
            commands, 'custom-v1', force=True, wait=True))
        self.assertEqual(commands.set_calls, ['builtin-sink'])
        self.assertEqual(cfg.virtual_target('custom-v1'), 'builtin-sink')
        self.assertEqual(cfg.active_claim_names(), ('custom-v1', 'custom-v2'))


class SwitchAndReadTests(unittest.TestCase):
    def test_switch_normal_ds_and_claims(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        t1 = cfg.claim_virtual_sink('v1')
        cfg.activate_output(('dev', 'usb', True))
        commands = FakeCommands(default='usb-DualSense',
                                sinks=['builtin-sink', 'usb-DualSense'])
        outcome = cfg.switch_default(commands)
        self.assertTrue(outcome.committed)
        self.assertEqual(outcome.target, 'builtin-sink')
        self.assertEqual(outcome.snapshot.default_sink, 'builtin-sink')
        self.assertFalse(outcome.snapshot.is_dualsense)
        self.assertIsNone(outcome.snapshot.warning)
        self.assertFalse(outcome.snapshot.restored)
        self.assertFalse(outcome.snapshot.can_switch)
        self.assertFalse(outcome.snapshot.manual_dualsense)
        self.assertEqual(outcome.snapshot.baseline, 'builtin-sink')
        self.assertFalse(outcome.snapshot.restore_pending)
        self.assertEqual(cfg.virtual_target('v1'), 'builtin-sink')
        self.assertEqual(commands.set_calls, ['builtin-sink'])
        self.assertTrue(t1)

        # DS target selected from a virtual default clears the restorable
        # baseline.
        cfg2 = routing.AudioRouting(clock=_clock())
        cfg2.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg2.claim_virtual_sink('v1')
        commands2 = FakeCommands(default='ds5-mic-dn',
                                 sinks=['ds5-mic-dn', 'usb-DualSense'])
        outcome = cfg2.switch_default(commands2)
        self.assertTrue(outcome.committed)
        self.assertEqual(outcome.target, 'usb-DualSense')
        self.assertTrue(outcome.snapshot.is_dualsense)
        self.assertEqual(outcome.snapshot.warning,
                         routing.WARNING_DUALSENSE)
        self.assertTrue(outcome.snapshot.manual_dualsense)
        self.assertFalse(outcome.snapshot.restored)
        self.assertFalse(outcome.snapshot.can_switch)
        # Switching to a DualSense target clears the restorable baseline.
        self.assertEqual(outcome.snapshot.baseline, '')
        self.assertEqual(cfg2.virtual_target('v1'), 'usb-DualSense')

    def test_switch_to_dualsense_target_clears_baseline(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(
            default='ds5-mic-dn', sinks=['usb-DualSense'])
        outcome = cfg.switch_default(commands)
        self.assertTrue(outcome.committed)
        self.assertEqual(outcome.target, 'usb-DualSense')
        self.assertTrue(outcome.snapshot.is_dualsense)
        self.assertEqual(outcome.snapshot.warning,
                         routing.WARNING_DUALSENSE)
        self.assertTrue(outcome.snapshot.manual_dualsense)
        self.assertEqual(outcome.snapshot.baseline, '')
        self.assertFalse(outcome.snapshot.restore_pending)

    def test_switch_uses_effective_output_sink_for_dualsense_target(self):
        cfg = routing.AudioRouting(clock=_clock())
        cfg.capture_baseline(FakeCommands(default='builtin-sink'))
        cfg.claim_virtual_sink('ds5-mic-dn', 'builtin-sink')
        commands = FakeCommands(default='ds5-mic-dn', sinks=['ds-sink'])
        outcome = cfg.switch_default(commands, output_sink='ds-sink')
        self.assertTrue(outcome.committed)
        self.assertEqual(outcome.target, 'ds-sink')
        self.assertTrue(outcome.snapshot.is_dualsense)
        self.assertEqual(outcome.snapshot.warning,
                         routing.WARNING_DUALSENSE)
        self.assertTrue(outcome.snapshot.manual_dualsense)
        self.assertEqual(outcome.snapshot.baseline, '')

    def test_switch_failures_and_epoch_change(self):
        cfg = routing.AudioRouting(clock=_clock())
        commands = FakeCommands(default='usb-DualSense', sinks=[])
        outcome = cfg.switch_default(commands)
        self.assertIsNone(outcome.target)
        self.assertFalse(outcome.committed)
        self.assertEqual(commands.set_calls, [])

        failing = FakeCommands(default='usb-DualSense',
                               sinks=['builtin-sink', 'usb-DualSense'],
                               set_result=False)
        outcome = cfg.switch_default(failing)
        self.assertIsNone(outcome.target)
        self.assertFalse(outcome.committed)
        self.assertEqual(outcome.snapshot.default_sink, '')

        raising = FakeCommands(default='usb-DualSense',
                               sinks=['builtin-sink', 'usb-DualSense'],
                               set_error=RuntimeError('denied'))
        outcome = cfg.switch_default(raising)
        self.assertIsNone(outcome.target)
        self.assertFalse(outcome.committed)

        # Epoch changes while set is blocked: OS success, no state commit.
        gate = (threading.Event(), threading.Event())
        blocked = FakeCommands(default='usb-DualSense',
                               sinks=['builtin-sink', 'usb-DualSense'])
        blocked.set_gate = gate
        results = []

        def run():
            results.append(cfg.switch_default(blocked))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        cfg.reset_status_fields()
        gate[1].set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        outcome = results[0]
        self.assertTrue(outcome.committed is False)
        self.assertEqual(outcome.target, 'builtin-sink')
        self.assertEqual(outcome.snapshot.default_sink, '')
        self.assertEqual(outcome.snapshot.baseline, '')
        self.assertEqual(blocked.default, 'builtin-sink')

    def test_switch_epoch_change_during_read(self):
        cfg = routing.AudioRouting(clock=_clock())
        gate = (threading.Event(), threading.Event())
        commands = FakeCommands(default='builtin-sink',
                                sinks=['builtin-sink'])
        commands.list_gate = gate
        results = []

        def run():
            results.append(cfg.switch_default(commands))

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(gate[0].wait(1.0))
        cfg.reset_status_fields()
        gate[1].set()
        thread.join(timeout=2.0)
        self.assertFalse(thread.is_alive())
        self.assertEqual(results[0].target, 'builtin-sink')
        self.assertFalse(results[0].committed)
        self.assertEqual(results[0].snapshot.default_sink, '')

    def test_current_default_no_locks_and_degrades_read_errors(self):
        cfg = routing.AudioRouting(clock=_clock())
        commands = FakeCommands(default='builtin')
        self.assertEqual(cfg.current_default(commands), 'builtin')
        bad = FakeCommands(default='x', default_error=RuntimeError('boom'))
        self.assertEqual(cfg.current_default(bad), '')
        # Does not touch state.
        self.assertEqual(cfg.snapshot().default_sink, '')
        self.assertEqual(cfg.snapshot().baseline, '')


if __name__ == '__main__':
    unittest.main()
