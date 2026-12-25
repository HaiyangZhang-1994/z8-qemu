# Optional repeat and stress test

`tools/z8_soak.py` starts the Z8 lab many times with one MAIN, uses the virtual
camera the way a person would, and keeps a log of every run that crashes, stops
or damages its own memory.

**It is an add-on.** You start it by hand. `lab/start_lab.sh`, the other tools,
`tests/run.sh` and CI never call it, and without it the lab behaves and performs
as before. A full run can take hours.

**A clean report does not show that a firmware is safe on a camera.** See
[Limits](#limits).

## One command

Set up the lab as described in [lab/README.md](../lab/README.md), then:

```bash
# Quick: each everyday scenario once
python3 tools/z8_soak.py /path/to/patched-main.bin --baseline /path/to/original-main.bin

# Full: every scenario five times
python3 tools/z8_soak.py /path/to/patched-main.bin --baseline /path/to/original-main.bin --preset full
```

The input is a decrypted Z8 C 3.11 MAIN, as for `z8_lab.py --main`, not an
update package. You must supply your own firmware.

`--baseline` is optional and recommended. It runs an original MAIN through the
same scenarios and seeds. A fault that both show points to the emulator or to the
stock firmware, not to the patch.

Each run takes several minutes of host time and keeps one core busy. `--jobs`
sets how many run in parallel.

## Scenarios

Every run first sets lossless RAW and uses synthetic full-size sensor data
(8256 x 5504, 14 bit), so that the firmware writes real files to the virtual
card. The small input of the normal lab does not do that with JPEG quality, and
stock C 3.11 then crashes later at `0x4127a9e8`; that is a gap in the test
input, not a camera fault.

| Name | In quick | What it does |
| :-- | :-- | :-- |
| `photo` | yes | Takes one picture and reads the NEF from the virtual card. With a baseline, the RAW data must be identical and changed tags are listed |
| `burst` | yes | Half-press, full press and release with random timing |
| `mode-switch` | yes | Long burst, pause, long burst, change to C30 while files may still be written, burst |
| `used` | yes | Card with leftover files and a random walk through the menus before the burst |
| `long-burst` | no | Holds the shutter for `--long-seconds` |
| `slow-card` | no | Long burst with card writes limited to 20 MB/s |
| `dwell` | no | Leaves live view alone for `--dwell-seconds`, before and after a burst |

`--scenario`, `--runs` and `--cycles` replace the preset. `--mode` selects the
release mode, and `--pre-release` first enables pre-release capture in custom
setting d3. The same `--seed` repeats the same sequence of actions, but not the same
guest timing.

## Results

`.local/soak/<name>-<time>/` holds `report.json` and one directory per run with
`result.json`, `lab.log` and `screen.png`. The exit code is 1 if a fault was
found.

A run fails if:

- the firmware enters its own fatal exception handler (`ESR`, `FAR`, `PC`, task
  and registers are recorded). This is not visible in the QEMU log, so the
  earlier `PANIC` counter alone missed it;
- the guest or the picture on the LCD stops;
- a task stack or a heap is damaged, or a stack is more than 85 % used (warning);
- the number of settings in RAM differs from the table in ROM;
- QEMU meets an unknown register, unless `--continue-unknown` allows it;
- a photo is missing or its RAW data differs from the baseline.

Each step in `result.json` also lists the number of photos on the card (`files`).

The addresses are in `profiles/z8-c311-health.json` and are valid for C 3.11 only.
The same check is available for a running lab at `/api/health`.

If no run fails, `fault_rate_upper_bound` gives the highest fault rate that is
still compatible (95 %) with that number of runs. After five clean runs, a fault
that occurs in 45 % of runs may still have been missed.

## Limits

- Only MAIN is loaded. The boot ROM, the update process and the other modules of
  an update package are not tested.
- CPU caches, bus contention, real card and sensor timing, temperature, battery
  and lens communication are absent or simplified.
- Sensor calibration values are synthetic.
- Autofocus and subject recognition do not get real data.
- An emulator fault can also be a gap in the emulator. Compare it with the
  baseline before you blame the patch.
