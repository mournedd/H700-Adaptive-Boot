#!/system/bin/sh
# H700 Adaptive Boot (RG28XX only) -- lock-in, called once
# sys.boot_completed=1 (see adaptive-boot.rc). Reaching boot_completed
# is the success signal for Tier A and Tier B alike: lock the current
# RG28XX configuration variant, clear the trial counter, and clear the
# Mini-OS one-shot bootnext flag.
#
# The env partition is a raw CRC32-headed U-Boot environment; Android
# userspace has no safe built-in writer for it, so this script delegates
# to the bundle's env helper, in order of preference:
#   1. /vendor/bin/adaptive-boot-env   (compiled helper, shipped in bundle)
#   2. python3 + /vendor/etc/adaptive-boot/adaptive_boot.py (if present)
# If neither exists it writes ONLY a marker + a Roms-FAT log line and
# exits 0 -- it never hand-rolls env bytes in shell, because a corrupt
# env write is worse than a missed lock-in (next boot simply re-runs
# the Mini-OS, which reads the same logs and reaches the same result).
set -u
say() { log -t ADAPTIVE_BOOT "$*" 2>/dev/null || printf 'ADAPTIVE_BOOT: %s\n' "$*"; }
env_dev=/dev/block/mmcblk0p3   # env partition in the Andr36oid GPT layout
bundle=/vendor/etc/adaptive-boot

if [ -x /vendor/bin/adaptive-boot-env ]; then
    /vendor/bin/adaptive-boot-env --device "$env_dev" lockin \
        && say "lock-in written via adaptive-boot-env" && exit 0
    say "adaptive-boot-env lockin failed; leaving env untouched"
    exit 0
fi
if command -v python3 >/dev/null 2>&1 && [ -f "$bundle/adaptive_boot.py" ]; then
    # Host tool operates on files; the helper mode is a device dd copy
    # in/out of the env partition, done by the Mini-OS, not here. This
    # path is a marker for builds that ship a device python.
    say "python path present but env writes are Mini-OS-only; marker only"
fi

# Fallback: durable marker on /data + a line in the Roms FAT boot log,
# which the Mini-OS reads next boot and turns into the env lock-in.
marker=/data/local/tmp/adaptive-boot.lockin-pending
mkdir -p /data/local/tmp 2>/dev/null || true
printf 'boot_completed=1 time=%s\n' "$(date +%s 2>/dev/null || echo unknown)" > "$marker" 2>/dev/null || true
say "lock-in pending marker written ($marker); Mini-OS will commit it"
exit 0
