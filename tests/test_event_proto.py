import unittest

from ds5 import event_proto as proto
from ds5 import haptic_catalog as catalog
from ds5.event_proto import (
    Control, Event, Hello, Layer, Ping, ProtocolError, SessionClosed,
    decode_json_line, encode_json, make_error, make_pong, make_welcome,
    parse_command, parse_hello,
)


class ProtocolErrorTests(unittest.TestCase):
    def test_error_fields_and_defaults(self):
        err = ProtocolError('bad_request')
        self.assertEqual(err.code, 'bad_request')
        self.assertEqual(err.msg, '')
        self.assertFalse(err.fatal)
        self.assertEqual(str(err), '')

        err = ProtocolError('bad_version', 'nope', fatal=True)
        self.assertEqual(err.code, 'bad_version')
        self.assertEqual(err.msg, 'nope')
        self.assertTrue(err.fatal)
        self.assertEqual(str(err), 'nope')


class ConstantsAndRegistryTests(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(proto.PROTOCOL_VERSION, 1)
        self.assertEqual(proto.DEFAULT_PORT, 27832)
        self.assertEqual(proto.MAX_LINE_BYTES, 4096)
        self.assertEqual(proto.LEASE_MS, 1000)
        self.assertEqual(proto.HELLO_TIMEOUT, 2.0)
        self.assertEqual(proto.HEARTBEAT_TIMEOUT, 3.0)
        self.assertEqual(proto.MAX_CLIENTS, 8)
        self.assertEqual(proto.MAX_LAYERS_PER_SESSION, 4)
        self.assertEqual(proto.MAX_LAYERS_TOTAL, 8)
        self.assertEqual(proto.EVENT_RATE_HZ, 100)
        self.assertEqual(proto.EVENT_BURST, 32)
        self.assertEqual(proto.GLOBAL_EVENT_RATE_HZ, 300)
        self.assertEqual(proto.GLOBAL_EVENT_BURST, 24)
        self.assertEqual(proto.EVENT_MAX_LINE, proto.MAX_LINE_BYTES)

    def test_registries_have_defaults_and_key_variants(self):
        self.assertEqual(len(proto.TRANSIENT_VARIANTS), 11)
        self.assertEqual(len(proto.LAYER_VARIANTS), 2)
        for variants in proto.TRANSIENT_VARIANTS.values():
            self.assertIn('default', variants)
        for variants in proto.LAYER_VARIANTS.values():
            self.assertIn('default', variants)
        self.assertIn('sniper', proto.TRANSIENT_VARIANTS['weapon.fire'])
        self.assertIn('perfect', proto.TRANSIENT_VARIANTS['combat.parry'])
        self.assertIn('ice', proto.TRANSIENT_VARIANTS['motion.footstep'])
        self.assertIn('taut', proto.LAYER_VARIANTS['motion.bow_draw'])
        self.assertIn('rain', proto.LAYER_VARIANTS['ambience.weather'])

    def test_registries_and_value_types_match_catalog(self):
        self.assertIs(proto.Event, catalog.Event)
        self.assertIs(proto.Layer, catalog.Layer)
        self.assertEqual(proto.MAX_SEQ, (1 << 53) - 1)
        self.assertEqual(proto.MAX_SEQ, catalog.MAX_SEQ)
        self.assertEqual(proto.EVENT_INTENSITY_DEFAULT, 0.6)
        self.assertEqual(proto.LAYER_INTENSITY_DEFAULT, 0.4)
        self.assertEqual(proto.EVENT_INTENSITY_RANGE, (0.0, 1.0))
        self.assertEqual(proto.EVENT_PAN_RANGE, (-1.0, 1.0))
        self.assertEqual(proto.MAX_LAYER_ID_LEN, 32)
        self.assertEqual(type(proto.TRANSIENT_VARIANTS), dict)
        self.assertEqual(type(proto.LAYER_VARIANTS), dict)
        self.assertEqual(list(proto.TRANSIENT_VARIANTS),
                         list(catalog.DEFAULT_CATALOG.events('transient')))
        self.assertEqual(list(proto.LAYER_VARIANTS),
                         list(catalog.DEFAULT_CATALOG.events('layer')))
        for names, kind in (
            (proto.TRANSIENT_VARIANTS, 'transient'),
            (proto.LAYER_VARIANTS, 'layer'),
        ):
            for event, variants in names.items():
                self.assertEqual(
                    variants,
                    catalog.DEFAULT_CATALOG.variants(kind, event))
                self.assertIsInstance(variants, tuple)


class DecodeJsonLineTests(unittest.TestCase):
    def test_valid_object(self):
        obj = decode_json_line(b'{"type":"ping","n":1}')
        self.assertEqual(obj, {'type': 'ping', 'n': 1})

    def test_exact_size_limit_allowed(self):
        base = b'{"type":"ping"}'
        raw = base + b' ' * (proto.MAX_LINE_BYTES - len(base))
        self.assertEqual(len(raw), proto.MAX_LINE_BYTES)
        self.assertEqual(decode_json_line(raw), {'type': 'ping'})

    def test_too_large_is_fatal(self):
        raw = b'{"type":"ping"}' + b' ' * proto.MAX_LINE_BYTES
        with self.assertRaises(ProtocolError) as ctx:
            decode_json_line(raw)
        self.assertEqual(ctx.exception.code, 'too_large')
        self.assertTrue(ctx.exception.fatal)

    def test_invalid_utf8_is_fatal(self):
        with self.assertRaises(ProtocolError) as ctx:
            decode_json_line(b'{"x":"\xff"}')
        self.assertEqual(ctx.exception.code, 'bad_json')
        self.assertTrue(ctx.exception.fatal)

    def test_empty_and_whitespace_lines(self):
        for raw in (b'', b'   ', b'\n'):
            with self.assertRaises(ProtocolError) as ctx:
                decode_json_line(raw)
            self.assertEqual(ctx.exception.code, 'bad_json')
            self.assertTrue(ctx.exception.fatal)

    def test_nan_and_infinity_rejected(self):
        for raw in (b'{"x":NaN}', b'{"x":Infinity}', b'{"x":-Infinity}'):
            with self.assertRaises(ProtocolError) as ctx:
                decode_json_line(raw)
            self.assertEqual(ctx.exception.code, 'bad_json')
            self.assertTrue(ctx.exception.fatal)

    def test_non_object_top_level(self):
        for raw in (b'[]', b'"x"', b'1', b'null', b'true'):
            with self.assertRaises(ProtocolError) as ctx:
                decode_json_line(raw)
            self.assertEqual(ctx.exception.code, 'bad_json')
            self.assertTrue(ctx.exception.fatal)

    def test_malformed_json(self):
        with self.assertRaises(ProtocolError) as ctx:
            decode_json_line(b'{"type":')
        self.assertEqual(ctx.exception.code, 'bad_json')
        self.assertTrue(ctx.exception.fatal)


class HelloTests(unittest.TestCase):
    def test_valid(self):
        self.assertEqual(parse_hello({'type': 'hello', 'v': 1, 'client': 'game/1.0-a_b'}),
                         Hello(v=1, client='game/1.0-a_b'))
        self.assertEqual(parse_hello({'type': 'hello', 'v': 1, 'client': 'x'}).client, 'x')
        name = 'a' * 64
        self.assertEqual(parse_hello({'type': 'hello', 'v': 1, 'client': name}).client, name)

    def test_wrong_type(self):
        with self.assertRaises(ProtocolError) as ctx:
            parse_hello({'type': 'event', 'v': 1, 'client': 'game'})
        self.assertEqual(ctx.exception.code, 'bad_request')
        self.assertFalse(ctx.exception.fatal)

    def test_bad_version(self):
        for v in (0, 2, '1', 1.0, True, None):
            with self.assertRaises(ProtocolError) as ctx:
                parse_hello({'type': 'hello', 'v': v, 'client': 'game'})
            self.assertEqual(ctx.exception.code, 'bad_version')
            self.assertTrue(ctx.exception.fatal)

    def test_bad_client(self):
        for client in ('', '.game', '-game', 'game name', 'game$', 'a' * 65, 5, None):
            with self.assertRaises(ProtocolError) as ctx:
                parse_hello({'type': 'hello', 'v': 1, 'client': client})
            self.assertEqual(ctx.exception.code, 'bad_request')
        with self.assertRaises(ProtocolError) as ctx:
            parse_hello({'type': 'hello', 'v': 1})
        self.assertEqual(ctx.exception.code, 'bad_request')

    def test_capabilities_optional_parsing_and_old_shape_compat(self):
        # Old five-shape hello parses without capabilities and compares equal
        # to a two-argument Hello instance.
        old = parse_hello({'type': 'hello', 'v': 1, 'client': 'game'})
        self.assertEqual(old, Hello(v=1, client='game'))
        self.assertEqual(old.capabilities, ())
        # Unknown keys are ignored; a string list is captured in order and
        # non-string entries are dropped instead of breaking the handshake.
        hello = parse_hello({
            'type': 'hello', 'v': 1, 'client': 'game',
            'capabilities': ['due_sample', 'future_cap', 5, None, 'other'],
            'extra': {'ignored': True},
        })
        self.assertEqual(hello.capabilities,
                         ('due_sample', 'future_cap', 'other'))
        self.assertEqual(Hello(1, 'game', ('due_sample',)),
                         parse_hello({'type': 'hello', 'v': 1,
                                      'client': 'game',
                                      'capabilities': ['due_sample']}))
        # Non-list / malformed capability values degrade to an empty list.
        for bad in (None, 'due_sample', 5, True, {'x': 'due_sample'},
                    ('due_sample',)):
            with self.subTest(capabilities=bad):
                parsed = parse_hello({'type': 'hello', 'v': 1,
                                      'client': 'game',
                                      'capabilities': bad})
                self.assertEqual(parsed.capabilities, ())
                self.assertEqual(parsed, Hello(v=1, client='game'))


class EventCommandTests(unittest.TestCase):
    def test_defaults(self):
        ev = parse_command({'type': 'event', 'event': 'ui.tick'})
        self.assertEqual(ev, Event(event='ui.tick', variant='default', intensity=0.6,
                                   pan=0.0, seq=None))

    def test_variants_and_seq(self):
        ev = parse_command({'type': 'event', 'event': 'weapon.fire', 'variant': 'sniper',
                            'intensity': 1, 'pan': -1, 'seq': 0})
        self.assertEqual(ev, Event(event='weapon.fire', variant='sniper', intensity=1.0,
                                   pan=-1.0, seq=0))
        ev = parse_command({'type': 'event', 'event': 'motion.footstep', 'variant': 'ice',
                            'seq': (1 << 53) - 1, 'extra': 'ignored'})
        self.assertEqual(ev.seq, (1 << 53) - 1)
        self.assertEqual(parse_command({'type': 'event', 'event': 'impact',
                                        'variant': 'explosion'}).variant, 'explosion')
        self.assertEqual(parse_command({'type': 'event', 'event': 'combat.clash',
                                        'variant': 'wood'}).variant, 'wood')

    def test_clamp(self):
        ev = parse_command({'type': 'event', 'event': 'impact', 'intensity': 3.5,
                            'pan': -9})
        self.assertEqual(ev.intensity, 1.0)
        self.assertEqual(ev.pan, -1.0)
        ev = parse_command({'type': 'event', 'event': 'impact', 'intensity': -2,
                            'pan': 9})
        self.assertEqual(ev.intensity, 0.0)
        self.assertEqual(ev.pan, 1.0)

    def test_unknown_event_and_variant(self):
        for payload in (
            {'type': 'event', 'event': 'nope'},
            {'type': 'event'},
            {'type': 'event', 'event': 5},
            {'type': 'event', 'event': 'ui.tick', 'variant': 'boom'},
            {'type': 'event', 'event': 'ui.tick', 'variant': None},
            {'type': 'event', 'event': 'ambience.weather', 'variant': 'rain'},
        ):
            with self.assertRaises(ProtocolError) as ctx:
                parse_command(payload)
            self.assertEqual(ctx.exception.code, 'unsupported_name')
            self.assertFalse(ctx.exception.fatal)

    def test_bad_numbers(self):
        for field, value in (('intensity', 'loud'), ('intensity', True),
                             ('intensity', float('nan')), ('intensity', float('inf')),
                             ('pan', None), ('pan', False), ('pan', float('-inf')),
                             ('pan', 10 ** 400)):
            with self.assertRaises(ProtocolError) as ctx:
                parse_command({'type': 'event', 'event': 'impact', field: value})
            self.assertEqual(ctx.exception.code, 'bad_request')

    def test_bad_seq(self):
        for seq in (-1, True, False, 1.0, '1', None, 2 ** 53, 2 ** 53 + 1):
            with self.assertRaises(ProtocolError) as ctx:
                parse_command({'type': 'event', 'event': 'impact', 'seq': seq})
            self.assertEqual(ctx.exception.code, 'bad_request')

    def test_due_sample_defaults_null_valid_and_errors(self):
        default = parse_command({'type': 'event', 'event': 'ui.tick'})
        self.assertIsNone(default.due_sample)
        explicit_null = parse_command(
            {'type': 'event', 'event': 'ui.tick', 'due_sample': None})
        self.assertIsNone(explicit_null.due_sample)
        self.assertEqual(default, explicit_null)
        self.assertEqual(
            parse_command({'type': 'event', 'event': 'ui.tick',
                           'due_sample': 0}),
            Event('ui.tick', 'default', 0.6, 0.0, None, 0))
        max_due = (1 << 53) - 1
        self.assertEqual(
            parse_command({'type': 'event', 'event': 'ui.tick',
                           'due_sample': max_due}).due_sample, max_due)
        self.assertEqual(
            parse_command({'type': 'event', 'event': 'ui.tick',
                           'due_sample': 77, 'extra': 1}).due_sample, 77)
        for due in (-1, True, False, 1.0, '1', [], {}, 10 ** 400,
                    2 ** 53, 2 ** 53 + 1):
            with self.subTest(due=due):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command({'type': 'event', 'event': 'impact',
                                   'due_sample': due})
                self.assertEqual(
                    (ctx.exception.code, ctx.exception.msg,
                     ctx.exception.fatal),
                    ('bad_request',
                     'due_sample must be an integer in [0, 2**53-1]',
                     False))
        # due_sample is validated last: earlier field failures win.
        for payload, code, msg in (
            ({'type': 'event', 'event': 'nope', 'due_sample': -1},
             'unsupported_name', 'unknown event'),
            ({'type': 'event', 'event': 'impact', 'variant': 'bad',
              'due_sample': -1},
             'unsupported_name', 'unknown event variant'),
            ({'type': 'event', 'event': 'impact', 'intensity': 'x',
              'due_sample': -1},
             'bad_request', 'intensity must be a finite number'),
            ({'type': 'event', 'event': 'impact', 'pan': 'y',
              'due_sample': -1},
             'bad_request', 'pan must be a finite number'),
            ({'type': 'event', 'event': 'impact', 'seq': -1,
              'due_sample': -1},
             'bad_request', 'seq must be an integer in [0, 2**53-1]'),
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command(payload)
                self.assertEqual((ctx.exception.code, ctx.exception.msg,
                                  ctx.exception.fatal), (code, msg, False))
        # Studio events never gain a due timestamp.
        self.assertIsNone(parse_command(
            {'type': 'event', 'event': 'impact',
             'extra_due': 99}).due_sample)

    def test_missing_vs_explicit_none_and_error_order(self):
        # Omitted optional fields take legacy defaults.
        self.assertEqual(parse_command({'type': 'event', 'event': 'impact'}),
                         Event('impact', 'default', 0.6, 0.0, None))
        cases = (
            ({'type': 'event', 'event': 'impact', 'variant': None},
             'unsupported_name', 'unknown event variant'),
            ({'type': 'event', 'event': 'impact', 'intensity': None},
             'bad_request', 'intensity must be a finite number'),
            ({'type': 'event', 'event': 'impact', 'pan': None},
             'bad_request', 'pan must be a finite number'),
            ({'type': 'event', 'event': 'impact', 'seq': None},
             'bad_request', 'seq must be an integer in [0, 2**53-1]'),
            ({'type': 'event', 'event': 'impact', 'intensity': 10 ** 400},
             'bad_request', 'intensity must be a finite number'),
        )
        for payload, code, msg in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command(payload)
                self.assertEqual((ctx.exception.code, ctx.exception.msg,
                                  ctx.exception.fatal), (code, msg, False))
        # Field validation order: event -> variant -> intensity -> pan -> seq.
        for payload, code, msg in (
            ({'type': 'event', 'event': 'nope', 'variant': 'bad',
              'intensity': 'x', 'pan': 'y', 'seq': 'z'},
             'unsupported_name', 'unknown event'),
            ({'type': 'event', 'event': 'impact', 'variant': 'bad',
              'intensity': 'x', 'pan': 'y', 'seq': 'z'},
             'unsupported_name', 'unknown event variant'),
            ({'type': 'event', 'event': 'impact', 'intensity': 'x',
              'pan': 'y', 'seq': 'z'},
             'bad_request', 'intensity must be a finite number'),
            ({'type': 'event', 'event': 'impact', 'pan': 'y', 'seq': 'z'},
             'bad_request', 'pan must be a finite number'),
        ):
            with self.subTest(order=msg):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command(payload)
                self.assertEqual((ctx.exception.code, ctx.exception.msg),
                                 (code, msg))


class LayerCommandTests(unittest.TestCase):
    def test_on_defaults(self):
        layer = parse_command({'type': 'layer', 'id': 'amb', 'event': 'ambience.weather'})
        self.assertEqual(layer, Layer(id='amb', on=True, event='ambience.weather',
                                      variant='default', intensity=0.4, pan=0.0))

    def test_on_variant_and_clamp(self):
        layer = parse_command({'type': 'layer', 'id': 'bow_1', 'on': True,
                               'event': 'motion.bow_draw', 'variant': 'taut',
                               'intensity': 7, 'pan': -4, 'unknown': 1})
        self.assertEqual(layer, Layer(id='bow_1', on=True, event='motion.bow_draw',
                                      variant='taut', intensity=1.0, pan=-1.0))
        layer = parse_command({'type': 'layer', 'id': 'w', 'event': 'ambience.weather',
                               'variant': 'rain', 'intensity': -1, 'pan': 4})
        self.assertEqual(layer.intensity, 0.0)
        self.assertEqual(layer.pan, 1.0)

    def test_off_omitted_fields(self):
        layer = parse_command({'type': 'layer', 'id': 'amb', 'on': False})
        self.assertEqual(layer, Layer(id='amb', on=False, event=None,
                                      variant='default', intensity=0.0, pan=0.0))

    def test_off_valid_provided_fields(self):
        layer = parse_command({'type': 'layer', 'id': 'amb', 'on': False,
                               'event': 'ambience.weather', 'variant': 'rain'})
        self.assertFalse(layer.on)
        self.assertIsNone(layer.event)
        self.assertEqual(layer.variant, 'default')
        layer = parse_command({'type': 'layer', 'id': 'amb', 'on': False,
                               'variant': 'default'})
        self.assertFalse(layer.on)

    def test_off_invalid_provided_fields(self):
        for payload in (
            {'type': 'layer', 'id': 'amb', 'on': False, 'event': 'nope'},
            {'type': 'layer', 'id': 'amb', 'on': False, 'event': 'ambience.weather',
             'variant': 'nope'},
            {'type': 'layer', 'id': 'amb', 'on': False, 'variant': 'rain'},
            {'type': 'layer', 'id': 'amb', 'on': False, 'variant': None},
        ):
            with self.assertRaises(ProtocolError) as ctx:
                parse_command(payload)
            self.assertEqual(ctx.exception.code, 'unsupported_name')

    def test_bad_id_and_on(self):
        for ident in ('', 'a' * 33, 'bad/id', 'bad id', 'bad$', None, 5):
            with self.assertRaises(ProtocolError) as ctx:
                parse_command({'type': 'layer', 'id': ident,
                               'event': 'ambience.weather'})
            self.assertEqual(ctx.exception.code, 'bad_request')
        ident32 = 'A' * 32
        self.assertEqual(parse_command({'type': 'layer', 'id': ident32,
                                        'event': 'ambience.weather'}).id, ident32)
        for on in (1, 0, 'true', None):
            with self.assertRaises(ProtocolError) as ctx:
                parse_command({'type': 'layer', 'id': 'amb', 'on': on,
                               'event': 'ambience.weather'})
            self.assertEqual(ctx.exception.code, 'bad_request')

    def test_unknown_event_and_numbers(self):
        for payload in (
            {'type': 'layer', 'id': 'a'},
            {'type': 'layer', 'id': 'a', 'event': 'ui.tick'},
            {'type': 'layer', 'id': 'a', 'event': 'ambience.weather', 'variant': 'snow'},
            {'type': 'layer', 'id': 'a', 'on': True, 'event': 'ambience.weather',
             'variant': 1},
        ):
            with self.assertRaises(ProtocolError) as ctx:
                parse_command(payload)
            self.assertEqual(ctx.exception.code, 'unsupported_name')
        for field, value in (('intensity', 'x'), ('intensity', True),
                             ('intensity', float('nan')), ('pan', float('inf')),
                             ('pan', None)):
            with self.assertRaises(ProtocolError) as ctx:
                parse_command({'type': 'layer', 'id': 'a',
                               'event': 'ambience.weather', field: value})
            self.assertEqual(ctx.exception.code, 'bad_request')

    def test_off_explicit_none_and_error_order(self):
        # Missing fields on off commands are accepted; explicit None is not.
        on_false = parse_command({'type': 'layer', 'id': 'a', 'on': False})
        self.assertEqual(on_false, Layer('a', False, None, 'default', 0.0, 0.0))
        cases = (
            ({'type': 'layer', 'id': 'a', 'on': False, 'event': None},
             'unsupported_name', 'unknown layer event'),
            ({'type': 'layer', 'id': 'a', 'on': False,
              'event': 'ambience.weather', 'variant': None},
             'unsupported_name', 'unknown layer variant'),
            ({'type': 'layer', 'id': 'a', 'on': False, 'variant': None},
             'unsupported_name', 'unknown layer variant'),
            ({'type': 'layer', 'id': 'a', 'on': False, 'intensity': None},
             'bad_request', 'intensity must be a finite number'),
            ({'type': 'layer', 'id': 'a', 'on': False, 'pan': None},
             'bad_request', 'pan must be a finite number'),
            ({'type': 'layer', 'id': 'a', 'on': False,
              'event': 'nope', 'variant': 'bad', 'intensity': 'x'},
             'unsupported_name', 'unknown layer event'),
        )
        for payload, code, msg in cases:
            with self.subTest(payload=payload):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command(payload)
                self.assertEqual((ctx.exception.code, ctx.exception.msg,
                                  ctx.exception.fatal), (code, msg, False))
        with self.assertRaises(ProtocolError) as ctx:
            parse_command({'type': 'layer', 'id': '', 'on': 'bad',
                           'event': 'nope', 'intensity': 'x'})
        self.assertEqual((ctx.exception.code, ctx.exception.msg),
                         ('bad_request', 'invalid layer id'))
        with self.assertRaises(ProtocolError) as ctx:
            parse_command({'type': 'layer', 'id': 'a', 'on': 'bad',
                           'event': 'nope', 'intensity': 'x'})
        self.assertEqual((ctx.exception.code, ctx.exception.msg),
                         ('bad_request', 'on must be a boolean'))
        with self.assertRaises(ProtocolError) as ctx:
            parse_command({'type': 'layer', 'id': 'a',
                           'event': 'ambience.weather', 'pan': None})
        self.assertEqual((ctx.exception.code, ctx.exception.msg),
                         ('bad_request', 'pan must be a finite number'))


class ControlPingAndCommandTests(unittest.TestCase):
    def test_control(self):
        cmd = parse_command({'type': 'control', 'op': 'clear', 'junk': 1})
        self.assertEqual(cmd, Control('clear'))

    def test_control_bad_op(self):
        for payload in ({'type': 'control'}, {'type': 'control', 'op': 'stop'},
                        {'type': 'control', 'op': None}):
            with self.assertRaises(ProtocolError) as ctx:
                parse_command(payload)
            self.assertEqual(ctx.exception.code, 'bad_request')
            self.assertFalse(ctx.exception.fatal)

    def test_ping(self):
        self.assertEqual(parse_command({'type': 'ping', 'x': 1}), Ping())

    def test_unknown_type_and_non_dict(self):
        for payload in ({'type': 'nope'}, {}, {'type': 5}, [], 'ping', None):
            with self.assertRaises(ProtocolError) as ctx:
                parse_command(payload)
            self.assertEqual(ctx.exception.code, 'bad_request')
            self.assertFalse(ctx.exception.fatal)


class WireBuilderTests(unittest.TestCase):
    def test_make_error(self):
        self.assertEqual(make_error('bad_request', 'oops'),
                         {'type': 'error', 'code': 'bad_request', 'msg': 'oops'})
        self.assertEqual(make_error('bad_json'),
                         {'type': 'error', 'code': 'bad_json', 'msg': ''})

    def test_make_welcome(self):
        self.assertEqual(make_welcome(7), {
            'type': 'welcome', 'v': 1, 'sid': 7, 'lease_ms': 1000,
            'limits': {'max_clients': 8, 'max_line': 4096},
        })
        self.assertEqual(make_welcome(1, 500)['lease_ms'], 500)
        # Default/empty capabilities keep the legacy welcome byte-shape.
        legacy = {'type': 'welcome', 'v': 1, 'sid': 7, 'lease_ms': 1000,
                  'limits': {'max_clients': 8, 'max_line': 4096}}
        self.assertEqual(encode_json(make_welcome(7)),
                         b'{"type":"welcome","v":1,"sid":7,"lease_ms":1000,'
                         b'"limits":{"max_clients":8,"max_line":4096}}\n')
        self.assertEqual(make_welcome(7, capabilities=None), legacy)
        self.assertEqual(make_welcome(7, capabilities=[]), legacy)
        self.assertEqual(make_welcome(7, capabilities=()), legacy)
        self.assertNotIn('capabilities', make_welcome(7))
        self.assertNotIn('capabilities', make_welcome(7, capabilities=[]))
        # Non-empty capabilities are appended as a JSON list.
        with_caps = make_welcome(7, capabilities=['due_sample'])
        self.assertEqual(with_caps, {
            **legacy, 'capabilities': ['due_sample'],
        })
        self.assertEqual(list(with_caps), [
            'type', 'v', 'sid', 'lease_ms', 'limits', 'capabilities'])
        self.assertEqual(encode_json(with_caps),
                         b'{"type":"welcome","v":1,"sid":7,"lease_ms":1000,'
                         b'"limits":{"max_clients":8,"max_line":4096},'
                         b'"capabilities":["due_sample"]}\n')

    def test_make_welcome_parameterized_limits(self):
        welcome = make_welcome(9, lease_ms=250, max_clients=3, max_line=1024)
        self.assertEqual(welcome, {
            'type': 'welcome', 'v': 1, 'sid': 9, 'lease_ms': 250,
            'limits': {'max_clients': 3, 'max_line': 1024},
        })
        self.assertEqual(make_welcome(2, max_clients=2)['limits'], {
            'max_clients': 2, 'max_line': proto.MAX_LINE_BYTES,
        })
        self.assertEqual(make_welcome(2, max_line=8192)['limits'], {
            'max_clients': proto.MAX_CLIENTS, 'max_line': 8192,
        })

    def test_make_pong(self):
        self.assertEqual(make_pong(), {'type': 'pong'})

    def test_encode_json_compact_and_roundtrip(self):
        raw = encode_json({'type': 'ping', 'name': '手柄'})
        self.assertTrue(raw.endswith(b'\n'))
        self.assertEqual(raw.count(b'\n'), 1)
        self.assertIn('手柄'.encode('utf-8'), raw)
        self.assertEqual(raw, '{"type":"ping","name":"手柄"}\n'.encode('utf-8'))
        self.assertEqual(decode_json_line(raw.rstrip(b'\n')), {'type': 'ping', 'name': '手柄'})

    def test_encode_json_rejects_nan(self):
        with self.assertRaises(ValueError):
            encode_json({'x': float('nan')})


class DataClassTests(unittest.TestCase):
    def test_frozen_and_defaults(self):
        ev = Event('ui.tick', 'default', 0.6, 0.0)
        self.assertIsNone(ev.seq)
        with self.assertRaises(Exception):
            ev.intensity = 0.1
        with self.assertRaises(Exception):
            Ping().x = 1
        with self.assertRaises(Exception):
            SessionClosed().x = 1
        self.assertNotEqual(Ping(), SessionClosed())
        self.assertEqual(Hello(1, 'a'), Hello(1, 'a'))


if __name__ == '__main__':
    unittest.main(verbosity=2)
