# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Demo 11 independent ROS 2 observer process, controller sandbox, and direct Gate launcher.

Can be executed as a standalone observer process:
    python3 -m tests.demo11.observer --record <trace.csv> --ready-file <ready_flag>
"""
from __future__ import annotations

import argparse
import json
import math
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tests.demo11.artifacts import TraceRow, write_trace_csv

try:
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from rclpy.signals import SignalHandlerOptions
    from geometry_msgs.msg import Twist, TwistStamped
    from nav_msgs.msg import Odometry
    from sensor_msgs.msg import JointState, LaserScan
    from std_msgs.msg import String

    ROS2_AVAILABLE = True
    _ROS_IMPORT_ERROR: Optional[str] = None
except ImportError as exc:
    rclpy = None
    SingleThreadedExecutor = None
    Node = object
    qos_profile_sensor_data = None
    SignalHandlerOptions = None
    Twist = TwistStamped = Odometry = JointState = LaserScan = String = None
    ROS2_AVAILABLE = False
    _ROS_IMPORT_ERROR = repr(exc)


CURRENT_DIR = Path(__file__).resolve().parent
DIFF_DRIVE_DIR = CURRENT_DIR.parent / "diff_drive"
URDF_PATH = DIFF_DRIVE_DIR / "diff_drive.urdf"
BASE_YAML_PATH = DIFF_DRIVE_DIR / "diff_drive_controller.yaml"
DECEL_YAML_PATH = DIFF_DRIVE_DIR / "diff_drive_controller_decel.yaml"


def require_ros2() -> None:
    if not ROS2_AVAILABLE:
        raise RuntimeError(f"ROS 2 Jazzy imports unavailable: {_ROS_IMPORT_ERROR}")


def find_gate_executable() -> Path:
    """Finds the installed qerra_gate_node executable directly (no ros2 run wrapper)."""
    res = subprocess.run(
        ["ros2", "pkg", "prefix", "qerra_core"],
        capture_output=True,
        text=True,
        timeout=15.0,
        check=False,
    )
    if res.returncode != 0:
        raise RuntimeError(f"qerra_core package prefix lookup failed: {res.stdout} {res.stderr}")
    prefix = Path(res.stdout.strip())
    exe = prefix / "lib" / "qerra_core" / "qerra_gate_node"
    if not exe.is_file() or not os.access(exe, os.X_OK):
        raise RuntimeError(f"Installed qerra_gate_node executable not found or not executable at {exe}")
    return exe


def build_robot_description_params(urdf_text: str) -> str:
    return "/**:\n  ros__parameters:\n    robot_description: " + json.dumps(urdf_text) + "\n"


def write_patched_controller_yaml(
    src_yaml: Path,
    dst_yaml: Path,
    *,
    cmd_vel_timeout_s: Optional[float] = None,
    max_deceleration: Optional[float] = None,
    max_acceleration: Optional[float] = None,
    rolling_window: Optional[int] = None,
) -> Path:
    """Produces a clean YAML copy with explicit timeout/deceleration overrides."""
    import yaml  # PyYAML is standard with ROS 2 Jazzy

    data = yaml.safe_load(src_yaml.read_text(encoding="utf-8"))
    dd = data["diff_drive_controller"]["ros__parameters"]
    if cmd_vel_timeout_s is not None:
        dd["cmd_vel_timeout"] = float(cmd_vel_timeout_s)
    if rolling_window is not None:
        dd["velocity_rolling_window_size"] = int(rolling_window)
    if max_deceleration is not None or max_acceleration is not None:
        lin = dd.setdefault("linear", {})
        x_cfg = lin.setdefault("x", {})
        if max_acceleration is not None:
            x_cfg["max_acceleration"] = float(max_acceleration)
        if max_deceleration is not None:
            x_cfg["max_deceleration"] = float(-abs(float(max_deceleration)))
    dst_yaml.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return dst_yaml


def pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def read_observer_counts(status_file: Optional[Path]) -> Dict[str, int]:
    """Reads live per-source message counts written by the observer subprocess."""
    if status_file is None or not status_file.is_file():
        return {}
    try:
        data = json.loads(status_file.read_text(encoding="utf-8"))
        return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}
    except Exception:
        return {}


def _stamp_to_ns(stamp: Any) -> Optional[int]:
    try:
        return int(stamp.sec) * 1_000_000_000 + int(stamp.nanosec)
    except Exception:
        return None


def _scan_center_min_mm(msg: Any) -> Optional[float]:
    ranges = getattr(msg, "ranges", None)
    if not ranges:
        return None
    n = len(ranges)
    mid = n // 2
    half_span = max(1, n // 30)
    center = [r for r in ranges[max(0, mid - half_span) : min(n, mid + half_span + 1)] if math.isfinite(r) and r > 0.0]
    if not center:
        return None
    return min(center) * 1000.0


if ROS2_AVAILABLE:

    class Demo11ObserverNode(Node):
        """Passive standalone observer stamping every received ROS 2 message with time.monotonic_ns()."""

        def __init__(
            self,
            *,
            cmd_vel_in: str = "/cmd_vel",
            cmd_vel_in_type: str = "twist",
            gate_cmd_topic: str = "/diff_drive_controller/cmd_vel",
            gate_cmd_type: str = "twist_stamped",
            limited_cmd_topic: str = "/diff_drive_controller/cmd_vel_out",
            odom_topic: str = "/diff_drive_controller/odom",
            scan_topic: str = "/scan",
            state_topic: str = "/gate/state",
        ) -> None:
            super().__init__("demo11_observer_node")
            self._lock = threading.Lock()
            self._rows: List[TraceRow] = []
            self._counts: Dict[str, int] = {}

            in_cls = TwistStamped if cmd_vel_in_type == "twist_stamped" else Twist
            out_cls = TwistStamped if gate_cmd_type == "twist_stamped" else Twist

            self.create_subscription(in_cls, cmd_vel_in, self._planner_cb, 50)
            self.create_subscription(out_cls, gate_cmd_topic, self._gate_cmd_cb, 50)
            self.create_subscription(TwistStamped, limited_cmd_topic, self._limited_cb, 50)
            self.create_subscription(JointState, "/joint_states", self._joint_cb, 50)
            self.create_subscription(Odometry, odom_topic, self._odom_cb, 50)
            self.create_subscription(LaserScan, scan_topic, self._scan_cb, qos_profile_sensor_data)
            self.create_subscription(String, state_topic, self._state_cb, 50)

        def _append(self, row: TraceRow) -> None:
            with self._lock:
                self._rows.append(row)
                self._counts[row.source] = self._counts.get(row.source, 0) + 1

        def _planner_cb(self, msg: Any) -> None:
            t_ns = time.monotonic_ns()
            tw = msg.twist if hasattr(msg, "twist") else msg
            ros_ns = _stamp_to_ns(msg.header.stamp) if hasattr(msg, "header") else None
            self._append(TraceRow(
                t_mono_ns=t_ns,
                source="planner_cmd",
                ros_stamp_ns=ros_ns,
                cmd_v=float(tw.linear.x),
            ))

        def _gate_cmd_cb(self, msg: Any) -> None:
            t_ns = time.monotonic_ns()
            tw = msg.twist if hasattr(msg, "twist") else msg
            ros_ns = _stamp_to_ns(msg.header.stamp) if hasattr(msg, "header") else None
            self._append(TraceRow(
                t_mono_ns=t_ns,
                source="gate_cmd",
                ros_stamp_ns=ros_ns,
                cmd_v=float(tw.linear.x),
            ))

        def _limited_cb(self, msg: Any) -> None:
            t_ns = time.monotonic_ns()
            self._append(TraceRow(
                t_mono_ns=t_ns,
                source="ctrl_limited",
                ros_stamp_ns=_stamp_to_ns(msg.header.stamp),
                limited_v=float(msg.twist.linear.x),
            ))

        def _joint_cb(self, msg: Any) -> None:
            t_ns = time.monotonic_ns()
            vel_map = dict(zip(msg.name, msg.velocity))
            self._append(TraceRow(
                t_mono_ns=t_ns,
                source="joint_states",
                ros_stamp_ns=_stamp_to_ns(msg.header.stamp),
                wheel_l=vel_map.get("wheel_left_joint"),
                wheel_r=vel_map.get("wheel_right_joint"),
            ))

        def _odom_cb(self, msg: Any) -> None:
            t_ns = time.monotonic_ns()
            self._append(TraceRow(
                t_mono_ns=t_ns,
                source="odom",
                ros_stamp_ns=_stamp_to_ns(msg.header.stamp),
                odom_v=float(msg.twist.twist.linear.x),
            ))

        def _scan_cb(self, msg: Any) -> None:
            t_ns = time.monotonic_ns()
            self._append(TraceRow(
                t_mono_ns=t_ns,
                source="scan",
                ros_stamp_ns=_stamp_to_ns(msg.header.stamp),
                obstacle_mm=_scan_center_min_mm(msg),
            ))

        def _state_cb(self, msg: Any) -> None:
            t_ns = time.monotonic_ns()
            try:
                data = json.loads(msg.data)
            except Exception:
                return
            events = ",".join(data.get("events") or [])
            self._append(TraceRow(
                t_mono_ns=t_ns,
                source="gate_state",
                gate_state=data.get("mode"),
                reason=data.get("reason"),
                obstacle_mm=data.get("lidar_min_mm"),
                event=events if events else None,
            ))

        def snapshot_rows(self) -> List[TraceRow]:
            with self._lock:
                return list(self._rows)

        def counts_snapshot(self) -> Dict[str, int]:
            with self._lock:
                return dict(self._counts)


    class Demo11DriverNode(Node):
        """Drives /cmd_vel, /scan (static or shrinking wall), and /gate/reset for Demo 11."""

        def __init__(
            self,
            *,
            cmd_vel_in: str = "/cmd_vel",
            cmd_vel_in_type: str = "twist",
            gate_cmd_topic: str = "/diff_drive_controller/cmd_vel",
            odom_topic: str = "/diff_drive_controller/odom",
            scan_topic: str = "/scan",
            reset_topic: str = "/gate/reset",
            state_topic: str = "/gate/state",
        ) -> None:
            super().__init__("demo11_driver_node")
            self._lock = threading.Lock()
            self._gate_cmd_topic = gate_cmd_topic
            self._cmd_vel_in_type = cmd_vel_in_type

            in_cls = TwistStamped if cmd_vel_in_type == "twist_stamped" else Twist
            self._pub_cmd = self.create_publisher(in_cls, cmd_vel_in, 10)
            self._pub_scan = self.create_publisher(LaserScan, scan_topic, qos_profile_sensor_data)
            self._pub_reset = self.create_publisher(String, reset_topic, 10)

            self.create_subscription(String, state_topic, self._state_cb, 20)
            self.create_subscription(Odometry, odom_topic, self._odom_cb, 20)
            self.create_subscription(JointState, "/joint_states", self._joint_cb, 20)

            self._traffic_on = False
            self._cmd_vx = 0.20
            self._cmd_wz = 0.0
            self._wall_mode = False
            self._initial_wall_m = 3.0
            self._wall_odom_x0: Optional[float] = None

            self._latest_state: Optional[Dict[str, Any]] = None
            self._latest_state_t: Optional[float] = None
            self._latest_odom_vx: Optional[float] = None
            self._latest_odom_x: Optional[float] = None
            self._latest_odom_t: Optional[float] = None
            self._latest_joints: Dict[str, float] = {}
            self._latest_joints_t: Optional[float] = None

            self._timer = self.create_timer(0.02, self._tick)

        def _state_cb(self, msg: Any) -> None:
            try:
                data = json.loads(msg.data)
            except Exception:
                return
            with self._lock:
                self._latest_state = data
                self._latest_state_t = time.monotonic()

        def _odom_cb(self, msg: Any) -> None:
            with self._lock:
                self._latest_odom_vx = float(msg.twist.twist.linear.x)
                self._latest_odom_x = float(msg.pose.pose.position.x)
                self._latest_odom_t = time.monotonic()

        def _joint_cb(self, msg: Any) -> None:
            with self._lock:
                self._latest_joints = dict(zip(msg.name, msg.velocity))
                self._latest_joints_t = time.monotonic()

        def _build_scan(self, stamp: Any, wall_mode: bool, initial_wall_m: float, odom_x: Optional[float], x0: Optional[float]) -> LaserScan:
            n = 682
            fov = 4.1887902
            scan = LaserScan()
            scan.header.stamp = stamp
            scan.header.frame_id = "base_laser_link"
            scan.angle_min = -fov / 2.0
            scan.angle_max = fov / 2.0
            scan.angle_increment = fov / float(n - 1)
            scan.time_increment = 0.0
            scan.scan_time = 0.02
            scan.range_min = 0.05
            scan.range_max = 10.0

            if not wall_mode:
                scan.ranges = [3.0] * n
                return scan

            traveled = 0.0 if (odom_x is None or x0 is None) else max(0.0, odom_x - x0)
            wall_dist = max(0.055, initial_wall_m - traveled)
            ranges = []
            for i in range(n):
                theta = (i / float(n - 1) - 0.5) * fov
                if abs(theta) <= 0.15:
                    ranges.append(float(wall_dist / math.cos(theta)))
                else:
                    ranges.append(3.0)
            scan.ranges = ranges
            return scan

        def _tick(self) -> None:
            with self._lock:
                on = self._traffic_on
                vx = self._cmd_vx
                wz = self._cmd_wz
                wall_mode = self._wall_mode
                init_wall = self._initial_wall_m
                odom_x = self._latest_odom_x
                x0 = self._wall_odom_x0
                if wall_mode and x0 is None and odom_x is not None:
                    self._wall_odom_x0 = odom_x
                    x0 = odom_x
            if not on:
                return
            stamp = self.get_clock().now().to_msg()
            if self._cmd_vel_in_type == "twist_stamped":
                msg = TwistStamped()
                msg.header.stamp = stamp
                msg.twist.linear.x = float(vx)
                msg.twist.angular.z = float(wz)
            else:
                msg = Twist()
                msg.linear.x = float(vx)
                msg.angular.z = float(wz)
            self._pub_cmd.publish(msg)
            self._pub_scan.publish(self._build_scan(stamp, wall_mode, init_wall, odom_x, x0))

        def set_traffic(self, on: bool, linear_x: float = 0.20, angular_z: float = 0.0) -> None:
            with self._lock:
                self._traffic_on = on
                self._cmd_vx = linear_x
                self._cmd_wz = angular_z

        def enable_shrinking_wall(self, initial_wall_m: float = 1.10) -> None:
            with self._lock:
                self._wall_mode = True
                self._initial_wall_m = initial_wall_m
                self._wall_odom_x0 = self._latest_odom_x

        def disable_shrinking_wall(self) -> None:
            with self._lock:
                self._wall_mode = False
                self._wall_odom_x0 = None

        def send_reset(self) -> None:
            msg = String()
            msg.data = "operator"
            self._pub_reset.publish(msg)

        def gate_mode(self, max_age_s: float = 0.5) -> Optional[str]:
            with self._lock:
                if self._latest_state is None or self._latest_state_t is None:
                    return None
                if time.monotonic() - self._latest_state_t > max_age_s:
                    return None
                return self._latest_state.get("mode")

        def gate_state_snapshot(self) -> Optional[Dict[str, Any]]:
            with self._lock:
                return dict(self._latest_state) if self._latest_state else None

        def odom_vx(self, max_age_s: float = 0.3) -> Optional[float]:
            with self._lock:
                if self._latest_odom_t is None or time.monotonic() - self._latest_odom_t > max_age_s:
                    return None
                return self._latest_odom_vx

        def wheel_velocities(self, max_age_s: float = 0.3) -> Tuple[Optional[float], Optional[float]]:
            with self._lock:
                if self._latest_joints_t is None or time.monotonic() - self._latest_joints_t > max_age_s:
                    return None, None
                return self._latest_joints.get("wheel_left_joint"), self._latest_joints.get("wheel_right_joint")

        def controller_cmd_publishers_count(self) -> int:
            return int(self.count_publishers(self._gate_cmd_topic))


class ControllerSandbox:
    """Manages robot_state_publisher + ros2_control_node + diff_drive_controller for a trial."""

    def __init__(self, yaml_path: Path, urdf_path: Path = URDF_PATH) -> None:
        self.yaml_path = Path(yaml_path)
        self.urdf_path = Path(urdf_path)
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="qerra_d11_ctrl_"))
        self.cm_log_path = self.tmp_dir / "ros2_control_node.log"
        self._rsp_proc: Optional[subprocess.Popen] = None
        self._cm_proc: Optional[subprocess.Popen] = None
        self._log_fp = None

    def start(self) -> None:
        desc_path = self.tmp_dir / "robot_description.yaml"
        desc_path.write_text(
            build_robot_description_params(self.urdf_path.read_text(encoding="utf-8")),
            encoding="utf-8",
        )
        self._log_fp = open(self.cm_log_path, "w", encoding="utf-8")
        self._rsp_proc = subprocess.Popen(
            ["ros2", "run", "robot_state_publisher", "robot_state_publisher", "--ros-args", "--params-file", str(desc_path)],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )
        self._cm_proc = subprocess.Popen(
            ["ros2", "run", "controller_manager", "ros2_control_node", "--ros-args", "--params-file", str(self.yaml_path)],
            stdout=self._log_fp, stderr=subprocess.STDOUT, start_new_session=True,
        )
        time.sleep(2.0)
        self._spawn("joint_state_broadcaster")
        self._spawn("diff_drive_controller")

    def _tail_log(self, n: int = 50) -> str:
        if self._log_fp and not self._log_fp.closed:
            self._log_fp.flush()
        try:
            return "".join(self.cm_log_path.read_text(encoding="utf-8", errors="replace").splitlines(True)[-n:])
        except OSError:
            return "(log unavailable)"

    def _spawn(self, name: str) -> None:
        last_out = ""
        for _ in range(3):
            if self._cm_proc is None or self._cm_proc.poll() is not None:
                raise RuntimeError(f"ros2_control_node exited early:\n{self._tail_log()}")
            res = subprocess.run(
                ["ros2", "run", "controller_manager", "spawner", name, "--controller-manager-timeout", "10"],
                capture_output=True, text=True, timeout=20.0, check=False,
            )
            last_out = (res.stdout or "") + (res.stderr or "")
            if res.returncode == 0:
                return
            time.sleep(1.0)
        raise RuntimeError(f"Spawner failed for {name}:\n{last_out}\n{self._tail_log()}")

    def stop(self) -> None:
        for proc in (self._cm_proc, self._rsp_proc):
            if proc is not None:
                try:
                    pgid = os.getpgid(proc.pid)
                    os.killpg(pgid, signal.SIGTERM)
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass
        self._cm_proc = None
        self._rsp_proc = None
        if self._log_fp and not self._log_fp.closed:
            self._log_fp.close()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def __enter__(self) -> "ControllerSandbox":
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.stop()


def launch_gate_process(
    gate_exe: Path,
    *,
    cmd_vel_in: str = "/cmd_vel",
    cmd_vel_in_type: str = "twist",
    cmd_vel_out: str = "/diff_drive_controller/cmd_vel",
    cmd_vel_out_type: str = "twist_stamped",
    odom_topic: str = "/diff_drive_controller/odom",
    scan_topic: str = "/scan",
    reset_topic: str = "/gate/reset",
    state_topic: str = "/gate/state",
    standstill_required: bool = True,
    max_run_tick_gap_ms: float = -1.0,
    flight_log_path: str = "none",
    log_file: Optional[Path] = None,
) -> subprocess.Popen:
    """Starts the installed qerra_gate_node binary directly (never via ros2 run)."""
    args = [
        str(gate_exe),
        "--ros-args",
        "-p", f"cmd_vel_in_type:={cmd_vel_in_type}",
        "-p", f"cmd_vel_out_type:={cmd_vel_out_type}",
        "-p", "hsr_required:=false",
        "-p", "hsr_source:=none",
        "-p", f"standstill_required:={'true' if standstill_required else 'false'}",
        "-p", f"max_run_tick_gap_ms:={float(max_run_tick_gap_ms)}",
        "-p", f"flight_log_path:={flight_log_path}",
        "-r", f"/cmd_vel:={cmd_vel_in}",
        "-r", f"/cmd_vel_safe:={cmd_vel_out}",
        "-r", f"/odom:={odom_topic}",
        "-r", f"/scan:={scan_topic}",
        "-r", f"/gate/reset:={reset_topic}",
        "-r", f"/gate/state:={state_topic}",
    ]
    stdout_target = open(log_file, "w", encoding="utf-8") if log_file else subprocess.DEVNULL
    proc = subprocess.Popen(
        args,
        stdout=stdout_target,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    if log_file:
        proc._demo11_log_fp = stdout_target  # type: ignore[attr-defined]
    return proc


def stop_gate_process(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGTERM)
            proc.wait(timeout=3.0)
    except Exception:
        try:
            if proc.poll() is None:
                os.kill(proc.pid, signal.SIGKILL)
                proc.wait(timeout=2.0)
        except Exception:
            pass
    fp = getattr(proc, "_demo11_log_fp", None)
    if fp is not None and not fp.closed:
        fp.close()


def start_observer_process(
    out_csv: Path,
    ready_file: Path,
    *,
    status_file: Optional[Path] = None,
    cmd_vel_in: str = "/cmd_vel",
    cmd_vel_in_type: str = "twist",
    gate_cmd_topic: str = "/diff_drive_controller/cmd_vel",
    gate_cmd_type: str = "twist_stamped",
    limited_cmd_topic: str = "/diff_drive_controller/cmd_vel_out",
    odom_topic: str = "/diff_drive_controller/odom",
    scan_topic: str = "/scan",
    state_topic: str = "/gate/state",
) -> subprocess.Popen:
    """Starts the separate Demo 11 observer subprocess and waits until ready."""
    cmd = [
        sys.executable, "-m", "tests.demo11.observer",
        "--record", str(out_csv),
        "--ready-file", str(ready_file),
        "--cmd-vel-in", cmd_vel_in,
        "--cmd-vel-in-type", cmd_vel_in_type,
        "--gate-cmd-topic", gate_cmd_topic,
        "--gate-cmd-type", gate_cmd_type,
        "--limited-cmd-topic", limited_cmd_topic,
        "--odom-topic", odom_topic,
        "--scan-topic", scan_topic,
        "--state-topic", state_topic,
    ]
    if status_file is not None:
        cmd.extend(["--status-file", str(status_file)])

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        if ready_file.is_file():
            return proc
        if proc.poll() is not None:
            err = proc.stderr.read() if proc.stderr else ""
            raise RuntimeError(f"Observer process exited early ({proc.returncode}): {err}")
        time.sleep(0.05)
    stop_observer_process(proc)
    raise RuntimeError("Timed out waiting for Demo 11 observer process to become ready")


def stop_observer_process(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            os.kill(proc.pid, signal.SIGINT)
            proc.wait(timeout=5.0)
    except Exception:
        try:
            if proc.poll() is None:
                os.kill(proc.pid, signal.SIGTERM)
                proc.wait(timeout=2.0)
        except Exception:
            try:
                if proc.poll() is None:
                    os.kill(proc.pid, signal.SIGKILL)
                    proc.wait(timeout=2.0)
            except Exception:
                pass
    if proc.stderr and not proc.stderr.closed:
        err = proc.stderr.read()
        if err and err.strip():
            print(f"[observer stderr] {err.strip()}", file=sys.stderr, flush=True)
        proc.stderr.close()


def _record_main(argv: Optional[Sequence[str]] = None) -> int:
    require_ros2()
    parser = argparse.ArgumentParser(description="Standalone Demo 11 ROS 2 observer process.")
    parser.add_argument("--record", required=True)
    parser.add_argument("--ready-file", required=True)
    parser.add_argument("--status-file", default=None)
    parser.add_argument("--cmd-vel-in", default="/cmd_vel")
    parser.add_argument("--cmd-vel-in-type", default="twist")
    parser.add_argument("--gate-cmd-topic", default="/diff_drive_controller/cmd_vel")
    parser.add_argument("--gate-cmd-type", default="twist_stamped")
    parser.add_argument("--limited-cmd-topic", default="/diff_drive_controller/cmd_vel_out")
    parser.add_argument("--odom-topic", default="/diff_drive_controller/odom")
    parser.add_argument("--scan-topic", default="/scan")
    parser.add_argument("--state-topic", default="/gate/state")
    args = parser.parse_args(argv)

    stop_flag = False

    def _on_sig(_signum: int, _frame: Any) -> None:
        nonlocal stop_flag
        stop_flag = True

    signal.signal(signal.SIGINT, _on_sig)
    signal.signal(signal.SIGTERM, _on_sig)

    # Our own handlers above set stop_flag; rclpy must not shut the context down underneath spin_once().
    rclpy.init(signal_handler_options=SignalHandlerOptions.NO)
    node = Demo11ObserverNode(
        cmd_vel_in=args.cmd_vel_in,
        cmd_vel_in_type=args.cmd_vel_in_type,
        gate_cmd_topic=args.gate_cmd_topic,
        gate_cmd_type=args.gate_cmd_type,
        limited_cmd_topic=args.limited_cmd_topic,
        odom_topic=args.odom_topic,
        scan_topic=args.scan_topic,
        state_topic=args.state_topic,
    )
    executor = SingleThreadedExecutor()
    executor.add_node(node)

    status_path = Path(args.status_file) if args.status_file else None

    def _flush_status() -> None:
        if status_path is not None:
            try:
                tmp = status_path.with_suffix(".tmp")
                tmp.write_text(json.dumps(node.counts_snapshot()), encoding="utf-8")
                tmp.replace(status_path)
            except OSError:
                pass

    # Wait briefly for FastDDS endpoint discovery on existing publishers before signaling ready
    disc_deadline = time.monotonic() + 3.0
    while not stop_flag and time.monotonic() < disc_deadline and rclpy.ok():
        executor.spin_once(timeout_sec=0.02)
        if (
            node.count_publishers(args.odom_topic) >= 1
            and node.count_publishers("/joint_states") >= 1
            and node.count_publishers(args.cmd_vel_in) >= 1
            and node.count_publishers(args.scan_topic) >= 1
        ):
            break

    _flush_status()
    Path(args.ready_file).write_text("ready\n", encoding="utf-8")

    last_status_t = time.monotonic()
    try:
        while not stop_flag and rclpy.ok():
            executor.spin_once(timeout_sec=0.005)
            now_t = time.monotonic()
            if status_path is not None and now_t - last_status_t >= 0.1:
                _flush_status()
                last_status_t = now_t
    except Exception as exc:
        print(f"Observer spin exception: {exc!r}", file=sys.stderr, flush=True)
    finally:
        _flush_status()
        write_trace_csv(args.record, node.snapshot_rows())
        try:
            executor.shutdown()
        except Exception:
            pass
        try:
            node.destroy_node()
        except Exception:
            pass
        if rclpy.ok():
            rclpy.shutdown()
    return 0


if __name__ == "__main__":
    raise SystemExit(_record_main())
