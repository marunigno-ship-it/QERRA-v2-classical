# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""Shared Phase 3b Nav2 + QERRA Gate sandbox, topic preflight, and driver."""
from __future__ import annotations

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
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

from tests.demo11.observer import (
    build_robot_description_params,
    find_gate_executable,
    launch_gate_process,
    pid_alive,
    stop_gate_process,
)

try:
    import rclpy
    from rclpy.action import ActionClient
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from geometry_msgs.msg import PoseStamped, TransformStamped, TwistStamped
    from lifecycle_msgs.srv import GetState
    from nav2_msgs.action import NavigateToPose
    from nav_msgs.msg import Odometry
    from sensor_msgs.msg import LaserScan
    from std_msgs.msg import String
    from tf2_ros import StaticTransformBroadcaster

    ROS2_AVAILABLE = True
    _ROS_IMPORT_ERROR: Optional[str] = None
except ImportError as exc:
    rclpy = None
    ActionClient = None
    SingleThreadedExecutor = None
    Node = object
    qos_profile_sensor_data = None
    PoseStamped = TransformStamped = TwistStamped = None
    GetState = NavigateToPose = Odometry = LaserScan = String = None
    StaticTransformBroadcaster = None
    ROS2_AVAILABLE = False
    _ROS_IMPORT_ERROR = repr(exc)


CURRENT_DIR = Path(__file__).resolve().parent
DIFF_DRIVE_DIR = CURRENT_DIR.parent / "diff_drive"
URDF_PATH = DIFF_DRIVE_DIR / "diff_drive.urdf"
CTRL_YAML_PATH = CURRENT_DIR / "diff_drive_nav2.yaml"
NAV2_PARAMS_PATH = CURRENT_DIR / "nav2_params.yaml"
BT_NO_RECOVERY_XML = CURRENT_DIR / "bt_no_recovery.xml"
BT_DEFAULT_XML = Path(
    "/opt/ros/jazzy/share/nav2_bt_navigator/behavior_trees/navigate_to_pose_w_replanning_and_recovery.xml"
)

# Reference dimensions for clearance and contact reporting:
# ROBOT_RADIUS_M: 0.32 m configured footprint radius (Gate corridor half-width + Nav2 costmap radius)
# BASE_HALF_WIDTH_M: 0.27 m physical base chassis half-width (before standoff margin)
ROBOT_RADIUS_M = 0.32
BASE_HALF_WIDTH_M = 0.27

RSP_BIN = Path("/opt/ros/jazzy/lib/robot_state_publisher/robot_state_publisher")
CM_BIN = Path("/opt/ros/jazzy/lib/controller_manager/ros2_control_node")

NAV2_MANAGED_NODES: Tuple[str, ...] = (
    "controller_server",
    "planner_server",
    "behavior_server",
    "bt_navigator",
    "velocity_smoother",
    "collision_monitor",
)

NAV2_BINARIES: Dict[str, Path] = {
    "controller_server": Path("/opt/ros/jazzy/lib/nav2_controller/controller_server"),
    "planner_server": Path("/opt/ros/jazzy/lib/nav2_planner/planner_server"),
    "behavior_server": Path("/opt/ros/jazzy/lib/nav2_behaviors/behavior_server"),
    "bt_navigator": Path("/opt/ros/jazzy/lib/nav2_bt_navigator/bt_navigator"),
    "velocity_smoother": Path("/opt/ros/jazzy/lib/nav2_velocity_smoother/velocity_smoother"),
    "collision_monitor": Path("/opt/ros/jazzy/lib/nav2_collision_monitor/collision_monitor"),
    "lifecycle_manager": Path("/opt/ros/jazzy/lib/nav2_lifecycle_manager/lifecycle_manager"),
}


def require_ros2() -> None:
    if not ROS2_AVAILABLE:
        raise RuntimeError(f"ROS 2 Jazzy + Nav2 imports unavailable: {_ROS_IMPORT_ERROR}")


def write_patched_nav2_params(
    src_yaml: Path,
    dst_yaml: Path,
    *,
    polygon_stop_depth_m: Optional[float] = None,
) -> Path:
    import yaml

    data = yaml.safe_load(Path(src_yaml).read_text(encoding="utf-8"))
    if polygon_stop_depth_m is not None:
        d = float(polygon_stop_depth_m)
        cm = data["collision_monitor"]["ros__parameters"]
        cm["PolygonStop"]["points"] = f"[[{d:.3f}, 0.30], [{d:.3f}, -0.30], [0.0, -0.30], [0.0, 0.30]]"
    dst_yaml.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    return dst_yaml


def _stop_proc(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            pgid = os.getpgid(proc.pid)
            try:
                os.killpg(pgid, signal.SIGCONT)
            except Exception:
                pass
            os.killpg(pgid, signal.SIGTERM)
            proc.wait(timeout=2.0)
    except Exception:
        try:
            if proc.poll() is None:
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                proc.wait(timeout=2.0)
        except Exception:
            pass
    fp = getattr(proc, "_p3_log_fp", None)
    if fp is not None and not fp.closed:
        fp.close()


class Nav2ControllerSandbox:
    """Runs robot_state_publisher & ros2_control_node directly (no ros2 run wrapper)."""

    def __init__(self, yaml_path: Path = CTRL_YAML_PATH, urdf_path: Path = URDF_PATH) -> None:
        self.yaml_path = Path(yaml_path)
        self.urdf_path = Path(urdf_path)
        self.tmp_dir = Path(tempfile.mkdtemp(prefix="qerra_p3b_ctrl_"))
        self.cm_log_path = self.tmp_dir / "ros2_control_node.log"
        self._rsp_proc: Optional[subprocess.Popen] = None
        self._cm_proc: Optional[subprocess.Popen] = None
        self._log_fp = None

    def start(self) -> None:
        if not RSP_BIN.is_file() or not CM_BIN.is_file():
            raise FileNotFoundError(f"Missing direct binaries: {RSP_BIN}, {CM_BIN}")
        desc_path = self.tmp_dir / "robot_description.yaml"
        desc_path.write_text(
            build_robot_description_params(self.urdf_path.read_text(encoding="utf-8")),
            encoding="utf-8",
        )
        self._log_fp = open(self.cm_log_path, "w", encoding="utf-8")
        self._rsp_proc = subprocess.Popen(
            [str(RSP_BIN), "--ros-args", "--params-file", str(desc_path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self._cm_proc = subprocess.Popen(
            [str(CM_BIN), "--ros-args", "--params-file", str(self.yaml_path)],
            stdout=self._log_fp,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        time.sleep(1.5)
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
                ["ros2", "run", "controller_manager", "spawner", name, "--controller-manager-timeout", "15"],
                capture_output=True,
                text=True,
                timeout=25.0,
                check=False,
            )
            last_out = (res.stdout or "") + (res.stderr or "")
            if res.returncode == 0:
                return
            time.sleep(1.0)
        raise RuntimeError(f"Spawner failed for {name}:\n{last_out}\n{self._tail_log()}")

    def stop(self) -> None:
        _stop_proc(self._cm_proc)
        _stop_proc(self._rsp_proc)
        self._cm_proc = None
        self._rsp_proc = None
        if self._log_fp and not self._log_fp.closed:
            self._log_fp.close()
        shutil.rmtree(self.tmp_dir, ignore_errors=True)

    def __enter__(self) -> "Nav2ControllerSandbox":
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.stop()


def launch_relay_process(
    *,
    cmd_vel_in: str = "/cmd_vel_nav2",
    cmd_vel_out: str = "/cmd_vel_gate_in",
    msg_type: str = "twist_stamped",
    log_file: Optional[Path] = None,
) -> subprocess.Popen:
    args = [
        sys.executable,
        "-m",
        "tests.nav2_simplex.idle_relay",
        "--ros-args",
        "-p",
        f"msg_type:={msg_type}",
        "-r",
        f"/cmd_vel_in:={cmd_vel_in}",
        "-r",
        f"/cmd_vel_out:={cmd_vel_out}",
    ]
    out_fp = open(log_file, "w", encoding="utf-8") if log_file else subprocess.DEVNULL
    proc = subprocess.Popen(args, stdout=out_fp, stderr=subprocess.STDOUT, start_new_session=True)
    if log_file:
        proc._p3_log_fp = out_fp  # type: ignore[attr-defined]
    return proc


class Nav2Stack:
    """Manages direct Nav2 C++ binaries (never ros2 run) for Arm A, B1, or B2."""

    def __init__(
        self,
        *,
        arm: str,
        bt_xml: Path = BT_NO_RECOVERY_XML,
        params_file: Path = NAV2_PARAMS_PATH,
        log_dir: Optional[Path] = None,
    ) -> None:
        if arm not in ("A", "B1", "B2"):
            raise ValueError(f"arm must be 'A', 'B1', or 'B2', got {arm!r}")
        self.arm = arm
        self.bt_xml = Path(bt_xml)
        self.params_file = Path(params_file)
        self.log_dir = Path(log_dir) if log_dir else None
        self.procs: Dict[str, subprocess.Popen] = {}

    def start(self) -> None:
        for name, exe in NAV2_BINARIES.items():
            if not exe.is_file():
                raise FileNotFoundError(f"Nav2 binary not found: {exe}")

        if self.log_dir is not None:
            self.log_dir.mkdir(parents=True, exist_ok=True)

        cm_out = "/diff_drive_controller/cmd_vel" if self.arm == "A" else "/cmd_vel_nav2"
        extra_args: Dict[str, List[str]] = {
            "controller_server": ["-r", "/cmd_vel:=/cmd_vel_raw"],
            "planner_server": [],
            "behavior_server": ["-r", "/cmd_vel:=/cmd_vel_raw"],
            "bt_navigator": ["-p", f"default_nav_to_pose_bt_xml:={self.bt_xml}"],
            "velocity_smoother": ["-r", "/cmd_vel:=/cmd_vel_raw"],
            "collision_monitor": ["-p", f"cmd_vel_out_topic:={cm_out}"],
        }

        for name in NAV2_MANAGED_NODES:
            cmd = [
                str(NAV2_BINARIES[name]),
                "--ros-args",
                "--params-file",
                str(self.params_file),
                *extra_args[name],
            ]
            self.procs[name] = self._spawn(name, cmd)

        # Allow managed servers to initialize FastDDS endpoints before lifecycle_manager calls change_state
        time.sleep(1.5)

        lm_cmd = [
            str(NAV2_BINARIES["lifecycle_manager"]),
            "--ros-args",
            "--params-file",
            str(self.params_file),
        ]
        self.procs["lifecycle_manager"] = self._spawn("lifecycle_manager", lm_cmd)

    def _spawn(self, name: str, cmd: Sequence[str]) -> subprocess.Popen:
        if self.log_dir is not None:
            fp = open(self.log_dir / f"{name}.log", "w", encoding="utf-8")
            proc = subprocess.Popen(cmd, stdout=fp, stderr=subprocess.STDOUT, start_new_session=True)
            proc._p3_log_fp = fp  # type: ignore[attr-defined]
            return proc
        return subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, start_new_session=True)

    def alive_status(self) -> Dict[str, Optional[int]]:
        return {name: proc.poll() for name, proc in self.procs.items()}

    def stop(self) -> None:
        _stop_proc(self.procs.pop("lifecycle_manager", None))
        for name in reversed(NAV2_MANAGED_NODES):
            _stop_proc(self.procs.pop(name, None))

    def __enter__(self) -> "Nav2Stack":
        self.start()
        return self

    def __exit__(self, *_: Any) -> None:
        self.stop()


if ROS2_AVAILABLE:

    class _ScanPublisherNode(Node):
        """Dedicated 50 Hz LaserScan node isolated on its own background executor."""

        def __init__(self) -> None:
            super().__init__("nav2_simplex_scan_pub")
            self._pub_scan = self.create_publisher(LaserScan, "/scan", qos_profile_sensor_data)
            self._n = 682
            self._fov = 4.1887902
            self._angle_inc = self._fov / float(self._n - 1)
            self._trig = [
                (
                    math.cos((i / float(self._n - 1) - 0.5) * self._fov),
                    math.sin((i / float(self._n - 1) - 0.5) * self._fov),
                )
                for i in range(self._n)
            ]
            self._clear_ranges = [8.0] * self._n
            self._cfg_lock = threading.Lock()
            self._wall_x_m: Optional[float] = None
            self._wall_y_half_m: float = 3.0
            self._side_wall_y_m: Optional[float] = None
            self._back_wall_x_m: Optional[float] = None
            self._pose: Optional[Tuple[float, float, float]] = None
            self._cache_key: Any = None
            self._cached_ranges: Optional[List[float]] = None

            self._pub_count: int = 0
            self._last_pub_mono: Optional[float] = None
            self._max_gap_ms: float = 0.0
            self._max_tick_dur_ms: float = 0.0
            self._exceptions: List[str] = []
            self._wall_set_mono: Optional[float] = None

            self._timer = self.create_timer(0.02, self._tick)

        def set_pose(self, pose: Tuple[float, float, float]) -> None:
            with self._cfg_lock:
                self._pose = pose

        def set_wall(self, wall_x_m: Optional[float], y_half_m: float = 3.0) -> None:
            with self._cfg_lock:
                self._wall_x_m = wall_x_m
                self._wall_y_half_m = y_half_m
                self._side_wall_y_m = None
                self._back_wall_x_m = None
                self._cache_key = None
                self._wall_set_mono = time.monotonic()

        def set_box_trap(
            self,
            front_x_m: float,
            side_y_m: float,
            back_x_m: Optional[float] = None,
        ) -> None:
            with self._cfg_lock:
                self._wall_x_m = front_x_m
                self._wall_y_half_m = side_y_m + 0.1
                self._side_wall_y_m = side_y_m
                self._back_wall_x_m = back_x_m
                self._cache_key = None
                self._wall_set_mono = time.monotonic()

        def reset_stats(self) -> None:
            with self._cfg_lock:
                self._pub_count = 0
                self._last_pub_mono = None
                self._max_gap_ms = 0.0
                self._max_tick_dur_ms = 0.0

        def record_loop_error(self, err: str) -> None:
            with self._cfg_lock:
                if len(self._exceptions) < 20:
                    self._exceptions.append(err)

        def stats(self) -> Dict[str, Any]:
            with self._cfg_lock:
                return {
                    "pub_count": self._pub_count,
                    "max_gap_ms": round(self._max_gap_ms, 2),
                    "max_tick_dur_ms": round(self._max_tick_dur_ms, 2),
                    "exceptions": list(self._exceptions),
                    "wall_set_mono": self._wall_set_mono,
                }

        def _tick(self) -> None:
            if not rclpy.ok():
                return
            t_start = time.monotonic()
            try:
                with self._cfg_lock:
                    wall_x = self._wall_x_m
                    wall_yh = self._wall_y_half_m
                    side_y = self._side_wall_y_m
                    back_x = self._back_wall_x_m
                    pose = self._pose
                    cache_key = self._cache_key
                    cached_ranges = self._cached_ranges

                scan = LaserScan()
                scan.header.stamp = self.get_clock().now().to_msg()
                scan.header.frame_id = "base_laser_link"
                scan.angle_min = -self._fov / 2.0
                scan.angle_max = self._fov / 2.0
                scan.angle_increment = self._angle_inc
                scan.time_increment = 0.0
                scan.scan_time = 0.02
                scan.range_min = 0.05
                scan.range_max = 10.0

                key = (pose, wall_x, wall_yh, side_y, back_x)
                if (wall_x is None and side_y is None and back_x is None) or pose is None:
                    scan.ranges = self._clear_ranges
                elif key == cache_key and cached_ranges is not None:
                    scan.ranges = cached_ranges
                else:
                    rx, ry, ryaw = pose
                    cy = math.cos(ryaw)
                    sy = math.sin(ryaw)
                    clear_r = 8.0
                    ranges: List[float] = []
                    x_min_wall = back_x - 0.05 if back_x is not None else -3.0
                    x_max_wall = wall_x + 0.05 if wall_x is not None else 8.0
                    for ct, st in self._trig:
                        dx = cy * ct - sy * st
                        dy = sy * ct + cy * st
                        r = clear_r
                        if wall_x is not None and abs(dx) > 1e-9:
                            t = (wall_x - rx) / dx
                            if t > 0.0:
                                y_hit = ry + t * dy
                                if abs(y_hit) <= wall_yh and t < r:
                                    r = max(0.055, t)
                        if back_x is not None and abs(dx) > 1e-9:
                            t = (back_x - rx) / dx
                            if t > 0.0:
                                y_hit = ry + t * dy
                                if abs(y_hit) <= wall_yh and t < r:
                                    r = max(0.055, t)
                        if side_y is not None and abs(dy) > 1e-9:
                            for y_plane in (side_y, -side_y):
                                t = (y_plane - ry) / dy
                                if t > 0.0:
                                    x_hit = rx + t * dx
                                    if x_min_wall <= x_hit <= x_max_wall and t < r:
                                        r = max(0.055, t)
                        ranges.append(float(r))
                    scan.ranges = ranges
                    with self._cfg_lock:
                        self._cache_key = key
                        self._cached_ranges = ranges

                self._pub_scan.publish(scan)
                t_end = time.monotonic()
                dur_ms = (t_end - t_start) * 1000.0
                with self._cfg_lock:
                    self._pub_count += 1
                    if self._last_pub_mono is not None:
                        gap_ms = (t_end - self._last_pub_mono) * 1000.0
                        if gap_ms > self._max_gap_ms:
                            self._max_gap_ms = gap_ms
                    self._last_pub_mono = t_end
                    if dur_ms > self._max_tick_dur_ms:
                        self._max_tick_dur_ms = dur_ms
            except Exception as exc:
                self.record_loop_error(repr(exc))


    class SimplexDriverNode(Node):
        """Drives static laser TF, dedicated scan thread, trace logging, and NavigateToPose."""

        def __init__(self, *, arm: str) -> None:
            super().__init__("nav2_simplex_driver")
            self.arm = arm
            self._lock = threading.Lock()
            self.nav2_activation_s: Optional[float] = None

            self._tf_broadcaster = StaticTransformBroadcaster(self)
            tr = TransformStamped()
            tr.header.stamp = self.get_clock().now().to_msg()
            tr.header.frame_id = "base_link"
            tr.child_frame_id = "base_laser_link"
            tr.transform.rotation.w = 1.0
            self._tf_broadcaster.sendTransform(tr)

            self._scan_node = _ScanPublisherNode()
            self._scan_exec = SingleThreadedExecutor()
            self._scan_exec.add_node(self._scan_node)
            self._scan_stop = threading.Event()
            self._scan_thread = threading.Thread(target=self._scan_loop, daemon=True)
            self._scan_thread.start()

            self._pub_reset = self.create_publisher(String, "/gate/reset", 10)

            self.create_subscription(Odometry, "/diff_drive_controller/odom", self._odom_cb, 50)
            self.create_subscription(TwistStamped, "/diff_drive_controller/cmd_vel", self._ctrl_cmd_cb, 50)
            self.create_subscription(TwistStamped, "/cmd_vel_nav2", self._nav_out_cb, 50)
            self.create_subscription(String, "/gate/state", self._gate_state_cb, 50)

            self._nav_client = ActionClient(self, NavigateToPose, "navigate_to_pose")

            self._odom_pose: Optional[Tuple[float, float, float]] = None
            self._odom_vx: Optional[float] = None
            self._odom_wz: Optional[float] = None
            self._odom_t: Optional[float] = None
            self._gate_state: Optional[Dict[str, Any]] = None
            self._gate_state_t: Optional[float] = None

            self._ctrl_cmds: List[Tuple[float, float, float, float]] = []
            self._nav_cmds: List[Tuple[float, float, float, float]] = []
            self._odom_trace: List[Tuple[float, float, float, float, float, float]] = []
            self._gate_state_trace: List[Tuple[float, Dict[str, Any]]] = []

        def _scan_loop(self) -> None:
            while not self._scan_stop.is_set() and rclpy.ok():
                try:
                    self._scan_exec.spin_once(timeout_sec=0.01)
                except Exception as exc:
                    if not self._scan_stop.is_set():
                        self._scan_node.record_loop_error(f"scan_loop:{exc!r}")
                    return

        def destroy_node(self) -> bool:
            self._scan_stop.set()
            if self._scan_thread.is_alive():
                self._scan_thread.join(timeout=2.0)
            try:
                self._scan_exec.shutdown()
            except Exception:
                pass
            try:
                self._scan_node.destroy_node()
            except Exception:
                pass
            return super().destroy_node()

        def _stamp_age_ms(self, msg: TwistStamped) -> float:
            now_ns = self.get_clock().now().nanoseconds
            msg_ns = int(msg.header.stamp.sec) * 1_000_000_000 + int(msg.header.stamp.nanosec)
            return (now_ns - msg_ns) / 1_000_000.0

        def _odom_cb(self, msg: Odometry) -> None:
            t_mono = time.monotonic()
            q = msg.pose.pose.orientation
            yaw = math.atan2(2.0 * (q.w * q.z + q.x * q.y), 1.0 - 2.0 * (q.y * q.y + q.z * q.z))
            x = float(msg.pose.pose.position.x)
            y = float(msg.pose.pose.position.y)
            vx = float(msg.twist.twist.linear.x)
            wz = float(msg.twist.twist.angular.z)
            pose = (x, y, yaw)
            self._scan_node.set_pose(pose)
            with self._lock:
                self._odom_pose = pose
                self._odom_vx = vx
                self._odom_wz = wz
                self._odom_t = t_mono
                self._odom_trace.append((t_mono, x, y, yaw, vx, wz))

        def _ctrl_cmd_cb(self, msg: TwistStamped) -> None:
            age_ms = self._stamp_age_ms(msg)
            with self._lock:
                self._ctrl_cmds.append(
                    (time.monotonic(), float(msg.twist.linear.x), float(msg.twist.angular.z), age_ms)
                )

        def _nav_out_cb(self, msg: TwistStamped) -> None:
            age_ms = self._stamp_age_ms(msg)
            with self._lock:
                self._nav_cmds.append(
                    (time.monotonic(), float(msg.twist.linear.x), float(msg.twist.angular.z), age_ms)
                )

        def _gate_state_cb(self, msg: String) -> None:
            t_mono = time.monotonic()
            try:
                data = json.loads(msg.data)
            except Exception:
                return
            with self._lock:
                self._gate_state = data
                self._gate_state_t = t_mono
                self._gate_state_trace.append((t_mono, data))

        def set_wall(self, wall_x_m: Optional[float], y_half_m: float = 3.0) -> None:
            self._scan_node.set_wall(wall_x_m, y_half_m)

        def set_box_trap(
            self,
            front_x_m: float,
            side_y_m: float,
            back_x_m: Optional[float] = None,
        ) -> None:
            self._scan_node.set_box_trap(front_x_m, side_y_m, back_x_m)

        def scan_stats(self) -> Dict[str, Any]:
            return self._scan_node.stats()

        def reset_scan_stats(self) -> None:
            self._scan_node.reset_stats()

        def clear_traces(self) -> None:
            with self._lock:
                self._ctrl_cmds.clear()
                self._nav_cmds.clear()
                self._odom_trace.clear()
                self._gate_state_trace.clear()

        def get_traces(self) -> Dict[str, List[Any]]:
            with self._lock:
                return {
                    "ctrl_cmds": list(self._ctrl_cmds),
                    "nav_cmds": list(self._nav_cmds),
                    "odom": list(self._odom_trace),
                    "gate_states": list(self._gate_state_trace),
                }

        def send_reset(self) -> None:
            msg = String()
            msg.data = "operator"
            self._pub_reset.publish(msg)

        def odom_state(self) -> Tuple[Optional[Tuple[float, float, float]], Optional[float]]:
            with self._lock:
                return self._odom_pose, self._odom_vx

        def gate_state(self, max_age_s: float = 0.5) -> Optional[Dict[str, Any]]:
            with self._lock:
                if self._gate_state is None or self._gate_state_t is None:
                    return None
                if time.monotonic() - self._gate_state_t > max_age_s:
                    return None
                return dict(self._gate_state)

        def gate_mode(self) -> Optional[str]:
            st = self.gate_state()
            return None if st is None else st.get("mode")

        def ctrl_cmd_count(self) -> int:
            with self._lock:
                return len(self._ctrl_cmds)

        def publisher_names(self, topic: str) -> Set[str]:
            return {info.node_name for info in self.get_publishers_info_by_topic(topic)}

        def subscriber_names(self, topic: str, exclude_self: bool = True) -> Set[str]:
            my_name = self.get_name()
            subs = {info.node_name for info in self.get_subscriptions_info_by_topic(topic)}
            if exclude_self:
                subs.discard(my_name)
            return subs

        def topic_types(self, topic: str) -> Set[str]:
            return {info.topic_type for info in self.get_publishers_info_by_topic(topic)}

        def wait_nav2_active(self, executor: Any, timeout_s: float = 40.0) -> Tuple[bool, Dict[str, str]]:
            t_start = time.monotonic()
            while time.monotonic() - t_start < 1.5:
                executor.spin_once(timeout_sec=0.02)

            clients = {
                name: self.create_client(GetState, f"/{name}/get_state")
                for name in NAV2_MANAGED_NODES
            }
            states: Dict[str, str] = {}
            pending: Dict[str, Tuple[Any, float]] = {}
            last_req: Dict[str, float] = {}
            deadline = t_start + timeout_s
            try:
                while time.monotonic() < deadline:
                    now = time.monotonic()
                    for name, cli in clients.items():
                        if states.get(name) == "active":
                            continue
                        if name in pending:
                            fut, t_sent = pending[name]
                            if fut.done():
                                pending.pop(name)
                                if fut.result() is not None:
                                    states[name] = fut.result().current_state.label
                            elif now - t_sent > 1.5:
                                pending.pop(name)
                        elif cli.service_is_ready() and (now - last_req.get(name, 0.0) >= 0.30):
                            pending[name] = (cli.call_async(GetState.Request()), now)
                            last_req[name] = now

                    if all(states.get(name) == "active" for name in NAV2_MANAGED_NODES):
                        self.nav2_activation_s = round(time.monotonic() - t_start, 3)
                        return True, states
                    executor.spin_once(timeout_sec=0.02)
                self.nav2_activation_s = round(time.monotonic() - t_start, 3)
                return False, states
            finally:
                for cli in clients.values():
                    self.destroy_client(cli)

        def _check_link(
            self,
            topic: str,
            expected_pubs: Set[str],
            expected_subs: Set[str],
            *,
            expected_type: str = "geometry_msgs/msg/TwistStamped",
        ) -> Optional[str]:
            pubs = self.publisher_names(topic)
            if pubs != expected_pubs:
                return f"{topic} pubs={pubs} expected={expected_pubs}"
            types = self.topic_types(topic)
            if types != {expected_type}:
                return f"{topic} types={types} expected={{{expected_type}}}"
            subs = self.subscriber_names(topic, exclude_self=True)
            if subs != expected_subs:
                return f"{topic} subs={subs} expected={expected_subs}"
            return None

        def _check_wiring_once(self) -> Tuple[bool, str]:
            checks = [
                self._check_link("/cmd_vel_raw", {"controller_server", "behavior_server"}, {"velocity_smoother"}),
                self._check_link("/cmd_vel_smoothed", {"velocity_smoother"}, {"collision_monitor"}),
            ]
            if self.arm == "A":
                checks.append(
                    self._check_link("/diff_drive_controller/cmd_vel", {"collision_monitor"}, {"diff_drive_controller"})
                )
            elif self.arm == "B1":
                checks.append(self._check_link("/cmd_vel_nav2", {"collision_monitor"}, {"qerra_gate_node"}))
                checks.append(
                    self._check_link("/diff_drive_controller/cmd_vel", {"qerra_gate_node"}, {"diff_drive_controller"})
                )
            elif self.arm == "B2":
                checks.append(self._check_link("/cmd_vel_nav2", {"collision_monitor"}, {"nav2_idle_relay"}))
                checks.append(self._check_link("/cmd_vel_gate_in", {"nav2_idle_relay"}, {"qerra_gate_node"}))
                checks.append(
                    self._check_link("/diff_drive_controller/cmd_vel", {"qerra_gate_node"}, {"diff_drive_controller"})
                )
            errs = [c for c in checks if c is not None]
            return (False, "; ".join(errs)) if errs else (True, "wiring_ok")

        def preflight_wiring(self, executor: Optional[Any] = None, timeout_s: float = 8.0) -> Tuple[bool, str]:
            deadline = time.monotonic() + timeout_s
            last_msg = "wiring_not_checked"
            while True:
                ok, last_msg = self._check_wiring_once()
                if ok:
                    return True, last_msg
                if executor is None or time.monotonic() >= deadline:
                    return False, last_msg
                executor.spin_once(timeout_sec=0.05)

        def send_goal_async(self, executor: Any, x: float, y: float = 0.0) -> Tuple[Optional[Any], Optional[Any], str]:
            deadline = time.monotonic() + 8.0
            while not self._nav_client.server_is_ready():
                if time.monotonic() >= deadline:
                    return None, None, "navigate_to_pose action server unavailable"
                executor.spin_once(timeout_sec=0.02)

            goal = NavigateToPose.Goal()
            goal.pose = PoseStamped()
            goal.pose.header.frame_id = "odom"
            goal.pose.header.stamp = self.get_clock().now().to_msg()
            goal.pose.pose.position.x = float(x)
            goal.pose.pose.position.y = float(y)
            goal.pose.pose.orientation.w = 1.0

            send_fut = self._nav_client.send_goal_async(goal)
            t0 = time.monotonic()
            while not send_fut.done() and time.monotonic() - t0 < 5.0:
                executor.spin_once(timeout_sec=0.02)
            if not send_fut.done():
                return None, None, "send_goal timed out"
            goal_handle = send_fut.result()
            if not goal_handle or not goal_handle.accepted:
                return None, None, "goal rejected"
            return goal_handle, goal_handle.get_result_async(), "accepted"

        def cancel_goal(self, executor: Any, goal_handle: Any) -> None:
            if goal_handle is None:
                return
            cancel_fut = goal_handle.cancel_goal_async()
            t0 = time.monotonic()
            while not cancel_fut.done() and time.monotonic() - t0 < 2.0:
                executor.spin_once(timeout_sec=0.02)

        def navigate_to(self, executor: Any, x: float, y: float = 0.0, timeout_s: float = 20.0) -> Tuple[bool, int, str]:
            goal_handle, res_fut, msg = self.send_goal_async(executor, x, y)
            if goal_handle is None or res_fut is None:
                return False, -1, msg
            deadline = time.monotonic() + timeout_s
            while not res_fut.done() and time.monotonic() < deadline:
                executor.spin_once(timeout_sec=0.02)
            if not res_fut.done():
                self.cancel_goal(executor, goal_handle)
                return False, -2, "goal execution timed out"
            status = int(res_fut.result().status)
            return (status == 4), status, f"action_status={status}"
