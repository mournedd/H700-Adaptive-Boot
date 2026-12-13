#!/bin/sh
# Mini-OS shell decider -- a deliberate miniature of tools/log_decider.py.
# It implements the same signature rules with grep only, so it can run
# in a busybox initramfs with no python. The python implementation is
# the reference: where the two could disagree, the python verdict on
# the same logs wins, and the decision log records which ran.
# Sets: VERDICT, EDIT_FIELD, EDIT_VALUE, NEXT_VARIANT, REASON.

# Trial parameters (must match the env state the builder seeded):
AB_BOOTLIMIT=3
AB_VSYNC_EDIT_FIELD=lcd_hv_clk_phase
AB_VSYNC_EDIT_VALUES="0 1"

decide() {
    report="$1"; logcat="$2"
    EDIT_FIELD=""; EDIT_VALUE=""; NEXT_VARIANT=""
    if [ ! -s "$report" ] && [ ! -s "$logcat" ]; then
        VERDICT=inconclusive-need-more-evidence
        REASON="no previous-boot logs found on Roms"
        return 0
    fi
    # BOOT_COMPLETED, but not PRE_BOOT_COMPLETED:
    if grep -q 'Posting BOOT_COMPLETED' "$logcat" 2>/dev/null \
       || grep -q 'action\.BOOT_COMPLETED\]' "$logcat" 2>/dev/null; then
        VERDICT=locked-success
        REASON="BOOT_COMPLETED present in previous logcat"
        return 0
    fi
    # Vsync-timestamp failure signature (run-#38 class): recurring
    # duplicate / undeliverable vsync events. Counts, not single lines.
    dup=$(grep -c 'Ignoring duplicate VSYNC event' "$logcat" 2>/dev/null || echo 0)
    fail=$(grep -c 'failed to send onVsync' "$logcat" 2>/dev/null || echo 0)
    if [ "$dup" -ge 5 ] || [ "$fail" -ge 5 ]; then
        # One declared single-variable edit gets tried before advancing:
        # lcd_hv_clk_phase stepping is tracked in the decision log by
        # the caller; if the log already shows both values tried, the
        # caller/helper advances instead. Shell side: request the edit.
        VERDICT=retry-with-edit
        EDIT_FIELD=$AB_VSYNC_EDIT_FIELD
        EDIT_VALUE=1
        REASON="vsync failure signature: duplicate=$dup send_failure=$fail"
        return 0
    fi
    if grep -q 'Kernel panic' "$report" "$logcat" 2>/dev/null; then
        VERDICT=advance-candidate
        REASON="kernel panic in previous boot, no BOOT_COMPLETED"
        return 0
    fi
    # Evidence exists, boot did not complete, no known signature:
    # early death / truncated log. Advance-or-fallback is resolved by
    # the env state machine in the helper; shell verdict is advance,
    # and the helper downgrades to fallback-safe when exhausted.
    VERDICT=advance-candidate
    REASON="previous boot produced logs but never reached BOOT_COMPLETED"
    return 0
}
