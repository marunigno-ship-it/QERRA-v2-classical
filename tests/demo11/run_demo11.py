# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Runnable Demo 11 ROS 2 Jazzy falsification and integration suite (Phase 2).

Executes:
  - S1_sigkill: Direct OS SIGKILL of installed qerra_gate_node (N randomized trials + cmd_vel_timeout=0 control)
  - S2_sigstop: 5.0 s SIGSTOP -> SIGCONT process freeze & wake-up latch verification (+ max_run_tick_gap_ms=0 control) + gate_audit.jsonl replay
  - S3_decel:   Controller deceleration sweep against a shrinking simulated wall + gate_audit.jsonl replay

Usage (inside sourced ROS 2 Jazzy workspace):
    python3 -m tests.demo11.run_demo11
"""
from __future__ import annotations

import argparse
import hashlib
import os
import random
import shutil
import signal
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from gate.gate_core import d_stop_mm, wheel_to_mmps
from gate.gate_config import get_live_gate_params
from ros2.qerra_gate_node import twist_to_wheel_speeds
from tests.demo11.artifacts import (
    TraceRow,
    VERDICT_FAIL,
    VERDICT_INVALID,
    VERDICT_LIMIT_NOT_REPRODUCED,
    VERDICT_LIMIT_REPRODUCED,
    VERDICT_PASS,
    collect_env_metadata,
    compute_stats,
    make_trial_verdict,
    read_trace_csv,
    render_summary_txt,
    write_json,
    write_sha256sums,
    write_trace_csv,
)
from tests.demo11.observer import (
    BASE_YAML_PATH,
    ControllerSandbox,
    DECEL_YAML_PATH,
    Demo11DriverNode,
    ROS2_AVAILABLE,
    find_gate_executable,
    launch_gate_process,
    pid_alive,
    read_observer_counts,
    require_ros2,
    start_observer_process,
    stop_gate_process,
    stop_observer_process,
    write_patched_controller_yaml,
)
from tests.demo11.recompute import recompute_trial, verify_run_directory
from verify_log import extract_manifest_params, replay_log_file, verify_log_file

if ROS2_AVAILABLE:
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
else:
    rclpy = None
    SingleThreadedExecutor = None


def _wait_until(pred: Callable[[], bool], timeout_s: float, period_s: float = 0.02) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if pred():
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(period_s)


def _start_driver(driver: Demo11DriverNode) -> Tuple[Any, threading.Event, threading.Thread]:
    executor = SingleThreadedExecutor()
    executor.add_node(driver)
    stop_ev = threading.Event()

    def _spin() -> None:
        while not stop_ev.set() if False else (not stop_ev.is_set() and rclpy.ok()):
            try:
                executor.spin_once(timeout_sec=0.01)
            except Exception:
                return

    th = threading.Thread(target=_spin, daemon=True)
    th.start()
    return executor, stop_ev, th


def _stop_driver(driver: Demo11DriverNode, executor: Any, stop_ev: threading.Event, th: threading.Thread) -> None:
    driver.set_traffic(False)
    driver.disable_shrinking_wall()
    stop_ev.set()
    if th.is_alive():
        th.join(timeout=2.0)
    try:
        executor.shutdown()
    except Exception:
        pass
    try:
        driver.destroy_node()
    except Exception:
        pass


def _preflight_failed(why: str) -> Tuple[bool, str]:
    print(f"[demo11]   preflight failed: {why}", flush=True)
    return False, why


def _drive_to_steady_cruise(
    driver: Demo11DriverNode,
    gate_proc: Any,
    *,
    target_v: float,
    status_file: Optional[Path] = None,
) -> Tuple[bool, Optional[str]]:
    """Drives Gate from startup TRIPPED -> AWAITING_RESET -> RUN and confirms preflight."""
    driver.set_traffic(True, linear_x=target_v, angular_z=0.0)
    if not _wait_until(lambda: driver.gate_mode() == "AWAITING_RESET", 10.0):
        return _preflight_failed(f"gate_never_reached_awaiting_reset (mode={driver.gate_mode()})")

    def _try_reset() -> bool:
        driver.send_reset()
        time.sleep(0.12)
        return driver.gate_mode() == "RUN"

    if not _wait_until(_try_reset, 5.0, period_s=0.10):
        return _preflight_failed("operator_reset_not_accepted")

    def _cruise_ready() -> bool:
        vx = driver.odom_vx()
        return vx is not None and vx >= 0.90 * target_v

    if not _wait_until(_cruise_ready, 4.0):
        return _preflight_failed(f"target_speed_not_reached (odom={driver.odom_vx()})")
    time.sleep(0.10)

    vx = driver.odom_vx()
    pub_cnt = driver.controller_cmd_publishers_count()
    if not (
        vx is not None
        and vx >= 0.90 * target_v
        and pub_cnt == 1
        and pid_alive(gate_proc.pid)
        and gate_proc.pid != os.getpid()
    ):
        return _preflight_failed(f"odom={vx} cmd_publishers={pub_cnt} (need 1)")

    if status_file is not None:
        def _observer_connected() -> bool:
            c = read_observer_counts(status_file)
            return c.get("gate_cmd", 0) >= 3 and c.get("gate_state", 0) >= 3 and c.get("odom", 0) >= 3

        if not _wait_until(_observer_connected, 4.0, period_s=0.05):
            return _preflight_failed(f"observer_never_connected_to_gate ({read_observer_counts(status_file)})")

    return True, None


def _merge_observer_and_events(obs_csv: Path, extra_rows: Sequence[TraceRow], out_csv: Path) -> None:
    rows = read_trace_csv(obs_csv) if obs_csv.is_file() else []
    rows.extend(extra_rows)
    write_trace_csv(out_csv, rows)
    if obs_csv.is_file():
        obs_csv.unlink()


def _verify_flight_log(audit_path: Path) -> Dict[str, Any]:
    audit = verify_log_file(str(audit_path))
    if not audit.is_valid:
        return {"verified": False, "error": audit.error_message, "head_hash": audit.head_hash}
    try:
        params, _ = extract_manifest_params(str(audit_path))
        replay_ok, replayed_count, replay_err = replay_log_file(str(audit_path), params)
    except Exception as exc:
        return {"verified": False, "error": str(exc), "head_hash": audit.head_hash}
    return {
        "verified": bool(audit.is_valid and replay_ok),
        "records": audit.total_records,
        "replayed_cycles": replayed_count,
        "head_hash": audit.head_hash,
        "replay_error": replay_err or None,
    }


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _source_hashes(gate_exe: Path) -> Tuple[Dict[str, str], List[str]]:
    """Hashes the code that ran. Returns (hashes, installed files that differ from the source)."""
    root = Path(__file__).resolve().parents[2]
    names = [
        "gate/gate_core.py", "gate/gate_config.py", "gate/gate_lidar.py", "gate/gate_log.py",
        "ros2/qerra_gate_node.py", "verify_log.py",
        "tests/demo11/run_demo11.py", "tests/demo11/observer.py",
        "tests/demo11/recompute.py", "tests/demo11/artifacts.py",
    ]
    hashes = {n: _sha256(root / n) for n in names if (root / n).is_file()}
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


def _controller_settings(yaml_path: Path) -> Dict[str, Any]:
    """Reads the values S1 timing depends on from the YAML that is actually loaded."""
    import yaml

    dd = yaml.safe_load(Path(yaml_path).read_text(encoding="utf-8"))["diff_drive_controller"]["ros__parameters"]
    return {
        "cmd_vel_timeout_s": float(dd.get("cmd_vel_timeout", 0.5)),
        "velocity_rolling_window_size": int(dd.get("velocity_rolling_window_size", 10)),
    }


def _safe_domain(offset: int) -> int:
    """Maps trial offset into FastDDS-safe domain IDs [11..99]."""
    return 11 + (offset % 89)


def _run_s1_trials(
    *,
    trials_dir: Path,
    gate_exe: Path,
    cfg: argparse.Namespace,
    repeats: int,
    seed: int,
) -> List[Dict[str, Any]]:
    rng = random.Random(seed)
    results: List[Dict[str, Any]] = []

    for idx in range(1, repeats + 1):
        trial_id = f"S1_sigkill_{idx:02d}"
        t_dir = trials_dir / trial_id
        t_dir.mkdir(parents=True, exist_ok=True)
        obs_raw = t_dir / "_obs_raw.csv"
        ready_flag = t_dir / "_obs.ready"
        status_path = t_dir / "_obs_status.json"
        delay_s = round(rng.uniform(0.15, 0.85), 3)
        trial_domain = _safe_domain(idx)
        print(f"[demo11] running {trial_id} (domain={trial_domain}, delay={delay_s}s)...", flush=True)

        os.environ["ROS_DOMAIN_ID"] = str(trial_domain)
        with ControllerSandbox(BASE_YAML_PATH):
            rclpy.init(args=None, domain_id=trial_domain)
            driver = Demo11DriverNode(
                cmd_vel_in=cfg.cmd_vel_in,
                cmd_vel_in_type=cfg.cmd_vel_in_type,
                gate_cmd_topic=cfg.cmd_vel_out,
                odom_topic=cfg.odom_topic,
                scan_topic=cfg.scan_topic,
                reset_topic=cfg.reset_topic,
                state_topic=cfg.state_topic,
            )
            ex, stop_ev, th = _start_driver(driver)
            gate_proc = launch_gate_process(
                gate_exe,
                cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
                cmd_vel_out=cfg.cmd_vel_out, cmd_vel_out_type=cfg.cmd_vel_out_type,
                odom_topic=cfg.odom_topic, scan_topic=cfg.scan_topic,
                reset_topic=cfg.reset_topic, state_topic=cfg.state_topic,
                standstill_required=False,
                log_file=t_dir / "qerra_gate.log",
            )
            obs_proc = start_observer_process(
                obs_raw, ready_flag, status_file=status_path,
                cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
                gate_cmd_topic=cfg.cmd_vel_out, gate_cmd_type=cfg.cmd_vel_out_type,
                odom_topic=cfg.odom_topic, scan_topic=cfg.scan_topic, state_topic=cfg.state_topic,
            )
            events: List[TraceRow] = []
            preflight_ok = False
            preflight_note: Optional[str] = None
            rc = None
            try:
                preflight_ok, preflight_note = _drive_to_steady_cruise(
                    driver, gate_proc, target_v=0.20, status_file=status_path
                )
                if preflight_ok:
                    time.sleep(delay_s)
                    events.append(TraceRow(t_mono_ns=time.monotonic_ns(), source="fault_event", event="SIGKILL_SENT"))
                    os.kill(gate_proc.pid, signal.SIGKILL)
                    rc = gate_proc.wait(timeout=3.0)
                    if rc == -signal.SIGKILL and not pid_alive(gate_proc.pid):
                        events.append(TraceRow(t_mono_ns=time.monotonic_ns(), source="fault_event", event="SIGKILL_REAPED"))

                    def _stopped() -> bool:
                        vx = driver.odom_vx()
                        wl, wr = driver.wheel_velocities()
                        return (
                            vx is not None and abs(vx) <= 0.002
                            and wl is not None and abs(wl) <= 1e-3
                            and wr is not None and abs(wr) <= 1e-3
                        )

                    _wait_until(_stopped, 2.5)
                    time.sleep(0.5)  # keep recording: wheels and odom must stay at zero
            finally:
                stop_gate_process(gate_proc)
                stop_observer_process(obs_proc)
                ready_flag.unlink(missing_ok=True)
                status_path.unlink(missing_ok=True)
                status_path.with_suffix(".tmp").unlink(missing_ok=True)
                _stop_driver(driver, ex, stop_ev, th)
                if rclpy.ok():
                    rclpy.shutdown()

        _merge_observer_and_events(obs_raw, events, t_dir / "trace.csv")
        params_dict = {
            **_controller_settings(BASE_YAML_PATH),
            "is_control": False,
            "kill_delay_s": delay_s,
            "gate_pid": gate_proc.pid,
            "kill_returncode": rc,
            "ros_domain_id": trial_domain,
        }
        thresh_dict = {"max_wheel_stop_from_last_cmd_s": 0.30, "max_stop_from_last_cmd_s": 0.6}
        write_json(t_dir / "verdict.json", make_trial_verdict(
            scenario="S1_sigkill", trial=idx, trial_id=trial_id,
            claim="downstream controller cmd_vel_timeout brings wheels to zero after gate SIGKILL",
            preflight_ok=preflight_ok, params=params_dict, threshold=thresh_dict,
            measured={}, verdict=VERDICT_PASS, control_trial="S1_sigkill_ctrl_no_timeout",
            notes=preflight_note,
        ))
        verdict, measured, stored = recompute_trial(t_dir)
        stored["verdict"] = verdict
        stored["measured"] = measured
        write_json(t_dir / "verdict.json", stored)
        results.append(stored)
        print(f"[demo11]   -> {trial_id}: {verdict} {measured}", flush=True)

    # Control run: cmd_vel_timeout:=0.0 proves wheels are still turning 5.0 s after SIGKILL
    with tempfile.TemporaryDirectory(prefix="qerra_d11_s1ctrl_") as tmp:
        ctrl_yaml = write_patched_controller_yaml(BASE_YAML_PATH, Path(tmp) / "ctrl_no_timeout.yaml", cmd_vel_timeout_s=0.0)
        ctrl_domain = _safe_domain(35)
        trial_id = "S1_sigkill_ctrl_no_timeout"
        print(f"[demo11] running {trial_id} (domain={ctrl_domain}, 5.0s control)...", flush=True)
        os.environ["ROS_DOMAIN_ID"] = str(ctrl_domain)
        with ControllerSandbox(ctrl_yaml):
            rclpy.init(args=None, domain_id=ctrl_domain)
            driver = Demo11DriverNode(
                cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
                gate_cmd_topic=cfg.cmd_vel_out, odom_topic=cfg.odom_topic,
                scan_topic=cfg.scan_topic, reset_topic=cfg.reset_topic, state_topic=cfg.state_topic,
            )
            ex, stop_ev, th = _start_driver(driver)
            t_dir = trials_dir / trial_id
            t_dir.mkdir(parents=True, exist_ok=True)
            obs_raw = t_dir / "_obs_raw.csv"
            ready_flag = t_dir / "_obs.ready"
            status_path = t_dir / "_obs_status.json"
            gate_proc = launch_gate_process(
                gate_exe,
                cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
                cmd_vel_out=cfg.cmd_vel_out, cmd_vel_out_type=cfg.cmd_vel_out_type,
                odom_topic=cfg.odom_topic, scan_topic=cfg.scan_topic,
                reset_topic=cfg.reset_topic, state_topic=cfg.state_topic,
                standstill_required=False,
                log_file=t_dir / "qerra_gate.log",
            )
            obs_proc = start_observer_process(
                obs_raw, ready_flag, status_file=status_path,
                cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
                gate_cmd_topic=cfg.cmd_vel_out, gate_cmd_type=cfg.cmd_vel_out_type,
                odom_topic=cfg.odom_topic, scan_topic=cfg.scan_topic, state_topic=cfg.state_topic,
            )
            events = []
            preflight_ok = False
            preflight_note = None
            rc = None
            try:
                preflight_ok, preflight_note = _drive_to_steady_cruise(
                    driver, gate_proc, target_v=0.20, status_file=status_path
                )
                if preflight_ok:
                    time.sleep(0.3)
                    events.append(TraceRow(t_mono_ns=time.monotonic_ns(), source="fault_event", event="SIGKILL_SENT"))
                    os.kill(gate_proc.pid, signal.SIGKILL)
                    rc = gate_proc.wait(timeout=3.0)
                    if rc == -signal.SIGKILL and not pid_alive(gate_proc.pid):
                        events.append(TraceRow(t_mono_ns=time.monotonic_ns(), source="fault_event", event="SIGKILL_REAPED"))
                    time.sleep(5.0)
            finally:
                stop_gate_process(gate_proc)
                stop_observer_process(obs_proc)
                ready_flag.unlink(missing_ok=True)
                status_path.unlink(missing_ok=True)
                status_path.with_suffix(".tmp").unlink(missing_ok=True)
                _stop_driver(driver, ex, stop_ev, th)
                if rclpy.ok():
                    rclpy.shutdown()

            _merge_observer_and_events(obs_raw, events, t_dir / "trace.csv")
            write_json(t_dir / "verdict.json", make_trial_verdict(
                scenario="S1_sigkill", trial=repeats + 1, trial_id=trial_id,
                claim="with cmd_vel_timeout=0.0 wheels are still turning after SIGKILL",
                preflight_ok=preflight_ok,
                params={"cmd_vel_timeout_s": 0.0, "is_control": True, "gate_pid": gate_proc.pid, "kill_returncode": rc, "ros_domain_id": ctrl_domain},
                threshold={"min_still_turning_s": 4.5},
                measured={}, verdict=VERDICT_PASS, notes=preflight_note,
            ))
            verdict, measured, stored = recompute_trial(t_dir)
            stored["verdict"] = verdict
            stored["measured"] = measured
            write_json(t_dir / "verdict.json", stored)
            results.append(stored)
            print(f"[demo11]   -> {trial_id}: {verdict} {measured}", flush=True)

    return results


def _run_s2_trials(
    *,
    trials_dir: Path,
    gate_exe: Path,
    cfg: argparse.Namespace,
    repeats: int,
    freeze_s: float = 5.0,
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    s2_domain = _safe_domain(40)
    os.environ["ROS_DOMAIN_ID"] = str(s2_domain)

    runs: List[Tuple[str, int, float, bool]] = [
        (f"S2_sigstop_{idx:02d}", idx, -1.0, False) for idx in range(1, repeats + 1)
    ]
    runs.append(("S2_sigstop_ctrl_gap0", repeats + 1, 0.0, True))

    with ControllerSandbox(BASE_YAML_PATH):
        rclpy.init(args=None, domain_id=s2_domain)
        driver = Demo11DriverNode(
            cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
            gate_cmd_topic=cfg.cmd_vel_out, odom_topic=cfg.odom_topic,
            scan_topic=cfg.scan_topic, reset_topic=cfg.reset_topic, state_topic=cfg.state_topic,
        )
        ex, stop_ev, th = _start_driver(driver)
        try:
            for trial_id, idx, gap_ms, is_ctrl in runs:
                print(f"[demo11] running {trial_id} (domain={s2_domain}, gap_ms={gap_ms})...", flush=True)
                t_dir = trials_dir / trial_id
                t_dir.mkdir(parents=True, exist_ok=True)
                obs_raw = t_dir / "_obs_raw.csv"
                ready_flag = t_dir / "_obs.ready"
                status_path = t_dir / "_obs_status.json"
                audit_path = t_dir / "gate_audit.jsonl"

                gate_proc = launch_gate_process(
                    gate_exe,
                    cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
                    cmd_vel_out=cfg.cmd_vel_out, cmd_vel_out_type=cfg.cmd_vel_out_type,
                    odom_topic=cfg.odom_topic, scan_topic=cfg.scan_topic,
                    reset_topic=cfg.reset_topic, state_topic=cfg.state_topic,
                    standstill_required=True,
                    max_run_tick_gap_ms=gap_ms,
                    flight_log_path=str(audit_path),
                    log_file=t_dir / "qerra_gate.log",
                )
                obs_proc = start_observer_process(
                    obs_raw, ready_flag, status_file=status_path,
                    cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
                    gate_cmd_topic=cfg.cmd_vel_out, gate_cmd_type=cfg.cmd_vel_out_type,
                    odom_topic=cfg.odom_topic, scan_topic=cfg.scan_topic, state_topic=cfg.state_topic,
                )
                events: List[TraceRow] = []
                preflight_ok = False
                preflight_note: Optional[str] = None
                try:
                    preflight_ok, preflight_note = _drive_to_steady_cruise(
                        driver, gate_proc, target_v=0.20, status_file=status_path
                    )
                    if preflight_ok:
                        time.sleep(0.3)
                        events.append(TraceRow(t_mono_ns=time.monotonic_ns(), source="fault_event", event="SIGSTOP_SENT"))
                        os.kill(gate_proc.pid, signal.SIGSTOP)
                        time.sleep(freeze_s)
                        events.append(TraceRow(t_mono_ns=time.monotonic_ns(), source="fault_event", event="SIGCONT_SENT"))
                        os.kill(gate_proc.pid, signal.SIGCONT)

                        _wait_until(lambda: driver.gate_mode() == "AWAITING_RESET", 3.0)
                        time.sleep(0.15)
                        events.append(TraceRow(t_mono_ns=time.monotonic_ns(), source="fault_event", event="RESET_SENT"))

                        def _reset_ok() -> bool:
                            driver.send_reset()
                            time.sleep(0.12)
                            return driver.gate_mode() == "RUN"

                        _wait_until(_reset_ok, 3.0, period_s=0.10)
                        time.sleep(0.3)
                finally:
                    stop_gate_process(gate_proc)
                    stop_observer_process(obs_proc)
                    ready_flag.unlink(missing_ok=True)
                    status_path.unlink(missing_ok=True)
                    status_path.with_suffix(".tmp").unlink(missing_ok=True)
                    driver.set_traffic(False)

                _merge_observer_and_events(obs_raw, events, t_dir / "trace.csv")
                flight_info = _verify_flight_log(audit_path)
                write_json(t_dir / "verdict.json", make_trial_verdict(
                    scenario="S2_sigstop", trial=idx, trial_id=trial_id,
                    claim=(
                        "with the tick-overrun guard disabled the gate still latches after a 5s freeze "
                        "(stale sensor data trips first, so this pair does not test the guard)"
                        if is_ctrl else
                        "after 5s SIGSTOP freeze gate latches TRIPPED on wake-up with zero nonzero output until operator reset"
                    ),
                    preflight_ok=preflight_ok,
                    params={
                        "freeze_s": freeze_s,
                        "gate_pid": gate_proc.pid,
                        "max_run_tick_gap_ms": gap_ms,
                        "is_control": is_ctrl,
                        "ros_domain_id": s2_domain,
                    },
                    threshold={"min_freeze_s": 4.5},
                    measured={}, verdict=VERDICT_PASS, notes=preflight_note,
                ))
                verdict, measured, stored = recompute_trial(t_dir)
                measured["flight_log"] = flight_info
                if not flight_info.get("verified", False) and verdict != VERDICT_INVALID:
                    verdict = VERDICT_FAIL
                stored["verdict"] = verdict
                stored["measured"] = measured
                write_json(t_dir / "verdict.json", stored)
                results.append(stored)
                print(
                    f"[demo11]   -> {trial_id}: {verdict} reason={measured.get('trip_reason')} "
                    f"nonzero={measured.get('post_sigcont_nonzero_cmds')}",
                    flush=True,
                )

                _wait_until(lambda: driver.controller_cmd_publishers_count() == 0, 5.0)
                _wait_until(lambda: (driver.odom_vx() is not None and abs(driver.odom_vx()) <= 0.005), 2.0)
        finally:
            _stop_driver(driver, ex, stop_ev, th)
            if rclpy.ok():
                rclpy.shutdown()
    return results


def _run_s3_trials(
    *,
    trials_dir: Path,
    gate_exe: Path,
    cfg: argparse.Namespace,
    speeds: Sequence[float],
    decels: Sequence[float],
) -> List[Dict[str, Any]]:
    results: List[Dict[str, Any]] = []
    live_params = get_live_gate_params(682, t_react_us=96_000)
    trial_num = 0

    for d_idx, decel in enumerate(decels):
        s3_domain = _safe_domain(50 + d_idx)
        os.environ["ROS_DOMAIN_ID"] = str(s3_domain)
        with tempfile.TemporaryDirectory(prefix=f"qerra_d11_s3_{decel:.2f}_") as tmp:
            yaml_path = write_patched_controller_yaml(
                DECEL_YAML_PATH,
                Path(tmp) / f"decel_{decel:.2f}.yaml",
                max_deceleration=decel,
                max_acceleration=1.0,
                rolling_window=1,
            )
            with ControllerSandbox(yaml_path):
                rclpy.init(args=None, domain_id=s3_domain)
                driver = Demo11DriverNode(
                    cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
                    gate_cmd_topic=cfg.cmd_vel_out, odom_topic=cfg.odom_topic,
                    scan_topic=cfg.scan_topic, reset_topic=cfg.reset_topic, state_topic=cfg.state_topic,
                )
                ex, stop_ev, th = _start_driver(driver)
                try:
                    for speed in speeds:
                        trial_num += 1
                        w_l, w_r = twist_to_wheel_speeds(speed, 0.0)
                        v_mmps = wheel_to_mmps(live_params, max(w_l, w_r))
                        d_stop = d_stop_mm(live_params, v_mmps)
                        base_allowance_mm = float((v_mmps * v_mmps + 999) // 1000)
                        react_mm = d_stop - 300 - int(base_allowance_mm)
                        step_tol_mm = round(speed * 0.02 * 1000.0, 2)
                        allowance_mm = base_allowance_mm + step_tol_mm
                        is_limit_test = decel < 0.5 - 1e-9

                        trial_id = f"S3_decel_v{speed:.3f}_d{decel:.2f}"
                        print(f"[demo11] running {trial_id} (domain={s3_domain})...", flush=True)
                        t_dir = trials_dir / trial_id
                        t_dir.mkdir(parents=True, exist_ok=True)
                        obs_raw = t_dir / "_obs_raw.csv"
                        ready_flag = t_dir / "_obs.ready"
                        status_path = t_dir / "_obs_status.json"
                        audit_path = t_dir / "gate_audit.jsonl"

                        gate_proc = launch_gate_process(
                            gate_exe,
                            cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
                            cmd_vel_out=cfg.cmd_vel_out, cmd_vel_out_type=cfg.cmd_vel_out_type,
                            odom_topic=cfg.odom_topic, scan_topic=cfg.scan_topic,
                            reset_topic=cfg.reset_topic, state_topic=cfg.state_topic,
                            standstill_required=True,
                            flight_log_path=str(audit_path),
                            log_file=t_dir / "qerra_gate.log",
                        )
                        obs_proc = start_observer_process(
                            obs_raw, ready_flag, status_file=status_path,
                            cmd_vel_in=cfg.cmd_vel_in, cmd_vel_in_type=cfg.cmd_vel_in_type,
                            gate_cmd_topic=cfg.cmd_vel_out, gate_cmd_type=cfg.cmd_vel_out_type,
                            odom_topic=cfg.odom_topic, scan_topic=cfg.scan_topic, state_topic=cfg.state_topic,
                        )
                        preflight_ok = False
                        preflight_note: Optional[str] = None
                        try:
                            preflight_ok, preflight_note = _drive_to_steady_cruise(
                                driver, gate_proc, target_v=speed, status_file=status_path
                            )
                            if preflight_ok:
                                driver.enable_shrinking_wall(initial_wall_m=1.15)
                                tripped = _wait_until(lambda: driver.gate_mode() == "TRIPPED", 10.0)
                                if tripped:
                                    max_ramp_s = (speed / max(decel, 0.02)) + 2.0
                                    _wait_until(
                                        lambda: (driver.odom_vx() is not None and abs(driver.odom_vx()) <= 0.001),
                                        max_ramp_s,
                                    )
                                    time.sleep(0.25)
                        finally:
                            driver.disable_shrinking_wall()
                            stop_gate_process(gate_proc)
                            stop_observer_process(obs_proc)
                            ready_flag.unlink(missing_ok=True)
                            status_path.unlink(missing_ok=True)
                            status_path.with_suffix(".tmp").unlink(missing_ok=True)
                            driver.set_traffic(False)

                        _merge_observer_and_events(obs_raw, [], t_dir / "trace.csv")
                        flight_info = _verify_flight_log(audit_path)
                        default_verdict = VERDICT_LIMIT_REPRODUCED if is_limit_test else VERDICT_PASS
                        write_json(t_dir / "verdict.json", make_trial_verdict(
                            scenario="S3_decel", trial=trial_num, trial_id=trial_id,
                            claim="ramp distance on mock hardware stays within a_design allowance plus 1 controller step",
                            preflight_ok=preflight_ok,
                            params={
                                "speed_mps": speed,
                                "decel_mps2": decel,
                                "is_limit_test": is_limit_test,
                                "d_stop_mm": d_stop,
                                "react_mm": react_mm,
                                "ros_domain_id": s3_domain,
                            },
                            threshold={
                                "brake_mm_max": allowance_mm,
                                "design_allowance_mm": base_allowance_mm,
                                "step_tolerance_mm": step_tol_mm,
                                "margin_mm": 300.0,
                            },
                            measured={}, verdict=default_verdict,
                            control_trial=f"S3_decel_v{speed:.3f}_d0.50" if is_limit_test else None,
                            notes=preflight_note,
                        ))
                        verdict, measured, stored = recompute_trial(t_dir)
                        measured["flight_log"] = flight_info
                        if not flight_info.get("verified", False) and verdict != VERDICT_INVALID:
                            verdict = VERDICT_FAIL
                        stored["verdict"] = verdict
                        stored["measured"] = measured
                        write_json(t_dir / "verdict.json", stored)
                        results.append(stored)
                        print(
                            f"[demo11]   -> {trial_id}: {verdict} brake={measured.get('brake_mm')}mm "
                            f"clr={measured.get('clearance_mm')}mm contact={measured.get('contact')}"
                            + (f" reason={measured['reason']}" if "reason" in measured else ""),
                            flush=True,
                        )

                        _wait_until(lambda: driver.controller_cmd_publishers_count() == 0, 5.0)
                        _wait_until(lambda: (driver.odom_vx() is not None and abs(driver.odom_vx()) <= 0.005), 3.0)
                finally:
                    _stop_driver(driver, ex, stop_ev, th)
                    if rclpy.ok():
                        rclpy.shutdown()

    return results


def _agg_verdict(items: Sequence[Dict[str, Any]], expected: Tuple[str, ...]) -> str:
    """One verdict for a summary row. No trials means no evidence, never PASS."""
    vs = [x["verdict"] for x in items]
    if not vs or VERDICT_INVALID in vs:
        return VERDICT_INVALID
    if any(v not in expected for v in vs):
        return VERDICT_FAIL
    for outcome in (VERDICT_LIMIT_REPRODUCED, VERDICT_LIMIT_NOT_REPRODUCED):
        if outcome in vs:
            return outcome
    return VERDICT_PASS


def _run_status(
    trials: Sequence[Dict[str, Any]], summaries: Sequence[Dict[str, Any]]
) -> Tuple[int, str]:
    """Exit code and final line. A bad trial or a bad/empty scenario fails the run."""
    if not trials:
        return 1, "[demo11] RUN FAILED: no trials were executed"
    accepted = (VERDICT_PASS, VERDICT_LIMIT_REPRODUCED, VERDICT_LIMIT_NOT_REPRODUCED)
    bad = [f"{t['trial_id']}={t['verdict']}" for t in trials if t["verdict"] not in accepted]
    if bad:
        return 1, f"[demo11] RUN FAILED: {len(bad)} of {len(trials)} trials: " + ", ".join(bad)
    rows = [
        f"{s['scenario']}={s['verdict']}"
        for s in summaries
        if s["verdict"] not in accepted
    ]
    if rows:
        return 1, "[demo11] RUN FAILED: scenario(s): " + ", ".join(rows)
    counts = ", ".join(
        f"{v}={sum(t['verdict'] == v for t in trials)}" for v in accepted
    )
    return 0, f"[demo11] RUN COMPLETE: no FAIL or INVALID in {len(trials)} trials ({counts})"


def main(argv: Optional[Sequence[str]] = None) -> int:
    require_ros2()
    parser = argparse.ArgumentParser(description="Run Demo 11 Phase 2 falsification benchmark.")
    parser.add_argument("--out-dir", default="demo11_results")
    parser.add_argument("--run-id", default=None)
    parser.add_argument("--s1-repeats", type=int, default=20)
    parser.add_argument("--s2-repeats", type=int, default=15)
    parser.add_argument("--s2-freeze-s", type=float, default=5.0)
    parser.add_argument("--s3-speeds", default="0.20,0.294")
    parser.add_argument("--s3-decels", default="0.50,0.25,0.15,0.10,0.08,0.05")
    parser.add_argument("--seed", type=int, default=20261213)
    parser.add_argument("--require-git-sha", action="store_true")
    parser.add_argument("--gate-exe", default=None)
    parser.add_argument("--cmd-vel-in", default="/cmd_vel")
    parser.add_argument("--cmd-vel-in-type", default="twist")
    parser.add_argument("--cmd-vel-out", default="/diff_drive_controller/cmd_vel")
    parser.add_argument("--cmd-vel-out-type", default="twist_stamped")
    parser.add_argument("--odom-topic", default="/diff_drive_controller/odom")
    parser.add_argument("--scan-topic", default="/scan")
    parser.add_argument("--reset-topic", default="/gate/reset")
    parser.add_argument("--state-topic", default="/gate/state")
    args = parser.parse_args(argv)

    run_id = args.run_id or datetime.now(timezone.utc).strftime("demo11_%Y%m%d_%H%M%S")
    run_dir = Path(args.out_dir) / run_id
    trials_dir = run_dir / "trials"
    trials_dir.mkdir(parents=True, exist_ok=True)

    gate_exe = Path(args.gate_exe) if args.gate_exe else find_gate_executable()
    speeds = [float(x.strip()) for x in args.s3_speeds.split(",") if x.strip()]
    decels = [float(x.strip()) for x in args.s3_decels.split(",") if x.strip()]

    source_sha256, stale = _source_hashes(gate_exe)
    if stale:
        print(f"[demo11] RUN FAILED: installed build differs from source: {stale}", file=sys.stderr)
        return 1
    config_dir = run_dir / "config"
    config_dir.mkdir(exist_ok=True)
    for src in (BASE_YAML_PATH, DECEL_YAML_PATH, BASE_YAML_PATH.parent / "diff_drive.urdf"):
        shutil.copyfile(src, config_dir / src.name)

    env = collect_env_metadata(
        run_id=run_id,
        params={
            "s1_repeats": args.s1_repeats,
            "s2_repeats": args.s2_repeats,
            "s2_freeze_s": args.s2_freeze_s,
            "s3_speeds": speeds,
            "s3_decels": decels,
            "seed": args.seed,
            "gate_exe": str(gate_exe),
        },
    )
    env["source_sha256"] = source_sha256
    if args.require_git_sha and env.get("git_sha") in (None, "", "unknown"):
        print("[demo11] RUN FAILED: --require-git-sha set but git_sha is unknown", file=sys.stderr)
        return 1
    write_json(run_dir / "env.json", env)

    s1_res = _run_s1_trials(
        trials_dir=trials_dir, gate_exe=gate_exe, cfg=args, repeats=args.s1_repeats, seed=args.seed
    )
    s2_res = _run_s2_trials(
        trials_dir=trials_dir, gate_exe=gate_exe, cfg=args, repeats=args.s2_repeats, freeze_s=args.s2_freeze_s
    )
    s3_res = _run_s3_trials(
        trials_dir=trials_dir, gate_exe=gate_exe, cfg=args, speeds=speeds, decels=decels
    )

    s1_nom = [r for r in s1_res if not r["params"].get("is_control")]
    s1_ctrl = [r for r in s1_res if r["params"].get("is_control")]
    s1_times = [r["measured"]["time_from_last_cmd_to_zero_s"] for r in s1_nom if "time_from_last_cmd_to_zero_s" in r["measured"]]
    s2_nom = [r for r in s2_res if not r["params"].get("is_control")]
    s2_ctrl = [r for r in s2_res if r["params"].get("is_control")]
    s2_freezes = [r["measured"]["freeze_duration_s"] for r in s2_nom if "freeze_duration_s" in r["measured"]]

    summaries = [
        {
            "scenario": "S1_sigkill_timeout",
            "verdict": _agg_verdict(s1_nom, (VERDICT_PASS,)),
            "trial_count": len(s1_nom),
            "stats": compute_stats(s1_times),
            "metric_label": "stop_from_last_cmd_s",
        },
        {
            "scenario": "S1_sigkill_ctrl_notimeout",
            "verdict": _agg_verdict(s1_ctrl, (VERDICT_PASS,)),
            "trial_count": len(s1_ctrl),
            "stats": compute_stats([r["measured"].get("still_turning_after_s", 0.0) for r in s1_ctrl]),
            "metric_label": "still_turning_after_s",
        },
        {
            "scenario": "S2_sigstop_5s",
            "verdict": _agg_verdict(s2_nom, (VERDICT_PASS,)),
            "trial_count": len(s2_nom),
            "stats": compute_stats(s2_freezes),
            "metric_label": "freeze_duration_s",
        },
        {
            "scenario": "S2_sigstop_ctrl_gap0",
            "verdict": _agg_verdict(s2_ctrl, (VERDICT_PASS,)),
            "trial_count": len(s2_ctrl),
            "stats": compute_stats([r["measured"].get("freeze_duration_s", 0.0) for r in s2_ctrl]),
            "metric_label": "freeze_duration_s",
        },
    ]
    for r in s3_res:
        b_val = r["measured"].get("brake_mm")
        c_val = r["measured"].get("clearance_mm")
        summaries.append({
            "scenario": r["trial_id"],
            "verdict": r["verdict"],
            "trial_count": 1,
            "stats": compute_stats([b_val]) if b_val is not None else None,
            "metric_label": f"brake_mm (clr={c_val}mm, contact={r['measured'].get('contact')})",
        })

    summary_text = render_summary_txt(run_id=run_id, git_sha=env["git_sha"], scenario_summaries=summaries)
    (run_dir / "summary.txt").write_text(summary_text, encoding="utf-8")
    write_json(run_dir / "verdict.json", {
        "schema": "qerra.demo11/1",
        "run_id": run_id,
        "git_sha": env["git_sha"],
        "summaries": summaries,
        "trials": s1_res + s2_res + s3_res,
    })
    write_sha256sums(run_dir)

    print(summary_text, flush=True)
    for r in s2_res + s3_res:
        fl = r.get("measured", {}).get("flight_log", {})
        print(f"[audit] {r['trial_id']}: verified={fl.get('verified')} head_hash={fl.get('head_hash')}", flush=True)

    ok, _, errs = verify_run_directory(run_dir)
    if not ok:
        print("[demo11] RECOMPUTE VERIFICATION FAILED:", "; ".join(errs), file=sys.stderr)
        return 1
    exit_code, status_line = _run_status(s1_res + s2_res + s3_res, summaries)
    print(status_line, flush=True)
    print(f"[demo11] evidence bundle written and recompute-verified at {run_dir}", flush=True)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
