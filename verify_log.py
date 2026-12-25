# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
QERRA Supervisory Gate -- Standalone Flight Recorder Auditor (Demo 7/8).
SAFETY_CONCEPT.md v0.2: R-09, Section 9.

Verifies:
  1. Monotonic sequence numbers starting at 0 with no gaps.
  2. Strictly increasing simulation time (sim_time_us).
  3. No Windows CRLF (\\r\\n) line corruptions.
  4. Genesis hash equals 64 zeros.
  5. SHA-256 hash chain continuity: hash == SHA256(prev_hash + canonical_bytes).
  6. Truncation and rewrite detection against externally anchored head hash & final sequence number.
  7. Deterministic offline replay through pure gate_core.step() (--replay)
     reconstructed directly from the run manifest in Record 0.
"""
from __future__ import annotations

import argparse
from dataclasses import fields
import json
import os
import sys
from dataclasses import dataclass
from typing import Any, Optional, Tuple

from gate.gate_config import get_live_gate_params
from gate.gate_core import GATE_CORE_VERSION, GateParams, initial_state, step
from gate.gate_log import (
    GENESIS_HASH,
    compute_record_hash,
    reconstruct_inputs,
    serialize_canonical,
)

_CLAMP_CAUSE_MIN_VERSION = (0, 7)


def _clamp_cause_required(version_val: Any) -> bool:
    """
    Returns True if clamp_cause must be present in a logged record.
    Only valid dotted ASCII numeric versions strictly below (0, 7) (with at least
    major.minor parts, e.g. '0.2'..'0.6') are treated as legacy.
    Missing or unparseable versions are treated strictly (returns True).
    """
    if not isinstance(version_val, str):
        return True
    text = version_val.strip()
    if not text:
        return True
    parts = text.split(".")
    if len(parts) < 2:
        return True
    parsed = []
    for p in parts:
        if not p or not p.isascii() or not p.isdigit():
            return True
        parsed.append(int(p))
    return tuple(parsed) >= _CLAMP_CAUSE_MIN_VERSION


@dataclass
class VerificationResult:
    is_valid: bool
    total_records: int
    first_seq: Optional[int]
    last_seq: Optional[int]
    head_hash: Optional[str]
    error_message: str
    is_anchored: bool = False


def extract_manifest_params(filepath: str) -> Tuple[GateParams, dict]:
    """
    Extracts and constructs GateParams from the Record 0 manifest in the audit log.
    Fails with ValueError if Record 0 lacks a valid manifest or parameter block.
    """
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            first_line = f.readline()
    except Exception as e:
        raise ValueError(f"Cannot read log file: {e}")

    if not first_line or not first_line.strip():
        raise ValueError("Log file is empty")

    try:
        record_0 = json.loads(first_line)
    except Exception as e:
        raise ValueError(f"Record 0 JSON parse error: {e}")

    manifest = record_0.get("manifest")
    if not manifest or not isinstance(manifest, dict):
        raise ValueError(
            "Record 0 does not contain a 'manifest' object. "
            "Log was produced by an unhardened or legacy controller."
        )

    params_dict = manifest.get("params")
    if not params_dict or not isinstance(params_dict, dict):
        raise ValueError("Record 0 manifest does not contain a 'params' dictionary.")

    try:
        params = GateParams(**params_dict)
    except Exception as e:
        raise ValueError(f"Failed to instantiate GateParams from manifest parameters: {e}")

    return params, manifest


def verify_log_file(
    filepath: str,
    expected_head_seq: Optional[int] = None,
    expected_head_hash: Optional[str] = None,
) -> VerificationResult:
    """
    Audits a JSONL gate log file line by line.
    Standard library only.
    """
    try:
        with open(filepath, "rb") as f:
            raw_bytes = f.read()
    except Exception as e:
        return VerificationResult(
            is_valid=False,
            total_records=0,
            first_seq=None,
            last_seq=None,
            head_hash=None,
            error_message=f"Cannot open log file: {e}",
        )

    if not raw_bytes:
        return VerificationResult(
            is_valid=False,
            total_records=0,
            first_seq=None,
            last_seq=None,
            head_hash=None,
            error_message="Log file is empty",
        )

    # Reject Windows CRLF (\r\n) corruptions
    if b"\r\n" in raw_bytes:
        return VerificationResult(
            is_valid=False,
            total_records=0,
            first_seq=None,
            last_seq=None,
            head_hash=None,
            error_message="Format corruption: file contains Windows CRLF (\\r\\n). Log must use binary LF (\\n).",
        )

    lines = [line for line in raw_bytes.split(b"\n") if line]
    total_records = len(lines)
    expected_prev_hash = GENESIS_HASH
    prev_sim_time = -1

    first_seq = None
    last_seq = None
    current_hash = None

    for idx, raw_line in enumerate(lines):
        try:
            record = json.loads(raw_line.decode("utf-8"), parse_constant=None)
        except Exception as e:
            return VerificationResult(
                is_valid=False,
                total_records=idx,
                first_seq=first_seq,
                last_seq=last_seq,
                head_hash=current_hash,
                error_message=f"Line {idx}: JSON parse failure or invalid constant (NaN/Inf): {e}",
            )

        if "hash" not in record or "prev_hash" not in record or "seq" not in record:
            return VerificationResult(
                is_valid=False,
                total_records=idx,
                first_seq=first_seq,
                last_seq=last_seq,
                head_hash=current_hash,
                error_message=f"Line {idx}: Missing mandatory hash or sequence keys",
            )

        recorded_hash = record["hash"]
        recorded_prev_hash = record["prev_hash"]
        seq = record["seq"]
        sim_time = record.get("sim_time_us")

        if idx == 0:
            first_seq = seq

        last_seq = seq

        # 1. Monotonic sequence check
        if seq != idx:
            return VerificationResult(
                is_valid=False,
                total_records=idx,
                first_seq=first_seq,
                last_seq=last_seq,
                head_hash=current_hash,
                error_message=f"Line {idx}: Sequence mismatch. Expected seq={idx}, got seq={seq}",
            )

        # 2. Monotonic sim_time check
        if sim_time is None or sim_time <= prev_sim_time:
            return VerificationResult(
                is_valid=False,
                total_records=idx,
                first_seq=first_seq,
                last_seq=last_seq,
                head_hash=current_hash,
                error_message=f"Line {idx}: Time anomaly. sim_time_us={sim_time} must be strictly > {prev_sim_time}",
            )
        prev_sim_time = sim_time

        # 3. Hash chain continuity
        if recorded_prev_hash != expected_prev_hash:
            return VerificationResult(
                is_valid=False,
                total_records=idx,
                first_seq=first_seq,
                last_seq=last_seq,
                head_hash=current_hash,
                error_message=(
                    f"Line {idx}: Broken hash chain! prev_hash mismatch. "
                    f"Expected {expected_prev_hash}, found {recorded_prev_hash}"
                ),
            )

        # 4. Hash recalculation check
        record_without_hash = {k: v for k, v in record.items() if k != "hash"}
        canonical_bytes = serialize_canonical(record_without_hash)
        expected_hash = compute_record_hash(recorded_prev_hash, canonical_bytes)

        if recorded_hash != expected_hash:
            return VerificationResult(
                is_valid=False,
                total_records=idx,
                first_seq=first_seq,
                last_seq=last_seq,
                head_hash=current_hash,
                error_message=(
                    f"Line {idx}: Tampering detected! Hash signature mismatch. "
                    f"Computed {expected_hash}, recorded {recorded_hash}"
                ),
            )

        current_hash = recorded_hash
        expected_prev_hash = current_hash

    # 5. External Anchor Verification
    is_anchored = False
    if expected_head_seq is not None or expected_head_hash is not None:
        is_anchored = True
        if expected_head_seq is not None and last_seq != expected_head_seq:
            return VerificationResult(
                is_valid=False,
                total_records=total_records,
                first_seq=first_seq,
                last_seq=last_seq,
                head_hash=current_hash,
                error_message=(
                    f"Truncation detected! Anchor expected seq={expected_head_seq}, "
                    f"but log ends at seq={last_seq}"
                ),
                is_anchored=True,
            )

        if expected_head_hash is not None and current_hash != expected_head_hash:
            return VerificationResult(
                is_valid=False,
                total_records=total_records,
                first_seq=first_seq,
                last_seq=last_seq,
                head_hash=current_hash,
                error_message=(
                    f"Head hash mismatch! Anchor expected {expected_head_hash}, "
                    f"but log ends with {current_hash}"
                ),
                is_anchored=True,
            )

    return VerificationResult(
        is_valid=True,
        total_records=total_records,
        first_seq=first_seq,
        last_seq=last_seq,
        head_hash=current_hash,
        error_message="",
        is_anchored=is_anchored,
    )


def replay_log_file(filepath: str, params: GateParams) -> Tuple[bool, int, str]:
    """
    Replays a JSONL audit log file tick-by-tick through pure gate_core.step().
    Verifies that every recorded command, reason, state, event list, and clamp_cause
    (mandatory for gate_version >= 0.7 or missing/unparseable version) matches
    the recomputed pure core output exactly.
    Returns (success, records_replayed, error_message).
    """
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            lines = [line.strip() for line in f if line.strip()]
    except Exception as e:
        return False, 0, f"Cannot open log file: {e}"

    if not lines:
        return False, 0, "Log file is empty"

    state = initial_state()
    manifest_gate_version: Any = None

    for idx, line in enumerate(lines):
        try:
            record = json.loads(line)
        except Exception as e:
            return False, idx, f"Line {idx}: JSON parse error: {e}"

        if idx == 0 and isinstance(record.get("manifest"), dict):
            m = record["manifest"]
            if "gate_version" in m and m["gate_version"] is not None:
                manifest_gate_version = m["gate_version"]
            elif "gate_core_version" in m and m["gate_core_version"] is not None:
                manifest_gate_version = m["gate_core_version"]

        try:
            inp = reconstruct_inputs(record)
        except Exception as e:
            return False, idx, f"Line {idx}: Failed to reconstruct GateInputs: {e}"

        res = step(state, params, inp)
        state = res.state

        # Verify exact match against recorded decisions
        cmd_recomputed = (res.cmd_left_urad_s, res.cmd_right_urad_s)
        cmd_recorded = (record["cmd_left_urad_s"], record["cmd_right_urad_s"])
        if cmd_recomputed != cmd_recorded:
            return False, idx, (
                f"Line {idx}: Actuator command mismatch! "
                f"Recorded {cmd_recorded} != Recomputed {cmd_recomputed}"
            )

        if res.reason != record["reason"]:
            return False, idx, (
                f"Line {idx}: Reason mismatch! "
                f"Recorded '{record['reason']}' != Recomputed '{res.reason}'"
            )

        if res.state.mode.value != record["state"]:
            return False, idx, (
                f"Line {idx}: Mode mismatch! "
                f"Recorded '{record['state']}' != Recomputed '{res.state.mode.value}'"
            )

        if list(res.events) != record["events"]:
            return False, idx, (
                f"Line {idx}: Events mismatch! "
                f"Recorded {record['events']} != Recomputed {list(res.events)}"
            )

        expected_clamp_cause = res.record.get("clamp_cause")
        rec_gate_version = (
            record["gate_version"]
            if "gate_version" in record and record["gate_version"] is not None
            else manifest_gate_version
        )
        if "clamp_cause" in record:
            if record["clamp_cause"] != expected_clamp_cause:
                return False, idx, (
                    f"Line {idx}: clamp_cause mismatch! "
                    f"Recorded {record['clamp_cause']!r} != Recomputed {expected_clamp_cause!r}"
                )
        elif _clamp_cause_required(rec_gate_version) or (
            manifest_gate_version is not None and _clamp_cause_required(manifest_gate_version)
        ):
            return False, idx, (
                f"Line {idx}: Missing required 'clamp_cause' field "
                f"(gate_version={rec_gate_version!r}, manifest_gate_version={manifest_gate_version!r})"
            )

    return True, len(lines), ""


def parse_anchor_file(anchor_filepath: str) -> Tuple[Optional[int], Optional[str]]:
    """Parses expected head hash and sequence number from an ANCHOR.txt file."""
    if not os.path.isfile(anchor_filepath):
        raise FileNotFoundError(f"Anchor file not found: {anchor_filepath}")
    head_hash = None
    head_seq = None
    with open(anchor_filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if len(line) == 64 and all(c in "0123456789abcdefABCDEF" for c in line):
                head_hash = line.lower()
            elif line.startswith("head_hash="):
                head_hash = line.split("=", 1)[1].strip().lower()
            elif line.startswith("last_seq=") or line.startswith("head_seq="):
                head_seq = int(line.split("=", 1)[1].strip())
    return head_seq, head_hash


def main():
    parser = argparse.ArgumentParser(description="Audit and verify a QERRA Gate JSONL log file.")
    parser.add_argument("log_path", help="Path to the JSONL log file")
    parser.add_argument("--anchor-seq", type=int, default=None, help="Expected final sequence number")
    parser.add_argument("--anchor-hash", type=str, default=None, help="Expected final SHA-256 head hash")
    parser.add_argument("--anchor-file", type=str, default=None, help="Path to ANCHOR.txt containing head hash")
    parser.add_argument("--replay", action="store_true", help="Replay inputs through pure gate_core.step() and verify bit-for-bit output match")
    args = parser.parse_args()

    expected_seq = args.anchor_seq
    expected_hash = args.anchor_hash

    if args.anchor_file:
        file_seq, file_hash = parse_anchor_file(args.anchor_file)
        if expected_seq is None:
            expected_seq = file_seq
        if expected_hash is None:
            expected_hash = file_hash

    # 1. Cryptographic and format audit
    result = verify_log_file(
        args.log_path,
        expected_head_seq=expected_seq,
        expected_head_hash=expected_hash,
    )

    if not result.is_valid:
        print("!" * 70)
        print("[AUDIT FAILED] Tampering or corruption detected!")
        print(f"  • Reason           : {result.error_message}")
        print("!" * 70)
        sys.exit(1)

    print("=" * 70)
    if result.is_anchored:
        print("[AUDIT PASSED: ANCHORED] Log is mathematically intact and verified against external head seal.")
    else:
        print("[AUDIT WARNING: UNANCHORED] Hash chain is internally consistent,")
        print("  but WITHOUT an external anchor, offline log rewriting cannot be excluded.")
    print(f"  • Verified Records : {result.total_records}")
    print(f"  • Sequence Range   : {result.first_seq} -> {result.last_seq}")
    print(f"  • Head Hash (Seal) : {result.head_hash}")
    print(f"  • Anchor Status    : {'VERIFIED' if result.is_anchored else 'UNANCHORED'}")

    # 2. Replay audit if requested
    if args.replay:
        try:
            replay_params, manifest = extract_manifest_params(args.log_path)
        except ValueError as exc:
            print("!" * 70)
            print(f"[REPLAY AUDIT FAILED] {exc}")
            print("!" * 70)
            sys.exit(2)

        # Check recorded gate engine version against active engine version
        recorded_gate_version = manifest.get("gate_version") or manifest.get("gate_core_version")
        if recorded_gate_version is not None and str(recorded_gate_version) != GATE_CORE_VERSION:
            print(f"[REPLAY NOTICE] Engine version mismatch: log recorded under gate_core {recorded_gate_version}, active engine is {GATE_CORE_VERSION}.")

        # Compare replay parameters against today's live code defaults
        try:
            default_params = get_live_gate_params(lidar_n_expected=replay_params.lidar_n_expected)
            diffs = []
            for f in fields(replay_params):
                val_run = getattr(replay_params, f.name)
                val_def = getattr(default_params, f.name)
                if val_run != val_def:
                    diffs.append(f"{f.name}: run={val_run} vs default={val_def}")
            if diffs:
                print("[REPLAY NOTICE] Run parameters differ from current code defaults:")
                for d in diffs:
                    print(f"  • {d}")
        except Exception:
            pass

        ok, replayed_count, err = replay_log_file(args.log_path, replay_params)
        if ok:
            print(f"[REPLAY AUDIT PASSED] All {replayed_count} control cycles reproduced bit-for-bit through pure core step().")
        else:
            print("!" * 70)
            print(f"[REPLAY AUDIT FAILED] Replay diverged from recorded decision: {err}")
            if recorded_gate_version is not None and str(recorded_gate_version) != GATE_CORE_VERSION:
                print(f"  • Diagnostic: Log was recorded with gate_core {recorded_gate_version}, but replay engine is gate_core {GATE_CORE_VERSION}.")
            print("!" * 70)
            sys.exit(2)

    print("=" * 70)
    sys.exit(0)


if __name__ == "__main__":
    main()
