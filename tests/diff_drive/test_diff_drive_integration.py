# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Live ROS 2 Jazzy diff_drive_controller integration test for QERRA.

Runs the official ros2_control ``diff_drive_controller`` against mock hardware
(``mock_components/GenericSystem``) in a headless container and checks four
properties. This is FAKE-HARDWARE evidence: it shows message compatibility,
command routing, controller lifecycle and the controller's own cmd_vel_timeout.
It does not show real wheel dynamics, braking distance or physical safety.

1. Command routing: the gate's TwistStamped output drives the wheel joints and
   controller odometry (/diff_drive_controller/odom) reaches ~0.20 m/s.
2. Gate silence: after the gate stops publishing (no courtesy zero), the
   controller's cmd_vel_timeout brings the wheels and controller odometry to
   zero while the harness keeps feeding fresh proposals and scans (so a live
   gate would keep moving).
3. Moving-base reset rejection (standstill_required=True): motion while the
   gate waits in AWAITING_RESET returns it to TRIPPED; a reset is refused with
   RESET_REJECTED_NOT_READY and the gate never enters RUN. Positive control:
   after standstill returns, the same reset is accepted.
4. Stale-odometry reset rejection: same as 3, caused by silent odometry.

Tests 3 and 4 use synthetic odometry, so they are gate-level checks run inside
the controller environment; they do not exercise diff_drive_controller odometry.

Skip policy: when QERRA_REQUIRE_DIFF_DRIVE=1 (set in the dedicated diff_drive workflow),
a missing ROS environment, missing packages or a failed spawner is an ERROR, not
a skip. Without it, a missing ROS environment or missing controller_manager skips
cleanly (allowing ros2_jazzy.yml and Windows host to pass without failure).
"""
from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
import unittest
import xml.etree.ElementTree as ET
from collections import deque
from typing import Any, Callable, Deque, Dict, List, Optional, Tuple

try:
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from geometry_msgs.msg import Twist, TwistStamped
    from nav_msgs.msg import Odometry
    from sensor_msgs.msg import JointState, LaserScan
    from std_msgs.msg import String

    from ros2.qerra_gate_node import QerraGateNode

    _ROS_IMPORT_ERROR: Optional[str] = None
except ImportError as _exc:
    rclpy = None
    SingleThreadedExecutor = None
    Node = object
    qos_profile_sensor_data = None
    Twist = TwistStamped = Odometry = JointState = LaserScan = String = None
    QerraGateNode = None
    _ROS_IMPORT_ERROR = repr(_exc)

REQUIRE = os.environ.get("QERRA_REQUIRE_DIFF_DRIVE") == "1"
CURRENT_DIR = os.path.dirname(os.path.abspath(__file__))
URDF_PATH = os.path.join(CURRENT_DIR, "diff_drive.urdf")
CONTROLLER_YAML_PATH = os.path.join(CURRENT_DIR, "diff_drive_controller.yaml")

CMD_VEL_TIMEOUT_S = 0.2   # must match cmd_vel_timeout in diff_drive_controller.yaml
TRAFFIC_PERIOD_S = 0.02   # 50 Hz proposals/scans; gate limits are 96 ms (scan) and 150 ms (proposal)
STATE_STALE_S = 0.5


def build_robot_description_params(urdf_text: str) -> str:
    """Params file that provides robot_description via wildcard to robot_state_publisher."""
    return (
        "/**:\n"
        "  ros__parameters:\n"
        "    robot_description: " + json.dumps(urdf_text) + "\n"
    )


def _print_evidence(msg: str) -> None:
    print(f"[evidence] {msg}", flush=True)


class TestTestbedAssets(unittest.TestCase):
    """Host-side checks (no ROS needed) that guard the generated params file and URDF."""

    def test_robot_description_format(self) -> None:
        urdf = '<?xml version="1.0"?>\n<robot name="t">\n  <link name="base_link"/>\n</robot>\n'
        lines = build_robot_description_params(urdf).splitlines()
        self.assertEqual(lines[0], "/**:")
        self.assertEqual(lines[1], "  ros__parameters:")
        prefix = "    robot_description: "
        self.assertTrue(lines[2].startswith(prefix))
        self.assertEqual(len(lines), 3, "URDF must be a single-line scalar")
        self.assertEqual(json.loads(lines[2][len(prefix):]), urdf)

    def test_urdf_declares_both_wheels_and_mock_hardware(self) -> None:
        root = ET.parse(URDF_PATH).getroot()
        self.assertEqual(root.tag, "robot")
        joints = {j.get("name") for j in root.findall("joint")}
        self.assertEqual(joints, {"wheel_left_joint", "wheel_right_joint"})
        plugin = root.find("ros2_control/hardware/plugin")
        self.assertIsNotNone(plugin)
        self.assertEqual(plugin.text.strip(), "mock_components/GenericSystem")


class ControllerHarnessNode(Node):
    """Feeds continuous proposals/scans/odometry and records controller + gate output."""

    def __init__(self) -> None:
        super().__init__("diff_drive_harness_node")
        self._lock = threading.Lock()

        self.pub_cmd = self.create_publisher(Twist, "/cmd_vel", 10)
        self.pub_scan = self.create_publisher(LaserScan, "/scan", qos_profile_sensor_data)
        self.pub_reset = self.create_publisher(String, "/gate/reset", 10)
        self.pub_odom = self.create_publisher(Odometry, "/test_synthetic_odom", 10)

        self.create_subscription(JointState, "/joint_states", self._joint_cb, 10)
        self.create_subscription(String, "/gate/state", self._state_cb, 10)
        self.create_subscription(Odometry, "/diff_drive_controller/odom", self._ctrl_odom_cb, 10)
        self.create_subscription(TwistStamped, "/diff_drive_controller/cmd_vel", self._gate_cmd_cb, 10)

        self._joints: Dict[str, float] = {}
        self._joints_t: Optional[float] = None
        self._state: Optional[Dict[str, Any]] = None
        self._state_t: Optional[float] = None
        self._state_log: Deque[Tuple[float, Dict[str, Any]]] = deque(maxlen=4000)
        self._ctrl_odom_t: Optional[float] = None
        self._ctrl_odom_vx: Optional[float] = None
        self._gate_cmd_count = 0
        self._gate_cmd_last: Optional[Tuple[float, float, float]] = None

        self._traffic_on = False
        self._lin = 0.20
        self._ang = 0.0
        self._odom_on = False
        self._odom_v = 0.0
        self._odom_w = 0.0

        self._traffic_timer = self.create_timer(TRAFFIC_PERIOD_S, self._traffic_tick)

    # ---- callbacks -------------------------------------------------------
    def _joint_cb(self, msg: Any) -> None:
        with self._lock:
            self._joints = dict(zip(msg.name, msg.velocity))
            self._joints_t = time.monotonic()

    def _state_cb(self, msg: Any) -> None:
        try:
            data = json.loads(msg.data)
        except Exception:
            return
        now = time.monotonic()
        with self._lock:
            self._state = data
            self._state_t = now
            self._state_log.append((now, data))

    def _ctrl_odom_cb(self, msg: Any) -> None:
        with self._lock:
            self._ctrl_odom_t = time.monotonic()
            self._ctrl_odom_vx = float(msg.twist.twist.linear.x)

    def _gate_cmd_cb(self, msg: Any) -> None:
        with self._lock:
            self._gate_cmd_count += 1
            self._gate_cmd_last = (time.monotonic(), float(msg.twist.linear.x), float(msg.twist.angular.z))

    def _traffic_tick(self) -> None:
        with self._lock:
            traffic_on, lin, ang = self._traffic_on, self._lin, self._ang
            odom_on, ov, ow = self._odom_on, self._odom_v, self._odom_w
        stamp = self.get_clock().now().to_msg()
        if traffic_on:
            cmd = Twist()
            cmd.linear.x = float(lin)
            cmd.angular.z = float(ang)
            self.pub_cmd.publish(cmd)

            n = 682
            scan = LaserScan()
            scan.header.stamp = stamp
            scan.header.frame_id = "base_laser_link"
            scan.angle_min = -2.0943951
            scan.angle_max = 2.0943951
            scan.angle_increment = (scan.angle_max - scan.angle_min) / float(n - 1)
            scan.time_increment = 0.0
            scan.scan_time = 0.032
            scan.range_min = 0.05
            scan.range_max = 10.0
            scan.ranges = [3.0] * n
            self.pub_scan.publish(scan)
        if odom_on:
            odom = Odometry()
            odom.header.stamp = stamp
            odom.header.frame_id = "odom"
            odom.child_frame_id = "base_link"
            odom.twist.twist.linear.x = float(ov)
            odom.twist.twist.angular.z = float(ow)
            self.pub_odom.publish(odom)

    # ---- controls --------------------------------------------------------
    def set_traffic(self, enable: bool, linear_x: float = 0.20, angular_z: float = 0.0) -> None:
        with self._lock:
            self._traffic_on, self._lin, self._ang = enable, linear_x, angular_z

    def set_odom(self, enable: bool, linear_x: float = 0.0, angular_z: float = 0.0) -> None:
        with self._lock:
            self._odom_on, self._odom_v, self._odom_w = enable, linear_x, angular_z

    def dispatch_reset(self) -> None:
        msg = String()
        msg.data = "operator"
        self.pub_reset.publish(msg)

    # ---- observations ----------------------------------------------------
    def gate_state(self, max_age: float = STATE_STALE_S) -> Optional[Dict[str, Any]]:
        with self._lock:
            if self._state is None or self._state_t is None:
                return None
            if time.monotonic() - self._state_t > max_age:
                return None
            return self._state

    def state_log_since(self, t0: float) -> List[Dict[str, Any]]:
        with self._lock:
            return [s for (t, s) in self._state_log if t >= t0]

    def wheel_velocities(self, max_age: float = 0.3) -> Tuple[Optional[float], Optional[float]]:
        with self._lock:
            if self._joints_t is None or time.monotonic() - self._joints_t > max_age:
                return None, None
            return self._joints.get("wheel_left_joint"), self._joints.get("wheel_right_joint")

    def gate_cmd_count(self) -> int:
        with self._lock:
            return self._gate_cmd_count

    def last_gate_cmd(self) -> Optional[Tuple[float, float, float]]:
        with self._lock:
            return self._gate_cmd_last

    def controller_odom(self) -> Tuple[Optional[float], Optional[float]]:
        with self._lock:
            age = None if self._ctrl_odom_t is None else time.monotonic() - self._ctrl_odom_t
            return self._ctrl_odom_vx, age


class TestDiffDriveControllerIntegration(unittest.TestCase):
    """Gate + real diff_drive_controller on mock hardware (fake-hardware evidence only)."""

    cm_proc: Optional[subprocess.Popen] = None
    rsp_proc: Optional[subprocess.Popen] = None
    cm_log_path: str = ""
    tmp_dir: str = ""
    log_fp = None

    # ------------------------------------------------------------------ setup
    @classmethod
    def _unavailable(cls, reason: str) -> None:
        """Skip locally and in standard CI; fail only when QERRA_REQUIRE_DIFF_DRIVE=1."""
        if REQUIRE:
            raise AssertionError(f"QERRA_REQUIRE_DIFF_DRIVE=1 but testbed unavailable: {reason}")
        raise unittest.SkipTest(reason)

    @classmethod
    def _tail(cls, path: str, n: int = 60) -> str:
        if cls.log_fp is not None and not cls.log_fp.closed:
            try:
                cls.log_fp.flush()
            except Exception:
                pass
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as fh:
                return "".join(fh.readlines()[-n:])
        except OSError:
            return "(log unavailable)"

    @classmethod
    def _run_cli(cls, args: List[str], timeout: float) -> subprocess.CompletedProcess:
        return subprocess.run(
            args, check=False, timeout=timeout,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        )

    @classmethod
    def _stop_processes(cls) -> None:
        for proc_name in ("cm_proc", "rsp_proc"):
            proc = getattr(cls, proc_name, None)
            setattr(cls, proc_name, None)
            if proc is not None:
                try:
                    pgid = os.getpgid(proc.pid)
                    os.killpg(pgid, signal.SIGTERM)
                    proc.wait(timeout=3.0)
                except Exception:
                    try:
                        os.killpg(pgid, signal.SIGKILL)
                        proc.wait(timeout=2.0)
                    except Exception:
                        pass

    @classmethod
    def _remove_tmp_dir(cls) -> None:
        if cls.tmp_dir and os.path.isdir(cls.tmp_dir):
            shutil.rmtree(cls.tmp_dir, ignore_errors=True)

    @classmethod
    def _spawn_controller(cls, name: str) -> None:
        last_out = ""
        for attempt in range(1, 4):
            if cls.cm_proc is None or cls.cm_proc.poll() is not None:
                raise AssertionError(
                    f"ros2_control_node exited before spawning {name}.\n"
                    f"--- controller_manager log ---\n{cls._tail(cls.cm_log_path)}"
                )
            try:
                res = cls._run_cli(
                    ["ros2", "run", "controller_manager", "spawner", name, "--controller-manager-timeout", "10"],
                    timeout=15.0,
                )
                last_out = res.stdout or ""
                if res.returncode == 0:
                    return
            except subprocess.TimeoutExpired as exc:
                last_out = f"Timed out after 15s waiting for {name}: {exc}"
            time.sleep(1.0)
        raise AssertionError(
            f"spawner failed for {name} after 3 attempts.\n"
            f"--- spawner output ---\n{last_out}\n"
            f"--- controller_manager log ---\n{cls._tail(cls.cm_log_path)}"
        )

    @classmethod
    def setUpClass(cls) -> None:
        if _ROS_IMPORT_ERROR is not None:
            cls._unavailable(f"ROS 2 Python imports failed: {_ROS_IMPORT_ERROR}")
        if shutil.which("ros2") is None:
            cls._unavailable("ros2 CLI not found on PATH")
        if not (os.path.exists(URDF_PATH) and os.path.exists(CONTROLLER_YAML_PATH)):
            cls._unavailable("tests/diff_drive URDF or controller YAML missing")
        for pkg in ("controller_manager", "diff_drive_controller", "joint_state_broadcaster", "robot_state_publisher"):
            res = cls._run_cli(["ros2", "pkg", "prefix", pkg], timeout=30.0)
            if res.returncode != 0:
                cls._unavailable(f"ROS package not installed: {pkg}")

        cls.tmp_dir = tempfile.mkdtemp(prefix="qerra_dd_")
        cls.addClassCleanup(cls._remove_tmp_dir)
        cls.cm_log_path = os.path.join(cls.tmp_dir, "ros2_control_node.log")
        desc_path = os.path.join(cls.tmp_dir, "robot_description.yaml")

        with open(URDF_PATH, "r", encoding="utf-8") as fh:
            urdf_text = fh.read()
        with open(desc_path, "w", encoding="utf-8") as fh:
            fh.write(build_robot_description_params(urdf_text))

        cls.log_fp = open(cls.cm_log_path, "w", encoding="utf-8")
        cls.addClassCleanup(cls.log_fp.close)
        cls.addClassCleanup(cls._stop_processes)

        # 1. Start robot_state_publisher to publish URDF on /robot_description topic (Required by Jazzy)
        cls.rsp_proc = subprocess.Popen(
            [
                "ros2", "run", "robot_state_publisher", "robot_state_publisher",
                "--ros-args",
                "--params-file", desc_path,
            ],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
        )

        # 2. Start controller_manager
        cls.cm_proc = subprocess.Popen(
            [
                "ros2", "run", "controller_manager", "ros2_control_node",
                "--ros-args",
                "--params-file", CONTROLLER_YAML_PATH,
            ],
            stdout=cls.log_fp, stderr=subprocess.STDOUT, start_new_session=True,
        )
        time.sleep(2.0)

        cls._spawn_controller("joint_state_broadcaster")
        cls._spawn_controller("diff_drive_controller")

    # --------------------------------------------------------------- per test
    def setUp(self) -> None:
        if rclpy.ok():
            rclpy.shutdown()
        self.gate_node: Optional[Any] = None
        self.harness: Optional[ControllerHarnessNode] = None
        self._spin_errors: List[str] = []
        self._gate_stop = threading.Event()
        self._harness_stop = threading.Event()
        self._threads: List[threading.Thread] = []
        self._executors: List[Any] = []

    def tearDown(self) -> None:
        if self.harness is not None:
            self.harness.set_traffic(False)
            self.harness.set_odom(False)
        self._gate_stop.set()
        self._harness_stop.set()
        for t in self._threads:
            if t.is_alive():
                t.join(timeout=2.0)
        for ex in self._executors:
            try:
                ex.shutdown()
            except Exception:
                pass
        for node in (self.gate_node, self.harness):
            if node is not None:
                try:
                    node.destroy_node()
                except Exception:
                    pass
        if rclpy.ok():
            rclpy.shutdown()

    def _diag(self) -> str:
        st = self.harness.gate_state(max_age=1e9) if self.harness is not None else None
        return (
            "\n--- latest gate state ---\n" + json.dumps(st, indent=1, sort_keys=True, default=str)
            + "\n--- controller_manager log (tail) ---\n" + self._tail(self.cm_log_path)
        )

    def _check(self, cond: Any, msg: str) -> None:
        if self._spin_errors:
            self.fail("Executor thread error(s): " + "; ".join(self._spin_errors) + self._diag())
        if not cond:
            self.fail(msg + self._diag())

    def _wait_until(self, pred: Callable[[], Any], timeout: float, period: float = 0.02) -> Any:
        deadline = time.monotonic() + timeout
        while True:
            val = pred()
            if val:
                return val
            if time.monotonic() >= deadline:
                return val
            if self._spin_errors:
                return val
            time.sleep(period)

    def _spin(self, executor: Any, stop: threading.Event, name: str) -> None:
        while not stop.is_set():
            try:
                executor.spin_once(timeout_sec=0.01)
            except Exception as exc:
                if not stop.is_set():
                    self._spin_errors.append(f"{name}: {exc!r}")
                return

    def _start_stack(self, standstill_required: bool, synthetic_odom: bool) -> None:
        odom_topic = "/test_synthetic_odom" if synthetic_odom else "/diff_drive_controller/odom"
        rclpy.init(args=[
            "--ros-args",
            "-p", "cmd_vel_in_type:=twist",
            "-p", "cmd_vel_out_type:=twist_stamped",
            "-p", "hsr_required:=false",
            "-p", "hsr_source:=none",
            "-p", "flight_log_path:=none",
            "-p", f"standstill_required:={'true' if standstill_required else 'false'}",
            "-r", "/cmd_vel_safe:=/diff_drive_controller/cmd_vel",
            "-r", f"/odom:={odom_topic}",
        ])
        self.gate_node = QerraGateNode()
        self.harness = ControllerHarnessNode()

        gate_exec = SingleThreadedExecutor()
        gate_exec.add_node(self.gate_node)
        harness_exec = SingleThreadedExecutor()
        harness_exec.add_node(self.harness)
        self._executors = [gate_exec, harness_exec]

        self._gate_thread = threading.Thread(
            target=self._spin, args=(gate_exec, self._gate_stop, "gate"), daemon=True)
        harness_thread = threading.Thread(
            target=self._spin, args=(harness_exec, self._harness_stop, "harness"), daemon=True)
        self._threads = [self._gate_thread, harness_thread]
        self._gate_thread.start()
        harness_thread.start()

        self._check(
            self._wait_until(lambda: self.harness.gate_state() is not None, 10.0),
            "Gate never published /gate/state",
        )

    def _mode(self) -> Optional[str]:
        st = self.harness.gate_state()
        return None if st is None else st.get("mode")

    def _wait_mode(self, mode: str, timeout: float) -> bool:
        return bool(self._wait_until(lambda: self._mode() == mode, timeout))

    def _drive_to_run(self) -> None:
        """Startup latch -> 1.0 s clear dwell -> AWAITING_RESET -> operator reset -> RUN."""
        self._check(self._wait_mode("AWAITING_RESET", 8.0), "Gate never reached AWAITING_RESET")

        def reset_until_run() -> bool:
            self.harness.dispatch_reset()
            time.sleep(0.15)
            return self._mode() == "RUN"

        self._check(self._wait_until(reset_until_run, 4.0, period=0.1), "Gate never reached RUN after reset")

    def _wheels_moving(self) -> bool:
        left, right = self.harness.wheel_velocities()
        return left is not None and right is not None and left > 0.5 and right > 0.5

    # ------------------------------------------------------------------ tests
    def test_01_gate_commands_drive_real_controller(self) -> None:
        """Gate TwistStamped output reaches diff_drive_controller and drives both wheels and odom."""
        self._start_stack(standstill_required=False, synthetic_odom=False)
        self.harness.set_traffic(True, linear_x=0.20, angular_z=0.0)
        self._drive_to_run()

        self._check(self._wait_until(self._wheels_moving, 4.0),
                    "Wheel joints did not exceed 0.5 rad/s under a live RUN gate")
        left, right = self.harness.wheel_velocities()
        self._check(left is not None and right is not None
                    and math.isclose(left, right, rel_tol=0.1, abs_tol=0.05),
                    f"Straight command produced unequal wheel speeds: left={left} right={right}")

        cmd = self.harness.last_gate_cmd()
        self._check(cmd is not None and cmd[1] > 0.1,
                    f"Gate output observed on the controller topic is not a forward command: {cmd}")

        def odom_moving() -> bool:
            vx, age = self.harness.controller_odom()
            return vx is not None and age is not None and age < 0.5 and vx >= 0.18

        self._check(self._wait_until(odom_moving, 2.0),
                    "Controller /diff_drive_controller/odom linear.x never reached >= 0.18 m/s "
                    "(check position_feedback: false in diff_drive_controller.yaml)")
        odom_vx, odom_age = self.harness.controller_odom()
        self._check(odom_vx is not None and math.isclose(odom_vx, 0.20, abs_tol=0.03),
                    f"Expected controller odom linear.x near 0.20 m/s, got {odom_vx}")
        _print_evidence(f"test_01 wheels L={left:.3f} R={right:.3f} rad/s, gate cmd linear.x={cmd[1]:.3f} m/s, "
                        f"controller odom linear.x={odom_vx:.3f} m/s (verified)")

    def test_02_gate_silence_triggers_controller_timeout(self) -> None:
        """No gate output at all (no courtesy zero) -> controller cmd_vel_timeout zeroes wheels & odom."""
        self._start_stack(standstill_required=False, synthetic_odom=False)
        self.harness.set_traffic(True, linear_x=0.20, angular_z=0.0)
        self._drive_to_run()
        self._check(self._wait_until(self._wheels_moving, 4.0),
                    "Prerequisite failed: wheels not running before the gate was silenced")
        before = self.harness.last_gate_cmd()
        self._check(before is not None and before[1] > 0.1,
                    f"Prerequisite failed: last gate command is not a forward command: {before}")

        self._check(hasattr(self.gate_node, "_pub_cmd_safe"),
                    "Test defect: gate node has no _pub_cmd_safe attribute (courtesy-zero guard ineffective)")
        self._gate_stop.set()
        self._gate_thread.join(timeout=2.0)
        self._check(not self._gate_thread.is_alive(), "Gate spin thread did not stop")
        self.gate_node._pub_cmd_safe = None
        self._executors[0].shutdown()
        self.gate_node.destroy_node()
        self.gate_node = None
        t_silence = time.monotonic()

        time.sleep(0.1)
        count_after_destroy = self.harness.gate_cmd_count()

        def wheels_zero() -> bool:
            left, right = self.harness.wheel_velocities()
            return (left is not None and right is not None
                    and math.isclose(left, 0.0, abs_tol=1e-3) and math.isclose(right, 0.0, abs_tol=1e-3))

        zero = self._wait_until(wheels_zero, 1.5)
        elapsed = time.monotonic() - t_silence
        left, right = self.harness.wheel_velocities()
        self._check(zero, f"Wheels still moving {elapsed:.2f} s after gate silence: left={left} right={right}")
        self._check(elapsed <= CMD_VEL_TIMEOUT_S + 0.8,
                    f"Wheels took {elapsed:.2f} s to stop (cmd_vel_timeout={CMD_VEL_TIMEOUT_S} s)")
        self._check(left is not None, "Joint states went stale: zero reading is not trustworthy")
        self._check(self.harness.gate_cmd_count() == count_after_destroy,
                    "Gate output kept arriving after silence: this is not a silent-gate test")

        def odom_zero() -> bool:
            vx, age = self.harness.controller_odom()
            return vx is not None and age is not None and age < 0.5 and abs(vx) <= 0.01

        self._check(self._wait_until(odom_zero, 1.5),
                    f"Controller /diff_drive_controller/odom did not return to 0 after timeout: {self.harness.controller_odom()}")
        odom_vx_after, _ = self.harness.controller_odom()
        _print_evidence(f"test_02 wheels reached 0 within {elapsed:.2f} s of gate silence "
                        f"(cmd_vel_timeout={CMD_VEL_TIMEOUT_S} s); controller odom after stop={odom_vx_after:.3f} m/s; "
                        f"last gate cmd before silence linear.x={before[1]:.3f}")

    def _reach_awaiting_reset_with_standstill(self) -> None:
        self.harness.set_traffic(True, linear_x=0.20, angular_z=0.0)
        self.harness.set_odom(True, 0.0, 0.0)
        self._check(self._wait_mode("AWAITING_RESET", 8.0),
                    "Gate never reached AWAITING_RESET with fresh standstill odometry")

    def _assert_reset_refused_then_accepted_after_recovery(self, t0: float, restore_odom: Callable[[], None]) -> None:
        t_reset = time.monotonic()
        self.harness.dispatch_reset()

        def refused() -> bool:
            return any("RESET_REJECTED_NOT_READY" in (s.get("events") or [])
                       for s in self.harness.state_log_since(t_reset))

        self._check(self._wait_until(refused, 1.5), "RESET_REJECTED_NOT_READY was never emitted")
        log = self.harness.state_log_since(t0)
        self._check(all(s.get("mode") != "RUN" for s in log),
                    "Safety violation: gate entered RUN while standstill was lost")
        self._check(all(s.get("reason") != "TRIP_SENSOR_INVALID" for s in log),
                    "Test defect: gate tripped on the lidar, so the refusal is not attributable to odometry")

        restore_odom()
        self._check(self._wait_mode("AWAITING_RESET", 5.0),
                    "Positive control failed: gate did not return to AWAITING_RESET after standstill returned")

        def reset_until_run() -> bool:
            self.harness.dispatch_reset()
            time.sleep(0.15)
            return self._mode() == "RUN"

        self._check(self._wait_until(reset_until_run, 4.0, period=0.1),
                    "Positive control failed: reset was not accepted after standstill returned")

    def test_03_moving_base_returns_to_tripped_and_rejects_reset(self) -> None:
        """Motion while AWAITING_RESET -> TRIPPED; reset refused (NOT_READY); accepted once stopped again."""
        self._start_stack(standstill_required=True, synthetic_odom=True)
        self._reach_awaiting_reset_with_standstill()

        t0 = time.monotonic()
        self.harness.set_odom(True, 0.25, 0.0)
        self._check(self._wait_mode("TRIPPED", 1.5),
                    "Gate did not return to TRIPPED when the measured wheels moved while awaiting reset")
        st = self.harness.gate_state()
        self._check(st is not None and st.get("standstill_ok") is False,
                    "Gate state still reports standstill_ok while the base is moving")
        self._assert_reset_refused_then_accepted_after_recovery(
            t0, lambda: self.harness.set_odom(True, 0.0, 0.0))
        _print_evidence("test_03 motion -> TRIPPED, reset refused (RESET_REJECTED_NOT_READY), "
                        "never RUN while moving, accepted after standstill returned")

    def test_04_stale_odometry_returns_to_tripped_and_rejects_reset(self) -> None:
        """Silent odometry while AWAITING_RESET -> TRIPPED; reset refused; accepted once odometry returns."""
        self._start_stack(standstill_required=True, synthetic_odom=True)
        self._reach_awaiting_reset_with_standstill()

        t0 = time.monotonic()
        self.harness.set_odom(False)
        self._check(self._wait_mode("TRIPPED", 1.5),
                    "Gate did not return to TRIPPED when odometry went stale while awaiting reset")
        st = self.harness.gate_state()
        self._check(st is not None and st.get("meas_left_urad_s") is None,
                    "Stale odometry was not reported as a missing wheel measurement")
        self._check(st.get("standstill_ok") is False, "standstill_ok must be False under stale odometry")
        self._assert_reset_refused_then_accepted_after_recovery(
            t0, lambda: self.harness.set_odom(True, 0.0, 0.0))
        _print_evidence("test_04 stale odometry -> TRIPPED, reset refused (RESET_REJECTED_NOT_READY), "
                        "never RUN while stale, accepted after odometry returned")


if __name__ == "__main__":
    unittest.main()
