# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""Host-side unit tests for Demo 11 evidence artifacts and independent recomputation."""
from __future__ import annotations

import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gate.gate_config import get_live_gate_params  # noqa: E402
from gate.gate_core import GATE_CORE_VERSION, GateInputs, initial_state, step  # noqa: E402
from gate.gate_log import GateLogger, capture_harness_manifest  # noqa: E402
from tests.demo11.artifacts import (  # noqa: E402
    TRACE_COLUMNS,
    TraceRow,
    VERDICT_FAIL,
    VERDICT_INVALID,
    VERDICT_LIMIT_REPRODUCED,
    VERDICT_PASS,
    collect_env_metadata,
    compute_stats,
    make_trial_verdict,
    read_trace_csv,
    render_summary_txt,
    verify_sha256sums,
    write_json,
    write_sha256sums,
    write_trace_csv,
)
from tests.demo11.recompute import recompute_trial, verify_run_directory  # noqa: E402
from verify_log import verify_log_file  # noqa: E402


class TestDemo11ArtifactsAndRecompute(unittest.TestCase):
    """Pure-stdlib verification of Demo 11 trace formatting, SHA256SUMS, and recompute.py."""

    def test_trace_csv_roundtrip_and_monotonic_sort(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            trace_path = Path(tmp) / "trace.csv"
            rows = [
                TraceRow(t_mono_ns=20_000_000, source="odom", odom_v=0.20),
                TraceRow(t_mono_ns=10_000_000, source="gate_state", gate_state="RUN", reason="PASS"),
            ]
            write_trace_csv(trace_path, rows)

            raw = trace_path.read_bytes()
            self.assertNotIn(b"\r\n", raw, "trace.csv must use binary LF line endings")
            header = raw.decode("utf-8").splitlines()[0].split(",")
            self.assertEqual(tuple(header), TRACE_COLUMNS)

            loaded = read_trace_csv(trace_path)
            self.assertEqual(len(loaded), 2)
            self.assertEqual(loaded[0].t_mono_ns, 10_000_000)
            self.assertEqual(loaded[0].gate_state, "RUN")
            self.assertEqual(loaded[1].t_mono_ns, 20_000_000)
            self.assertAlmostEqual(loaded[1].odom_v, 0.20, places=5)

    def _build_s1_rows(self, *, control: bool = False) -> list[TraceRow]:
        rows = [
            TraceRow(t_mono_ns=0, source="odom", odom_v=0.20),
            TraceRow(t_mono_ns=0, source="joint_states", wheel_l=2.041, wheel_r=2.041),
            TraceRow(t_mono_ns=20_000_000, source="gate_cmd", cmd_v=0.20),
            TraceRow(t_mono_ns=30_000_000, source="fault_event", event="SIGKILL_SENT"),
            TraceRow(t_mono_ns=32_000_000, source="fault_event", event="SIGKILL_REAPED"),
        ]
        if control:
            for k in range(1, 260):
                t_ns = 32_000_000 + k * 20_000_000
                rows.append(TraceRow(t_mono_ns=t_ns, source="odom", odom_v=0.20))
                rows.append(TraceRow(t_mono_ns=t_ns, source="joint_states", wheel_l=2.041, wheel_r=2.041))
        else:
            for k in range(1, 25):
                t_ns = 20_000_000 + k * 20_000_000
                w = 2.041 if t_ns < 220_000_000 else 0.0
                v = 0.20 if t_ns < 420_000_000 else 0.0
                rows.append(TraceRow(t_mono_ns=t_ns, source="odom", odom_v=v))
                rows.append(TraceRow(t_mono_ns=t_ns, source="joint_states", wheel_l=w, wheel_r=w))
        return rows

    def _build_s2_rows(self, *, leak_nonzero_after_sigcont: bool = False) -> list[TraceRow]:
        rows = [
            TraceRow(t_mono_ns=0, source="gate_state", gate_state="RUN", reason="PASS"),
            TraceRow(t_mono_ns=0, source="odom", odom_v=0.20),
            TraceRow(t_mono_ns=20_000_000, source="fault_event", event="SIGSTOP_SENT"),
            TraceRow(t_mono_ns=5_020_000_000, source="fault_event", event="SIGCONT_SENT"),
            TraceRow(t_mono_ns=5_025_000_000, source="odom", odom_v=0.0),
        ]
        if leak_nonzero_after_sigcont:
            rows.append(TraceRow(t_mono_ns=5_028_000_000, source="gate_cmd", cmd_v=0.20))
        else:
            rows.append(TraceRow(t_mono_ns=5_028_000_000, source="gate_cmd", cmd_v=0.0))
        rows.extend([
            TraceRow(t_mono_ns=5_030_000_000, source="gate_state", gate_state="TRIPPED", reason="TRIP_SENSOR_INVALID"),
            TraceRow(t_mono_ns=6_100_000_000, source="gate_state", gate_state="AWAITING_RESET", reason="LATCHED_AWAIT_RESET"),
            TraceRow(t_mono_ns=6_120_000_000, source="fault_event", event="RESET_SENT"),
            TraceRow(t_mono_ns=6_152_000_000, source="gate_state", gate_state="RUN", reason="PASS"),
        ])
        return rows

    def _build_s3_rows(self, *, speed_mps: float, decel_mps2: float) -> list[TraceRow]:
        dt_s = 0.02
        dt_ns = 20_000_000
        rows = [
            TraceRow(t_mono_ns=0, source="gate_state", gate_state="RUN", reason="PASS"),
            TraceRow(t_mono_ns=0, source="odom", odom_v=speed_mps),
            TraceRow(t_mono_ns=0, source="scan", obstacle_mm=450.0),
            TraceRow(t_mono_ns=dt_ns, source="odom", odom_v=speed_mps),
            TraceRow(t_mono_ns=dt_ns, source="scan", obstacle_mm=358.0),
            TraceRow(t_mono_ns=dt_ns, source="gate_state", gate_state="TRIPPED", reason="TRIP_OBSTACLE"),
        ]
        t_ns = 2 * dt_ns
        v = speed_mps
        wall_mm = 358.0 - speed_mps * dt_s * 1000.0
        rows.append(TraceRow(t_mono_ns=t_ns, source="odom", odom_v=v))
        rows.append(TraceRow(t_mono_ns=t_ns, source="scan", obstacle_mm=wall_mm))

        steps = int(round((speed_mps / decel_mps2) / dt_s))
        for _ in range(steps):
            t_ns += dt_ns
            v_next = max(0.0, v - decel_mps2 * dt_s)
            wall_mm -= 0.5 * (v + v_next) * dt_s * 1000.0
            v = v_next
            rows.append(TraceRow(t_mono_ns=t_ns, source="odom", odom_v=v))
            rows.append(TraceRow(t_mono_ns=t_ns, source="scan", obstacle_mm=wall_mm))
        return rows

    def _write_valid_audit_log(self, trial_dir: Path) -> str:
        params = get_live_gate_params(lidar_n_expected=5, hsr_required=False)
        manifest = capture_harness_manifest()
        manifest["params"] = asdict(params)
        log_path = trial_dir / "gate_audit.jsonl"
        logger = GateLogger(
            filepath=str(log_path),
            run_id=trial_dir.name,
            gate_version=GATE_CORE_VERSION,
            manifest=manifest,
        )
        st = initial_state()
        for k in range(3):
            t_us = 100_000 + k * 32_000
            res = step(st, params, GateInputs(sim_time_us=t_us, ranges_m=[2.0] * 5, lidar_stamp_us=t_us))
            st = res.state
            logger.append(res.record, wall_ns=t_us * 1_000)
        logger.close()
        audit = verify_log_file(str(log_path))
        self.assertTrue(audit.is_valid, audit.error_message)
        assert audit.head_hash is not None
        return audit.head_hash

    def test_recompute_all_scenarios_and_integrity_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            run_dir = Path(tmp) / "demo11_run_test"
            trials_dir = run_dir / "trials"

            # 1. S1 nominal + control
            t_s1 = trials_dir / "S1_sigkill_01"
            write_trace_csv(t_s1 / "trace.csv", self._build_s1_rows(control=False))
            write_json(t_s1 / "verdict.json", make_trial_verdict(
                scenario="S1_sigkill", trial=1, trial_id="S1_sigkill_01",
                claim="controller timeout cuts wheels after gate SIGKILL", preflight_ok=True,
                params={"cmd_vel_timeout_s": 0.2, "is_control": False},
                threshold={"max_wheel_stop_from_last_cmd_s": 0.30, "max_stop_from_last_cmd_s": 0.6},
                measured={}, verdict=VERDICT_PASS,
            ))

            t_s1_ctrl = trials_dir / "S1_sigkill_ctrl_no_timeout"
            write_trace_csv(t_s1_ctrl / "trace.csv", self._build_s1_rows(control=True))
            write_json(t_s1_ctrl / "verdict.json", make_trial_verdict(
                scenario="S1_sigkill", trial=2, trial_id="S1_sigkill_ctrl_no_timeout",
                claim="without timeout wheels keep turning after SIGKILL", preflight_ok=True,
                params={"cmd_vel_timeout_s": 0.0, "is_control": True},
                threshold={"min_still_turning_s": 4.5},
                measured={}, verdict=VERDICT_PASS,
            ))

            # 2. S2 nominal + control (both with valid gate_audit.jsonl)
            for t_name, t_num, is_ctrl in (("S2_sigstop_01", 1, False), ("S2_sigstop_ctrl_gap0", 2, True)):
                t_s2 = trials_dir / t_name
                write_trace_csv(t_s2 / "trace.csv", self._build_s2_rows(leak_nonzero_after_sigcont=False))
                head = self._write_valid_audit_log(t_s2)
                write_json(t_s2 / "verdict.json", make_trial_verdict(
                    scenario="S2_sigstop", trial=t_num, trial_id=t_name,
                    claim="5s SIGSTOP latches on wake-up with zero nonzero output", preflight_ok=True,
                    params={"freeze_s": 5.0, "is_control": is_ctrl},
                    threshold={"min_freeze_s": 4.5},
                    measured={"flight_log": {"verified": True, "head_hash": head}},
                    verdict=VERDICT_PASS,
                ))

            # 3. S3 nominal PASS (0.50) and weak-brake LIMIT_REPRODUCED (0.25 & 0.05)
            s3_specs = [
                ("S3_decel_v0.200_d0.50", 1, 0.50, False, VERDICT_PASS),
                ("S3_decel_v0.200_d0.25", 2, 0.25, True, VERDICT_LIMIT_REPRODUCED),
                ("S3_decel_v0.200_d0.05", 3, 0.05, True, VERDICT_LIMIT_REPRODUCED),
            ]
            for t_name, t_num, decel, is_lim, exp_verdict in s3_specs:
                t_s3 = trials_dir / t_name
                write_trace_csv(t_s3 / "trace.csv", self._build_s3_rows(speed_mps=0.20, decel_mps2=decel))
                head = self._write_valid_audit_log(t_s3)
                write_json(t_s3 / "verdict.json", make_trial_verdict(
                    scenario="S3_decel", trial=t_num, trial_id=t_name,
                    claim="ramp distance stays within allowance plus 1 controller step", preflight_ok=True,
                    params={"speed_mps": 0.20, "decel_mps2": decel, "is_limit_test": is_lim},
                    threshold={"brake_mm_max": 44.0, "margin_mm": 300.0},
                    measured={"flight_log": {"verified": True, "head_hash": head}},
                    verdict=exp_verdict,
                    control_trial="S3_decel_v0.200_d0.50" if is_lim else None,
                ))

            env = collect_env_metadata(
                run_id="demo11_run_test",
                repo_root=REPO_ROOT,
                params={
                    "s1_repeats": 1,
                    "s2_repeats": 1,
                    "s3_speeds": [0.20],
                    "s3_decels": [0.50, 0.25, 0.05],
                },
            )
            write_json(run_dir / "env.json", env)
            summary_txt = render_summary_txt(
                run_id="demo11_run_test",
                git_sha=env["git_sha"],
                scenario_summaries=[
                    {"scenario": "S1_sigkill", "verdict": VERDICT_PASS, "trial_count": 1,
                     "stats": compute_stats([0.40]), "metric_label": "stop_from_last_cmd_s"},
                ],
            )
            (run_dir / "summary.txt").write_text(summary_txt, encoding="utf-8")
            write_sha256sums(run_dir)

            ok, results, errors = verify_run_directory(run_dir)
            self.assertTrue(ok, f"Unexpected recompute failure: {errors}")
            self.assertEqual(len(results), 7)

            by_id = {r["trial_id"]: r for r in results}
            self.assertEqual(by_id["S1_sigkill_01"]["measured"]["post_kill_gate_cmds"], 0)
            self.assertAlmostEqual(by_id["S1_sigkill_01"]["measured"]["wheel_stop_from_last_cmd_s"], 0.20, places=3)
            self.assertEqual(by_id["S2_sigstop_01"]["measured"]["trip_reason"], "TRIP_SENSOR_INVALID")
            self.assertFalse(by_id["S3_decel_v0.200_d0.25"]["measured"]["contact"])
            self.assertGreater(by_id["S3_decel_v0.200_d0.25"]["measured"]["margin_consumed_mm"], 0.0)
            self.assertTrue(by_id["S3_decel_v0.200_d0.05"]["measured"]["contact"])

            # Verify missing-trial detection against env.json
            env["params"]["s1_repeats"] = 2
            write_json(run_dir / "env.json", env)
            write_sha256sums(run_dir)
            ok_miss, _, errs_miss = verify_run_directory(run_dir)
            self.assertFalse(ok_miss)
            self.assertTrue(any("Trial set differs from env.json" in e for e in errs_miss))

            # Restore env.json and verify SHA256SUMS 1-byte tamper detection
            env["params"]["s1_repeats"] = 1
            write_json(run_dir / "env.json", env)
            write_sha256sums(run_dir)
            p_csv = trials_dir / "S3_decel_v0.200_d0.50" / "trace.csv"
            p_csv.write_text(p_csv.read_text(encoding="utf-8") + " ", encoding="utf-8")
            sha_ok, sha_errs = verify_sha256sums(run_dir)
            self.assertFalse(sha_ok)
            self.assertTrue(any("Checksum mismatch" in e for e in sha_errs))

    def test_single_trial_edge_verdicts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # Leaked nonzero command after SIGCONT must FAIL
            t_bad = Path(tmp) / "S2_sigstop_bad"
            write_trace_csv(t_bad / "trace.csv", self._build_s2_rows(leak_nonzero_after_sigcont=True))
            write_json(t_bad / "verdict.json", make_trial_verdict(
                scenario="S2_sigstop", trial=1, trial_id="S2_sigstop_bad",
                claim="leaked nonzero command fails", preflight_ok=True,
                params={"freeze_s": 5.0}, threshold={"min_freeze_s": 4.5},
                measured={}, verdict=VERDICT_FAIL,
            ))
            recomp_bad, _, _ = recompute_trial(t_bad)
            self.assertEqual(recomp_bad, VERDICT_FAIL)

            # Invalid preflight must return INVALID
            t_inv = Path(tmp) / "S1_inv"
            write_trace_csv(t_inv / "trace.csv", self._build_s1_rows(control=False))
            write_json(t_inv / "verdict.json", make_trial_verdict(
                scenario="S1_sigkill", trial=1, trial_id="S1_inv",
                claim="invalid preflight", preflight_ok=False,
                params={}, threshold={}, measured={}, verdict=VERDICT_INVALID,
            ))
            recomp_inv, _, _ = recompute_trial(t_inv)
            self.assertEqual(recomp_inv, VERDICT_INVALID)


if __name__ == "__main__":
    unittest.main()
