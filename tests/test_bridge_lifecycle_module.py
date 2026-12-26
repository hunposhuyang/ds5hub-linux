"""BridgeLifecycle module tests (lifecycle ownership, observation, leases)."""
from __future__ import annotations

import sys
import threading
import time
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ds5.bridge_lifecycle import (  # noqa: E402
    OBSERVATION_KEYS,
    BridgeLifecycle,
    LegacyBridgeObservationAdapter,
    ProductionBridgeObservationPort,
)


class FakeClock:
    def __init__(self, now=100.0):
        self.now = float(now)

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += float(seconds)


def _observation(running=False, error=None, **overrides):
    result = {
        'running': bool(running),
        'backend_present': running,
        'mic_status_available': False,
        'error': error,
        'driver_state': None,
        'driver_error': None,
        'cleanup_errors': [],
        'metrics': {},
        'mic': None,
    }
    result.update(overrides)
    return result


class FakeBridge:
    """Minimal production-shaped Bridge double with observe()."""

    def __init__(self, *, start_result=True, start_error=None):
        self.running_state = False
        self.error = None
        self.start_result = start_result
        self.start_error = start_error
        self.started = 0
        self.stopped = 0
        self.observe_calls = []

    def start(self):
        self.started += 1
        if self.start_result:
            self.running_state = True
        else:
            self.error = self.start_error or 'start failed'
        return self.start_result

    def stop(self):
        self.stopped += 1
        self.running_state = False

    def observe(self, include_metrics=True):
        self.observe_calls.append(bool(include_metrics))
        return _observation(
            running=self.running_state,
            error=self.error,
            metrics={'stream_mode': 'FULL'} if include_metrics else {},
        )


class BridgeLifecycleFactoryTests(unittest.TestCase):
    def test_fake_factory_injection_construction_callbacks_and_usb_stop(self):
        status = {
            'bridge': 'off',
            'bridge_error': None,
            'bridge_driver_state': None,
            'bridge_driver_error': None,
            'bridge_cleanup_errors': [],
        }
        created = []
        configured = []
        attached = []
        detached = []
        running_callbacks = []
        auto = {'enabled': True}
        devs = []

        def factory(**kwargs):
            bridge = FakeBridge()
            bridge.kwargs = kwargs
            created.append(bridge)
            return bridge

        lifecycle = BridgeLifecycle(
            status=status,
            factory=factory,
            find_device=lambda bus=None: object() if bus == 'bt' else None,
            enumerate_devices=lambda: list(devs),
            auto_enabled=lambda: auto['enabled'],
            running_predicate=lambda: True,
            factory_kwargs_provider=lambda: {
                'backend_options': 'opts',
                'control_arbiter_mode': 'observe',
            },
            configure_bridge=lambda bridge: configured.append(bridge),
            on_bridge_attached=lambda bridge: attached.append(bridge),
            on_bridge_detached=lambda bridge: detached.append(bridge),
            on_bridge_running=lambda bridge: running_callbacks.append(bridge),
        )

        lifecycle.tick()
        self.assertEqual(len(created), 1)
        bridge = created[0]
        self.assertEqual(bridge.kwargs, {
            'backend_options': 'opts',
            'control_arbiter_mode': 'observe',
        })
        self.assertEqual(configured, [bridge])
        self.assertEqual(attached, [bridge])
        self.assertEqual(running_callbacks, [bridge])
        self.assertEqual(bridge.started, 1)
        self.assertIs(lifecycle.current(), bridge)
        self.assertEqual(status['bridge'], 'running')
        self.assertIsNone(status['bridge_error'])
        self.assertTrue(lifecycle.running())
        self.assertTrue(lifecycle.present())

        # A healthy running bridge is observed again for lightweight refresh.
        lifecycle.tick()
        self.assertEqual(len(created), 1)
        self.assertEqual(running_callbacks, [bridge, bridge])
        self.assertEqual(bridge.stopped, 0)

        # A physical USB pad wins over the running bridge.
        devs.append(types.SimpleNamespace(bus='usb', virtual=False))
        lifecycle.tick()
        self.assertEqual(bridge.stopped, 1)
        self.assertIsNone(lifecycle.current())
        self.assertEqual(detached, [bridge])
        self.assertEqual(status['bridge'], 'usb')

        # Auto disabled with no USB device publishes 'off' and stops nothing.
        devs.clear()
        auto['enabled'] = False
        lifecycle.tick()
        self.assertEqual(status['bridge'], 'off')
        self.assertEqual(bridge.stopped, 1)

    def test_factory_typeerror_legacy_signature_fallbacks(self):
        class BackendOptionsOnly:
            def __init__(self, backend_options=None):
                self.backend_options = backend_options
                self.running = False

            def start(self):
                self.running = True
                return True

            def stop(self):
                self.running = False

            def observe(self, include_metrics=True):
                return _observation(running=self.running)

        class ZeroArg:
            def __init__(self):
                self.running = False
                self.created = True

            def start(self):
                self.running = True
                return True

            def stop(self):
                self.running = False

            def observe(self, include_metrics=True):
                return _observation(running=self.running)

        for factory, kwargs, expected in (
                (BackendOptionsOnly,
                 {'backend_options': 'opts',
                  'control_arbiter_mode': 'observe'},
                 'opts'),
                (ZeroArg, {'backend_options': 'opts'}, True),
        ):
            with self.subTest(factory=factory.__name__):
                lifecycle = BridgeLifecycle(
                    factory=factory,
                    find_device=lambda bus=None: object(),
                    enumerate_devices=lambda: [],
                    auto_enabled=lambda: True,
                    running_predicate=lambda: True,
                    factory_kwargs_provider=lambda kw=kwargs: dict(kw),
                )
                lifecycle.tick()
                bridge = lifecycle.current()
                self.assertIsNotNone(bridge)
                if expected is True:
                    self.assertTrue(getattr(bridge, 'created', False))
                else:
                    self.assertEqual(bridge.backend_options, expected)

    def test_generation_gate_blocks_stale_tick(self):
        generation = {'value': 2}
        created = []

        def factory(**kwargs):
            bridge = FakeBridge()
            created.append(bridge)
            return bridge

        lifecycle = BridgeLifecycle(
            factory=factory,
            find_device=lambda bus=None: object(),
            enumerate_devices=lambda: [],
            auto_enabled=lambda: True,
            running_predicate=lambda: True,
            generation_provider=lambda: generation['value'],
        )
        lifecycle.tick(1)
        self.assertEqual(created, [])
        lifecycle.tick(2)
        self.assertEqual(len(created), 1)
        generation['value'] = 3
        lifecycle.tick(2)
        self.assertEqual(len(created), 1)


class BridgeLifecycleRetryTests(unittest.TestCase):
    def test_start_failure_retry_backoff_is_five_seconds(self):
        clock = FakeClock(100.0)
        created = []
        find_calls = []

        def make_bridge(**kwargs):
            bridge = FakeBridge(start_result=False,
                                start_error='permission denied')
            created.append(bridge)
            return bridge

        lifecycle = BridgeLifecycle(
            clock=clock,
            factory=make_bridge,
            find_device=lambda bus=None: find_calls.append(bus) or object(),
            enumerate_devices=lambda: [],
            auto_enabled=lambda: True,
            running_predicate=lambda: True,
        )
        lifecycle.tick()
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].stopped, 1)
        self.assertEqual(lifecycle.status['bridge'], 'error')
        self.assertIn('permission denied',
                      lifecycle.status['bridge_error'] or '')
        self.assertEqual(lifecycle.retry_at, 105.0)
        self.assertIsNone(lifecycle.current())

        clock.advance(4.9)
        lifecycle.tick()
        self.assertEqual(len(created), 1)
        self.assertEqual(len(find_calls), 1)

        clock.advance(0.1)
        lifecycle.tick()
        self.assertEqual(len(created), 2)
        self.assertEqual(len(find_calls), 2)

    def test_cleanup_retry_backoff_doubles_from_five_to_sixty(self):
        clock = FakeClock(100.0)

        class StuckCleanupBridge:
            error = 'cleanup failed'
            driver_state = 'restore_failed'
            driver_error = 'restore failed'
            cleanup_errors = ['restore failed']
            hidden_modes = {'/dev/input/event9': 0o600}
            running = False

            def __init__(self):
                self.stop_calls = 0

            def stop(self):
                self.stop_calls += 1

            def observe(self, include_metrics=True):
                return _observation(
                    running=False,
                    error=self.error,
                    driver_state=self.driver_state,
                    driver_error=self.driver_error,
                    cleanup_errors=list(self.cleanup_errors),
                )

        bridge = StuckCleanupBridge()
        status = {
            'bridge': 'off',
            'bridge_error': None,
            'bridge_driver_state': None,
            'bridge_driver_error': None,
            'bridge_cleanup_errors': [],
        }
        lifecycle = BridgeLifecycle(
            status=status,
            clock=clock,
            auto_enabled=lambda: False,
            running_predicate=lambda: True,
            find_device=lambda bus=None: None,
            enumerate_devices=lambda: [],
        )
        lifecycle.set_current(bridge)
        lifecycle.stop()
        self.assertEqual(lifecycle.cleanup_retry, bridge)
        self.assertEqual(lifecycle.cleanup_retry_at, 105.0)
        self.assertEqual(lifecycle.cleanup_retry_delay, 5.0)

        delays = []
        for _ in range(5):
            clock.advance(lifecycle.cleanup_retry_at - clock.now)
            lifecycle.tick()
            delays.append(lifecycle.cleanup_retry_delay)
        self.assertEqual(delays, [10.0, 20.0, 40.0, 60.0, 60.0])
        self.assertEqual(bridge.stop_calls, 6)
        self.assertIs(lifecycle.cleanup_retry, bridge)
        self.assertEqual(status['bridge_cleanup_errors'],
                         ['restore failed'])

    def test_cleanup_retry_blocks_new_bridge_until_cleanup_recovers(self):
        clock = FakeClock(100.0)
        created = []

        class CleanupBridge:
            error = 'cleanup failed'
            driver_state = 'restore_failed'
            driver_error = 'restore failed'
            cleanup_errors = ['restore failed']
            hidden_modes = {'/dev/input/event9': 0o600}

            def __init__(self):
                self.stop_calls = 0
                self.recover = False

            def stop(self):
                self.stop_calls += 1
                if self.recover:
                    self.error = None
                    self.driver_state = 'restored'
                    self.driver_error = None
                    self.cleanup_errors = []
                    self.hidden_modes = {}

            def observe(self, include_metrics=True):
                return _observation(
                    running=False,
                    error=self.error,
                    driver_state=self.driver_state,
                    driver_error=self.driver_error,
                    cleanup_errors=list(self.cleanup_errors),
                )

        def make_bridge(**kwargs):
            bridge = FakeBridge()
            bridge.driver_state = 'restored'
            bridge.driver_error = None
            bridge.cleanup_errors = []
            created.append(bridge)
            return bridge

        stuck = CleanupBridge()
        lifecycle = BridgeLifecycle(
            clock=clock,
            factory=make_bridge,
            find_device=lambda bus=None: object(),
            enumerate_devices=lambda: [],
            auto_enabled=lambda: True,
            running_predicate=lambda: True,
        )
        lifecycle.set_current(stuck)
        lifecycle.stop()
        self.assertIs(lifecycle.cleanup_retry, stuck)

        clock.advance(5.0)
        lifecycle.tick()
        # Retry ran but cleanup still failed: no new bridge may start.
        self.assertEqual(stuck.stop_calls, 2)
        self.assertEqual(created, [])
        self.assertIs(lifecycle.cleanup_retry, stuck)
        self.assertIsNone(lifecycle.current())

        stuck.recover = True
        clock.advance(10.0)
        lifecycle.tick()
        self.assertEqual(stuck.stop_calls, 3)
        self.assertIsNone(lifecycle.cleanup_retry)
        self.assertEqual(len(created), 1)
        self.assertIs(lifecycle.current(), created[0])
        self.assertEqual(lifecycle.status['bridge'], 'running')
        self.assertEqual(lifecycle.status['bridge_driver_state'], 'restored')
        self.assertEqual(lifecycle.status['bridge_cleanup_errors'], [])

    def test_retry_cleanup_now_ignores_backoff_and_clears_when_recovered(self):
        clock = FakeClock(100.0)

        class RecoveringBridge:
            error = 'cleanup failed'
            driver_state = 'restore_failed'
            driver_error = 'restore failed'
            cleanup_errors = ['restore failed']
            hidden_modes = {'/dev/input/event9': 0o600}

            def __init__(self):
                self.stop_calls = 0

            def stop(self):
                self.stop_calls += 1
                if self.stop_calls >= 2:
                    self.error = None
                    self.driver_state = 'restored'
                    self.driver_error = None
                    self.cleanup_errors = []
                    self.hidden_modes = {}

            def observe(self, include_metrics=True):
                return _observation(
                    running=False,
                    error=self.error,
                    driver_state=self.driver_state,
                    driver_error=self.driver_error,
                    cleanup_errors=list(self.cleanup_errors),
                )

        bridge = RecoveringBridge()
        status = {
            'bridge': 'off',
            'bridge_error': None,
            'bridge_driver_state': None,
            'bridge_driver_error': None,
            'bridge_cleanup_errors': [],
        }
        lifecycle = BridgeLifecycle(status=status, clock=clock)
        lifecycle.set_current(bridge)
        lifecycle.stop()
        self.assertEqual(bridge.stop_calls, 1)
        self.assertIs(lifecycle.cleanup_retry, bridge)
        lifecycle.retry_cleanup_now()
        self.assertEqual(bridge.stop_calls, 2)
        self.assertIsNone(lifecycle.cleanup_retry)
        self.assertEqual(lifecycle.cleanup_retry_at, 0.0)
        self.assertEqual(status['bridge_driver_state'], 'restored')
        self.assertEqual(status['bridge_cleanup_errors'], [])


class BridgeLifecycleLeaseTests(unittest.TestCase):
    def test_lease_wait_and_nonblocking_protocol(self):
        lifecycle = BridgeLifecycle()
        self.assertTrue(lifecycle.acquire_lease(wait=False))
        self.assertFalse(lifecycle.acquire_lease(wait=False))
        self.assertTrue(lifecycle.busy)
        self.assertTrue(lifecycle.present())

        acquired = threading.Event()

        def waiter():
            if lifecycle.acquire_lease(wait=True):
                acquired.set()
                lifecycle.release_lease()

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        time.sleep(0.02)
        self.assertFalse(acquired.is_set())
        lifecycle.release_lease()
        self.assertTrue(acquired.wait(1.0))
        thread.join(1.0)
        self.assertFalse(lifecycle.busy)
        self.assertFalse(thread.is_alive())

    def test_lease_context_manager_releases_and_requires_running(self):
        running = {'value': False}
        lifecycle = BridgeLifecycle(
            running_predicate=lambda: running['value'])
        with lifecycle.lease(wait=False, require_running=True) as held:
            self.assertFalse(held)
        self.assertFalse(lifecycle.busy)
        running['value'] = True
        with lifecycle.lease(wait=False, require_running=True) as held:
            self.assertTrue(held)
            self.assertTrue(lifecycle.busy)
        self.assertFalse(lifecycle.busy)

    def test_concurrent_stop_uses_single_busy_lease(self):
        started = threading.Event()
        release = threading.Event()

        class BlockingStopBridge:
            def __init__(self):
                self.stop_calls = 0
                self.stopped = False

            def stop(self):
                self.stop_calls += 1
                started.set()
                release.wait(2.0)
                self.stopped = True

            def observe(self, include_metrics=True):
                return _observation(running=False)

        bridge = BlockingStopBridge()
        status = {
            'bridge': 'running',
            'bridge_error': None,
            'bridge_driver_state': None,
            'bridge_driver_error': None,
            'bridge_cleanup_errors': [],
        }
        lifecycle = BridgeLifecycle(status=status)
        lifecycle.set_current(bridge)
        results = []

        def call_stop():
            results.append(lifecycle.stop())

        first = threading.Thread(target=call_stop, daemon=True)
        second = threading.Thread(target=call_stop, daemon=True)
        first.start()
        self.assertTrue(started.wait(1.0))
        self.assertTrue(lifecycle.busy)
        self.assertTrue(lifecycle.present())
        second.start()
        time.sleep(0.05)
        self.assertTrue(second.is_alive())
        # A tick cannot enter while the stop lease is held.
        lifecycle.tick()
        release.set()
        first.join(2.0)
        second.join(2.0)
        self.assertFalse(first.is_alive())
        self.assertFalse(second.is_alive())
        self.assertEqual(bridge.stop_calls, 1)
        self.assertFalse(lifecycle.busy)
        self.assertIsNone(lifecycle.current())
        self.assertEqual(status['bridge'], 'off')
        self.assertIn(bridge, results)
        self.assertIn(None, results)

    def test_stop_and_tick_skip_when_engine_not_running(self):
        created = []
        lifecycle = BridgeLifecycle(
            factory=lambda **kwargs: created.append(kwargs) or FakeBridge(),
            find_device=lambda bus=None: object(),
            enumerate_devices=lambda: [],
            auto_enabled=lambda: True,
            running_predicate=lambda: False,
        )
        lifecycle.tick()
        self.assertEqual(created, [])
        self.assertFalse(lifecycle.busy)


class BridgeLifecycleObservationTests(unittest.TestCase):
    def test_observation_is_lock_free_and_fixed_nine_keys(self):
        lifecycle = BridgeLifecycle(
            auto_enabled=lambda: True,
            running_predicate=lambda: True,
            find_device=lambda bus=None: None,
            enumerate_devices=lambda: [],
        )
        probe_results = []

        class ProbeBridge:
            def observe(self, include_metrics=True):
                done = threading.Event()

                def probe():
                    with lifecycle.cond:
                        done.set()

                thread = threading.Thread(target=probe, daemon=True)
                thread.start()
                probe_results.append(done.wait(0.5))
                thread.join(1.0)
                # Deliberately partial observe payload: lifecycle normalizes.
                return {
                    'running': False,
                    'error': 'observed exact error',
                    'metrics': {'stream_mode': 'FULL'},
                }

            def stop(self):
                pass

        bridge = ProbeBridge()
        lifecycle.set_current(bridge)
        lifecycle.tick()
        self.assertEqual(len(probe_results), 2)
        self.assertTrue(all(probe_results), probe_results)
        state = lifecycle.status
        self.assertEqual(state['bridge'], 'error')
        self.assertEqual(state['bridge_error'], 'observed exact error')

        observation = lifecycle.observe(bridge)
        self.assertEqual(set(observation), set(OBSERVATION_KEYS))
        self.assertEqual(len(observation), 9)
        self.assertFalse(observation['running'])
        self.assertEqual(observation['metrics'], {'stream_mode': 'FULL'})
        self.assertEqual(observation['mic'], None)
        self.assertEqual(observation['cleanup_errors'], [])

    def test_observe_completes_while_another_thread_holds_state_lock(self):
        lifecycle = BridgeLifecycle()
        bridge = FakeBridge()
        bridge.running_state = True
        held = threading.Event()
        release = threading.Event()

        def holder():
            with lifecycle.cond:
                held.set()
                release.wait(2.0)

        holder_thread = threading.Thread(target=holder, daemon=True)
        holder_thread.start()
        self.assertTrue(held.wait(1.0))
        result = {}
        worker = threading.Thread(
            target=lambda: result.setdefault(
                'obs', lifecycle.observe(bridge, include_metrics=False)),
            daemon=True)
        try:
            worker.start()
            worker.join(0.5)
            self.assertFalse(worker.is_alive(),
                             'observe blocked on the lifecycle state lock')
            self.assertTrue(result['obs']['running'])
        finally:
            release.set()
            holder_thread.join(2.0)

    def test_production_adapter_never_reads_running_property_or_legacy_fields(
            self):
        from ds5.bridge import Bridge

        bridge = Bridge()
        backend = types.SimpleNamespace(
            stop=threading.Event(),
            error='bt link lost',
            mic_status=lambda: None,
            mic_summary=lambda: None,
        )
        backend.stop.set()
        bridge.backend = backend
        bridge._running = True
        bridge._error = None
        lifecycle = BridgeLifecycle()
        observation = lifecycle.observe(bridge, include_metrics=False)
        self.assertFalse(observation['running'])
        self.assertTrue(observation['backend_present'])
        self.assertTrue(observation['mic_status_available'])
        self.assertIn('bt link lost', observation['error'])
        # Reading observation must not trigger Bridge.running's lazy _error.
        self.assertIsNone(bridge._error)
        self.assertFalse(lifecycle.running(bridge))
        self.assertIsNone(bridge._error)

        class HostileRunningBridge:
            def __init__(self):
                self.running_reads = 0
                self.observe_calls = 0

            @property
            def running(self):
                self.running_reads += 1
                raise AssertionError('running property must not be read')

            def observe(self, include_metrics=True):
                self.observe_calls += 1
                return _observation(running=True)

        hostile = HostileRunningBridge()
        lifecycle.set_current(hostile)
        self.assertTrue(lifecycle.running())
        lifecycle.tick()
        self.assertEqual(hostile.running_reads, 0)
        self.assertGreaterEqual(hostile.observe_calls, 1)

    def test_legacy_double_fallback_and_hostile_field_isolation(self):
        class LegacyBackend:
            error = 'legacy backend error'

            def mic_status(self):
                return {'active': True, 'level': 0.25}

            def mic_summary(self):
                return {
                    'packets': 2, 'enabled': True, 'stream_active': True}

        class LegacyBridge:
            running = True
            error = None
            backend = LegacyBackend()
            driver_state = 'detached'
            driver_error = None
            cleanup_errors = ['cleanup']

            def debug_metrics(self):
                return {'stream_mode': 'full'}

        lifecycle = BridgeLifecycle()
        observation = lifecycle.observe(
            LegacyBridge(), include_metrics=True)
        self.assertEqual(set(observation), set(OBSERVATION_KEYS))
        self.assertTrue(observation['running'])
        self.assertTrue(observation['backend_present'])
        self.assertTrue(observation['mic_status_available'])
        self.assertEqual(observation['error'], 'legacy backend error')
        self.assertEqual(observation['metrics'], {'stream_mode': 'full'})
        self.assertEqual(observation['mic'], {
            'packets': 2, 'enabled': True, 'stream_active': True})
        self.assertEqual(observation['driver_state'], 'detached')
        self.assertEqual(observation['cleanup_errors'], ['cleanup'])
        self.assertEqual(lifecycle.mic_status(LegacyBridge()),
                         {'active': True, 'level': 0.25})

        class HostileBackend:
            @property
            def error(self):
                raise RuntimeError('backend error boom')

            @property
            def mic_status(self):
                raise RuntimeError('backend mic boom')

        class HostileLegacyBridge:
            running = True
            error = None
            backend = HostileBackend()

        observation = lifecycle.observe(
            HostileLegacyBridge(), include_metrics=False)
        self.assertTrue(observation['running'])
        self.assertTrue(observation['backend_present'])
        self.assertFalse(observation['mic_status_available'])
        self.assertIsNone(observation['error'])
        with self.assertRaises(AttributeError):
            lifecycle.mic_status(HostileLegacyBridge())

        # The strict production port does not read legacy public fields.
        strict = ProductionBridgeObservationPort()
        strict_obs = strict.observe(LegacyBridge(), include_metrics=True)
        self.assertEqual(set(strict_obs), set(OBSERVATION_KEYS))
        self.assertFalse(strict_obs['running'])
        self.assertFalse(strict_obs['backend_present'])
        self.assertIsNone(strict_obs['error'])
        self.assertEqual(strict_obs['metrics'], {})
        with self.assertRaises(AttributeError):
            strict.mic_status(LegacyBridge())

        adapter = LegacyBridgeObservationAdapter(strict)
        self.assertTrue(adapter.observe(LegacyBridge())['running'])

    def test_observe_signature_variants_and_metrics_gate(self):
        class PositionalOnly:
            def __init__(self):
                self.flags = []

            def observe(self, include_metrics):
                self.flags.append(include_metrics)
                return {'running': True, 'metrics': {'x': 1}}

        class NoArg:
            def __init__(self):
                self.calls = 0

            def observe(self):
                self.calls += 1
                return {'running': True}

        lifecycle = BridgeLifecycle()
        positional = PositionalOnly()
        observation = lifecycle.observe(
            positional, include_metrics=True)
        self.assertTrue(observation['running'])
        self.assertEqual(observation['metrics'], {'x': 1})
        observation = lifecycle.observe(
            positional, include_metrics=False)
        self.assertEqual(positional.flags, [True, False])
        no_arg = NoArg()
        self.assertTrue(lifecycle.observe(no_arg)['running'])
        self.assertEqual(no_arg.calls, 1)

    def test_snapshot_reports_state_and_observes_outside_lock(self):
        calls = []

        class SnapshotBridge:
            def observe(self, include_metrics=True):
                calls.append(bool(include_metrics))
                return _observation(
                    running=True,
                    metrics={'stream_mode': 'FULL'} if include_metrics else {})

        lifecycle = BridgeLifecycle(running_predicate=lambda: True)
        bridge = SnapshotBridge()
        lifecycle.set_current(bridge)
        snap = lifecycle.snapshot(include_metrics=True)
        self.assertIs(snap['current'], bridge)
        self.assertTrue(snap['present'])
        self.assertFalse(snap['busy'])
        self.assertTrue(snap['running'])
        self.assertEqual(snap['observation']['metrics'],
                         {'stream_mode': 'FULL'})
        self.assertEqual(calls, [True])
        self.assertEqual(snap['retry_at'], 0.0)
        self.assertIsNone(snap['cleanup_retry'])
        self.assertFalse(snap['cleanup_pending'])
        self.assertEqual(snap['cleanup_retry_at'], 0.0)
        self.assertEqual(snap['cleanup_retry_delay'], 5.0)


class BridgeLifecycleErrorDiagnosticsTests(unittest.TestCase):
    def test_error_merge_is_stripped_deduplicated_and_keeps_order(self):
        status = {
            'bridge': 'off',
            'bridge_error': None,
            'bridge_driver_state': None,
            'bridge_driver_error': None,
            'bridge_cleanup_errors': [],
        }
        lifecycle = BridgeLifecycle(status=status)
        lifecycle.merge_error(None)
        lifecycle.merge_error('')
        lifecycle.merge_error('   ')
        self.assertIsNone(status['bridge_error'])
        lifecycle.merge_error('  first failure  ')
        self.assertEqual(status['bridge_error'], 'first failure')
        lifecycle.merge_error('first failure')
        self.assertEqual(status['bridge_error'], 'first failure')
        lifecycle.merge_error('second failure')
        self.assertEqual(status['bridge_error'],
                         'first failure; second failure')
        lifecycle.merge_error('failure')
        self.assertEqual(status['bridge_error'],
                         'first failure; second failure')

    def test_stop_captures_diagnostics_merges_errors_and_retains_cleanup(self):
        status = {
            'bridge': 'running',
            'bridge_error': None,
            'bridge_driver_state': None,
            'bridge_driver_error': None,
            'bridge_cleanup_errors': [],
        }

        class NoisyBridge:
            error = 'bridge error'
            detach_error = 'detach error'
            driver_state = 'restore_failed'
            driver_error = 'driver error'
            cleanup_errors = ['cleanup error']

            def stop(self):
                raise RuntimeError('stop boom')

            def observe(self, include_metrics=True):
                return _observation(running=False, error=self.error)

        bridge = NoisyBridge()
        clock = FakeClock(100.0)
        lifecycle = BridgeLifecycle(status=status, clock=clock)
        lifecycle.set_current(bridge)
        lifecycle.stop()
        self.assertIsNone(lifecycle.current())
        self.assertEqual(status['bridge'], 'off')
        self.assertEqual(status['bridge_driver_state'], 'restore_failed')
        self.assertEqual(status['bridge_driver_error'], 'driver error')
        self.assertEqual(status['bridge_cleanup_errors'],
                         ['cleanup error'])
        error = status['bridge_error'] or ''
        for token in ('stop boom', 'bridge error', 'detach error',
                      'driver error', 'cleanup error'):
            self.assertIn(token, error)
        self.assertIs(lifecycle.cleanup_retry, bridge)
        self.assertEqual(lifecycle.cleanup_retry_at, 105.0)

    def test_cleanup_needs_retry_covers_retained_states(self):
        base = {
            'driver_state': 'restored',
            'hidden_modes': {},
            'driver_error': None,
            'detach_error': None,
            'cleanup_errors': ['one shot'],
            '_attached': False,
            'attached_port': None,
        }
        self.assertFalse(BridgeLifecycle.cleanup_needs_retry(
            types.SimpleNamespace(**base)))
        for extra in (
                {'driver_state': 'restore_failed'},
                {'driver_error': 'driver failed'},
                {'detach_error': 'detach failed'},
                {'hidden_modes': {'/dev/input/event9': 0o600}},
                {'_attached': True},
                {'attached_port': '1-1'},
        ):
            values = dict(base)
            values.update(extra)
            self.assertTrue(BridgeLifecycle.cleanup_needs_retry(
                types.SimpleNamespace(**values)))


if __name__ == '__main__':
    unittest.main()
