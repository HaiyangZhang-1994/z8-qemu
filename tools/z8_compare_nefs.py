# SPDX-License-Identifier: GPL-2.0-or-later
"""Compare two NEF files written by two firmwares from the same emulated sensor input.

The RAW strip must be byte-identical. Metadata differences are listed, because
firmware versions, dates and serial numbers differ legitimately while, for
example, a changed MakerNote ShutterMode (0x0034) has broken in-camera RAW
processing before. This reads structure only; it neither decodes nor approves a photo.

  python3 tools/z8_compare_nefs.py original.NEF patched.NEF
"""
import argparse
import hashlib
import json
from pathlib import Path
import struct

SIZES = {1: 1, 2: 1, 3: 2, 4: 4, 5: 8, 6: 1, 7: 1, 8: 2, 9: 4, 10: 8, 11: 4, 12: 8, 13: 4}
SUB_IFDS, EXIF, STRIP_OFFSETS, STRIP_BYTES, MAKER_NOTE = 0x14a, 0x8769, 0x111, 0x117, 0x927c
MAX_ENTRIES = 1024


def values(data, order, kind, raw):
    if kind in (3, 4, 13):
        code = 'H' if kind == 3 else 'I'
        return list(struct.unpack(f'{order}{len(raw) // SIZES[kind]}{code}', raw))
    return None


def read_ifd(data, base, offset, order):
    """Return ({tag: (type, raw value bytes)}, next IFD offset); every range is checked."""
    if base + offset + 2 > len(data):
        raise ValueError(f'IFD outside the file at {offset:#x}')
    count, = struct.unpack_from(order + 'H', data, base + offset)
    if count > MAX_ENTRIES or base + offset + 6 + 12 * count > len(data):
        raise ValueError(f'IFD too long at {offset:#x}')
    entries = {}
    for index in range(count):
        at = base + offset + 2 + 12 * index
        tag, kind, number = struct.unpack_from(order + 'HHI', data, at)
        if kind not in SIZES:
            raise ValueError(f'Unknown type {kind} of tag {tag:#06x}')
        size = SIZES[kind] * number
        start = at + 8 if size <= 4 else base + struct.unpack_from(order + 'I', data, at + 8)[0]
        if start + size > len(data):
            raise ValueError(f'Value of tag {tag:#06x} is outside the file')
        entries[tag] = kind, data[start:start + size]
    following, = struct.unpack_from(order + 'I', data, base + offset + 2 + 12 * count)
    return entries, following


def byte_order(data, at):
    if data[at:at + 4] == b'II*\0':
        return '<'
    if data[at:at + 4] == b'MM\0*':
        return '>'
    raise ValueError('Not a TIFF header')


def describe(path):
    """Tags of every IFD by name, and size and SHA-256 of every image strip."""
    data = Path(path).read_bytes()
    order = byte_order(data, 0)
    tags, strips = {}, {}

    def collect(name, offset, base=0, endian=order):
        entries, following = read_ifd(data, base, offset, endian)
        for tag, (kind, raw) in entries.items():
            if tag in (STRIP_OFFSETS, STRIP_BYTES) or tag == MAKER_NOTE:
                continue
            tags[f'{name}/{tag:#06x}'] = raw
        if STRIP_OFFSETS in entries and STRIP_BYTES in entries:
            starts, lengths = (values(data, endian, *entries[tag]) for tag in (STRIP_OFFSETS, STRIP_BYTES))
            payload = b''
            for start, length in zip(starts, lengths, strict=True):
                if start + length > len(data):
                    raise ValueError(f'Image strip of {name} is outside the file')
                payload += data[start:start + length]
            strips[name] = dict(bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
        return entries, following

    entries, _ = collect('ifd0', struct.unpack_from(order + 'I', data, 4)[0])
    for index, offset in enumerate(values(data, order, *entries[SUB_IFDS]) if SUB_IFDS in entries else ()):
        collect(f'sub{index}', offset)
    if EXIF in entries:
        exif, _ = collect('exif', values(data, order, *entries[EXIF])[0])
        note = exif.get(MAKER_NOTE, (7, b''))[1]
        if note.startswith(b'Nikon\0'):
            # Nikon type 3 MakerNote: its own TIFF header, 10 bytes in, is the base of its offsets.
            base = data.index(note) + 10
            endian = byte_order(data, base)
            collect('makernote', struct.unpack_from(endian + 'I', data, base + 4)[0], base, endian)
    return dict(file=Path(path).name, bytes=len(data), strips=strips, tags=tags)


def compare(first, second):
    a, b = describe(first), describe(second)
    if not a['strips']:
        raise ValueError('No image strip in the first file')
    main = max(a['strips'], key=lambda name: a['strips'][name]['bytes'])
    different = sorted(tag for tag in a['tags'].keys() & b['tags'].keys() if a['tags'][tag] != b['tags'][tag])
    return dict(
        files=[{key: side[key] for key in ('file', 'bytes', 'strips')} for side in (a, b)],
        raw_strip=main, raw_identical=a['strips'][main] == b['strips'].get(main),
        only_in_first=sorted(a['tags'].keys() - b['tags'].keys()),
        only_in_second=sorted(b['tags'].keys() - a['tags'].keys()),
        different={tag: [a['tags'][tag][:32].hex(), b['tags'][tag][:32].hex()] for tag in different})


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('first', type=Path)
    parser.add_argument('second', type=Path)
    args = parser.parse_args()
    report = compare(args.first, args.second)
    print(json.dumps(report, indent=1))
    return 0 if report['raw_identical'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
