"""Pure unit tests for the read-only RuntimeStatus projection.

This module intentionally imports no GTK, Engine, numpy or scipy.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import types
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5.runtime_status import (  # noqa: E402
    SCHEMA_VERSION,
    RuntimeSources,
    RuntimeStatus,
)


class _Counter:
    def __init__(self, value=None, raises=False, invoke=False):
        self.value = value
        self.raises = raises
        self.invoke = invoke
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        if self.raises:
            raise RuntimeError('provider boom')
        if self.invoke and callable(self.value):
            return self.value(*args, **kwargs)
        return self.value


def _rich_sources(**overrides):
    counters = {}

    def provider(name, value=None, raises=False):
        item = _Counter(value, raises=raises,
                        invoke=(name == 'config_get'))
        counters[name] = item
        return item

    status = {
        'device': '/dev/hidraw9',
        'bus': 'usb',
        'virtual': False,
        'battery': 82,
        'audio': True,
        'haptics': True,
        'mic': True,
        'audio_backend': 'pipewire',
        'monitor': True,
        'monitor_error': None,
        'mic_level': 0.25,
        'mic_input_rms': 0.5,
        'mic_output_rms': 0.125,
        'mic_denoise': True,
        'mic_gate': True,
        'mic_gate_threshold_db': -35.0,
        'mic_strength': 0.7,
        'mic_rnnoise': True,
        'mic_rnnoise_available': True,
        'mic_error': None,
        'default_sink': 'alsa_output.usb-DualSense',
        'default_sink_is_dualsense': True,
        'default_sink_warning': '系统立体声会上混到后声道并与触觉叠加',
        'default_sink_restored': False,
        'can_switch_default_sink': True,
        'bridge': 'running',
        'bridge_error': None,
        'bridge_driver_error': None,
        'bridge_cleanup_errors': [],
        'event_port': 27832,
        'event_error': None,
        'error': None,
    }
    dev = types.SimpleNamespace(
        name='DualSense Wireless Controller',
        path='/dev/hidraw9',
        bus='usb',
        virtual=False,
        is_edge=False,
        product=0x0CE6,
        uniq='d4:2f:4b:5c:48:3f',
        serial='SECRET-SERIAL',
    )
    link = types.SimpleNamespace(dev=dev)
    state_snapshot = {
        'input': {
            'ts': 1.25,
            'bus': 'usb',
            'sticks': {'lx': 128, 'ly': 128, 'rx': 128, 'ry': 128},
            'sticks_norm': {'lx': 0.0, 'ly': 0.0, 'rx': 0.0, 'ry': 0.0},
            'buttons': {'cross': False},
            'gyro': (1, 2, 3),
            'accel': (4, 5, 6),
            'dpad': 0,
            'battery': 82,
        },
        'output': {'ts': 1.2, 'id': 0x36, 'source': 'bridge-bt'},
        'counters': {
            'in_packets': 5, 'in_bytes': 300, 'in_errors': 0,
            'out_packets': 1, 'out_bytes': 398, 'out_errors': 0,
        },
        'rates': {
            'in_packets_per_s': 5, 'in_bytes_per_s': 300,
            'out_packets_per_s': 1, 'out_bytes_per_s': 398,
        },
        'capture': {
            'available': False, 'recording': False, 'count': 0,
            'bytes': 0, 'dropped': 0, 'duration': 0.0,
            'elapsed': 0.0, 'remaining': 0.0, 'truncated': False,
        },
        'time': 1.26,
    }
    live_snapshot = {
        'input': dict(state_snapshot['input']),
        'counters': dict(state_snapshot['counters']),
        'rates': dict(state_snapshot['rates']),
        'capture': dict(state_snapshot['capture']),
        'time': 1.27,
    }
    input_snapshot = dict(state_snapshot['input'])
    server = {'running': True, 'port': 27832, 'clients': 2}
    mixer = {
        'events': 4, 'layers': 1, 'dropped_events': 2, 'duck': 0.8,
        'latency_p50_ms': 5.5, 'latency_p95_ms': 12.5,
        'synth': {'voices': 3},
    }
    profile = ('default', 1.25, 1.5, 1.75)
    calibration_session = object()
    observe_result = {
        'running': True,
        'backend_present': True,
        'mic_status_available': True,
        'error': None,
        'driver_state': 'detached',
        'driver_error': None,
        'cleanup_errors': [],
        'metrics': {'stream_mode': 'full', 'packets_full': 12},
        'mic': {'packets': 9, 'enabled': True, 'stream_active': True},
    }

    values = {
        'status': status,
        'link': link,
        'device': dev,
        'config_get': lambda key, default=None: {
            'haptics_enabled': True,
            'mic_rnnoise': True,
        }.get(key, default),
        'profile': profile,
        'clock': 123.5,
        'bridge_observe': observe_result,
        'bridge_mic_status': {'active': True},
        'bridge_running': True,
        'event_server_status': server,
        'mixer_status': mixer,
        'input_snapshot': input_snapshot,
        'live_snapshot': live_snapshot,
        'state_snapshot': state_snapshot,
        'sample_pos': 480,
        'stale_blocks': 3,
        'calibration_session': calibration_session,
    }
    values.update(overrides)
    kwargs = {}
    for name, value in values.items():
        if name in overrides and isinstance(overrides[name], _Counter):
            kwargs[name] = overrides[name]
        elif name in overrides and callable(overrides[name]):
            kwargs[name] = overrides[name]
        else:
            kwargs[name] = provider(name, value)
    return RuntimeSources(**kwargs), counters, values


class RuntimeStatusSchemaTests(unittest.TestCase):
    def test_schema_version_and_empty_defaults(self):
        self.assertEqual(SCHEMA_VERSION, 1)
        rt = RuntimeStatus(RuntimeSources(clock=lambda: 12.5))

        overview = rt.overview()
        self.assertEqual(set(overview), {
            'device', 'health', 'error', 'audio', 'mic', 'sink',
            'bridge', 'events'})
        self.assertEqual(set(overview['device']), {
            'connected', 'name', 'path', 'bus', 'virtual', 'is_edge',
            'product', 'battery', 'kind'})
        self.assertFalse(overview['device']['connected'])
        self.assertEqual(overview['health'], 'disconnected')
        self.assertEqual(overview['bridge'], {
            'state': 'off', 'warning_kind': None,
            'detail': None, 'mic': None})

        haptics = rt.haptics()
        self.assertEqual(set(haptics), {
            'enabled', 'connected', 'path_kind', 'state', 'port', 'error',
            'sample_pos', 'stale_blocks', 'server', 'mixer'})
        self.assertTrue(haptics['enabled'])
        self.assertEqual(haptics['state'], 'stopped')
        self.assertFalse(haptics['connected'])
        self.assertIsNone(haptics['path_kind'])
        self.assertIsNone(haptics['server'])
        self.assertIsNone(haptics['mixer'])
        self.assertEqual(haptics['sample_pos'], 0)
        self.assertEqual(haptics['stale_blocks'], 0)

        live = rt.live()
        self.assertEqual(set(live), {
            'input', 'counters', 'rates', 'capture', 'time', 'device'})
        self.assertEqual(set(live['device']), {'connected', 'battery'})
        self.assertIsNone(live['input'])
        self.assertEqual(live['time'], 0.0)

        ip = rt.input()
        self.assertEqual(set(ip), {'input', 'device', 'time'})
        self.assertEqual(ip['device'], {'connected': False})
        self.assertIsNone(ip['input'])
        self.assertEqual(ip['time'], 12.5)

        debug = rt.debug()
        self.assertEqual(set(debug), {
            'input', 'output', 'counters', 'rates', 'capture', 'time',
            'device', 'bridge', 'audio', 'events', 'haptics',
            'calibration'})
        self.assertEqual(debug['device'], {
            'connected': False, 'name': None, 'path': None, 'bus': None,
            'virtual': False, 'is_edge': False, 'battery': None,
            'bridge': 'off', 'bridge_error': None, 'error': None})
        self.assertEqual(debug['bridge'], {
            'stream_mode': None, 'packets_full': 0,
            'packets_haptics_only': 0, 'fallbacks': 0,
            'stream_errors': 0})
        self.assertEqual(debug['haptics'], {
            'enabled': True, 'pipeline': False,
            'profile': ['default', 1.0, 1.0, 1.0]})
        self.assertEqual(debug['calibration'], {
            'available': False, 'reason': 'no_device',
            'message': '未连接手柄', 'session_active': False})
        self.assertTrue(json.dumps(debug))

        calibration = rt.calibration()
        self.assertEqual(calibration, {
            'available': False, 'reason': 'no_device',
            'message': '未连接手柄', 'session_active': False})

    def test_overview_derives_health_device_and_bridge_warning_priority(self):
        sources, counters, values = _rich_sources()
        rt = RuntimeStatus(sources)
        overview = rt.overview()
        self.assertEqual(counters['status'].calls.__len__(), 1)
        self.assertEqual(counters['link'].calls.__len__(), 1)
        self.assertEqual(counters['device'].calls.__len__(), 1)
        self.assertEqual(counters['bridge_observe'].calls,
                         [((), {'include_metrics': False})])
        self.assertEqual(overview['device'], {
            'connected': True,
            'name': 'DualSense Wireless Controller',
            'path': '/dev/hidraw9',
            'bus': 'usb',
            'virtual': False,
            'is_edge': False,
            'product': 0x0CE6,
            'battery': 82,
            'kind': 'usb',
        })
        self.assertNotIn('uniq', overview['device'])
        self.assertNotIn('serial', overview['device'])
        text = json.dumps(overview)
        self.assertNotIn('SECRET-SERIAL', text)
        self.assertNotIn('d4:2f:4b:5c:48:3f', text)
        self.assertEqual(overview['health'], 'ready')
        self.assertTrue(overview['audio']['available'])
        self.assertEqual(overview['audio']['backend'], 'pipewire')
        self.assertEqual(overview['mic']['active'], True)
        self.assertEqual(overview['mic']['level'], 0.25)
        self.assertEqual(overview['sink']['default_sink'],
                         'alsa_output.usb-DualSense')
        self.assertTrue(overview['sink']['can_switch'])
        self.assertEqual(overview['events'], {'port': 27832, 'error': None})
        self.assertEqual(overview['bridge'], {
            'state': 'running',
            'warning_kind': None,
            'detail': None,
            'mic': {'packets': 9, 'enabled': True,
                    'stream_active': True},
        })

        # Health ordering matches the legacy UI: error first, then connection,
        # then ready/audio_only/initializing.
        status = values['status']
        status['error'] = 'boom'
        self.assertEqual(rt.overview()['health'], 'error')
        status['error'] = None
        status['audio'] = False
        status['haptics'] = False
        self.assertEqual(rt.overview()['health'], 'initializing')
        status['audio'] = True
        self.assertEqual(rt.overview()['health'], 'audio_only')
        counters['link'].value = None
        self.assertEqual(rt.overview()['health'], 'disconnected')
        self.assertFalse(rt.overview()['device']['connected'])
        edge_dev = types.SimpleNamespace(
            name='DualSense Edge', path='/dev/hidraw7', bus='bt',
            virtual=True, is_edge=True, product=0x0DF2)
        counters['link'].value = types.SimpleNamespace(dev=edge_dev)
        counters['device'].value = edge_dev

        status['bridge'] = 'off'
        status['bridge_error'] = 'generic'
        status['bridge_driver_error'] = 'driver failed'
        status['bridge_cleanup_errors'] = ['first', 'last cleanup']
        bridge = rt.overview()['bridge']
        self.assertEqual(bridge['warning_kind'], 'driver')
        self.assertEqual(bridge['detail'], 'driver failed')
        status['bridge_driver_error'] = None
        bridge = rt.overview()['bridge']
        self.assertEqual(bridge['warning_kind'], 'cleanup')
        self.assertEqual(bridge['detail'], 'last cleanup')
        status['bridge_cleanup_errors'] = []
        bridge = rt.overview()['bridge']
        self.assertEqual(bridge['warning_kind'], 'error')
        self.assertEqual(bridge['detail'], 'generic')
        status['bridge_error'] = None
        bridge = rt.overview()['bridge']
        self.assertEqual(bridge['warning_kind'], None)
        self.assertEqual(bridge['detail'], None)

    def test_overview_preserves_mic_values_without_rezeroing(self):
        status = {
            'mic': False,
            'mic_level': 0.4,
            'mic_input_rms': 0.5,
            'mic_output_rms': 0.6,
            'mic_error': 'inactive reason',
        }
        sources = RuntimeSources(status=lambda: status)
        mic = RuntimeStatus(sources).overview()['mic']
        self.assertFalse(mic['active'])
        self.assertEqual(mic['level'], 0.4)
        self.assertEqual(mic['input_rms'], 0.5)
        self.assertEqual(mic['output_rms'], 0.6)
        self.assertEqual(mic['error'], 'inactive reason')

    def test_overview_virtual_path_kind_and_config_not_leaked(self):
        dev = types.SimpleNamespace(
            name='DualSense Edge', path='/dev/hidraw7', bus='bt',
            virtual=True, is_edge=True, product=0x0DF2)
        status = {'bus': 'usb', 'virtual': True, 'battery': 55}
        sources = RuntimeSources(
            status=lambda: status,
            link=lambda: types.SimpleNamespace(dev=dev),
            device=lambda: dev,
            config_get=lambda key, default=None: True)
        overview = RuntimeStatus(sources).overview()
        self.assertEqual(overview['device']['kind'], 'virtual_usb')
        self.assertTrue(overview['device']['is_edge'])
        self.assertNotIn('config', overview)
        self.assertNotIn('haptics_enabled', json.dumps(overview))

    def test_haptics_state_order_path_kind_and_legacy_fields(self):
        sources, counters, values = _rich_sources()
        rt = RuntimeStatus(sources)
        haptics = rt.haptics()
        self.assertEqual(counters['event_server_status'].calls.__len__(), 1)
        self.assertEqual(counters['mixer_status'].calls.__len__(), 1)
        self.assertEqual(counters['sample_pos'].calls.__len__(), 1)
        self.assertEqual(counters['stale_blocks'].calls.__len__(), 1)
        self.assertEqual(counters['config_get'].calls.__len__(), 1)
        self.assertEqual(haptics['enabled'], True)
        self.assertTrue(haptics['connected'])
        self.assertEqual(haptics['path_kind'], 'usb')
        self.assertEqual(haptics['state'], 'running')
        self.assertEqual(haptics['port'], 27832)
        self.assertEqual(haptics['sample_pos'], 480)
        self.assertEqual(haptics['stale_blocks'], 3)
        self.assertEqual(haptics['server'],
                         {'running': True, 'port': 27832, 'clients': 2})
        self.assertEqual(haptics['mixer']['events'], 4)

        config = counters['config_get']
        config.value = False
        self.assertEqual(rt.haptics()['state'], 'disabled')
        config.value = True
        status = values['status']
        status['haptics'] = False
        self.assertEqual(rt.haptics()['state'], 'stopped')
        status['virtual'] = True
        self.assertEqual(rt.haptics()['path_kind'], 'virtual_usb')
        status['virtual'] = False
        status['bus'] = 'bt'
        self.assertEqual(rt.haptics()['path_kind'], 'bt')
        status['bus'] = 'weird'
        self.assertEqual(rt.haptics()['path_kind'], 'weird')
        status['bus'] = None
        self.assertIsNone(rt.haptics()['path_kind'])

    def test_debug_schema_conditional_fields_types_and_provider_calls(self):
        sources, counters, values = _rich_sources()
        rt = RuntimeStatus(sources)
        debug = rt.debug()
        for name in ('status', 'link', 'device', 'state_snapshot',
                     'sample_pos', 'stale_blocks', 'event_server_status',
                     'mixer_status', 'bridge_observe', 'config_get',
                     'profile'):
            self.assertEqual(len(counters[name].calls), 1, name)
        self.assertEqual(counters['bridge_observe'].calls,
                         [((), {'include_metrics': True})])
        # observe carried running, so bridge_running was not needed.
        self.assertEqual(len(counters['bridge_running'].calls), 0)
        self.assertEqual(counters['input_snapshot'].calls, [])
        self.assertEqual(counters['live_snapshot'].calls, [])
        self.assertEqual(debug['bridge'],
                         {'stream_mode': 'full', 'packets_full': 12})
        self.assertIsInstance(debug['input']['gyro'], tuple)
        self.assertEqual(debug['input']['gyro'], (1, 2, 3))
        self.assertIsInstance(debug['input']['accel'], tuple)
        self.assertEqual(debug['events']['server'],
                         {'running': True, 'port': 27832, 'clients': 2})
        self.assertEqual(debug['events']['mixer']['synth'], {'voices': 3})
        self.assertEqual(debug['events']['events'], 4)
        self.assertEqual(debug['events']['layers'], 1)
        self.assertEqual(debug['events']['dropped'], 2)
        self.assertAlmostEqual(debug['events']['duck'], 0.8)
        self.assertEqual(debug['events']['latency_p50_ms'], 5.5)
        self.assertEqual(debug['events']['latency_p95_ms'], 12.5)
        self.assertEqual(debug['events']['sample_pos'], 480)
        self.assertEqual(debug['events']['stale_blocks'], 3)
        self.assertEqual(debug['haptics'], {
            'enabled': True,
            'pipeline': True,
            'profile': ['default', 1.25, 1.5, 1.75],
        })
        self.assertEqual(debug['calibration'], {
            'available': False, 'reason': 'bridge',
            'message': '蓝牙桥接运行中，请先改用 USB 直连',
            'session_active': True,
        })
        self.assertEqual(set(debug['events']), {
            'port', 'error', 'sample_pos', 'stale_blocks', 'server',
            'mixer', 'events', 'layers', 'dropped', 'duck',
            'latency_p50_ms', 'latency_p95_ms'})
        self.assertTrue(json.dumps(debug))

    def test_debug_fallback_bridge_events_without_server_or_mixer(self):
        status = {'event_port': None, 'event_error': None}
        sources = RuntimeSources(
            status=lambda: status,
            state_snapshot=lambda: {'input': None, 'output': None},
            bridge_observe=lambda include_metrics=True: {
                'running': False, 'metrics': {}},
            event_server_status=lambda: None,
            mixer_status=lambda: None,
            bridge_running=lambda: False,
            config_get=lambda key, default=None: False,
        )
        debug = RuntimeStatus(sources).debug()
        self.assertEqual(debug['bridge'], {
            'stream_mode': None, 'packets_full': 0,
            'packets_haptics_only': 0, 'fallbacks': 0,
            'stream_errors': 0})
        self.assertEqual(set(debug['events']), {
            'port', 'error', 'sample_pos', 'stale_blocks'})
        self.assertFalse(debug['haptics']['enabled'])
        self.assertEqual(debug['haptics']['profile'],
                         ['default', 1.0, 1.0, 1.0])

    def test_debug_uses_bridge_running_source_when_observe_lacks_running(self):
        calls = []

        def observe(include_metrics=True):
            calls.append(include_metrics)
            return {'metrics': {'custom': 1}}

        sources = RuntimeSources(
            status=lambda: {'bus': 'usb'},
            link=lambda: types.SimpleNamespace(
                dev=types.SimpleNamespace(bus='usb', virtual=False)),
            state_snapshot=lambda: {},
            bridge_observe=observe,
            bridge_running=lambda: True,
            config_get=lambda key, default=None: True,
        )
        debug = RuntimeStatus(sources).debug()
        self.assertEqual(calls, [True])
        # Truthy partial metrics pass through unchanged.
        self.assertEqual(debug['bridge'], {'custom': 1})
        self.assertEqual(debug['calibration']['reason'], 'bridge')

    def test_debug_conditional_server_empty_dict_still_included(self):
        sources = RuntimeSources(
            status=lambda: {},
            event_server_status=lambda: {},
            mixer_status=lambda: {},
            bridge_running=lambda: False,
            config_get=lambda key, default=None: True)
        debug = RuntimeStatus(sources).debug()
        self.assertIn('server', debug['events'])
        self.assertEqual(debug['events']['server'], {})
        self.assertIn('mixer', debug['events'])
        self.assertEqual(debug['events']['events'], 0)
        self.assertEqual(debug['events']['layers'], 0)
        self.assertEqual(debug['events']['duck'], 1.0)
        self.assertIsNone(debug['events']['latency_p50_ms'])

    def test_live_and_input_are_lightweight_and_single_purpose(self):
        sources, counters, _values = _rich_sources()
        rt = RuntimeStatus(sources)
        live = rt.live()
        for name in ('live_snapshot', 'status', 'link'):
            self.assertEqual(len(counters[name].calls), 1, name)
        for name in ('state_snapshot', 'input_snapshot', 'device',
                     'bridge_observe', 'bridge_running',
                     'event_server_status', 'mixer_status', 'sample_pos',
                     'stale_blocks', 'calibration_session', 'config_get',
                     'profile', 'clock'):
            self.assertEqual(len(counters[name].calls), 0, name)
        self.assertEqual(live['input']['gyro'], (1, 2, 3))
        self.assertEqual(live['time'], 1.27)
        self.assertEqual(live['device'], {'connected': True, 'battery': 82})
        self.assertEqual(set(live['counters']), {
            'in_packets', 'in_bytes', 'in_errors',
            'out_packets', 'out_bytes', 'out_errors'})
        self.assertEqual(len(live['capture']), 9)

        fresh_sources, fresh_counters, _ = _rich_sources()
        rt = RuntimeStatus(fresh_sources)
        result = rt.input()
        self.assertEqual(len(fresh_counters['input_snapshot'].calls), 1)
        self.assertEqual(len(fresh_counters['link'].calls), 1)
        self.assertEqual(len(fresh_counters['clock'].calls), 1)
        for name in ('live_snapshot', 'state_snapshot', 'status', 'device',
                     'bridge_observe', 'bridge_running',
                     'event_server_status', 'mixer_status', 'sample_pos',
                     'stale_blocks', 'calibration_session', 'config_get',
                     'profile'):
            self.assertEqual(len(fresh_counters[name].calls), 0, name)
        self.assertEqual(set(result), {'input', 'device', 'time'})
        self.assertEqual(result['input']['battery'], 82)
        self.assertEqual(result['device'], {'connected': True})
        self.assertEqual(result['time'], 123.5)

    def test_live_ignores_output_and_extra_live_fields(self):
        sources = RuntimeSources(
            status=lambda: {'battery': 40},
            link=lambda: types.SimpleNamespace(),
            live_snapshot=lambda: {
                'input': None, 'output': {'should_not_appear': True},
                'counters': {}, 'rates': {}, 'capture': {}, 'time': 9.5,
                'extra': 'ignored'})
        live = RuntimeStatus(sources).live()
        self.assertNotIn('output', live)
        self.assertNotIn('extra', live)
        self.assertEqual(live['time'], 9.5)
        self.assertEqual(live['device']['battery'], 40)

    def test_calibration_exact_messages_and_asymmetry(self):
        session = object()
        clicks = {'session': 0, 'running': 0, 'device': 0, 'bridge': 0}

        def get_session():
            clicks['session'] += 1
            return session

        def get_running():
            clicks['running'] += 1
            return True

        sources = RuntimeSources(
            link=lambda: None,
            device=lambda: (_ for _ in ()).throw(AssertionError('no dev')),
            calibration_session=get_session,
            bridge_running=get_running)
        rt = RuntimeStatus(sources)
        self.assertEqual(rt.calibration(), {
            'available': False, 'reason': 'no_device',
            'message': '未连接手柄', 'session_active': False})
        self.assertEqual(clicks['session'], 0)
        self.assertEqual(clicks['running'], 0)

        dev = types.SimpleNamespace(bus='bt', virtual=False)
        sources.link = lambda: types.SimpleNamespace(dev=dev)
        sources.device = lambda: dev
        result = rt.calibration()
        self.assertEqual(result, {
            'available': False, 'reason': 'bluetooth',
            'message': '仅支持 USB 有线连接校准',
            'session_active': True})
        self.assertEqual(clicks['session'], 1)

        dev = types.SimpleNamespace(bus='usb', virtual=True)
        result = rt.calibration()
        self.assertEqual(result, {
            'available': False, 'reason': 'virtual',
            'message': '当前是蓝牙桥接的虚拟 USB 设备，请用 USB 数据线直连手柄',
            'session_active': True})

        dev = types.SimpleNamespace(bus='usb', virtual=False)
        result = rt.calibration()
        self.assertEqual(result, {
            'available': False, 'reason': 'bridge',
            'message': '蓝牙桥接运行中，请先改用 USB 直连',
            'session_active': True})

        sources.bridge_running = lambda: False
        result = rt.calibration()
        self.assertEqual(result, {
            'available': True, 'reason': None,
            'message': 'USB 直连', 'session_active': True})

        sources.calibration_session = lambda: None
        result = rt.calibration()
        self.assertEqual(result['session_active'], False)

    def test_provider_exceptions_degrade_without_raising(self):
        def boom(*args, **kwargs):
            raise RuntimeError('boom')

        sources = RuntimeSources(
            status=boom, link=boom, device=boom, config_get=boom,
            profile=boom, clock=boom, bridge_observe=boom,
            bridge_mic_status=boom, bridge_running=boom,
            event_server_status=boom, mixer_status=boom,
            input_snapshot=boom, live_snapshot=boom, state_snapshot=boom,
            sample_pos=boom, stale_blocks=boom, calibration_session=boom)
        rt = RuntimeStatus(sources)
        self.assertEqual(rt.overview()['health'], 'disconnected')
        self.assertEqual(rt.haptics()['sample_pos'], 0)
        self.assertEqual(rt.live()['time'], 0.0)
        self.assertEqual(rt.input()['device'], {'connected': False})
        self.assertEqual(rt.calibration()['reason'], 'no_device')
        debug = rt.debug()
        self.assertEqual(debug['events']['sample_pos'], 0)
        self.assertEqual(debug['bridge']['stream_mode'], None)
        self.assertTrue(json.dumps(debug))

    def test_deep_copy_isolation_across_all_views(self):
        sources, counters, values = _rich_sources()
        rt = RuntimeStatus(sources)

        overview = rt.overview()
        overview['device']['name'] = 'mutated'
        overview['mic']['level'] = 99
        overview['sink']['warning'] = 'mutated'
        overview['bridge']['mic']['packets'] = 999
        self.assertEqual(values['device'].name,
                         'DualSense Wireless Controller')
        self.assertEqual(counters['status'].value['mic_level'], 0.25)
        self.assertEqual(rt.overview()['bridge']['mic']['packets'], 9)

        haptics = rt.haptics()
        haptics['server']['clients'] = 999
        haptics['mixer']['synth']['voices'] = 999
        self.assertEqual(rt.haptics()['server']['clients'], 2)
        self.assertEqual(rt.haptics()['mixer']['synth']['voices'], 3)

        debug = rt.debug()
        debug['input']['sticks']['lx'] = 0
        debug['events']['mixer']['synth']['voices'] = 999
        debug['haptics']['profile'][1] = 9.0
        debug['calibration']['message'] = 'changed'
        fresh = rt.debug()
        self.assertEqual(fresh['input']['sticks']['lx'], 128)
        self.assertEqual(fresh['events']['mixer']['synth']['voices'], 3)
        self.assertEqual(fresh['haptics']['profile'][1], 1.25)
        self.assertEqual(fresh['calibration']['message'],
                         '蓝牙桥接运行中，请先改用 USB 直连')

        live = rt.live()
        live['input']['buttons']['cross'] = True
        live['counters']['in_packets'] = 999
        self.assertFalse(rt.live()['input']['buttons']['cross'])
        self.assertEqual(rt.live()['counters']['in_packets'], 5)

        ip = rt.input()
        ip['input']['sticks']['lx'] = 1
        self.assertEqual(rt.input()['input']['sticks']['lx'], 128)

        cal = rt.calibration()
        cal['message'] = 'changed'
        self.assertEqual(rt.calibration()['message'],
                         '蓝牙桥接运行中，请先改用 USB 直连')

    def test_repeated_calls_return_fresh_containers(self):
        rt = RuntimeStatus(RuntimeSources(
            state_snapshot=lambda: {'input': {}, 'output': {}}))
        first = rt.debug()
        second = rt.debug()
        self.assertIsNot(first, second)
        self.assertIsNot(first['input'], second['input'])
        self.assertIsNot(first['output'], second['output'])
        self.assertIsNot(first['events'], second['events'])


class FromEngineLikeTests(unittest.TestCase):
    def test_simple_namespace_status_overview(self):
        fake = types.SimpleNamespace(
            status={
                'battery': 82, 'audio': True, 'haptics': True,
                'monitor': True, 'mic': True, 'error': None,
                'bus': 'usb', 'virtual': True,
            },
            link=None,
        )
        overview = RuntimeStatus.from_engine_like(fake).overview()
        self.assertFalse(overview['device']['connected'])
        self.assertEqual(overview['device']['battery'], 82)
        self.assertEqual(overview['health'], 'disconnected')
        self.assertTrue(overview['audio']['available'])
        self.assertTrue(overview['mic']['active'])
        self.assertEqual(overview['bridge']['state'], 'off')

    def test_from_engine_like_uses_public_link_config_and_no_private_bridge(self):
        class FakeEngine:
            def __init__(self):
                self.status = {
                    'battery': 55, 'audio': True, 'haptics': False,
                    'error': None,
                }
                self.link = types.SimpleNamespace(dev=types.SimpleNamespace(
                    name='DualSense Edge', path='/dev/hidraw2', bus='usb',
                    virtual=False, is_edge=True, product=0x0DF2,
                    uniq='secret-uniq'))
                self.config = types.SimpleNamespace(
                    data={'haptics_enabled': False,
                          'haptic_intensity': 1.25},
                    get=lambda key, default=None: self.config.data.get(
                        key, default))

            def __getattr__(self, name):
                if name == '_bridge':
                    raise AssertionError('private bridge accessed')
                raise AttributeError(name)

        fake = FakeEngine()
        rt = RuntimeStatus.from_engine_like(fake)
        overview = rt.overview()
        self.assertTrue(overview['device']['connected'])
        self.assertEqual(overview['device']['kind'], 'usb')
        self.assertTrue(overview['device']['is_edge'])
        self.assertEqual(overview['device']['battery'], 55)
        self.assertEqual(overview['health'], 'audio_only')
        self.assertNotIn('uniq', json.dumps(overview))
        haptics = rt.haptics()
        self.assertFalse(haptics['enabled'])
        self.assertEqual(haptics['state'], 'disabled')
        debug = rt.debug()
        self.assertFalse(debug['haptics']['enabled'])
        self.assertEqual(debug['haptics']['profile'],
                         ['default', 1.25, 1.0, 1.0])
        self.assertTrue(json.dumps(debug))

    def test_from_engine_like_public_legacy_methods_and_defaults(self):
        haptic_status = {
            'port': 1234, 'error': None, 'sample_pos': 42,
            'stale_blocks': 1, 'server': {'clients': 1},
            'mixer': {'events': 2},
        }
        debug_snapshot = {
            'input': None, 'output': None,
            'counters': {'in_packets': 1},
            'rates': {}, 'capture': {}, 'time': 1.5,
            'device': {'connected': True, 'name': 'Fake'},
            'bridge': {'stream_mode': 'idle'},
            'events': {'port': 1234},
            'audio': {'backend': 'pulse'},
            'haptics': {'enabled': True, 'pipeline': True,
                        'profile': ['default', 1.0, 1.0, 1.0]},
            'calibration': {'available': True, 'reason': None,
                            'message': 'USB 直连', 'session_active': False},
        }
        debug_input = {
            'input': {'sticks': {'lx': 1}}, 'device': {
                'connected': True}, 'time': 9.5}
        calibration = {
            'available': True, 'reason': None,
            'message': 'USB 直连', 'session_active': False}

        class FakeEngine:
            def haptic_status(self):
                return haptic_status

            def debug_snapshot(self):
                return debug_snapshot

            def debug_input(self):
                return debug_input

            def calibration_availability(self):
                return calibration

        rt = RuntimeStatus.from_engine_like(FakeEngine())
        self.assertEqual(rt.haptics()['port'], 1234)
        self.assertEqual(rt.haptics()['sample_pos'], 42)
        self.assertEqual(rt.debug()['bridge'], {'stream_mode': 'idle'})
        self.assertEqual(rt.debug()['counters']['in_packets'], 1)
        self.assertEqual(rt.debug()['counters']['out_packets'], 0)
        self.assertEqual(rt.input(), {
            'input': {'sticks': {'lx': 1}},
            'device': {'connected': True},
            'time': 9.5})
        self.assertEqual(rt.calibration(), calibration)

    def test_from_engine_like_legacy_debug_events_preserve_all_keys(self):
        rich_events = {
            'port': 27832,
            'events': 3,
            'server': {
                'running': True, 'port': 27832, 'clients': 2,
                'nested': ['keep'],
            },
            'mixer': {
                'events': 3, 'layers': 1, 'dropped_events': 4, 'duck': 0.8,
                'latency_p50_ms': 5.5, 'latency_p95_ms': 12.5,
                'synth': {'voices': 4},
            },
            'latency_p50_ms': 5.5,
            'latency_p95_ms': 12.5,
            'extra_unknown': {'nested': [1, 2]},
        }
        minimal_events = {'port': 1234}

        class FakeEngine:
            def __init__(self, events):
                self.events = events

            def debug_snapshot(self):
                return {
                    'input': None, 'output': None,
                    'counters': {}, 'rates': {}, 'capture': {}, 'time': 1.0,
                    'device': {}, 'bridge': {}, 'audio': {},
                    'events': self.events,
                    'haptics': {}, 'calibration': {},
                }

        rich_rt = RuntimeStatus.from_engine_like(FakeEngine(rich_events))
        rich = rich_rt.debug()
        self.assertEqual(set(rich['events']), {
            'port', 'error', 'sample_pos', 'stale_blocks', 'events',
            'server', 'mixer', 'latency_p50_ms', 'latency_p95_ms',
            'extra_unknown'})
        self.assertEqual(rich['events']['port'], 27832)
        self.assertEqual(rich['events']['events'], 3)
        self.assertEqual(rich['events']['server'], rich_events['server'])
        self.assertEqual(rich['events']['mixer'], rich_events['mixer'])
        self.assertEqual(rich['events']['latency_p50_ms'], 5.5)
        self.assertEqual(rich['events']['latency_p95_ms'], 12.5)
        self.assertEqual(rich['events']['extra_unknown'],
                         {'nested': [1, 2]})
        self.assertIsNone(rich['events']['error'])
        self.assertEqual(rich['events']['sample_pos'], 0)
        self.assertEqual(rich['events']['stale_blocks'], 0)
        self.assertTrue(json.dumps(rich))

        # Returned containers are deep copies: mutating them must not leak
        # back into the source snapshot or later calls.
        rich['events']['server']['nested'].append('mutated')
        rich['events']['mixer']['synth']['voices'] = 99
        rich['events']['extra_unknown']['nested'].append(9)
        fresh = rich_rt.debug()
        self.assertEqual(fresh['events']['server']['nested'], ['keep'])
        self.assertEqual(fresh['events']['mixer']['synth']['voices'], 4)
        self.assertEqual(fresh['events']['extra_unknown']['nested'], [1, 2])
        self.assertEqual(rich_events['server']['nested'], ['keep'])
        self.assertEqual(rich_events['mixer']['synth']['voices'], 4)

        minimal_rt = RuntimeStatus.from_engine_like(
            FakeEngine(minimal_events))
        minimal = minimal_rt.debug()
        self.assertEqual(set(minimal['events']), {
            'port', 'error', 'sample_pos', 'stale_blocks'})
        self.assertEqual(minimal['events'], {
            'port': 1234, 'error': None, 'sample_pos': 0,
            'stale_blocks': 0})
        self.assertTrue(json.dumps(minimal))

    def test_from_engine_like_missing_methods_default(self):
        rt = RuntimeStatus.from_engine_like(types.SimpleNamespace())
        self.assertEqual(rt.haptics()['port'], None)
        self.assertEqual(rt.haptics()['sample_pos'], 0)
        self.assertEqual(rt.debug()['bridge']['stream_mode'], None)
        self.assertEqual(rt.input()['device'], {'connected': False})
        self.assertEqual(rt.calibration()['reason'], 'no_device')


class ImportIsolationTests(unittest.TestCase):
    def test_subprocess_import_and_views_load_no_forbidden_modules(self):
        script = f"""
import sys
sys.path.insert(0, {str(_ROOT)!r})
from ds5.runtime_status import RuntimeStatus, RuntimeSources, SCHEMA_VERSION
assert SCHEMA_VERSION == 1
rt = RuntimeStatus(RuntimeSources())
rt.overview()
rt.haptics()
rt.debug()
rt.live()
rt.input()
rt.calibration()
forbidden = ('numpy', 'scipy', 'gi', 'ds5.engine', 'ds5.bridge',
             'ds5.audio', 'ds5.mic', 'ds5.calibrate')
loaded = [name for name in forbidden if name in sys.modules]
assert not loaded, loaded
"""
        env = os.environ.copy()
        parts = [str(_ROOT)]
        if env.get('PYTHONPATH'):
            parts.append(env['PYTHONPATH'])
        env['PYTHONPATH'] = os.pathsep.join(parts)
        proc = subprocess.run(
            [sys.executable, '-c', script], env=env,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)


class CliStatusTests(unittest.TestCase):
    def _run_cli(self, overview):
        import ds5.cli as cli_mod

        class FakeEngine:
            def __init__(self, cfg, manage_bridge=False):
                self.link = types.SimpleNamespace()
                self.stopped = False

            def start(self):
                return True

            def stop(self):
                self.stopped = True

            def runtime_status(self):
                return types.SimpleNamespace(overview=lambda: overview)

        fake_module = types.SimpleNamespace(Engine=FakeEngine)
        saved_engine = sys.modules.get('ds5.engine')
        saved_sleep = cli_mod.time.sleep
        sys.modules['ds5.engine'] = fake_module
        cli_mod.time.sleep = lambda _delay: None
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out):
                code = cli_mod.cmd_status(None)
        finally:
            cli_mod.time.sleep = saved_sleep
            if saved_engine is None:
                sys.modules.pop('ds5.engine', None)
            else:
                sys.modules['ds5.engine'] = saved_engine
        self.assertEqual(code, 0)
        return out.getvalue()

    def test_status_output_text_exact(self):
        overview = {
            'device': {'path': '/dev/hidraw3', 'bus': 'usb',
                       'battery': 77, 'connected': True},
            'audio': {'available': True, 'haptics': True},
            'mic': {'active': False},
            'error': None,
        }
        self.assertEqual(
            self._run_cli(overview),
            'device: /dev/hidraw3 bus: usb\n'
            'battery: 77\n'
            'audio: True haptics: True mic: False\n')

    def test_status_output_includes_error_line(self):
        overview = {
            'device': {'path': None, 'bus': None, 'battery': None,
                       'connected': False},
            'audio': {'available': False, 'haptics': False},
            'mic': {'active': False},
            'error': 'boom',
        }
        self.assertEqual(
            self._run_cli(overview),
            'device: None bus: None\n'
            'battery: None\n'
            'audio: False haptics: False mic: False\n'
            'error: boom\n')


class RuntimeStatusTelemetryTests(unittest.TestCase):
    TELEMETRY_KEYS = {
        'schema', 'enabled', 'blocks', 'sample_pos', 'block_deadline_late',
        'block_process_ms', 'mixer_process_ms', 'write_ms', 'cue_drain_ms',
        'due_events_late', 'due_latency_samples', 'monitor_underrun_blocks',
        'monitor_short_samples', 'iso_queue_len', 'iso_queue_age_ms',
        'iso_queue_age_available', 'bt_pending_max', 'bt_stream_mode',
        'host_sample_clock_ppm_60s', 'stale_blocks', 'dropped_events',
        'inbox_due_rejected', 'control',
    }

    def test_telemetry_schema_version_and_default_without_provider(self):
        from ds5.runtime_status import TELEMETRY_SCHEMA_VERSION

        self.assertEqual(TELEMETRY_SCHEMA_VERSION, 1)
        self.assertEqual(SCHEMA_VERSION, 1)
        rt = RuntimeStatus(RuntimeSources())
        snap = rt.telemetry()
        self.assertEqual(set(snap), self.TELEMETRY_KEYS)
        self.assertEqual(snap['schema'], 1)
        self.assertIs(snap['enabled'], False)
        self.assertEqual(snap['blocks'], 0)
        self.assertEqual(snap['block_deadline_late'],
                         {'count': 0, 'max_ms': 0.0})
        self.assertEqual(snap['block_process_ms'],
                         {'last': None, 'p50': None, 'p95': None})
        self.assertEqual(snap['iso_queue_age_ms'],
                         {'p50': None, 'p95': None, 'max': None})
        self.assertEqual(snap['bt_stream_mode'], '')
        self.assertIsNone(snap['host_sample_clock_ppm_60s'])
        self.assertEqual(snap['control'], {
            'mode': 'off',
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        })
        self.assertTrue(json.dumps(snap))

        # Six legacy views keep their exact key sets and never expose
        # telemetry.
        self.assertEqual(set(rt.overview()), {
            'device', 'health', 'error', 'audio', 'mic', 'sink', 'bridge',
            'events'})
        self.assertEqual(set(rt.haptics()), {
            'enabled', 'connected', 'path_kind', 'state', 'port', 'error',
            'sample_pos', 'stale_blocks', 'server', 'mixer'})
        self.assertEqual(set(rt.debug()), {
            'input', 'output', 'counters', 'rates', 'capture', 'time',
            'device', 'bridge', 'audio', 'events', 'haptics',
            'calibration'})
        self.assertEqual(set(rt.live()), {
            'input', 'counters', 'rates', 'capture', 'time', 'device'})
        self.assertEqual(set(rt.input()), {'input', 'device', 'time'})
        self.assertEqual(set(rt.calibration()), {
            'available', 'reason', 'message', 'session_active'})

    def test_telemetry_provider_read_once_deep_copied_and_stable(self):
        source = {
            'schema': 1,
            'enabled': True,
            'blocks': 5,
            'sample_pos': 2400,
            'block_process_ms': {'last': 1.25, 'p50': 1.0, 'p95': 2.0},
            'iso_queue_age_ms': {'p50': 1.0, 'p95': 2.0, 'max': 3.0},
            'bt_stream_mode': 'full',
            'unknown_extra': 'ignored',
        }
        counter = _Counter(source)
        rt = RuntimeStatus(RuntimeSources(telemetry=counter))
        first = rt.telemetry()
        self.assertEqual(counter.calls and len(counter.calls), 1)
        self.assertEqual(set(first), self.TELEMETRY_KEYS)
        self.assertNotIn('unknown_extra', first)
        self.assertIs(first['enabled'], True)
        self.assertEqual(first['blocks'], 5)
        self.assertEqual(first['sample_pos'], 2400)
        self.assertEqual(first['block_process_ms'],
                         {'last': 1.25, 'p50': 1.0, 'p95': 2.0})
        self.assertEqual(first['iso_queue_age_ms'],
                         {'p50': 1.0, 'p95': 2.0, 'max': 3.0})
        self.assertEqual(first['bt_stream_mode'], 'full')

        # Mutating the returned container does not affect the source or a
        # subsequent snapshot.
        first['blocks'] = 999
        first['block_process_ms']['p50'] = 999.0
        first['iso_queue_age_ms']['max'] = 999.0
        second = rt.telemetry()
        self.assertEqual(len(counter.calls), 2)
        self.assertEqual(second['blocks'], 5)
        self.assertEqual(second['block_process_ms']['p50'], 1.0)
        self.assertEqual(second['iso_queue_age_ms']['max'], 3.0)
        self.assertEqual(source['blocks'], 5)
        self.assertEqual(source['block_process_ms']['p50'], 1.0)
        self.assertIsNot(first, second)
        self.assertIsNot(first['block_process_ms'],
                         second['block_process_ms'])

    def test_telemetry_provider_failure_and_nonmapping_default(self):
        for provider in (
            lambda: (_ for _ in ()).throw(RuntimeError('boom')),
            lambda: None,
            lambda: ['not', 'a', 'mapping'],
            lambda: 'nonsense',
        ):
            rt = RuntimeStatus(RuntimeSources(telemetry=provider))
            snap = rt.telemetry()
            self.assertEqual(set(snap), self.TELEMETRY_KEYS)
            self.assertEqual(snap['schema'], 1)
            self.assertIs(snap['enabled'], False)
            self.assertEqual(snap['blocks'], 0)

        # Exception providers are called once per view call, and failures
        # never leak out of telemetry().
        calls = []

        def broken():
            calls.append(1)
            raise ValueError('broken provider')

        rt = RuntimeStatus(RuntimeSources(telemetry=broken))
        self.assertEqual(rt.telemetry()['schema'], 1)
        self.assertEqual(len(calls), 1)

    def test_telemetry_partial_snapshot_fills_stable_keys(self):
        def provider():
            return {
                'schema': 99,
                'enabled': True,
                'blocks': 7,
                'block_process_ms': {'last': 2.5},
                'iso_queue_age_ms': {'max': 4.0},
            }

        snap = RuntimeStatus(
            RuntimeSources(telemetry=provider)).telemetry()
        self.assertEqual(set(snap), self.TELEMETRY_KEYS)
        self.assertEqual(snap['schema'], 1)
        self.assertIs(snap['enabled'], True)
        self.assertEqual(snap['blocks'], 7)
        self.assertEqual(snap['block_process_ms'],
                         {'last': 2.5, 'p50': None, 'p95': None})
        self.assertEqual(snap['iso_queue_age_ms'],
                         {'p50': None, 'p95': None, 'max': 4.0})
        self.assertEqual(snap['sample_pos'], 0)
        self.assertEqual(snap['write_ms'], None)

    def test_telemetry_provider_snapshot_property_exception_returns_default(self):
        class BadPropertyProvider:
            @property
            def snapshot(self):
                raise RuntimeError('snapshot property boom')

        rt = RuntimeStatus(RuntimeSources(telemetry=BadPropertyProvider()))
        snap = rt.telemetry()
        self.assertEqual(set(snap), self.TELEMETRY_KEYS)
        self.assertEqual(snap['schema'], 1)
        self.assertIs(snap['enabled'], False)
        self.assertEqual(snap['blocks'], 0)
        self.assertEqual(snap['block_process_ms'],
                         {'last': None, 'p50': None, 'p95': None})

        class BadMethodProvider:
            def snapshot(self):
                raise ValueError('snapshot method boom')

        rt = RuntimeStatus(RuntimeSources(telemetry=BadMethodProvider()))
        snap = rt.telemetry()
        self.assertEqual(set(snap), self.TELEMETRY_KEYS)
        self.assertEqual(snap['schema'], 1)
        self.assertIs(snap['enabled'], False)

    def test_telemetry_provider_object_snapshot_supported(self):
        class Provider:
            def __init__(self):
                self.calls = 0

            def snapshot(self):
                self.calls += 1
                return {'schema': 1, 'enabled': True, 'blocks': 3}

        provider = Provider()
        rt = RuntimeStatus(RuntimeSources(telemetry=provider))
        snap = rt.telemetry()
        self.assertEqual(provider.calls, 1)
        self.assertTrue(snap['enabled'])
        self.assertEqual(snap['blocks'], 3)
        self.assertEqual(set(snap), self.TELEMETRY_KEYS)

    def test_six_views_do_not_read_telemetry_provider(self):
        calls = []

        def provider():
            calls.append(1)
            return {'schema': 1, 'enabled': True, 'blocks': 1}

        rt = RuntimeStatus(RuntimeSources(
            telemetry=provider, clock=lambda: 1.0))
        rt.overview()
        rt.haptics()
        rt.debug()
        rt.live()
        rt.input()
        rt.calibration()
        self.assertEqual(calls, [])
        rt.telemetry()
        self.assertEqual(calls, [1])

    def test_default_telemetry_snapshot_is_deep_copy(self):
        rt = RuntimeStatus(RuntimeSources())
        first = rt.telemetry()
        first['block_deadline_late']['max_ms'] = 42.0
        first['iso_queue_age_ms']['max'] = 42.0
        first['blocks'] = 42
        first['control']['mode'] = 'enforce'
        first['control']['claims'].append({'fields': ['speaker_volume']})
        first['control']['foreign_write_conflicts']['speaker_volume'] = 3
        first['control']['pending_unreleased'].append({'fields': []})
        first['control']['release_failures'].append({'fields': []})
        second = rt.telemetry()
        self.assertEqual(second['block_deadline_late']['max_ms'], 0.0)
        self.assertIsNone(second['iso_queue_age_ms']['max'])
        self.assertEqual(second['blocks'], 0)
        self.assertEqual(second['control'], {
            'mode': 'off',
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        })

    def test_telemetry_control_mapping_copied_and_preserved(self):
        source_control = {
            'mode': 'enforce',
            'claims': [{'fields': ['speaker_volume'], 'owner': 'app'}],
            'foreign_write_conflicts': {'speaker_volume': 2},
            'pending_unreleased': [],
            'release_failures': [{
                'fields': ['speaker_volume'],
                'attempts': 2,
                'error_code': 'write_failed',
                'error_message': 'boom',
                'last_attempt_monotonic': 1.5,
            }],
            'extra_key': {'nested': [1, 2]},
        }
        source = {'schema': 1, 'controls': None, 'control': source_control}
        rt = RuntimeStatus(RuntimeSources(telemetry=lambda: source))
        first = rt.telemetry()
        self.assertEqual(set(first), self.TELEMETRY_KEYS)
        self.assertEqual(set(first['control']), set(source_control))
        self.assertEqual(first['control']['mode'], 'enforce')
        self.assertEqual(first['control']['extra_key'],
                         {'nested': [1, 2]})
        # Mutating the projection never reaches the provider source.
        first['control']['claims'].append({'fields': ['mic_volume']})
        first['control']['foreign_write_conflicts']['mic_volume'] = 9
        first['control']['release_failures'][0]['fields'].append('mic_volume')
        first['control']['extra_key']['nested'].append(3)
        second = rt.telemetry()
        self.assertEqual(second['control'], source_control)
        self.assertIsNot(first['control'], second['control'])

        # Partial control mappings keep every fixed default key.
        partial = RuntimeStatus(RuntimeSources(telemetry=lambda: {
            'control': {'mode': 'observe'}})).telemetry()
        self.assertEqual(partial['control'], {
            'mode': 'observe',
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        })

        from collections.abc import Mapping

        class RaisingMapping(Mapping):
            def __getitem__(self, key):
                raise RuntimeError('mapping boom')

            def __iter__(self):
                raise RuntimeError('mapping boom')

            def __len__(self):
                return 0

        broken = RuntimeStatus(RuntimeSources(telemetry=lambda: {
            'control': RaisingMapping()})).telemetry()
        self.assertEqual(broken['control'], {
            'mode': 'off',
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        })

    def test_telemetry_control_provider_exception_returns_default(self):
        def provider():
            raise RuntimeError('control provider boom')

        snap = RuntimeStatus(RuntimeSources(telemetry=provider)).telemetry()
        self.assertEqual(set(snap), self.TELEMETRY_KEYS)
        self.assertEqual(snap['control'], {
            'mode': 'off',
            'claims': [],
            'foreign_write_conflicts': {},
            'pending_unreleased': [],
            'release_failures': [],
        })

    def test_from_engine_like_without_telemetry_is_compatible(self):
        rt = RuntimeStatus.from_engine_like(types.SimpleNamespace())
        snap = rt.telemetry()
        self.assertEqual(set(snap), self.TELEMETRY_KEYS)
        self.assertEqual(snap['schema'], 1)
        self.assertIs(snap['enabled'], False)
        self.assertEqual(snap['blocks'], 0)
        # Legacy views still work for minimal engine-like objects.
        self.assertEqual(rt.haptics()['sample_pos'], 0)
        self.assertEqual(rt.input()['device'], {'connected': False})

    def test_from_engine_like_reads_public_telemetry_only_when_requested(self):
        calls = []

        class FakeEngine:
            def telemetry(self):
                calls.append(1)
                return {'schema': 1, 'enabled': True, 'blocks': 4}

        rt = RuntimeStatus.from_engine_like(FakeEngine())
        self.assertEqual(calls, [])
        rt.overview()
        rt.haptics()
        rt.debug()
        rt.live()
        rt.input()
        rt.calibration()
        self.assertEqual(calls, [])
        snap = rt.telemetry()
        self.assertEqual(calls, [1])
        self.assertTrue(snap['enabled'])
        self.assertEqual(snap['blocks'], 4)

        class ObjectEngine:
            class _T:
                def snapshot(self):
                    return {'schema': 1, 'enabled': True, 'blocks': 6}

            latency_telemetry = _T()
            telemetry = _T()

        # An object-valued telemetry attribute with .snapshot() is supported;
        # latency_telemetry is also accepted when telemetry is absent.
        obj_rt = RuntimeStatus.from_engine_like(ObjectEngine())
        self.assertEqual(obj_rt.telemetry()['blocks'], 6)



class RuntimeStatusCapabilitiesTests(unittest.TestCase):
    def _capabilities(self):
        from ds5.capabilities import (
            CAPABILITY_KEYS, MODEL_DUALSENSE, LINK_USB_WIRED,
            capability_table,
        )
        from ds5.device_identity import DeviceIdentity, FirmwareSnapshot
        table = capability_table(MODEL_DUALSENSE, LINK_USB_WIRED)
        return table.__class__(
            schema=1,
            model=table.model,
            product_id=table.product_id,
            vendor_id=table.vendor_id,
            is_edge=table.is_edge,
            link_kind=table.link_kind,
            identity=DeviceIdentity(
                device_key='a' * 32, source='usb_serial',
                model=table.model, transport='usb', link_kind=table.link_kind),
            firmware=FirmwareSnapshot(
                source='usb_live_0x20', build_date='Jul  4 2025',
                fingerprint='f' * 64, usable_for_profile=True),
            haptic=table.haptic,
            audio=table.audio,
            features=table.features,
            degraded=table.degraded,
        ), CAPABILITY_KEYS

    def test_provider_none_preserves_six_views_and_schema_version(self):
        sources, _counters, _values = _rich_sources()
        rt = RuntimeStatus(sources)
        self.assertEqual(SCHEMA_VERSION, 1)
        legacy_overview_keys = {
            'device', 'health', 'error', 'audio', 'mic', 'sink', 'bridge',
            'events',
        }
        legacy_debug_keys = {
            'input', 'output', 'counters', 'rates', 'capture', 'time',
            'device', 'bridge', 'audio', 'events', 'haptics', 'calibration',
        }
        self.assertEqual(set(rt.overview()), legacy_overview_keys)
        self.assertEqual(set(rt.debug()), legacy_debug_keys)
        for view in ('haptics', 'live', 'input', 'calibration'):
            self.assertNotIn('capabilities', getattr(rt, view)())
        # Explicit None provider and absent provider are identical.
        rt2 = RuntimeStatus(RuntimeSources(
            status=lambda: {'error': None}, capabilities=lambda: None))
        self.assertEqual(set(rt2.overview()), legacy_overview_keys)
        self.assertNotIn('capabilities', rt2.debug())

    def test_enabled_provider_adds_fixed_keys_only_to_overview_and_debug(self):
        from ds5.capabilities import CAPABILITY_KEYS
        caps, expected_keys = self._capabilities()
        calls = []

        def provider():
            calls.append(1)
            return caps

        sources, _counters, _values = _rich_sources(
            capabilities=provider)
        rt = RuntimeStatus(sources)
        expected = caps.as_dict()
        overview = rt.overview()
        self.assertEqual(len(calls), 1)
        self.assertIn('capabilities', overview)
        self.assertEqual(set(overview['capabilities']), set(CAPABILITY_KEYS))
        self.assertEqual(overview['capabilities'], expected)
        debug = rt.debug()
        self.assertEqual(len(calls), 2)
        self.assertIn('capabilities', debug)
        self.assertEqual(set(debug['capabilities']), set(CAPABILITY_KEYS))
        self.assertEqual(debug['capabilities'], expected)
        for name in ('haptics', 'live', 'input', 'calibration', 'telemetry'):
            self.assertNotIn('capabilities', getattr(rt, name)())
        self.assertEqual(len(calls), 2)  # only overview + debug call provider

    def test_capabilities_are_deep_copied_and_provider_errors_tolerated(self):
        caps, _keys = self._capabilities()
        payload = caps.as_dict()

        def provider():
            return payload

        rt = RuntimeStatus(RuntimeSources(capabilities=provider))
        first = rt.overview()['capabilities']
        first['features']['speaker'] = False
        first['identity']['device_key'] = 'tampered'
        first['degraded'].append('tampered')
        second = rt.overview()['capabilities']
        self.assertTrue(second['features']['speaker'])
        self.assertEqual(second['identity']['device_key'], 'a' * 32)
        self.assertEqual(second['degraded'], [])
        debug = rt.debug()
        self.assertEqual(debug['capabilities']['identity']['device_key'],
                         'a' * 32)

        class RaisingProvider:
            def as_dict(self):
                raise RuntimeError('as_dict boom')

        for bad in (lambda: (_ for _ in ()).throw(RuntimeError('boom')),
                    lambda: RaisingProvider(), lambda: 42,
                    lambda: None):
            sources = RuntimeSources(
                status=lambda: {}, capabilities=bad)
            rt_bad = RuntimeStatus(sources)
            self.assertNotIn('capabilities', rt_bad.overview())
            self.assertNotIn('capabilities', rt_bad.debug())

        # Malformed non-None mapping is tolerated as an optional key only;
        # object with as_dict returning non-mapping degrades to no key.
        class BadObject:
            def as_dict(self):
                return 'not-a-mapping'

        rt_bad = RuntimeStatus(RuntimeSources(
            status=lambda: {}, capabilities=lambda: BadObject()))
        self.assertNotIn('capabilities', rt_bad.overview())
        self.assertNotIn('capabilities', rt_bad.debug())

    def test_from_engine_like_supports_optional_capabilities(self):
        caps, _keys = self._capabilities()
        expected = caps.as_dict()

        class NoCapabilitiesEngine:
            status = {}
            link = None

        rt = RuntimeStatus.from_engine_like(NoCapabilitiesEngine())
        self.assertNotIn('capabilities', rt.overview())
        self.assertNotIn('capabilities', rt.debug())

        class MethodEngine:
            status = {}
            link = None

            def device_capabilities(self):
                return caps

        rt2 = RuntimeStatus.from_engine_like(MethodEngine())
        self.assertEqual(rt2.overview()['capabilities'], expected)
        self.assertEqual(rt2.debug()['capabilities'], expected)

        class AttributeEngine:
            status = {}
            link = None
            capabilities_snapshot = caps

        rt3 = RuntimeStatus.from_engine_like(AttributeEngine())
        self.assertEqual(rt3.overview()['capabilities'], expected)

        class RaisingEngine:
            status = {}
            link = None

            def device_capabilities(self):
                raise RuntimeError('boom')

        rt4 = RuntimeStatus.from_engine_like(RaisingEngine())
        self.assertNotIn('capabilities', rt4.overview())
        self.assertNotIn('capabilities', rt4.debug())

        # Legacy debug_snapshot + capabilities provider still adds the key.
        class LegacyDebugEngine(MethodEngine):
            def debug_snapshot(self):
                return {'input': None, 'output': None, 'counters': {},
                        'rates': {}, 'capture': {}, 'time': 0.0,
                        'device': {}, 'bridge': {}, 'audio': {},
                        'events': {}, 'haptics': {}, 'calibration': {}}

        rt5 = RuntimeStatus.from_engine_like(LegacyDebugEngine())
        self.assertEqual(rt5.debug()['capabilities'], expected)

if __name__ == '__main__':
    unittest.main()
