"""Wire due_sample and hello/welcome capability negotiation tests (ADR-0016)."""
import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from ds5 import event_proto as proto  # noqa: E402
from ds5 import haptic_catalog as catalog  # noqa: E402
from ds5.haptic_catalog import (  # noqa: E402
    MAX_SEQ,
    MISSING,
    InvalidArgument,
    Event,
    build_studio_event,
    build_wire_event,
)
from ds5.event_proto import (  # noqa: E402
    PROTOCOL_VERSION,
    Hello,
    ProtocolError,
    encode_json,
    make_pong,
    make_welcome,
    parse_command,
    parse_hello,
)

_DUE_MSG = 'due_sample must be an integer in [0, 2**53-1]'


class WireDueSampleTests(unittest.TestCase):
    def test_missing_null_and_valid_values(self):
        self.assertEqual(build_wire_event(event='ui.tick'),
                         Event('ui.tick', 'default', 0.6, 0.0, None, None))
        self.assertIsNone(build_wire_event(event='ui.tick',
                                           due_sample=MISSING).due_sample)
        self.assertIsNone(build_wire_event(event='ui.tick',
                                           due_sample=None).due_sample)
        for due in (0, 1, 480, MAX_SEQ):
            with self.subTest(due=due):
                ev = build_wire_event(event='impact', due_sample=due)
                self.assertEqual(ev.due_sample, due)
                self.assertEqual(ev, Event('impact', 'default', 0.6, 0.0,
                                           None, due))
        # Unknown extra keys remain ignored.
        ev = build_wire_event(event='impact', due_sample=12, extra=1,
                              timestamp=99)
        self.assertEqual(ev.due_sample, 12)
        self.assertNotIn('extra', ev.__dict__)
        # Wire builder is stdlib leaf: raises CatalogError/InvalidArgument.
        with self.assertRaises(InvalidArgument) as ctx:
            build_wire_event(event='impact', due_sample=-1)
        self.assertEqual(ctx.exception.code, 'bad_request')
        self.assertEqual(ctx.exception.message, _DUE_MSG)
        self.assertEqual(ctx.exception.field, 'due_sample')
        self.assertEqual(ctx.exception.kind, 'transient')

    def test_invalid_values_exact_error_and_fatal_false_via_parse(self):
        for due in (-1, -100, True, False, 1.0, 10.0, '1', 'x', [], {},
                    10 ** 400, MAX_SEQ + 1, MAX_SEQ + 2):
            with self.subTest(due=due):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command({'type': 'event', 'event': 'impact',
                                   'due_sample': due})
                self.assertEqual(
                    (ctx.exception.code, ctx.exception.msg,
                     ctx.exception.fatal),
                    ('bad_request', _DUE_MSG, False))

    def test_parse_null_and_default_equivalent_and_no_studio_change(self):
        self.assertEqual(
            parse_command({'type': 'event', 'event': 'impact'}),
            parse_command({'type': 'event', 'event': 'impact',
                           'due_sample': None}))
        self.assertIsNone(parse_command(
            {'type': 'event', 'event': 'impact',
             'due_sample': None}).due_sample)
        self.assertEqual(
            parse_command({'type': 'event', 'event': 'impact',
                           'due_sample': MAX_SEQ}).due_sample, MAX_SEQ)
        # Studio path has no due_sample parameter and yields None.
        self.assertIsNone(build_studio_event('impact').due_sample)
        with self.assertRaises(TypeError):
            build_studio_event('impact', due_sample=10)  # type: ignore[call-arg]

    def test_validation_order_is_event_variant_intensity_pan_seq_due(self):
        cases = (
            ({'type': 'event', 'event': 'nope', 'variant': 'bad',
              'intensity': 'x', 'pan': 'y', 'seq': 'z', 'due_sample': -1},
             'unsupported_name', 'unknown event', 'event'),
            ({'type': 'event', 'event': 'impact', 'variant': 'bad',
              'intensity': 'x', 'pan': 'y', 'seq': 'z', 'due_sample': -1},
             'unsupported_name', 'unknown event variant', 'variant'),
            ({'type': 'event', 'event': 'impact', 'intensity': 'x',
              'pan': 'y', 'seq': 'z', 'due_sample': -1},
             'bad_request', 'intensity must be a finite number', 'intensity'),
            ({'type': 'event', 'event': 'impact', 'pan': 'y',
              'seq': 'z', 'due_sample': -1},
             'bad_request', 'pan must be a finite number', 'pan'),
            ({'type': 'event', 'event': 'impact', 'seq': 'z',
              'due_sample': -1},
             'bad_request', 'seq must be an integer in [0, 2**53-1]',
             'seq'),
        )
        for payload, code, msg, field in cases:
            with self.subTest(field=field):
                with self.assertRaises(ProtocolError) as ctx:
                    parse_command(payload)
                self.assertEqual((ctx.exception.code, ctx.exception.msg,
                                  ctx.exception.fatal), (code, msg, False))
                self.assertEqual(ctx.exception.msg, msg)
                with self.assertRaises(catalog.CatalogError) as cctx:
                    kwargs = {k: v for k, v in payload.items()
                              if k != 'type'}
                    build_wire_event(**kwargs)
                self.assertEqual(cctx.exception.code, code)
                self.assertEqual(cctx.exception.message, msg)
                self.assertEqual(cctx.exception.field, field)
        # Earlier fields valid, due invalid -> exact due error.
        with self.assertRaises(ProtocolError) as ctx:
            parse_command({'type': 'event', 'event': 'impact',
                           'variant': 'blunt', 'intensity': 0.5,
                           'pan': 0.1, 'seq': 3, 'due_sample': -1})
        self.assertEqual((ctx.exception.code, ctx.exception.msg,
                          ctx.exception.fatal),
                         ('bad_request', _DUE_MSG, False))

    def test_old_wire_event_shape_and_parse_output_unchanged(self):
        old = parse_command({'type': 'event', 'event': 'weapon.fire',
                             'variant': 'sniper', 'intensity': 1, 'pan': -1,
                             'seq': 0})
        self.assertEqual(old, Event('weapon.fire', 'sniper', 1.0, -1.0, 0,
                                    None))
        # Existing class identity and field ordering are preserved.
        self.assertIs(Event, proto.Event)
        self.assertEqual([f for f in Event.__dataclass_fields__], [
            'event', 'variant', 'intensity', 'pan', 'seq', 'due_sample'])


class HelloCapabilityTests(unittest.TestCase):
    def test_hello_old_and_new_shapes(self):
        old = parse_hello({'type': 'hello', 'v': PROTOCOL_VERSION,
                           'client': 'legacy/1.0'})
        self.assertEqual(old, Hello(v=PROTOCOL_VERSION, client='legacy/1.0'))
        self.assertEqual(old.capabilities, ())
        new = parse_hello({'type': 'hello', 'v': PROTOCOL_VERSION,
                           'client': 'new/1.0',
                           'capabilities': ['due_sample']})
        self.assertEqual(new.capabilities, ('due_sample',))
        self.assertEqual(new, Hello(PROTOCOL_VERSION, 'new/1.0',
                                    ('due_sample',)))
        # Unknown keys ignored, malformed entries ignored/filtered.
        self.assertEqual(
            parse_hello({'type': 'hello', 'v': PROTOCOL_VERSION,
                         'client': 'new/1.0', 'unknown': 1,
                         'capabilities': ['due_sample', 5, None,
                                          'future']}).capabilities,
            ('due_sample', 'future'))
        for bad in (None, 'due_sample', 5, True, {'x': 1}, ('due_sample',)):
            with self.subTest(bad=bad):
                parsed = parse_hello({'type': 'hello', 'v': PROTOCOL_VERSION,
                                      'client': 'legacy', 'capabilities': bad})
                self.assertEqual(parsed.capabilities, ())

    def test_welcome_old_shape_verbatim_and_optional_capabilities(self):
        legacy = {
            'type': 'welcome', 'v': PROTOCOL_VERSION, 'sid': 7,
            'lease_ms': 1000,
            'limits': {'max_clients': 8, 'max_line': 4096},
        }
        self.assertEqual(make_welcome(7), legacy)
        self.assertEqual(make_welcome(7, capabilities=None), legacy)
        self.assertEqual(make_welcome(7, capabilities=[]), legacy)
        self.assertEqual(
            encode_json(make_welcome(7)),
            b'{"type":"welcome","v":1,"sid":7,"lease_ms":1000,'
            b'"limits":{"max_clients":8,"max_line":4096}}\n')
        with_caps = make_welcome(7, capabilities=['due_sample'])
        self.assertEqual(with_caps, {**legacy,
                                     'capabilities': ['due_sample']})
        self.assertEqual(
            encode_json(with_caps),
            b'{"type":"welcome","v":1,"sid":7,"lease_ms":1000,'
            b'"limits":{"max_clients":8,"max_line":4096},'
            b'"capabilities":["due_sample"]}\n')
        # pong is completely unchanged.
        self.assertEqual(make_pong(), {'type': 'pong'})

    def test_old_server_fallback_detection_omits_due_sample(self):
        # New client hello carries capabilities; a v0.3.8 server ignores the
        # unknown key and emits a welcome without any capabilities array.
        hello_obj = {
            'type': 'hello', 'v': PROTOCOL_VERSION, 'client': 'new-client',
            'capabilities': ['due_sample'], 'extra': 'ignored-by-old',
        }
        parsed = parse_hello(hello_obj)
        self.assertEqual(parsed.capabilities, ('due_sample',))
        legacy_welcome = make_welcome(9)  # legacy server call shape
        self.assertNotIn('capabilities', legacy_welcome)
        advertised = tuple(legacy_welcome.get('capabilities', ()))
        self.assertNotIn('due_sample', advertised)
        # New client capability gate: only attach due_sample when advertised.
        event_payload = {'type': 'event', 'event': 'ui.tick',
                         'variant': 'move'}
        if 'due_sample' in advertised:
            event_payload['due_sample'] = 240
        self.assertNotIn('due_sample', event_payload)
        parsed_cmd = parse_command(event_payload)
        self.assertIsNone(parsed_cmd.due_sample)

        # Conversely, an enabled new server advertises due only when asked;
        # a matching new client then sends the optional field.
        new_welcome = make_welcome(9, capabilities=['due_sample'])
        self.assertIn('due_sample', new_welcome.get('capabilities', ()))
        if 'due_sample' in new_welcome.get('capabilities', ()):
            event_payload['due_sample'] = 240
        self.assertEqual(parse_command(event_payload).due_sample, 240)

        # Old client welcome shape with no capabilities still accepted.
        self.assertEqual(make_welcome(9, capabilities=[]), legacy_welcome)


if __name__ == '__main__':
    unittest.main(verbosity=2)
