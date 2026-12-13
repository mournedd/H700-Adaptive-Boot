#!/usr/bin/env python3
"""Mini-OS log decider -- host-side reference implementation (stdlib only).

This is the "brain" the on-device Mini-OS (minios/) runs in miniature:
it reads the previous boot's evidence -- a boot report and a logcat
snapshot, as written to the Roms FAT partition by the Andr36oid native
logger -- extracts failure/success signatures, and emits ONE decision:

  locked-success                  boot reached BOOT_COMPLETED
  advance-candidate               boot failed; try the next candidate
  retry-with-edit                 boot failed with a signature a profile
                                  declares an editable DTB field for;
                                  retry same profile with <field=value>
  fallback-safe                   candidates/attempts exhausted; stop on
                                  the designated safe profile
  inconclusive-need-more-evidence no usable evidence at all (empty or
                                  missing logs) -- never guess from that

Decisions are driven by DEFAULT_RULES plus, optionally, a profile's
"decision_rules" / "editable_fields" (see profiles/rg28xx.json). The
trial `state` (same dict shape as tools/adaptive_boot.py) decides
advance vs fallback: advancing is only offered while the state machine
still has somewhere to advance to.

Nothing here writes anything. Applying a decision is the Mini-OS's job,
on device, and every application is recorded in its decision log.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

# ----------------------------------------------------------------------
# Signature extraction
# ----------------------------------------------------------------------

BOOT_COMPLETED_RE = re.compile(r"(?<!PRE_)BOOT_COMPLETED")
HEALTHD_RE = re.compile(
    r"healthd: battery l=(?P<l>\d+) v=(?P<v>\d+) t=(?P<t>[\d.]+) "
    r"h=(?P<h>\d+) st=(?P<st>\d+) fc=(?P<fc>\d+)(?: chg=(?P<chg>\S*))?"
)
CANONICAL_KEYLAYOUT = "soc_03000000_gpio_keys.kl"

SIGNATURE_PATTERNS = {
    # name -> (regex, recurring threshold)
    "kernel_panic": (r"Kernel panic|kernel panic", 1),
    "watchdog": (r"watchdog.*(?:bite|reset|timeout)|Watchdog.*timeout", 1),
    "vsync_duplicate": (r"Ignoring duplicate VSYNC event", 5),
    "vsync_send_failure": (r"failed to send onVsync", 5),
    "vsync_disconnected": (r"VSYNC request while display is disconnected", 5),
    "display_error": (r"sunxi.*(?:disp|de).*(?:error|fail)|DE.*ERR|disp.*timeout", 3),
}


def extract_signatures(report_text: str, logcat_text: str) -> dict:
    combined = (report_text or "") + "\n" + (logcat_text or "")
    sig = {}
    sig["boot_completed"] = bool(BOOT_COMPLETED_RE.search(logcat_text or ""))
    sig["boot_completed_count"] = len(BOOT_COMPLETED_RE.findall(logcat_text or ""))
    # PRE_BOOT_COMPLETED alone must never count as success.
    sig["pre_boot_completed_only"] = (
        "PRE_BOOT_COMPLETED" in (logcat_text or "") and not sig["boot_completed"]
    )
    for name, (pattern, threshold) in SIGNATURE_PATTERNS.items():
        count = len(re.findall(pattern, combined, flags=re.IGNORECASE))
        sig[name + "_count"] = count
        sig[name + "_recurring"] = count >= threshold
    # The composite vsync-timestamp failure signature: the run-#38 class,
    # where duplicate / undeliverable vsync events recur through the boot.
    sig["vsync_timestamp_failure"] = bool(
        sig["vsync_duplicate_recurring"] or sig["vsync_send_failure_recurring"]
    )
    sig["vsync_failure_total"] = (
        sig["vsync_duplicate_count"] + sig["vsync_send_failure_count"]
        + sig["vsync_disconnected_count"]
    )
    sig["keylayout_canonical_loaded"] = CANONICAL_KEYLAYOUT in combined
    sig["keylayout_generic_fallback"] = bool(
        re.search(r"gpio_keys.*keyLayout='/system/usr/keylayout/Generic\.kl'",
                  combined)
    )
    sig["keylayout_device_seen"] = "gpio_keys" in combined
    battery = [m.groupdict() for m in HEALTHD_RE.finditer(combined)]
    for entry in battery:
        for key in ("l", "v", "h", "st", "fc"):
            entry[key] = int(entry[key])
        entry["t"] = float(entry["t"])
    sig["healthd_battery"] = battery
    sig["healthd_last_level"] = battery[-1]["l"] if battery else None
    sig["startup_layout_valid"] = "STARTUP_LAYOUT_VALID=1" in combined
    sig["evidence_lines"] = len([l for l in combined.splitlines() if l.strip()])
    sig["active_signatures"] = sorted(
        name for name in (
            ["kernel_panic"] if sig["kernel_panic_count"] else []
        ) + (["watchdog"] if sig["watchdog_count"] else [])
        + (["vsync_timestamp_failure"] if sig["vsync_timestamp_failure"] else [])
        + (["display_error"] if sig["display_error_recurring"] else [])
        + (["keylayout_generic_fallback"] if sig["keylayout_generic_fallback"] else [])
    )
    return sig


# ----------------------------------------------------------------------
# Rules table
# ----------------------------------------------------------------------
# Evaluated in order; first matching rule wins. A rule matches when its
# signature is active. `edit` rules only fire if the profile declares a
# matching editable field whose values are not all tried yet.

DEFAULT_RULES = [
    {"signature": "kernel_panic", "action": "advance"},
    {"signature": "watchdog", "action": "advance"},
    {"signature": "vsync_timestamp_failure", "action": "advance"},
    {"signature": "display_error", "action": "advance"},
]


def _next_edit(profile, state, signatures):
    """Return {'field':..., 'value':...} for an untried declared edit."""
    if not profile:
        return None
    tried = (state or {}).get("edits_tried", {})
    for field in profile.get("editable_fields", []):
        if field.get("signature") not in signatures["active_signatures"]:
            continue
        done = tried.get(field["name"], [])
        for value in field.get("values", []):
            if value not in done:
                return {"field": field["name"], "value": value,
                        "dtb_node": field.get("dtb_node"),
                        "dtb_property": field.get("dtb_property")}
    return None


def _advance_or_fallback(state, reasons):
    """Advance while the state machine has room; otherwise fall back."""
    if state is None:
        return "advance-candidate", reasons + [
            "no trial state supplied; advancing is the caller's state "
            "machine's decision to confirm"]
    if state.get("status") in ("fallback", "stopped", "locked"):
        return "fallback-safe", reasons + [
            f"trial state already {state.get('status')}"]
    candidates = state.get("candidates", [])
    attempts = state.get("attempts", 0)
    bootlimit = state.get("bootlimit", 3)
    is_last = len(candidates) <= 1
    if is_last and attempts + 1 >= bootlimit:
        return "fallback-safe", reasons + [
            "last candidate and this failure reaches the bootlimit; "
            "fall back to the safe profile and stop"]
    return "advance-candidate", reasons + [
        "failure recorded; state machine still has candidates/attempts"]


def decide(report_text: str, logcat_text: str, state=None, profile=None) -> dict:
    signatures = extract_signatures(report_text, logcat_text)
    decision = {"signatures": signatures, "edit": None, "profile": None}

    if signatures["evidence_lines"] == 0:
        decision.update(verdict="inconclusive-need-more-evidence",
                        reasons=["both logs are empty; no evidence to act on"])
        return decision

    if signatures["boot_completed"]:
        reasons = ["BOOT_COMPLETED present in logcat"]
        if signatures["keylayout_canonical_loaded"]:
            reasons.append(
                f"EventHub loaded the canonical keylayout ({CANONICAL_KEYLAYOUT})")
        if signatures["vsync_timestamp_failure"]:
            reasons.append(
                "warning: vsync failure signature also present; lock in "
                "anyway (boot completed) and keep the signature on record")
        decision.update(verdict="locked-success", reasons=reasons)
        if state:
            decision["profile"] = state.get("current")
        return decision

    # Failure path: no BOOT_COMPLETED.
    if not signatures["active_signatures"] and signatures["evidence_lines"] < 5:
        decision.update(verdict="inconclusive-need-more-evidence",
                        reasons=["logs contain almost no evidence lines; "
                                 "the logger may not have run"])
        return decision

    reasons = ["no BOOT_COMPLETED in logcat"]
    if signatures["active_signatures"]:
        reasons.append("active signatures: "
                       + ", ".join(signatures["active_signatures"]))
    else:
        reasons.append("no known failure signature; boot died early or "
                       "the log was truncated before BOOT_COMPLETED")

    # Profile-declared edit rules get first chance on a failure.
    rules = list((profile or {}).get("decision_rules", [])) + DEFAULT_RULES
    for rule in rules:
        if rule.get("signature") not in signatures["active_signatures"]:
            continue
        if rule.get("action") == "retry-with-edit":
            edit = _next_edit(profile, state, signatures)
            if edit:
                decision.update(
                    verdict="retry-with-edit", edit=edit,
                    reasons=reasons + [
                        f"profile declares editable field "
                        f"{edit['field']} for signature {rule['signature']}; "
                        f"untried value {edit['value']!r}"])
                return decision
            reasons.append("declared edit values for this signature are "
                           "exhausted; falling through to advance/fallback")
        break  # only the first matching signature rule is considered

    verdict, reasons = _advance_or_fallback(state, reasons)
    decision.update(verdict=verdict, reasons=reasons)
    return decision


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="log_decider",
        description="Mini-OS log decider: boot report + logcat -> decision JSON.")
    parser.add_argument("report", type=Path, help="boot report file (may be empty)")
    parser.add_argument("logcat", type=Path, help="logcat file (may be empty)")
    parser.add_argument("--state", type=Path, help="trial state JSON (adaptive_boot.py shape)")
    parser.add_argument("--profile", type=Path, help="profile JSON with optional decision_rules/editable_fields")
    parser.add_argument("--out", type=Path, help="write decision JSON here too")
    args = parser.parse_args(argv)
    report = args.report.read_text(errors="replace") if args.report.exists() else ""
    logcat = args.logcat.read_text(errors="replace") if args.logcat.exists() else ""
    state = json.loads(args.state.read_text()) if args.state else None
    profile = json.loads(args.profile.read_text()) if args.profile else None
    decision = decide(report, logcat, state=state, profile=profile)
    text = json.dumps(decision, indent=2, sort_keys=True)
    print(text)
    if args.out:
        args.out.write_text(text + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
