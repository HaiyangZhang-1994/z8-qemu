# SPDX-License-Identifier: GPL-2.0-or-later
"""Optional, manually started test of one Z8 MAIN: seeded, camera-like use, repeated, with a log of every fault.

Nothing else in this repository calls this tool, and the normal lab is unchanged.

Each run boots a fresh lab/z8_lab.py process, performs one scenario, checks the
guest with tools/z8_health.py after every step, and saves result.json plus the
last screen. Many faults here depend on timing, so a single clean run says
little: --preset full repeats every scenario. Give the original MAIN as
--baseline: a fault that it also shows points to the emulator or to the stock
firmware, not to the patch.

  python3 tools/z8_soak.py patched.main                       # each quick scenario once
  python3 tools/z8_soak.py patched.main --baseline original.main --preset full

report.json and one directory per run (result.json, lab.log, screen.png) are
written to .local/soak/<name>-<time>/. The exit code is 1 if a fault was found.

A clean report does not show that a firmware is safe on a camera.
"""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import math
import os
from pathlib import Path
import random
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

import make_cmos
import z8_compare_nefs

ROOT = Path(__file__).resolve().parents[1]
LIVE_VIEW = 1495
# Custom settings > d shooting/display > d3 pre-release capture > pre-release burst > third choice.
PRE_RELEASE_PATH = (('left', (1, 0)), ('down', (1, 1)), ('down', (1, 2)), ('right', (377, 0)), ('down', (377, 5)),
                    ('right', (382, None)), ('down', (382, 30)), ('right', (428, 0)), ('right', (429, 0)),
                    ('down', (429, 2)), ('right', (428, 0)))
# Photo shooting menu > image quality > RAW, then RAW recording > lossless compression.
RAW_PATH = (('left', (1, 0)), ('right', (25, None)), ('down', (25, 9)), ('right', (44, 0)), ('right', (45, None)),
            ('up', (45, 6)), ('right', (44, 0)), ('left', (25, 9)), ('down', (25, 11)), ('right', (52, None)),
            ('up', (52, 0)), ('right', (25, 11)))
FULL_SIZE = (8256, 5504, 14)
# Release-mode dial states read back from the guest: [group, continuous kind, third-party C20 flag].
RELEASE_MODES = {'single': [0, 0, 0], 'cl': [1, 0, 0], 'ch': [1, 1, 0], 'c20': [1, 1, 1],
                 'c15': [1, 6, 0], 'c30': [1, 3, 0], 'c60': [1, 5, 0], 'c120': [1, 4, 0]}
SCENARIOS = {
    # One lossless RAW from the shutter to the card; the only scenario that is compared byte by byte with the baseline.
    'photo': dict(steps=('photo',), card='blank'),
    'burst': dict(steps=('mode', 'burst'), card='blank'),
    'long-burst': dict(steps=('mode', 'long_burst'), card='blank'),
    'slow-card': dict(steps=('mode', 'long_burst'), card='blank', write_bps=20_000_000),
    'used': dict(steps=('menu_walk', 'mode', 'burst'), card='used'),
    # A Z8 owner's report: long CH burst, a pause, a second burst, then C30 while files are still being written.
    'mode-switch': dict(steps=('mode', 'long_burst', 'pause', 'long_burst', 'switch_c30', 'burst'), card='blank',
                        write_bps=100_000_000),
    'dwell': dict(steps=('mode', 'dwell', 'burst', 'dwell'), card='blank'),
}
# name: (scenarios, runs of each)
PRESETS = {'quick': (('photo', 'burst', 'mode-switch', 'used'), 1), 'full': (tuple(SCENARIOS), 5)}


class GuestFault(Exception):
    """The run ended because the guest crashed, stopped or failed an integrity check."""


class Lab:
    def __init__(self, args, main, scenario, output):
        self.output = output
        with socket.socket() as probe:
            probe.bind(('127.0.0.1', 0))
            port = probe.getsockname()[1]
        self.url = f'http://127.0.0.1:{port}'
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        spec = SCENARIOS[scenario]
        command = [sys.executable, '-B', str(ROOT / 'lab/z8_lab.py'), '--main', str(main), '--qemu', str(args.qemu),
                   '--raw', str(args.raw), '--output', str(output / 'lab'), '--port', str(port),
                   '--card-mode', spec['card'], '--card-write-bps', str(spec.get('write_bps', 0)),
                   '--continue-unknown', str(args.continue_unknown)]
        self.log = (output / 'lab.log').open('w', encoding='utf-8')
        self.process = subprocess.Popen(command, stdout=self.log, stderr=subprocess.STDOUT)

    def request(self, route, body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + route, data, {'Content-Type': 'application/json'})
        with self.opener.open(request, timeout=60) as reply:
            return reply.read()

    def post(self, route, **body):
        return json.loads(self.request(route, body))

    def status(self):
        if self.process.poll() is not None:
            raise GuestFault('emulator process ended')
        status = json.loads(self.request('/api/status'))
        if status.get('guest_crash'):
            raise GuestFault('crash')
        if status.get('error') or status['booted'] and '停机' in status['phase']:
            raise GuestFault('guest stopped: ' + str(status.get('error') or status['phase']))
        return status

    def close(self):
        if self.process.poll() is None:
            try:
                # Let the lab stop its own QEMU before the server process goes away.
                self.post('/api/stop')
                for _ in range(40):
                    if json.loads(self.request('/api/status'))['phase'] == '已停止':
                        break
                    time.sleep(0.25)
            except (OSError, urllib.error.URLError):
                pass
            self.process.terminate()
            try:
                self.process.wait(timeout=20)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.log.close()


class Run:
    """One seeded scenario. All waits are guest virtual time, so host load does not change them."""

    def __init__(self, lab, args, scenario, seed):
        self.lab, self.args, self.scenario = lab, args, scenario
        self.random = random.Random(seed)
        self.record = dict(scenario=scenario, seed=seed, steps=[], problems=[], crash=None, completed=False)
        self.deadline = time.monotonic() + args.timeout

    def wait(self, seconds):
        end = self.lab.status()['virtual_s'] + seconds
        while self.lab.status()['virtual_s'] < end:
            if time.monotonic() > self.deadline:
                raise TimeoutError('host time limit reached')
            time.sleep(0.1)

    def jitter(self, low, high):
        self.wait(self.random.uniform(low, high))

    def boot(self):
        while True:
            if time.monotonic() > self.deadline:
                raise TimeoutError('no live view before the host time limit')
            try:
                status = self.lab.status()
                if status['ready'] and status['diag'].get('menu', {}).get('page_id') == LIVE_VIEW:
                    break
            except (urllib.error.URLError, ConnectionError):
                pass
            time.sleep(0.5)
        self.lab.post('/api/half', down=False)
        self.wait(2)

    def check_display(self):
        """The screen can freeze while the rest of the firmware keeps running and still plays the shutter sound."""
        self.lab.post('/api/half', down=True)
        self.wait(1.5)
        before = self.lab.status()['lcd_frames']
        self.wait(2)
        status = self.lab.status()
        self.lab.post('/api/half', down=False)
        self.wait(0.5)
        if status['lcd_frames'] == before:
            self.record['problems'].append('display stopped: no new LCD frame in 2 s')
            raise GuestFault('display')

    def check(self, step):
        self.check_display()
        health = self.lab.post('/api/health')
        if 'error' in health:
            raise RuntimeError('health check failed: ' + health['error'])
        status = self.lab.status()
        self.record['steps'].append(dict(
            step=step, virtual_s=status['virtual_s'], problems=health['problems'],
            deepest_stacks=sorted(health['tasks'], key=lambda row: -row['ratio'])[:5],
            heap_free=[row['free'] for row in health['heaps']],
            heap_largest_free=[row['largest_free'] for row in health['heaps']],
            files=len(self.photos())))
        self.record['unknown_continued'] = status['unknown_continued']
        if health['problems']:
            self.record['problems'] += [f'{step}: {problem}' for problem in health['problems']]
            raise GuestFault('integrity check')

    def mode(self, name=None):
        name = name or self.args.mode
        wanted = RELEASE_MODES[name]
        self.lab.post('/api/key-dial', key='rel', action='hold')
        self.wait(0.8)
        for _ in range(12):
            if self.lab.status()['diag'].get('release_mode') == wanted:
                break
            self.lab.post('/api/key-dial', key='rel', action='dial', main_delta=1, keep_held=True)
            self.wait(1.5)
        self.lab.post('/api/key-dial', key='rel', action='release')
        self.wait(1.5)
        if self.lab.status()['diag'].get('release_mode') != wanted:
            raise RuntimeError(f'release mode {name} not reached; this MAIN may not have it')

    def switch_c30(self):
        self.mode('c30')

    def pause(self):
        self.jitter(5, 35)

    def leave_menu(self):
        for _ in range(5):
            self.lab.post('/api/half', down=True)
            self.wait(1)
            self.lab.post('/api/half', down=False)
            self.wait(1)
            if self.lab.status()['diag'].get('menu', {}).get('page_id') == LIVE_VIEW:
                return
        raise RuntimeError('live view not reached after the menus')

    def follow(self, path):
        def menu():
            return self.lab.status()['diag'].get('menu', {})

        def reached(page, row):
            return menu().get('page_id') == page and row in (None, menu().get('selected'))

        self.lab.post('/api/key', key='menu')
        self.wait(2.5)
        for key, (page, row) in path:
            for _ in range(60):
                before = menu()
                self.lab.post('/api/key', key=key)
                for _ in range(8):
                    self.wait(0.4)
                    if menu() != before:
                        break
                if reached(page, row):
                    break
            else:
                raise RuntimeError(f'menu page {page} row {row} not reached')
        self.leave_menu()

    def pre_release(self):
        self.follow(PRE_RELEASE_PATH)

    def raw_quality(self):
        self.follow(RAW_PATH)

    def photos(self):
        rows = json.loads(self.lab.request('/api/card/files')).get('files', [])
        return {row['path']: row['size'] for row in rows if '/DSC_' in row['path'] and row['size'] > 1_000_000}

    def photo(self):
        self.press(2, 1.5)
        previous = None
        for _ in range(60):
            self.wait(1)
            files = self.photos()
            if files and files == previous:
                break
            previous = files
        else:
            self.record['problems'].append('no photo on the card 60 s after the shutter')
            raise GuestFault('photo')
        path = next(iter(files))
        data = self.lab.request('/api/card/download?path=' + path)
        (self.lab.output / 'photo.NEF').write_bytes(data)
        self.record['photo'] = z8_compare_nefs.describe(self.lab.output / 'photo.NEF')['strips']

    def press(self, hold_half, hold_full):
        self.lab.post('/api/half', down=True)
        self.wait(hold_half)
        self.lab.post('/api/full', down=True)
        self.wait(hold_full)
        self.lab.post('/api/full', down=False)
        self.jitter(0.05, 0.4)
        self.lab.post('/api/half', down=False)
        self.jitter(0.3, 1.5)

    def burst(self):
        for _ in range(self.args.cycles):
            self.press(self.random.uniform(0.0, 2.0), self.random.uniform(0.1, 2.0))

    def long_burst(self):
        self.press(self.random.uniform(0.0, 1.0), self.args.long_seconds)
        self.press(self.random.uniform(0.0, 0.5), 1.0)

    def dwell(self):
        # Half presses keep the camera from going to standby, as a user framing a subject does.
        end = self.lab.status()['virtual_s'] + self.args.dwell_seconds
        while self.lab.status()['virtual_s'] < end:
            self.lab.post('/api/half', down=True)
            self.jitter(0.5, 3)
            self.lab.post('/api/half', down=False)
            self.jitter(2, 12)

    def menu_walk(self):
        """Open menus and change values at random. OK is never pressed, so formatting or resetting is not confirmed."""
        self.lab.post('/api/key', key='menu')
        self.wait(2)
        for _ in range(self.args.menu_keys):
            self.lab.post('/api/key', key=self.random.choices(('down', 'up', 'right', 'left'), (6, 2, 4, 2))[0])
            self.jitter(0.4, 0.9)
        self.leave_menu()

    def execute(self):
        try:
            self.boot()
            self.check('boot')
            steps = SCENARIOS[self.scenario]['steps']
            if self.args.pre_release:
                steps = ('pre_release', *steps)
            steps = ('raw_quality', *steps)
            for number, step in enumerate(steps):
                getattr(self, step)()
                self.check(f'{number + 1}-{step}')
            self.record['completed'] = True
        except GuestFault as fault:
            self.record['stop'] = str(fault)
            if str(fault) == 'crash':
                self.record['crash'] = self.crash()
                self.record['problems'].append('crash ' + self.record['crash'].get('signature', 'without a saved context'))
            elif not self.record['problems']:
                self.record['problems'].append(str(fault))
        except Exception as error:
            # Not a verdict on the firmware: the run could not be carried out.
            self.record['stop'] = f'{type(error).__name__}: {error}'
        return self.record

    def crash(self):
        """The firmware writes its own log to flash before it parks the CPU, which can take minutes here."""
        report = {}
        for _ in range(600):
            report = json.loads(self.lab.request('/api/status')).get('guest_crash') or report
            if 'signature' in report:
                break
            time.sleep(0.5)
        return report


def run_once(args, label, main, scenario, seed):
    output = args.output / f'{label}-{scenario}-{seed}'
    output.mkdir(parents=True)
    lab = Lab(args, main, scenario, output)
    try:
        record = Run(lab, args, scenario, seed).execute()
        try:
            (output / 'screen.png').write_bytes(lab.request('/api/screenshot.png'))
        except (OSError, urllib.error.URLError):
            pass
    finally:
        lab.close()
    for card in output.glob('lab/*.raw'):
        if not args.keep_cards:
            card.unlink()
    record['firmware'] = label
    (output / 'result.json').write_text(json.dumps(record, indent=1) + '\n', encoding='utf-8')
    print(f"{output.name}: {'; '.join(record['problems']) or record.get('stop') or 'clean'}", flush=True)
    return record


def compare_photos(output, records):
    """Compare each NEF with the one that the baseline wrote for the same seed."""
    rows = []
    for record in records:
        first, second = (output / f'{label}-photo-{record["seed"]}/photo.NEF' for label in ('baseline', 'main'))
        if record['scenario'] == 'photo' and record['firmware'] == 'main' and first.is_file() and second.is_file():
            report = z8_compare_nefs.compare(first, second)
            rows.append(dict(seed=record['seed'], **{key: report[key] for key in (
                'raw_identical', 'only_in_first', 'only_in_second', 'different')}))
            if not report['raw_identical']:
                record['problems'].append('photo: RAW data differs from the baseline photo')
    return rows


def summarize(records):
    """Group problems by text; ``only_in_main`` is what the baseline did not show."""
    table = {}
    for record in records:
        side = table.setdefault(record['firmware'], dict(runs=0, clean=0, faulty=0, not_carried_out=0, problems={}))
        side['runs'] += 1
        if record['problems']:
            side['faulty'] += 1
            for problem in set(problem.split(': ', 1)[-1] for problem in record['problems']):
                side['problems'][problem] = side['problems'].get(problem, 0) + 1
        elif record['completed']:
            side['clean'] += 1
        else:
            side['not_carried_out'] += 1
    main, baseline = table.get('main'), table.get('baseline')
    result = dict(firmware=table)
    if main and baseline:
        result['only_in_main'] = sorted(set(main['problems']) - set(baseline['problems']))
    if main and main['clean'] and not main['faulty']:
        # Rule of three: with n clean runs, a fault rate up to about 3/n is still possible (95 %).
        result['fault_rate_upper_bound'] = round(min(1.0, 1 - math.pow(0.05, 1 / main['clean'])), 3)
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('main', type=Path, help='Decrypted Z8 MAIN program, as for lab/z8_lab.py --main')
    parser.add_argument('--baseline', type=Path, help='Original or older MAIN that runs the same scenarios and seeds')
    parser.add_argument('--qemu', type=Path, default=ROOT / '.build/build/qemu-system-aarch64')
    parser.add_argument('--raw', type=Path, help='Full-size 14-bit sensor input; default: synthetic color bars')
    parser.add_argument('--output', type=Path, help='New directory')
    parser.add_argument('--preset', choices=sorted(PRESETS), default='quick')
    parser.add_argument('--scenario', action='append', choices=sorted(SCENARIOS), help='Repeatable; replaces those of the preset')
    parser.add_argument('--mode', choices=sorted(RELEASE_MODES), default='ch')
    parser.add_argument('--baseline-mode', choices=sorted(RELEASE_MODES), help='Default: the same as --mode')
    parser.add_argument('--pre-release', action='store_true', help='Set d3 pre-release burst to its third choice first')
    parser.add_argument('--runs', type=int, help='Runs per scenario and firmware; replaces that of the preset')
    parser.add_argument('--jobs', type=int, default=max(1, min(4, (os.cpu_count() or 2) - 1)),
                        help='Parallel emulators; each keeps one host core busy')
    parser.add_argument('--seed', type=int, default=1)
    parser.add_argument('--cycles', type=int, default=6)
    parser.add_argument('--long-seconds', type=float, default=15)
    parser.add_argument('--dwell-seconds', type=float, default=120)
    parser.add_argument('--menu-keys', type=int, default=40)
    parser.add_argument('--timeout', type=float, default=2400, help='Host seconds per run')
    parser.add_argument('--continue-unknown', type=int, default=5)
    parser.add_argument('--keep-cards', action='store_true')
    args = parser.parse_args()
    for path in (args.main, args.baseline, args.qemu, args.raw):
        if path is not None and not path.is_file():
            parser.error(f'File not found: {path}')
    scenarios, runs = PRESETS[args.preset]
    args.scenario, args.runs = args.scenario or scenarios, args.runs or runs
    args.output = (args.output or ROOT / '.local/soak' / f'{args.main.stem}-{time.strftime("%Y%m%d-%H%M%S")}').resolve()
    args.output.mkdir(parents=True, exist_ok=False)
    synthetic = None
    if args.raw is None:
        # With the small input of the normal lab and JPEG quality, stock C3.11 never finishes a file and
        # later crashes at 0x4127a9e8 while it copies from an invalid address. Full-size RAW does not.
        args.raw = synthetic = args.output / 'input.raw'
        synthetic.write_bytes(make_cmos.generate(FULL_SIZE[0], FULL_SIZE[1], bits=FULL_SIZE[2]))
    firmwares = [('main', args.main.resolve(), args.mode)]
    if args.baseline:
        firmwares.append(('baseline', args.baseline.resolve(), args.baseline_mode or args.mode))

    jobs = [(argparse.Namespace(**{**vars(args), 'mode': mode}), label, path, scenario, seed)
            for seed in range(args.seed, args.seed + args.runs)
            for scenario in args.scenario for label, path, mode in firmwares]
    with ThreadPoolExecutor(args.jobs) as pool:
        records = list(pool.map(lambda job: run_once(*job), jobs))
    photos = compare_photos(args.output, records)
    report = dict(tool='z8_soak', runs=args.runs, seed=args.seed,
                  main_sha256={label: hashlib.sha256(path.read_bytes()).hexdigest() for label, path, _ in firmwares},
                  modes={label: mode for label, _, mode in firmwares}, photos=photos, **summarize(records))
    if synthetic:
        synthetic.unlink()
    (args.output / 'report.json').write_text(json.dumps(report, indent=1) + '\n', encoding='utf-8')
    print(json.dumps(report, indent=1))
    print(f'Logs: {args.output}')
    return 1 if any(record['problems'] for record in records if record['firmware'] == 'main') else 0


if __name__ == '__main__':
    raise SystemExit(main())
