# SPDX-License-Identifier: GPL-2.0-or-later
"""Read-only integrity checks of a paused Z8 C3.11 guest.

Every check takes ``read(address, size) -> bytes``, so it runs against QTest,
a saved dump or a synthetic test image. Nothing is written to the guest. A
clean result means that these structures were consistent at that moment, not
that the firmware is safe to install on a camera.
"""
import json
from pathlib import Path
import re
import struct

PROFILE = Path(__file__).resolve().parents[1] / 'profiles/z8-c311-health.json'
RAM = (0xa00000000, 0xa40000000)
CODE = (0x40160000, 0x42000000)
STACK_WARN = 0.85
MAX_CHUNKS = 200000


def load_profile(path=PROFILE):
    def convert(value):
        if isinstance(value, dict):
            return {key: convert(item) for key, item in value.items()}
        if isinstance(value, list):
            return [convert(item) for item in value]
        return int(value, 16) if isinstance(value, str) and re.fullmatch('0x[0-9a-f]+', value) else value

    profile = convert(json.loads(Path(path).read_text(encoding='utf-8')))
    if profile['schema'] != 1:
        raise ValueError('Unsupported health profile')
    return profile


def in_ram(address, size=1):
    return RAM[0] <= address and address + size <= RAM[1]


def u32(read, address):
    return struct.unpack('<I', read(address, 4))[0]


def crashed(read, profile):
    """True once the firmware's own fatal-exception handler has run."""
    return read(profile['crash']['flag'], 1) != b'\0'


def callers(read, sp, size=0x800):
    """Return addresses on the crashed stack, innermost first. Stale ones can be among them."""
    size = min(size, RAM[1] - sp) & ~7
    if not in_ram(sp) or size <= 0:
        return []
    found = []
    for value in struct.unpack(f'<{size // 8}Q', read(sp, size)):
        # A return address follows a BL or BLR.
        if CODE[0] < value < CODE[1] and value % 4 == 0:
            call = u32(read, value - 4)
            if call >> 26 == 0x25 or call & 0xfffffc1f == 0xd63f0000:
                found.append(hex(value))
    return found


def crash_report(read, registers, profile):
    """Describe the exception from the CPU that is parked in the fatal handler.

    ``registers`` holds one QEMU ``info registers`` text per CPU. Return None
    while the handler is still writing its own log and no CPU is parked yet.
    """
    for cpu, text in enumerate(registers):
        values = {name.upper(): int(value, 16)
                  for name, value in re.findall(r'\b(PC|X\d\d)=([0-9a-fA-F]{16})', text)}
        if values.get('PC') != profile['crash']['park_pc']:
            continue
        report = dict(cpu=cpu, esr=hex(values['X23']), far=hex(values['X22']))
        context = values['X19']
        if in_ram(context, 0x108):
            saved = struct.unpack('<33Q', read(context, 0x108))
            report.update(pc=hex(saved[32]), lr=hex(saved[30]), sp=hex(saved[31]),
                          registers=[hex(value) for value in saved[:30]],
                          callers=callers(read, saved[31]))
        report['signature'] = f"{report.get('pc', '?')}/esr={report['esr']}"
        return report
    return None


def check_tables(read, profile):
    """A count that differs from its own ROM table makes the camera read past the table."""
    rows = []
    for item in profile['tables']:
        runtime, rom = u32(read, item['runtime_count']), u32(read, item['rom_count'])
        # The RAM copy is zero until the owning service has started.
        rows.append(dict(name=item['name'], runtime=runtime, rom=rom,
                         ok=None if runtime == 0 else runtime == rom))
    return rows


def check_tasks(read, profile, warn=STACK_WARN):
    """Stack high-water marks. Stacks start as zeros, so the lowest non-zero byte is the deepest use."""
    spec = profile['tasks']
    count = u32(read, spec['count'])
    if not 0 < count <= spec['limit']:
        raise ValueError(f'Implausible task count {count}')
    rows = []
    for index, tcb in enumerate(struct.unpack(f'<{count}Q', read(spec['table'], 8 * count))):
        if not in_ram(tcb, 0x78):
            continue
        block = read(tcb, 0x78)
        record, = struct.unpack_from('<Q', block, 0x10)
        saved_sp, = struct.unpack_from('<Q', block, 0x28)
        if not in_ram(record, 0x48):
            continue
        fields = read(record, 0x48)
        context, entry = struct.unpack_from('<QQ', fields, 8)
        size, base = struct.unpack_from('<QQ', fields, 0x20)
        if not size or size > 0x100000 or not in_ram(base, size):
            continue
        stack = read(base, size)
        used = len(stack.lstrip(b'\0'))
        outside = saved_sp != 0 and not base <= saved_sp <= base + size
        rows.append(dict(task=index + 1, entry=hex(entry), context=hex(context), stack=hex(base),
                         bytes=size, used=used, ratio=round(used / size, 3),
                         sp_outside=outside, ok=not outside and used < size * warn))
    return rows


def check_heap(read, state, size, base):
    """Walk every dlmalloc chunk from the pool base to ``top`` and test the boundary tags."""
    result = dict(base=hex(base), bytes=size, chunks=0, used=0, free=0, largest_free=0, ok=True, error=None)

    def fail(address, reason):
        result.update(ok=False, error=f'{reason} at {address:#x}')
        return result

    if not in_ram(base, size) or not base <= state < base + size:
        return fail(state, 'pool record outside RAM')
    top_size, = struct.unpack('<Q', read(state + 0x10, 8))
    top, = struct.unpack('<Q', read(state + 0x28, 8))
    if not base < top < base + size or top + top_size > base + size:
        return fail(top, 'top chunk outside the pool')
    data = read(base, top + 16 - base)
    offset, previous_used, previous_size = 0, True, 0
    while base + offset < top:
        if result['chunks'] >= MAX_CHUNKS:
            return fail(base + offset, 'too many chunks')
        previous_foot, head = struct.unpack_from('<QQ', data, offset)
        length, used = head & ~7, bool(head & 2)
        if length < 32 or length % 16 or base + offset + length > top:
            return fail(base + offset, f'bad chunk size {length:#x}')
        if bool(head & 1) != previous_used:
            return fail(base + offset, 'previous-in-use bit differs from the previous chunk')
        if not previous_used and previous_foot != previous_size:
            return fail(base + offset, 'free chunk size differs from its footer')
        result['chunks'] += 1
        result['used' if used else 'free'] += length
        if not used:
            result['largest_free'] = max(result['largest_free'], length)
        previous_used, previous_size = used, length
        offset += length
    result['free'] += top_size
    result['largest_free'] = max(result['largest_free'], top_size)
    return result


def check_heaps(read, profile):
    spec = profile['heaps']
    rows = []
    for index in range(spec['count']):
        state, size, base = struct.unpack('<3Q', read(spec['pools'] + 32 * index, 24))
        if state:
            rows.append(dict(pool=index, **check_heap(read, state, size & 0xffffffff, base)))
    return rows


def inspect(read, profile):
    """All checks at one paused moment. ``problems`` lists only what failed."""
    result = dict(crashed=crashed(read, profile), tables=check_tables(read, profile),
                  tasks=check_tasks(read, profile), heaps=check_heaps(read, profile))
    problems = []
    if result['crashed']:
        problems.append('firmware fatal handler ran')
    problems += [f"table {row['name']}: runtime count {row['runtime']}, ROM table {row['rom']}"
                 for row in result['tables'] if row['ok'] is False]
    problems += [f"task {row['task']} ({row['context']}): stack {row['used']}/{row['bytes']} bytes"
                 + (', SP outside its stack' if row['sp_outside'] else '')
                 for row in result['tasks'] if not row['ok']]
    problems += [f"heap {row['pool']}: {row['error']}" for row in result['heaps'] if not row['ok']]
    result['problems'] = problems
    return result
