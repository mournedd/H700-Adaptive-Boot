# Mini-OS (Tier 0) — packing, housings, decision log

The Mini-OS is a minimal headless Linux stage (busybox-style initramfs)
that runs **before Android on every boot while adaptation is
unresolved**, reads the previous boot's logs, decides, edits the card,
and hands over to Android. Once a configuration is locked it
fast-exits: one mount, one env read, one exec.

## Housings (DESIGN.md §Tier 0)

**Primary — ramdisk first-stage (no GPT change).** The Android boot
image's ramdisk `/init` is renamed to `/init.android`; `minios/init`
is installed as `/init` and `minios/decide.sh` as `/minios/decide.sh`
in the ramdisk. First-stage init runs before Android init proper, with
the kernel and DTB the boot image already carries — which is why its
kernel+DTB must be a common-denominator headless configuration for the
safety class (no panel dependency; see DESIGN.md hard limits).

**Alternative — standalone mini boot image.** A separate small boot
image that U-Boot loads first; it does the same work, sets the
one-shot env flag `adaptive_boot.bootnext=android`, and reboots. The
normal boot path checks the flag, boots Android once, and Android
lock-in clears it. This housing costs a boot-slot arrangement the
current GPT does not have, so it is documented, not primary.

## What it reads

- Roms FAT partition (`mmcblk0p1`): the newest `*BOOT-REPORT*.txt` and
  `*LOGCAT*.txt` written by the Andr36oid native logger, plus its own
  decision log (below).
- Env partition (`mmcblk0p3`): trial state (`adaptive_boot.*` keys,
  format in `tools/adaptive_boot.py`).

## Write set (complete — nothing else, nothing off-card)

1. Env partition: trial state transitions, lock-in, `bootnext` flag.
2. Sunxi-package region **and** Android boot partition: the selected
   variant's DTB pair from the bundle — both, or neither.
3. DTB field edits via an fdt tool, only for fields a variant/profile
   declares editable, only stepping through declared values.
4. Vendor selections named by a variant (dispconfig, keylayout set).
5. Log files on Roms: the decision log, its own Mini-OS log.

Env and DTB writes are performed by the `adaptive-boot-env` helper
(or a device python running the shipped tools), **never** by shell
byte-twiddling. Without a helper present, the Mini-OS logs its
decision and boots Android unadapted.

## Decision log format

`ADAPTIVE-BOOT-DECISIONS.jsonl` on the Roms FAT partition: one JSON
object per line, append-only, one record per Mini-OS run:

```json
{"ts":"<epoch-or-0>","verdict":"locked-success|advance-candidate|retry-with-edit|fallback-safe|inconclusive-need-more-evidence","reason":"<human-readable, incl. signature counts>","report":"<source filename>","logcat":"<source filename>","edit_field":"<name or empty>","edit_value":"<value or empty>","next_variant":"<variant id or empty>"}
```

Every configuration change the system ever makes has a line here with
the evidence filenames that caused it — that is what makes every edit
auditable and reversible (re-apply the previous variant named in the
log, using the bundle).

## Packing checklist (builder side; see INTEGRATION.md)

- [ ] Rename ramdisk `/init` → `/init.android`; install `minios/init`
      as `/init` (0755), `minios/decide.sh` as `/minios/decide.sh`.
- [ ] Confirm the boot image's kernel+DTB boots headless with the
      common-denominator config (no panel required for init to run).
- [ ] Ship the profile bundle at `/vendor/etc/adaptive-boot/`
      (see `android/BUNDLE.md`) and the env helper at
      `/vendor/bin/adaptive-boot-env`.
- [ ] Rebuild the boot image with the project's existing boot-v2
      tooling so the boot ID / hashes are regenerated, and verify
      both DTB locations after the rebuild (INTEGRATION.md).
