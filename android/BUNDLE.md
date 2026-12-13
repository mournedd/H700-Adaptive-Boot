# Where the profile bundle lives on the image

The profile bundle is a directory of plain files, read by the Mini-OS
(Tier 0) and by the Android-side scripts. It is **not** a partition and
needs no GPT change.

```
/vendor/etc/adaptive-boot/            (inside appfs, the /vendor partition)
    bundle-manifest.json              builder-emitted; see INTEGRATION.md
    profiles/rg28xx.json              the one target profile (copy of profiles/)
    variants/<variant-id>/
        sunxi-package.bin             that variant's full sunxi-package
        boot-dtb.bin                  that variant's Android boot-image DTB
        dispconfig.json               (optional) vendor dispconfig selection
        keylayout/                    (optional) vendor keylayout selection
    tools/adaptive_boot.py            host tool copy (env/state logic)
    tools/log_decider.py              Mini-OS brain, reference implementation
```

Rules:

- The two DTB-carrying artefacts per variant (`sunxi-package.bin` and
  `boot-dtb.bin`) are a matched pair from the same build. The Mini-OS
  applies both or neither — applying only one is the known two-DTB bug
  class in this project.
- `bundle-manifest.json` records each variant's SHA-256 for both
  artefacts, the fields the variant sets, and which variant is the
  designated safe fallback (`rg28xx-stock-timing`).
- The bundle is read-only at runtime. The Mini-OS's only writes are:
  the env partition (trial state), the sunxi-package region, the boot
  partition, vendor selections named by a variant, and log files on
  the Roms FAT partition. Nothing off-card is ever written.
- Size: each variant's pair is ~1.3 MB (sunxi-package) + one DTB; three
  shipped variants fit comfortably in the existing /vendor partition.
  No partition is resized.
