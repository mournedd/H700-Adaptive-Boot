# Design — H700 Adaptive Boot for AnberDroid

**Scope: the Anbernic RG28XX only.** This system adapts *one* board's
configuration until it boots cleanly. The RG34XX SP appears in this
project only as the historical Android donor of AnberDroid; it is not
a target, not a candidate, and receives no writes. The architecture
could generalise later; nothing shipped here promises that.

## Verdict on the Gemini rundown, for this boot chain

The generic recipe — *"bundle many .dtb files, let the bootloader
cycle through them on bootcount until one boots"* — does **not**
transfer to the Allwinner chain AnberDroid actually uses. Verified
against `PORTING_NOTES.md`, `README.md` and `scripts/rg28xx_image.py`
in the RG28XX-AnberDroid repo:

| Gemini element | Reality on this chain |
|---|---|
| FIT image with many DTBs, U-Boot picks by board ID | There is no FIT image and no mainline U-Boot flow. Boot is **boot0** (fixed offset 262144, 65536 bytes) + **sunxi-package** (offset 16793600, 1310720 bytes). The DTB lives inside the sunxi-package. |
| `/dtbs` folder + `uboot.env` on a FAT partition | No such folder or file exists. There is a raw **env partition** (offset 205520896, 16777216 bytes) holding a CRC32-headed U-Boot environment — usable for state, but it is a partition, not a file on FAT. |
| `CONFIG_BOOTCOUNT_LIMIT` cycling DTBs in the bootloader | No evidence of bootcount support in this U-Boot, and the bootloader never gets a chance to "cycle DTBs": the DTB is baked into the sunxi-package it is itself part of. |
| One DTB per board | The DTB exists in **two** places — inside the sunxi-package **and** inside the Android boot v2 image (boot partition, offset 222298112, 64 MiB). Changing only one is a known bug class in this project. Any adaptation must rewrite both, together. |
| "The kernel can't invent a DTB for unknown hardware" | Correct, and kept: this system only ever selects among pre-built, evidence-backed configurations. |

What *does* transfer: pre-compiled candidates, persistent on-card
trial state, a success signal that locks the winner in, and a finite
stop condition. The design below keeps those and rebuilds the rest
around the real chain.

### The electrical-safety caveat, applied concretely

Blind-trialling a wrong board profile can drive GPIOs/regulators
wrongly. With one target board the risk narrows but does not vanish,
so eligibility is gated by field, not by optimism:

- A **candidate** is an RG28XX *configuration variant*: a full set of
  display/timing DTB fields (plus any declared editable fields and
  vendor selections) for the RG28XX profile — never another board's
  boot chain.
- **Never editable by the trial system:** PMIC identity, regulator
  voltages, and the charge contract (4100 mV / 1500 mA / 3000 mAh).
  These are listed in the profile's `never_editable` and enforced in
  `tools/adaptive_boot.py::trial_candidates` and in the tests.
- Only variants whose fields and values come from real evidence
  (stock DTBs, shipped builds, hardware-observed boots) are
  trial-eligible. The shipped variants are listed under Tier B.

## The adapted design: Tier 0 + Tier A + Tier B

### Tier 0 — the Mini-OS (hosts Tier A and Tier B)

A minimal headless Linux stage (busybox-style initramfs,
`minios/`) that runs **before Android on each boot while adaptation
is unresolved**, and fast-exits once a configuration is locked. It
reads the previous boot's evidence and edits the card accordingly —
it is the only component that writes adaptation state, which keeps
every change in one auditable place (its decision log, below).

Two housings:

1. **Ramdisk first-stage (primary; needs no GPT change).** The boot
   ramdisk's `/init` is renamed `/init.android`; the Mini-OS init
   runs first, does its work, then execs Android init. See
   `minios/README.md`.
2. **Standalone mini boot image (alternative).** U-Boot loads a mini
   image first; it works, sets the one-shot env flag
   `adaptive_boot.bootnext=android`, and reboots into Android;
   Android lock-in clears the flag. Documented, not primary: the
   current GPT has no spare boot slot.

It runs **blind** — no panel, no display dependency — because
diagnosing a broken display configuration is its main job. Output
goes to log files on the Roms FAT partition, never the screen.

**What it reads:** the newest boot report + logcat on Roms (the
Andr36oid native logger already writes both there) and the
env-partition trial state. Signature extraction (reference
implementation: `tools/log_decider.py`): BOOT_COMPLETED presence
(`PRE_BOOT_COMPLETED` does not count), kernel-panic / watchdog lines,
recurring vsync failures (duplicate VSYNC events, failed onVsync
sends, vsync-while-disconnected), whether EventHub loaded the
canonical keylayout (`soc_03000000_gpio_keys.kl`) vs the Generic
fallback, healthd battery lines, display/DE error lines,
`STARTUP_LAYOUT_VALID`.

**What it edits (complete write set, all on-card):**

- env-partition trial state (advance, counters, lock-in, bootnext);
- variant selection for **both** DTB locations (sunxi-package +
  Android boot image) from the profile bundle — both or neither;
- targeted DTB field edits via an fdt tool, only for fields a profile
  declares editable, stepping only through declared values
  (e.g. `lcd_hv_clk_phase`);
- vendor selections (dispconfig, keylayout set) when no DTB change
  is needed.

Every decision is appended to `ADAPTIVE-BOOT-DECISIONS.jsonl` on
Roms with the evidence filenames — auditable and reversible.

**Hard limits of Tier 0 (stated plainly):**

- It still runs **after** boot0 and the sunxi-package. A boot0 that
  cannot initialise the board's DRAM never reaches it. Nothing
  on-card can fix that class; it is excluded, not solved.
- Its own kernel+DTB is part of the Android boot image, so that image
  must carry a **common-denominator headless configuration** for the
  safety class: it must reach init and mount Roms/env with no panel
  working. If a variant's DTB breaks *that*, the Mini-OS cannot run
  under it — which is why variants may only differ in the declared
  field sets, and why the safe fallback variant is the true-stock
  timing contract.

### Tier A — deterministic confirmation + first apply (no bootloop)

Hosted by the Mini-OS on the first adaptive boot:

1. Probe hardware fingerprints readable even with a wrong panel
   configuration: SoC, PMIC chip ID, RAM size, SDIO Wi-Fi presence,
   stick/ADC presence, GPIO key map, framebuffer size
   (`android/adaptive-boot-probe.sh`).
2. Match them (`tools/adaptive_boot.py::match_probe`). The matcher's
   job is to **confirm the board is an RG28XX**. Anything else —
   including RG34XX SP fingerprints — is a no-match and gets **no
   writes**.
3. On confirmation, if the baked configuration is not the profile's
   safe variant, apply it from the bundle (both DTB locations),
   reboot once, done. No trial loop is involved in the happy path.

### Tier B — bounded trial over RG28XX configuration variants

Only when Tier A confirms an RG28XX but the applied configuration
does not reach `sys.boot_completed`. Candidates are the profile's
trial-eligible **variants** — principally the display/timing sets
this project has real evidence for:

| Variant | Fields | Evidence |
|---|---|---|
| `rg28xx-stock-timing` | lcd_ht 606, lcd_hbp 66, lcd_frm 1, lcd_hv_clk_phase 0 | True stock BaseOS DTBs. **Designated safe fallback** (not trialled). |
| `rg28xx-knulli-timing` | lcd_ht 586, lcd_hbp 56, lcd_frm 0, lcd_hv_clk_phase 0 | Knulli U-Boot DTS values; the set shipped alpha.7–alpha.13, booted to launcher on hardware (run #36), picture wavy/blurry. |
| `rg28xx-stock-timing-clkphase-alt` | stock set with lcd_hv_clk_phase at its alternative value | The single named next variable from the alpha.13/14 rounds. |

Rules (implemented in `tools/adaptive_boot.py`, mirrored by the
Mini-OS):

- Trial state lives in the **env partition** (`adaptive_boot.*` keys).
- The Mini-OS's log decision drives each step: `locked-success`,
  `advance-candidate`, `retry-with-edit <field=value>` (a declared
  single-variable flip, tried before advancing),
  `fallback-safe`, or `inconclusive-need-more-evidence` (no writes).
- A boot reaching `sys.boot_completed` locks the variant in and
  clears the counter (`android/adaptive-boot-lockin.sh`).
- After `bootlimit` failures per variant, advance. After all
  variants are exhausted, apply the safe fallback variant and
  **stop**. Finite by construction: at most
  `bootlimit × variants + declared edits` adaptation boots, and a
  bounded number of env writes. There is no infinite loop.
- Failures that never reach the Mini-OS at all (kernel dead before
  init) produce no new logs; the Mini-OS detects "same evidence as
  last run" and counts that as a failed attempt rather than
  re-deciding from stale logs forever — bounded by the same limit,
  then fallback and stop. (Stale-evidence handling is a design rule
  for the device helper; the host decider treats empty evidence as
  inconclusive and writes nothing.)

## What this design does not do

- It does not support any board other than the RG28XX.
- It does not invent DTBs, timings, or values; every variant field
  traces to a cited stock/shipped source in the profile.
- It does not rescue a DRAM-incompatible boot0 (see hard limits).
- It does not change the GPT, the partition layout, or any
  off-card system.
