import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import adaptive_boot as ab
import log_decider as ld

FIX = Path(__file__).resolve().parent / "fixtures"
RG28XX = json.loads(
    (ab.DEFAULT_PROFILES_DIR / "rg28xx.json").read_text())


def pair(name):
    return ((FIX / f"{name}_report.txt").read_text(errors="replace"),
            (FIX / f"{name}_logcat.txt").read_text(errors="replace"))


class DeciderFixtureTests(unittest.TestCase):
    """Fixtures are excerpts of the user's real RG34XXSP Android boot
    reports / logcats (see fixture headers for source filenames; the
    success fixture is a labelled composite of two real boots, because
    no single captured file contains both the BOOT_COMPLETED posting
    and the canonical-keylayout line)."""

    def test_success_locks_in(self):
        report, logcat = pair("success")
        d = ld.decide(report, logcat)
        self.assertEqual(d["verdict"], "locked-success")
        self.assertTrue(d["signatures"]["boot_completed"])
        self.assertTrue(d["signatures"]["keylayout_canonical_loaded"])

    def test_vsync_signature_detected(self):
        report, logcat = pair("vsync")
        d = ld.decide(report, logcat)
        self.assertTrue(d["signatures"]["vsync_timestamp_failure"])
        self.assertGreaterEqual(d["signatures"]["vsync_failure_total"], 10)
        self.assertFalse(d["signatures"]["boot_completed"])
        self.assertEqual(d["verdict"], "advance-candidate")

    def test_vsync_with_profile_retries_declared_edit(self):
        report, logcat = pair("vsync")
        state = ab.new_trial(ab.trial_candidates(ab.load_profiles(
            ab.DEFAULT_PROFILES_DIR)), safe_profile="rg28xx-stock-timing")
        d = ld.decide(report, logcat, state=state, profile=RG28XX)
        self.assertEqual(d["verdict"], "retry-with-edit")
        self.assertEqual(d["edit"]["field"], "lcd_hv_clk_phase")
        self.assertIn(d["edit"]["value"], (0, 1))

    def test_early_death_advances(self):
        report, logcat = pair("earlydeath")
        state = ab.new_trial(["rg28xx-knulli-timing", "rg28xx-stock-timing-clkphase-alt"],
                             safe_profile="rg28xx-stock-timing", bootlimit=3)
        d = ld.decide(report, logcat, state=state)
        self.assertFalse(d["signatures"]["boot_completed"])
        self.assertEqual(d["verdict"], "advance-candidate")

    def test_early_death_last_candidate_falls_back(self):
        report, logcat = pair("earlydeath")
        state = ab.new_trial(["only-variant"], safe_profile="rg28xx-stock-timing",
                             bootlimit=1)
        d = ld.decide(report, logcat, state=state)
        self.assertEqual(d["verdict"], "fallback-safe")

    def test_empty_logs_inconclusive(self):
        d = ld.decide("", "")
        self.assertEqual(d["verdict"], "inconclusive-need-more-evidence")

    def test_pre_boot_completed_is_not_success(self):
        d = ld.decide("", "x uc_send_user_broadcast: "
                          "[0,android.intent.action.PRE_BOOT_COMPLETED]\n"
                          "some other line\nmore lines\neven more\nlines here\n")
        self.assertFalse(d["signatures"]["boot_completed"])
        self.assertNotEqual(d["verdict"], "locked-success")

    def test_healthd_battery_extracted(self):
        report, _ = pair("success")
        sig = ld.extract_signatures(report, "")
        self.assertTrue(sig["healthd_battery"])
        self.assertEqual(sig["healthd_battery"][-1]["fc"], 3000)
        self.assertTrue(sig["startup_layout_valid"])


if __name__ == "__main__":
    unittest.main()
