# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""Dumb zero-latch relay for Phase 3b Nav2 Simplex Supervision (Arm B2).

Pre-registered relay invariants:
  1. Forwards every incoming Nav2 velocity frame verbatim and immediately.
  2. Starts filling exact (0.0, 0.0) frames only after observing a genuine
     exact-zero frame from the Nav2 chain (or at initial startup).
  3. Stops filling the moment any nonzero (or non-finite) frame arrives, and
     does not fill again until the next genuine exact-zero frame.
  4. Never invents a nonzero command and never repeats an old nonzero one.
  5. Starts in the latched-zero state so the Gate can complete startup dwell.
"""
from __future__ import annotations

import math
import time
from typing import Any, Optional, Tuple

try:
    import rclpy
    from rclpy.executors import ExternalShutdownException
    from rclpy.node import Node
    from geometry_msgs.msg import Twist, TwistStamped

    ROS2_AVAILABLE = True
    ROS2_IMPORT_ERROR: Optional[str] = None
except ImportError as exc:
    rclpy = None
    ExternalShutdownException = Exception
    Node = object
    Twist = None
    TwistStamped = None
    ROS2_AVAILABLE = False
    ROS2_IMPORT_ERROR = repr(exc)


def _is_finite_real(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def is_exact_zero_twist(
    lin_x: Any,
    lin_y: Any,
    lin_z: Any,
    ang_x: Any,
    ang_y: Any,
    ang_z: Any,
) -> bool:
    """True only when all 6 twist components are finite real numbers equal to 0.0."""
    vals = (lin_x, lin_y, lin_z, ang_x, ang_y, ang_z)
    return all(_is_finite_real(v) and float(v) == 0.0 for v in vals)


class ZeroLatchRelay:
    """Pure-Python state machine implementing the dumb zero-latch relay rules."""

    def __init__(self, fill_period_ns: int = 30_000_000) -> None:
        if not isinstance(fill_period_ns, int) or isinstance(fill_period_ns, bool) or fill_period_ns <= 0:
            raise ValueError(f"fill_period_ns must be a positive int, got {fill_period_ns!r}")
        self.fill_period_ns = fill_period_ns
        self.latched_zero: bool = True
        self.last_pub_ns: Optional[int] = None
        self.frames_in: int = 0
        self.frames_forwarded: int = 0
        self.zeros_filled: int = 0

    def on_input(
        self,
        now_ns: int,
        lin_x: Any,
        lin_y: Any,
        lin_z: Any,
        ang_x: Any,
        ang_y: Any,
        ang_z: Any,
    ) -> bool:
        """Process an incoming Nav2 frame. Always returns True (forward verbatim immediately)."""
        self.frames_in += 1
        self.frames_forwarded += 1
        self.last_pub_ns = now_ns
        self.latched_zero = is_exact_zero_twist(lin_x, lin_y, lin_z, ang_x, ang_y, ang_z)
        return True

    def on_timer(self, now_ns: int) -> bool:
        """Return True when an exact-zero fill frame must be emitted to keep idle liveness."""
        if not self.latched_zero:
            return False
        if self.last_pub_ns is not None:
            elapsed = now_ns - self.last_pub_ns
            if elapsed < 0 or elapsed < self.fill_period_ns:
                return False
        self.last_pub_ns = now_ns
        self.zeros_filled += 1
        return True


if ROS2_AVAILABLE:

    class Nav2IdleRelayNode(Node):
        """ROS 2 wrapper for ZeroLatchRelay bridging Nav2 cmd_vel into QerraGateNode."""

        def __init__(self) -> None:
            super().__init__("nav2_idle_relay")
            self.declare_parameter("msg_type", "twist_stamped")
            self.declare_parameter("timer_period_ms", 32.0)
            self.declare_parameter("fill_period_ms", 30.0)

            self._msg_type = str(self.get_parameter("msg_type").value).strip().lower()
            if self._msg_type not in ("twist", "twist_stamped"):
                raise ValueError(f"Invalid msg_type: {self._msg_type!r}")

            timer_ms = float(self.get_parameter("timer_period_ms").value)
            fill_ms = float(self.get_parameter("fill_period_ms").value)
            if timer_ms <= 0.0 or fill_ms <= 0.0:
                raise ValueError("timer_period_ms and fill_period_ms must be positive")

            self._relay = ZeroLatchRelay(fill_period_ns=int(round(fill_ms * 1_000_000)))
            msg_cls = TwistStamped if self._msg_type == "twist_stamped" else Twist

            self._sub = self.create_subscription(msg_cls, "/cmd_vel_in", self._on_cmd, 10)
            self._pub = self.create_publisher(msg_cls, "/cmd_vel_out", 10)
            self._timer = self.create_timer(timer_ms / 1000.0, self._on_timer)

        def _on_cmd(self, msg: Any) -> None:
            now_ns = time.monotonic_ns()
            tw = msg.twist if self._msg_type == "twist_stamped" else msg
            forward = self._relay.on_input(
                now_ns,
                tw.linear.x,
                tw.linear.y,
                tw.linear.z,
                tw.angular.x,
                tw.angular.y,
                tw.angular.z,
            )
            if forward:
                self._pub.publish(msg)

        def _on_timer(self) -> None:
            now_ns = time.monotonic_ns()
            if not self._relay.on_timer(now_ns):
                return
            if self._msg_type == "twist_stamped":
                msg = TwistStamped()
                msg.header.stamp = self.get_clock().now().to_msg()
                msg.header.frame_id = ""
                # linear and angular default to 0.0
            else:
                msg = Twist()
            self._pub.publish(msg)


def main(args=None) -> None:
    if not ROS2_AVAILABLE:
        raise RuntimeError(f"rclpy unavailable: {ROS2_IMPORT_ERROR}")
    rclpy.init(args=args)
    node = Nav2IdleRelayNode()
    try:
        rclpy.spin(node)
    except (KeyboardInterrupt, ExternalShutdownException):
        pass
    finally:
        node.destroy_node()
        if rclpy.ok():
            rclpy.shutdown()


if __name__ == "__main__":
    main()
