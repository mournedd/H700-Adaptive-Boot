#!/usr/bin/env python3
"""H700 Adaptive Boot tooling (host side, Python 3 stdlib only).

Implements, for the Allwinner boot0 + sunxi-package boot chain used by
AnberDroid (see DESIGN.md):

  * a reader/writer for the raw U-Boot environment *partition* (the
    4-byte CRC32 header format) -- on a standalone env file, or inside a
    full .img at the env partition offset;
  * the Tier B trial state machine as pure, testable functions;
  * a fingerprint matcher that scores a probe JSON against profiles/;
  * an image inspector that reports GPT / env / boot / sunxi-package
    offsets and matches baked boot0 / sunxi-package hashes to profiles.

Nothing here ever writes to a boot0, sunxi-package or boot partition:
applying a matched profile to those is the device-side apply step,
documented in INTEGRATION.md, and is deliberately not automated here.
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import struct
import sys
import zlib
from pathlib import Path

# --- Fixed geometry of the Andr36oid image (verified against
# --- scripts/rg28xx_image.py in the RG28XX-AnberDroid repo) -------------
SECTOR_SIZE = 512
BOOT0_OFFSET = 262_144
BOOT0_SIZE = 65_536
SUNXI_PACKAGE_OFFSET = 16_793_600
SUNXI_PACKAGE_SIZE = 1_310_720
ENV_OFFSET = 205_520_896
ENV_SIZE = 16_777_216
BOOT_OFFSET = 222_298_112
BOOT_SIZE = 67_108_864
EXPECTED_PARTITIONS = (
    ("Roms", 37_748_736, 134_217_728),
    ("boot-resource", 171_966_464, 33_554_432),
    ("env", ENV_OFFSET, ENV_SIZE),
    ("boot", BOOT_OFFSET, BOOT_SIZE),
    ("rootfs", 289_406_976, 2_147_483_648),
    ("appfs", 2_436_890_624, 536_870_912),
    ("UDISK", 2_973_761_536, 536_870_912),
    ("userdata", 3_510_632_448, 8_589_934_592),
)

DEFAULT_PROFILES_DIR = Path(__file__).resolve().parent.parent / "profiles"


class AdaptiveError(RuntimeError):
    pass


# =======================================================================
# (a) U-Boot raw environment partition
# =======================================================================
# Format (single-copy, as used by the Android U-Boot in this chain):
#   bytes 0..3 : little-endian CRC32 (zlib.crc32) of bytes 4..size-1
#   bytes 4..  : "key=value\0" entries, terminated by an extra "\0"
#                (i.e. an empty entry), remainder padded with 0x00.
# Some builds pad with 0xFF on erased flash; the reader accepts both by
# stopping at the first empty entry.

def env_crc(data_after_header: bytes) -> int:
    return zlib.crc32(data_after_header) & 0xFFFFFFFF


def parse_env_blob(blob: bytes) -> dict:
    """Parse a full env partition image (including CRC header)."""
    if len(blob) < 5:
        raise AdaptiveError("env blob is too small")
    stored_crc = struct.unpack_from("<I", blob, 0)[0]
    body = blob[4:]
    if env_crc(body) != stored_crc:
        raise AdaptiveError(
            f"env CRC mismatch: stored {stored_crc:#010x}, "
            f"computed {env_crc(body):#010x}"
        )
    env = {}
    for chunk in body.split(b"\0"):
        if not chunk:
            break  # empty entry = terminator
        if b"=" not in chunk:
            raise AdaptiveError(f"malformed env entry: {chunk!r}")
        key, _, value = chunk.partition(b"=")
        env[key.decode("utf-8", "strict")] = value.decode("utf-8", "strict")
    return env


def build_env_blob(env: dict, size: int) -> bytes:
    """Serialise `env` into a full partition image of exactly `size` bytes."""
    body = bytearray()
    for key in sorted(env):
        if "=" in key or "\0" in key or "\0" in str(env[key]):
            raise AdaptiveError(f"invalid env key/value: {key!r}")
        body.extend(f"{key}={env[key]}".encode("utf-8"))
        body.append(0)
    body.append(0)  # terminator (empty entry)
    if len(body) + 4 > size:
        raise AdaptiveError(
            f"env needs {len(body) + 4} bytes, partition is {size}"
        )
    body.extend(bytes(size - 4 - len(body)))
    return struct.pack("<I", env_crc(bytes(body))) + bytes(body)


def _open_maybe_gzip(path: Path):
    if path.suffix == ".gz":
        return gzip.open(path, "rb")
    return path.open("rb")


def read_env(source: Path, offset: int = 0, size: int | None = None) -> dict:
    """Read env from a standalone env file (offset 0) or from an image.

    With --offset/--size you point at the env partition inside a full
    .img. `size=None` with offset 0 means 'the whole file'.
    """
    with _open_maybe_gzip(source) as fh:
        if size is None:
            fh.seek(0, 2)
            size = fh.tell() - offset
        fh.seek(offset)
        blob = fh.read(size)
    if len(blob) != size:
        raise AdaptiveError(f"short read: wanted {size} env bytes, got {len(blob)}")
    return parse_env_blob(blob)


def write_env(source: Path, env: dict, offset: int = 0, size: int | None = None) -> None:
    """Write `env` back to a standalone env file or an image's env partition.

    Refuses .gz sources (writing into a gzip stream in place is not
    well-defined) and never touches bytes outside [offset, offset+size).
    """
    if source.suffix == ".gz":
        raise AdaptiveError("refusing to write env into a .gz image in place")
    if size is None:
        size = source.stat().st_size - offset
    blob = build_env_blob(env, size)
    with source.open("r+b") as fh:
        fh.seek(offset)
        fh.write(blob)
        fh.flush()


def update_env(source: Path, updates: dict, offset: int = 0, size: int | None = None) -> dict:
    """Read-modify-write: apply `updates` (value None deletes a key)."""
    env = read_env(source, offset=offset, size=size)
    for key, value in updates.items():
        if value is None:
            env.pop(key, None)
        else:
            env[key] = str(value)
    write_env(source, env, offset=offset, size=size)
    return env


# =======================================================================
# (b) Tier B trial state machine (pure logic)
# =======================================================================
# State is a plain dict (JSON-serialisable) so it can live in env vars:
#   status:          idle | trialing | locked | fallback | stopped
#   candidates:      ordered list of profile ids still allowed to trial
#   current:         profile id currently being tried (or None)
#   attempts:        failed attempts against `current`
#   bootlimit:       max failed attempts per candidate (>= 1)
#   safe_profile:    designated safe fallback profile id
#   locked_profile:  profile locked in by a successful boot (or None)
#   history:         list of {"profile": id, "result": ..., "attempts": n}
#
# Invariants: finite (candidates are consumed, never recycled), bounded
# (at most bootlimit * len(candidates) failed boots, then fallback and
# stop), and a success at any point locks in and clears the counter.

ENV_PREFIX = "adaptive_boot."


def new_trial(candidates, safe_profile, bootlimit=3):
    if bootlimit < 1:
        raise AdaptiveError("bootlimit must be >= 1")
    if not candidates:
        raise AdaptiveError("trial needs at least one candidate")
    if safe_profile in candidates:
        # The safe profile is the fallback, not a trial candidate: trying
        # it and 'failing' it would leave nowhere to fall back to.
        candidates = [c for c in candidates if c != safe_profile]
        if not candidates:
            raise AdaptiveError("candidate list contains only the safe profile")
    return {
        "status": "trialing",
        "candidates": list(candidates),
        "current": candidates[0],
        "attempts": 0,
        "bootlimit": int(bootlimit),
        "safe_profile": safe_profile,
        "locked_profile": None,
        "edits_tried": {},
        "history": [],
    }


def get_next_candidate(state):
    """Profile to boot next, or None when the machine has finished."""
    if state["status"] in ("locked", "fallback", "stopped"):
        return None
    return state.get("current")


def record_attempt(state):
    """Record one failed boot of `current` (it did not reach lock-in).

    Advances to the next candidate once `current` has failed `bootlimit`
    times; on exhaustion, falls back to the safe profile and stops.
    Returns a NEW state dict (inputs are not mutated).
    """
    if state["status"] != "trialing":
        return dict(state)
    s = json.loads(json.dumps(state))  # deep copy, stays pure/testable
    s["attempts"] += 1
    if s["attempts"] < s["bootlimit"]:
        return s
    s["history"].append(
        {"profile": s["current"], "result": "failed", "attempts": s["attempts"]}
    )
    remaining = s["candidates"][1:]
    if remaining:
        s["candidates"] = remaining
        s["current"] = remaining[0]
        s["attempts"] = 0
        return s
    # Exhausted: finite stop on the safe profile. Never loops.
    s["candidates"] = []
    s["current"] = s["safe_profile"]
    s["attempts"] = 0
    s["status"] = "fallback"
    return s


def record_success(state):
    """Lock in `current`: a boot reached sys.boot_completed with it."""
    if state["status"] != "trialing":
        return dict(state)
    s = json.loads(json.dumps(state))
    s["history"].append(
        {"profile": s["current"], "result": "locked", "attempts": s["attempts"]}
    )
    s["locked_profile"] = s["current"]
    s["attempts"] = 0
    s["candidates"] = []
    s["status"] = "locked"
    return s


# Alias with the name used in the design docs.
record_lockin = record_success


def state_to_env(state) -> dict:
    return {
        ENV_PREFIX + "status": state["status"],
        ENV_PREFIX + "candidates": ",".join(state["candidates"]),
        ENV_PREFIX + "current": state.get("current") or "",
        ENV_PREFIX + "attempts": str(state["attempts"]),
        ENV_PREFIX + "bootlimit": str(state["bootlimit"]),
        ENV_PREFIX + "safe_profile": state["safe_profile"],
        ENV_PREFIX + "locked_profile": state.get("locked_profile") or "",
        ENV_PREFIX + "history": json.dumps(state["history"], separators=(",", ":")),
    }


def state_from_env(env: dict):
    """Rebuild trial state from env vars, or None if no trial is stored."""
    if ENV_PREFIX + "status" not in env:
        return None
    candidates = [c for c in env.get(ENV_PREFIX + "candidates", "").split(",") if c]
    return {
        "status": env[ENV_PREFIX + "status"],
        "candidates": candidates,
        "current": env.get(ENV_PREFIX + "current") or None,
        "attempts": int(env.get(ENV_PREFIX + "attempts", "0")),
        "bootlimit": int(env.get(ENV_PREFIX + "bootlimit", "3")),
        "safe_profile": env.get(ENV_PREFIX + "safe_profile", ""),
        "locked_profile": env.get(ENV_PREFIX + "locked_profile") or None,
        "history": json.loads(env.get(ENV_PREFIX + "history") or "[]"),
    }


# =======================================================================
# Profiles, safety gate, (c) fingerprint matcher
# =======================================================================

def load_profiles(profiles_dir: Path) -> list:
    profiles = []
    for path in sorted(Path(profiles_dir).glob("*.json")):
        with path.open(encoding="utf-8") as fh:
            profile = json.load(fh)
        profile["_path"] = str(path)
        profiles.append(profile)
    if not profiles:
        raise AdaptiveError(f"no profiles found in {profiles_dir}")
    return profiles


# Per-field weights: identity-bearing fields score highest; a mismatch
# scores the negative weight, a missing probe/profile value scores 0.
FIELD_WEIGHTS = {
    "soc": 3,
    "pmic_chip_id": 3,
    "ram_mib": 2,
    "wifi_present": 2,
    "wifi_sdio_id": 2,
    "sticks_present": 2,
    "panel_width": 1,
    "panel_height": 1,
}
MATCH_THRESHOLD = 6   # minimum score to be considered at all
MATCH_MARGIN = 2      # minimum lead over the runner-up to be unambiguous


def score_probe(probe: dict, profile: dict) -> int:
    score = 0
    for field, weight in FIELD_WEIGHTS.items():
        expected = profile.get("fingerprints", {}).get(field)
        actual = probe.get(field)
        if expected is None or actual is None:
            continue
        score += weight if actual == expected else -weight
    return score


def match_probe(probe: dict, profiles: list) -> dict:
    """Deterministic result: match | ambiguous | no-match.

    Ties/bordering scores are broken by profile id so the same probe
    always yields the same answer.
    """
    # Confirmation-only: the matcher exists to confirm the board IS the
    # one target board (RG28XX) before any write is authorised. Profiles
    # marked detection_only are never match targets, and any probe that
    # does not clear the threshold against the target profile -- an
    # RG34XX SP probe included -- is a no-match and gets NO writes.
    targets = [p for p in profiles if not p.get("detection_only")]
    if not targets:
        return {"result": "no-match", "profile": None, "scores": {}}
    scored = sorted(
        ((score_probe(probe, p), p["id"]) for p in targets),
        key=lambda item: (-item[0], item[1]),
    )
    best_score, best_id = scored[0]
    second_score = scored[1][0] if len(scored) > 1 else None
    result = {"scores": {pid: s for s, pid in scored}, "profile": None}
    if best_score < MATCH_THRESHOLD:
        result["result"] = "no-match"
        return result
    if second_score is not None and best_score - second_score < MATCH_MARGIN:
        result["result"] = "ambiguous"
        result["candidates"] = [
            pid for s, pid in scored if best_score - s < MATCH_MARGIN
        ]
        return result
    result["result"] = "match"
    result["profile"] = best_id
    return result


def trial_candidates(profiles: list, reference_id: str | None = None) -> list:
    """The safety gate, single-board form: which RG28XX CONFIGURATION
    VARIANTS Tier B / the Mini-OS may ever trial.

    Candidates are variants of the single target profile (RG28XX), not
    other boards. A variant is eligible only if ALL hold:
      * its profile is the target profile (status 'proven', not
        detection_only) -- the blank template never contributes any;
      * the variant itself is marked trial_eligible and is not the
        designated safe-fallback variant (the fallback is where the
        machine stops, not something it trials);
      * every field the variant sets is in the profile's declared
        editable_fields / variant field set, and NEVER in the profile's
        never_editable list (PMIC / charge contract 4100 mV / 1500 mA /
        3000 mAh and regulator voltages are never trial-editable).
    Returns variant ids, deterministically ordered as declared.
    """
    target = None
    for p in profiles:
        if p.get("detection_only"):
            continue
        if p.get("status") == "proven" and p.get("config_variants"):
            target = p
            break
    if target is None:
        return []
    if reference_id and reference_id != target["id"]:
        raise AdaptiveError(
            f"unknown/non-target reference profile: {reference_id} "
            f"(this system has one target: {target['id']})")
    never = set(target.get("never_editable", []))
    eligible = []
    for variant in target["config_variants"]:
        if variant.get("is_safe_fallback"):
            continue
        if not variant.get("trial_eligible"):
            continue
        fields = set(variant.get("fields", {}))
        if fields & never:
            continue
        eligible.append(variant["id"])
    return eligible


def safe_variant(profiles: list):
    """The designated safe-fallback RG28XX variant id, or None."""
    for p in profiles:
        for variant in p.get("config_variants", []):
            if variant.get("is_safe_fallback"):
                return variant["id"]
    return None


# =======================================================================
# (d) Image inspector
# =======================================================================

def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_gpt(fh) -> list:
    fh.seek(SECTOR_SIZE)
    header = fh.read(92)
    if len(header) != 92 or header[:8] != b"EFI PART":
        raise AdaptiveError("missing primary GPT header")
    header_size = struct.unpack_from("<I", header, 12)[0]
    header_crc = struct.unpack_from("<I", header, 16)[0]
    full = bytearray(fh_read_at(fh, SECTOR_SIZE, header_size))
    full[16:20] = bytes(4)
    if zlib.crc32(bytes(full)) & 0xFFFFFFFF != header_crc:
        raise AdaptiveError("primary GPT header CRC mismatch")
    table_lba, entry_count, entry_size, table_crc = struct.unpack_from(
        "<QIII", header, 72
    )
    table = fh_read_at(fh, table_lba * SECTOR_SIZE, entry_count * entry_size)
    if zlib.crc32(table) & 0xFFFFFFFF != table_crc:
        raise AdaptiveError("primary GPT entry table CRC mismatch")
    partitions = []
    for index in range(entry_count):
        entry = table[index * entry_size:(index + 1) * entry_size]
        if entry[:16] == bytes(16):
            continue
        first_lba, last_lba = struct.unpack_from("<QQ", entry, 32)
        name = entry[56:128].decode("utf-16le", "strict").rstrip("\0")
        partitions.append({
            "index": index + 1, "name": name,
            "offset": first_lba * SECTOR_SIZE,
            "bytes": (last_lba - first_lba + 1) * SECTOR_SIZE,
        })
    return partitions


def fh_read_at(fh, offset, size):
    fh.seek(offset)
    return fh.read(size)


def inspect_image(image_path: Path, profiles: list) -> dict:
    report = {
        "image": str(image_path),
        "gpt": None, "gpt_matches_expected_layout": False,
        "boot0": {"offset": BOOT0_OFFSET, "bytes": BOOT0_SIZE, "sha256": None},
        "sunxi_package": {"offset": SUNXI_PACKAGE_OFFSET,
                          "bytes": SUNXI_PACKAGE_SIZE, "sha256": None},
        "env": {"offset": ENV_OFFSET, "bytes": ENV_SIZE,
                "crc_valid": None, "keys": []},
        "boot": {"offset": BOOT_OFFSET, "bytes": BOOT_SIZE,
                 "is_android_boot_v2": None},
        "matched_profile": None, "profile_match_basis": None,
    }
    with _open_maybe_gzip(image_path) as fh:
        fh.seek(0, 2)
        file_size = fh.tell()
        try:
            partitions = parse_gpt(fh)
            report["gpt"] = partitions
            actual = [(p["name"], p["offset"], p["bytes"]) for p in partitions]
            report["gpt_matches_expected_layout"] = actual == list(EXPECTED_PARTITIONS)
            by_name = {p["name"]: p for p in partitions}
            if "env" in by_name:
                report["env"]["offset"] = by_name["env"]["offset"]
                report["env"]["bytes"] = by_name["env"]["bytes"]
            if "boot" in by_name:
                report["boot"]["offset"] = by_name["boot"]["offset"]
                report["boot"]["bytes"] = by_name["boot"]["bytes"]
        except (AdaptiveError, struct.error, UnicodeDecodeError) as exc:
            report["gpt_error"] = str(exc)

        if file_size >= BOOT0_OFFSET + BOOT0_SIZE:
            report["boot0"]["sha256"] = _sha256(
                fh_read_at(fh, BOOT0_OFFSET, BOOT0_SIZE))
        if file_size >= SUNXI_PACKAGE_OFFSET + SUNXI_PACKAGE_SIZE:
            pkg = fh_read_at(fh, SUNXI_PACKAGE_OFFSET, SUNXI_PACKAGE_SIZE)
            report["sunxi_package"]["sha256"] = _sha256(pkg)
            report["sunxi_package"]["is_sunxi_package"] = pkg.startswith(b"sunxi-package")
        env_off, env_size = report["env"]["offset"], report["env"]["bytes"]
        if file_size >= env_off + 4:
            blob = fh_read_at(fh, env_off, min(env_size, file_size - env_off))
            try:
                env = parse_env_blob(blob)
                report["env"]["crc_valid"] = True
                report["env"]["keys"] = sorted(env)
                state = state_from_env(env)
                if state:
                    report["env"]["adaptive_boot_state"] = state
            except AdaptiveError:
                report["env"]["crc_valid"] = False
        boot_off = report["boot"]["offset"]
        if file_size >= boot_off + 1660:
            head = fh_read_at(fh, boot_off, 1660)
            report["boot"]["is_android_boot_v2"] = (
                head[:8] == b"ANDROID!"
                and struct.unpack_from("<I", head, 40)[0] == 2
            )

    for profile in profiles:
        hashes = profile.get("hashes", {})
        boot0_ok = (hashes.get("boot0_sha256")
                    and hashes["boot0_sha256"] == report["boot0"]["sha256"])
        pkg_ok = (hashes.get("sunxi_package_sha256")
                  and hashes["sunxi_package_sha256"] == report["sunxi_package"]["sha256"])
        if boot0_ok and pkg_ok:
            report["matched_profile"] = profile["id"]
            report["profile_match_basis"] = "boot0+sunxi_package sha256"
            break
        if boot0_ok or pkg_ok:
            report.setdefault("partial_hash_matches", []).append({
                "profile": profile["id"],
                "boot0": bool(boot0_ok), "sunxi_package": bool(pkg_ok),
            })
    return report


# =======================================================================
# CLI
# =======================================================================

def _env_location(args):
    offset = args.offset if args.offset is not None else 0
    size = args.size
    if args.image:
        offset, size = ENV_OFFSET, ENV_SIZE
    return offset, size


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="adaptive_boot",
        description="H700 Adaptive Boot: env-partition, trial state "
                    "machine, fingerprint matcher and image inspector "
                    "for the Allwinner boot0 + sunxi-package chain.")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("env-dump", help="read a U-Boot raw env partition")
    p.add_argument("source", type=Path)
    p.add_argument("--offset", type=int, default=None,
                   help="byte offset of the env partition in source")
    p.add_argument("--size", type=int, default=None, help="env partition size")
    p.add_argument("--image", action="store_true",
                   help="use the standard Andr36oid env offset/size")

    p = sub.add_parser("env-set", help="set/delete env keys in place")
    p.add_argument("source", type=Path)
    p.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    p.add_argument("--delete", action="append", default=[], metavar="KEY")
    p.add_argument("--offset", type=int, default=None)
    p.add_argument("--size", type=int, default=None)
    p.add_argument("--image", action="store_true")

    p = sub.add_parser("match", help="score a probe JSON against profiles")
    p.add_argument("probe", type=Path)
    p.add_argument("--profiles", type=Path, default=DEFAULT_PROFILES_DIR)

    p = sub.add_parser("candidates", help="list safety-gated trial candidates")
    p.add_argument("--profiles", type=Path, default=DEFAULT_PROFILES_DIR)
    p.add_argument("--reference", default=None,
                   help="profile id to gate against (default: safe fallback)")

    p = sub.add_parser("inspect", help="inspect an AnberDroid .img")
    p.add_argument("image", type=Path)
    p.add_argument("--profiles", type=Path, default=DEFAULT_PROFILES_DIR)

    p = sub.add_parser("trial-next", help="print next candidate from a state JSON file")
    p.add_argument("state", type=Path)
    p = sub.add_parser("trial-fail", help="record a failed attempt in a state JSON file")
    p.add_argument("state", type=Path)
    p = sub.add_parser("trial-success", help="record lock-in in a state JSON file")
    p.add_argument("state", type=Path)
    p = sub.add_parser("trial-init", help="create a trial state JSON file")
    p.add_argument("state", type=Path)
    p.add_argument("--candidates", required=True, help="comma-separated profile ids")
    p.add_argument("--safe", required=True, help="safe fallback profile id")
    p.add_argument("--bootlimit", type=int, default=3)

    args = parser.parse_args(argv)
    try:
        if args.command == "env-dump":
            offset, size = _env_location(args)
            print(json.dumps(read_env(args.source, offset, size),
                             indent=2, sort_keys=True))
        elif args.command == "env-set":
            offset, size = _env_location(args)
            updates = {}
            for item in args.set:
                key, _, value = item.partition("=")
                if not _:
                    parser.error(f"--set needs KEY=VALUE, got {item!r}")
                updates[key] = value
            for key in args.delete:
                updates[key] = None
            env = update_env(args.source, updates, offset, size)
            print(json.dumps(env, indent=2, sort_keys=True))
        elif args.command == "match":
            probe = json.loads(args.probe.read_text(encoding="utf-8"))
            print(json.dumps(match_probe(probe, load_profiles(args.profiles)),
                             indent=2, sort_keys=True))
        elif args.command == "candidates":
            profiles = load_profiles(args.profiles)
            print(json.dumps(
                {"reference": args.reference or "safe-fallback",
                 "trial_candidates": trial_candidates(profiles, args.reference)},
                indent=2))
        elif args.command == "inspect":
            profiles = load_profiles(args.profiles)
            print(json.dumps(inspect_image(args.image, profiles),
                             indent=2, sort_keys=True))
        elif args.command.startswith("trial-"):
            if args.command == "trial-init":
                state = new_trial(args.candidates.split(","), args.safe,
                                  args.bootlimit)
            else:
                state = json.loads(args.state.read_text(encoding="utf-8"))
                if args.command == "trial-fail":
                    state = record_attempt(state)
                elif args.command == "trial-success":
                    state = record_success(state)
                elif args.command == "trial-next":
                    print(json.dumps({"next": get_next_candidate(state),
                                      "status": state["status"]}, indent=2))
                    return 0
            args.state.write_text(json.dumps(state, indent=2) + "\n",
                                  encoding="utf-8")
            print(json.dumps(state, indent=2))
        return 0
    except (AdaptiveError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
