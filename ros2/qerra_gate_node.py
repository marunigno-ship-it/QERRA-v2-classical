# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""QERRA ROS 2 supervisory gate node.

Provides standard ROS 2 node wrapping around the deterministic gate_core.py v0.7
engine, alongside pure-Python kinematic, lidar, and HSR reflex translators that
execute independently on hosts without ROS 2 installed.
"""
from __future__ import annotations

import json
import math
from dataclasses import asdict
from typing import Any, Dict, List, Optional, Sequence, Tuple

from gate.gate_config import DEFAULT_MAX_RUN_TICK_GAP_US, get_live_gate_params
from gate.gate_core import (
    GATE_CORE_VERSION,
    GateInputs,
    GateParams,
    GateState,
    Mode,
    Proposal,
    Reason,
    RESET_SOURCE_OPERATOR,
    initial_state,
    is_at_standstill,
    step,
)
from gate.gate_ipc import DEFAULT_HSR_PORT
from gate.gate_lidar import CorridorFilter, LidarPipeline
from gate.gate_link import DEFAULT_STATE_PORT, create_state_sender, send_state
from gate.gate_log import GateLogger, capture_harness_manifest, resolve_unique_log_path
from ros2.hsr_receiver import HsrReceiver

NODE_VERSION = "0.5.0"

# Command velocity message interface types ('twist' or 'twist_stamped')
DEFAULT_CMD_VEL_IN_TYPE: str = "twist"
DEFAULT_CMD_VEL_OUT_TYPE: str = "twist"
DEFAULT_CMD_TYPE: str = "twist"  # Backward-compatible alias

# PAL Robotics TIAGo base physical dimensions & kinematics
DEFAULT_WHEEL_RADIUS_M: float = 0.098       # 98 mm radius
DEFAULT_TRACK_WIDTH_M: float = 0.4044       # 404.4 mm wheel separation
DEFAULT_ROBOT_HALF_WIDTH_M: float = 0.32    # 0.27m base half-width + 0.05m margin

# Hokuyo URG-04LX onboard lidar sensor defaults
DEFAULT_LIDAR_N_EXPECTED: int = 682         # 682 samples
DEFAULT_LIDAR_FOV_RAD: float = 4.1887902    # 240 degrees in radians

# Worst-case ROS 2 reaction latency budget (T_scan + T_transport + T_gate + T_jitter + T_actuator)
# Default 96.0 ms aligns with 3 control ticks (3 * 32ms) and the 96ms sensor staleness ceiling.
DEFAULT_T_REACT_MS: float = 96.0

# Lidar scan period and staleness threshold defaults (Simulation Profile)
# Physical 10 Hz hardware profile: lidar_period_ms = 100.0, lidar_stale_ms = 300.0, t_react_ms = 160.0
DEFAULT_LIDAR_PERIOD_MS: float = 32.0
DEFAULT_LIDAR_STALE_MS: float = 96.0

# Mode.RUN overrun freeze limit parameter (-1.0 = auto: max(180 ms, 3 * dt); 0.0 = disabled)
DEFAULT_MAX_RUN_TICK_GAP_MS: float = -1.0

# Odometry freshness watchdog ceiling (100 ms)
DEFAULT_ODOM_STALE_US: int = 100_000

# Default topic for ROS-native Layer 1B reflex telemetry JSON strings
DEFAULT_HSR_TOPIC: str = "/hsr/telemetry"

try:
    import rclpy
    from rclpy.executors import ExternalShutdownException
    from rclpy.node import Node
    from rclpy.qos import qos_profile_sensor_data
    from geometry_msgs.msg import Twist
    try:
        from geometry_msgs.msg import TwistStamped
    except (ImportError, AttributeError):
        # Accommodates minimal environments or synthetic test mocks that define only Twist
        TwistStamped = None
    from nav_msgs.msg import Odometry
    from sensor_msgs.msg import LaserScan
    from std_msgs.msg import String

    ROS2_AVAILABLE = True
    ROS2_IMPORT_ERROR = None
except ImportError as exc:
    rclpy = None
    ExternalShutdownException = Exception
    Node = object  # Fallback base class for linting on non-ROS hosts
    qos_profile_sensor_data = None
    Twist = None
    TwistStamped = None
    Odometry = None
    LaserScan = None
    String = None
    ROS2_AVAILABLE = False
    ROS2_IMPORT_ERROR = repr(exc)


# ----------------------------------------------------------------------------
# Pure Kinematic Translators & Guards (Zero ROS 2 Dependencies)
# ----------------------------------------------------------------------------
def _is_real_number(x: Any) -> bool:
    """Predicate: true for finite int/float, strictly rejecting bool."""
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def should_skip_stale_run_state(
    mode: Mode,
    elapsed_us: int,
    gap_limit_us: int,
) -> bool:
    """
    Pure predicate: returns True when a /gate/state frame must be skipped
    after a mid-tick stall or clock regression.

    Skips ONLY Mode.RUN frames (which claim motion may proceed). Late
    TRIPPED and AWAITING_RESET frames remain true and continue publishing.
    """
    return mode == Mode.RUN and (elapsed_us < 0 or elapsed_us > gap_limit_us)


def validate_cmd_vel_types(
    cmd_vel_in_type: Any,
    cmd_vel_out_type: Any,
    *,
    twist_stamped_cls: Any = None,
) -> Tuple[str, str]:
    """
    Validates cmd_vel_in_type and cmd_vel_out_type parameters ('twist' or 'twist_stamped').
    Fails closed with ValueError on invalid values, and RuntimeError if 'twist_stamped'
    is configured when geometry_msgs.msg.TwistStamped is unavailable.
    """
    in_type = str(cmd_vel_in_type).strip().lower()
    out_type = str(cmd_vel_out_type).strip().lower()
    for param_name, param_val in [
        ("cmd_vel_in_type", in_type),
        ("cmd_vel_out_type", out_type),
    ]:
        if param_val not in ("twist", "twist_stamped"):
            raise ValueError(
                f"Invalid configuration: {param_name} must be 'twist' or 'twist_stamped', got {param_val!r}"
            )
        if param_val == "twist_stamped" and twist_stamped_cls is None:
            raise RuntimeError(
                f"Configuration error: {param_name}='twist_stamped' requires geometry_msgs.msg.TwistStamped, "
                "which is not available in this environment."
            )
    return in_type, out_type


def extract_twist_speeds(msg: Any, expected_type: str = "twist") -> Tuple[float, float]:
    """
    Extracts (linear_x_mps, angular_z_radps) from geometry_msgs/Twist
    or geometry_msgs/TwistStamped based on expected_type.
    Ignores header.stamp and frame_id (freshness is evaluated on receive time).
    Fails closed with ValueError on None, missing attributes, bools, or non-finite values.
    """
    if msg is None:
        raise ValueError("Velocity message cannot be None.")
    if expected_type not in ("twist", "twist_stamped"):
        raise ValueError(f"Unknown expected_type: {expected_type!r}")

    try:
        if expected_type == "twist_stamped":
            twist_obj = msg.twist
        else:
            twist_obj = msg

        linear = twist_obj.linear
        angular = twist_obj.angular
        lin_x = linear.x
        ang_z = angular.z
    except (AttributeError, TypeError) as exc:
        raise ValueError(f"Malformed {expected_type} velocity message: {exc}") from exc

    if not _is_real_number(lin_x) or not _is_real_number(ang_z):
        raise ValueError(
            f"Velocities must be finite real numbers (rejecting bool/nan/inf): lin_x={lin_x!r}, ang_z={ang_z!r}"
        )
    return float(lin_x), float(ang_z)


def twist_to_wheel_speeds(
    linear_x_mps: float,
    angular_z_radps: float,
    *,
    track_width_m: float = DEFAULT_TRACK_WIDTH_M,
    wheel_radius_m: float = DEFAULT_WHEEL_RADIUS_M,
) -> Tuple[int, int]:
    """
    Translates body linear/angular twist to integer left and right wheel speeds
    in micro-radians per second (urad/s). Fails closed on NaN/Inf.
    """
    if not math.isfinite(linear_x_mps) or not math.isfinite(angular_z_radps):
        raise ValueError(
            f"Velocities must be finite: linear={linear_x_mps!r}, angular={angular_z_radps!r}"
        )
    if track_width_m <= 0.0 or wheel_radius_m <= 0.0:
        raise ValueError("Kinematic dimensions must be strictly positive.")

    half_track = track_width_m / 2.0
    v_left = linear_x_mps - (angular_z_radps * half_track)
    v_right = linear_x_mps + (angular_z_radps * half_track)

    w_left_radps = v_left / wheel_radius_m
    w_right_radps = v_right / wheel_radius_m

    try:
        w_left_urad_s = round(w_left_radps * 1_000_000)
        w_right_urad_s = round(w_right_radps * 1_000_000)
        if not math.isfinite(w_left_urad_s) or not math.isfinite(w_right_urad_s):
            raise ValueError("Computed wheel speeds exceed finite range.")
        return int(w_left_urad_s), int(w_right_urad_s)
    except (OverflowError, ArithmeticError) as exc:
        raise ValueError(f"Velocities out of representable numeric range: {exc}") from exc


def wheel_speeds_to_twist(
    cmd_left_urad_s: int,
    cmd_right_urad_s: int,
    *,
    track_width_m: float = DEFAULT_TRACK_WIDTH_M,
    wheel_radius_m: float = DEFAULT_WHEEL_RADIUS_M,
) -> Tuple[float, float]:
    """Translates integer gate wheel commands (urad/s) back into body twist (v_x, w_z)."""
    if track_width_m <= 0.0 or wheel_radius_m <= 0.0:
        raise ValueError("Kinematic dimensions must be strictly positive.")

    w_left_radps = cmd_left_urad_s / 1_000_000.0
    w_right_radps = cmd_right_urad_s / 1_000_000.0

    v_left = w_left_radps * wheel_radius_m
    v_right = w_right_radps * wheel_radius_m

    linear_x = (v_right + v_left) / 2.0
    angular_z = (v_right - v_left) / track_width_m

    return linear_x, angular_z


def twist_to_proposal(
    seq: int,
    sim_stamp_us: int,
    linear_x_mps: float,
    angular_z_radps: float,
    *,
    session_id: int = 0,
    track_width_m: float = DEFAULT_TRACK_WIDTH_M,
    wheel_radius_m: float = DEFAULT_WHEEL_RADIUS_M,
) -> Proposal:
    """Constructs a validated Proposal object from twist velocity inputs."""
    left_urad_s, right_urad_s = twist_to_wheel_speeds(
        linear_x_mps,
        angular_z_radps,
        track_width_m=track_width_m,
        wheel_radius_m=wheel_radius_m,
    )
    return Proposal(
        seq=seq,
        sim_stamp_us=sim_stamp_us,
        left_urad_s=left_urad_s,
        right_urad_s=right_urad_s,
        session_id=session_id,
    )


# ----------------------------------------------------------------------------
# Pure Lidar Translators & Metadata Validation (Zero ROS 2 Dependencies)
# ----------------------------------------------------------------------------
def validate_laserscan_metadata(
    msg: Any,
    expected_n: int,
    expected_fov_rad: float,
    *,
    fov_tolerance_rad: float = 0.087,
    center_tolerance_rad: float = 0.087,
) -> Tuple[bool, Optional[str]]:
    """
    Pure validation of sensor_msgs/LaserScan metadata against physical invariants.
    Never raises. Returns (is_valid, failure_reason_token).
    """
    try:
        # 1. metadata_missing
        if msg is None:
            return False, "metadata_missing"
        required_attrs = (
            "angle_min", "angle_max", "angle_increment",
            "range_min", "range_max", "ranges", "header",
        )
        for attr in required_attrs:
            if not hasattr(msg, attr):
                return False, "metadata_missing"
        header = getattr(msg, "header", None)
        if header is None or not hasattr(header, "frame_id") or not hasattr(header, "stamp"):
            return False, "metadata_missing"
        stamp = getattr(header, "stamp", None)
        if stamp is None or not hasattr(stamp, "sec") or not hasattr(stamp, "nanosec"):
            return False, "metadata_missing"

        # 2. beam_count_mismatch
        ranges = msg.ranges
        if ranges is None:
            return False, "beam_count_mismatch"
        try:
            if len(ranges) != expected_n:
                return False, "beam_count_mismatch"
        except (TypeError, AttributeError):
            return False, "beam_count_mismatch"

        # 3. stamp_invalid
        sec = stamp.sec
        nanosec = stamp.nanosec
        if isinstance(sec, bool) or not isinstance(sec, int) or sec < 0:
            return False, "stamp_invalid"
        if isinstance(nanosec, bool) or not isinstance(nanosec, int) or nanosec < 0 or nanosec >= 1_000_000_000:
            return False, "stamp_invalid"

        # 4. frame_id_invalid
        frame_id = header.frame_id
        if not isinstance(frame_id, str) or not frame_id.strip():
            return False, "frame_id_invalid"

        # 5. angle_increment_invalid
        inc = msg.angle_increment
        if not _is_real_number(inc) or inc <= 0.0:
            return False, "angle_increment_invalid"

        # 6. angle_bounds_invalid
        a_min = msg.angle_min
        a_max = msg.angle_max
        if not _is_real_number(a_min) or not _is_real_number(a_max) or a_min >= a_max:
            return False, "angle_bounds_invalid"

        # 7. fov_mismatch
        span = a_max - a_min
        if abs(span - expected_fov_rad) > fov_tolerance_rad:
            return False, "fov_mismatch"

        # 8. angle_increment_inconsistent
        if abs(span - inc * (expected_n - 1)) > 1.5 * inc:
            return False, "angle_increment_inconsistent"

        # 9. scan_not_centered
        if abs(a_min + a_max) > center_tolerance_rad:
            return False, "scan_not_centered"

        # 10. range_limits_invalid
        r_min = msg.range_min
        r_max = msg.range_max
        if not _is_real_number(r_min) or not _is_real_number(r_max) or r_min < 0.0 or r_min >= r_max:
            return False, "range_limits_invalid"

        return True, None
    except Exception:
        return False, "metadata_missing"


def create_lidar_pipeline(
    n_samples: int,
    fov_rad: float,
    *,
    half_width_m: float = DEFAULT_ROBOT_HALF_WIDTH_M,
) -> LidarPipeline:
    """Factory helper creating an authoritative LidarPipeline and CorridorFilter."""
    corridor = CorridorFilter(n_samples=n_samples, fov_rad=fov_rad, half_width_m=half_width_m)
    return LidarPipeline(corridor=corridor)


def process_laser_scan(
    ranges: Optional[Sequence[float]],
    stamp_sec: int,
    stamp_nanosec: int,
    pipeline: LidarPipeline,
    *,
    stalled: bool = False,
    range_min: Optional[float] = None,
    range_max: Optional[float] = None,
) -> Tuple[Optional[List[float]], Optional[int], int]:
    """Translates raw LaserScan ranges and ROS sec/nanosec timestamps into corridor returns."""
    if stamp_sec < 0 or stamp_nanosec < 0:
        raise ValueError("Timestamps must be non-negative.")
    if not isinstance(pipeline, LidarPipeline):
        raise TypeError("pipeline must be an instance of LidarPipeline")

    stamp_us = int(stamp_sec * 1_000_000 + stamp_nanosec // 1_000)
    return pipeline.process(
        ranges,
        stamp_us,
        stalled=stalled,
        range_min=range_min,
        range_max=range_max,
    )


# ----------------------------------------------------------------------------
# Pure Flight-Log Initialization & Fault Latch (Zero ROS 2 Dependencies)
# ----------------------------------------------------------------------------
def open_node_flight_logger(
    flight_log_path: str,
    *,
    run_id: str,
    params: GateParams,
    gate_version: str = GATE_CORE_VERSION,
) -> Tuple[Optional[GateLogger], str, bool]:
    """
    Initializes a GateLogger for QerraGateNode.
    If flight_log_path already exists and is non-empty, rotates to a unique
    sibling path so restarts never append seq=0 onto an existing audit log.
    Returns (logger, resolved_path, rotated).
    """
    cleaned = flight_log_path.strip()
    if not cleaned or cleaned.lower() == "none":
        return None, cleaned, False
    resolved_path = resolve_unique_log_path(cleaned)
    rotated = resolved_path != cleaned
    manifest = capture_harness_manifest()
    manifest["params"] = asdict(params)
    logger = GateLogger(
        filepath=resolved_path,
        run_id=run_id,
        gate_version=gate_version,
        manifest=manifest,
    )
    return logger, resolved_path, rotated


class NodeFaultLatch:
    """
    Pure-Python fault latch enforcing fail-closed persistence across control ticks.

    Once an unhandled exception or critical runtime fault trips the latch, it remains
    latched for the remaining lifetime of the process. All subsequent control cycles
    are forced fail-closed (0.0 wheel commands) and publish diagnostic FAULT telemetry.
    """

    def __init__(self) -> None:
        self._latched: bool = False
        self._fault_reason: Optional[str] = None

    @property
    def is_latched(self) -> bool:
        return self._latched

    @property
    def fault_reason(self) -> Optional[str]:
        return self._fault_reason

    def trip(self, reason: Any) -> None:
        """Latches the fault fail-closed. Retains the initial root-cause reason."""
        if not self._latched:
            self._latched = True
            msg = str(reason).strip()
            self._fault_reason = msg if msg else "Unknown node fault"


def format_gate_state_json(
    state: GateState,
    result_record: Dict[str, Any],
    *,
    t_react_us: int = 96_000,
    lidar_stale_us: int = 96_000,
    lidar_period_us: int = 32_000,
    max_run_tick_gap_us: int = DEFAULT_MAX_RUN_TICK_GAP_US,
    flight_log_active: bool = False,
    flight_log_seq: Optional[int] = None,
    log_write_failed: bool = False,
    hsr_source: str = "none",
    hsr_required: bool = False,
    standstill_required: bool = False,
    standstill_ok: Optional[bool] = None,
    hsr_drained: int = 0,
    hsr_rejected: int = 0,
    hsr_last_rejection_reason: Optional[str] = None,
    hsr_error: Optional[str] = None,
    hsr_frozen: bool = False,
    hsr_rebase: bool = False,
    hsr_rebase_streak: int = 0,
    fault_latched: bool = False,
    fault_reason: Optional[str] = None,
) -> str:
    """Formats gate decision and state metrics into a clean JSON string with diagnostics."""
    if fault_latched:
        mode_str = "FAULT"
        reason_str = f"NODE_FAULT_LATCHED: {fault_reason}"
        events_list = []
        clamp_cause_val = None
        left_urad = 0
        right_urad = 0
        meas_left_urad = None
        meas_right_urad = None
        standstill_ok_val = False if standstill_required else True
    elif log_write_failed:
        mode_str = "TRIPPED"
        reason_str = Reason.TRIP_LOG_FAILURE
        events_list = []
        clamp_cause_val = None
        left_urad = 0
        right_urad = 0
        meas_left_urad = None
        meas_right_urad = None
        standstill_ok_val = False if standstill_required else True
    else:
        mode_str = state.mode.value
        reason_str = result_record.get("reason")
        events_raw = result_record.get("events", [])
        events_list = list(events_raw) if isinstance(events_raw, (list, tuple)) else []
        clamp_cause_val = result_record.get("clamp_cause")
        left_urad = result_record.get("cmd_left_urad_s")
        right_urad = result_record.get("cmd_right_urad_s")
        inputs_rec = result_record.get("inputs", {}) if isinstance(result_record.get("inputs"), dict) else {}
        meas_left_urad = inputs_rec.get("meas_left_urad_s")
        meas_right_urad = inputs_rec.get("meas_right_urad_s")
        if standstill_ok is not None:
            standstill_ok_val = standstill_ok
        elif meas_left_urad is None or meas_right_urad is None:
            standstill_ok_val = not standstill_required
        else:
            standstill_ok_val = (abs(meas_left_urad) <= 50_000 and abs(meas_right_urad) <= 50_000)

    payload = {
        "node_version": NODE_VERSION,
        "gate_version": GATE_CORE_VERSION,
        "mode": mode_str,
        "reason": reason_str,
        "events": events_list,
        "clamp_cause": clamp_cause_val,
        "d_stop_mm": result_record.get("d_stop_mm"),
        "lidar_min_mm": result_record.get("lidar_min_mm"),
        "t_react_us": t_react_us,
        "lidar_stale_us": lidar_stale_us,
        "lidar_period_us": lidar_period_us,
        "max_run_tick_gap_us": max_run_tick_gap_us,
        "flight_log_active": flight_log_active,
        "flight_log_seq": flight_log_seq,
        "hsr_status": result_record.get("hsr_status"),
        "hsr_source": hsr_source,
        "hsr_required": hsr_required,
        "standstill_required": standstill_required,
        "standstill_ok": standstill_ok_val,
        "meas_left_urad_s": meas_left_urad,
        "meas_right_urad_s": meas_right_urad,
        "hsr_drained_total": hsr_drained,
        "hsr_rejected_total": hsr_rejected,
        "hsr_last_rejection_reason": hsr_last_rejection_reason,
        "hsr_socket_error": hsr_error,
        "hsr_frozen": hsr_frozen,
        "hsr_rebase_in_progress": hsr_rebase,
        "hsr_rebase_streak": hsr_rebase_streak,
        "fault_latched": fault_latched,
        "fault_reason": fault_reason,
        "proposal_seq": result_record.get("proposal_seq"),
        "proposal_age_us": result_record.get("proposal_age_us"),
        "cmd_left_urad_s": left_urad,
        "cmd_right_urad_s": right_urad,
    }
    return json.dumps(payload, separators=(",", ":"))


# ----------------------------------------------------------------------------
# ROS 2 Host Guard & Entry Point
# ----------------------------------------------------------------------------
def require_ros2() -> None:
    """Raise a clear error if rclpy could not be imported."""
    if not ROS2_AVAILABLE:
        raise RuntimeError(
            "rclpy is not importable in this environment; the QERRA gate "
            "node cannot run here. Import error: " + str(ROS2_IMPORT_ERROR)
        )


# ----------------------------------------------------------------------------
# ROS 2 Supervisory Gate Node Class (Active when ROS 2 is available)
# ----------------------------------------------------------------------------
if ROS2_AVAILABLE:

    class QerraGateNode(Node):
        """
        ROS 2 Simplex Supervisory Gate Node. Holds exclusive 32 ms write
        authority over /cmd_vel_safe to protect the robot base controller.
        """

        def __init__(self) -> None:
            super().__init__("qerra_gate_node")

            self.declare_parameter("cmd_vel_in_type", DEFAULT_CMD_VEL_IN_TYPE)
            self.declare_parameter("cmd_vel_out_type", DEFAULT_CMD_VEL_OUT_TYPE)
            self.declare_parameter("rate_hz", 31.25)
            self.declare_parameter("track_width_m", DEFAULT_TRACK_WIDTH_M)
            self.declare_parameter("wheel_radius_m", DEFAULT_WHEEL_RADIUS_M)
            self.declare_parameter("robot_half_width_m", DEFAULT_ROBOT_HALF_WIDTH_M)
            self.declare_parameter("lidar_n_expected", DEFAULT_LIDAR_N_EXPECTED)
            self.declare_parameter("lidar_fov_rad", DEFAULT_LIDAR_FOV_RAD)
            self.declare_parameter("t_react_ms", DEFAULT_T_REACT_MS)
            self.declare_parameter("lidar_period_ms", DEFAULT_LIDAR_PERIOD_MS)
            self.declare_parameter("lidar_stale_ms", DEFAULT_LIDAR_STALE_MS)
            self.declare_parameter("max_run_tick_gap_ms", DEFAULT_MAX_RUN_TICK_GAP_MS)
            self.declare_parameter("flight_log_path", "")
            self.declare_parameter("hsr_source", "udp")
            self.declare_parameter("hsr_topic", DEFAULT_HSR_TOPIC)
            self.declare_parameter("hsr_port", DEFAULT_HSR_PORT)
            self.declare_parameter("hsr_required", True)
            self.declare_parameter("standstill_required", False)
            self.declare_parameter("state_port", DEFAULT_STATE_PORT)

            # Early parameter validation: fail closed before creating sockets or loggers
            self._cmd_vel_in_type, self._cmd_vel_out_type = validate_cmd_vel_types(
                self.get_parameter("cmd_vel_in_type").value,
                self.get_parameter("cmd_vel_out_type").value,
                twist_stamped_cls=TwistStamped,
            )

            rate_hz = float(self.get_parameter("rate_hz").value)
            timer_period_s = 1.0 / rate_hz if rate_hz > 0.0 else 0.032
            self._dt_us = int(round(timer_period_s * 1_000_000))
            dt_us = self._dt_us

            self._track_width_m = float(self.get_parameter("track_width_m").value)
            self._wheel_radius_m = float(self.get_parameter("wheel_radius_m").value)
            self._half_width_m = float(self.get_parameter("robot_half_width_m").value)
            self._lidar_n_expected = int(self.get_parameter("lidar_n_expected").value)
            self._lidar_fov_rad = float(self.get_parameter("lidar_fov_rad").value)
            self._t_react_ms = float(self.get_parameter("t_react_ms").value)
            self._lidar_period_ms = float(self.get_parameter("lidar_period_ms").value)
            self._lidar_stale_ms = float(self.get_parameter("lidar_stale_ms").value)
            self._max_run_tick_gap_ms = float(self.get_parameter("max_run_tick_gap_ms").value)
            self._flight_log_path = str(self.get_parameter("flight_log_path").value).strip()
            self._hsr_source = str(self.get_parameter("hsr_source").value).strip().lower()
            self._hsr_topic = str(self.get_parameter("hsr_topic").value).strip()
            self._hsr_port = int(self.get_parameter("hsr_port").value)
            self._hsr_required = bool(self.get_parameter("hsr_required").value)
            self._standstill_required = bool(self.get_parameter("standstill_required").value)
            self._state_port = int(self.get_parameter("state_port").value)

            # Parameter bounds validation (fail-closed on non-finite or negative)
            if self._t_react_ms < 0.0 or not math.isfinite(self._t_react_ms):
                raise ValueError(
                    f"Invalid configuration: t_react_ms must be finite and non-negative, got {self._t_react_ms!r}"
                )
            if self._lidar_period_ms <= 0.0 or not math.isfinite(self._lidar_period_ms):
                raise ValueError(
                    f"Invalid configuration: lidar_period_ms must be positive and finite, got {self._lidar_period_ms!r}"
                )
            if self._lidar_stale_ms <= 0.0 or not math.isfinite(self._lidar_stale_ms):
                raise ValueError(
                    f"Invalid configuration: lidar_stale_ms must be positive and finite, got {self._lidar_stale_ms!r}"
                )
            if not math.isfinite(self._max_run_tick_gap_ms) or (
                self._max_run_tick_gap_ms < 0.0 and self._max_run_tick_gap_ms != -1.0
            ):
                raise ValueError(
                    "Invalid configuration: max_run_tick_gap_ms must be -1.0 (auto), 0.0 (disabled), "
                    f"or a positive finite number, got {self._max_run_tick_gap_ms!r}"
                )

            self._t_react_us = int(round(self._t_react_ms * 1_000))
            self._lidar_period_us = int(round(self._lidar_period_ms * 1_000))
            self._lidar_stale_us = int(round(self._lidar_stale_ms * 1_000))
            if self._max_run_tick_gap_ms == -1.0:
                self._max_run_tick_gap_us = max(DEFAULT_MAX_RUN_TICK_GAP_US, 3 * dt_us)
            else:
                self._max_run_tick_gap_us = int(round(self._max_run_tick_gap_ms * 1_000))

            if self._max_run_tick_gap_us > 0 and self._max_run_tick_gap_us < 2 * dt_us:
                min_run_gap_ms = (2 * dt_us) / 1000.0
                raise ValueError(
                    f"Invalid configuration: max_run_tick_gap_ms ({self._max_run_tick_gap_ms} ms) must be "
                    f"0.0 (disabled) or >= 2 * dt ({min_run_gap_ms:.1f} ms)."
                )

            # GateParams safety invariant: t_stale_us >= 2 * lidar_period_us + dt_us
            if self._lidar_stale_us < 2 * self._lidar_period_us + dt_us:
                min_stale_ms = (2 * self._lidar_period_us + dt_us) / 1000.0
                raise ValueError(
                    f"Invalid configuration: lidar_stale_ms ({self._lidar_stale_ms} ms) must be >= "
                    f"2 * lidar_period_ms + dt ({min_stale_ms:.1f} ms) to satisfy core safety invariants."
                )

            # Allowed HSR sources: topic (ROS 2 native), udp (Webots/legacy), none (obstacle-only)
            if self._hsr_source not in ("topic", "udp", "none"):
                raise ValueError(
                    f"Invalid configuration: hsr_source must be 'topic', 'udp', or 'none', got {self._hsr_source!r}"
                )

            # Configuration guard: cannot require HSR if no source is active
            if self._hsr_source == "none" and self._hsr_required:
                raise ValueError(
                    "Invalid configuration: hsr_required=True cannot be used with hsr_source='none'. "
                    "Set hsr_required=False for explicit obstacle-only mode."
                )

            # Node runtime state holds (AR-3: live gate parameters instantiated at startup)
            self._state = initial_state()
            self._params = get_live_gate_params(
                lidar_n_expected=self._lidar_n_expected,
                dt_us=self._dt_us,
                wheel_radius_mm=int(round(self._wheel_radius_m * 1000)),
                hsr_required=self._hsr_required,
                t_react_us=self._t_react_us,
                lidar_period_us=self._lidar_period_us,
                t_stale_us=self._lidar_stale_us,
                standstill_required=self._standstill_required,
                max_run_tick_gap_us=self._max_run_tick_gap_us,
            )
            self._lidar_pipeline = create_lidar_pipeline(
                n_samples=self._lidar_n_expected,
                fov_rad=self._lidar_fov_rad,
                half_width_m=self._half_width_m,
            )

            # Persistent node-level fault latch
            self._fault_latch = NodeFaultLatch()

            # Hash-chained flight recorder (R-09, R-10, V8 manifest anchoring)
            self._flight_logger: Optional[GateLogger] = None
            self._log_write_failed: bool = False
            if self._flight_log_path and self._flight_log_path.lower() != "none":
                try:
                    self._flight_logger, resolved_log_path, rotated = open_node_flight_logger(
                        self._flight_log_path,
                        run_id=f"ros2_{self.get_name()}_{self._get_ros_time_us()}",
                        params=self._params,
                        gate_version=GATE_CORE_VERSION,
                    )
                    if rotated:
                        self.get_logger().warn(
                            f"Existing non-empty flight log found at {self._flight_log_path!r}; "
                            f"rotated to {resolved_log_path!r} to preserve SHA-256 chain integrity."
                        )
                    self._flight_log_path = resolved_log_path
                except Exception as exc:
                    self.get_logger().error(
                        f"Failed to initialize flight log at {self._flight_log_path!r} (R-10): {exc}"
                    )
                    self._log_write_failed = True

            # Asynchronous HSR reflex telemetry receiver with stream monitor
            self._hsr_receiver = HsrReceiver(
                port=self._hsr_port,
                enabled=(self._hsr_source in ("udp", "topic")),
                use_socket=(self._hsr_source == "udp"),
            )

            # UDP simulation clock sender to drive synthetic producers
            self._state_sock = create_state_sender()

            self._latest_proposal: Optional[Proposal] = None
            self._proposal_invalid: bool = False
            self._proposal_seq = 0
            self._latest_ranges: Optional[List[float]] = None
            self._lidar_stamp_us: Optional[int] = None
            self._raw_valid_points: Optional[int] = None

            # Measured Odometry tracking
            self._meas_left_urad_s: Optional[int] = None
            self._meas_right_urad_s: Optional[int] = None
            self._odom_stamp_us: Optional[int] = None

            self._reset_requested = False
            self._hsr_status: Optional[str] = None
            self._hsr_stamp_us: Optional[int] = None

            # Subscriptions
            in_msg_type = TwistStamped if self._cmd_vel_in_type == "twist_stamped" else Twist
            out_msg_type = TwistStamped if self._cmd_vel_out_type == "twist_stamped" else Twist

            self._sub_cmd = self.create_subscription(
                in_msg_type, "/cmd_vel", self._cmd_vel_callback, 10
            )
            # Standard sensor-data profile (Best Effort + Volatile) for physical LiDAR interoperability
            self._sub_scan = self.create_subscription(
                LaserScan, "/scan", self._scan_callback, qos_profile_sensor_data
            )
            self._sub_reset = self.create_subscription(
                String, "/gate/reset", self._reset_callback, 10
            )
            self._sub_odom = self.create_subscription(
                Odometry, "/odom", self._odom_callback, 10
            )

            # ROS-native HSR reflex telemetry topic subscription
            self._sub_hsr = None
            if self._hsr_source == "topic":
                self._sub_hsr = self.create_subscription(
                    String, self._hsr_topic, self._hsr_topic_callback, 10
                )

            # Publishers
            self._pub_cmd_safe = self.create_publisher(out_msg_type, "/cmd_vel_safe", 10)
            self._pub_state = self.create_publisher(String, "/gate/state", 10)

            # Deterministic Timer
            self._timer = self.create_timer(timer_period_s, self._tick_callback)

            self.get_logger().info(
                f"QERRA Supervisory Gate Node v{NODE_VERSION} initialized. "
                f"Cmd in/out: {self._cmd_vel_in_type} -> {self._cmd_vel_out_type} | "
                f"Tick: {timer_period_s * 1000:.1f} ms | "
                f"Run tick gap: {self._max_run_tick_gap_us / 1000.0:.1f} ms ({self._max_run_tick_gap_us} us) | "
                f"Lidar: {self._lidar_n_expected} beams, T={self._lidar_period_ms:.1f} ms, Stale={self._lidar_stale_ms:.1f} ms | "
                f"t_react: {self._t_react_ms:.1f} ms ({self._t_react_us} us) | "
                f"Standstill required: {self._standstill_required} | "
                f"HSR: source={self._hsr_source}, "
                f"topic={self._hsr_topic if self._hsr_source == 'topic' else 'N/A'}, "
                f"port={self._hsr_port if self._hsr_source == 'udp' else 'N/A'}, "
                f"required={self._hsr_required} | "
                f"Flight log: {self._flight_log_path if self._flight_logger else 'disabled'}"
            )

        def _get_ros_time_us(self) -> int:
            """
            Unified ROS Clock: returns current ROS time in microseconds.
            Matches the clock domain of /scan timestamps (respects use_sim_time).
            """
            return self.get_clock().now().nanoseconds // 1_000

        def _publish_cmd_safe(
            self,
            linear_x: float,
            angular_z: float,
            *,
            stamp_us: Optional[int] = None,
        ) -> None:
            """Publishes safe velocities formatted as Twist or TwistStamped."""
            if not rclpy.ok() or self._pub_cmd_safe is None:
                return
            try:
                if self._cmd_vel_out_type == "twist_stamped":
                    msg = TwistStamped()
                    if stamp_us is not None:
                        msg.header.stamp.sec = int(stamp_us // 1_000_000)
                        msg.header.stamp.nanosec = int((stamp_us % 1_000_000) * 1_000)
                    else:
                        msg.header.stamp = self.get_clock().now().to_msg()
                    msg.header.frame_id = ""
                    msg.twist.linear.x = float(linear_x)
                    msg.twist.angular.z = float(angular_z)
                else:
                    msg = Twist()
                    msg.linear.x = float(linear_x)
                    msg.angular.z = float(angular_z)
                self._pub_cmd_safe.publish(msg)
            except Exception:
                pass

        def _cmd_vel_callback(self, msg: Any) -> None:
            """Receives untrusted proposed velocities and builds a causal Proposal."""
            self._proposal_seq += 1
            now_us = self._get_ros_time_us()
            try:
                lin_x, ang_z = extract_twist_speeds(msg, expected_type=self._cmd_vel_in_type)
                self._latest_proposal = twist_to_proposal(
                    seq=self._proposal_seq,
                    sim_stamp_us=now_us,
                    linear_x_mps=lin_x,
                    angular_z_radps=ang_z,
                    session_id=1,
                    track_width_m=self._track_width_m,
                    wheel_radius_m=self._wheel_radius_m,
                )
                self._proposal_invalid = False
            except (ValueError, ArithmeticError) as exc:
                self.get_logger().warn(f"Rejected invalid velocity proposal: {exc}")
                self._latest_proposal = None
                self._proposal_invalid = True

        def _odom_callback(self, msg: Odometry) -> None:
            """Ingests measured chassis odometry twist and computes wheel velocities."""
            try:
                lin_x = float(msg.twist.twist.linear.x)
                ang_z = float(msg.twist.twist.angular.z)
                w_left, w_right = twist_to_wheel_speeds(
                    lin_x,
                    ang_z,
                    track_width_m=self._track_width_m,
                    wheel_radius_m=self._wheel_radius_m,
                )
                self._meas_left_urad_s = w_left
                self._meas_right_urad_s = w_right
                self._odom_stamp_us = self._get_ros_time_us()
            except Exception as exc:
                self.get_logger().warn(f"Invalid /odom twist received: {exc}")
                self._meas_left_urad_s = None
                self._meas_right_urad_s = None

        def _scan_callback(self, msg: LaserScan) -> None:
            """Ingests laser scan using fixed parameter geometry (Fail-Closed on Metadata/Geometry Mismatch)."""
            valid_metadata, failure_token = validate_laserscan_metadata(
                msg,
                expected_n=self._lidar_n_expected,
                expected_fov_rad=self._lidar_fov_rad,
            )
            if not valid_metadata:
                self.get_logger().warn(
                    f"Scan metadata invalid ({failure_token}). Discarding scan to fail closed."
                )
                self._latest_ranges = None
                self._lidar_stamp_us = None
                self._raw_valid_points = None
                return

            try:
                filtered, stamp_us, valid_pts = process_laser_scan(
                    ranges=msg.ranges,
                    stamp_sec=msg.header.stamp.sec,
                    stamp_nanosec=msg.header.stamp.nanosec,
                    pipeline=self._lidar_pipeline,
                    range_min=float(msg.range_min),
                    range_max=float(msg.range_max),
                )
                self._latest_ranges = filtered
                self._lidar_stamp_us = stamp_us
                self._raw_valid_points = valid_pts
            except Exception as exc:
                self.get_logger().error(f"Scan processing exception: {exc}. Discarding scan.")
                self._latest_ranges = None
                self._lidar_stamp_us = None
                self._raw_valid_points = None

        def _reset_callback(self, msg: String) -> None:
            """Accepts operator reset trigger."""
            if msg.data.strip().lower() == RESET_SOURCE_OPERATOR:
                self._reset_requested = True

        def _hsr_topic_callback(self, msg: String) -> None:
            """Receives ROS-native Layer 1B reflex telemetry JSON strings."""
            if hasattr(self, "_hsr_receiver") and self._hsr_receiver is not None:
                self._hsr_receiver.push(msg.data)

        def _publish_fault_state(self) -> None:
            """Publishes /gate/state telemetry indicating persistent latched fault."""
            if not rclpy.ok():
                return
            try:
                state_msg = String()
                state_msg.data = format_gate_state_json(
                    self._state,
                    {"reason": f"NODE_FAULT_LATCHED: {self._fault_latch.fault_reason}", "events": []},
                    t_react_us=self._t_react_us,
                    lidar_stale_us=self._lidar_stale_us,
                    lidar_period_us=self._lidar_period_us,
                    max_run_tick_gap_us=self._max_run_tick_gap_us,
                    flight_log_active=(self._flight_logger is not None),
                    flight_log_seq=(self._flight_logger.seq if self._flight_logger else None),
                    log_write_failed=self._log_write_failed,
                    hsr_source=self._hsr_source,
                    hsr_required=self._hsr_required,
                    standstill_required=self._standstill_required,
                    standstill_ok=(not self._standstill_required),
                    hsr_drained=getattr(self._hsr_receiver, "packets_drained_total", 0),
                    hsr_rejected=getattr(self._hsr_receiver, "packets_rejected_total", 0),
                    hsr_last_rejection_reason=getattr(self._hsr_receiver, "last_rejection_reason", None),
                    hsr_error=getattr(self._hsr_receiver, "socket_error", None),
                    hsr_frozen=getattr(self._hsr_receiver, "frozen_latched", False),
                    hsr_rebase=getattr(self._hsr_receiver, "rebase_in_progress", False),
                    hsr_rebase_streak=getattr(self._hsr_receiver, "rebase_streak", 0),
                    fault_latched=True,
                    fault_reason=self._fault_latch.fault_reason,
                )
                self._pub_state.publish(state_msg)
            except Exception:
                pass

        def _tick_callback(self) -> None:
            """Deterministic Gate evaluation tick (Fail-Closed Guarantees)."""
            if not rclpy.ok():
                return

            if self._fault_latch.is_latched:
                if rclpy.ok():
                    try:
                        self._publish_cmd_safe(0.0, 0.0)
                        self._publish_fault_state()
                    except Exception:
                        pass
                return

            try:
                now_us = self._get_ros_time_us()
                reset_source = RESET_SOURCE_OPERATOR if self._reset_requested else None
                self._reset_requested = False

                proposal_invalid = self._proposal_invalid
                self._proposal_invalid = False

                send_state(self._state_sock, now_us, port=self._state_port)

                # Poll HSR reflex telemetry stream (stream monitor & freeze detection)
                self._hsr_status, self._hsr_stamp_us = self._hsr_receiver.poll(now_us)

                # Freshness watchdog on measured odometry: if stale (>100ms) or clock anomaly (<0), fail closed to None
                meas_l = self._meas_left_urad_s
                meas_r = self._meas_right_urad_s
                if self._odom_stamp_us is not None:
                    odom_age_us = now_us - self._odom_stamp_us
                    if odom_age_us < 0 or odom_age_us > DEFAULT_ODOM_STALE_US:
                        meas_l = None
                        meas_r = None

                standstill_ok = is_at_standstill(self._params, meas_l, meas_r)

                inputs = GateInputs(
                    sim_time_us=now_us,
                    proposal=self._latest_proposal,
                    proposal_invalid=proposal_invalid,
                    ranges_m=self._latest_ranges,
                    lidar_stamp_us=self._lidar_stamp_us,
                    reset_source=reset_source,
                    log_write_failed=self._log_write_failed,
                    raw_valid_points=self._raw_valid_points,
                    hsr_status=self._hsr_status,
                    hsr_stamp_us=self._hsr_stamp_us,
                    meas_left_urad_s=meas_l,
                    meas_right_urad_s=meas_r,
                )

                result = step(self._state, self._params, inputs)
                self._state = result.state

                # Append to SHA-256 hash-chained flight log (R-09, R-10)
                if self._flight_logger is not None:
                    try:
                        wall_ns = self.get_clock().now().nanoseconds
                        self._flight_logger.append(result.record, wall_ns=wall_ns)
                        self._log_write_failed = False
                    except Exception as exc:
                        self.get_logger().error(f"Flight log append failed (R-10): {exc}")
                        self._log_write_failed = True

                # Actuator publication (fail-closed clamped)
                if self._log_write_failed:
                    safe_linear_x = 0.0
                    safe_angular_z = 0.0
                else:
                    safe_linear_x, safe_angular_z = wheel_speeds_to_twist(
                        result.cmd_left_urad_s,
                        result.cmd_right_urad_s,
                        track_width_m=self._track_width_m,
                        wheel_radius_m=self._wheel_radius_m,
                    )

                if not rclpy.ok():
                    return

                # Skip stale nonzero publish if stalled mid-tick between now_us and publish;
                # also stamp TwistStamped with decision time now_us so controllers enforce cmd_vel_timeout.
                gap_limit_us = (
                    self._max_run_tick_gap_us if self._max_run_tick_gap_us > 0 else self._params.t_watch_us
                )
                publish_elapsed_us = self._get_ros_time_us() - now_us
                if (safe_linear_x != 0.0 or safe_angular_z != 0.0) and (
                    publish_elapsed_us < 0 or publish_elapsed_us > gap_limit_us
                ):
                    self.get_logger().warn(
                        f"Skipped stale nonzero publish after mid-tick stall "
                        f"({publish_elapsed_us} us > {gap_limit_us} us)."
                    )
                else:
                    self._publish_cmd_safe(safe_linear_x, safe_angular_z, stamp_us=now_us)

                # Publish diagnostic state telemetry
                state_msg = String()
                state_msg.data = format_gate_state_json(
                    self._state,
                    result.record,
                    t_react_us=self._t_react_us,
                    lidar_stale_us=self._lidar_stale_us,
                    lidar_period_us=self._lidar_period_us,
                    max_run_tick_gap_us=self._max_run_tick_gap_us,
                    flight_log_active=(self._flight_logger is not None),
                    flight_log_seq=(self._flight_logger.seq if self._flight_logger else None),
                    log_write_failed=self._log_write_failed,
                    hsr_source=self._hsr_source,
                    hsr_required=self._hsr_required,
                    standstill_required=self._standstill_required,
                    standstill_ok=standstill_ok,
                    hsr_drained=getattr(self._hsr_receiver, "packets_drained_total", 0),
                    hsr_rejected=getattr(self._hsr_receiver, "packets_rejected_total", 0),
                    hsr_last_rejection_reason=getattr(self._hsr_receiver, "last_rejection_reason", None),
                    hsr_error=getattr(self._hsr_receiver, "socket_error", None),
                    hsr_frozen=getattr(self._hsr_receiver, "frozen_latched", False),
                    hsr_rebase=getattr(self._hsr_receiver, "rebase_in_progress", False),
                    hsr_rebase_streak=getattr(self._hsr_receiver, "rebase_streak", 0),
                    fault_latched=False,
                    fault_reason=None,
                )

                # Re-measure elapsed time just before publishing /gate/state so a freeze
                # between command publish and state publish does not emit a stale RUN frame.
                # Only Mode.RUN frames are skipped; late TRIPPED/AWAITING_RESET still publish.
                state_elapsed_us = self._get_ros_time_us() - now_us
                effective_mode = Mode.TRIPPED if self._log_write_failed else self._state.mode
                if should_skip_stale_run_state(effective_mode, state_elapsed_us, gap_limit_us):
                    self.get_logger().warn(
                        f"Skipped stale RUN state publish after mid-tick stall "
                        f"({state_elapsed_us} us > {gap_limit_us} us)."
                    )
                else:
                    self._pub_state.publish(state_msg)

            except Exception as exc:
                if not rclpy.ok():
                    return
                self._fault_latch.trip(exc)
                try:
                    self.get_logger().error(
                        f"Tick exception: latching permanent node fault (holding 0.0 m/s fail-closed): {exc}"
                    )
                except Exception:
                    pass
                if rclpy.ok():
                    try:
                        self._publish_cmd_safe(0.0, 0.0)
                        self._publish_fault_state()
                    except Exception:
                        pass

        def destroy_node(self) -> bool:
            """
            Releases HSR receiver, flight logger, and state sockets, cleaning up resources.
            Emits a best-effort courtesy zero command before socket teardown.
            Safe to invoke multiple times (idempotent).
            """
            if getattr(self, "_destroyed_cleanly", False):
                return True
            self._destroyed_cleanly = True

            if hasattr(self, "_pub_cmd_safe") and self._pub_cmd_safe is not None:
                try:
                    self._publish_cmd_safe(0.0, 0.0)
                except Exception:
                    pass

            if hasattr(self, "_flight_logger") and self._flight_logger is not None:
                try:
                    self._flight_logger.close()
                except Exception:
                    pass
                self._flight_logger = None
            if hasattr(self, "_hsr_receiver"):
                self._hsr_receiver.close()
            if hasattr(self, "_state_sock") and self._state_sock is not None:
                try:
                    self._state_sock.close()
                except OSError:
                    pass
                self._state_sock = None
            return super().destroy_node()


def main(args=None) -> None:
    """ROS 2 node execution entry point."""
    require_ros2()
    rclpy.init(args=args)
    node = QerraGateNode()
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
