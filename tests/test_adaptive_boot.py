import json
import struct
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tools"))
import adaptive_boot as ab

PROFILES = ab.load_profiles(ab.DEFAULT_PROFILES_DIR)
RG28XX_PROBE = {"soc": "sun50iw9p1", "pmic_chip_id": "AXP2202",
                "ram_mib": 1024, "wifi_present": False,
                "wifi_sdio_id": None, "sticks_present": False,
                "panel_width": 640, "panel_height": 480}
RG34XXSP_PROBE = {"soc": "sun50iw9p1", "pmic_chip_id": "AXP2202",
                  "ram_mib": None, "wifi_present": True,
                  "wifi_sdio_id": "RTL8821CS", "sticks_present": True,
                  "panel_width": 720, "panel_height": 480}


class EnvTests(unittest.TestCase):
    def test_crc_round_trip_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "env.bin"
            blob = ab.build_env_blob({"a": "1", "bootcmd": "run x"}, 4096)
            path.write_bytes(blob)
            env = ab.read_env(path)
            self.assertEqual(env, {"a": "1", "bootcmd": "run x"})
            env2 = ab.update_env(path, {"a": "2", "new": "y", "bootcmd": None})
            self.assertEqual(env2, {"a": "2", "new": "y"})
            self.assertEqual(ab.read_env(path), env2)
            self.assertEqual(path.stat().st_size, 4096)

    def test_crc_detects_corruption(self):
        blob = bytearray(ab.build_env_blob({"a": "1"}, 1024))
        blob[10] ^= 0xFF
        with self.assertRaises(ab.AdaptiveError):
            ab.parse_env_blob(bytes(blob))

    def test_env_at_image_offset(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "fake.img"
            size = ab.ENV_OFFSET + ab.ENV_SIZE
            with path.open("wb") as fh:
                fh.truncate(size)
            ab.write_env(path, {"k": "v"}, offset=ab.ENV_OFFSET, size=ab.ENV_SIZE)
            env = ab.read_env(path, offset=ab.ENV_OFFSET, size=ab.ENV_SIZE)
            self.assertEqual(env, {"k": "v"})
            with path.open("rb") as fh:  # bytes before env untouched (zeros)
                fh.seek(ab.BOOT0_OFFSET)
                self.assertEqual(fh.read(16), bytes(16))


class StateMachineTests(unittest.TestCase):
    def test_a_fails_bootlimit_advances_to_b(self):
        s = ab.new_trial(["A", "B"], safe_profile="SAFE", bootlimit=3)
        for _ in range(3):
            s = ab.record_attempt(s)
        self.assertEqual(ab.get_next_candidate(s), "B")
        self.assertEqual(s["attempts"], 0)

    def test_b_success_locks_and_clears(self):
        s = ab.new_trial(["A", "B"], safe_profile="SAFE", bootlimit=2)
        s = ab.record_attempt(ab.record_attempt(s))  # A exhausted -> B
        s = ab.record_attempt(s)
        s = ab.record_success(s)
        self.assertEqual(s["status"], "locked")
        self.assertEqual(s["locked_profile"], "B")
        self.assertEqual(s["attempts"], 0)
        self.assertIsNone(ab.get_next_candidate(s))

    def test_all_fail_fallback_and_stop_never_loops(self):
        s = ab.new_trial(["A", "B"], safe_profile="SAFE", bootlimit=2)
        for _ in range(4):
            s = ab.record_attempt(s)
        self.assertEqual(s["status"], "fallback")
        self.assertEqual(s["current"], "SAFE")
        self.assertIsNone(ab.get_next_candidate(s))
        # Further attempts change nothing: the machine has stopped.
        self.assertEqual(ab.record_attempt(s), s)

    def test_state_env_round_trip(self):
        s = ab.new_trial(["A", "B"], safe_profile="SAFE", bootlimit=3)
        s = ab.record_attempt(s)
        back = ab.state_from_env(ab.state_to_env(s))
        self.assertEqual(back["current"], "A")
        self.assertEqual(back["attempts"], 1)
        self.assertEqual(back["candidates"], ["A", "B"])


class MatcherTests(unittest.TestCase):
    def test_rg28xx_probe_matches(self):
        r = ab.match_probe(RG28XX_PROBE, PROFILES)
        self.assertEqual(r["result"], "match")
        self.assertEqual(r["profile"], "rg28xx")

    def test_rg34xxsp_probe_is_no_match(self):
        # Explicit: the donor board's fingerprints must NOT confirm --
        # a non-RG28XX board gets no writes from this system.
        r = ab.match_probe(RG34XXSP_PROBE, PROFILES)
        self.assertEqual(r["result"], "no-match")
        self.assertIsNone(r["profile"])

    def test_unknown_probe_no_match(self):
        r = ab.match_probe({"soc": "unknown", "pmic_chip_id": "ZZZ",
                            "wifi_present": True, "sticks_present": True,
                            "panel_width": 800, "panel_height": 600}, PROFILES)
        self.assertEqual(r["result"], "no-match")

    def test_conflicting_probe_ambiguous(self):
        # Function-level: two synthetic targets with near-equal scores.
        base = {"fingerprints": dict(RG28XX_PROBE), "detection_only": False}
        p1 = dict(base, id="aaa"); p2 = dict(base, id="bbb")
        p2["fingerprints"] = dict(RG28XX_PROBE, panel_width=None)
        r = ab.match_probe(RG28XX_PROBE, [p1, p2])
        self.assertEqual(r["result"], "ambiguous")


class SafetyGateTests(unittest.TestCase):
    def test_candidates_are_rg28xx_variants_only(self):
        cands = ab.trial_candidates(PROFILES)
        self.assertEqual(cands, ["rg28xx-knulli-timing",
                                 "rg28xx-stock-timing-clkphase-alt"])
        self.assertNotIn("rg28xx-stock-timing", cands)  # safe fallback

    def test_detection_only_template_never_a_candidate(self):
        cands = ab.trial_candidates(PROFILES)
        self.assertNotIn("example-h700-board", cands)
        for profile in PROFILES:
            if profile.get("detection_only"):
                self.assertFalse(profile.get("trial_eligible"))

    def test_never_editable_fields(self):
        profile = next(p for p in PROFILES if p["id"] == "rg28xx")
        never = set(profile["never_editable"])
        self.assertIn("charge_mv", never)
        for variant in profile["config_variants"]:
            self.assertFalse(set(variant["fields"]) & never)
        editable = {f["name"] for f in profile["editable_fields"]}
        self.assertFalse(editable & never)
        # Charge contract values are facts, not trial variables.
        self.assertEqual(profile["vendor_quirks"]["charge_mv"], 4100)
        self.assertEqual(profile["vendor_quirks"]["charge_ma"], 1500)
        self.assertEqual(profile["vendor_quirks"]["battery_mah"], 3000)

    def test_only_rg28xx_ships_as_target(self):
        targets = [p["id"] for p in PROFILES if not p.get("detection_only")]
        self.assertEqual(targets, ["rg28xx"])


class InspectorTests(unittest.TestCase):
    def test_inspect_synthetic_image(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "fake.img"
            size = ab.BOOT_OFFSET + 4096
            with path.open("wb") as fh:
                fh.truncate(size)
                fh.seek(ab.ENV_OFFSET)
                fh.write(ab.build_env_blob({"x": "1"}, ab.ENV_SIZE))
                fh.seek(ab.BOOT_OFFSET)
                head = bytearray(2048)
                head[:8] = b"ANDROID!"
                struct.pack_into("<I", head, 36, 2048)
                struct.pack_into("<I", head, 40, 2)
                fh.write(bytes(head))
            report = ab.inspect_image(path, PROFILES)
            self.assertEqual(report["env"]["offset"], ab.ENV_OFFSET)
            self.assertEqual(report["boot"]["offset"], ab.BOOT_OFFSET)
            self.assertTrue(report["boot"]["is_android_boot_v2"])
            self.assertTrue(report["env"]["crc_valid"])
            self.assertIsNone(report["matched_profile"])


if __name__ == "__main__":
    unittest.main()
