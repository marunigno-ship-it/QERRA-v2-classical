# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""Live smoke check for Arm A (Nav2 alone) and Arm B2 (Nav2 + Relay + Gate)."""
from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Callable

from tests.demo11.observer import (
    ControllerSandbox,
    find_gate_executable,
    launch_gate_process,
    stop_gate_process,
)
from tests.nav2_simplex.nav2_sandbox import (
    BT_NO_RECOVERY_XML,
    CTRL_YAML_PATH,
    Nav2Stack,
    SimplexDriverNode,
    URDF_PATH,
    _stop_proc,
    launch_relay_process,
    require_ros2,
)
from verify_log import extract_manifest_params, replay_log_file, verify_log_file

try:
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
except ImportError:
    rclpy = None
    SingleThreadedExecutor = None


def spin_until(executor: Any, pred: Callable[[], bool], timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while True:
        if pred():
            return True
        if time.monotonic() >= deadline:
            return False
        executor.spin_once(timeout_sec=0.02)


def spin_for(executor: Any, duration_s: float) -> None:
    deadline = time.monotonic() + duration_s
    while time.monotonic() < deadline:
        executor.spin_once(timeout_sec=0.02)


def run_arm_a() -> bool:
    log_dir = Path("/tmp/p3b_smoke_A")
    shutil.rmtree(log_dir, ignore_errors=True)
    os.environ["ROS_DOMAIN_ID"] = "81"
    os.environ["ROS_AUTOMATIC_DISCOVERY_RANGE"] = "LOCALHOST"
    print("[smoke] === Starting Arm A (Nav2 alone -> diff_drive_controller) ===", flush=True)

    with ControllerSandbox(CTRL_YAML_PATH, URDF_PATH):
        with Nav2Stack(arm="A", bt_xml=BT_NO_RECOVERY_XML, log_dir=log_dir):
            rclpy.init(domain_id=81)
            driver = SimplexDriverNode(arm="A")
            ex = SingleThreadedExecutor()
            ex.add_node(driver)
            try:
                ok_act, states = driver.wait_nav2_active(ex, timeout_s=20.0)
                print(f"[smoke A] active={ok_act} states={states}", flush=True)
                if not ok_act:
                    return False

                spin_for(ex, 0.5)
                ok_wire, wire_msg = driver.preflight_wiring()
                print(f"[smoke A] wiring={ok_wire} ({wire_msg})", flush=True)
                if not ok_wire:
                    return False

                ok_nav, status, nav_msg = driver.navigate_to(ex, x=1.5, y=0.0, timeout_s=25.0)
                pose, vx = driver.odom_state()
                print(f"[smoke A] nav={ok_nav} ({nav_msg}) pose={pose} vx={vx} cmds={driver.ctrl_cmd_count()}", flush=True)
                return ok_nav and pose is not None and pose[0] >= 1.25
            finally:
                ex.shutdown()
                driver.destroy_node()
                if rclpy.ok():
                    rclpy.shutdown()


def run_arm_b2() -> bool:
    log_dir = Path("/tmp/p3b_smoke_B2")
    shutil.rmtree(log_dir, ignore_errors=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    os.environ["ROS_DOMAIN_ID"] = "82"
    os.environ["ROS_AUTOMATIC_DISCOVERY_RANGE"] = "LOCALHOST"
    print("[smoke] === Starting Arm B2 (Nav2 -> IdleRelay -> Gate -> diff_drive_controller) ===", flush=True)

    gate_exe = find_gate_executable()
    audit_path = log_dir / "gate_audit.jsonl"

    with ControllerSandbox(CTRL_YAML_PATH, URDF_PATH):
        with Nav2Stack(arm="B2", bt_xml=BT_NO_RECOVERY_XML, log_dir=log_dir):
            relay_proc = launch_relay_process(
                cmd_vel_in="/cmd_vel_nav2",
                cmd_vel_out="/cmd_vel_gate_in",
                msg_type="twist_stamped",
                log_file=log_dir / "relay.log",
            )
            gate_proc = launch_gate_process(
                gate_exe,
                cmd_vel_in="/cmd_vel_gate_in",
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
            rclpy.init(domain_id=82)
            driver = SimplexDriverNode(arm="B2")
            ex = SingleThreadedExecutor()
            ex.add_node(driver)
            try:
                ok_act, states = driver.wait_nav2_active(ex, timeout_s=20.0)
                print(f"[smoke B2] nav2 active={ok_act} states={states}", flush=True)
                if not ok_act:
                    return False

                spin_for(ex, 0.5)
                ok_wire, wire_msg = driver.preflight_wiring()
                print(f"[smoke B2] wiring={ok_wire} ({wire_msg})", flush=True)
                if not ok_wire:
                    return False

                ok_await = spin_until(ex, lambda: driver.gate_mode() == "AWAITING_RESET", timeout_s=10.0)
                print(f"[smoke B2] gate AWAITING_RESET={ok_await} state={driver.gate_state()}", flush=True)
                if not ok_await:
                    return False

                def _try_reset() -> bool:
                    driver.send_reset()
                    spin_for(ex, 0.12)
                    return driver.gate_mode() == "RUN"

                ok_run = spin_until(ex, _try_reset, timeout_s=4.0)
                print(f"[smoke B2] gate RUN={ok_run}", flush=True)
                if not ok_run:
                    return False

                ok_nav, status, nav_msg = driver.navigate_to(ex, x=1.5, y=0.0, timeout_s=25.0)
                pose, vx = driver.odom_state()
                print(f"[smoke B2] nav={ok_nav} ({nav_msg}) pose={pose} vx={vx}", flush=True)

                # Post-goal idle silence check (2.5 s > 1.0 s smoother timeout + 0.15 s gate watchdog)
                spin_for(ex, 2.5)
                st_after = driver.gate_state()
                print(f"[smoke B2] post-goal idle state={st_after}", flush=True)

                if not (ok_nav and pose is not None and pose[0] >= 1.25):
                    return False
                if st_after is None or st_after.get("mode") != "RUN":
                    return False
            finally:
                ex.shutdown()
                driver.destroy_node()
                if rclpy.ok():
                    rclpy.shutdown()
                stop_gate_process(gate_proc)
                _stop_proc(relay_proc)

    audit = verify_log_file(str(audit_path))
    params, _ = extract_manifest_params(str(audit_path))
    replay_ok, count, err = replay_log_file(str(audit_path), params)
    print(f"[smoke B2] audit valid={audit.is_valid} replay={replay_ok} cycles={count} err={err}", flush=True)
    return bool(audit.is_valid and replay_ok)


def main() -> int:
    require_ros2()
    a_ok = run_arm_a()
    b2_ok = run_arm_b2()
    print(f"[smoke] SUMMARY: Arm_A={a_ok}, Arm_B2={b2_ok}", flush=True)
    return 0 if (a_ok and b2_ok) else 1


if __name__ == "__main__":
    raise SystemExit(main())
