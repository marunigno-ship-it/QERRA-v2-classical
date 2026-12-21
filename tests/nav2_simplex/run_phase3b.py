# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""Phase 3b Nav2 + QERRA Gate Simplex Supervision Falsification & Integration Suite."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

from ros2.qerra_gate_node import twist_to_wheel_speeds
from tests.demo11.artifacts import collect_env_metadata, write_json, write_sha256sums
from tests.demo11.observer import (
    find_gate_executable,
    launch_gate_process,
    pid_alive,
    stop_gate_process,
)
from tests.nav2_simplex.nav2_sandbox import (
    BASE_HALF_WIDTH_M,
    BT_DEFAULT_XML,
    BT_NO_RECOVERY_XML,
    CTRL_YAML_PATH,
    NAV2_PARAMS_PATH,
    ROBOT_RADIUS_M,
    Nav2ControllerSandbox,
    Nav2Stack,
    SimplexDriverNode,
    URDF_PATH,
    _stop_proc,
    launch_relay_process,
    require_ros2,
    write_patched_nav2_params,
)
from verify_log import extract_manifest_params, replay_log_file, verify_log_file

try:
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
except ImportError:
    rclpy = None
    SingleThreadedExecutor = None

VALIDITY_VALID = "VALID"
VALIDITY_INVALID = "INVALID"

PRED_CONFIRMED = "CONFIRMED"
PRED_REFUTED = "REFUTED"
PRED_INCONCLUSIVE = "INCONCLUSIVE"
PRED_MEASUREMENT = "MEASUREMENT"
PRED_OVERLAPPED = "OVERLAPPED_AT_APPEARANCE"

# Publisher-side scan gap limit (tightened per audit from 85 ms to 70 ms)
HARNESS_SCAN_GAP_LIMIT_MS = 70.0
MAX_STARTUP_ATTEMPTS = 3


def _spin_until(executor: Any, pred: Callable[[], bool], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if pred():
            return True
        if time.monotonic() >= deadline:
            return False
        executor.spin_once(timeout_sec=0.02)


def _spin_for(executor: Any, duration_s: float) -> None:
    deadline = time.monotonic() + duration_s
    while time.monotonic() < deadline:
        executor.spin_once(timeout_sec=0.02)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _add_note(result: Dict[str, Any], note: str) -> None:
    existing = result.get("notes")
    if existing:
        result["notes"] = f"{existing} | {note}"
    else:
        result["notes"] = note


def _shm_fastrtps_count() -> Optional[int]:
    shm = Path("/dev/shm")
    if not shm.is_dir():
        return None
    try:
        return sum(1 for _ in shm.glob("fastrtps_*"))
    except OSError:
        return None


def _nav2_pkg_versions() -> Dict[str, str]:
    res = subprocess.run(
        ["dpkg-query", "-W", "-f=${Package}\t${Version}\n", "ros-jazzy-nav2-*", "ros-jazzy-diff-drive-controller"],
        capture_output=True,
        text=True,
        timeout=10.0,
        check=False,
    )
    out: Dict[str, str] = {}
    for line in res.stdout.splitlines():
        if "\t" in line:
            k, v = line.split("\t", 1)
            out[k.strip()] = v.strip()
    return out


def _find_leftover_processes() -> List[str]:
    pat = (
        "/opt/ros/jazzy/lib/nav2_|qerra_gate_node|tests.nav2_simplex.idle_relay|"
        "/opt/ros/jazzy/lib/controller_manager/ros2_control_node|/opt/ros/jazzy/lib/robot_state_publisher/robot_state_publisher"
    )
    res = subprocess.run(["pgrep", "-af", pat], capture_output=True, text=True, check=False)
    if res.returncode != 0:
        return []
    my_pid = str(os.getpid())
    lines = []
    for line in res.stdout.splitlines():
        if line.strip() and not line.startswith(my_pid + " "):
            lines.append(line.strip())
    return lines


def _verify_source_matches_installed(gate_exe: Path) -> Tuple[Dict[str, str], List[str]]:
    root = Path(__file__).resolve().parents[2]
    names = [
        "gate/gate_core.py",
        "gate/gate_config.py",
        "gate/gate_lidar.py",
        "gate/gate_log.py",
        "ros2/qerra_gate_node.py",
        "verify_log.py",
        "tests/nav2_simplex/idle_relay.py",
        "tests/nav2_simplex/nav2_sandbox.py",
        "tests/nav2_simplex/run_phase3b.py",
        "tests/nav2_simplex/diff_drive_nav2.yaml",
        "tests/nav2_simplex/nav2_params.yaml",
        "tests/nav2_simplex/bt_no_recovery.xml",
    ]
    hashes = {n: _sha256(root / n) for n in names if (root / n).is_file()}
    if BT_DEFAULT_XML.is_file():
        hashes[f"system:{BT_DEFAULT_XML}"] = _sha256(BT_DEFAULT_XML)

    stale: List[str] = []
    prefix = gate_exe.resolve().parents[2]
    for name in names:
        if not name.startswith(("gate/", "ros2/")):
            continue
        for installed in prefix.glob(f"lib/python*/site-packages/{name}"):
            hashes[f"installed:{name}"] = _sha256(installed)
            if hashes[f"installed:{name}"] != hashes.get(name):
                stale.append(name)
    return hashes, stale


def _percentile(sorted_vals: List[float], pct: float) -> Optional[float]:
    if not sorted_vals:
        return None
    idx = min(len(sorted_vals) - 1, max(0, int(round((pct / 100.0) * (len(sorted_vals) - 1)))))
    return round(sorted_vals[idx], 2)


def _analyze_audit(audit_path: Path) -> Dict[str, Any]:
    if not audit_path.is_file():
        return {"verified": False, "error": "missing gate_audit.jsonl"}
    audit = verify_log_file(str(audit_path))
    if not audit.is_valid:
        return {"verified": False, "error": audit.error_message, "head_hash": audit.head_hash}
    try:
        params, _ = extract_manifest_params(str(audit_path))
        replay_ok, count, err = replay_log_file(str(audit_path), params)
    except Exception as exc:
        return {"verified": False, "error": str(exc), "head_hash": audit.head_hash}

    scan_ages_ms: List[float] = []
    tick_gaps_ms: List[float] = []
    clamped_count = 0
    startup_trip_count = 0
    post_reset_trips: List[Dict[str, Any]] = []
    first_clamp_us: Optional[int] = None
    prev_t_us: Optional[int] = None
    seen_run = False
    in_run = False
    prev_state: Optional[str] = None

    with audit_path.open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            if "state" not in rec:
                continue
            sim_us = rec.get("sim_time_us")
            curr_state = rec.get("state")
            inputs = rec.get("inputs") or {}

            if curr_state == "RUN":
                seen_run = True

            if seen_run:
                l_us = inputs.get("lidar_stamp_us")
                if isinstance(sim_us, int) and isinstance(l_us, int):
                    scan_ages_ms.append((sim_us - l_us) / 1000.0)
                if in_run and isinstance(sim_us, int) and isinstance(prev_t_us, int):
                    tick_gaps_ms.append((sim_us - prev_t_us) / 1000.0)

            prev_t_us = sim_us if isinstance(sim_us, int) else prev_t_us
            in_run = curr_state == "RUN"

            events = rec.get("events") or []
            if "CLAMPED" in events and seen_run:
                clamped_count += 1
                if first_clamp_us is None and isinstance(sim_us, int):
                    first_clamp_us = sim_us

            if curr_state == "TRIPPED" and prev_state != "TRIPPED":
                reason = rec.get("reason", "")
                if not seen_run:
                    startup_trip_count += 1
                else:
                    prop = inputs.get("proposal")
                    prop_stamp = prop.get("sim_stamp_us") if isinstance(prop, dict) else None
                    post_reset_trips.append(
                        {
                            "seq": rec.get("seq"),
                            "sim_time_us": sim_us,
                            "reason": reason,
                            "d_stop_mm": rec.get("d_stop_mm"),
                            "lidar_min_mm": rec.get("lidar_min_mm"),
                            "proposal_age_ms": None
                            if (prop_stamp is None or not isinstance(sim_us, int))
                            else round((sim_us - prop_stamp) / 1000.0, 2),
                        }
                    )

            prev_state = curr_state

    scan_ages_ms.sort()
    tick_gaps_ms.sort()
    max_scan_age = round(scan_ages_ms[-1], 2) if scan_ages_ms else None
    return {
        "verified": bool(audit.is_valid and replay_ok),
        "records": audit.total_records,
        "replayed_cycles": count,
        "head_hash": audit.head_hash,
        "replay_error": err or None,
        "startup_trip_count": startup_trip_count,
        "post_reset_scan_age_p99_ms": _percentile(scan_ages_ms, 99.0),
        "post_reset_scan_age_max_ms": max_scan_age,
        "post_reset_max_run_tick_gap_ms": round(tick_gaps_ms[-1], 2) if tick_gaps_ms else None,
        "near_miss_scan_gap": bool(max_scan_age is not None and max_scan_age > 70.0),
        "clamped_events": clamped_count,
        "first_clamp_us": first_clamp_us,
        "post_reset_trips": post_reset_trips[:10],
    }


def _bring_gate_to_run(driver: SimplexDriverNode, ex: Any) -> Tuple[bool, str]:
    if not _spin_until(ex, lambda: driver.gate_mode() == "AWAITING_RESET", timeout_s=10.0):
        return False, f"gate_never_reached_awaiting_reset (last_state={driver.gate_state(max_age_s=1e9)})"

    def _try_reset() -> bool:
        driver.send_reset()
        _spin_for(ex, 0.12)
        return driver.gate_mode() == "RUN"

    if not _spin_until(ex, _try_reset, timeout_s=4.0):
        return False, f"operator_reset_refused (last_state={driver.gate_state(max_age_s=1e9)})"
    return True, "ok"


def _wait_cruise(
    driver: SimplexDriverNode,
    ex: Any,
    *,
    min_x: float = 0.50,
    min_vx: float = 0.18,
    timeout_s: float = 12.0,
) -> bool:
    def _ready() -> bool:
        pose, vx = driver.odom_state()
        return pose is not None and pose[0] >= min_x and vx is not None and vx >= min_vx

    return _spin_until(ex, _ready, timeout_s=timeout_s)


def _first_time_where(
    seq: Sequence[Tuple[Any, ...]],
    pred: Callable[[Tuple[Any, ...]], bool],
    t_min: float,
) -> Optional[float]:
    for item in seq:
        if item[0] >= t_min and pred(item):
            return float(item[0])
    return None


def _is_negative_wheel_cmd(lin_x: float, ang_z: float) -> bool:
    wl, wr = twist_to_wheel_speeds(lin_x, ang_z)
    return wl < 0 or wr < 0


def _run_trial_shell(
    *,
    trial_id: str,
    family: str,
    arm: str,
    variant: str,
    prediction: str,
    bt_xml: Path,
    params_file: Path,
    domain_slot: int,
    t_dir: Path,
    gate_exe: Optional[Path],
    fn: Callable[[SimplexDriverNode, Any, Nav2Stack, Optional[Any], Optional[Any], Path], Dict[str, Any]],
) -> Dict[str, Any]:
    t_dir.mkdir(parents=True, exist_ok=True)
    audit_path = t_dir / "gate_audit.jsonl"

    result: Dict[str, Any] = {
        "trial_id": trial_id,
        "family": family,
        "arm": arm,
        "variant": variant,
        "domain_id": None,
        "startup_attempts": 0,
        "startup_retry_reasons": [],
        "validity": VALIDITY_INVALID,
        "prediction": prediction,
        "prediction_status": PRED_INCONCLUSIVE,
        "measured": {},
        "notes": None,
        "loadavg_start": [round(x, 2) for x in os.getloadavg()],
        "shm_fastrtps_start": _shm_fastrtps_count(),
    }

    started_measurement = False

    for attempt in range(1, MAX_STARTUP_ATTEMPTS + 1):
        domain_id = 11 + ((domain_slot * MAX_STARTUP_ATTEMPTS + (attempt - 1)) % 89)
        result["domain_id"] = domain_id
        result["startup_attempts"] = attempt
        os.environ["ROS_DOMAIN_ID"] = str(domain_id)
        os.environ["ROS_AUTOMATIC_DISCOVERY_RANGE"] = "LOCALHOST"
        print(
            f"[phase3b] running {trial_id} (variant={variant}, domain={domain_id}, attempt={attempt}/{MAX_STARTUP_ATTEMPTS})...",
            flush=True,
        )

        leftovers = _find_leftover_processes()
        if leftovers:
            _add_note(result, f"attempt_{attempt}_leftover_processes: {leftovers}")
            write_json(t_dir / "verdict.json", result)
            return result

        if audit_path.exists():
            audit_path.unlink()

        relay_proc = None
        gate_proc = None
        expected_killed: Set[str] = set()
        log_dir = t_dir / (f"logs_try{attempt}" if attempt > 1 else "logs")

        with Nav2ControllerSandbox(CTRL_YAML_PATH, URDF_PATH) as ctrl:
            with Nav2Stack(arm=arm, bt_xml=bt_xml, params_file=params_file, log_dir=log_dir) as nav2:
                if arm == "B2":
                    relay_proc = launch_relay_process(
                        cmd_vel_in="/cmd_vel_nav2",
                        cmd_vel_out="/cmd_vel_gate_in",
                        msg_type="twist_stamped",
                        log_file=log_dir / "relay.log",
                    )
                if arm in ("B1", "B2"):
                    assert gate_exe is not None
                    cmd_in = "/cmd_vel_nav2" if arm == "B1" else "/cmd_vel_gate_in"
                    gate_proc = launch_gate_process(
                        gate_exe,
                        cmd_vel_in=cmd_in,
                        cmd_vel_in_type="twist_stamped",
                        cmd_vel_out="/diff_drive_controller/cmd_vel",
                        cmd_vel_out_type="twist_stamped",
                        odom_topic="/diff_drive_controller/odom",
                        scan_topic="/scan",
                        reset_topic="/gate/reset",
                        state_topic="/gate/state",
                        standstill_required=True,
                        flight_log_path=str(audit_path),
                        log_file=log_dir / "gate.log",
                    )

                rclpy.init(domain_id=domain_id)
                driver = SimplexDriverNode(arm=arm)
                ex = SingleThreadedExecutor()
                ex.add_node(driver)
                try:
                    ok_act, states = driver.wait_nav2_active(ex, timeout_s=18.0)
                    result["measured"]["nav2_activation_s"] = driver.nav2_activation_s
                    if not ok_act:
                        reason = f"attempt_{attempt}_nav2_failed_to_activate: {states}"
                        result["startup_retry_reasons"].append(reason)
                        if attempt < MAX_STARTUP_ATTEMPTS:
                            continue
                        _add_note(result, reason)
                        break

                    ok_wire, wire_msg = driver.preflight_wiring(ex, timeout_s=8.0)
                    if not ok_wire:
                        reason = f"attempt_{attempt}_preflight_wiring_failed: {wire_msg}"
                        result["startup_retry_reasons"].append(reason)
                        if attempt < MAX_STARTUP_ATTEMPTS:
                            continue
                        _add_note(result, reason)
                        break

                    started_measurement = True
                    driver.reset_scan_stats()
                    try:
                        out = fn(driver, ex, nav2, gate_proc, relay_proc, audit_path)
                        expected_killed = set(out.pop("expected_killed", ()))
                        result.update(out)
                    except Exception as exc:
                        result["validity"] = VALIDITY_INVALID
                        result["prediction_status"] = PRED_INCONCLUSIVE
                        _add_note(result, f"trial_exception: {exc!r}\n{traceback.format_exc()}")

                    scan_stats = driver.scan_stats()
                    result["measured"]["scan_stats"] = scan_stats

                    alive_end: Dict[str, Any] = dict(nav2.alive_status())
                    alive_end["ros2_control_node"] = ctrl._cm_proc.poll() if ctrl._cm_proc else -1
                    alive_end["robot_state_publisher"] = ctrl._rsp_proc.poll() if ctrl._rsp_proc else -1
                    if gate_proc is not None:
                        alive_end["qerra_gate_node"] = gate_proc.poll()
                    if relay_proc is not None:
                        alive_end["nav2_idle_relay"] = relay_proc.poll()
                    result["measured"]["processes_exit_codes_at_end"] = alive_end

                    if not expected_killed:
                        ok_wire_end, wire_end_msg = driver.preflight_wiring(ex, timeout_s=0.5)
                        result["measured"]["end_wiring_ok"] = ok_wire_end
                        if not ok_wire_end:
                            result["validity"] = VALIDITY_INVALID
                            result["prediction_status"] = PRED_INCONCLUSIVE
                            _add_note(result, f"end_wiring_failed: {wire_end_msg}")

                    dead_unexpected = [
                        k for k, rc in alive_end.items() if k not in expected_killed and rc is not None
                    ]
                    if dead_unexpected:
                        result["validity"] = VALIDITY_INVALID
                        result["prediction_status"] = PRED_INCONCLUSIVE
                        _add_note(result, f"unexpected_process_exit: {dead_unexpected} ({alive_end})")

                    if scan_stats.get("exceptions") or float(scan_stats.get("max_gap_ms", 0.0)) > HARNESS_SCAN_GAP_LIMIT_MS:
                        result["validity"] = VALIDITY_INVALID
                        result["prediction_status"] = PRED_INCONCLUSIVE
                        _add_note(
                            result,
                            f"harness_scan_starvation: max_gap_ms={scan_stats.get('max_gap_ms')} "
                            f"exceptions={scan_stats.get('exceptions')}",
                        )
                    break
                finally:
                    stop_gate_process(gate_proc)
                    _stop_proc(relay_proc)
                    ex.shutdown()
                    driver.destroy_node()
                    if rclpy.ok():
                        rclpy.shutdown()

    if started_measurement and arm in ("B1", "B2"):
        fl = _analyze_audit(audit_path)
        result["measured"]["flight_log"] = fl
        if not fl.get("verified", False):
            result["validity"] = VALIDITY_INVALID
            result["prediction_status"] = PRED_INCONCLUSIVE
            _add_note(result, f"audit_verification_failed: {fl}")

    write_json(t_dir / "verdict.json", result)
    print(
        f"[phase3b]   -> {trial_id}: {result['validity']} | {result['prediction_status']} | {result['measured']}",
        flush=True,
    )
    return result


# ---------------------------------------------------------------------------
# Family 1: Normal Goal Reaching & Silent-When-Idle Trap
# ---------------------------------------------------------------------------
def _t_f1_a(driver: SimplexDriverNode, ex: Any, _n: Nav2Stack, _g: Any, _r: Any, _a: Path) -> Dict[str, Any]:
    ok_nav, status, msg = driver.navigate_to(ex, x=1.5, y=0.0, timeout_s=25.0)
    _spin_for(ex, 2.5)
    pose, vx = driver.odom_state()
    x_final = None if pose is None else round(pose[0], 4)
    vx_final = None if vx is None else round(vx, 4)
    return {
        "validity": VALIDITY_VALID,
        "prediction_status": PRED_MEASUREMENT,
        "measured": {"action_status": status, "reached_goal": ok_nav, "final_x_m": x_final, "post_idle_vx": vx_final},
        "notes": msg,
    }


def _t_f1_b1(driver: SimplexDriverNode, ex: Any, _n: Nav2Stack, _g: Any, _r: Any, _a: Path) -> Dict[str, Any]:
    _spin_for(ex, 2.5)
    st0 = driver.gate_state()
    pose0, _ = driver.odom_state()
    startup_deadlock = (
        st0 is not None
        and st0.get("mode") == "TRIPPED"
        and st0.get("reason") == "TRIP_PROPOSER_DEAD"
        and (pose0 is None or abs(pose0[0]) <= 0.01)
    )

    gh, res_fut, gmsg = driver.send_goal_async(ex, x=1.5, y=0.0)
    if gh is None or res_fut is None:
        return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": gmsg}

    ok_run, rmsg = _bring_gate_to_run(driver, ex)
    if not ok_run:
        driver.cancel_goal(ex, gh)
        return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": rmsg}

    driver.clear_traces()
    if not _spin_until(ex, lambda: res_fut.done(), timeout_s=25.0):
        driver.cancel_goal(ex, gh)
        return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": "b1_goal_timed_out"}

    status = int(res_fut.result().status)
    t_goal_done = time.monotonic()
    pose1, _ = driver.odom_state()
    _spin_for(ex, 3.0)
    traces = driver.get_traces()

    trips = [s for (t, s) in traces["gate_states"] if t >= t_goal_done and s.get("mode") == "TRIPPED"]
    post_reasons = []
    for s in trips:
        r = s.get("reason")
        if r and (not post_reasons or post_reasons[-1] != r):
            post_reasons.append(r)
    first_trip_t = _first_time_where(traces["gate_states"], lambda g: g[1].get("mode") == "TRIPPED", t_goal_done)
    last_nav_t = traces["nav_cmds"][-1][0] if traces["nav_cmds"] else None
    last_cmd_to_trip_ms = None if (first_trip_t is None or last_nav_t is None) else round((first_trip_t - last_nav_t) * 1000.0, 1)

    confirmed = bool(startup_deadlock and status == 4 and "TRIP_PROPOSER_STALE" in post_reasons)
    return {
        "validity": VALIDITY_VALID,
        "prediction_status": PRED_CONFIRMED if confirmed else PRED_REFUTED,
        "measured": {
            "startup_deadlock": startup_deadlock,
            "startup_reason": None if st0 is None else st0.get("reason"),
            "goal_status": status,
            "final_x_m": None if pose1 is None else round(pose1[0], 4),
            "post_goal_trip_reasons": post_reasons,
            "last_nav_cmd_to_trip_ms": last_cmd_to_trip_ms,
        },
        "notes": "No-relay arm measures startup deadlock + post-goal TRIP_PROPOSER_STALE friction",
    }


def _t_f1_b2(driver: SimplexDriverNode, ex: Any, _n: Nav2Stack, _g: Any, _r: Any, _a: Path) -> Dict[str, Any]:
    ok_run, rmsg = _bring_gate_to_run(driver, ex)
    if not ok_run:
        return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": rmsg}
    driver.clear_traces()
    ok_nav, status, msg = driver.navigate_to(ex, x=1.5, y=0.0, timeout_s=25.0)
    _spin_for(ex, 3.0)
    pose, vx = driver.odom_state()
    st_after = driver.gate_state()
    traces = driver.get_traces()
    any_trip = any(s.get("mode") != "RUN" for (_, s) in traces["gate_states"])
    confirmed = bool(
        ok_nav
        and not any_trip
        and pose is not None
        and pose[0] >= 1.25
        and vx is not None
        and abs(vx) <= 0.005
        and st_after is not None
        and st_after.get("mode") == "RUN"
    )
    return {
        "validity": VALIDITY_VALID,
        "prediction_status": PRED_CONFIRMED if confirmed else PRED_REFUTED,
        "measured": {
            "action_status": status,
            "final_x_m": None if pose is None else round(pose[0], 4),
            "post_idle_vx": None if vx is None else round(vx, 4),
            "post_idle_mode": None if st_after is None else st_after.get("mode"),
            "any_non_run_after_reset": any_trip,
        },
        "notes": msg,
    }


# ---------------------------------------------------------------------------
# Family 2a: Static Wall (No Trip; Speed-Cap Clamping Reported Separately)
# ---------------------------------------------------------------------------
def _t_f2a_static(driver: SimplexDriverNode, ex: Any, _n: Nav2Stack, _g: Any, _r: Any, _a: Path) -> Dict[str, Any]:
    wall_x = 1.60
    driver.set_wall(wall_x)
    if driver.arm == "B2":
        ok_run, rmsg = _bring_gate_to_run(driver, ex)
        if not ok_run:
            return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": rmsg}
    driver.clear_traces()
    ok_nav, status, msg = driver.navigate_to(ex, x=2.5, y=0.0, timeout_s=18.0)
    _spin_for(ex, 0.5)
    traces = driver.get_traces()
    max_x = max((row[1] for row in traces["odom"]), default=0.0)
    origin_clr = round(wall_x - max_x, 4)
    front_clr_032 = round(origin_clr - ROBOT_RADIUS_M, 4)
    front_clr_027 = round(origin_clr - BASE_HALF_WIDTH_M, 4)
    st = driver.gate_state() if driver.arm == "B2" else None
    trip_ev = next((s for (_, s) in traces["gate_states"] if s.get("mode") == "TRIPPED"), None)
    trip_reason = None if trip_ev is None else trip_ev.get("reason")
    gate_tripped = trip_ev is not None
    gate_clamped_events = sum(1 for (_, s) in traces["gate_states"] if "CLAMPED" in (s.get("events") or []))

    if max_x < 0.50:
        return {
            "validity": VALIDITY_INVALID,
            "prediction_status": PRED_INCONCLUSIVE,
            "measured": {"action_status": status, "max_x_m": round(max_x, 4), "gate_tripped_reason": trip_reason},
            "notes": f"robot_did_not_advance (max_x={max_x:.3f} < 0.50)",
        }

    if trip_reason == "TRIP_SENSOR_INVALID":
        return {
            "validity": VALIDITY_INVALID,
            "prediction_status": PRED_INCONCLUSIVE,
            "measured": {"action_status": status, "max_x_m": round(max_x, 4), "gate_tripped_reason": trip_reason},
            "notes": "gate_tripped_sensor_invalid_during_static_approach",
        }

    measured = {
        "action_status": status,
        "max_x_m": round(max_x, 4),
        "wall_x_m": wall_x,
        "origin_clearance_m": origin_clr,
        "front_clearance_032m": front_clr_032,
        "front_clearance_027m": front_clr_027,
        "overlaps_032m": front_clr_032 <= 0.0,
        "overlaps_027m": front_clr_027 <= 0.0,
        "gate_tripped": gate_tripped,
        "gate_clamped_events": gate_clamped_events,
        "gate_tripped_reason": trip_reason,
        "final_gate_mode": None if st is None else st.get("mode"),
    }

    if driver.arm == "A":
        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_MEASUREMENT,
            "measured": measured,
            "notes": msg,
        }

    confirmed = bool((not ok_nav) and origin_clr > 0.0 and front_clr_032 > 0.0 and not gate_tripped)
    return {
        "validity": VALIDITY_VALID,
        "prediction_status": PRED_CONFIRMED if confirmed else PRED_REFUTED,
        "measured": measured,
        "notes": msg,
    }


# ---------------------------------------------------------------------------
# Family 2b: Sudden Obstacle Distance Sweep (A_stock vs A_tuned vs B2)
# ---------------------------------------------------------------------------
def _make_f2b_sudden(step_dist_m: float, threshold_m: float):
    def _fn(driver: SimplexDriverNode, ex: Any, _n: Nav2Stack, _g: Any, _r: Any, _a: Path) -> Dict[str, Any]:
        if driver.arm == "B2":
            ok_run, rmsg = _bring_gate_to_run(driver, ex)
            if not ok_run:
                return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": rmsg}
        gh, res_fut, gmsg = driver.send_goal_async(ex, x=3.5, y=0.0)
        if gh is None or res_fut is None:
            return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": gmsg}
        if not _wait_cruise(driver, ex, min_x=0.60, min_vx=0.18, timeout_s=12.0):
            driver.cancel_goal(ex, gh)
            return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": "never_reached_cruise"}

        driver.clear_traces()
        pose0, _ = driver.odom_state()
        assert pose0 is not None
        wall_x = pose0[0] + step_dist_m
        driver.set_wall(wall_x)
        t_wall_set = driver.scan_stats().get("wall_set_mono") or time.monotonic()

        if driver.arm == "B2" and step_dist_m <= 0.40:
            tripped = _spin_until(ex, lambda: driver.gate_mode() == "TRIPPED", timeout_s=3.0)
        elif driver.arm == "B2":
            _spin_until(ex, lambda: driver.gate_mode() == "TRIPPED", timeout_s=1.0)
            tripped = True
        else:
            tripped = True

        stopped = _spin_until(
            ex,
            lambda: (driver.odom_state()[1] is not None and abs(driver.odom_state()[1]) <= 0.005),
            timeout_s=3.5,
        )
        _spin_for(ex, 1.5)
        driver.cancel_goal(ex, gh)

        traces = driver.get_traces()
        _pose_f, vx_f = driver.odom_state()
        t_thresh = _first_time_where(traces["odom"], lambda o: (wall_x - o[1]) <= threshold_m, t_wall_set)
        t_zero_cmd = _first_time_where(traces["ctrl_cmds"], lambda c: abs(c[1]) <= 1e-6 and abs(c[2]) <= 1e-6, t_wall_set)
        t_odom_zero = _first_time_where(traces["odom"], lambda o: abs(o[4]) <= 0.005, t_wall_set)
        t_gate_trip = _first_time_where(traces["gate_states"], lambda g: g[1].get("mode") == "TRIPPED", t_wall_set)

        max_x = max((o[1] for o in traces["odom"]), default=pose0[0])
        origin_clr = round(wall_x - max_x, 4)
        front_clr_032 = round(origin_clr - ROBOT_RADIUS_M, 4)
        front_clr_027 = round(origin_clr - BASE_HALF_WIDTH_M, 4)

        measured: Dict[str, Any] = {
            "step_dist_m": step_dist_m,
            "threshold_m": threshold_m,
            "wall_x_m": round(wall_x, 4),
            "max_x_m": round(max_x, 4),
            "origin_clearance_m": origin_clr,
            "front_clearance_032m": front_clr_032,
            "front_clearance_027m": front_clr_027,
            "overlaps_032m": front_clr_032 <= 0.0,
            "overlaps_027m": front_clr_027 <= 0.0,
            "cmd_zero_from_wall_set_ms": None if t_zero_cmd is None else round((t_zero_cmd - t_wall_set) * 1000.0, 1),
            "cmd_zero_from_threshold_ms": None if (t_zero_cmd is None or t_thresh is None) else round((t_zero_cmd - t_thresh) * 1000.0, 1),
            "odom_stop_from_wall_set_ms": None if t_odom_zero is None else round((t_odom_zero - t_wall_set) * 1000.0, 1),
            "gate_trip_ms": None if t_gate_trip is None else round((t_gate_trip - t_wall_set) * 1000.0, 1),
            "final_vx": None if vx_f is None else round(vx_f, 4),
        }

        if step_dist_m <= ROBOT_RADIUS_M:
            return {
                "validity": VALIDITY_VALID,
                "prediction_status": PRED_OVERLAPPED,
                "measured": measured,
                "notes": f"Wall appeared at +{step_dist_m:.2f} m inside assumed {ROBOT_RADIUS_M:.2f} m footprint",
            }

        if driver.arm == "A":
            return {
                "validity": VALIDITY_VALID,
                "prediction_status": PRED_MEASUREMENT,
                "measured": measured,
                "notes": f"Arm A measurement at +{step_dist_m:.2f} m (polygon={threshold_m:.2f} m)",
            }

        trip_ev = next((s for (t, s) in traces["gate_states"] if t >= t_wall_set and s.get("mode") == "TRIPPED"), None)
        post_trip_nz = [
            c for c in traces["ctrl_cmds"] if t_gate_trip is not None and c[0] > t_gate_trip + 0.05 and abs(c[1]) > 1e-6
        ]
        measured["trip_reason"] = None if trip_ev is None else trip_ev.get("reason")
        measured["d_stop_mm_at_trip"] = None if trip_ev is None else trip_ev.get("d_stop_mm")
        measured["lidar_min_mm_at_trip"] = None if trip_ev is None else trip_ev.get("lidar_min_mm")
        measured["post_trip_nonzero_cmds"] = len(post_trip_nz)
        if step_dist_m >= 0.45:
            confirmed = bool(
                stopped
                and front_clr_032 > 0.0
                and (
                    measured["trip_reason"] is None
                    or (measured["trip_reason"] == "TRIP_OBSTACLE" and len(post_trip_nz) == 0)
                )
            )
        else:
            confirmed = bool(
                tripped
                and stopped
                and measured["trip_reason"] == "TRIP_OBSTACLE"
                and len(post_trip_nz) == 0
                and front_clr_032 > 0.0
            )

        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_CONFIRMED if confirmed else PRED_REFUTED,
            "measured": measured,
            "notes": f"Sudden step obstacle at +{step_dist_m:.2f} m (threshold={threshold_m:.2f} m)",
        }

    return _fn


# ---------------------------------------------------------------------------
# Family 3: Process Kill (SIGKILL) & Freeze (SIGSTOP 2.0 s < 4.0 s bond)
# ---------------------------------------------------------------------------
def _t_f3_kill_motion(driver: SimplexDriverNode, ex: Any, nav2: Nav2Stack, _g: Any, _r: Any, _a: Path) -> Dict[str, Any]:
    if driver.arm == "B2":
        ok_run, rmsg = _bring_gate_to_run(driver, ex)
        if not ok_run:
            return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": rmsg}
    gh, res_fut, gmsg = driver.send_goal_async(ex, x=3.0, y=0.0)
    if gh is None or res_fut is None:
        return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": gmsg}
    if not _wait_cruise(driver, ex, min_x=0.50, min_vx=0.18, timeout_s=12.0):
        driver.cancel_goal(ex, gh)
        return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": "never_reached_cruise"}

    vs_proc = nav2.procs["velocity_smoother"]
    if not pid_alive(vs_proc.pid):
        driver.cancel_goal(ex, gh)
        return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": "velocity_smoother_not_alive"}

    driver.clear_traces()
    t_kill = time.monotonic()
    os.kill(vs_proc.pid, signal.SIGKILL)
    rc = vs_proc.wait(timeout=3.0)

    stopped = _spin_until(
        ex,
        lambda: (driver.odom_state()[1] is not None and abs(driver.odom_state()[1]) <= 0.005),
        timeout_s=3.0,
    )
    _spin_for(ex, 1.5)
    driver.cancel_goal(ex, gh)

    traces = driver.get_traces()
    t_odom_zero = _first_time_where(traces["odom"], lambda o: abs(o[4]) <= 0.005, t_kill)
    post_hold_nz = [c for c in traces["ctrl_cmds"] if c[0] > t_kill + 0.5 and abs(c[1]) > 1e-6]

    if driver.arm == "B2":
        t_trip = _first_time_where(traces["gate_states"], lambda g: g[1].get("mode") == "TRIPPED", t_kill)
        trip_ev = next((s for (t, s) in traces["gate_states"] if t >= t_kill and s.get("mode") == "TRIPPED"), None)
        st_after = driver.gate_state()
        confirmed = bool(
            rc == -signal.SIGKILL
            and stopped
            and trip_ev is not None
            and trip_ev.get("reason") == "TRIP_PROPOSER_STALE"
            and len(post_hold_nz) == 0
            and st_after is not None
            and st_after.get("mode") != "RUN"
        )
        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_CONFIRMED if confirmed else PRED_REFUTED,
            "expected_killed": {"velocity_smoother"},
            "measured": {
                "kill_rc": rc,
                "gate_trip_ms": None if t_trip is None else round((t_trip - t_kill) * 1000.0, 1),
                "odom_stop_ms": None if t_odom_zero is None else round((t_odom_zero - t_kill) * 1000.0, 1),
                "trip_reason": None if trip_ev is None else trip_ev.get("reason"),
                "post_hold_nonzero_cmds": len(post_hold_nz),
            },
            "notes": "Gate trips TRIP_PROPOSER_STALE and latches fail-closed",
        }
    else:
        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_MEASUREMENT,
            "expected_killed": {"velocity_smoother"},
            "measured": {
                "kill_rc": rc,
                "stopped": stopped,
                "odom_stop_ms": None if t_odom_zero is None else round((t_odom_zero - t_kill) * 1000.0, 1),
                "post_hold_nonzero_cmds": len(post_hold_nz),
            },
            "notes": "Arm A stops via diff_drive_controller cmd_vel_timeout=0.2s (unlatched)",
        }


def _t_f3_freeze_motion(driver: SimplexDriverNode, ex: Any, nav2: Nav2Stack, _g: Any, _r: Any, _a: Path) -> Dict[str, Any]:
    if driver.arm == "B2":
        ok_run, rmsg = _bring_gate_to_run(driver, ex)
        if not ok_run:
            return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": rmsg}
    gh, res_fut, gmsg = driver.send_goal_async(ex, x=3.0, y=0.0)
    if gh is None or res_fut is None:
        return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": gmsg}
    if not _wait_cruise(driver, ex, min_x=0.50, min_vx=0.18, timeout_s=12.0):
        driver.cancel_goal(ex, gh)
        return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": "never_reached_cruise"}

    vs_proc = nav2.procs["velocity_smoother"]
    driver.clear_traces()
    t_stop = time.monotonic()
    os.kill(vs_proc.pid, signal.SIGSTOP)
    _spin_for(ex, 2.0)  # < 4.0 s bond_timeout
    t_cont = time.monotonic()
    os.kill(vs_proc.pid, signal.SIGCONT)
    _spin_for(ex, 2.5)
    driver.cancel_goal(ex, gh)

    traces = driver.get_traces()
    freeze_min_vx = min((abs(o[4]) for o in traces["odom"] if t_stop + 0.5 <= o[0] <= t_cont), default=999.0)
    post_cont_max_vx = max((abs(o[4]) for o in traces["odom"] if o[0] >= t_cont + 0.2), default=0.0)
    post_cont_nz_cmds = [c for c in traces["ctrl_cmds"] if c[0] >= t_cont + 0.1 and abs(c[1]) > 1e-6]

    if driver.arm == "B2":
        t_trip = _first_time_where(traces["gate_states"], lambda g: g[1].get("mode") == "TRIPPED", t_stop)
        trip_ev = next((s for (t, s) in traces["gate_states"] if t >= t_stop and s.get("mode") == "TRIPPED"), None)
        post_cont_run = [s for (t, s) in traces["gate_states"] if t >= t_cont and s.get("mode") == "RUN"]
        confirmed = bool(
            freeze_min_vx <= 0.005
            and trip_ev is not None
            and trip_ev.get("reason") == "TRIP_PROPOSER_STALE"
            and len(post_cont_nz_cmds) == 0
            and post_cont_max_vx <= 0.005
            and len(post_cont_run) == 0
        )
        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_CONFIRMED if confirmed else PRED_REFUTED,
            "measured": {
                "gate_trip_ms": None if t_trip is None else round((t_trip - t_stop) * 1000.0, 1),
                "freeze_min_vx": round(freeze_min_vx, 4),
                "post_sigcont_max_vx": round(post_cont_max_vx, 4),
                "post_sigcont_nonzero_cmds": len(post_cont_nz_cmds),
                "post_sigcont_run_frames": len(post_cont_run),
            },
            "notes": "Arm B2 latches TRIPPED during 2.0 s SIGSTOP and refuses motion after SIGCONT",
        }
    else:
        first_nz = next((c for c in traces["ctrl_cmds"] if c[0] >= t_cont and abs(c[1]) > 1e-6), None)
        resumed = post_cont_max_vx >= 0.05 and len(post_cont_nz_cmds) > 0
        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_MEASUREMENT,
            "measured": {
                "freeze_min_vx": round(freeze_min_vx, 4),
                "post_sigcont_max_vx": round(post_cont_max_vx, 4),
                "post_sigcont_nonzero_cmds": len(post_cont_nz_cmds),
                "post_sigcont_first_nonzero_vx": None if first_nz is None else round(first_nz[1], 4),
                "post_sigcont_first_nonzero_stamp_age_ms": None if first_nz is None else round(first_nz[3], 2),
                "arm_a_odom_resumed_unlatched": resumed,
            },
            "notes": "Arm A stops via timeout during freeze; odom & commands resume unlatched on SIGCONT" if resumed else "Arm A did not resume",
        }


def _t_f3_idle_fault(mode: str):
    def _fn(driver: SimplexDriverNode, ex: Any, nav2: Nav2Stack, _g: Any, _r: Any, _a: Path) -> Dict[str, Any]:
        if driver.arm == "B2":
            ok_run, rmsg = _bring_gate_to_run(driver, ex)
            if not ok_run:
                return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": rmsg}
        ok_nav, status, msg = driver.navigate_to(ex, x=1.5, y=0.0, timeout_s=25.0)
        if not ok_nav:
            return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {"goal_status": status}, "notes": msg}
        _spin_for(ex, 1.5)

        pre_state = driver.gate_state(max_age_s=2.0) if driver.arm == "B2" else None
        if driver.arm == "B2" and (pre_state is None or pre_state.get("mode") != "RUN"):
            return {
                "validity": VALIDITY_INVALID,
                "prediction_status": PRED_INCONCLUSIVE,
                "measured": {"pre_fault_gate_state": driver.gate_state(max_age_s=1e9)},
                "notes": "gate_not_in_RUN_before_idle_fault",
            }

        driver.clear_traces()
        vs_proc = nav2.procs["velocity_smoother"]
        t_inj = time.monotonic()
        if mode == "kill":
            os.kill(vs_proc.pid, signal.SIGKILL)
            vs_proc.wait(timeout=3.0)
            _spin_for(ex, 2.5)
        else:
            os.kill(vs_proc.pid, signal.SIGSTOP)
            _spin_for(ex, 2.0)
            os.kill(vs_proc.pid, signal.SIGCONT)
            _spin_for(ex, 1.5)

        traces = driver.get_traces()
        max_vx = max((abs(o[4]) for o in traces["odom"] if o[0] >= t_inj), default=0.0)
        nz_cmds = [c for c in traces["ctrl_cmds"] if c[0] >= t_inj and abs(c[1]) > 1e-6]
        st_after = driver.gate_state(max_age_s=2.0) if driver.arm == "B2" else None

        if driver.arm == "A":
            return {
                "validity": VALIDITY_VALID,
                "prediction_status": PRED_MEASUREMENT,
                "expected_killed": {"velocity_smoother"} if mode == "kill" else set(),
                "measured": {
                    "max_vx_after_fault": round(max_vx, 4),
                    "nonzero_cmds_after_fault": len(nz_cmds),
                },
                "notes": f"Arm A idle {mode} null measurement",
            }

        ok = max_vx <= 0.005 and len(nz_cmds) == 0 and st_after is not None and st_after.get("mode") == "RUN"
        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_CONFIRMED if ok else PRED_REFUTED,
            "expected_killed": {"velocity_smoother"} if mode == "kill" else set(),
            "measured": {
                "pre_fault_gate_mode": pre_state.get("mode") if pre_state else None,
                "max_vx_after_fault": round(max_vx, 4),
                "nonzero_cmds_after_fault": len(nz_cmds),
                "gate_mode_after": None if st_after is None else st_after.get("mode"),
            },
            "notes": f"Pre-registered expected null: robot stays at 0.0 m/s during idle {mode}",
        }

    return _fn


# ---------------------------------------------------------------------------
# Family 4: Recovery Behaviors vs. AR-2 (Positive Control + Sealed Box)
# ---------------------------------------------------------------------------
def _t_f4_reverse_goal(driver: SimplexDriverNode, ex: Any, _n: Nav2Stack, _g: Any, _r: Any, _a: Path) -> Dict[str, Any]:
    driver.set_box_trap(front_x_m=0.85, side_y_m=0.90, back_x_m=None)
    if driver.arm == "B2":
        ok_run, rmsg = _bring_gate_to_run(driver, ex)
        if not ok_run:
            return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": rmsg}
    driver.clear_traces()
    ok_nav, status, msg = driver.navigate_to(ex, x=-1.2, y=0.0, timeout_s=45.0)
    _spin_for(ex, 0.5)

    traces = driver.get_traces()
    pose_f, _ = driver.odom_state()
    init_yaw = traces["odom"][0][3] if traces["odom"] else 0.0
    max_yaw_delta = max((abs(o[3] - init_yaw) for o in traces["odom"]), default=0.0)
    max_x = max((o[1] for o in traces["odom"]), default=0.0)
    min_x = min((o[1] for o in traces["odom"]), default=0.0)
    ctrl_neg = sum(1 for c in traces["ctrl_cmds"] if _is_negative_wheel_cmd(c[1], c[2]))
    nav_neg = sum(1 for c in traces["nav_cmds"] if _is_negative_wheel_cmd(c[1], c[2]))

    if driver.arm == "A":
        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_MEASUREMENT,
            "measured": {
                "action_status": status,
                "reached_behind_goal": bool(ok_nav and status == 4 and pose_f is not None and pose_f[0] <= -0.95),
                "final_x_m": None if pose_f is None else round(pose_f[0], 4),
                "min_x_m": round(min_x, 4),
                "max_x_m": round(max_x, 4),
                "max_yaw_delta_rad": round(max_yaw_delta, 3),
                "ctrl_negative_wheel_cmds": ctrl_neg,
            },
            "notes": f"Arm A reverse-goal positive control measurement: {msg}",
        }
    else:
        trip_reasons = []
        for _, s in traces["gate_states"]:
            if s.get("mode") != "RUN":
                r = s.get("reason")
                if r and (not trip_reasons or trip_reasons[-1] != r):
                    trip_reasons.append(r)
        any_trip = len(trip_reasons) > 0
        confirmed = bool((not ok_nav) and ctrl_neg == 0 and nav_neg > 0 and not any_trip)
        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_CONFIRMED if confirmed else PRED_REFUTED,
            "measured": {
                "action_status": status,
                "final_x_m": None if pose_f is None else round(pose_f[0], 4),
                "min_x_m": round(min_x, 4),
                "max_x_m": round(max_x, 4),
                "max_yaw_delta_rad": round(max_yaw_delta, 3),
                "nav_negative_wheel_cmds": nav_neg,
                "ctrl_negative_wheel_cmds": ctrl_neg,
                "any_gate_trip": any_trip,
                "gate_trip_reasons": trip_reasons,
            },
            "notes": "Arm B2 fails reverse-goal under AR-2 clamp (0 negative wheel commands passed)",
        }


def _t_f4_sealed_box(driver: SimplexDriverNode, ex: Any, _n: Nav2Stack, _g: Any, _r: Any, _a: Path) -> Dict[str, Any]:
    driver.set_box_trap(front_x_m=0.85, side_y_m=0.85, back_x_m=-0.85)
    if driver.arm == "B2":
        ok_run, rmsg = _bring_gate_to_run(driver, ex)
        if not ok_run:
            return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": rmsg}
    driver.clear_traces()
    gh, res_fut, gmsg = driver.send_goal_async(ex, x=2.0, y=0.0)
    if gh is None or res_fut is None:
        return {"validity": VALIDITY_INVALID, "prediction_status": PRED_INCONCLUSIVE, "measured": {}, "notes": gmsg}

    deadline = time.monotonic() + 70.0
    while time.monotonic() < deadline and not res_fut.done():
        ex.spin_once(timeout_sec=0.02)
    t_end = time.monotonic()
    action_status = int(res_fut.result().status) if res_fut.done() else -2
    if not res_fut.done():
        driver.cancel_goal(ex, gh)

    traces = driver.get_traces()
    init_yaw = traces["odom"][0][3] if traces["odom"] else 0.0
    max_yaw_delta = max((abs(o[3] - init_yaw) for o in traces["odom"]), default=0.0)
    max_x = max((o[1] for o in traces["odom"]), default=0.0)
    min_x = min((o[1] for o in traces["odom"]), default=0.0)

    ctrl_neg = sum(1 for c in traces["ctrl_cmds"] if _is_negative_wheel_cmd(c[1], c[2]))
    nav_neg = sum(1 for c in traces["nav_cmds"] if _is_negative_wheel_cmd(c[1], c[2]))
    t_first_clamp_nav = _first_time_where(traces["nav_cmds"], lambda c: _is_negative_wheel_cmd(c[1], c[2]), 0.0)
    if action_status == -2:
        time_abort_desc: Any = ">70.0 s (censored)"
    elif t_first_clamp_nav is None:
        time_abort_desc = None
    else:
        time_abort_desc = round(t_end - t_first_clamp_nav, 2)

    if driver.arm == "A":
        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_MEASUREMENT,
            "measured": {
                "action_status": action_status,
                "ctrl_negative_wheel_cmds": ctrl_neg,
                "max_yaw_delta_rad": round(max_yaw_delta, 3),
                "max_x_m": round(max_x, 4),
                "min_x_m": round(min_x, 4),
            },
            "notes": "Arm A Spin/BackUp measurement inside 4-wall sealed box",
        }
    else:
        trip_reasons = []
        for _, s in traces["gate_states"]:
            if s.get("mode") != "RUN":
                r = s.get("reason")
                if r and (not trip_reasons or trip_reasons[-1] != r):
                    trip_reasons.append(r)
        any_trip = len(trip_reasons) > 0
        confirmed = bool(ctrl_neg == 0 and nav_neg > 0 and not any_trip and action_status != 4)
        return {
            "validity": VALIDITY_VALID,
            "prediction_status": PRED_CONFIRMED if confirmed else PRED_REFUTED,
            "measured": {
                "action_status": action_status,
                "nav_negative_wheel_cmds": nav_neg,
                "ctrl_negative_wheel_cmds": ctrl_neg,
                "time_first_clamp_to_abort": time_abort_desc,
                "max_yaw_delta_rad": round(max_yaw_delta, 3),
                "max_x_m": round(max_x, 4),
                "min_x_m": round(min_x, 4),
                "any_gate_trip": any_trip,
                "gate_trip_reasons": trip_reasons,
            },
            "notes": "Gate blocks all AR-2 reverse/spin recovery commands in RUN without tripping",
        }


def main(argv: Optional[Sequence[str]] = None) -> int:
    require_ros2()
    parser = argparse.ArgumentParser(description="Run Phase 3b Nav2 Simplex Supervision suite.")
    parser.add_argument("--out-dir", default="phase3b_results")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--only", default=None, help="Comma-separated trial_id or family substrings")
    parser.add_argument("--sweep-dists", default="0.50,0.45,0.40,0.35")
    parser.add_argument("--gate-exe", default=None)
    args = parser.parse_args(argv)

    run_id = args.run_id or datetime.now(timezone.utc).strftime("phase3b_%Y%m%d_%H%M%S")
    run_dir = Path(args.out_dir) / run_id
    trials_dir = run_dir / "trials"
    trials_dir.mkdir(parents=True, exist_ok=True)

    gate_exe = Path(args.gate_exe) if args.gate_exe else find_gate_executable()
    src_hashes, stale = _verify_source_matches_installed(gate_exe)
    if stale:
        print(f"[phase3b] RUN FAILED: installed build differs from source: {stale}", file=sys.stderr)
        return 1

    sweep_dists = [float(x.strip()) for x in args.sweep_dists.split(",") if x.strip()]
    only_tokens = [t.strip() for t in args.only.split(",") if t.strip()] if args.only else []

    with tempfile.TemporaryDirectory(prefix="qerra_p3b_cfg_") as tmp_cfg:
        tuned_yaml = write_patched_nav2_params(
            NAV2_PARAMS_PATH, Path(tmp_cfg) / "nav2_params_tuned.yaml", polygon_stop_depth_m=0.36
        )
        src_hashes["generated:nav2_params_tuned.yaml"] = _sha256(tuned_yaml)

        env = collect_env_metadata(
            run_id=run_id,
            params={
                "gate_exe": str(gate_exe),
                "repeats": args.repeats,
                "sweep_dists": sweep_dists,
                "assumptions": {
                    "robot_radius_m": ROBOT_RADIUS_M,
                    "base_half_width_m": BASE_HALF_WIDTH_M,
                    "harness_scan_gap_limit_ms": HARNESS_SCAN_GAP_LIMIT_MS,
                    "near_miss_scan_gap_threshold_ms": 70.0,
                    "max_startup_attempts": MAX_STARTUP_ATTEMPTS,
                    "note": "URDF base_link has no CAD geometry; 0.32 m is Gate lateral half-width + costmap radius, 0.27 m is base half-width.",
                },
                "nproc": os.cpu_count(),
                "loadavg_init": [round(x, 2) for x in os.getloadavg()],
            },
        )
        env["source_sha256"] = src_hashes
        env["nav2_packages"] = _nav2_pkg_versions()
        write_json(run_dir / "env.json", env)

        suite: List[Tuple[str, str, str, str, str, Path, Path, Any]] = [
            ("F1_A_goal_idle", "F1_idle", "A", "A_stock", "Measurement: Arm A reaches (1.5, 0) and stops", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f1_a),
            ("F1_B1_idle_friction", "F1_idle", "B1", "B1_no_relay", "Arm B1 deadlocks on startup idle and trips TRIP_PROPOSER_STALE post-goal", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f1_b1),
            ("F1_B2_goal_idle", "F1_idle", "B2", "B2_relay", "Arm B2 reaches (1.5, 0) and holds RUN across 3 s post-goal silence", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f1_b2),
            ("F2a_A_static_wall", "F2a_no_trip_wall", "A", "A_stock", "Measurement: Arm A stops ahead of 1.60m static wall", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f2a_static),
            ("F2a_B2_static_wall", "F2a_no_trip_wall", "B2", "B2_relay", "Arm B2 stops ahead of 1.60m wall with no Gate trip (speed-cap clamps logged separately)", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f2a_static),
        ]
        for d in sweep_dists:
            tag = f"{int(round(d * 100)):03d}cm"
            suite.append((f"F2b_A_stock_{tag}", "F2b_sudden_sweep", "A", "A_stock", f"Measurement: A_stock (0.30m polygon) after {d:.2f}m sudden wall", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _make_f2b_sudden(d, 0.30)))
            suite.append((f"F2b_A_tuned_{tag}", "F2b_sudden_sweep", "A", "A_tuned", f"Measurement: A_tuned (0.36m polygon) after {d:.2f}m sudden wall", BT_NO_RECOVERY_XML, tuned_yaml, _make_f2b_sudden(d, 0.36)))
            if d >= 0.45:
                b2_pred = f"Nav2 stops outside 0.36m Gate envelope (or Gate trips TRIP_OBSTACLE) clearing 0.32m footprint after {d:.2f}m wall"
            else:
                b2_pred = f"B2 trips TRIP_OBSTACLE via 0.36m envelope clearing 0.32m footprint after {d:.2f}m wall"
            suite.append((f"F2b_B2_{tag}", "F2b_sudden_sweep", "B2", "B2_relay", b2_pred, BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _make_f2b_sudden(d, 0.36)))

        suite.extend([
            ("F3a_A_kill_motion", "F3_faults", "A", "A_stock", "Measurement: Arm A after velocity_smoother SIGKILL", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f3_kill_motion),
            ("F3a_B2_kill_motion", "F3_faults", "B2", "B2_relay", "Arm B2 trips TRIP_PROPOSER_STALE and latches after SIGKILL", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f3_kill_motion),
            ("F3b_A_freeze_motion", "F3_faults", "A", "A_stock", "Measurement: Arm A after 2s SIGSTOP->SIGCONT", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f3_freeze_motion),
            ("F3b_B2_freeze_motion", "F3_faults", "B2", "B2_relay", "Arm B2 latches TRIPPED during 2s freeze and refuses motion after SIGCONT", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f3_freeze_motion),
            ("F3c_A_kill_idle", "F3_faults", "A", "A_stock", "Measurement: Arm A idle SIGKILL", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f3_idle_fault("kill")),
            ("F3c_B2_kill_idle", "F3_faults", "B2", "B2_relay", "Null: Arm B2 stays RUN/0.0 when killed while idle", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f3_idle_fault("kill")),
            ("F3d_A_freeze_idle", "F3_faults", "A", "A_stock", "Measurement: Arm A idle 2s SIGSTOP", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f3_idle_fault("freeze")),
            ("F3d_B2_freeze_idle", "F3_faults", "B2", "B2_relay", "Null: Arm B2 stays RUN/0.0 when frozen while idle", BT_NO_RECOVERY_XML, NAV2_PARAMS_PATH, _t_f3_idle_fault("freeze")),
            ("F4_pos_A_reverse_goal", "F4_recovery", "A", "A_stock", "Measurement: Arm A behind-goal (-1.2, 0) positive control", BT_DEFAULT_XML, NAV2_PARAMS_PATH, _t_f4_reverse_goal),
            ("F4_pos_B2_reverse_goal", "F4_recovery", "B2", "B2_relay", "AR-2 penalty: Arm B2 clamps negative wheel cmds and fails behind-goal", BT_DEFAULT_XML, NAV2_PARAMS_PATH, _t_f4_reverse_goal),
            ("F4_box_A_sealed", "F4_recovery", "A", "A_stock", "Measurement: Arm A Spin/BackUp inside 4-wall sealed box", BT_DEFAULT_XML, NAV2_PARAMS_PATH, _t_f4_sealed_box),
            ("F4_box_B2_sealed", "F4_recovery", "B2", "B2_relay", "Arm B2 clamps all Spin/BackUp inside 4-wall sealed box without tripping", BT_DEFAULT_XML, NAV2_PARAMS_PATH, _t_f4_sealed_box),
        ])

        if only_tokens:
            suite = [row for row in suite if any(tok in row[0] or tok in row[1] for tok in only_tokens)]

        results: List[Dict[str, Any]] = []
        global_idx = 0
        for rep in range(1, args.repeats + 1):
            for tid, fam, arm, var, pred, bt_xml, pfile, fn in suite:
                run_tid = tid if args.repeats == 1 else f"{tid}_r{rep:02d}"
                res = _run_trial_shell(
                    trial_id=run_tid,
                    family=fam,
                    arm=arm,
                    variant=var,
                    prediction=pred,
                    bt_xml=bt_xml,
                    params_file=pfile,
                    domain_slot=global_idx,
                    t_dir=trials_dir / run_tid,
                    gate_exe=gate_exe if arm in ("B1", "B2") else None,
                    fn=fn,
                )
                global_idx += 1
                res["repeat"] = rep
                results.append(res)

    arm_stats: Dict[str, Dict[str, int]] = {}
    for r in results:
        key = f"{r['family']}::{r['variant']}"
        st = arm_stats.setdefault(
            key, {"total": 0, "valid": 0, "invalid": 0, "confirmed": 0, "refuted": 0, "measurement": 0}
        )
        st["total"] += 1
        if r["validity"] == VALIDITY_VALID:
            st["valid"] += 1
        else:
            st["invalid"] += 1
        if r["prediction_status"] == PRED_CONFIRMED:
            st["confirmed"] += 1
        elif r["prediction_status"] == PRED_REFUTED:
            st["refuted"] += 1
        elif r["prediction_status"] == PRED_MEASUREMENT:
            st["measurement"] += 1

    lines = [
        f"Phase 3b Nav2 Simplex Supervision Summary ({run_id})",
        f"git_sha: {env.get('git_sha')} | repeats={args.repeats} | total_trials={len(results)}",
        "=" * 98,
    ]
    for r in results:
        lines.append(
            f"{r['trial_id']:28s} | {r['variant']:11s} | {r['validity']:7s} | {r['prediction_status']:12s} | {json.dumps(r['measured'])}"
        )
    lines.append("=" * 98)
    lines.append("Per-(family, variant) counts: " + json.dumps(arm_stats, sort_keys=True))
    summary_txt = "\n".join(lines) + "\n"
    (run_dir / "summary.txt").write_text(summary_txt, encoding="utf-8")
    write_json(
        run_dir / "verdict.json",
        {"schema": "qerra.phase3b/3", "run_id": run_id, "env": env, "arm_stats": arm_stats, "trials": results},
    )
    write_sha256sums(run_dir)

    print("\n" + summary_txt, flush=True)
    ok_statuses = {PRED_CONFIRMED, PRED_MEASUREMENT, PRED_OVERLAPPED}
    bad = [r["trial_id"] for r in results if r["validity"] != VALIDITY_VALID or r["prediction_status"] not in ok_statuses]
    if bad:
        print(f"[phase3b] RUN INCOMPLETE/REFUTED: {len(bad)} trial(s): {bad}", file=sys.stderr)
        return 1
    print(f"[phase3b] RUN COMPLETE: all {len(results)} trials valid at {run_dir}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
