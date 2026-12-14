# H700 Adaptive Boot for AnberDroid

> **CLOSED — hardware-tested 14 Dec 2026, abandoned by owner decision.**
> Run #43 of RG28XX-AnberDroid (Actions 49125162128, compact 2048,
> adaptive on, env locked/disarmed) was flashed and tested on real
> RG28XX hardware. The device showed the RG28XX boot logo and hung
> there. It never reached Android. The Mini-OS never handed off to
> `/init.android`. No debugging, no arming, no Stage 2. In
> RG28XX-AnberDroid the `adaptive_boot` flag stays OFF permanently.
> Every build is a plain build. This repo stays as a record only.

A separate, experimental companion project for the RG28XX-AnberDroid
port (Android 11 for the Anbernic RG28XX, Allwinner H700). It makes a
flashable image **converge on the working RG28XX configuration by
itself**: a small pre-Android Mini-OS reads the previous boot's logs,
decides what to change, edits the card, and reboots — until the
configuration that reaches Android cleanly is locked in.

**Scope: RG28XX only.** The RG34XX SP is the historical Android donor
for AnberDroid and is mentioned only as that. It is not a target of
this system and receives no writes. Nothing here is merged into the
AnberDroid repo, and nothing here has been tested on hardware — see
"Status" below.

## Why not the generic "universal image" recipe?

The usual recipe (FIT image, `/dtbs` folder, `uboot.env`,
bootcount-driven DTB cycling in U-Boot) does not exist on this boot
chain: AnberDroid boots via Allwinner **boot0 + sunxi-package**, the
DTB lives in **two** places (sunxi-package *and* the Android boot
image), and trial state can only live in the raw **env partition**.
`DESIGN.md` has the full verdict, element by element.

## How it works (three tiers, one writer)

- **Tier 0 — Mini-OS** (`minios/`): a headless busybox-style stage
  inside the Android boot ramdisk (no GPT change) that runs before
  Android while adaptation is unresolved. It reads the previous
  boot's report + logcat from the Roms FAT partition and the trial
  state from the env partition, decides (`tools/log_decider.py` is
  the reference brain), applies the decision, logs it to
  `ADAPTIVE-BOOT-DECISIONS.jsonl`, and hands over to Android. It
  runs blind — no display — because fixing the display configuration
  is its job.
- **Tier A — confirmation** (`android/adaptive-boot-probe.sh`,
  `tools/adaptive_boot.py` matcher): probe hardware fingerprints and
  **confirm the board is an RG28XX** before any write. Anything else
  is a no-match: no writes, no lock-in.
- **Tier B — bounded variant trial**: if the confirmed RG28XX does
  not boot cleanly, trial its **configuration variants** (the
  evidence-backed display/timing field sets in
  `profiles/rg28xx.json`) — at most `bootlimit` failures each, then
  advance; a declared single-variable edit (e.g. `lcd_hv_clk_phase`)
  may be retried first; on exhaustion, fall back to the true-stock
  timing variant and **stop**. A boot that reaches
  `sys.boot_completed` locks the variant in.

Hard limit, stated once and plainly: a boot0 that cannot initialise
the board's DRAM runs before any of this and cannot be rescued by
any on-card state machine. That class is excluded by the safety gate
(never-editable PMIC/charge/regulator fields, evidence-only variant
values), not solved.

## Layout

```
DESIGN.md            verdict on the generic recipe + the adapted design
INTEGRATION.md       how (and when not) to hook this into AnberDroid
profiles/
  rg28xx.json        the one target profile: fingerprints, hashes,
                     safety class, config variants, editable fields
  example-h700-board.json   blank template, unpopulated, detection-only
tools/
  adaptive_boot.py   env-partition r/w, trial state machine, matcher,
                     image inspector (CLI, --help)
  log_decider.py     boot report + logcat -> decision JSON
minios/              Tier 0: init, shell decider, packing README
android/             probe + lock-in scripts, init .rc, bundle layout
tests/               unittest suite + real-log fixtures (excerpts)
```

## Quick start (host side)

```bash
python3 tools/adaptive_boot.py --help
python3 tools/adaptive_boot.py inspect <AnberDroid.img>
python3 tools/adaptive_boot.py match probe.json
python3 tools/adaptive_boot.py candidates
python3 tools/log_decider.py REPORT.txt LOGCAT.txt \
    --profile profiles/rg28xx.json
python3 -m unittest discover -s tests -v
```

## Status

Host-side code is complete and unit-tested (env CRC round-trip,
state machine, matcher, safety gate, log decider on real log
excerpts). **No on-device behaviour is proven**: the Mini-OS has not
run on an RG28XX, the env helper (`adaptive-boot-env`) is an
interface this project defines for the AnberDroid build to provide,
and the hardware protocol in `INTEGRATION.md` — spare card, charged
battery, supervised, RG28XX first and only — has not been executed.
Do not merge into AnberDroid main until the self-detect + lock-in
cycle is proven on hardware.
