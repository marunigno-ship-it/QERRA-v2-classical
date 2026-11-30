# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Standard-library verification test for manifest-driven replay and tamper-evidence.
Zero external dependencies (runs in pure Python without pytest).
"""
from __future__ import annotations

from dataclasses import asdict
import json
import os
from pathlib import Path
import sys
import tempfile

# Ensure repository root is on sys.path portably
PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from gate.gate_core import GateInputs, GateParams, initial_state, step
from gate.gate_log import GateLogger
from verify_log import extract_manifest_params, replay_log_file, verify_log_file


def test_replay_non_default_parameters(tmp_path: Path):
    """Proves replay reproduces decisions using non-default manifest parameters."""
    log_path = str(tmp_path / "custom_audit.jsonl")
    custom_params = GateParams(
        lidar_n_expected=10,
        margin_mm=450,
        a_design_mmps2=750,
        t_react_us=40_000,
    )
    manifest = {
        "gate_version": "0.3",
        "params": asdict(custom_params),
        "run_id": "TEST_NON_DEFAULT",
    }

    logger = GateLogger(log_path, run_id="TEST_NON_DEFAULT", gate_version="0.3", manifest=manifest)
    state = initial_state()

    inp1 = GateInputs(sim_time_us=32_000, ranges_m=[float("inf")] * 10, raw_valid_points=10)
    res1 = step(state, custom_params, inp1)
    logger.append(res1.record, wall_ns=1000)

    inp2 = GateInputs(sim_time_us=64_000, ranges_m=[float("inf")] * 10, raw_valid_points=10)
    res2 = step(res1.state, custom_params, inp2)
    logger.append(res2.record, wall_ns=2000)
    logger.close()

    extracted_params, _ = extract_manifest_params(log_path)
    assert extracted_params.margin_mm == 450, f"Expected 450, got {extracted_params.margin_mm}"
    assert extracted_params.a_design_mmps2 == 750, f"Expected 750, got {extracted_params.a_design_mmps2}"
    assert extracted_params.t_react_us == 40_000, f"Expected 40000, got {extracted_params.t_react_us}"

    ok, replayed_count, err = replay_log_file(log_path, extracted_params)
    assert ok is True, f"Replay failed: {err}"
    assert replayed_count == 2, f"Expected 2 replayed, got {replayed_count}"
    assert err == "", f"Unexpected error: {err}"
    print("  [PASS] Test 1: Non-default parameter replay succeeded bit-for-bit.")


def test_tampered_manifest_param_fails_audit(tmp_path: Path):
    """Proves editing one manifest parameter in Record 0 fails cryptographic audit."""
    log_path = str(tmp_path / "tampered_audit.jsonl")
    params = GateParams(lidar_n_expected=5)
    manifest = {"gate_version": "0.3", "params": asdict(params), "run_id": "TEST_TAMPER"}

    logger = GateLogger(log_path, run_id="TEST_TAMPER", gate_version="0.3", manifest=manifest)
    inp = GateInputs(sim_time_us=32_000, ranges_m=[float("inf")] * 5, raw_valid_points=5)
    res = step(initial_state(), params, inp)
    logger.append(res.record, wall_ns=1000)
    logger.close()

    with open(log_path, "r", encoding="utf-8") as f:
        line = f.readline()
    data = json.loads(line)
    data["manifest"]["params"]["margin_mm"] = 999  # Tampered!

    with open(log_path, "wb") as f:
        f.write(json.dumps(data, separators=(",", ":")).encode("utf-8") + b"\n")

    audit_result = verify_log_file(log_path)
    assert audit_result.is_valid is False, "Audit should have failed on tampered manifest parameter"
    assert "Tampering detected!" in audit_result.error_message, f"Unexpected message: {audit_result.error_message}"
    print("  [PASS] Test 2: Tampered manifest parameter caught by cryptographic audit.")


def test_missing_manifest_rejected_by_replay(tmp_path: Path):
    """Proves replay fails with clear message if Record 0 has no manifest."""
    log_path = str(tmp_path / "legacy_audit.jsonl")
    legacy_record = {
        "seq": 0,
        "sim_time_us": 32000,
        "state": "TRIPPED",
        "reason": "TRIP_PROPOSER_DEAD",
        "prev_hash": "0" * 64,
        "hash": "abcd",
    }
    with open(log_path, "w", encoding="utf-8") as f:
        f.write(json.dumps(legacy_record) + "\n")

    raised = False
    try:
        extract_manifest_params(log_path)
    except ValueError as e:
        raised = True
        assert "does not contain a 'manifest' object" in str(e), f"Unexpected message: {e}"

    assert raised, "extract_manifest_params should have raised ValueError on missing manifest"
    print("  [PASS] Test 3: Missing manifest rejected with clear error.")


def main():
    print("=" * 65)
    print("Running Standalone Manifest Replay & Audit Tests")
    print("=" * 65)
    with tempfile.TemporaryDirectory() as tmp_dir:
        tmp_path = Path(tmp_dir)
        test_replay_non_default_parameters(tmp_path)
        test_tampered_manifest_param_fails_audit(tmp_path)
        test_missing_manifest_rejected_by_replay(tmp_path)
    print("=" * 65)
    print("ALL 3 TESTS PASSED (Pure Standard Library - Zero Dependencies)")
    print("=" * 65)


if __name__ == "__main__":
    main()
