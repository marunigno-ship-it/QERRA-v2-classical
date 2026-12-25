# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Standalone verification tests for Choice B clamp_cause logging and replay rules
(gate_core >= 0.7 vs legacy <= 0.6). Standard library only.

Run from the repository root:
    python -m unittest tests.test_verify_clamp_cause -v
"""
from __future__ import annotations

from dataclasses import asdict
import json
import os
import subprocess
import sys
import tempfile
import unittest

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from gate.gate_core import (
    CLAMP_CAUSE_AR2_REVERSE,
    CLAMP_CAUSE_W_MAX_SPEED,
    Event,
    GateInputs,
    GateParams,
    Proposal,
    Reason,
    RESET_SOURCE_OPERATOR,
    initial_state,
    step,
)
from gate.gate_log import (
    GENESIS_HASH,
    GateLogger,
    compute_record_hash,
    serialize_canonical,
)
from verify_log import _clamp_cause_required, replay_log_file, verify_log_file

N = 5
DT = 32_000
FAR = [5.0] * N
NEAR = [0.2] * N
W_CRUISE = 2_000_000


def _make_params() -> GateParams:
    return GateParams(
        lidar_n_expected=N,
        dt_us=DT,
        t_watch_us=150_000,
        proposer_period_us=33_000,
        lidar_period_us=32_000,
        t_stale_us=96_000,
        t_dwell_us=1_000_000,
        max_tick_gap_us=64_000,
        wheel_radius_mm=98,
        w_min_urad_s=0,
        w_max_urad_s=3_000_000,
        a_design_mmps2=500,
        margin_mm=300,
        min_raw_lidar_returns=5,
        t_react_us=32_000,
    )


def _write_lifecycle_log(
    filepath: str,
    params: GateParams,
    *,
    gate_version: str = "0.7",
    include_clamp_cause: bool = True,
    manifest_has_gate_version: bool = True,
    run_id: str = "TEST_CLAMP_CAUSE_LIFECYCLE",
) -> int:
    """
    Writes a 42-tick hash-chained lifecycle log:
      0..32  dwell -> AWAITING_RESET
      33     operator reset -> RUN (no clamp)
      34     cruise (2e6, 2e6) -> no clamp
      35     overspeed (4e6, 2e6) -> CLAMPED / w_max_speed
      36     left reverse (-5e5, 1.5e6) -> CLAMPED / ar2_reverse
      37     right reverse (1.5e6, -5e5) -> CLAMPED / ar2_reverse
      38     reverse + overspeed (-5e5, 4.5e6) -> CLAMPED / ar2_reverse
      39     proposal_invalid=True -> inhibited (0, 0), no clamp
      40     cruise (2e6, 2e6) -> recovers, no clamp
      41     obstacle + reverse -> TRIP_OBSTACLE, no clamp
    """
    manifest = {"params": asdict(params), "run_id": run_id}
    if manifest_has_gate_version:
        manifest["gate_version"] = gate_version

    state = initial_state()
    t0 = 1_000_000
    seq = 0
    total = 42

    with GateLogger(
        filepath,
        run_id=run_id,
        gate_version=gate_version,
        manifest=manifest,
    ) as logger:
        for tick in range(total):
            now = t0 + tick * params.dt_us
            ranges = FAR
            reset = None
            proposal_invalid = False
            proposal = None

            if tick <= 32:
                proposal = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=W_CRUISE, right_urad_s=W_CRUISE)
                seq += 1
            elif tick == 33:
                proposal = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=W_CRUISE, right_urad_s=W_CRUISE)
                reset = RESET_SOURCE_OPERATOR
                seq += 1
            elif tick == 34:
                proposal = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=W_CRUISE, right_urad_s=W_CRUISE)
                seq += 1
            elif tick == 35:
                proposal = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=4_000_000, right_urad_s=2_000_000)
                seq += 1
            elif tick == 36:
                proposal = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=-500_000, right_urad_s=1_500_000)
                seq += 1
            elif tick == 37:
                proposal = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=1_500_000, right_urad_s=-500_000)
                seq += 1
            elif tick == 38:
                proposal = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=-500_000, right_urad_s=4_500_000)
                seq += 1
            elif tick == 39:
                proposal = None
                proposal_invalid = True
            elif tick == 40:
                proposal = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=W_CRUISE, right_urad_s=W_CRUISE)
                seq += 1
            elif tick == 41:
                proposal = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=-1_000_000, right_urad_s=1_000_000)
                ranges = NEAR
                seq += 1

            inp = GateInputs(
                sim_time_us=now,
                proposal=proposal,
                ranges_m=ranges,
                lidar_stamp_us=now,
                reset_source=reset,
                log_write_failed=False,
                raw_valid_points=N,
                proposal_invalid=proposal_invalid,
            )
            res = step(state, params, inp)
            state = res.state
            rec = dict(res.record)
            if not include_clamp_cause:
                rec.pop("clamp_cause", None)
            logger.append(rec, wall_ns=1_000_000 + tick * 1_000)

    return total


def _rewrite_rechained(filepath: str, mutator) -> str:
    """Rewrites JSONL after mutator(idx, rec_without_hash) with a valid SHA-256 chain (LF)."""
    with open(filepath, "r", encoding="utf-8") as f:
        records = [json.loads(line) for line in f if line.strip()]

    prev_hash = GENESIS_HASH
    out_lines = []
    for idx, rec in enumerate(records):
        rec.pop("hash", None)
        mutator(idx, rec)
        rec["prev_hash"] = prev_hash
        canonical = serialize_canonical(rec)
        rec_hash = compute_record_hash(prev_hash, canonical)
        rec["hash"] = rec_hash
        out_lines.append(
            json.dumps(
                rec,
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            ).encode("utf-8")
            + b"\n"
        )
        prev_hash = rec_hash

    with open(filepath, "wb") as f:
        f.writelines(out_lines)
    return prev_hash


class TestClampCauseVersionParser(unittest.TestCase):
    """D3: only valid dotted ASCII numeric versions < (0, 7) are legacy; all else is strict."""

    def test_legacy_versions_are_optional(self):
        for ver in ("0.2", "0.3", "0.4", "0.5", "0.6", "0.6.9", " 0.6 "):
            with self.subTest(version=ver):
                self.assertFalse(_clamp_cause_required(ver))

    def test_v07_and_newer_versions_are_required(self):
        for ver in ("0.7", "0.7.0", "0.8", "0.10", "1.0", "2.0.1", " 0.7 "):
            with self.subTest(version=ver):
                self.assertTrue(_clamp_cause_required(ver))

    def test_missing_and_unparseable_versions_are_strict(self):
        bad_versions = (
            None,
            "",
            "   ",
            "0",
            "1",
            "abc",
            "0.7a",
            "-0.6",
            "0.-1",
            "0.",
            ".6",
            "0..6",
            0.6,
            0,
            True,
            False,
            ["0.6"],
            {"v": "0.6"},
            "\u0966.\u096c",  # non-ASCII Devanagari digits for 0.6
        )
        for ver in bad_versions:
            with self.subTest(version=ver):
                self.assertTrue(_clamp_cause_required(ver))


class TestClampCauseReplayVerification(unittest.TestCase):
    """Verifies replay enforcement, tamper rejection, downgrade blocking, and legacy replay."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.log_path = os.path.join(self.temp_dir.name, "gate_audit.jsonl")
        self.params = _make_params()

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_new_v07_log_records_expected_values_and_replays(self):
        total = _write_lifecycle_log(self.log_path, self.params, gate_version="0.7", include_clamp_cause=True)
        self.assertTrue(verify_log_file(self.log_path).is_valid)

        with open(self.log_path, "r", encoding="utf-8") as f:
            recs = [json.loads(line) for line in f if line.strip()]

        self.assertEqual(len(recs), total)
        expected = {
            33: (Reason.RESET_ACCEPTED, False, None),
            34: (Reason.PASS, False, None),
            35: (Reason.PASS, True, CLAMP_CAUSE_W_MAX_SPEED),
            36: (Reason.PASS, True, CLAMP_CAUSE_AR2_REVERSE),
            37: (Reason.PASS, True, CLAMP_CAUSE_AR2_REVERSE),
            38: (Reason.PASS, True, CLAMP_CAUSE_AR2_REVERSE),
            39: (Reason.PASS, False, None),
            40: (Reason.PASS, False, None),
            41: (Reason.TRIP_OBSTACLE, False, None),
        }
        for idx, (exp_reason, exp_clamped, exp_cause) in expected.items():
            with self.subTest(seq=idx):
                rec = recs[idx]
                self.assertIn("clamp_cause", rec)
                self.assertEqual(rec["reason"], exp_reason)
                self.assertEqual(Event.CLAMPED in rec["events"], exp_clamped)
                self.assertEqual(rec["clamp_cause"], exp_cause)

        ok, count, err = replay_log_file(self.log_path, self.params)
        self.assertTrue(ok, err)
        self.assertEqual(count, total)

    def test_tampered_clamp_cause_rechained_fails_replay(self):
        cases = [
            ("ar2_to_w_max", 36, CLAMP_CAUSE_W_MAX_SPEED),
            ("w_max_to_none", 35, None),
            ("none_to_ar2", 34, CLAMP_CAUSE_AR2_REVERSE),
        ]
        for name, target_seq, fake_cause in cases:
            with self.subTest(case=name):
                path = os.path.join(self.temp_dir.name, f"{name}.jsonl")
                _write_lifecycle_log(path, self.params, gate_version="0.7", include_clamp_cause=True)

                def _mutate(idx, rec, t=target_seq, c=fake_cause):
                    if idx == t:
                        rec["clamp_cause"] = c

                _rewrite_rechained(path, _mutate)
                # Hash chain itself is valid; replay must catch the tampered clamp_cause
                self.assertTrue(verify_log_file(path).is_valid)
                ok, failed_idx, err = replay_log_file(path, self.params)
                self.assertFalse(ok)
                self.assertEqual(failed_idx, target_seq)
                self.assertIn("clamp_cause mismatch", err)

    def test_tampered_clamp_cause_on_legacy_06_log_fails_replay_when_present(self):
        _write_lifecycle_log(self.log_path, self.params, gate_version="0.6", include_clamp_cause=True)

        def _mutate(idx, rec):
            if idx == 35:
                rec["clamp_cause"] = CLAMP_CAUSE_AR2_REVERSE

        _rewrite_rechained(self.log_path, _mutate)
        self.assertTrue(verify_log_file(self.log_path).is_valid)
        ok, failed_idx, err = replay_log_file(self.log_path, self.params)
        self.assertFalse(ok)
        self.assertEqual(failed_idx, 35)
        self.assertIn("clamp_cause mismatch", err)

    def test_v07_log_missing_clamp_cause_fails_replay_on_clamped_and_unclamped_ticks(self):
        for name, target_seq in (("missing_on_clamped", 35), ("missing_on_none", 34)):
            with self.subTest(case=name):
                path = os.path.join(self.temp_dir.name, f"{name}.jsonl")
                _write_lifecycle_log(path, self.params, gate_version="0.7", include_clamp_cause=True)

                def _drop(idx, rec, t=target_seq):
                    if idx == t:
                        rec.pop("clamp_cause", None)

                _rewrite_rechained(path, _drop)
                self.assertTrue(verify_log_file(path).is_valid)
                ok, failed_idx, err = replay_log_file(path, self.params)
                self.assertFalse(ok)
                self.assertEqual(failed_idx, target_seq)
                self.assertIn("Missing required 'clamp_cause'", err)

    def test_version_downgrade_forgery_from_v07_manifest_to_v06_record_fails_replay(self):
        _write_lifecycle_log(self.log_path, self.params, gate_version="0.7", include_clamp_cause=True)

        def _downgrade(idx, rec):
            if idx == 35:
                rec["gate_version"] = "0.6"
                rec.pop("clamp_cause", None)

        _rewrite_rechained(self.log_path, _downgrade)
        self.assertTrue(verify_log_file(self.log_path).is_valid)
        ok, failed_idx, err = replay_log_file(self.log_path, self.params)
        self.assertFalse(ok)
        self.assertEqual(failed_idx, 35)
        self.assertIn("Missing required 'clamp_cause'", err)

    def test_missing_or_unparseable_gate_version_with_missing_clamp_cause_fails_strict(self):
        cases = [
            ("empty_version", lambda idx, rec: rec.__setitem__("gate_version", "") if idx == 35 else None),
            ("bad_version", lambda idx, rec: rec.__setitem__("gate_version", "bad") if idx == 35 else None),
            ("deleted_version", lambda idx, rec: rec.pop("gate_version", None) if idx == 35 else None),
        ]
        for name, extra in cases:
            with self.subTest(case=name):
                path = os.path.join(self.temp_dir.name, f"{name}.jsonl")
                _write_lifecycle_log(
                    path,
                    self.params,
                    gate_version="0.6",
                    include_clamp_cause=False,
                    manifest_has_gate_version=False,
                )

                def _mutate(idx, rec, fn=extra):
                    fn(idx, rec)

                _rewrite_rechained(path, _mutate)
                self.assertTrue(verify_log_file(path).is_valid)
                ok, failed_idx, err = replay_log_file(path, self.params)
                self.assertFalse(ok)
                self.assertEqual(failed_idx, 35)
                self.assertIn("Missing required 'clamp_cause'", err)

    def test_legacy_06_and_03_logs_with_clamped_and_no_clamp_cause_still_pass(self):
        for ver in ("0.6", "0.3"):
            with self.subTest(version=ver):
                path = os.path.join(self.temp_dir.name, f"legacy_{ver}.jsonl")
                total = _write_lifecycle_log(
                    path,
                    self.params,
                    gate_version=ver,
                    include_clamp_cause=False,
                )
                with open(path, "r", encoding="utf-8") as f:
                    recs = [json.loads(line) for line in f if line.strip()]
                self.assertIn(Event.CLAMPED, recs[35]["events"])
                self.assertIn(Event.CLAMPED, recs[36]["events"])
                self.assertNotIn("clamp_cause", recs[35])
                self.assertNotIn("clamp_cause", recs[36])

                self.assertTrue(verify_log_file(path).is_valid)
                ok, count, err = replay_log_file(path, self.params)
                self.assertTrue(ok, err)
                self.assertEqual(count, total)


class TestVerifyLogCliClampCause(unittest.TestCase):
    """End-to-end subprocess checks against verify_log.py --replay exit codes."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.params = _make_params()
        self.verify_script = os.path.join(PROJECT_ROOT, "verify_log.py")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _run_cli(self, log_path: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, self.verify_script, log_path, "--replay"],
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )

    def test_cli_v07_clean_passes_exit_0(self):
        path = os.path.join(self.temp_dir.name, "v07_clean.jsonl")
        _write_lifecycle_log(path, self.params, gate_version="0.7", include_clamp_cause=True)
        res = self._run_cli(path)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("[REPLAY AUDIT PASSED]", res.stdout)
        self.assertNotIn("Engine version mismatch", res.stdout)

    def test_cli_v07_missing_clamp_cause_fails_exit_2(self):
        path = os.path.join(self.temp_dir.name, "v07_missing.jsonl")
        _write_lifecycle_log(path, self.params, gate_version="0.7", include_clamp_cause=True)
        _rewrite_rechained(path, lambda idx, rec: rec.pop("clamp_cause", None) if idx == 35 else None)
        res = self._run_cli(path)
        self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
        self.assertIn("[REPLAY AUDIT FAILED]", res.stdout)
        self.assertIn("Missing required 'clamp_cause'", res.stdout)

    def test_cli_legacy_06_passes_exit_0_with_version_notice(self):
        path = os.path.join(self.temp_dir.name, "v06_legacy.jsonl")
        _write_lifecycle_log(path, self.params, gate_version="0.6", include_clamp_cause=False)
        res = self._run_cli(path)
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        self.assertIn("[REPLAY NOTICE] Engine version mismatch", res.stdout)
        self.assertIn("[REPLAY AUDIT PASSED]", res.stdout)


if __name__ == "__main__":
    unittest.main()
