"""Tests for the stdlib-only haptic catalog leaf and pure builders."""
from __future__ import annotations

import dataclasses
import io
import json
import math
import os
import pickle
import subprocess
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import haptic_catalog as cat  # noqa: E402
from ds5 import event_proto as proto  # noqa: E402
from ds5 import event_synth as synth  # noqa: E402
from ds5.haptic_catalog import (  # noqa: E402
    DEFAULT_CATALOG,
    MISSING,
    CatalogError,
    Event,
    EventSpec,
    HapticCatalog,
    InvalidArgument,
    Layer,
    UnknownEvent,
    UnknownVariant,
    build_studio_event,
    build_studio_layer,
    build_wire_event,
    build_wire_layer,
    sanitize_layer_id,
    validate_layer_id,
)

_TRANSIENT_TABLE = {
    'weapon.fire': ('pistol', 'rifle', 'smg', 'shotgun', 'sniper', 'bow', 'default'),
    'combat.parry': ('perfect', 'normal', 'default'),
    'combat.block': ('default',),
    'combat.clash': ('steel', 'wood', 'stone', 'default'),
    'combat.hit': ('light', 'heavy', 'flesh', 'default'),
    'motion.footstep': ('grass', 'stone', 'wood', 'metal', 'gravel', 'sand',
                        'snow', 'water', 'mud', 'leaves', 'ice', 'default'),
    'motion.swing': ('blade', 'default'),
    'motion.land': ('light', 'heavy', 'default'),
    'motion.bow_release': ('arrow', 'default'),
    'ui.tick': ('move', 'confirm', 'cancel', 'error', 'default'),
    'impact': ('blunt', 'explosion', 'default'),
}
_LAYER_TABLE = {
    'ambience.weather': ('wind', 'rain', 'default'),
    'motion.bow_draw': ('taut', 'default'),
}


class DefaultCatalogTests(unittest.TestCase):
    def test_exact_tables_order_defaults_and_ranges(self):
        self.assertEqual(DEFAULT_CATALOG.events(cat.TRANSIENT_KIND),
                         tuple(_TRANSIENT_TABLE))
        self.assertEqual(DEFAULT_CATALOG.events(cat.LAYER_KIND),
                         tuple(_LAYER_TABLE))
        for event, variants in _TRANSIENT_TABLE.items():
            self.assertEqual(
                DEFAULT_CATALOG.variants(cat.TRANSIENT_KIND, event), variants)
            spec = DEFAULT_CATALOG.spec(cat.TRANSIENT_KIND, event)
            self.assertEqual(spec.kind, cat.TRANSIENT_KIND)
            self.assertEqual(spec.name, event)
            self.assertEqual(spec.default_variant, 'default')
            self.assertEqual(spec.intensity_default, 0.6)
            self.assertEqual(spec.intensity_range, (0.0, 1.0))
            self.assertEqual(spec.pan_default, 0.0)
            self.assertEqual(spec.pan_range, (-1.0, 1.0))
            self.assertIsInstance(spec.variants, tuple)
        for event, variants in _LAYER_TABLE.items():
            self.assertEqual(
                DEFAULT_CATALOG.variants(cat.LAYER_KIND, event), variants)
            spec = DEFAULT_CATALOG.spec(cat.LAYER_KIND, event)
            self.assertEqual(spec.kind, cat.LAYER_KIND)
            self.assertEqual(spec.intensity_default, 0.4)
            self.assertEqual(spec.intensity_range, (0.0, 1.0))
            self.assertEqual(spec.pan_default, 0.0)
            self.assertEqual(spec.pan_range, (-1.0, 1.0))
        specs = DEFAULT_CATALOG.all_specs()
        self.assertIsInstance(specs, tuple)
        self.assertEqual(len(specs), 13)
        self.assertEqual([s.name for s in specs],
                         list(_TRANSIENT_TABLE) + list(_LAYER_TABLE))
        self.assertEqual(
            sum(len(s.variants) for s in specs if s.kind == cat.TRANSIENT_KIND),
            46)
        self.assertEqual(
            sum(len(s.variants) for s in specs if s.kind == cat.LAYER_KIND),
            5)
        self.assertTrue(all(isinstance(s, EventSpec) for s in specs))

    def test_queries_has_and_kind_isolation(self):
        c = DEFAULT_CATALOG
        self.assertTrue(c.has('transient', 'weapon.fire', 'sniper'))
        self.assertTrue(c.has('transient', 'combat.block', 'default'))
        self.assertFalse(c.has('transient', 'weapon.fire', 'rain'))
        self.assertFalse(c.has('layer', 'weapon.fire', 'pistol'))
        self.assertFalse(c.has('transient', 'ambience.weather', 'rain'))
        self.assertFalse(c.has('layer', 'ambience.weather', 'pistol'))
        self.assertFalse(c.has('bogus', 'weapon.fire', 'default'))
        self.assertFalse(c.has('transient', 'nope', 'default'))
        self.assertEqual(c.default_variant('transient', 'weapon.fire'), 'default')
        self.assertEqual(c.default_variant('layer', 'ambience.weather'), 'default')
        self.assertEqual(c.require_variant('transient', 'weapon.fire', 'sniper'),
                         'sniper')
        self.assertEqual(c.require_variant('layer', 'motion.bow_draw', 'taut'),
                         'taut')
        for args in (('transient', 'nope'), ('layer', 'weapon.fire'),
                     ('transient', 'ambience.weather')):
            with self.subTest(args=args):
                with self.assertRaises(UnknownEvent):
                    c.spec(*args)
                with self.assertRaises(UnknownEvent):
                    c.variants(*args)
        with self.assertRaises(UnknownVariant) as ctx:
            c.require_variant('transient', 'weapon.fire', 'nope')
        self.assertEqual(ctx.exception.code, 'unsupported_name')
        self.assertEqual(ctx.exception.field, 'variant')
        self.assertEqual(ctx.exception.kind, 'transient')
        with self.assertRaises(UnknownEvent) as ctx:
            c.require_variant('transient', 'nope', 'default')
        self.assertEqual(ctx.exception.message, 'unknown event')
        self.assertEqual(ctx.exception.kind, 'transient')
        with self.assertRaises(UnknownEvent) as ctx:
            c.spec('layer', 'weapon.fire')
        self.assertEqual(ctx.exception.message, 'unknown layer event')
        self.assertEqual(ctx.exception.kind, 'layer')
        for bad_kind in ('bogus', 'event', None, 5):
            with self.subTest(bad_kind=bad_kind):
                with self.assertRaises(InvalidArgument):
                    c.events(bad_kind)
                with self.assertRaises(InvalidArgument):
                    c.spec(bad_kind, 'weapon.fire')
        with self.assertRaises(AttributeError):
            c._specs = ()
        self.assertIs(c.all_specs(), c.all_specs())

    def test_event_spec_is_frozen_hashable_and_has_exact_fields(self):
        spec = EventSpec(
            kind='transient', name='x', variants=('a', 'default'),
            default_variant='default', intensity_default=0.5,
            intensity_range=(0.0, 1.0), pan_default=0.0,
            pan_range=(-1.0, 1.0))
        names = [f.name for f in dataclasses.fields(EventSpec)]
        self.assertEqual(names, [
            'kind', 'name', 'variants', 'default_variant',
            'intensity_default', 'intensity_range', 'pan_default', 'pan_range'])
        self.assertNotIn('recipe_ref', names)
        self.assertIsInstance(spec.variants, tuple)
        self.assertIsInstance(spec.intensity_range, tuple)
        self.assertEqual(hash(spec), hash(spec))
        self.assertEqual(spec, EventSpec(
            'transient', 'x', ('a', 'default'), 'default', 0.5,
            (0.0, 1.0), 0.0, (-1.0, 1.0)))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            spec.name = 'y'

    def test_event_spec_validation(self):
        good = dict(kind='transient', name='x', variants=('default',),
                    intensity_default=0.6, intensity_range=(0.0, 1.0),
                    pan_default=0.0, pan_range=(-1.0, 1.0))
        for overrides in (
            {'kind': 'bogus'},
            {'kind': 'event'},
            {'name': ''},
            {'name': None},
            {'name': 5},
            {'variants': ()},
            {'variants': ['default', 'default']},
            {'variants': ('a', 'b')},
            {'variants': 'default'},
            {'variants': ('a', '')},
            {'variants': ('a', 5, 'default')},
            {'default_variant': 'a'},
            {'intensity_range': (1.0, 0.0)},
            {'intensity_range': (0.0,)},
            {'intensity_range': ('0', 1.0)},
            {'intensity_range': (0.0, float('inf'))},
            {'pan_range': (float('nan'), 1.0)},
            {'intensity_default': float('nan')},
            {'intensity_default': True},
            {'intensity_default': 2.0},
            {'pan_default': -2.0},
            {'pan_default': None},
        ):
            with self.subTest(overrides=overrides):
                kwargs = dict(good)
                kwargs.update(overrides)
                with self.assertRaises(InvalidArgument) as ctx:
                    EventSpec(**kwargs)
                self.assertIsInstance(ctx.exception, ValueError)
                self.assertIsInstance(ctx.exception, CatalogError)
                self.assertTrue(ctx.exception.code)

    def test_catalog_construction_validation(self):
        a = EventSpec('transient', 'a', ('default',))
        layer_a = EventSpec('layer', 'b', ('default',),
                            intensity_default=0.4)
        self.assertEqual(HapticCatalog((a, layer_a)).events('transient'),
                         ('a',))
        # Duplicate event name rejected even across kinds.
        cross = EventSpec('layer', 'a', ('default',),
                          intensity_default=0.4)
        with self.assertRaises(InvalidArgument):
            HapticCatalog((a, cross))
        with self.assertRaises(InvalidArgument):
            HapticCatalog((a, EventSpec('transient', 'a', ('default',))))
        with self.assertRaises(InvalidArgument):
            HapticCatalog((a, object()))
        with self.assertRaises(InvalidArgument):
            HapticCatalog(None)
        with self.assertRaises(InvalidArgument):
            HapticCatalog([a, EventSpec(kind='bogus', name='c',
                                        variants=('default',))])
        # Mapping convenience forms normalize to the same ordered specs.
        c = HapticCatalog({
            'transient': {'a': ('default',)},
            'layer': {'b': {'variants': ('default',),
                            'intensity_default': 0.4}},
        })
        self.assertEqual(c.events('transient'), ('a',))
        self.assertEqual(c.events('layer'), ('b',))

    def test_event_layer_identity_fields_equality_and_pickle(self):
        self.assertIs(Event, proto.Event)
        self.assertIs(Event, synth.Event)
        self.assertIs(Layer, proto.Layer)
        self.assertIs(Layer, synth.Layer)
        self.assertEqual([f.name for f in dataclasses.fields(Event)],
                         ['event', 'variant', 'intensity', 'pan', 'seq',
                          'due_sample'])
        self.assertEqual([f.name for f in dataclasses.fields(Layer)],
                         ['id', 'on', 'event', 'variant', 'intensity', 'pan'])
        ev = Event('ui.tick', 'default', 0.6, 0.0)
        self.assertIsNone(ev.seq)
        self.assertIsNone(ev.due_sample)
        self.assertEqual(ev, Event('ui.tick', 'default', 0.6, 0.0))
        self.assertEqual(hash(ev), hash(Event('ui.tick', 'default', 0.6, 0.0)))
        self.assertNotEqual(ev, Event('ui.tick', 'default', 0.6, 0.0, seq=1))
        self.assertNotEqual(
            ev, Event('ui.tick', 'default', 0.6, 0.0, due_sample=12))
        # Positional five-field construction remains compatible and new
        # trailing due_sample participates in equality/hash/frozen semantics.
        pos = Event('weapon.fire', 'pistol', 0.8, -0.2, 7)
        self.assertIsNone(pos.due_sample)
        due = Event('weapon.fire', 'pistol', 0.8, -0.2, 7, 1234)
        self.assertEqual(due.due_sample, 1234)
        self.assertNotEqual(pos, due)
        self.assertEqual(hash(due),
                         hash(Event('weapon.fire', 'pistol', 0.8, -0.2, 7,
                                    1234)))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            ev.intensity = 1.0
        with self.assertRaises(dataclasses.FrozenInstanceError):
            ev.due_sample = 10
        layer = Layer('amb', True, 'ambience.weather', 'default', 0.4, 0.0)
        self.assertEqual(layer, Layer('amb', True, 'ambience.weather',
                                      'default', 0.4, 0.0))
        self.assertEqual(hash(layer), hash(Layer('amb', True,
                                                'ambience.weather',
                                                'default', 0.4, 0.0)))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            layer.on = False
        # __module__ moved to the catalog leaf; current pickles round-trip.
        # (Legacy ds5.event_proto pickles would need a migration/ADR.)
        self.assertEqual(Event.__module__, 'ds5.haptic_catalog')
        self.assertEqual(Layer.__module__, 'ds5.haptic_catalog')
        for value in (ev, pos, due, layer):
            with self.subTest(value=value):
                restored = pickle.Unpickler(io.BytesIO(pickle.dumps(value))).load()
                self.assertIs(type(restored), type(value))
                self.assertEqual(restored, value)
                self.assertEqual(hash(restored), hash(value))

    def test_legacy_0_3_8_same_module_five_field_pickle_falls_back_to_none(self):
        # 0.3.8 pickled the five-field Event from ds5.haptic_catalog without a
        # due_sample entry.  Simulate that exact state via __new__ + __dict__.
        legacy = Event.__new__(Event)
        legacy.__dict__.update({
            'event': 'weapon.fire',
            'variant': 'pistol',
            'intensity': 0.8,
            'pan': -0.2,
            'seq': 7,
        })
        self.assertNotIn('due_sample', legacy.__dict__)
        payload = pickle.dumps(legacy, protocol=4)
        restored = pickle.Unpickler(io.BytesIO(payload)).load()
        self.assertIs(type(restored), Event)
        self.assertNotIn('due_sample', restored.__dict__)
        self.assertIsNone(restored.due_sample)
        self.assertEqual(
            restored, Event('weapon.fire', 'pistol', 0.8, -0.2, 7, None))
        self.assertEqual(
            hash(restored), hash(Event('weapon.fire', 'pistol', 0.8, -0.2, 7)))
        self.assertEqual(restored.event, 'weapon.fire')
        self.assertEqual(restored.seq, 7)


class LayerIdHelperTests(unittest.TestCase):
    def test_validate_layer_id(self):
        for ident in ('a', 'a.b_c-d', 'A' * 32, '.', '-', '_', '0'):
            with self.subTest(ident=ident):
                self.assertEqual(validate_layer_id(ident), ident)
        for bad in ('', 'a' * 33, 'bad id', 'bad/id', 'bad$id', 'é', 'a\n',
                    None, 5, b'a'):
            with self.subTest(bad=bad):
                with self.assertRaises(InvalidArgument) as ctx:
                    validate_layer_id(bad)
                self.assertEqual(ctx.exception.code, 'bad_request')
                self.assertEqual(ctx.exception.message, 'invalid layer id')
                self.assertEqual(ctx.exception.field, 'id')
                self.assertEqual(ctx.exception.kind, 'layer')

    def test_sanitize_layer_id_legacy_filter_and_truncate(self):
        self.assertEqual(sanitize_layer_id(' bad/id !x.y-z_1 '),
                         'badidx.y-z_1')
        self.assertEqual(sanitize_layer_id('手柄 rain!'), '手柄rain')
        self.assertEqual(sanitize_layer_id('a' * 40), 'a' * 32)
        self.assertEqual(sanitize_layer_id('x' * 20 + '!' + 'y' * 20),
                         ('x' * 20 + 'y' * 12))
        self.assertEqual(sanitize_layer_id(None), '')
        self.assertEqual(sanitize_layer_id(''), '')
        self.assertEqual(sanitize_layer_id(0), '')
        self.assertEqual(sanitize_layer_id(False), '')
        self.assertEqual(sanitize_layer_id(5), '5')


class WireEventBuilderTests(unittest.TestCase):
    def test_defaults_valid_values_and_clamping(self):
        ev = build_wire_event(event='ui.tick')
        self.assertEqual(ev, Event(event='ui.tick', variant='default',
                                   intensity=0.6, pan=0.0, seq=None,
                                   due_sample=None))
        self.assertIsNone(ev.due_sample)
        self.assertEqual(MISSING is MISSING, True)
        ev = build_wire_event(event='weapon.fire', variant='sniper',
                              intensity=1, pan=-1, seq=0)
        self.assertEqual(ev, Event('weapon.fire', 'sniper', 1.0, -1.0, 0))
        self.assertEqual(
            build_wire_event(event='impact', variant='explosion',
                             intensity=3.5, pan=-9),
            Event('impact', 'explosion', 1.0, -1.0, None))
        self.assertEqual(
            build_wire_event(event='impact', intensity=-2, pan=9),
            Event('impact', 'default', 0.0, 1.0, None))
        max_seq = (1 << 53) - 1
        self.assertEqual(build_wire_event(event='impact',
                                          seq=max_seq).seq, max_seq)
        # due_sample: missing and explicit None are equivalent; zero and the
        # maximum 2**53-1 are accepted.
        self.assertIsNone(
            build_wire_event(event='impact', due_sample=None).due_sample)
        self.assertIsNone(
            build_wire_event(event='impact', due_sample=MISSING).due_sample)
        self.assertEqual(build_wire_event(event='impact', due_sample=0),
                         Event('impact', 'default', 0.6, 0.0, None, 0))
        self.assertEqual(
            build_wire_event(event='impact', due_sample=max_seq).due_sample,
            max_seq)
        self.assertEqual(
            build_wire_event(event='impact', due_sample=123,
                             unknown='ignored').due_sample, 123)
        self.assertIsNone(build_studio_event('impact').due_sample)

    def test_error_codes_messages_fields_and_order(self):
        def expect(exc_type, code, message, field, kind, **kwargs):
            with self.assertRaises(exc_type) as ctx:
                build_wire_event(**kwargs)
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(ctx.exception.message, message)
            self.assertEqual(ctx.exception.field, field)
            self.assertEqual(ctx.exception.kind, kind)
            return ctx.exception

        expect(UnknownEvent, 'unsupported_name', 'unknown event', 'event',
               'transient', event='nope')
        expect(UnknownEvent, 'unsupported_name', 'unknown event', 'event',
               'transient', event=None)
        expect(UnknownEvent, 'unsupported_name', 'unknown event', 'event',
               'transient', event=5)
        expect(UnknownVariant, 'unsupported_name', 'unknown event variant',
               'variant', 'transient', event='ui.tick', variant='boom')
        expect(UnknownVariant, 'unsupported_name', 'unknown event variant',
               'variant', 'transient', event='ui.tick', variant=None)
        expect(UnknownVariant, 'unsupported_name', 'unknown event variant',
               'variant', 'transient', event='ui.tick', variant=5)
        for field, bad in (
            ('intensity', 'loud'), ('intensity', True), ('intensity', False),
            ('intensity', None), ('intensity', float('nan')),
            ('intensity', float('inf')), ('intensity', float('-inf')),
            ('intensity', 10 ** 400), ('intensity', []),
            ('pan', None), ('pan', False), ('pan', '0'),
            ('pan', float('-inf')), ('pan', 10 ** 400),
        ):
            with self.subTest(field=field, bad=bad):
                expect(InvalidArgument, 'bad_request',
                       f'{field} must be a finite number', field, 'transient',
                       event='impact', **{field: bad})
        # Missing defaults stay accepted; explicit None is rejected.
        self.assertEqual(build_wire_event(event='impact').intensity, 0.6)
        for variant in (None, '', 5):
            with self.subTest(variant=variant):
                with self.assertRaises(UnknownVariant):
                    build_wire_event(event='impact', variant=variant)
        # Validation order: event -> variant -> intensity -> pan -> seq.
        expect(UnknownEvent, 'unsupported_name', 'unknown event', 'event',
               'transient', event='nope', variant='bad', intensity='x',
               pan='y', seq='z')
        expect(UnknownVariant, 'unsupported_name', 'unknown event variant',
               'variant', 'transient', event='impact', variant='bad',
               intensity='x', pan='y', seq='z')
        expect(InvalidArgument, 'bad_request',
               'intensity must be a finite number', 'intensity', 'transient',
               event='impact', intensity='x', pan='y', seq='z')
        expect(InvalidArgument, 'bad_request', 'pan must be a finite number',
               'pan', 'transient', event='impact', intensity=0.5, pan='y',
               seq='z')
        for seq in (-1, True, False, 1.0, '1', None, 2 ** 53, 2 ** 53 + 1):
            with self.subTest(seq=seq):
                expect(InvalidArgument, 'bad_request',
                       'seq must be an integer in [0, 2**53-1]', 'seq',
                       'transient', event='impact', seq=seq)
        # due_sample validation messages/fields and last position in order.
        for due in (-1, True, False, 1.0, '1', [], {}, 10 ** 400,
                    2 ** 53, 2 ** 53 + 1):
            with self.subTest(due=due):
                expect(InvalidArgument, 'bad_request',
                       'due_sample must be an integer in [0, 2**53-1]',
                       'due_sample', 'transient', event='impact',
                       due_sample=due)
        # Ordering: event -> variant -> intensity -> pan -> seq -> due_sample.
        bad_due = dict(due_sample=-1)
        expect(UnknownEvent, 'unsupported_name', 'unknown event', 'event',
               'transient', event='nope', **bad_due)
        expect(UnknownVariant, 'unsupported_name', 'unknown event variant',
               'variant', 'transient', event='impact', variant='bad',
               **bad_due)
        expect(InvalidArgument, 'bad_request',
               'intensity must be a finite number', 'intensity', 'transient',
               event='impact', intensity='x', **bad_due)
        expect(InvalidArgument, 'bad_request', 'pan must be a finite number',
               'pan', 'transient', event='impact', pan='y', **bad_due)
        expect(InvalidArgument, 'bad_request',
               'seq must be an integer in [0, 2**53-1]', 'seq', 'transient',
               event='impact', seq=-1, **bad_due)

    def test_event_proto_parse_matches_exact_wire_messages(self):
        for payload, code, msg in (
            ({'type': 'event'}, 'unsupported_name', 'unknown event'),
            ({'type': 'event', 'event': 'ui.tick', 'variant': None},
             'unsupported_name', 'unknown event variant'),
            ({'type': 'event', 'event': 'impact', 'intensity': None},
             'bad_request', 'intensity must be a finite number'),
            ({'type': 'event', 'event': 'impact', 'pan': None},
             'bad_request', 'pan must be a finite number'),
            ({'type': 'event', 'event': 'impact', 'seq': None},
             'bad_request', 'seq must be an integer in [0, 2**53-1]'),
            ({'type': 'event', 'event': 'impact', 'due_sample': -1},
             'bad_request',
             'due_sample must be an integer in [0, 2**53-1]'),
            ({'type': 'event', 'event': 'impact', 'due_sample': True},
             'bad_request',
             'due_sample must be an integer in [0, 2**53-1]'),
            ({'type': 'event', 'event': 'impact', 'due_sample': 1.0},
             'bad_request',
             'due_sample must be an integer in [0, 2**53-1]'),
            ({'type': 'event', 'event': 'impact', 'due_sample': '1'},
             'bad_request',
             'due_sample must be an integer in [0, 2**53-1]'),
            ({'type': 'event', 'event': 'impact', 'due_sample': 2 ** 53},
             'bad_request',
             'due_sample must be an integer in [0, 2**53-1]'),
            ({'type': 'event', 'event': 'impact', 'intensity': 10 ** 400},
             'bad_request', 'intensity must be a finite number'),
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(proto.ProtocolError) as ctx:
                    proto.parse_command(payload)
                self.assertEqual((ctx.exception.code, ctx.exception.msg,
                                  ctx.exception.fatal), (code, msg, False))


class WireLayerBuilderTests(unittest.TestCase):
    def test_on_defaults_variants_clamp_and_off(self):
        layer = build_wire_layer('amb', event='ambience.weather')
        self.assertEqual(layer, Layer('amb', True, 'ambience.weather',
                                      'default', 0.4, 0.0))
        layer = build_wire_layer('bow_1', on=True,
                                 event='motion.bow_draw', variant='taut',
                                 intensity=7, pan=-4)
        self.assertEqual(layer, Layer('bow_1', True, 'motion.bow_draw',
                                      'taut', 1.0, -1.0))
        layer = build_wire_layer('w', event='ambience.weather',
                                 variant='rain', intensity=-1, pan=4)
        self.assertEqual((layer.intensity, layer.pan), (0.0, 1.0))
        off = build_wire_layer('amb', on=False)
        self.assertEqual(off, Layer('amb', False, None, 'default', 0.0, 0.0))
        for kwargs in (
            dict(on=False, event='ambience.weather', variant='rain'),
            dict(on=False, event='ambience.weather'),
            dict(on=False, variant='default'),
            dict(on=False, event='ambience.weather', variant='default',
                 intensity=5, pan=-5),
        ):
            with self.subTest(kwargs=kwargs):
                self.assertEqual(build_wire_layer('amb', **kwargs),
                                 Layer('amb', False, None, 'default', 0.0, 0.0))

    def test_error_codes_messages_fields_and_order(self):
        def expect(exc_type, code, message, field, kind, *args, **kwargs):
            with self.assertRaises(exc_type) as ctx:
                build_wire_layer(*args, **kwargs)
            self.assertEqual(ctx.exception.code, code)
            self.assertEqual(ctx.exception.message, message)
            self.assertEqual(ctx.exception.field, field)
            self.assertEqual(ctx.exception.kind, kind)

        for ident in ('', 'a' * 33, 'bad id', 'bad/id', 'bad$id', None, 5):
            with self.subTest(ident=ident):
                expect(InvalidArgument, 'bad_request', 'invalid layer id', 'id',
                       'layer', ident, event='ambience.weather')
        for on in (1, 0, 'true', None):
            with self.subTest(on=on):
                expect(InvalidArgument, 'bad_request', 'on must be a boolean',
                       'on', 'layer', 'a', on=on, event='ambience.weather')
        expect(UnknownEvent, 'unsupported_name', 'unknown layer event',
               'event', 'layer', 'a', on=True)
        expect(UnknownEvent, 'unsupported_name', 'unknown layer event',
               'event', 'layer', 'a', on=True, event='ui.tick')
        expect(UnknownVariant, 'unsupported_name', 'unknown layer variant',
               'variant', 'layer', 'a', on=True, event='ambience.weather',
               variant='snow')
        expect(UnknownVariant, 'unsupported_name', 'unknown layer variant',
               'variant', 'layer', 'a', on=False, event='ambience.weather',
               variant='nope')
        expect(UnknownEvent, 'unsupported_name', 'unknown layer event',
               'event', 'layer', 'a', on=False, event='nope')
        expect(UnknownEvent, 'unsupported_name', 'unknown layer event',
               'event', 'layer', 'a', on=False, event=None)
        expect(UnknownVariant, 'unsupported_name', 'unknown layer variant',
               'variant', 'layer', 'a', on=False, variant='rain')
        expect(UnknownVariant, 'unsupported_name', 'unknown layer variant',
               'variant', 'layer', 'a', on=False, variant=None)
        for field, bad in (
            ('intensity', 'x'), ('intensity', True), ('intensity', None),
            ('intensity', float('nan')), ('intensity', 10 ** 400),
            ('pan', float('inf')), ('pan', None), ('pan', False),
            ('pan', 10 ** 400),
        ):
            with self.subTest(field=field, bad=bad):
                expect(InvalidArgument, 'bad_request',
                       f'{field} must be a finite number', field, 'layer',
                       'a', on=True, event='ambience.weather',
                       **{field: bad})
                expect(InvalidArgument, 'bad_request',
                       f'{field} must be a finite number', field, 'layer',
                       'a', on=False, event='ambience.weather',
                       **{field: bad})
        # Ordering: id -> on -> event -> variant -> intensity -> pan.
        expect(InvalidArgument, 'bad_request', 'invalid layer id', 'id',
               'layer', '', on='bad', event='nope', intensity='x')
        expect(InvalidArgument, 'bad_request', 'on must be a boolean', 'on',
               'layer', 'a', on='bad', event='nope', intensity='x')
        expect(UnknownEvent, 'unsupported_name', 'unknown layer event',
               'event', 'layer', 'a', on=True, event='nope', variant='bad',
               intensity='x')
        expect(UnknownVariant, 'unsupported_name', 'unknown layer variant',
               'variant', 'layer', 'a', on=True, event='ambience.weather',
               variant='bad', intensity='x')
        expect(InvalidArgument, 'bad_request',
               'intensity must be a finite number', 'intensity', 'layer', 'a',
               on=True, event='ambience.weather', intensity='x', pan='y')
        expect(InvalidArgument, 'bad_request', 'pan must be a finite number',
               'pan', 'layer', 'a', on=False, event='ambience.weather',
               intensity=0.5, pan='y')

    def test_event_proto_layer_parse_explicit_none_vs_missing(self):
        layer = proto.parse_command({'type': 'layer', 'id': 'amb',
                                     'on': False})
        self.assertEqual(layer, Layer('amb', False, None, 'default', 0.0, 0.0))
        cases = (
            ({'type': 'layer', 'id': 'amb', 'on': False, 'event': None},
             'unsupported_name', 'unknown layer event'),
            ({'type': 'layer', 'id': 'amb', 'on': False,
              'event': 'ambience.weather', 'variant': None},
             'unsupported_name', 'unknown layer variant'),
            ({'type': 'layer', 'id': 'amb', 'on': False, 'variant': None},
             'unsupported_name', 'unknown layer variant'),
            ({'type': 'layer', 'id': 'amb', 'on': False, 'intensity': None},
             'bad_request', 'intensity must be a finite number'),
            ({'type': 'layer', 'id': 'amb', 'on': False, 'pan': None},
             'bad_request', 'pan must be a finite number'),
        )
        for payload, code, msg in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(proto.ProtocolError) as ctx:
                    proto.parse_command(payload)
                self.assertEqual((ctx.exception.code, ctx.exception.msg,
                                  ctx.exception.fatal), (code, msg, False))


class StudioEventBuilderTests(unittest.TestCase):
    def test_valid_coercion_falsy_variant_and_clamp(self):
        ev = build_studio_event('impact')
        self.assertEqual(ev, Event('impact', 'default', 1.0, 0.0, None))

        class Str:
            def __init__(self, value):
                self.value = value

            def __str__(self):
                return self.value

        self.assertEqual(
            build_studio_event(Str('impact'), variant=Str('blunt')),
            Event('impact', 'blunt', 1.0, 0.0, None))
        self.assertRaises(UnknownEvent, build_studio_event, 5)
        for falsy in (None, '', 0, False, []):
            with self.subTest(falsy=falsy):
                self.assertEqual(
                    build_studio_event('impact', variant=falsy).variant,
                    'default')
        self.assertEqual(build_studio_event('weapon.fire', 'pistol', True,
                                            False),
                         Event('weapon.fire', 'pistol', 1.0, 0.0, None))
        self.assertEqual(build_studio_event('impact', intensity='0.5',
                                            pan='-0.25'),
                         Event('impact', 'default', 0.5, -0.25, None))
        cases = (
            ('nan', 1.0), ('inf', 1.0), ('-inf', 0.0), ('1e400', 1.0),
            ('-1e400', 0.0), (float('nan'), 1.0), (float('inf'), 1.0),
            (float('-inf'), 0.0), (-5, 0.0), (5, 1.0),
        )
        for value, expected in cases:
            with self.subTest(intensity=value):
                self.assertEqual(
                    build_studio_event('impact', intensity=value).intensity,
                    expected)
        pan_cases = (
            ('nan', 1.0), ('inf', 1.0), ('-inf', -1.0), ('1e400', 1.0),
            ('-1e400', -1.0), (float('nan'), 1.0), (float('-inf'), -1.0),
            (-5, -1.0), (5, 1.0),
        )
        for value, expected in pan_cases:
            with self.subTest(pan=value):
                self.assertEqual(
                    build_studio_event('impact', pan=value).pan, expected)

    def test_validation_order_overflow_and_errors(self):
        with self.assertRaises(UnknownEvent) as ctx:
            build_studio_event('nope', 'bad', intensity=10 ** 400)
        self.assertIsInstance(ctx.exception, ValueError)
        self.assertEqual(ctx.exception.field, 'event')
        self.assertEqual(ctx.exception.kind, 'transient')
        with self.assertRaises(UnknownVariant) as ctx:
            build_studio_event('impact', 'bad', intensity=10 ** 400)
        self.assertEqual(ctx.exception.field, 'variant')
        self.assertEqual(ctx.exception.code, 'unsupported_name')
        with self.assertRaises(OverflowError):
            build_studio_event('impact', intensity=10 ** 400)
        with self.assertRaises(OverflowError):
            build_studio_event('impact', pan=10 ** 400)
        for intensity, pan in ((None, 0.0), ('bad', 0.0), (0.0, None),
                               (0.0, 'bad'), (object(), 0.0)):
            with self.subTest(intensity=intensity, pan=pan):
                with self.assertRaises((TypeError, ValueError)):
                    build_studio_event('impact', intensity=intensity, pan=pan)
        # Truthy non-str variants are stringified before lookup.
        self.assertRaises(UnknownVariant, build_studio_event, 'impact', 5)

    def test_engine_returns_false_invalid_before_float(self):
        from ds5.config import Config
        from ds5.engine import Engine
        import tempfile
        tmp = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        tmp.write('{}')
        tmp.close()
        try:
            eng = Engine(Config(tmp.name), manage_bridge=False)
        finally:
            os.unlink(tmp.name)

        class Inbox:
            def __init__(self):
                self.items = []

            def put(self, sid, cmd):
                self.items.append((sid, cmd))
                return True

        inbox = Inbox()
        eng._event_inbox = inbox
        self.assertFalse(eng.studio_event('nope', 'bad', 10 ** 400, 0))
        self.assertFalse(eng.studio_event('impact', 'bad', 10 ** 400, 0))
        self.assertEqual(inbox.items, [])
        with self.assertRaises(OverflowError):
            eng.studio_event('impact', intensity=10 ** 400)
        self.assertEqual(inbox.items, [])


class StudioLayerBuilderTests(unittest.TestCase):
    def test_sanitize_id_on_false_and_valid_on(self):
        layer = build_studio_layer(' rain ', event='ambience.weather')
        self.assertEqual(layer, Layer('rain', True, 'ambience.weather',
                                      'default', 1.0, 0.0))
        self.assertEqual(
            build_studio_layer('a' * 40, event='ambience.weather',
                               variant='rain').id, 'a' * 32)
        self.assertEqual(
            build_studio_layer('手柄 rain!', event='ambience.weather',
                               variant='rain').id, '手柄rain')
        self.assertEqual(
            build_studio_layer(' bad/id !x.y-z_1 ', event='ambience.weather',
                               variant='rain').id, 'badidx.y-z_1')
        for falsy_variant in (None, '', 0, False, []):
            with self.subTest(variant=falsy_variant):
                self.assertEqual(
                    build_studio_layer('x', event='ambience.weather',
                                       variant=falsy_variant).variant,
                    'default')
        on_false = build_studio_layer(
            ' rain! ', event='nope', variant='bad', intensity=10 ** 400,
            pan=object(), on=False)
        self.assertEqual(on_false, Layer('rain', False, None, 'default',
                                         0.0, 0.0))
        for falsy_on in (0, '', None, []):
            with self.subTest(on=falsy_on):
                self.assertEqual(
                    build_studio_layer('x', event='nope', on=falsy_on).on,
                    False)
        # Truthy strings are truthy on and then validate event.
        with self.assertRaises(UnknownEvent):
            build_studio_layer('x', event='nope', on='false')
        with self.assertRaises(UnknownEvent):
            build_studio_layer('x', event=None, on=True)
        with self.assertRaises(UnknownEvent):
            build_studio_layer('x', event=0, on=True)
        with self.assertRaises(UnknownVariant):
            build_studio_layer('x', event='ambience.weather',
                               variant='snow', on=True)

    def test_id_empty_errors_before_on_and_overflow_escape(self):
        for ident in ('', None, 0, False, '!!!', [], {}):
            with self.subTest(ident=ident):
                with self.assertRaises(InvalidArgument) as ctx:
                    build_studio_layer(ident, event='ambience.weather',
                                       on=False)
                self.assertIsInstance(ctx.exception, ValueError)
                self.assertEqual(ctx.exception.field, 'id')
                self.assertEqual(ctx.exception.kind, 'layer')
        for event, variant in (('nope', 'bad'), ('ambience.weather', 'bad')):
            with self.subTest(event=event, variant=variant):
                with self.assertRaises((UnknownEvent, UnknownVariant)):
                    build_studio_layer('x', event=event, variant=variant,
                                       intensity=10 ** 400, on=True)
        with self.assertRaises(OverflowError):
            build_studio_layer('x', event='ambience.weather',
                               intensity=10 ** 400)
        with self.assertRaises(OverflowError):
            build_studio_layer('x', event='ambience.weather', pan=10 ** 400)
        self.assertEqual(
            build_studio_layer('x', event='ambience.weather',
                               intensity='nan', pan='-inf'),
            Layer('x', True, 'ambience.weather', 'default', 1.0, -1.0))
        self.assertEqual(
            build_studio_layer('x', event='ambience.weather',
                               intensity='1e400', pan='1e400'),
            Layer('x', True, 'ambience.weather', 'default', 1.0, 1.0))
        self.assertEqual(
            build_studio_layer('x', event='ambience.weather',
                               intensity='-1e400', pan='-1e400'),
            Layer('x', True, 'ambience.weather', 'default', 0.0, -1.0))
        self.assertEqual(
            build_studio_layer('x', event='ambience.weather',
                               intensity=True, pan=False),
            Layer('x', True, 'ambience.weather', 'default', 1.0, 0.0))
        for intensity, pan in ((None, 0.0), ('bad', 0.0), (0.0, None),
                               (0.0, 'bad')):
            with self.subTest(intensity=intensity, pan=pan):
                with self.assertRaises((TypeError, ValueError)):
                    build_studio_layer('x', event='ambience.weather',
                                       intensity=intensity, pan=pan)


class ImportIsolationTests(unittest.TestCase):
    def _run(self, script):
        env = os.environ.copy()
        old = env.get('PYTHONPATH', '')
        env['PYTHONPATH'] = _ROOT + (os.pathsep + old if old else '')
        proc = subprocess.run(
            [sys.executable, '-c', script, _ROOT],
            cwd=_ROOT, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0,
                         f'stdout={proc.stdout}\nstderr={proc.stderr}')
        return proc.stdout

    def test_catalog_import_has_no_ds_numpy_scipy_gi_or_ui(self):
        script = r"""
import json, sys
root = sys.argv[1]
sys.path.insert(0, root)
import ds5.haptic_catalog as c
forbidden = sorted(
    name for name in sys.modules
    if name in ('numpy', 'scipy', 'scipy.signal', 'gi', 'gi.repository',
                'ds5.event_proto', 'ds5.event_synth', 'ds5.engine')
    or name == 'ui' or name.startswith('ui.'))
print(json.dumps({
    'forbidden': forbidden,
    'events': len(c.DEFAULT_CATALOG.events('transient')),
    'built': c.build_wire_event(event='ui.tick').variant,
}))
"""
        import json
        result = json.loads(self._run(script))
        self.assertEqual(result['forbidden'], [])
        self.assertEqual(result['events'], 11)
        self.assertEqual(result['built'], 'default')

    def test_import_orders_have_no_cycles_and_share_classes(self):
        script = r"""
import json, sys
root = sys.argv[1]
sys.path.insert(0, root)
order = sys.argv[2]
if order == 'proto_first':
    import ds5.event_proto as p
    import ds5.haptic_catalog as c
    import ds5.event_synth as s
elif order == 'synth_first':
    import ds5.event_synth as s
    import ds5.event_proto as p
    import ds5.haptic_catalog as c
else:
    import ds5.haptic_catalog as c
    import ds5.event_synth as s
    import ds5.event_proto as p
print(json.dumps({
    'event_identity': p.Event is c.Event is s.Event,
    'layer_identity': p.Layer is c.Layer is s.Layer,
    'transient': list(p.TRANSIENT_VARIANTS) == list(c.DEFAULT_CATALOG.events('transient')),
    'layer': list(p.LAYER_VARIANTS) == list(c.DEFAULT_CATALOG.events('layer')),
}))
"""
        for order in ('proto_first', 'synth_first', 'catalog_first'):
            with self.subTest(order=order):
                env = os.environ.copy()
                old = env.get('PYTHONPATH', '')
                env['PYTHONPATH'] = _ROOT + (os.pathsep + old if old else '')
                proc = subprocess.run(
                    [sys.executable, '-c', script, _ROOT, order],
                    cwd=_ROOT, env=env, capture_output=True, text=True,
                    timeout=60)
                self.assertEqual(proc.returncode, 0,
                                 f'stdout={proc.stdout}\nstderr={proc.stderr}')
                result = json.loads(proc.stdout.strip().splitlines()[-1])
                self.assertEqual(result, {
                    'event_identity': True, 'layer_identity': True,
                    'transient': True, 'layer': True})


if __name__ == '__main__':
    unittest.main(verbosity=2)
