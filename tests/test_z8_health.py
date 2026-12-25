# SPDX-License-Identifier: GPL-2.0-or-later
"""Synthetic guest images only: no firmware bytes are read."""
from pathlib import Path
import struct
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / 'tools'), str(ROOT / 'lab')]

import exfat_card
import z8_compare_nefs
import z8_health
import z8_soak

PROFILE = z8_health.load_profile()
HEAP, TCB, RECORD, STACK = 0xa10000000, 0xa05000000, 0xa05001000, 0xa05002000


class Image(dict):
    def put(self, address, data):
        self.update({address + index: value for index, value in enumerate(data)})

    def read(self, address, size):
        return bytes(self.get(address + index, 0) for index in range(size))


def guest():
    image = Image()
    table = PROFILE['tables'][0]
    image.put(table['runtime_count'], struct.pack('<I', 617))
    image.put(table['rom_count'], struct.pack('<I', 617))
    image.put(PROFILE['tasks']['count'], struct.pack('<I', 1))
    image.put(PROFILE['tasks']['table'], struct.pack('<Q', TCB))
    image.put(TCB + 0x10, struct.pack('<Q', RECORD))
    image.put(TCB + 0x28, struct.pack('<Q', STACK + 0xf00))
    image.put(RECORD + 8, struct.pack('<QQ', 0x1111, 0x2222))
    image.put(RECORD + 0x20, struct.pack('<QQ', 0x1000, STACK))
    image.put(STACK + 0xe00, b'\1' * 0x200)
    # Pool: a used chunk that holds the malloc state, a free chunk, a used chunk, then the top chunk.
    image.put(PROFILE['heaps']['pools'], struct.pack('<3Q', HEAP + 0x10, 0x1000, HEAP))
    for offset, foot, head in ((0, 0, 0x100 | 3), (0x100, 0, 0x80 | 1), (0x180, 0x80, 0x40 | 2), (0x1c0, 0, 0xe00 | 1)):
        image.put(HEAP + offset, struct.pack('<QQ', foot, head))
    image.put(HEAP + 0x20, struct.pack('<Q', 0xe00))
    image.put(HEAP + 0x38, struct.pack('<Q', HEAP + 0x1c0))
    return image


class HealthTests(unittest.TestCase):
    def problems(self, image):
        return z8_health.inspect(image.read, PROFILE)['problems']

    def test_consistent_guest(self):
        report = z8_health.inspect(guest().read, PROFILE)
        self.assertEqual(report['problems'], [])
        self.assertEqual((report['tasks'][0]['used'], report['heaps'][0]['chunks']), (0x200, 3))
        self.assertEqual((report['heaps'][0]['free'], report['heaps'][0]['largest_free']), (0xe80, 0xe00))

    def test_setting_count_one_past_its_table(self):
        image = guest()
        image.put(PROFILE['tables'][0]['runtime_count'], struct.pack('<I', 618))
        self.assertEqual(self.problems(image), ['table setting-items: runtime count 618, ROM table 617'])

    def test_setting_service_not_started(self):
        image = guest()
        image.put(PROFILE['tables'][0]['runtime_count'], bytes(4))
        self.assertEqual(self.problems(image), [])

    def test_stack_nearly_full_and_sp_outside(self):
        image = guest()
        image.put(STACK + 0x40, b'\1')
        self.assertIn('stack 4032/4096', self.problems(image)[0])
        image = guest()
        image.put(TCB + 0x28, struct.pack('<Q', STACK - 16))
        self.assertIn('SP outside', self.problems(image)[0])

    def test_heap_overrun_is_found(self):
        for address, value, text in ((HEAP + 0x108, 0x4141414141414141, 'bad chunk size'),
                                     (HEAP + 0x180, 0x70, 'footer'), (HEAP + 0x188, 0x43, 'previous-in-use')):
            image = guest()
            image.put(address, struct.pack('<Q', value))
            self.assertIn(text, self.problems(image)[0])

    def test_crash_report_waits_for_the_parked_cpu(self):
        image, context = guest(), 0xa06000000
        self.assertFalse(z8_health.crashed(image.read, PROFILE))
        image.put(PROFILE['crash']['flag'], b'\1')
        self.assertTrue(z8_health.crashed(image.read, PROFILE))
        image.put(context, struct.pack('<33Q', *range(30), 0x40001000, 0xa06000200, 0x40002000))
        text = 'PC={:016x} X00=0000000000000000\nX19={:016x} X20=0000000000000000 X22=0000000000000000 X23=0000000096000006'
        self.assertIsNone(z8_health.crash_report(image.read, [text.format(0x40001234, context)], PROFILE))
        report = z8_health.crash_report(image.read, ['', text.format(PROFILE['crash']['park_pc'], context)], PROFILE)
        self.assertEqual((report['cpu'], report['signature'], report['lr']), (1, '0x40002000/esr=0x96000006', '0x40001000'))
        image.put(0xa06000208, struct.pack('<2Q', 0x40200008, 0x40200010))
        image.put(0x40200004, struct.pack('<I', 0x94000010))
        self.assertEqual(z8_health.callers(image.read, 0xa06000200), ['0x40200008'])


class SoakTests(unittest.TestCase):
    def test_every_step_exists(self):
        for spec in z8_soak.SCENARIOS.values():
            for step in spec['steps']:
                self.assertTrue(callable(getattr(z8_soak.Run, step)))
        for scenarios, _ in z8_soak.PRESETS.values():
            self.assertLessEqual(set(scenarios), set(z8_soak.SCENARIOS))

    def test_summary_separates_what_the_baseline_also_shows(self):
        def row(firmware, *problems, completed=True):
            return dict(firmware=firmware, problems=list(problems), completed=completed and not problems)
        report = z8_soak.summarize([row('main', '2-burst: crash A'), row('main', 'crash B'), row('baseline', 'crash A'),
                                    row('baseline', completed=False)])
        self.assertEqual(report['only_in_main'], ['crash B'])
        self.assertEqual(report['firmware']['baseline']['not_carried_out'], 1)
        self.assertNotIn('fault_rate_upper_bound', report)
        self.assertEqual(z8_soak.summarize([row('main')] * 12)['fault_rate_upper_bound'], 0.221)


class UsedCardTests(unittest.TestCase):
    def test_used_card_has_old_photos_leftovers_and_little_space(self):
        with tempfile.TemporaryDirectory() as folder:
            card = Path(folder) / 'card.raw'
            exfat_card.create_exfat_card(card, size_bytes=256 * 1024 * 1024)
            info = exfat_card.make_used_card(card, photos=20, free_mib=64)
            files = {row['path']: row['size'] for row in exfat_card.catalog(card)}
            self.assertEqual(files['Z8PRESTP.BIN'], 4096)
            self.assertEqual(files['FILLER.BIN'], info['filler'])
            self.assertEqual(sum(path.endswith('.NEF') for path in files), 20)
            self.assertEqual(exfat_card.extract_file(card, 'Z8PRESTP.BIN'), b'\xa5' * 4096)


class CompareNefTests(unittest.TestCase):
    @staticmethod
    def nef(strip, shutter_mode):
        def ifd(entries, at):
            return struct.pack('<H', len(entries)) + b''.join(struct.pack('<HHII', *entry) for entry in entries) + bytes(4)
        note = b'Nikon\0\2\0\0\0II*\0' + struct.pack('<I', 8) + ifd([(0x34, 3, 1, shutter_mode)], 8)
        data = bytearray(b'II*\0' + struct.pack('<I', 8))
        data += ifd([(0x14a, 4, 1, 64), (0x8769, 4, 1, 128)], 8)
        data = data.ljust(64, b'\0') + ifd([(0x111, 4, 1, 256), (0x117, 4, 1, len(strip))], 64)
        data = data.ljust(128, b'\0') + ifd([(0x927c, 7, len(note), 160)], 128)
        data = data.ljust(160, b'\0') + note
        return bytes(data.ljust(256, b'\0') + strip)

    def test_raw_strip_and_maker_note_are_compared(self):
        with tempfile.TemporaryDirectory() as folder:
            first, second, third = (Path(folder) / name for name in ('a.NEF', 'b.NEF', 'c.NEF'))
            first.write_bytes(self.nef(b'raw' * 50, 0x10))
            second.write_bytes(self.nef(b'raw' * 50, 0x60))
            third.write_bytes(self.nef(b'war' * 50, 0x10))
            report = z8_compare_nefs.compare(first, second)
            self.assertTrue(report['raw_identical'])
            self.assertEqual(report['different'], {'makernote/0x0034': ['1000', '6000']})
            self.assertFalse(z8_compare_nefs.compare(first, third)['raw_identical'])

    def test_offsets_outside_the_file_are_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'short.NEF'
            path.write_bytes(self.nef(b'raw' * 50, 0x10)[:-1])
            with self.assertRaises(ValueError):
                z8_compare_nefs.describe(path)


if __name__ == '__main__':
    unittest.main()
