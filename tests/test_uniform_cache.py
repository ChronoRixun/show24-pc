"""Exercise Show 24 cache repair at boot with a synthetic CPU-only guest."""

import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest

from test_probe import package


ROOT = Path(__file__).resolve().parents[1]
EXE = Path(os.environ.get('BB_UNIFORM_TEST_EXE',
                          ROOT / 'out' / ('bb-probe.exe' if os.name == 'nt' else 'bb-probe')))
GARMENTS = ('pants-color', 'jersey-color', 'pants-normal', 'jersey-normal')
KIT = Path('download0/ARENAUNIFORMS/HOME/GENERATEDUNIFORM.BIN')


def texture(name, levels):
    header = bytearray(0x100 + 32 * len(levels))
    header[:12] = b'TXSTPS4\0\x08\0\0\0'
    header[0x30:0x30 + len(name)] = name.encode('ascii')
    payload = b''.join(levels)
    length = len(header) + len(payload)
    struct.pack_into('<IIII', header, 0xc, length, length, 1, len(levels))
    struct.pack_into('<I', header, 0x80, len(payload))
    offset = 0
    for index, level in enumerate(levels):
        struct.pack_into('<II', header, 0x100 + index * 32, offset, len(level))
        offset += len(level)
    return bytes(header) + payload


def uniform(*, packed=False, populated=None, garments=GARMENTS):
    prefix = b'VERS\x01\0\x08\0' if packed else b''
    prefix += b'DUNI\x68\x01\x03\0'
    first_record = 0x178 if packed else 0x16e
    records = [texture('ColorPalette', [b'\x01' * 256])]
    for garment in garments:
        levels = [bytes(16) for _ in range(7)]
        if garment == populated:
            levels[-1] = bytes(15) + b'\x01'
        records.append(texture(garment, levels))
    sizes = [len(record) for record in records]
    return prefix.ljust(first_record, b'\0') + b''.join(records) + struct.pack('<43I', *sizes, *([0] * (43 - len(sizes))))


def write_sfo(path, title):
    key, value = b'TITLE_ID\0', title.encode('ascii') + b'\0'
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(struct.pack('<4sIIIIHHIII', b'\0PSF', 0x101, 36, 36 + len(key), 1,
                                 0, 0x204, len(value), len(value), 0) + key + value)


@unittest.skipUnless(EXE.is_file(), 'build bb-probe first or set BB_UNIFORM_TEST_EXE')
class UniformCacheTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.user = self.root / 'user'
        self.kit = self.user / KIT
        self.kit.parent.mkdir(parents=True)
        self.backup = self.kit.with_suffix('.BIN.blank-bak')

    def boot(self, *, title='CUSA43942', switch=None):
        sfo = self.root / 'app0' / 'sce_sys' / 'param.sfo'
        write_sfo(sfo, title)
        boot = self.root / 'boot.bin'
        boot.write_bytes(package(b'\xff\x25\x02\0\0\0\x90\x90', [(8, 1, 0, 0)], ['fixture-import']))
        env = dict(os.environ)
        env.pop('BB_SHOW_UNIFORM_READBACK', None)
        if switch is not None:
            env['BB_SHOW_UNIFORM_READBACK'] = switch
        result = subprocess.run([str(EXE.resolve()), str(boot), '--cpu-only', '--app0',
                                 str(sfo.parent.parent), '--user', str(self.user)],
                                env=env, capture_output=True, text=True, timeout=15)
        self.assertEqual(result.returncode, 20, result.stdout + result.stderr)

    def test_moves_both_blank_layouts_and_preserves_existing_backup(self):
        away = self.kit.parent.parent / 'AWAY' / self.kit.name
        away.parent.mkdir()
        self.kit.write_bytes(uniform())
        away.write_bytes(uniform(packed=True))
        self.backup.write_bytes(b'previous backup')
        self.boot()
        self.assertFalse(self.kit.exists())
        self.assertFalse(away.exists())
        self.assertEqual(self.backup.read_bytes(), b'previous backup')
        self.assertEqual(self.backup.with_suffix('.blank-bak.1').read_bytes(), uniform())
        self.assertEqual(away.with_suffix('.BIN.blank-bak').read_bytes(), uniform(packed=True))

    def test_leaves_nonzero_byte_in_any_garment_untouched(self):
        for garment in GARMENTS:
            with self.subTest(garment=garment):
                data = uniform(populated=garment)
                self.kit.write_bytes(data)
                self.boot()
                self.assertEqual(self.kit.read_bytes(), data)
                self.assertFalse(self.backup.exists())

    def test_leaves_malformed_cache_untouched(self):
        gap = bytearray(uniform())
        first_garment = 0x16e + 0x220
        struct.pack_into('<I', gap, first_garment + 0x100 + 32, 17)
        for data in (b'garbage', bytes(4096), uniform()[:-1], bytes(gap),
                     uniform(garments=GARMENTS[:-1]), uniform(garments=GARMENTS + GARMENTS[:1])):
            with self.subTest(length=len(data)):
                self.kit.write_bytes(data)
                self.boot()
                self.assertEqual(self.kit.read_bytes(), data)
                self.assertFalse(self.backup.exists())

    def test_switch_and_title_guard(self):
        data = uniform()
        self.kit.write_bytes(data)
        self.boot(switch='0')
        self.assertEqual(self.kit.read_bytes(), data)
        self.boot(title='CUSA35521')
        self.assertEqual(self.kit.read_bytes(), data)
        self.assertFalse(self.backup.exists())

    def test_real_blank_profile_cache(self):
        fixture = os.environ.get('SHOW24_BLANK_UNIFORM_FIXTURE')
        if not fixture:
            self.skipTest('set SHOW24_BLANK_UNIFORM_FIXTURE to a local blank cache')
        shutil.copyfile(fixture, self.kit)
        self.boot()
        self.assertFalse(self.kit.exists())
        self.assertEqual(self.backup.read_bytes(), Path(fixture).read_bytes())

    def test_real_populated_profile_cache(self):
        fixture = os.environ.get('SHOW24_POPULATED_UNIFORM_FIXTURE')
        if not fixture:
            self.skipTest('set SHOW24_POPULATED_UNIFORM_FIXTURE to a local populated cache')
        shutil.copyfile(fixture, self.kit)
        self.boot()
        self.assertEqual(self.kit.read_bytes(), Path(fixture).read_bytes())
        self.assertFalse(self.backup.exists())


if __name__ == '__main__':
    unittest.main()
