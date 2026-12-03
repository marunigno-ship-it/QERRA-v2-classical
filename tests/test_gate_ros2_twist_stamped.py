# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Live ROS 2 Twist / TwistStamped integration tests for QERRA supervisory gate node.

Verifies:
1. Asymmetric Jazzy bridge: geometry_msgs/Twist in -> geometry_msgs/TwistStamped out
   with non-zero ROS clock timestamps and empty frame_id, including clamped zero commands
   on invalid proposals and obstacle trips.
2. TwistStamped input acceptance when incoming header.stamp is zero (receive-time freshness).
3. Fail-closed startup (RuntimeError) when 'twist_stamped' is configured while TwistStamped is None.
4. Safe double-teardown (destroy_node() called twice).
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
import unittest
from typing import Any, Callable, Dict, List, Optional, Tuple
from unittest.mock import patch

try:
    import rclpy
    from rclpy.executors import SingleThreadedExecutor
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from geometry_msgs.msg import Twist, TwistStamped
    from sensor_msgs.msg import LaserScan
    from std_msgs.msg import String

    import ros2.qerra_gate_node as qerra_gate_node_mod
    from ros2.qerra_gate_node import QerraGateNode

    ROS2_AVAILABLE = True
except ImportError as exc:
    if os.environ.get("QERRA_REQUIRE_ROS2") == "1":
        raise RuntimeError(
            f"QERRA_REQUIRE_ROS2=1 is set, but ROS 2 imports failed: {exc}"
        ) from exc
    rclpy = None
    SingleThreadedExecutor = None
    Node = Any
    qos_profile_sensor_data = Any
    Twist = Any
    TwistStamped = Any
    LaserScan = Any
    String = Any
    qerra_gate_node_mod = None
    QerraGateNode = Any
    ROS2_AVAILABLE = False


if ROS2_AVAILABLE:

    class TwistStampedHarnessNode(Node):
        """Test harness driving /cmd_vel (Twist or TwistStamped) and subscribing to TwistStamped /cmd_vel_safe."""

        def __init__(self, in_type: str = "twist") -> None:
            super().__init__("twist_stamped_harness_node")
            self._lock = threading.Lock()
            self._in_type = in_type

            in_msg_cls = TwistStamped if in_type == "twist_stamped" else Twist
            self.pub_cmd = self.create_publisher(in_msg_cls, "/cmd_vel", 10)
            self.pub_scan = self.create_publisher(LaserScan, "/scan", qos_profile_sensor_data)
            self.pub_reset = self.create_publisher(String, "/gate/reset", 10)

            self.sub_safe = self.create_subscription(
                TwistStamped, "/cmd_vel_safe", self._safe_cb, 10
            )
            self.sub_state = self.create_subscription(
                String, "/gate/state", self._state_cb, 10
            )

            self.latest_safe_stamped: Optional[TwistStamped] = None
            self.latest_state_json: Optional[Dict[str, Any]] = None
            self.safe_count = 0

        def _safe_cb(self, msg: TwistStamped) -> None:
            with self._lock:
                self.latest_safe_stamped = msg
                self.safe_count += 1

        def _state_cb(self, msg: String) -> None:
            with self._lock:
                try:
                    self.latest_state_json = json.loads(msg.data)
                except Exception:
                    self.latest_state_json = None

        def get_snapshot(self) -> Tuple[Optional[TwistStamped], Optional[Dict[str, Any]]]:
            with self._lock:
                return self.latest_safe_stamped, self.latest_state_json

        def publish_proposal(self, linear_x: float, angular_z: float, zero_stamp: bool = False) -> None:
            if self._in_type == "twist_stamped":
                msg = TwistStamped()
                if zero_stamp:
                    msg.header.stamp.sec = 0
                    msg.header.stamp.nanosec = 0
                else:
                    msg.header.stamp = self.get_clock().now().to_msg()
                msg.header.frame_id = ""
                msg.twist.linear.x = float(linear_x)
                msg.twist.angular.z = float(angular_z)
            else:
                msg = Twist()
                msg.linear.x = float(linear_x)
                msg.angular.z = float(angular_z)
            self.pub_cmd.publish(msg)

        def publish_scan(self, ranges: List[float], n_expected: int = 682) -> None:
            if len(ranges) != n_expected:
                raise ValueError(f"Expected {n_expected} ranges, got {len(ranges)}")
            scan = LaserScan()
            scan.header.stamp = self.get_clock().now().to_msg()
            scan.header.frame_id = "base_laser_link"
            scan.angle_min = -2.0943951
            scan.angle_max = 2.0943951
            scan.angle_increment = 4.1887902 / float(n_expected)
            scan.time_increment = 0.0
            scan.scan_time = 0.032
            scan.range_min = 0.05
            scan.range_max = 10.0
            scan.ranges = [float(r) for r in ranges]
            self.pub_scan.publish(scan)

        def publish_reset(self, source: str = "operator") -> None:
            msg = String()
            msg.data = source
            self.pub_reset.publish(msg)


@unittest.skipUnless(ROS2_AVAILABLE, "Requires native ROS 2 (rclpy) installation")
class TestGateRos2TwistInStampedOut(unittest.TestCase):
    """Verifies Twist in -> TwistStamped out bridging under live rclpy."""

    def setUp(self) -> None:
        if rclpy.ok():
            rclpy.shutdown()
        rclpy.init(args=[
            "--ros-args",
            "-p", "cmd_vel_in_type:=twist",
            "-p", "cmd_vel_out_type:=twist_stamped",
            "-p", "hsr_required:=false",
            "-p", "hsr_source:=none",
            "-p", "flight_log_path:=none",
        ])

        self.gate_node = QerraGateNode()
        self.harness_node = TwistStampedHarnessNode(in_type="twist")

        self.executor = SingleThreadedExecutor()
        self.executor.add_node(self.gate_node)
        self.executor.add_node(self.harness_node)

        self._stop_event = threading.Event()
        self._spin_error: Optional[Exception] = None
        self._spin_thread = threading.Thread(target=self._spin_loop, daemon=True)
        self._spin_thread.start()

    def tearDown(self) -> None:
        self._stop_event.set()
        if self._spin_thread.is_alive():
            self._spin_thread.join(timeout=2.0)

        self.executor.shutdown()
        self.gate_node.destroy_node()
        self.harness_node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()

    def _spin_loop(self) -> None:
        try:
            while not self._stop_event.is_set():
                self.executor.spin_once(timeout_sec=0.01)
        except Exception as exc:
            self._spin_error = exc

    def _wait_until(
        self,
        predicate: Callable[[Optional[TwistStamped], Optional[Dict[str, Any]]], bool],
        timeout_s: float,
        description: str,
    ) -> Tuple[Optional[TwistStamped], Optional[Dict[str, Any]]]:
        deadline = time.monotonic() + timeout_s
        last_snapshot: Tuple[Optional[TwistStamped], Optional[Dict[str, Any]]] = (None, None)

        while True:
            if self._spin_error is not None:
                self.fail(f"Spin thread exception: {self._spin_error}")

            last_snapshot = self.harness_node.get_snapshot()
            if predicate(*last_snapshot):
                return last_snapshot

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self.fail(f"Timeout waiting for {description} within {timeout_s:.1f}s. Last: {last_snapshot}")

            time.sleep(min(0.02, remaining))

    def test_twist_in_twist_stamped_out_lifecycle(self) -> None:
        """
        1. Confirms node initializes with cmd_vel_in_type='twist' and cmd_vel_out_type='twist_stamped'.
        2. Bridges Twist proposals to TwistStamped outputs with non-zero stamp and empty frame_id.
        3. Rejects NaN Twist fail-closed (MSG_REJECTED_INVALID) while keeping TwistStamped stamp non-zero.
        4. Clamps TwistStamped output to 0.0 with non-zero stamp on TRIP_OBSTACLE.
        """
        self.assertEqual(self.gate_node._cmd_vel_in_type, "twist")
        self.assertEqual(self.gate_node._cmd_vel_out_type, "twist_stamped")

        clear_ranges = [3.0] * 682
        hazard_ranges = [0.15] * 682

        # 1. Drive clear dwell to AWAITING_RESET
        def _is_awaiting_reset(_msg: Optional[TwistStamped], state: Optional[Dict[str, Any]]) -> bool:
            self.harness_node.publish_proposal(linear_x=0.20, angular_z=0.0)
            self.harness_node.publish_scan(clear_ranges)
            return state is not None and state.get("mode") == "AWAITING_RESET"

        self._wait_until(_is_awaiting_reset, 5.0, "Gate to reach AWAITING_RESET")

        # 2. Reset into RUN mode
        def _is_running(_msg: Optional[TwistStamped], state: Optional[Dict[str, Any]]) -> bool:
            self.harness_node.publish_proposal(linear_x=0.20, angular_z=0.0)
            self.harness_node.publish_scan(clear_ranges)
            self.harness_node.publish_reset("operator")
            return state is not None and state.get("mode") == "RUN"

        self._wait_until(_is_running, 3.0, "Gate to enter RUN mode")

        # 3. Verify TwistStamped cruise output with non-zero stamp and empty frame_id
        def _is_cruising_stamped(msg: Optional[TwistStamped], _state: Optional[Dict[str, Any]]) -> bool:
            self.harness_node.publish_proposal(linear_x=0.20, angular_z=0.0)
            self.harness_node.publish_scan(clear_ranges)
            return (
                msg is not None
                and isinstance(msg, TwistStamped)
                and msg.twist.linear.x > 0.15
                and (msg.header.stamp.sec > 0 or msg.header.stamp.nanosec > 0)
                and msg.header.frame_id == ""
            )

        self._wait_until(_is_cruising_stamped, 3.0, "TwistStamped cruise output with non-zero stamp")

        # 4. Inject NaN Twist -> expect MSG_REJECTED_INVALID and clamped 0.0 TwistStamped with non-zero stamp
        def _is_nan_rejected(msg: Optional[TwistStamped], state: Optional[Dict[str, Any]]) -> bool:
            self.harness_node.publish_proposal(linear_x=float("nan"), angular_z=0.0)
            self.harness_node.publish_scan(clear_ranges)
            return (
                state is not None
                and msg is not None
                and "MSG_REJECTED_INVALID" in state.get("events", [])
                and math.isclose(msg.twist.linear.x, 0.0, abs_tol=1e-6)
                and (msg.header.stamp.sec > 0 or msg.header.stamp.nanosec > 0)
            )

        self._wait_until(_is_nan_rejected, 3.0, "NaN Twist rejection clamping TwistStamped to 0.0")

        # 5. Restore cruise, then trigger TRIP_OBSTACLE -> verify clamped TwistStamped has non-zero stamp
        self._wait_until(_is_cruising_stamped, 3.0, "Cruise recovery before obstacle test")

        def _is_obstacle_tripped(msg: Optional[TwistStamped], state: Optional[Dict[str, Any]]) -> bool:
            self.harness_node.publish_proposal(linear_x=0.20, angular_z=0.0)
            self.harness_node.publish_scan(hazard_ranges)
            return (
                state is not None
                and msg is not None
                and state.get("mode") == "TRIPPED"
                and state.get("reason") == "TRIP_OBSTACLE"
                and math.isclose(msg.twist.linear.x, 0.0, abs_tol=1e-6)
                and (msg.header.stamp.sec > 0 or msg.header.stamp.nanosec > 0)
            )

        self._wait_until(_is_obstacle_tripped, 3.0, "TRIP_OBSTACLE clamped TwistStamped with non-zero stamp")


@unittest.skipUnless(ROS2_AVAILABLE, "Requires native ROS 2 (rclpy) installation")
class TestGateRos2TwistStampedInAndGuards(unittest.TestCase):
    """Verifies zero-stamp TwistStamped input acceptance, double destroy_node safety, and missing-type guard."""

    def tearDown(self) -> None:
        if rclpy.ok():
            rclpy.shutdown()

    def test_twist_stamped_in_with_zero_stamp_accepted_and_double_destroy_safe(self) -> None:
        """TwistStamped input with header.stamp=(0, 0) is accepted (receive-time freshness); double destroy is safe."""
        if rclpy.ok():
            rclpy.shutdown()
        rclpy.init(args=[
            "--ros-args",
            "-p", "cmd_vel_in_type:=twist_stamped",
            "-p", "cmd_vel_out_type:=twist_stamped",
            "-p", "hsr_required:=false",
            "-p", "hsr_source:=none",
            "-p", "flight_log_path:=none",
        ])

        gate_node = QerraGateNode()
        harness_node = TwistStampedHarnessNode(in_type="twist_stamped")
        executor = SingleThreadedExecutor()
        executor.add_node(gate_node)
        executor.add_node(harness_node)

        stop_event = threading.Event()
        spin_error: List[Exception] = []

        def _spin():
            try:
                while not stop_event.is_set():
                    executor.spin_once(timeout_sec=0.01)
            except Exception as exc:
                spin_error.append(exc)

        t = threading.Thread(target=_spin, daemon=True)
        t.start()
        try:
            clear_ranges = [3.0] * 682
            deadline = time.monotonic() + 8.0
            mode = None

            # Drive dwell with zero-stamp TwistStamped proposals
            while time.monotonic() < deadline:
                if spin_error:
                    self.fail(f"Spin error: {spin_error[0]}")
                harness_node.publish_proposal(0.20, 0.0, zero_stamp=True)
                harness_node.publish_scan(clear_ranges)
                _, state = harness_node.get_snapshot()
                if state and state.get("mode") == "AWAITING_RESET":
                    mode = "AWAITING_RESET"
                    break
                time.sleep(0.02)
            self.assertEqual(mode, "AWAITING_RESET")

            # Reset and confirm RUN cruise output
            deadline = time.monotonic() + 5.0
            passed = False
            while time.monotonic() < deadline:
                if spin_error:
                    self.fail(f"Spin error: {spin_error[0]}")
                harness_node.publish_proposal(0.20, 0.0, zero_stamp=True)
                harness_node.publish_scan(clear_ranges)
                harness_node.publish_reset("operator")
                msg, state = harness_node.get_snapshot()
                if (
                    state
                    and state.get("mode") == "RUN"
                    and msg is not None
                    and msg.twist.linear.x > 0.15
                    and (msg.header.stamp.sec > 0 or msg.header.stamp.nanosec > 0)
                ):
                    passed = True
                    break
                time.sleep(0.02)
            self.assertTrue(passed, "Zero-stamp TwistStamped proposal failed to drive RUN cruise output")
        finally:
            stop_event.set()
            if t.is_alive():
                t.join(timeout=2.0)
            executor.shutdown()
            # Assert calling destroy_node() twice remains safe
            gate_node.destroy_node()
            gate_node.destroy_node()
            harness_node.destroy_node()
            if rclpy.ok():
                rclpy.shutdown()

    def test_fail_closed_startup_when_twist_stamped_unavailable(self) -> None:
        """If TwistStamped is None while cmd_vel_out_type='twist_stamped', QerraGateNode raises RuntimeError."""
        if rclpy.ok():
            rclpy.shutdown()
        rclpy.init(args=[
            "--ros-args",
            "-p", "cmd_vel_out_type:=twist_stamped",
        ])
        try:
            with patch.object(qerra_gate_node_mod, "TwistStamped", None):
                with self.assertRaisesRegex(RuntimeError, "twist_stamped"):
                    QerraGateNode()
        finally:
            if rclpy.ok():
                rclpy.shutdown()


if __name__ == "__main__":
    unittest.main()
