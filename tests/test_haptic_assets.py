"""Security, manifest, variant and cache tests for ds5.haptic_assets."""
from __future__ import annotations

from array import array
import hashlib
import json
import os
from pathlib import Path
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from ds5 import haptic_assets  # noqa: E402
from ds5.haptic_assets import (  # noqa: E402
    AssetError,
    HapticAssetLibrary,
    WaveformAsset,
    decode_wav_data,
    select_variant,
)


def make_wav_bytes(values, *, bits=16, channels=2, rate=48000,
                   float_format=False):
    """Build a valid 48 kHz stereo (or mono) WAV byte payload."""
    if float_format:
        data = struct.pack('<%df' % len(values), *values)
        tag = 3
        bits_actual = 32
    elif bits == 16:
        arr = array('h', values)
        if sys.byteorder != 'little':
            arr.byteswap()
        data = arr.tobytes()
        tag = 1
        bits_actual = 16
    elif bits == 24:
        data = b''.join(
            int(value).to_bytes(3, 'little', signed=True)
            for value in values)
        tag = 1
        bits_actual = 24
    elif bits == 32:
        arr = array('i', values)
        if sys.byteorder != 'little':
            arr.byteswap()
        data = arr.tobytes()
        tag = 1
        bits_actual = 32
    else:
        raise ValueError(bits)
    block_align = channels * (bits_actual // 8)
    header = struct.pack(
        '<4sI4s4sIHHIIHH4sI',
        b'RIFF', 36 + len(data), b'WAVE',
        b'fmt ', 16, tag, channels, rate, rate * block_align, block_align,
        bits_actual, b'data', len(data))
    return header + data


def manifest_obj(entries):
    return {'schema': 1, 'assets': entries}


def asset_entry(asset_id, variants):
    return {'id': asset_id, 'variants': variants}


def variant_entry(name, file):
    return {'name': name, 'file': file}


class HapticAssetsTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='haptic-assets-'))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.root = self.tmp / 'assets'
        self.root.mkdir(mode=0o700)

    def write_wav(self, name, values=None, *, bits=16, channels=2,
                  float_format=False):
        if values is None:
            values = [0, 0, 1000, -1000, 2000, -2000, 0, 0]
        target = self.root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(make_wav_bytes(
            values, bits=bits, channels=channels,
            float_format=float_format))
        return target

    def write_manifest(self, obj=None, *, raw=None, bytes_value=None):
        target = self.root / 'manifest.json'
        if bytes_value is not None:
            target.write_bytes(bytes_value)
        elif raw is not None:
            target.write_text(raw, encoding='utf-8')
        else:
            target.write_text(
                json.dumps(obj, ensure_ascii=False), encoding='utf-8')
        return target

    def simple_asset(self, asset_id='tone', filename='tone.wav', **variants):
        self.write_wav(filename)
        variants_list = [
            variant_entry(name, file)
            for name, file in (variants.items() or [('default', filename)])
        ]
        self.write_manifest(manifest_obj([
            asset_entry(asset_id, variants_list),
        ]))

    def make_library(self, **kwargs):
        lib = HapticAssetLibrary(self.root, **kwargs)
        self.addCleanup(lib.close)
        return lib


class ManifestFailClosedTests(HapticAssetsTestBase):
    def assert_lib_error(self, code, **kwargs):
        with self.assertRaises(AssetError) as ctx:
            HapticAssetLibrary(self.root, **kwargs)
        self.assertEqual(ctx.exception.code, code, str(ctx.exception))
        return ctx.exception

    def test_root_missing_or_invalid_and_manifest_missing(self):
        missing = self.tmp / 'does-not-exist'
        with self.assertRaises(AssetError) as ctx:
            HapticAssetLibrary(missing)
        self.assertEqual(ctx.exception.code, 'asset_dir_missing')
        file_root = self.tmp / 'not-a-dir'
        file_root.write_text('x', encoding='utf-8')
        with self.assertRaises(AssetError) as ctx:
            HapticAssetLibrary(file_root)
        self.assertEqual(ctx.exception.code, 'asset_dir_invalid')
        # A directory with WAVs but no manifest is never scanned.
        self.write_wav('tone.wav')
        self.assert_lib_error('asset_manifest_missing')

    def test_manifest_json_schema_and_structure_errors(self):
        self.write_manifest(bytes_value=b'not json')
        self.assert_lib_error('asset_manifest_invalid')
        self.write_manifest(bytes_value=b'\xff\xfe')
        self.assert_lib_error('asset_manifest_invalid')
        self.write_manifest(raw='{"schema": 1, "schema": 1, "assets": []}')
        self.assert_lib_error('asset_manifest_invalid')
        self.write_manifest(raw='{"schema": 1, "assets": [], "x": 1}')
        self.assert_lib_error('asset_manifest_invalid')
        self.write_manifest(raw='{"schema": 1}')
        self.assert_lib_error('asset_manifest_invalid')
        self.write_manifest({'schema': 2, 'assets': []})
        self.assert_lib_error('asset_manifest_invalid')
        self.write_manifest({'schema': True, 'assets': []})
        self.assert_lib_error('asset_manifest_invalid')
        self.write_manifest({'schema': 1, 'assets': {}})
        self.assert_lib_error('asset_manifest_invalid')
        self.write_manifest(raw='[]')
        self.assert_lib_error('asset_manifest_invalid')
        self.write_manifest(raw='{"schema": 1, "assets": [], "n": NaN}')
        self.assert_lib_error('asset_manifest_invalid')

    def test_asset_id_and_variant_schema_errors(self):
        self.write_wav('tone.wav')
        bad_manifests = [
            [{'id': 'a', 'variants': [variant_entry('default', 'tone.wav')],
              'extra': 1}],
            [{'id': '', 'variants': [variant_entry('default', 'tone.wav')]}],
            [{'id': 3, 'variants': [variant_entry('default', 'tone.wav')]}],
            [{'id': 'a', 'variants': []}],
            [{'id': 'a', 'variants': 'bad'}],
            [{'id': 'a', 'variants': [{'name': 'default', 'file': 'tone.wav',
                                       'x': 1}]}],
            [{'id': 'a', 'variants': [{'name': '', 'file': 'tone.wav'}]}],
            [{'id': 'a', 'variants': [variant_entry('default', 'tone.wav'),
                                      variant_entry('default', 'tone.wav')]}],
            [{'id': 'a', 'variants': [variant_entry('alt', 'tone.wav')]}],
            [asset_entry('a', [variant_entry('default', 'tone.wav')]),
             asset_entry('a', [variant_entry('default', 'tone.wav')])],
        ]
        for entries in bad_manifests:
            with self.subTest(entries=entries):
                self.write_manifest(manifest_obj(entries))
                self.assert_lib_error('asset_manifest_invalid')

    def test_manifest_path_traversal_and_empty_segments_rejected(self):
        self.write_wav('tone.wav')
        outside = self.tmp / 'outside.wav'
        outside.write_bytes(make_wav_bytes([1, 2, 3, 4]))
        for path in ('/etc/passwd', '../outside.wav', 'sub/../tone.wav',
                     './tone.wav', '', 'sub//tone.wav', 'tone.wav/',
                     'bad\x00.wav', 'bad\n.wav'):
            with self.subTest(path=path):
                self.write_manifest(manifest_obj([
                    asset_entry('a', [variant_entry('default', path)])]))
                self.assert_lib_error('asset_manifest_invalid')

    def test_dangling_file_and_out_of_root_and_non_regular(self):
        self.write_manifest(manifest_obj([
            asset_entry('a', [variant_entry('default', 'missing.wav')])]))
        self.assert_lib_error('asset_file_missing')
        # A directory referenced as a file is rejected as non-regular.
        (self.root / 'adir').mkdir()
        self.write_manifest(manifest_obj([
            asset_entry('a', [variant_entry('default', 'adir')])]))
        self.assert_lib_error('asset_not_regular')

    def test_manifest_and_file_size_limits(self):
        self.simple_asset()
        big_manifest = json.dumps(manifest_obj([
            asset_entry('a', [variant_entry('default', 'tone.wav')])]))
        big_manifest += ' ' * 70000
        self.write_manifest(raw=big_manifest)
        self.assert_lib_error('asset_manifest_too_large')
        self.write_manifest(manifest_obj([
            asset_entry('a', [variant_entry('default', 'tone.wav')])]))
        # File is larger than the configured per-file limit.
        self.assert_lib_error('asset_file_too_large', max_file_bytes=16)

    def test_max_files_and_duration_limits(self):
        for i in range(3):
            self.write_wav(f'f{i}.wav')
        self.write_manifest(manifest_obj([
            asset_entry(f'a{i}', [
                variant_entry('default', f'f{i}.wav')])
            for i in range(3)
        ]))
        self.assert_lib_error('asset_too_many_files', max_files=2)
        # Wait: with max_files=2 constructor rejects; now test duration.
        self.write_manifest(manifest_obj([
            asset_entry('a', [variant_entry('default', 'f0.wav')])]))
        # f0.wav has 4 frames at 48 kHz.
        self.assert_lib_error('asset_too_long', max_duration_s=3 / 48000.0)
        lib = self.make_library(max_duration_s=4 / 48000.0)
        self.assertEqual(lib.status()['assets'], 1)

    def test_invalid_wav_in_manifest_rejected_whole_library(self):
        (self.root / 'bad.wav').write_bytes(b'RIFF\x00\x00\x00\x00WAVE')
        self.write_manifest(manifest_obj([
            asset_entry('a', [variant_entry('default', 'bad.wav')])]))
        self.assert_lib_error('asset_invalid_wav')
        (self.root / 'bad.wav').write_bytes(make_wav_bytes([1, 2, 3, 4], bits=16))
        # Wrong sample rate payload from manifest parse.
        (self.root / 'rate.wav').write_bytes(
            make_wav_bytes([1, 2, 3, 4], bits=16, rate=44100))
        self.write_manifest(manifest_obj([
            asset_entry('a', [variant_entry('default', 'rate.wav')])]))
        self.assert_lib_error('asset_sample_rate_mismatch')


class PermissionsAndSymlinkTests(HapticAssetsTestBase):
    def test_root_directory_permissions_and_owner(self):
        self.simple_asset()
        original = stat.S_IMODE(self.root.stat().st_mode)
        try:
            self.root.chmod(0o770)
            with self.assertRaises(AssetError) as ctx:
                HapticAssetLibrary(self.root)
            self.assertEqual(ctx.exception.code, 'asset_dir_insecure')
            self.root.chmod(0o702)
            with self.assertRaises(AssetError) as ctx:
                HapticAssetLibrary(self.root)
            self.assertEqual(ctx.exception.code, 'asset_dir_insecure')
        finally:
            self.root.chmod(original)
        # Owner mismatch (root fd fstat owner != euid).
        with mock.patch.object(
                haptic_assets.os, 'geteuid',
                return_value=os.geteuid() + 1):
            with self.assertRaises(AssetError) as ctx:
                HapticAssetLibrary(self.root)
        self.assertEqual(ctx.exception.code, 'asset_dir_insecure')
        # Root permission changes after open are detected on refresh/resolve.
        lib = self.make_library()
        try:
            self.root.chmod(0o770)
            with self.assertRaises(AssetError) as ctx:
                lib.refresh()
            self.assertEqual(ctx.exception.code, 'asset_dir_insecure')
            with self.assertRaises(AssetError) as ctx:
                lib.resolve('tone')
            self.assertEqual(ctx.exception.code, 'asset_dir_insecure')
        finally:
            self.root.chmod(original)
            lib.refresh()

    def test_manifest_and_file_permissions(self):
        self.simple_asset()
        manifest_mode = stat.S_IMODE((self.root / 'manifest.json').stat().st_mode)
        file_mode = stat.S_IMODE((self.root / 'tone.wav').stat().st_mode)
        try:
            (self.root / 'manifest.json').chmod(0o664)
            with self.assertRaises(AssetError) as ctx:
                HapticAssetLibrary(self.root)
            self.assertEqual(ctx.exception.code, 'asset_manifest_invalid')
            (self.root / 'manifest.json').chmod(manifest_mode)
            (self.root / 'tone.wav').chmod(0o664)
            with self.assertRaises(AssetError) as ctx:
                HapticAssetLibrary(self.root)
            self.assertEqual(ctx.exception.code, 'asset_file_insecure')
        finally:
            (self.root / 'manifest.json').chmod(manifest_mode)
            (self.root / 'tone.wav').chmod(file_mode)

    def test_intermediate_directory_permissions(self):
        (self.root / 'sub').mkdir(mode=0o700)
        self.write_wav('sub/tone.wav')
        self.write_manifest(manifest_obj([
            asset_entry('a', [variant_entry('default', 'sub/tone.wav')])]))
        original = stat.S_IMODE((self.root / 'sub').stat().st_mode)
        try:
            (self.root / 'sub').chmod(0o775)
            with self.assertRaises(AssetError) as ctx:
                HapticAssetLibrary(self.root)
            self.assertEqual(ctx.exception.code, 'asset_dir_insecure')
        finally:
            (self.root / 'sub').chmod(original)

    def test_manifest_symlink_and_asset_symlinks_rejected(self):
        self.simple_asset()
        manifest = self.root / 'manifest.json'
        real = self.root / 'real_manifest.json'
        manifest.rename(real)
        manifest.symlink_to(real)
        with self.assertRaises(AssetError) as ctx:
            HapticAssetLibrary(self.root)
        self.assertEqual(ctx.exception.code, 'asset_manifest_invalid')
        manifest.unlink()
        real.rename(manifest)

        # File symlink.
        outside = self.tmp / 'outside.wav'
        outside.write_bytes(make_wav_bytes([1, 2, 3, 4]))
        (self.root / 'tone.wav').unlink()
        (self.root / 'tone.wav').symlink_to(outside)
        with self.assertRaises(AssetError) as ctx:
            HapticAssetLibrary(self.root)
        self.assertEqual(ctx.exception.code, 'asset_symlink')

        # Intermediate directory symlink to outside.
        (self.root / 'tone.wav').unlink()
        self.write_wav('tone.wav')
        self.write_manifest(manifest_obj([
            asset_entry('a', [variant_entry('default', 'sub/tone.wav')])]))
        real_sub = self.tmp / 'real_sub'
        real_sub.mkdir()
        (real_sub / 'tone.wav').write_bytes(make_wav_bytes([1, 2, 3, 4]))
        (self.root / 'sub').symlink_to(real_sub, target_is_directory=True)
        with self.assertRaises(AssetError) as ctx:
            HapticAssetLibrary(self.root)
        self.assertEqual(ctx.exception.code, 'asset_symlink')

    def test_toctou_swap_after_refresh_detected_by_resolve(self):
        self.simple_asset()
        lib = self.make_library()
        outside = self.tmp / 'outside.wav'
        outside.write_bytes(make_wav_bytes([9, 9, 9, 9]))
        target = self.root / 'tone.wav'
        target.unlink()
        target.symlink_to(outside)
        # First resolve reads the path freshly and rejects the swap.
        with self.assertRaises(AssetError) as ctx:
            lib.resolve('tone')
        self.assertEqual(ctx.exception.code, 'asset_symlink')

        # Replace with a symlinked intermediate directory as well.
        self.write_wav('sub/tone.wav')
        self.write_manifest(manifest_obj([
            asset_entry('a', [variant_entry('default', 'sub/tone.wav')])]))
        lib.refresh()
        lib.clear_cache()
        shutil.rmtree(self.root / 'sub')
        outside_dir = self.tmp / 'outside_dir'
        outside_dir.mkdir()
        (outside_dir / 'tone.wav').write_bytes(make_wav_bytes([1, 2, 3, 4]))
        (self.root / 'sub').symlink_to(outside_dir, target_is_directory=True)
        with self.assertRaises(AssetError) as ctx:
            lib.resolve('a')
        self.assertEqual(ctx.exception.code, 'asset_symlink')

    def test_failed_refresh_clears_library_fail_closed(self):
        self.simple_asset()
        lib = self.make_library()
        self.assertEqual(lib.resolve('tone').frames, 4)
        manifest = self.root / 'manifest.json'
        manifest.write_text('{broken', encoding='utf-8')
        with self.assertRaises(AssetError) as ctx:
            lib.refresh()
        self.assertEqual(ctx.exception.code, 'asset_manifest_invalid')
        self.assertEqual(lib.list_assets(), [])
        status = lib.status()
        self.assertEqual(status['assets'], 0)
        self.assertEqual(status['cached_entries'], 0)
        self.assertEqual(status['cached_bytes'], 0)


class VariantSelectionTests(HapticAssetsTestBase):
    def test_pure_select_variant_formula_and_validation(self):
        names = ['zeta', 'alpha', 'default', 'mid']
        ordered = sorted(names)
        self.assertEqual(
            select_variant(names, 'a', variant='default'), 'default')
        for seed in (0, 1, 7, 0xFFFFFFFF):
            with self.subTest(seed=seed):
                digest = hashlib.sha256(f'{seed}:asset-x'.encode()).digest()
                expected = ordered[
                    int.from_bytes(digest, 'big') % len(ordered)]
                self.assertEqual(
                    select_variant(names, 'asset-x', 'random', seed=seed),
                    expected)
                self.assertEqual(
                    select_variant(names, 'asset-x', 'auto', seed=seed),
                    expected)
        # seed=None uses default_seed; explicit seed overrides it.
        digest = hashlib.sha256(b'17:asset-x').digest()
        expected = ordered[int.from_bytes(digest, 'big') % len(ordered)]
        self.assertEqual(
            select_variant(names, 'asset-x', 'random', seed=None,
                           default_seed=17), expected)
        self.assertEqual(
            select_variant(names, 'asset-x', 'random', seed=99,
                           default_seed=17),
            select_variant(names, 'asset-x', 'random', seed=99))
        # auto with a single variant returns it regardless of seed/default.
        self.assertEqual(
            select_variant(['solo'], 'asset-x', 'auto', seed=3), 'solo')
        self.assertEqual(
            select_variant(['default'], 'asset-x', 'auto', seed=3), 'default')
        # Invalid request variant.
        for bad in ('', 'other', None, 1, 'DEFAULT'):
            with self.subTest(bad=bad):
                with self.assertRaises(AssetError) as ctx:
                    select_variant(names, 'a', variant=bad)
                self.assertEqual(ctx.exception.code, 'waveform_invalid_variant')
        # Internal invariants broken.
        for bad_names in ([], ['a', 'a'], [None], ['zeta']):
            with self.subTest(bad_names=bad_names):
                with self.assertRaises(AssetError) as ctx:
                    if bad_names == ['zeta']:
                        select_variant(bad_names, 'a', variant='default')
                    else:
                        select_variant(bad_names, 'a', variant='random')
                self.assertEqual(
                    ctx.exception.code, 'waveform_unknown_variant')

    def test_library_resolve_variant_defaults_and_seeds(self):
        self.write_wav('a.wav', [-1000, -1000, -1000, -1000])
        self.write_wav('b.wav', [1000, 1000, 1000, 1000])
        self.write_wav('c.wav', [2000, 2000, 2000, 2000])
        self.write_manifest(manifest_obj([
            asset_entry('tone', [
                variant_entry('zeta', 'c.wav'),
                variant_entry('default', 'a.wav'),
                variant_entry('alpha', 'b.wav'),
            ]),
        ]))
        lib = self.make_library(default_seed=5)
        default_asset = lib.resolve('tone')
        self.assertEqual(default_asset.variant, 'default')
        self.assertEqual(default_asset.asset_id, 'tone')
        self.assertEqual(default_asset.sha256,
                         hashlib.sha256((self.root / 'a.wav').read_bytes()).hexdigest())
        for seed in (None, 0, 3, 123456):
            expected_name = select_variant(
                ['zeta', 'default', 'alpha'], 'tone', 'random',
                seed=seed, default_seed=5)
            asset = lib.resolve('tone', 'random', seed=seed)
            self.assertEqual(asset.variant, expected_name)
            # auto multi follows the same deterministic algorithm.
            auto_asset = lib.resolve('tone', 'auto', seed=seed)
            self.assertEqual(auto_asset.variant, expected_name)
            self.assertIs(asset, auto_asset)
        with self.assertRaises(AssetError) as ctx:
            lib.resolve('tone', 'bogus')
        self.assertEqual(ctx.exception.code, 'waveform_invalid_variant')
        with self.assertRaises(AssetError) as ctx:
            lib.resolve('missing', 'default')
        self.assertEqual(ctx.exception.code, 'asset_unknown')
        with self.assertRaises(AssetError) as ctx:
            lib.resolve('tone', 'default', seed=-1)
        self.assertEqual(ctx.exception.code, 'waveform_invalid_request')

    def test_single_variant_auto_and_list_assets_copy(self):
        self.simple_asset('only', 'only.wav')
        lib = self.make_library()
        asset = lib.resolve('only', 'auto', seed=999)
        self.assertEqual(asset.variant, 'default')
        listed = lib.list_assets()
        self.assertEqual(listed, [{
            'id': 'only',
            'variants': [{'name': 'default', 'file': 'only.wav'}],
        }])
        listed[0]['id'] = 'mutated'
        listed[0]['variants'][0]['file'] = 'changed'
        self.assertEqual(lib.list_assets()[0]['id'], 'only')
        self.assertEqual(lib.list_assets()[0]['variants'][0]['file'], 'only.wav')


class DecodeAndCacheTests(HapticAssetsTestBase):
    def test_decode_formats_24bit_sign_and_readonly_arrays(self):
        # Interleaved stereo: left negative 24-bit, right positive.
        values = [-8388608, 8388607, -1, 1, -4194304, 4194304]
        self.write_wav('tone.wav', values, bits=24)
        values32 = [-2147483648, 2147483647, -1, 1, 0, 0]
        self.write_wav('tone32.wav', values32, bits=32)
        valuesf = [-1.0, 1.0, -0.25, 0.5, 0.0, -0.0]
        self.write_wav('tonef.wav', valuesf, float_format=True)
        self.write_manifest(manifest_obj([
            asset_entry('tone', [variant_entry('default', 'tone.wav')]),
            asset_entry('tone32', [variant_entry('default', 'tone32.wav')]),
            asset_entry('tonef', [variant_entry('default', 'tonef.wav')]),
        ]))
        lib = self.make_library()
        asset = lib.resolve('tone')
        self.assertIsInstance(asset, WaveformAsset)
        self.assertEqual(asset.frames, 3)
        self.assertEqual(asset.rate, 48000)
        self.assertEqual(asset.bits, 24)
        self.assertEqual(asset.format, 'pcm')
        self.assertEqual(asset.left.dtype.name, 'float32')
        self.assertEqual(asset.right.dtype.name, 'float32')
        self.assertEqual(asset.left.shape, (3,))
        self.assertFalse(asset.left.flags.writeable)
        self.assertFalse(asset.right.flags.writeable)
        with self.assertRaises(ValueError):
            asset.left[0] = 0.5
        with self.assertRaises(ValueError):
            asset.left.setflags(write=True)
        self.assertAlmostEqual(float(asset.left[0]), -1.0)
        self.assertAlmostEqual(float(asset.right[0]), 8388607 / 8388608.0)
        self.assertAlmostEqual(float(asset.left[1]), -1 / 8388608.0)
        self.assertAlmostEqual(float(asset.right[1]), 1 / 8388608.0)
        self.assertAlmostEqual(float(asset.left[2]), -0.5)
        self.assertAlmostEqual(float(asset.right[2]), 0.5)
        self.assertAlmostEqual(asset.duration_s, 3 / 48000.0, places=12)

        asset32 = lib.resolve('tone32')
        self.assertAlmostEqual(float(asset32.left[0]), -1.0)
        self.assertGreater(float(asset32.right[0]), 0.999)
        self.assertAlmostEqual(float(asset32.left[1]), -1 / 2147483648.0)

        assetf = lib.resolve('tonef')
        self.assertEqual(assetf.format, 'float')
        self.assertAlmostEqual(float(assetf.left[0]), -1.0)
        self.assertAlmostEqual(float(assetf.right[0]), 1.0)
        self.assertAlmostEqual(float(assetf.left[1]), -0.25)
        self.assertAlmostEqual(float(assetf.right[1]), 0.5)

    def test_cache_hit_eviction_and_held_reference_survives(self):
        # 4 frames stereo float32 => 4 * 2 * 4 = 32 decoded bytes per asset.
        for name, value in (('a', 1000), ('b', 2000), ('c', 3000)):
            self.write_wav(f'{name}.wav', [value, -value, value, -value,
                                           value, -value, value, -value])
        self.write_manifest(manifest_obj([
            asset_entry('a', [variant_entry('default', 'a.wav')]),
            asset_entry('b', [variant_entry('default', 'b.wav')]),
            asset_entry('c', [variant_entry('default', 'c.wav')]),
        ]))
        lib = self.make_library(cache_bytes=64)  # holds exactly two entries
        asset_a = lib.resolve('a')
        first_status = lib.status()
        self.assertEqual(first_status['cached_entries'], 1)
        self.assertEqual(first_status['cached_bytes'], 32)
        self.assertEqual(first_status['cache_misses'], 1)
        self.assertIs(lib.resolve('a'), asset_a)
        self.assertEqual(lib.status()['cache_hits'], 1)
        asset_b = lib.resolve('b')
        self.assertEqual(lib.status()['cached_entries'], 2)
        self.assertEqual(lib.status()['cached_bytes'], 64)
        # Touch A so B is the least recently used entry.
        self.assertIs(lib.resolve('a'), asset_a)
        asset_c = lib.resolve('c')
        status = lib.status()
        self.assertEqual(status['cached_entries'], 2)
        self.assertEqual(status['cached_bytes'], 64)
        self.assertEqual(status['evictions'], 1)
        self.assertLessEqual(status['cached_bytes'], 64)
        # Held references remain fully usable after eviction/clear.
        lib.clear_cache()
        self.assertEqual(lib.status()['cached_entries'], 0)
        self.assertEqual(lib.status()['cached_bytes'], 0)
        for asset in (asset_a, asset_b, asset_c):
            self.assertFalse(asset.left.flags.writeable)
            self.assertEqual(asset.left.shape, (4,))
            self.assertTrue(all(
                float(x) == float(x) and abs(float(x)) <= 1.0
                for x in asset.left))
            _ = asset.left.copy()
            _ = asset.right.copy()

    def test_single_entry_larger_than_cache_is_returned_uncached(self):
        self.simple_asset()
        lib = self.make_library(cache_bytes=8)
        asset = lib.resolve('tone')
        self.assertEqual(asset.frames, 4)
        self.assertEqual(asset.left.shape, (4,))
        status = lib.status()
        self.assertEqual(status['cached_entries'], 0)
        self.assertEqual(status['cached_bytes'], 0)
        self.assertEqual(status['cache_misses'], 1)

    def test_refresh_clears_cache_and_updates_manifest(self):
        self.simple_asset('one', 'one.wav')
        lib = self.make_library()
        asset = lib.resolve('one')
        self.assertEqual(lib.status()['cached_entries'], 1)
        self.write_wav('two.wav', [500, 500, 500, 500])
        self.write_manifest(manifest_obj([
            asset_entry('two', [variant_entry('default', 'two.wav')]),
        ]))
        lib.refresh()
        status = lib.status()
        self.assertEqual(status['assets'], 1)
        self.assertEqual(status['cached_entries'], 0)
        self.assertEqual(status['cached_bytes'], 0)
        self.assertEqual(lib.list_assets()[0]['id'], 'two')
        self.assertFalse(asset.left.flags.writeable)
        self.assertEqual(lib.resolve('two').frames, 2)

    def test_module_import_and_list_do_not_import_numpy(self):
        self.simple_asset()
        code = (
            'import importlib.abc, sys\n'
            'class Blocker(importlib.abc.MetaPathFinder):\n'
            '    def find_spec(self, fullname, path, target=None):\n'
            "        if fullname == 'numpy' or fullname.startswith('numpy.'):\n"
            "            raise ImportError('numpy blocked')\n"
            'sys.meta_path.insert(0, Blocker())\n'
            f'sys.path.insert(0, {str(_ROOT)!r})\n'
            'import ds5.haptic_assets as ha\n'
            f'lib = ha.HapticAssetLibrary({str(self.root)!r})\n'
            'assets = lib.list_assets()\n'
            'status = lib.status()\n'
            'assert assets[0]["id"] == "tone"\n'
            'assert status["assets"] == 1\n'
            'assert "numpy" not in sys.modules\n'
        )
        proc = subprocess.run(
            [sys.executable, '-c', code], capture_output=True, text=True,
            timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_decode_wav_data_helper_lazy_and_24bit(self):
        raw = make_wav_bytes([-8388608, 10], bits=24)
        asset = decode_wav_data(raw, asset_id='helper')
        self.assertEqual(asset.asset_id, 'helper')
        self.assertEqual(asset.variant, 'default')
        self.assertEqual(asset.frames, 1)
        self.assertAlmostEqual(float(asset.left[0]), -1.0)
        self.assertAlmostEqual(float(asset.right[0]), 10 / 8388608.0)
        with self.assertRaises(AssetError) as ctx:
            decode_wav_data(b'RIFF')
        self.assertEqual(ctx.exception.code, 'asset_truncated')


if __name__ == '__main__':
    unittest.main()
