# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Unit tests for gate/gate_log.py and verify_log.py (SAFETY_CONCEPT.md v0.1).
Covers: T-13 (Log mutation tests: edits, deletion, insertion, reorder, CRLF, truncation),
        T-14 (Log write failure trip & latch),
        F5 (obstacle_breach persistence, fsync crash resilience, deterministic replay inputs),
        V8 (Harness manifest capture and persistence).
Standard library only.
"""
import json
import math
import os
import tempfile
import unittest

from gate.gate_core import (
    GateInputs, GateParams, Mode, Proposal, Reason, RESET_SOURCE_OPERATOR,
    initial_state, step,
)
from gate.gate_log import (
    GateLogger,
    capture_harness_manifest,
    reconstruct_inputs,
    resolve_unique_log_path,
    write_run_manifest,
)
from verify_log import replay_log_file, verify_log_file


class TestGateLogMutation(unittest.TestCase):
    """T-13: Mutation tests on audit log. Proves any tampering is detected."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.log_path = os.path.join(self.temp_dir.name, "test_audit.jsonl")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _generate_clean_log(self, count: int = 5) -> tuple[int, str]:
        """Generates a valid, clean log with `count` records."""
        final_seq = 0
        final_hash = ""
        with GateLogger(self.log_path, run_id="RUN_TEST_001") as logger:
            for i in range(count):
                fake_record = {
                    "sim_time_us": 1_000_000 + i * 32_000,
                    "state": "RUN",
                    "reason": "PASS",
                    "events": [],
                    "proposal_seq": i,
                    "proposal_age_us": 10_000,
                    "lidar_valid": True,
                    "lidar_min_mm": 2500,
                    "d_stop_mm": 350,
                    "obstacle_breach": False,
                    "hsr_status": "CLEAR",
                    "cmd_left_urad_s": 2_000_000,
                    "cmd_right_urad_s": 2_000_000,
                }
                _, final_hash = logger.append(fake_record, wall_ns=1000 + i * 100)
                final_seq = i
        return final_seq, final_hash

    def test_clean_log_verifies_successfully(self):
        head_seq, head_hash = self._generate_clean_log(5)
        res = verify_log_file(self.log_path, expected_head_seq=head_seq, expected_head_hash=head_hash)
        self.assertTrue(res.is_valid)
        self.assertEqual(res.total_records, 5)
        self.assertEqual(res.head_hash, head_hash)

    def test_mutation_field_edit_detected(self):
        self._generate_clean_log(5)
        with open(self.log_path, "rb") as f:
            lines = f.readlines()

        # Mutate line 2: change cmd_left_urad_s
        lines[2] = lines[2].replace(b"2000000", b"3000000", 1)

        with open(self.log_path, "wb") as f:
            f.writelines(lines)

        res = verify_log_file(self.log_path)
        self.assertFalse(res.is_valid)
        self.assertIn("Tampering detected", res.error_message)

    def test_mutation_line_deletion_detected(self):
        self._generate_clean_log(5)
        with open(self.log_path, "rb") as f:
            lines = f.readlines()

        # Delete line 2 (seq=2)
        del lines[2]

        with open(self.log_path, "wb") as f:
            f.writelines(lines)

        res = verify_log_file(self.log_path)
        self.assertFalse(res.is_valid)
        self.assertIn("Sequence mismatch", res.error_message)

    def test_mutation_line_insertion_detected(self):
        self._generate_clean_log(5)
        with open(self.log_path, "rb") as f:
            lines = f.readlines()

        # Duplicate line 1 (insert extra line)
        lines.insert(2, lines[1])

        with open(self.log_path, "wb") as f:
            f.writelines(lines)

        res = verify_log_file(self.log_path)
        self.assertFalse(res.is_valid)
        self.assertIn("Sequence mismatch", res.error_message)

    def test_mutation_line_reorder_detected(self):
        self._generate_clean_log(5)
        with open(self.log_path, "rb") as f:
            lines = f.readlines()

        # Swap line 1 and line 2
        lines[1], lines[2] = lines[2], lines[1]

        with open(self.log_path, "wb") as f:
            f.writelines(lines)

        res = verify_log_file(self.log_path)
        self.assertFalse(res.is_valid)
        self.assertIn("Sequence mismatch", res.error_message)

    def test_mutation_crlf_detected(self):
        self._generate_clean_log(5)
        with open(self.log_path, "rb") as f:
            content = f.read()

        # Convert LF to Windows CRLF (\r\n)
        content_crlf = content.replace(b"\n", b"\r\n")

        with open(self.log_path, "wb") as f:
            f.write(content_crlf)

        res = verify_log_file(self.log_path)
        self.assertFalse(res.is_valid)
        self.assertIn("CRLF", res.error_message)

    def test_truncation_detected_against_anchor(self):
        head_seq, head_hash = self._generate_clean_log(5)
        with open(self.log_path, "rb") as f:
            lines = f.readlines()

        # Cut off the last line (lines now 0..3 instead of 0..4)
        del lines[-1]

        with open(self.log_path, "wb") as f:
            f.writelines(lines)

        # Without anchor, remaining lines are internally valid
        res_no_anchor = verify_log_file(self.log_path)
        self.assertTrue(res_no_anchor.is_valid)

        # With anchor, truncation is caught immediately!
        res_anchored = verify_log_file(self.log_path, expected_head_seq=head_seq, expected_head_hash=head_hash)
        self.assertFalse(res_anchored.is_valid)
        self.assertIn("Truncation detected", res_anchored.error_message)

    def test_time_regression_detected(self):
        self._generate_clean_log(3)
        with open(self.log_path, "rb") as f:
            lines = f.readlines()

        # Mutate sim_time_us on line 1 to make it regress
        lines[1] = lines[1].replace(b"1032000", b"999000")

        with open(self.log_path, "wb") as f:
            f.writelines(lines)

        res = verify_log_file(self.log_path)
        self.assertFalse(res.is_valid)
        self.assertIn("Time anomaly", res.error_message)


class TestT14LogWriteFailure(unittest.TestCase):
    """T-14: Log write failure trips the gate and latches fail-closed."""

    def test_log_write_failure_trips_and_latches(self):
        params = GateParams(lidar_n_expected=5)
        state = initial_state()

        # Tick with log_write_failed=True
        inp = GateInputs(
            sim_time_us=1_000_000,
            ranges_m=[5.0] * 5,
            lidar_stamp_us=1_000_000,
            log_write_failed=True,
        )
        res = step(state, params, inp)

        self.assertEqual(res.reason, Reason.TRIP_LOG_FAILURE)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
        self.assertEqual(res.state.mode, Mode.TRIPPED)


class TestF5RecorderDefects(unittest.TestCase):
    """F5 defect reproductions: missing obstacle_breach, missing fsync, deterministic replay, manifest."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.log_path = os.path.join(self.temp_dir.name, "test_f5_audit.jsonl")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_obstacle_breach_written_to_log(self):
        """F5 defect: obstacle_breach is documented in schema but gate_log.py omits it from disk."""
        with GateLogger(self.log_path, run_id="RUN_F5_BREACH") as logger:
            fake_record = {
                "sim_time_us": 1_000_000,
                "state": "TRIPPED",
                "reason": "TRIP_OBSTACLE",
                "events": [],
                "proposal_seq": 1,
                "proposal_age_us": 10_000,
                "lidar_valid": True,
                "lidar_min_mm": 250,
                "d_stop_mm": 350,
                "obstacle_breach": True,
                "hsr_status": None,
                "cmd_left_urad_s": 0,
                "cmd_right_urad_s": 0,
            }
            logger.append(fake_record, wall_ns=1000)

        with open(self.log_path, "r", encoding="utf-8") as f:
            line_data = json.loads(f.readline())

        self.assertIn("obstacle_breach", line_data, "F5 defect: obstacle_breach omitted by GateLogger.append")
        self.assertTrue(line_data["obstacle_breach"])

    def test_fsync_called_on_append(self):
        """F5 defect: append() flushes Python buffer but omits os.fsync, risking crash data loss."""
        fsync_called = []
        real_fsync = os.fsync
        try:
            def mock_fsync(fd):
                fsync_called.append(fd)

            os.fsync = mock_fsync
            with GateLogger(self.log_path, run_id="RUN_F5_FSYNC") as logger:
                fake_record = {
                    "sim_time_us": 1_000_000,
                    "state": "RUN",
                    "reason": "PASS",
                    "events": [],
                    "proposal_seq": 1,
                    "proposal_age_us": 10_000,
                    "lidar_valid": True,
                    "lidar_min_mm": 2500,
                    "d_stop_mm": 350,
                    "obstacle_breach": False,
                    "hsr_status": None,
                    "cmd_left_urad_s": 2_000_000,
                    "cmd_right_urad_s": 2_000_000,
                }
                logger.append(fake_record, wall_ns=1000)
                self.assertTrue(fsync_called, "F5 defect: os.fsync was never called after log write")
        finally:
            os.fsync = real_fsync

    def test_inputs_logged_for_deterministic_replay(self):
        """F5 defect: inputs are not logged, so offline replay cannot verify step()."""
        with GateLogger(self.log_path, run_id="RUN_F5_REPLAY") as logger:
            fake_record = {
                "sim_time_us": 1_000_000,
                "state": "RUN",
                "reason": "PASS",
                "events": [],
                "proposal_seq": 1,
                "proposal_age_us": 10_000,
                "lidar_valid": True,
                "lidar_min_mm": 2500,
                "d_stop_mm": 350,
                "obstacle_breach": False,
                "hsr_status": None,
                "cmd_left_urad_s": 2_000_000,
                "cmd_right_urad_s": 2_000_000,
                "inputs": {
                    "raw_valid_points": 500,
                    "lidar_stamp_us": 1_000_000,
                    "reset_source": None,
                    "log_write_failed": False,
                },
            }
            logger.append(fake_record, wall_ns=1000)

        with open(self.log_path, "r", encoding="utf-8") as f:
            line_data = json.loads(f.readline())

        self.assertIn("inputs", line_data, "F5 defect: inputs omitted from log; cannot replay pure core")

    def test_deterministic_replay_through_step_matches_outputs(self):
        """
        Generates a 40-tick multi-phase lifecycle run (dwell, reset, cruise, obstacle trip, latch),
        logs all ticks to disk, replays every tick from the log through step(),
        and verifies exact bit-for-bit output match.
        """
        params = GateParams(
            lidar_n_expected=5,
            dt_us=32_000,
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

        state = initial_state()
        t0 = 1_000_000

        with GateLogger(self.log_path, run_id="RUN_REPLAY_VERIFIED") as logger:
            for tick in range(40):
                now = t0 + tick * params.dt_us

                reset = RESET_SOURCE_OPERATOR if tick == 32 else None
                ranges = [5.0, math.inf, 5.0, 5.0, 5.0]
                if tick >= 35:
                    ranges = [0.2] * 5  # obstacle breach at tick 35

                proposal = Proposal(seq=tick, sim_stamp_us=now, left_urad_s=2_000_000, right_urad_s=2_000_000)

                inp = GateInputs(
                    sim_time_us=now,
                    proposal=proposal,
                    ranges_m=ranges,
                    lidar_stamp_us=now,
                    reset_source=reset,
                    log_write_failed=False,
                    raw_valid_points=5,
                )

                res = step(state, params, inp)
                state = res.state
                logger.append(res.record, wall_ns=100_000 + tick * 1_000)

        # Deterministic replay using verify_log.replay_log_file
        ok, count, err = replay_log_file(self.log_path, params)
        self.assertTrue(ok, f"Deterministic replay failed: {err}")
        self.assertEqual(count, 40)

    def test_deterministic_replay_detects_execution_divergence_on_tampered_inputs(self):
        """Proves that tampering with logged inputs causes replay to fail with a mismatch."""
        params = GateParams(lidar_n_expected=5)
        state = initial_state()

        with GateLogger(self.log_path, run_id="RUN_REPLAY_TAMPER") as logger:
            for tick in range(5):
                now = 1_000_000 + tick * 32_000
                inp = GateInputs(
                    sim_time_us=now,
                    ranges_m=[5.0] * 5,
                    lidar_stamp_us=now,
                    raw_valid_points=5,
                )
                res = step(state, params, inp)
                state = res.state
                logger.append(res.record, wall_ns=100_000 + tick * 1_000)

        # Tamper with inputs in line 3 on disk: change range to 0.1 m
        with open(self.log_path, "r", encoding="utf-8") as f:
            lines = [json.loads(line) for line in f]

        lines[3]["inputs"]["ranges_m"] = [0.1] * 5  # tamper inputs to create hazard

        with open(self.log_path, "w", encoding="utf-8", newline="\n") as f:
            for line in lines:
                f.write(json.dumps(line) + "\n")

        ok, count, err = replay_log_file(self.log_path, params)
        self.assertFalse(ok)
        self.assertIn("mismatch", err.lower())

    def test_proposal_invalid_logged_and_replayed_bit_for_bit(self):
        """
        Phase 1: Verifies that proposal_invalid=True inhibition, inter-tick silence,
        and automatic recovery are logged accurately and reproduced bit-for-bit by replay_log_file().
        """
        params = GateParams(
            lidar_n_expected=5,
            dt_us=32_000,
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

        state = initial_state()
        t0 = 1_000_000
        ranges = [5.0] * 5
        seq = 0

        with GateLogger(self.log_path, run_id="RUN_REPLAY_INHIBITION") as logger:
            # 1. Satisfy 1.0 s dwell (ticks 0..32 -> 1,024,000 us >= 1,000,000 us)
            for tick in range(33):
                now = t0 + tick * params.dt_us
                prop = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=2_000_000, right_urad_s=2_000_000)
                inp = GateInputs(
                    sim_time_us=now,
                    proposal=prop,
                    ranges_m=ranges,
                    lidar_stamp_us=now,
                    raw_valid_points=5,
                )
                res = step(state, params, inp)
                state = res.state
                logger.append(res.record, wall_ns=100_000 + tick * 1_000)
                seq += 1

            self.assertEqual(state.mode, Mode.AWAITING_RESET)

            # 2. Operator reset at tick 33 -> enters RUN
            now = t0 + 33 * params.dt_us
            prop = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=2_000_000, right_urad_s=2_000_000)
            res_rst = step(state, params, GateInputs(
                sim_time_us=now, proposal=prop, ranges_m=ranges, lidar_stamp_us=now,
                reset_source=RESET_SOURCE_OPERATOR, raw_valid_points=5,
            ))
            state = res_rst.state
            logger.append(res_rst.record, wall_ns=100_000 + 33 * 1_000)
            seq += 1
            self.assertEqual(state.mode, Mode.RUN)

            # 3. Cruise tick 34 -> moves at 2_000_000 urad/s
            now = t0 + 34 * params.dt_us
            prop = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=2_000_000, right_urad_s=2_000_000)
            res_cruise = step(state, params, GateInputs(
                sim_time_us=now, proposal=prop, ranges_m=ranges, lidar_stamp_us=now, raw_valid_points=5,
            ))
            state = res_cruise.state
            logger.append(res_cruise.record, wall_ns=100_000 + 34 * 1_000)
            seq += 1
            self.assertEqual((res_cruise.cmd_left_urad_s, res_cruise.cmd_right_urad_s), (2_000_000, 2_000_000))

            # 4. Tick 35: proposal_invalid=True -> immediately inhibited to (0, 0), mode stays RUN
            now = t0 + 35 * params.dt_us
            res_inh = step(state, params, GateInputs(
                sim_time_us=now, proposal=None, ranges_m=ranges, lidar_stamp_us=now,
                raw_valid_points=5, proposal_invalid=True,
            ))
            state = res_inh.state
            logger.append(res_inh.record, wall_ns=100_000 + 35 * 1_000)
            self.assertEqual(state.mode, Mode.RUN)
            self.assertEqual((res_inh.cmd_left_urad_s, res_inh.cmd_right_urad_s), (0, 0))
            self.assertIn("MSG_REJECTED_INVALID", res_inh.events)

            # 5. Tick 36: inter-tick silence -> stays inhibited at (0, 0)
            now = t0 + 36 * params.dt_us
            res_sil = step(state, params, GateInputs(
                sim_time_us=now, proposal=None, ranges_m=ranges, lidar_stamp_us=now,
                raw_valid_points=5, proposal_invalid=False,
            ))
            state = res_sil.state
            logger.append(res_sil.record, wall_ns=100_000 + 36 * 1_000)
            self.assertEqual((res_sil.cmd_left_urad_s, res_sil.cmd_right_urad_s), (0, 0))

            # 6. Tick 37: valid proposal returns -> automatic recovery to (2_000_000, 2_000_000)
            now = t0 + 37 * params.dt_us
            prop = Proposal(seq=seq, sim_stamp_us=now, left_urad_s=2_000_000, right_urad_s=2_000_000)
            res_rec = step(state, params, GateInputs(
                sim_time_us=now, proposal=prop, ranges_m=ranges, lidar_stamp_us=now, raw_valid_points=5,
            ))
            state = res_rec.state
            logger.append(res_rec.record, wall_ns=100_000 + 37 * 1_000)
            self.assertEqual(state.mode, Mode.RUN)
            self.assertEqual((res_rec.cmd_left_urad_s, res_rec.cmd_right_urad_s), (2_000_000, 2_000_000))

        # Verify cryptographic chain and bit-for-bit offline replay
        v = verify_log_file(self.log_path)
        self.assertTrue(v.is_valid, v.error_message)

        ok, count, err = replay_log_file(self.log_path, params)
        self.assertTrue(ok, f"Deterministic replay failed: {err}")
        self.assertEqual(count, 38)

    def test_harness_manifest_capture_and_persistence(self):
        """V8: Injected conditions must be captured in manifest.json and sealed in record 0."""
        mock_env = {
            "QERRA_LIDAR_FAULT": "freeze",
            "QERRA_LIDAR_FAULT_SIM_S": "4.5",
            "QERRA_PROPOSER_FAULT": "hang",
            "QERRA_FAULT_SIM_S": "2.0",
            "QERRA_HANG_MS": "600",
            "QERRA_AUTO_RESET_AT_US": "2500000",
            "QERRA_SMOKE_OBSTACLE": "0",
            "QERRA_SKIP_PROPOSER": "1",
        }
        manifest = capture_harness_manifest(mock_env)
        self.assertEqual(manifest["qerra_lidar_fault"], "freeze")
        self.assertEqual(manifest["qerra_lidar_fault_sim_s"], 4.5)
        self.assertEqual(manifest["qerra_proposer_fault"], "hang")
        self.assertEqual(manifest["qerra_fault_sim_s"], 2.0)
        self.assertEqual(manifest["qerra_hang_ms"], 600)
        self.assertEqual(manifest["qerra_auto_reset_at_us"], 2_500_000)
        self.assertFalse(manifest["qerra_smoke_obstacle"])
        self.assertTrue(manifest["qerra_skip_proposer"])

        # Write manifest file to disk
        manifest_path = write_run_manifest(self.temp_dir.name, manifest)
        self.assertTrue(os.path.isfile(manifest_path))

        with open(manifest_path, "r", encoding="utf-8") as f:
            disk_manifest = json.load(f)
        self.assertEqual(disk_manifest["qerra_lidar_fault"], "freeze")

        # Test inclusion into GateLogger record 0
        with GateLogger(self.log_path, run_id="RUN_MANIFEST_TEST", manifest=manifest) as logger:
            fake_record = {
                "sim_time_us": 1_000_000,
                "state": "TRIPPED",
                "reason": "LATCHED_DWELL",
                "events": [],
                "proposal_seq": None,
                "proposal_age_us": None,
                "lidar_valid": True,
                "lidar_min_mm": 5000,
                "d_stop_mm": 300,
                "obstacle_breach": False,
                "hsr_status": None,
                "cmd_left_urad_s": 0,
                "cmd_right_urad_s": 0,
            }
            logger.append(fake_record, wall_ns=1000)

        with open(self.log_path, "r", encoding="utf-8") as f:
            rec0 = json.loads(f.readline())

        self.assertIn("manifest", rec0)
        self.assertEqual(rec0["manifest"]["qerra_proposer_fault"], "hang")

        # Verify hash chain verifies cleanly with manifest included
        res = verify_log_file(self.log_path)
        self.assertTrue(res.is_valid)


class TestClampCauseLogging(unittest.TestCase):
    """Choice B (gate_core v0.7): clamp_cause written when present, omitted when absent, hashed."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.log_path = os.path.join(self.temp_dir.name, "clamp_cause_audit.jsonl")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _base_record(self, sim_time_us: int) -> dict:
        return {
            "sim_time_us": sim_time_us,
            "state": "RUN",
            "reason": "PASS",
            "events": ["CLAMPED"],
            "proposal_seq": 1,
            "proposal_age_us": 10_000,
            "lidar_valid": True,
            "lidar_min_mm": 2500,
            "d_stop_mm": 350,
            "obstacle_breach": False,
            "hsr_status": None,
            "hsr_age_us": None,
            "cmd_left_urad_s": 0,
            "cmd_right_urad_s": 0,
        }

    def test_clamp_cause_written_when_present_including_none(self):
        with GateLogger(self.log_path, run_id="RUN_CLAMP_PRESENT", gate_version="0.7") as logger:
            rec0 = self._base_record(1_000_000)
            rec0["clamp_cause"] = "ar2_reverse"
            logger.append(rec0, wall_ns=1000)

            rec1 = self._base_record(1_032_000)
            rec1["events"] = []
            rec1["clamp_cause"] = None
            logger.append(rec1, wall_ns=2000)

        with open(self.log_path, "r", encoding="utf-8") as f:
            lines = [json.loads(line) for line in f]

        self.assertIn("clamp_cause", lines[0])
        self.assertEqual(lines[0]["clamp_cause"], "ar2_reverse")
        self.assertIn("clamp_cause", lines[1])
        self.assertIsNone(lines[1]["clamp_cause"])
        self.assertTrue(verify_log_file(self.log_path).is_valid)

    def test_clamp_cause_omitted_when_absent_in_step_record(self):
        with GateLogger(self.log_path, run_id="RUN_CLAMP_ABSENT", gate_version="0.6") as logger:
            logger.append(self._base_record(1_000_000), wall_ns=1000)

        with open(self.log_path, "r", encoding="utf-8") as f:
            rec0 = json.loads(f.readline())

        self.assertNotIn("clamp_cause", rec0)
        self.assertTrue(verify_log_file(self.log_path).is_valid)

    def test_clamp_cause_is_covered_by_hash_chain(self):
        with GateLogger(self.log_path, run_id="RUN_CLAMP_HASH", gate_version="0.7") as logger:
            rec = self._base_record(1_000_000)
            rec["clamp_cause"] = "ar2_reverse"
            logger.append(rec, wall_ns=1000)

        with open(self.log_path, "rb") as f:
            raw = f.read()

        mutated = raw.replace(b'"ar2_reverse"', b'"w_max_speed"', 1)
        self.assertNotEqual(mutated, raw)

        with open(self.log_path, "wb") as f:
            f.write(mutated)

        res = verify_log_file(self.log_path)
        self.assertFalse(res.is_valid)
        self.assertIn("Tampering detected", res.error_message)


class TestFlightLogRestartSafety(unittest.TestCase):
    """Prevents appending seq=0 onto an existing non-empty flight log on restart."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.log_path = os.path.join(self.temp_dir.name, "restart_audit.jsonl")

    def tearDown(self):
        self.temp_dir.cleanup()

    def _sample_record(self) -> dict:
        return {
            "sim_time_us": 1_000_000,
            "state": "RUN",
            "reason": "PASS",
            "events": [],
            "proposal_seq": 1,
            "proposal_age_us": 10_000,
            "lidar_valid": True,
            "lidar_min_mm": 2500,
            "d_stop_mm": 350,
            "obstacle_breach": False,
            "hsr_status": "CLEAR",
            "cmd_left_urad_s": 2_000_000,
            "cmd_right_urad_s": 2_000_000,
        }

    def test_logger_refuses_nonempty_existing_file(self):
        with GateLogger(self.log_path, run_id="RUN_FIRST") as logger:
            for i in range(5):
                rec = self._sample_record()
                rec["sim_time_us"] = 1_000_000 + i * 32_000
                logger.append(rec, wall_ns=1000 + i)

        with self.assertRaises(FileExistsError):
            GateLogger(self.log_path, run_id="RUN_SECOND")

        # Original 5-record log must remain uncorrupted and valid
        res = verify_log_file(self.log_path)
        self.assertTrue(res.is_valid, res.error_message)
        self.assertEqual(res.total_records, 5)
        self.assertEqual(res.last_seq, 4)

    def test_logger_allows_zero_byte_placeholder_file(self):
        with open(self.log_path, "wb"):
            pass
        self.assertEqual(os.path.getsize(self.log_path), 0)

        with GateLogger(self.log_path, run_id="RUN_EMPTY_PLACEHOLDER") as logger:
            logger.append(self._sample_record(), wall_ns=1000)

        res = verify_log_file(self.log_path)
        self.assertTrue(res.is_valid, res.error_message)
        self.assertEqual(res.total_records, 1)

    def test_resolve_unique_log_path_rotates_cleanly(self):
        # Missing file -> returned unchanged
        self.assertEqual(resolve_unique_log_path(self.log_path), self.log_path)

        # Empty file -> returned unchanged
        with open(self.log_path, "wb"):
            pass
        self.assertEqual(resolve_unique_log_path(self.log_path), self.log_path)

        # Non-empty file -> rotates to .1.jsonl
        with GateLogger(self.log_path, run_id="RUN_1") as logger:
            logger.append(self._sample_record(), wall_ns=1000)

        rotated_1 = resolve_unique_log_path(self.log_path)
        expected_1 = os.path.join(self.temp_dir.name, "restart_audit.1.jsonl")
        self.assertEqual(rotated_1, expected_1)

        # Occupy .1.jsonl -> rotates to .2.jsonl
        with GateLogger(rotated_1, run_id="RUN_2") as logger:
            logger.append(self._sample_record(), wall_ns=2000)

        rotated_2 = resolve_unique_log_path(self.log_path)
        expected_2 = os.path.join(self.temp_dir.name, "restart_audit.2.jsonl")
        self.assertEqual(rotated_2, expected_2)


if __name__ == "__main__":
    unittest.main()
