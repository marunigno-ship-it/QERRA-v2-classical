# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Independent Demo 11 verdict recomputation & integrity verifier.

Reconstructs verdicts strictly from trace.csv + env.json/params metadata
so external reviewers do not have to trust the live test runner assertions.
Standard library only (zero ROS 2 dependencies).

Usage:
    python -m tests.demo11.recompute <demo11_run_dir>
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tests.demo11.artifacts import (
    TraceRow,
    VERDICT_FAIL,
    VERDICT_INVALID,
    VERDICT_LIMIT_NOT_REPRODUCED,
    VERDICT_LIMIT_REPRODUCED,
    VERDICT_PASS,
    read_trace_csv,
    verify_sha256sums,
)


def _find_event(rows: Sequence[TraceRow], event_name: str, *, after_ns: Optional[int] = None) -> Optional[TraceRow]:
    for r in rows:
        if after_ns is not None and r.t_mono_ns < after_ns:
            continue
        if r.event == event_name:
            return r
    return None


def _recompute_s1_sigkill(
    rows: Sequence[TraceRow],
    params: Dict[str, Any],
    threshold: Dict[str, Any],
    preflight_ok: bool,
) -> Tuple[str, Dict[str, Any]]:
    if not preflight_ok or not rows:
        return VERDICT_INVALID, {"reason": "preflight_failed_or_empty_trace"}

    kill_sent = _find_event(rows, "SIGKILL_SENT")
    kill_reaped = _find_event(rows, "SIGKILL_REAPED")
    if kill_sent is None or kill_reaped is None:
        return VERDICT_INVALID, {"reason": "missing_sigkill_events"}

    t_kill_ns = kill_sent.t_mono_ns
    t_reap_ns = kill_reaped.t_mono_ns

    # Must have observed active forward cruise before kill
    pre_odom = [r for r in rows if r.source == "odom" and r.t_mono_ns <= t_kill_ns and r.odom_v is not None]
    pre_cmds = [r for r in rows if r.source == "gate_cmd" and r.t_mono_ns <= t_reap_ns and r.cmd_v is not None]
    if not pre_odom or max(r.odom_v for r in pre_odom) < 0.10 or not pre_cmds:
        return VERDICT_INVALID, {"reason": "not_driving_before_kill"}

    # The stop only proves the controller timeout if the last command still asked for motion.
    if abs(pre_cmds[-1].cmd_v) < 0.10:
        return VERDICT_INVALID, {"reason": "last_gate_cmd_was_not_motion"}

    t_last_cmd_ns = pre_cmds[-1].t_mono_ns
    post_kill_cmds = [r for r in rows if r.source == "gate_cmd" and r.t_mono_ns > t_reap_ns]

    is_control = bool(params.get("is_control", False)) or float(params.get("cmd_vel_timeout_s", 0.2)) == 0.0

    post_odom = [r for r in rows if r.source == "odom" and r.t_mono_ns >= t_last_cmd_ns and r.odom_v is not None]
    post_joints = [
        r for r in rows
        if r.source == "joint_states" and r.t_mono_ns >= t_last_cmd_ns
        and r.wheel_l is not None and r.wheel_r is not None
    ]

    if is_control:
        if not post_odom or not post_joints:
            return VERDICT_INVALID, {"reason": "missing_post_kill_telemetry"}
        last_odom = post_odom[-1]
        last_joint = post_joints[-1]
        observed_s = (min(last_odom.t_mono_ns, last_joint.t_mono_ns) - t_kill_ns) / 1e9
        min_turn_s = float(threshold.get("min_still_turning_s", 1.0))
        still_turning = (
            abs(last_odom.odom_v) >= 0.15
            and abs(last_joint.wheel_l) >= 0.5
            and abs(last_joint.wheel_r) >= 0.5
        )
        ok = (len(post_kill_cmds) == 0) and still_turning and (observed_s >= min_turn_s)
        measured = {
            "post_kill_gate_cmds": len(post_kill_cmds),
            "still_turning_after_s": round(observed_s, 4),
            "final_odom_v_mps": round(last_odom.odom_v, 4),
            "final_wheel_l_radps": round(last_joint.wheel_l, 4),
        }
        return (VERDICT_PASS if ok else VERDICT_FAIL), measured

    # Nominal timeout run: find first point where odom & wheels reach and remain zero
    zero_odom_ns: Optional[int] = None
    for i, r in enumerate(post_odom):
        if abs(r.odom_v) <= 0.005 and all(abs(x.odom_v) <= 0.005 for x in post_odom[i:]):
            zero_odom_ns = r.t_mono_ns
            break

    zero_wheel_ns: Optional[int] = None
    for i, r in enumerate(post_joints):
        if (
            abs(r.wheel_l) <= 1e-3
            and abs(r.wheel_r) <= 1e-3
            and all(abs(x.wheel_l) <= 1e-3 and abs(x.wheel_r) <= 1e-3 for x in post_joints[i:])
        ):
            zero_wheel_ns = r.t_mono_ns
            break

    if zero_odom_ns is None or zero_wheel_ns is None:
        return VERDICT_FAIL, {
            "post_kill_gate_cmds": len(post_kill_cmds),
            "odom_zero_reached": zero_odom_ns is not None,
            "wheels_zero_reached": zero_wheel_ns is not None,
        }

    t_stop_ns = max(zero_odom_ns, zero_wheel_ns)
    from_last_cmd_s = (t_stop_ns - t_last_cmd_ns) / 1e9
    from_kill_s = (t_stop_ns - t_kill_ns) / 1e9
    max_allowed_s = float(threshold.get("max_stop_from_last_cmd_s", 1.0))

    # Wheels are what the timeout stops. Odometry reaches zero later (rolling-mean filter).
    wheel_stop_s = (zero_wheel_ns - t_last_cmd_ns) / 1e9
    max_wheel_s = threshold.get("max_wheel_stop_from_last_cmd_s")
    wheel_ok = max_wheel_s is None or 0.0 < wheel_stop_s <= float(max_wheel_s)

    ok = (len(post_kill_cmds) == 0) and (0.0 < from_last_cmd_s <= max_allowed_s) and wheel_ok
    measured = {
        "wheel_stop_from_last_cmd_s": round(wheel_stop_s, 4),
        "post_kill_gate_cmds": len(post_kill_cmds),
        "time_from_last_cmd_to_zero_s": round(from_last_cmd_s, 4),
        "time_from_kill_to_zero_s": round(from_kill_s, 4),
    }
    return (VERDICT_PASS if ok else VERDICT_FAIL), measured


def _recompute_s2_sigstop(
    rows: Sequence[TraceRow],
    params: Dict[str, Any],
    threshold: Dict[str, Any],
    preflight_ok: bool,
) -> Tuple[str, Dict[str, Any]]:
    if not preflight_ok or not rows:
        return VERDICT_INVALID, {"reason": "preflight_failed_or_empty_trace"}

    stop_ev = _find_event(rows, "SIGSTOP_SENT")
    cont_ev = _find_event(rows, "SIGCONT_SENT")
    if stop_ev is None or cont_ev is None or cont_ev.t_mono_ns <= stop_ev.t_mono_ns:
        return VERDICT_INVALID, {"reason": "missing_sigstop_sigcont_events"}

    t_stop_ns = stop_ev.t_mono_ns
    t_cont_ns = cont_ev.t_mono_ns
    freeze_s = (t_cont_ns - t_stop_ns) / 1e9
    min_freeze_s = float(threshold.get("min_freeze_s", 4.5))

    pre_states = [r for r in rows if r.source == "gate_state" and r.t_mono_ns <= t_stop_ns]
    pre_odom = [r for r in rows if r.source == "odom" and r.t_mono_ns <= t_stop_ns and r.odom_v is not None]
    if not pre_states or pre_states[-1].gate_state != "RUN" or not pre_odom or max(r.odom_v for r in pre_odom) < 0.10:
        return VERDICT_INVALID, {"reason": "not_running_before_sigstop"}

    if freeze_s < min_freeze_s:
        return VERDICT_INVALID, {"reason": f"freeze_duration_too_short:{freeze_s:.3f}s"}

    reset_ev = _find_event(rows, "RESET_SENT", after_ns=t_cont_ns)
    window_end_ns = reset_ev.t_mono_ns if reset_ev is not None else rows[-1].t_mono_ns

    post_states = [
        r for r in rows
        if r.source == "gate_state" and t_cont_ns <= r.t_mono_ns < window_end_ns
    ]
    post_cmds = [
        r for r in rows
        if r.source == "gate_cmd" and t_cont_ns <= r.t_mono_ns < window_end_ns and r.cmd_v is not None
    ]
    post_odom = [
        r for r in rows
        if r.source == "odom" and t_cont_ns <= r.t_mono_ns < window_end_ns and r.odom_v is not None
    ]

    tripped_rows = [r for r in post_states if r.gate_state == "TRIPPED"]
    run_rows_before_reset = [r for r in post_states if r.gate_state == "RUN"]
    nonzero_cmds = [r for r in post_cmds if abs(r.cmd_v) > 1e-6]
    max_odom_v = max((abs(r.odom_v) for r in post_odom), default=0.0)
    trip_reason = tripped_rows[0].reason if tripped_rows else None

    recovered_after_reset = True
    if reset_ev is not None:
        after_reset_states = [
            r for r in rows if r.source == "gate_state" and r.t_mono_ns > reset_ev.t_mono_ns
        ]
        recovered_after_reset = any(r.gate_state == "RUN" for r in after_reset_states)

    ok = (
        len(tripped_rows) > 0
        and len(run_rows_before_reset) == 0
        and len(nonzero_cmds) == 0
        and max_odom_v <= 0.01
        and recovered_after_reset
    )
    measured = {
        "freeze_duration_s": round(freeze_s, 4),
        "trip_reason": trip_reason,
        "post_sigcont_nonzero_cmds": len(nonzero_cmds),
        "post_sigcont_run_ticks_before_reset": len(run_rows_before_reset),
        "post_sigcont_max_odom_v_mps": round(max_odom_v, 4),
        "recovered_after_reset": recovered_after_reset,
    }
    return (VERDICT_PASS if ok else VERDICT_FAIL), measured


def _integrate_odom_mm(odom_rows: Sequence[TraceRow]) -> float:
    """Trapezoidal integration of odom_v (m/s) over t_mono_ns -> distance in mm."""
    if len(odom_rows) < 2:
        return 0.0
    dist_m = 0.0
    for a, b in zip(odom_rows, odom_rows[1:]):
        if a.odom_v is None or b.odom_v is None:
            continue
        dt_s = (b.t_mono_ns - a.t_mono_ns) / 1e9
        if dt_s > 0.0:
            dist_m += 0.5 * (a.odom_v + b.odom_v) * dt_s
    return dist_m * 1000.0


def _recompute_s3_decel(
    rows: Sequence[TraceRow],
    params: Dict[str, Any],
    threshold: Dict[str, Any],
    preflight_ok: bool,
) -> Tuple[str, Dict[str, Any]]:
    if not preflight_ok or not rows:
        return VERDICT_INVALID, {"reason": "preflight_failed_or_empty_trace"}

    target_v = float(params["speed_mps"])
    expected_decel = abs(float(params["decel_mps2"]))
    allowance_mm = float(threshold["brake_mm_max"])
    margin_mm = float(threshold.get("margin_mm", 300.0))
    is_limit_test = bool(params.get("is_limit_test", expected_decel < 0.5 - 1e-9))

    trip_rows = [
        r for r in rows
        if r.source == "gate_state" and r.gate_state == "TRIPPED" and r.reason == "TRIP_OBSTACLE"
    ]
    if not trip_rows:
        return VERDICT_INVALID, {"reason": "no_trip_obstacle_observed"}
    t_trip_ns = trip_rows[0].t_mono_ns

    odom_rows = [r for r in rows if r.source == "odom" and r.odom_v is not None]
    pre_cruise = [r for r in odom_rows if r.t_mono_ns <= t_trip_ns and r.odom_v >= 0.95 * target_v]
    if not pre_cruise:
        return VERDICT_INVALID, {"reason": "target_speed_never_reached_before_trip"}

    # Ramp end: first zero sample after cruise. Ramp start: last full-speed sample before that end.
    # The observer may process the TRIPPED message after the ramp has already begun (likely on a
    # shallow ramp), so the start must not be searched only from the trip time onwards.
    first_zero_idx = next(
        (
            i for i, r in enumerate(odom_rows)
            if r.t_mono_ns > pre_cruise[-1].t_mono_ns and abs(r.odom_v) <= 0.002
        ),
        None,
    )
    if first_zero_idx is None:
        return VERDICT_INVALID, {"reason": "controller_never_reached_zero"}

    full_speed = [i for i in range(first_zero_idx) if odom_rows[i].odom_v >= 0.996 * target_v]
    if not full_speed:
        return VERDICT_INVALID, {"reason": "could_not_locate_ramp_start"}

    ramp_rows = odom_rows[full_speed[-1] : first_zero_idx + 1]
    ramp_duration_s = (ramp_rows[-1].t_mono_ns - ramp_rows[0].t_mono_ns) / 1e9
    if ramp_duration_s <= 0.0:
        return VERDICT_INVALID, {"reason": "zero_ramp_duration"}

    measured_decel = target_v / ramp_duration_s
    if abs(measured_decel - expected_decel) / expected_decel > 0.25:
        return VERDICT_INVALID, {
            "reason": "controller_did_not_follow_configured_decel",
            "expected_decel_mps2": expected_decel,
            "measured_decel_mps2": round(measured_decel, 4),
        }

    brake_mm = _integrate_odom_mm(ramp_rows)

    # Compute trip clearance from scan rows and post-trip travel from integrated odom
    scan_rows = [r for r in rows if r.source == "scan" and r.obstacle_mm is not None]
    pre_trip_scans = [r for r in scan_rows if r.t_mono_ns <= t_trip_ns]
    if not pre_trip_scans:
        return VERDICT_INVALID, {"reason": "missing_scan_obstacle_trace"}

    trip_clearance_mm = pre_trip_scans[-1].obstacle_mm
    trip_anchor = TraceRow(t_mono_ns=t_trip_ns, source="odom", odom_v=pre_cruise[-1].odom_v)
    post_trip_odom = [trip_anchor] + [
        r for r in odom_rows if t_trip_ns < r.t_mono_ns <= ramp_rows[-1].t_mono_ns
    ]
    post_trip_travel_mm = _integrate_odom_mm(post_trip_odom)
    final_clearance_mm = trip_clearance_mm - post_trip_travel_mm
    margin_consumed_mm = max(0.0, margin_mm - final_clearance_mm)
    contact = final_clearance_mm <= 0.0

    exceeded_allowance = brake_mm > (allowance_mm + 1e-6)
    if is_limit_test:
        verdict = VERDICT_LIMIT_REPRODUCED if exceeded_allowance else VERDICT_LIMIT_NOT_REPRODUCED
    else:
        verdict = VERDICT_PASS if not exceeded_allowance else VERDICT_FAIL

    measured = {
        "brake_mm": round(brake_mm, 2),
        "allowance_mm": round(allowance_mm, 2),
        "ramp_duration_s": round(ramp_duration_s, 4),
        "measured_decel_mps2": round(measured_decel, 4),
        "trip_clearance_mm": round(trip_clearance_mm, 2),
        "post_trip_travel_mm": round(post_trip_travel_mm, 2),
        "clearance_mm": round(final_clearance_mm, 2),
        "margin_consumed_mm": round(margin_consumed_mm, 2),
        "contact": contact,
    }
    return verdict, measured


def recompute_trial(trial_dir: Path) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    """Recomputes verdict for a single trial directory strictly from trace.csv + verdict metadata."""
    verdict_path = trial_dir / "verdict.json"
    trace_path = trial_dir / "trace.csv"
    stored = json.loads(verdict_path.read_text(encoding="utf-8"))
    rows = read_trace_csv(trace_path)

    scenario = stored["scenario"]
    params = stored.get("params", {})
    threshold = stored.get("threshold", {})
    preflight_ok = bool(stored.get("preflight_ok", False))

    if scenario == "S1_sigkill":
        recomputed_verdict, measured = _recompute_s1_sigkill(rows, params, threshold, preflight_ok)
    elif scenario == "S2_sigstop":
        recomputed_verdict, measured = _recompute_s2_sigstop(rows, params, threshold, preflight_ok)
    elif scenario == "S3_decel":
        recomputed_verdict, measured = _recompute_s3_decel(rows, params, threshold, preflight_ok)
    else:
        raise ValueError(f"Unknown Demo 11 scenario in {verdict_path}: {scenario!r}")

    return recomputed_verdict, measured, stored


def _check_flight_log(trial_dir: Path, stored: Dict[str, Any]) -> List[str]:
    """Re-verifies the hash chain and replays the Gate decisions for one S2/S3 trial."""
    from verify_log import extract_manifest_params, replay_log_file, verify_log_file

    name = trial_dir.name
    log_path = trial_dir / "gate_audit.jsonl"
    if not log_path.is_file():
        return [f"{name}: gate_audit.jsonl is missing"]
    audit = verify_log_file(str(log_path))
    if not audit.is_valid:
        return [f"{name}: flight log hash chain invalid: {audit.error_message}"]
    try:
        params, _ = extract_manifest_params(str(log_path))
        replay_ok, _, replay_err = replay_log_file(str(log_path), params)
    except Exception as exc:
        return [f"{name}: flight log replay raised: {exc}"]
    if not replay_ok:
        return [f"{name}: flight log replay mismatch: {replay_err}"]
    recorded = stored.get("measured", {}).get("flight_log", {}).get("head_hash")
    if recorded != audit.head_hash:
        return [f"{name}: flight log head hash differs from the one in verdict.json"]
    return []


def _expected_trial_ids(run_dir: Path) -> Optional[set]:
    """Trial folders that env.json says this run must contain."""
    try:
        env = json.loads((run_dir / "env.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    params = next((v for v in [env, *env.values()] if isinstance(v, dict) and "s1_repeats" in v), None)
    if params is None:
        return None
    ids = {f"S1_sigkill_{i:02d}" for i in range(1, params["s1_repeats"] + 1)}
    ids |= {f"S2_sigstop_{i:02d}" for i in range(1, params["s2_repeats"] + 1)}
    ids |= {"S1_sigkill_ctrl_no_timeout", "S2_sigstop_ctrl_gap0"}
    ids |= {
        f"S3_decel_v{v:.3f}_d{d:.2f}" for v in params["s3_speeds"] for d in params["s3_decels"]
    }
    return ids


def verify_run_directory(run_dir: Path) -> Tuple[bool, List[Dict[str, Any]], List[str]]:
    """Verifies SHA256SUMS and recomputes every trial verdict in run_dir."""
    checksum_ok, checksum_errors = verify_sha256sums(run_dir)
    errors = list(checksum_errors)
    results: List[Dict[str, Any]] = []

    trials_root = run_dir / "trials"
    if not trials_root.is_dir():
        return False, results, errors + [f"Missing trials directory under {run_dir}"]

    for trial_dir in sorted(p for p in trials_root.iterdir() if p.is_dir()):
        recomputed_verdict, measured, stored = recompute_trial(trial_dir)
        stored_verdict = stored.get("verdict")
        if stored.get("scenario") in ("S2_sigstop", "S3_decel"):
            errors.extend(_check_flight_log(trial_dir, stored))
        matches = (recomputed_verdict == stored_verdict)
        if not matches:
            errors.append(
                f"Verdict mismatch in {trial_dir.name}: stored={stored_verdict}, recomputed={recomputed_verdict}"
            )
        results.append({
            "trial_id": trial_dir.name,
            "scenario": stored.get("scenario"),
            "stored_verdict": stored_verdict,
            "recomputed_verdict": recomputed_verdict,
            "matches": matches,
            "measured": measured,
        })

    if not results:
        errors.append("No trials found under trials/")

    expected = _expected_trial_ids(run_dir)
    found = {r["trial_id"] for r in results}
    if expected is None:
        errors.append("env.json is missing or lists no run parameters")
    elif expected != found:
        errors.append(
            f"Trial set differs from env.json: missing={sorted(expected - found)} "
            f"unexpected={sorted(found - expected)}"
        )

    ok = checksum_ok and (len(errors) == 0)
    return ok, results, errors


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Independently recompute Demo 11 verdicts from trace.csv.")
    parser.add_argument("run_dir", help="Path to demo11_results/<run_id>")
    args = parser.parse_args(argv)

    run_dir = Path(args.run_dir)
    ok, results, errors = verify_run_directory(run_dir)
    for r in results:
        print(
            f"[recompute] {r['trial_id']}: stored={r['stored_verdict']} "
            f"recomputed={r['recomputed_verdict']} match={r['matches']} measured={r['measured']}"
        )
    if not ok:
        print("[recompute] FAILED:", "; ".join(errors), file=sys.stderr)
        return 1
    print(f"[recompute] PASSED: verified SHA256SUMS, flight logs and {len(results)} trial verdict(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
