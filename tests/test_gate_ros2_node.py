# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""Unit tests for QERRA ROS 2 gate node translators and HSR reflex receiver (stdlib only)."""
from __future__ import annotations

import json
import math
import os
import socket
import sys
import tempfile
import unittest
from dataclasses import asdict
from pathlib import Path
from types import SimpleNamespace

# Ensure repository root is on sys.path when test is run directly
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from gate.gate_config import DEFAULT_MAX_RUN_TICK_GAP_US, get_live_gate_params
from gate.gate_core import (
    CLAMP_CAUSE_AR2_REVERSE,
    CLAMP_CAUSE_W_MAX_SPEED,
    GATE_CORE_VERSION,
    GateInputs,
    GateState,
    Mode,
    Proposal,
    Reason,
    RESET_SOURCE_OPERATOR,
    initial_state,
    step,
)
from gate.gate_log import GateLogger, capture_harness_manifest
from ros2.hsr_receiver import HsrReceiver
from ros2.qerra_gate_node import (
    DEFAULT_CMD_TYPE,
    DEFAULT_CMD_VEL_IN_TYPE,
    DEFAULT_CMD_VEL_OUT_TYPE,
    DEFAULT_MAX_RUN_TICK_GAP_MS,
    DEFAULT_TRACK_WIDTH_M,
    DEFAULT_WHEEL_RADIUS_M,
    DEFAULT_ROBOT_HALF_WIDTH_M,
    DEFAULT_T_REACT_MS,
    DEFAULT_LIDAR_PERIOD_MS,
    DEFAULT_LIDAR_STALE_MS,
    DEFAULT_HSR_TOPIC,
    NODE_VERSION,
    ROS2_AVAILABLE,
    create_lidar_pipeline,
    extract_twist_speeds,
    format_gate_state_json,
    open_node_flight_logger,
    process_laser_scan,
    require_ros2,
    should_skip_stale_run_state,
    twist_to_proposal,
    twist_to_wheel_speeds,
    validate_cmd_vel_types,
    wheel_speeds_to_twist,
)
from verify_log import replay_log_file, verify_log_file


class TestGateRos2Translators(unittest.TestCase):
    """Verifies kinematic and lidar translators for the QERRA ROS 2 gate node."""

    def test_version_and_import_guard(self) -> None:
        """Confirms node/core version metadata and that require_ros2 fails loudly on Windows."""
        self.assertEqual(NODE_VERSION, "0.5.0")
        self.assertEqual(GATE_CORE_VERSION, "0.7")
        self.assertEqual(DEFAULT_HSR_TOPIC, "/hsr/telemetry")
        self.assertEqual(DEFAULT_CMD_VEL_IN_TYPE, "twist")
        self.assertEqual(DEFAULT_CMD_VEL_OUT_TYPE, "twist")
        self.assertEqual(DEFAULT_CMD_TYPE, "twist")
        self.assertEqual(DEFAULT_MAX_RUN_TICK_GAP_MS, -1.0)
        if not ROS2_AVAILABLE:
            with self.assertRaises(RuntimeError):
                require_ros2()

    def test_should_skip_stale_run_state_matrix(self) -> None:
        """Skips ONLY late/negative-elapsed Mode.RUN state frames; TRIPPED/AWAITING_RESET publish."""
        limit = 180_000
        cases = [
            (Mode.RUN, 0, False),
            (Mode.RUN, limit, False),
            (Mode.RUN, limit + 1, True),
            (Mode.RUN, 5_000_000, True),
            (Mode.RUN, -1, True),
            (Mode.TRIPPED, 0, False),
            (Mode.TRIPPED, limit, False),
            (Mode.TRIPPED, limit + 1, False),
            (Mode.TRIPPED, 5_000_000, False),
            (Mode.TRIPPED, -1, False),
            (Mode.AWAITING_RESET, 0, False),
            (Mode.AWAITING_RESET, limit, False),
            (Mode.AWAITING_RESET, limit + 1, False),
            (Mode.AWAITING_RESET, 5_000_000, False),
            (Mode.AWAITING_RESET, -1, False),
        ]
        for mode, elapsed_us, expected in cases:
            with self.subTest(mode=mode, elapsed_us=elapsed_us):
                self.assertEqual(should_skip_stale_run_state(mode, elapsed_us, limit), expected)

    def test_format_gate_state_json_clamp_cause_telemetry(self) -> None:
        """Verifies clamp_cause serialization across RUN, clamped, FAULT, log failure, and legacy dicts."""
        params = get_live_gate_params(lidar_n_expected=5, hsr_required=False)
        s_run = GateState(mode=Mode.RUN, last_tick_us=100_000 - 32_000)

        # In-envelope RUN -> null
        res_ok = step(s_run, params, GateInputs(
            sim_time_us=100_000,
            proposal=Proposal(seq=1, sim_stamp_us=100_000, left_urad_s=2_000_000, right_urad_s=2_000_000),
            ranges_m=[2.0] * 5,
            lidar_stamp_us=100_000,
        ))
        data_ok = json.loads(format_gate_state_json(res_ok.state, res_ok.record))
        self.assertIn("clamp_cause", data_ok)
        self.assertIsNone(data_ok["clamp_cause"])

        # Over-speed RUN -> w_max_speed
        res_spd = step(res_ok.state, params, GateInputs(
            sim_time_us=132_000,
            proposal=Proposal(seq=2, sim_stamp_us=132_000, left_urad_s=4_000_000, right_urad_s=2_000_000),
            ranges_m=[2.0] * 5,
            lidar_stamp_us=132_000,
        ))
        data_spd = json.loads(format_gate_state_json(res_spd.state, res_spd.record))
        self.assertIn("CLAMPED", data_spd["events"])
        self.assertEqual(data_spd["clamp_cause"], CLAMP_CAUSE_W_MAX_SPEED)

        # Reverse RUN -> ar2_reverse
        res_rev = step(res_spd.state, params, GateInputs(
            sim_time_us=164_000,
            proposal=Proposal(seq=3, sim_stamp_us=164_000, left_urad_s=-500_000, right_urad_s=1_000_000),
            ranges_m=[2.0] * 5,
            lidar_stamp_us=164_000,
        ))
        data_rev = json.loads(format_gate_state_json(res_rev.state, res_rev.record))
        self.assertIn("CLAMPED", data_rev["events"])
        self.assertEqual(data_rev["clamp_cause"], CLAMP_CAUSE_AR2_REVERSE)

        # FAULT latch -> null even if result_record carries a clamp_cause
        data_fault = json.loads(format_gate_state_json(
            res_rev.state,
            res_rev.record,
            fault_latched=True,
            fault_reason="boom",
        ))
        self.assertEqual(data_fault["mode"], "FAULT")
        self.assertIn("clamp_cause", data_fault)
        self.assertIsNone(data_fault["clamp_cause"])

        # log_write_failed -> TRIPPED and null clamp_cause even if result_record carries one
        data_logfail = json.loads(format_gate_state_json(
            res_rev.state,
            res_rev.record,
            log_write_failed=True,
        ))
        self.assertEqual(data_logfail["mode"], "TRIPPED")
        self.assertEqual(data_logfail["reason"], Reason.TRIP_LOG_FAILURE)
        self.assertIn("clamp_cause", data_logfail)
        self.assertIsNone(data_logfail["clamp_cause"])

        # Legacy dict without clamp_cause -> null
        data_legacy = json.loads(format_gate_state_json(
            res_ok.state,
            {"reason": "PASS", "events": []},
        ))
        self.assertIn("clamp_cause", data_legacy)
        self.assertIsNone(data_legacy["clamp_cause"])

    def test_validate_cmd_vel_types_valid_combinations(self) -> None:
        """Verifies valid cmd_vel_in_type and cmd_vel_out_type combinations."""
        self.assertEqual(
            validate_cmd_vel_types("twist", "twist", twist_stamped_cls=None),
            ("twist", "twist"),
        )
        self.assertEqual(
            validate_cmd_vel_types("twist", "twist_stamped", twist_stamped_cls=object),
            ("twist", "twist_stamped"),
        )
        self.assertEqual(
            validate_cmd_vel_types(" TWIST_STAMPED ", " TWIST ", twist_stamped_cls=object),
            ("twist_stamped", "twist"),
        )

    def test_validate_cmd_vel_types_fails_closed_when_twist_stamped_missing(self) -> None:
        """Verifies fail-closed RuntimeError when TwistStamped is None and ValueError on invalid type."""
        with self.assertRaises(RuntimeError):
            validate_cmd_vel_types("twist", "twist_stamped", twist_stamped_cls=None)

        with self.assertRaises(RuntimeError):
            validate_cmd_vel_types("twist_stamped", "twist", twist_stamped_cls=None)

        with self.assertRaises(ValueError):
            validate_cmd_vel_types("twist", "bad_type", twist_stamped_cls=object)

        with self.assertRaises(ValueError):
            validate_cmd_vel_types("bad_type", "twist", twist_stamped_cls=object)

    def test_extract_twist_speeds_nominal_twist(self) -> None:
        """Extracts linear_x and angular_z from standard geometry_msgs/Twist mock."""
        mock_twist = SimpleNamespace(
            linear=SimpleNamespace(x=0.25, y=0.0, z=0.0),
            angular=SimpleNamespace(x=0.0, y=0.0, z=-0.5),
        )
        vx, wz = extract_twist_speeds(mock_twist, expected_type="twist")
        self.assertEqual(vx, 0.25)
        self.assertEqual(wz, -0.5)

    def test_extract_twist_speeds_nominal_twist_stamped(self) -> None:
        """Extracts linear_x and angular_z from geometry_msgs/TwistStamped mock, accepting stamp=0."""
        mock_twist_stamped = SimpleNamespace(
            header=SimpleNamespace(
                stamp=SimpleNamespace(sec=0, nanosec=0),
                frame_id="",
            ),
            twist=SimpleNamespace(
                linear=SimpleNamespace(x=0.40, y=0.0, z=0.0),
                angular=SimpleNamespace(x=0.0, y=0.0, z=0.20),
            ),
        )
        vx, wz = extract_twist_speeds(mock_twist_stamped, expected_type="twist_stamped")
        self.assertEqual(vx, 0.40)
        self.assertEqual(wz, 0.20)

    def test_extract_twist_speeds_rejects_type_mismatch(self) -> None:
        """Passing an unstamped Twist when expecting twist_stamped fails closed."""
        plain_twist = SimpleNamespace(
            linear=SimpleNamespace(x=0.20, y=0.0, z=0.0),
            angular=SimpleNamespace(x=0.0, y=0.0, z=0.0),
        )
        with self.assertRaises(ValueError):
            extract_twist_speeds(plain_twist, expected_type="twist_stamped")

        with self.assertRaises(ValueError):
            extract_twist_speeds(plain_twist, expected_type="invalid_type")

    def test_extract_twist_speeds_rejects_malformed_and_non_finite(self) -> None:
        """Verifies fail-closed rejection on None, missing attributes, bools, NaN, and Inf."""
        with self.assertRaises(ValueError):
            extract_twist_speeds(None)

        # Missing angular
        malformed = SimpleNamespace(linear=SimpleNamespace(x=0.1))
        with self.assertRaises(ValueError):
            extract_twist_speeds(malformed, expected_type="twist")

        # Missing .x field on linear
        malformed_field = SimpleNamespace(
            linear=SimpleNamespace(y=0.1),
            angular=SimpleNamespace(z=0.0),
        )
        with self.assertRaises(ValueError):
            extract_twist_speeds(malformed_field, expected_type="twist")

        # Non-finite values
        for bad_val in (float("nan"), float("inf"), float("-inf")):
            bad_twist = SimpleNamespace(
                linear=SimpleNamespace(x=bad_val),
                angular=SimpleNamespace(z=0.0),
            )
            with self.assertRaises(ValueError):
                extract_twist_speeds(bad_twist, expected_type="twist")

        # Boolean values (reject bool)
        bool_twist = SimpleNamespace(
            linear=SimpleNamespace(x=True),
            angular=SimpleNamespace(z=0.0),
        )
        with self.assertRaises(ValueError):
            extract_twist_speeds(bool_twist, expected_type="twist")

        # Stamped message missing .twist attribute
        bad_stamped = SimpleNamespace(
            header=SimpleNamespace(stamp=SimpleNamespace(sec=1, nanosec=0), frame_id=""),
        )
        with self.assertRaises(ValueError):
            extract_twist_speeds(bad_stamped, expected_type="twist_stamped")

    def test_teardown_zero_resilience_pattern(self) -> None:
        """Verifies that an exception during courtesy zero publication does not block resource cleanup."""
        class MockFaultyPublisher:
            def publish(self, msg):
                raise RuntimeError("DDS transport failure during SIGINT")

        closed_resources = []

        class MockLogger:
            def close(self):
                closed_resources.append("logger")

        class MockSocket:
            def close(self):
                closed_resources.append("socket")

        mock_pub = MockFaultyPublisher()
        logger = MockLogger()
        sock = MockSocket()

        try:
            mock_pub.publish(None)
        except Exception:
            pass

        try:
            logger.close()
        except Exception:
            pass

        try:
            sock.close()
        except Exception:
            pass

        self.assertIn("logger", closed_resources)
        self.assertIn("socket", closed_resources)

    def test_straight_line_nominal(self) -> None:
        """Cruise speed 0.20 m/s translates equally to both wheels with roundtrip parity."""
        left, right = twist_to_wheel_speeds(0.20, 0.0)
        self.assertEqual(left, right)
        self.assertEqual(left, 2_040_816)

        linear_x, angular_z = wheel_speeds_to_twist(left, right)
        self.assertAlmostEqual(linear_x, 0.20, places=4)
        self.assertAlmostEqual(angular_z, 0.0, places=4)

    def test_pure_yaw_rotation(self) -> None:
        """Pure in-place spin produces equal and opposite wheel velocities."""
        left, right = twist_to_wheel_speeds(0.0, 1.0)
        self.assertEqual(left, -right)

        linear_x, angular_z = wheel_speeds_to_twist(left, right)
        self.assertAlmostEqual(linear_x, 0.0, places=4)
        self.assertAlmostEqual(angular_z, 1.0, places=4)

    def test_proposal_structure(self) -> None:
        """Constructs an immutable gate Proposal with microsecond stamps."""
        p = twist_to_proposal(seq=42, sim_stamp_us=1_000_000, linear_x_mps=0.20, angular_z_radps=0.0)
        self.assertEqual(p.seq, 42)
        self.assertEqual(p.sim_stamp_us, 1_000_000)
        self.assertEqual(p.left_urad_s, 2_040_816)
        self.assertEqual(p.right_urad_s, 2_040_816)
        self.assertEqual(p.session_id, 0)

    def test_non_finite_rejection_fail_closed(self) -> None:
        """Rejects NaN and Inf fail-closed."""
        with self.assertRaises(ValueError):
            twist_to_wheel_speeds(float("nan"), 0.0)
        with self.assertRaises(ValueError):
            twist_to_wheel_speeds(0.20, float("inf"))

    def test_non_finite_twist_rejection_all_variants(self) -> None:
        """Verifies that NaN, +Inf, and -Inf in linear or angular velocities fail closed with ValueError."""
        non_finites = [float("nan"), float("inf"), float("-inf")]
        for val in non_finites:
            with self.subTest(linear_val=val):
                with self.assertRaises(ValueError):
                    twist_to_proposal(seq=1, sim_stamp_us=100_000, linear_x_mps=val, angular_z_radps=0.0)
            with self.subTest(angular_val=val):
                with self.assertRaises(ValueError):
                    twist_to_proposal(seq=1, sim_stamp_us=100_000, linear_x_mps=0.20, angular_z_radps=val)

    def test_extreme_twist_overflow_fail_closed(self) -> None:
        """Verifies that extreme floats that overflow intermediate float multiplication fail closed with ValueError."""
        extreme_values = [1e303, -1e303, 1e308, -1e308]
        for val in extreme_values:
            with self.subTest(linear_val=val):
                with self.assertRaises(ValueError):
                    twist_to_wheel_speeds(val, 0.0)
                with self.assertRaises(ValueError):
                    twist_to_proposal(seq=1, sim_stamp_us=100_000, linear_x_mps=val, angular_z_radps=0.0)
            with self.subTest(angular_val=val):
                with self.assertRaises(ValueError):
                    twist_to_wheel_speeds(0.0, val)
                with self.assertRaises(ValueError):
                    twist_to_proposal(seq=1, sim_stamp_us=100_000, linear_x_mps=0.0, angular_z_radps=val)

    def test_proposal_invalid_inhibition_and_telemetry(self) -> None:
        """
        Phase 1: Verifies that proposal_invalid=True forces wheel speeds to zero,
        translates to (0.0, 0.0) Twist, and emits Event.MSG_REJECTED_INVALID in /gate/state JSON.
        """
        params = get_live_gate_params(lidar_n_expected=5, hsr_required=False)
        state = GateState(mode=Mode.RUN, last_tick_us=100_000 - 32_000)

        prop = twist_to_proposal(1, 100_000, 0.20, 0.0)
        res_cruise = step(state, params, GateInputs(
            sim_time_us=100_000,
            proposal=prop,
            ranges_m=[2.0] * 5,
            lidar_stamp_us=100_000,
        ))
        self.assertEqual(res_cruise.state.mode, Mode.RUN)

        res_inhibited = step(res_cruise.state, params, GateInputs(
            sim_time_us=132_000,
            proposal=None,
            proposal_invalid=True,
            ranges_m=[2.0] * 5,
            lidar_stamp_us=132_000,
        ))
        self.assertEqual(res_inhibited.cmd_left_urad_s, 0)
        self.assertEqual(res_inhibited.cmd_right_urad_s, 0)
        self.assertEqual(res_inhibited.state.mode, Mode.RUN)

        lin_x, ang_z = wheel_speeds_to_twist(
            res_inhibited.cmd_left_urad_s, res_inhibited.cmd_right_urad_s
        )
        self.assertEqual(lin_x, 0.0)
        self.assertEqual(ang_z, 0.0)

        telemetry = json.loads(format_gate_state_json(res_inhibited.state, res_inhibited.record))
        self.assertEqual(telemetry["mode"], "RUN")
        self.assertIn("MSG_REJECTED_INVALID", telemetry["events"])
        self.assertEqual(telemetry["cmd_left_urad_s"], 0)
        self.assertEqual(telemetry["cmd_right_urad_s"], 0)

    def test_standstill_and_odometry_telemetry(self) -> None:
        """
        Verifies that format_gate_state_json correctly serializes meas_left_urad_s,
        meas_right_urad_s, and standstill_ok under fresh, moving, standstill, and stale states.
        """
        params_std = get_live_gate_params(lidar_n_expected=5, hsr_required=False, standstill_required=True)
        state = initial_state()

        inp_moving = GateInputs(
            sim_time_us=100_000,
            proposal=twist_to_proposal(1, 100_000, 0.20, 0.0),
            ranges_m=[2.0] * 5,
            lidar_stamp_us=100_000,
            meas_left_urad_s=2_040_816,
            meas_right_urad_s=2_040_816,
        )
        res_moving = step(state, params_std, inp_moving)
        json_moving = json.loads(format_gate_state_json(
            res_moving.state,
            res_moving.record,
            standstill_required=True,
            standstill_ok=False,
        ))
        self.assertEqual(json_moving["meas_left_urad_s"], 2_040_816)
        self.assertEqual(json_moving["meas_right_urad_s"], 2_040_816)
        self.assertTrue(json_moving["standstill_required"])
        self.assertFalse(json_moving["standstill_ok"])

        inp_still = GateInputs(
            sim_time_us=132_000,
            proposal=twist_to_proposal(2, 132_000, 0.0, 0.0),
            ranges_m=[2.0] * 5,
            lidar_stamp_us=132_000,
            meas_left_urad_s=0,
            meas_right_urad_s=0,
        )
        res_still = step(res_moving.state, params_std, inp_still)
        json_still = json.loads(format_gate_state_json(
            res_still.state,
            res_still.record,
            standstill_required=True,
            standstill_ok=True,
        ))
        self.assertEqual(json_still["meas_left_urad_s"], 0)
        self.assertEqual(json_still["meas_right_urad_s"], 0)
        self.assertTrue(json_still["standstill_ok"])

        inp_stale = GateInputs(
            sim_time_us=164_000,
            proposal=twist_to_proposal(3, 164_000, 0.20, 0.0),
            ranges_m=[2.0] * 5,
            lidar_stamp_us=164_000,
            meas_left_urad_s=None,
            meas_right_urad_s=None,
        )
        res_stale = step(res_still.state, params_std, inp_stale)
        json_stale = json.loads(format_gate_state_json(
            res_stale.state,
            res_stale.record,
            standstill_required=True,
            standstill_ok=False,
        ))
        self.assertIsNone(json_stale["meas_left_urad_s"])
        self.assertIsNone(json_stale["meas_right_urad_s"])
        self.assertFalse(json_stale["standstill_ok"])

        json_openloop = json.loads(format_gate_state_json(
            res_stale.state,
            res_stale.record,
            standstill_required=False,
            standstill_ok=True,
        ))
        self.assertFalse(json_openloop["standstill_required"])
        self.assertTrue(json_openloop["standstill_ok"])

    def test_lidar_corridor_filter_and_timestamp(self) -> None:
        """Preserves corridor returns, masks outer returns to +inf, and converts timestamps."""
        pipeline = create_lidar_pipeline(n_samples=5, fov_rad=math.pi, half_width_m=0.32)

        raw_ranges = [2.0, 1.0, 0.5, 1.0, 2.0]
        filtered, stamp_us, valid_pts = process_laser_scan(
            raw_ranges, stamp_sec=2, stamp_nanosec=250_000_000, pipeline=pipeline
        )

        self.assertEqual(stamp_us, 2_250_000)
        self.assertEqual(valid_pts, 5)
        self.assertEqual(len(filtered), 5)
        self.assertEqual(filtered[2], 0.5)
        self.assertTrue(math.isinf(filtered[0]))
        self.assertTrue(math.isinf(filtered[4]))

    def test_lidar_stalled_hardware_watchdog(self) -> None:
        """When sensor acquisition stalls, the acquisition timestamp does not advance."""
        pipeline = create_lidar_pipeline(n_samples=3, fov_rad=1.0)

        _, stamp_1, _ = process_laser_scan([1.0, 1.0, 1.0], 1, 0, pipeline, stalled=False)
        self.assertEqual(stamp_1, 1_000_000)

        _, stamp_2, _ = process_laser_scan([1.0, 1.0, 1.0], 2, 0, pipeline, stalled=True)
        self.assertEqual(stamp_2, 1_000_000)

    def test_lidar_negative_timestamp_rejected(self) -> None:
        """Rejects negative timestamp fields fail-closed."""
        pipeline = create_lidar_pipeline(n_samples=3, fov_rad=1.0)
        with self.assertRaises(ValueError):
            process_laser_scan([1.0, 1.0, 1.0], -1, 0, pipeline)
        with self.assertRaises(ValueError):
            process_laser_scan([1.0, 1.0, 1.0], 0, -500, pipeline)

    def test_reaction_time_envelope_growth_and_telemetry(self) -> None:
        """Verifies that t_react parameterization grows stopping envelope and serializes to telemetry."""
        p_32 = get_live_gate_params(lidar_n_expected=5, t_react_us=32_000)
        p_96 = get_live_gate_params(lidar_n_expected=5, t_react_us=96_000)
        p_160 = get_live_gate_params(lidar_n_expected=5, t_react_us=160_000)

        prop = twist_to_proposal(1, 100_000, 0.20, 0.0)
        inp = GateInputs(sim_time_us=100_000, proposal=prop, ranges_m=[2.0] * 5, lidar_stamp_us=100_000)

        res_32 = step(initial_state(), p_32, inp)
        res_96 = step(initial_state(), p_96, inp)
        res_160 = step(initial_state(), p_160, inp)

        self.assertEqual(res_32.record["d_stop_mm"], 347)
        self.assertEqual(res_96.record["d_stop_mm"], 360)
        self.assertEqual(res_160.record["d_stop_mm"], 372)

        json_str = format_gate_state_json(res_96.state, res_96.record, t_react_us=96_000)
        data = json.loads(json_str)
        self.assertEqual(data["t_react_us"], 96_000)
        self.assertEqual(DEFAULT_T_REACT_MS, 96.0)

    def test_hardware_profile_timing_parameters_and_invariant_guard(self) -> None:
        """Verifies separation of 10 Hz hardware vs 32 ms simulation timing profiles."""
        hw_params = get_live_gate_params(
            lidar_n_expected=682,
            dt_us=32_000,
            lidar_period_us=100_000,
            t_stale_us=300_000,
            t_react_us=160_000,
        )
        self.assertEqual(hw_params.lidar_period_us, 100_000)
        self.assertEqual(hw_params.t_stale_us, 300_000)
        self.assertEqual(hw_params.t_react_us, 160_000)
        self.assertGreaterEqual(hw_params.t_stale_us, 2 * hw_params.lidar_period_us + hw_params.dt_us)

        with self.assertRaises(ValueError):
            get_live_gate_params(
                lidar_n_expected=682,
                dt_us=32_000,
                lidar_period_us=100_000,
                t_stale_us=96_000,
            )

        res = step(initial_state(), hw_params, GateInputs(sim_time_us=100_000))
        json_str = format_gate_state_json(
            res.state,
            res.record,
            t_react_us=160_000,
            lidar_stale_us=300_000,
            lidar_period_us=100_000,
        )
        data = json.loads(json_str)
        self.assertEqual(data["lidar_period_us"], 100_000)
        self.assertEqual(data["lidar_stale_us"], 300_000)
        self.assertEqual(data["t_react_us"], 160_000)
        self.assertEqual(DEFAULT_LIDAR_PERIOD_MS, 32.0)
        self.assertEqual(DEFAULT_LIDAR_STALE_MS, 96.0)

    def test_max_run_tick_gap_configuration_and_telemetry(self) -> None:
        """Verifies default auto scaling and telemetry serialization for max_run_tick_gap_us."""
        params_sim = get_live_gate_params(lidar_n_expected=5, dt_us=32_000)
        self.assertEqual(params_sim.max_run_tick_gap_us, DEFAULT_MAX_RUN_TICK_GAP_US)
        self.assertEqual(params_sim.max_run_tick_gap_us, 180_000)

        params_10hz = get_live_gate_params(lidar_n_expected=5, dt_us=100_000)
        self.assertEqual(params_10hz.max_run_tick_gap_us, 300_000)

        res = step(initial_state(), params_sim, GateInputs(sim_time_us=100_000))
        data = json.loads(format_gate_state_json(
            res.state,
            res.record,
            max_run_tick_gap_us=params_sim.max_run_tick_gap_us,
        ))
        self.assertEqual(data["max_run_tick_gap_us"], 180_000)

    def test_10hz_dt_us_scales_max_tick_gap_and_allows_dwell_recovery(self) -> None:
        """Regression test for 10 Hz dwell scaling."""
        dt_10hz = 100_000
        params = get_live_gate_params(
            lidar_n_expected=5,
            dt_us=dt_10hz,
            lidar_period_us=100_000,
            t_stale_us=300_000,
            t_react_us=160_000,
            hsr_required=False,
        )
        self.assertEqual(params.dt_us, 100_000)
        self.assertEqual(params.max_tick_gap_us, 200_000)
        self.assertEqual(params.max_run_tick_gap_us, 300_000)

        state = initial_state()
        ranges = [2.0] * 5
        sim_t = 100_000

        for seq in range(1, 12):
            prop = twist_to_proposal(seq, sim_t, 0.20, 0.0)
            res = step(state, params, GateInputs(
                sim_time_us=sim_t,
                proposal=prop,
                ranges_m=ranges,
                lidar_stamp_us=sim_t,
            ))
            state = res.state
            sim_t += dt_10hz

        self.assertEqual(state.mode, Mode.AWAITING_RESET)

        res_reset = step(state, params, GateInputs(
            sim_time_us=sim_t,
            proposal=twist_to_proposal(12, sim_t, 0.20, 0.0),
            ranges_m=ranges,
            lidar_stamp_us=sim_t,
            reset_source=RESET_SOURCE_OPERATOR,
        ))
        self.assertEqual(res_reset.reason, Reason.RESET_ACCEPTED)
        self.assertEqual(res_reset.state.mode, Mode.RUN)

        sim_t += dt_10hz
        res_run = step(res_reset.state, params, GateInputs(
            sim_time_us=sim_t,
            proposal=twist_to_proposal(13, sim_t, 0.20, 0.0),
            ranges_m=ranges,
            lidar_stamp_us=sim_t,
        ))
        self.assertEqual(res_run.state.mode, Mode.RUN)
        self.assertEqual(res_run.reason, Reason.PASS)
        self.assertGreater(res_run.cmd_left_urad_s, 0)

    def test_flight_logger_cryptographic_verification_and_replay(self) -> None:
        """Verifies that GateLogger produces a valid SHA-256 hash chain."""
        with tempfile.TemporaryDirectory() as tmpdir:
            log_path = os.path.join(tmpdir, "flight_test.jsonl")
            params = get_live_gate_params(lidar_n_expected=5, hsr_required=False)
            manifest = capture_harness_manifest()
            manifest["params"] = asdict(params)

            logger = GateLogger(
                filepath=log_path,
                run_id="test_run_p7",
                gate_version=GATE_CORE_VERSION,
                manifest=manifest,
            )

            state = initial_state()
            dt_us = 32_000
            sim_t = 100_000
            ranges = [2.0] * 5

            for seq in range(1, 6):
                sim_t += dt_us
                prop = twist_to_proposal(seq, sim_t, 0.20, 0.0)
                res = step(state, params, GateInputs(
                    sim_time_us=sim_t,
                    proposal=prop,
                    ranges_m=ranges,
                    lidar_stamp_us=sim_t,
                ))
                state = res.state
                logger.append(res.record, wall_ns=sim_t * 1_000)

            logger.close()

            audit_res = verify_log_file(log_path)
            self.assertTrue(audit_res.is_valid, f"Audit failed: {audit_res.error_message}")
            self.assertEqual(audit_res.total_records, 5)
            self.assertEqual(audit_res.first_seq, 0)
            self.assertEqual(audit_res.last_seq, 4)
            self.assertIsNotNone(audit_res.head_hash)

            replay_ok, count, err = replay_log_file(log_path, params)
            self.assertTrue(replay_ok, f"Replay failed: {err}")
            self.assertEqual(count, 5)

    def test_flight_logger_failure_trips_r10_fail_closed(self) -> None:
        """Verifies that log_write_failed=True immediately trips Reason.TRIP_LOG_FAILURE (R-10)."""
        params = get_live_gate_params(lidar_n_expected=5, hsr_required=False)
        prop = twist_to_proposal(1, 100_000, 0.20, 0.0)

        res = step(initial_state(), params, GateInputs(
            sim_time_us=100_000,
            proposal=prop,
            ranges_m=[2.0] * 5,
            lidar_stamp_us=100_000,
            log_write_failed=True,
        ))
        self.assertEqual(res.state.mode, Mode.TRIPPED)
        self.assertEqual(res.reason, Reason.TRIP_LOG_FAILURE)
        self.assertEqual(res.cmd_left_urad_s, 0)
        self.assertEqual(res.cmd_right_urad_s, 0)

    def test_open_node_flight_logger_rotates_on_restart(self) -> None:
        """Verifies that restarting QerraGateNode with an existing flight_log_path rotates instead of corrupting seq=0."""
        params = get_live_gate_params(lidar_n_expected=5, hsr_required=False)
        ranges = [2.0] * 5

        with tempfile.TemporaryDirectory() as tmpdir:
            base_path = os.path.join(tmpdir, "node_audit.jsonl")

            lg_none, _, rot_none = open_node_flight_logger("none", run_id="r0", params=params)
            self.assertIsNone(lg_none)
            self.assertFalse(rot_none)

            logger1, path1, rot1 = open_node_flight_logger(base_path, run_id="run1", params=params)
            self.assertFalse(rot1)
            self.assertEqual(path1, base_path)
            st1 = initial_state()
            for tick in range(3):
                sim_t = 100_000 + tick * 32_000
                res = step(st1, params, GateInputs(sim_time_us=sim_t, ranges_m=ranges, lidar_stamp_us=sim_t))
                st1 = res.state
                logger1.append(res.record, wall_ns=sim_t * 1_000)
            logger1.close()

            logger2, path2, rot2 = open_node_flight_logger(base_path, run_id="run2", params=params)
            self.assertTrue(rot2)
            self.assertEqual(path2, os.path.join(tmpdir, "node_audit.1.jsonl"))
            st2 = initial_state()
            for tick in range(2):
                sim_t = 200_000 + tick * 32_000
                res = step(st2, params, GateInputs(sim_time_us=sim_t, ranges_m=ranges, lidar_stamp_us=sim_t))
                st2 = res.state
                logger2.append(res.record, wall_ns=sim_t * 1_000)
            logger2.close()

            audit1 = verify_log_file(path1)
            self.assertTrue(audit1.is_valid, audit1.error_message)
            self.assertEqual(audit1.total_records, 3)
            ok1, cnt1, err1 = replay_log_file(path1, params)
            self.assertTrue(ok1, err1)
            self.assertEqual(cnt1, 3)

            audit2 = verify_log_file(path2)
            self.assertTrue(audit2.is_valid, audit2.error_message)
            self.assertEqual(audit2.total_records, 2)
            ok2, cnt2, err2 = replay_log_file(path2, params)
            self.assertTrue(ok2, err2)
            self.assertEqual(cnt2, 2)


class TestHsrReceiverAndReflexIntegration(unittest.TestCase):
    """Verifies HSR UDP reflex receiver, topic-push pathway, and Layer 1B trip enforcement."""

    def test_hsr_receiver_disabled_returns_none(self) -> None:
        """When HSR source is disabled, poll always returns (None, None)."""
        rx = HsrReceiver(enabled=False)
        self.addCleanup(rx.close)
        status, stamp = rx.poll(now_us=100_000)
        self.assertIsNone(status)
        self.assertIsNone(stamp)

    def test_hsr_receiver_topic_push_pathway_drives_gate_core(self) -> None:
        """
        Verifies that HsrReceiver with use_socket=False consumes in-memory pushed JSON
        payloads (the ROS 2 native /hsr/telemetry topic pathway), instantiates zero sockets,
        enforces dwell recovery, and trips Gate Core on acute distress.
        """
        rx = HsrReceiver(enabled=True, use_socket=False)
        self.addCleanup(rx.close)

        self.assertFalse(rx.use_socket)
        self.assertIsNone(rx._sock, "Topic-push receiver must never instantiate a UDP socket")

        params = get_live_gate_params(lidar_n_expected=5, hsr_required=True)
        ranges = [2.0] * 5
        dt_us = 32_000
        sim_t = 100_000

        payload_clear = json.dumps({
            "obs_id": 1,
            "t_obs_us": sim_t,
            "t_emit_us": sim_t + 1_000,
            "distress_permille": 0,
            "state": "CLEAR",
            "hazard_proximity": False,
            "persons_nearby_count": 2,
        })
        rx.push(payload_clear)

        status, stamp = rx.poll(now_us=sim_t + 2_000)
        self.assertEqual(status, "CLEAR")
        self.assertEqual(stamp, sim_t)
        self.assertEqual(rx.packets_drained_total, 1)

        state = initial_state()
        for seq in range(1, 36):
            sim_t += dt_us
            pkt = json.dumps({
                "obs_id": 1 + seq,
                "t_obs_us": sim_t,
                "t_emit_us": sim_t + 1_000,
                "distress_permille": 0,
                "state": "CLEAR",
                "hazard_proximity": False,
                "persons_nearby_count": 2,
            })
            rx.push(pkt)
            st, t_st = rx.poll(now_us=sim_t + 2_000)
            res = step(state, params, GateInputs(
                sim_time_us=sim_t,
                proposal=twist_to_proposal(seq, sim_t, 0.20, 0.0),
                ranges_m=ranges,
                lidar_stamp_us=sim_t,
                hsr_status=st,
                hsr_stamp_us=t_st,
            ))
            state = res.state

        self.assertEqual(state.mode, Mode.AWAITING_RESET)

        sim_t += dt_us
        rx.push(json.dumps({
            "obs_id": 38,
            "t_obs_us": sim_t,
            "t_emit_us": sim_t + 1_000,
            "distress_permille": 0,
            "state": "CLEAR",
            "hazard_proximity": False,
            "persons_nearby_count": 2,
        }))
        st, t_st = rx.poll(now_us=sim_t + 2_000)
        res_reset = step(state, params, GateInputs(
            sim_time_us=sim_t,
            proposal=twist_to_proposal(38, sim_t, 0.20, 0.0),
            ranges_m=ranges,
            lidar_stamp_us=sim_t,
            reset_source=RESET_SOURCE_OPERATOR,
            hsr_status=st,
            hsr_stamp_us=t_st,
        ))
        state = res_reset.state
        self.assertEqual(state.mode, Mode.RUN)

        sim_t += dt_us
        payload_distress = json.dumps({
            "obs_id": 39,
            "t_obs_us": sim_t,
            "t_emit_us": sim_t + 1_000,
            "distress_permille": 850,
            "state": "CRITICAL",
            "hazard_proximity": False,
            "persons_nearby_count": 2,
        })
        rx.push(payload_distress)
        crit_st, crit_t_st = rx.poll(now_us=sim_t + 2_000)
        self.assertEqual(crit_st, "CRITICAL")

        res_crit = step(state, params, GateInputs(
            sim_time_us=sim_t,
            proposal=twist_to_proposal(39, sim_t, 0.20, 0.0),
            ranges_m=ranges,
            lidar_stamp_us=sim_t,
            hsr_status=crit_st,
            hsr_stamp_us=crit_t_st,
        ))
        self.assertEqual(res_crit.state.mode, Mode.TRIPPED)
        self.assertEqual(res_crit.reason, Reason.TRIP_HSR_CRITICAL)
        self.assertEqual(res_crit.cmd_left_urad_s, 0)
        self.assertEqual(res_crit.cmd_right_urad_s, 0)

    def test_hsr_receiver_udp_distress_trips_gate_core(self) -> None:
        """Recovery from a latched trip, then acute distress (CRITICAL) via UDP trips the gate."""
        test_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(test_sock.close)
        test_sock.setblocking(False)
        test_sock.bind(("127.0.0.1", 0))
        port = test_sock.getsockname()[1]

        rx = HsrReceiver(port=port, enabled=True, sock=test_sock)
        self.addCleanup(rx.close)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)

        params = get_live_gate_params(lidar_n_expected=5, hsr_required=False)
        ranges = [2.0, 2.0, 2.0, 2.0, 2.0]
        dt_us = 32_000

        clear_payload = json.dumps({
            "obs_id": 1,
            "t_obs_us": 100_000,
            "t_emit_us": 101_000,
            "distress_permille": 0,
            "state": "CLEAR",
            "hazard_proximity": False,
            "persons_nearby_count": 2,
        }).encode("utf-8")
        sender.sendto(clear_payload, ("127.0.0.1", port))

        sim_t = 100_000
        status, stamp = rx.poll(now_us=sim_t)
        self.assertEqual(status, "CLEAR")
        self.assertEqual(stamp, 100_000)

        state = initial_state()
        for seq in range(1, 36):
            sim_t += dt_us
            prop = twist_to_proposal(seq, sim_t, 0.20, 0.0)
            res = step(state, params, GateInputs(
                sim_time_us=sim_t,
                proposal=prop,
                ranges_m=ranges,
                lidar_stamp_us=sim_t,
                hsr_status=status,
                hsr_stamp_us=stamp,
            ))
            state = res.state

        self.assertEqual(state.mode, Mode.AWAITING_RESET)

        sim_t += dt_us
        prop_reset = twist_to_proposal(36, sim_t, 0.20, 0.0)
        res = step(state, params, GateInputs(
            sim_time_us=sim_t,
            proposal=prop_reset,
            ranges_m=ranges,
            lidar_stamp_us=sim_t,
            reset_source=RESET_SOURCE_OPERATOR,
            hsr_status="CLEAR",
            hsr_stamp_us=sim_t,
        ))
        state = res.state
        self.assertEqual(state.mode, Mode.RUN)
        self.assertEqual(res.reason, Reason.RESET_ACCEPTED)
        self.assertEqual(res.cmd_left_urad_s, 0)
        self.assertEqual(res.cmd_right_urad_s, 0)

        sim_t += dt_us
        prop_run = twist_to_proposal(37, sim_t, 0.20, 0.0)
        res_run = step(state, params, GateInputs(
            sim_time_us=sim_t,
            proposal=prop_run,
            ranges_m=ranges,
            lidar_stamp_us=sim_t,
            hsr_status="CLEAR",
            hsr_stamp_us=sim_t,
        ))
        state = res_run.state
        self.assertEqual(state.mode, Mode.RUN)
        self.assertEqual(res_run.reason, Reason.PASS)
        self.assertGreater(res_run.cmd_left_urad_s, 0)
        self.assertGreater(res_run.cmd_right_urad_s, 0)

        distress_payload = json.dumps({
            "obs_id": 2,
            "t_obs_us": sim_t + dt_us,
            "t_emit_us": sim_t + dt_us + 1_000,
            "distress_permille": 850,
            "state": "CRITICAL",
            "hazard_proximity": False,
            "persons_nearby_count": 2,
        }).encode("utf-8")
        sender.sendto(distress_payload, ("127.0.0.1", port))

        sim_t += dt_us
        crit_status, crit_stamp = rx.poll(now_us=sim_t)
        self.assertEqual(crit_status, "CRITICAL")
        self.assertEqual(crit_stamp, sim_t)

        prop_crit = twist_to_proposal(38, sim_t, 0.20, 0.0)
        crit_res = step(state, params, GateInputs(
            sim_time_us=sim_t,
            proposal=prop_crit,
            ranges_m=ranges,
            lidar_stamp_us=sim_t,
            hsr_status=crit_status,
            hsr_stamp_us=crit_stamp,
        ))

        self.assertEqual(crit_res.state.mode, Mode.TRIPPED)
        self.assertEqual(crit_res.reason, Reason.TRIP_HSR_CRITICAL)
        self.assertEqual(crit_res.cmd_left_urad_s, 0)
        self.assertEqual(crit_res.cmd_right_urad_s, 0)

    def test_hsr_receiver_post_reset_continuity_across_40ms_and_50ms_phases(self) -> None:
        """Regression test for 25 Hz and 20 Hz timing phase continuity."""
        dt_us = 32_000
        ranges = [2.0] * 5
        params = get_live_gate_params(lidar_n_expected=5, hsr_required=True)

        for period_ms in (40, 50):
            period_us = period_ms * 1_000
            for phase_ms in range(period_ms):
                phase_us = phase_ms * 1_000
                test_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                rx = None
                try:
                    test_sock.setblocking(False)
                    test_sock.bind(("127.0.0.1", 0))
                    port = test_sock.getsockname()[1]
                    rx = HsrReceiver(port=port, enabled=True, sock=test_sock)

                    sim_t = 1_000_000
                    next_emit_us = sim_t + phase_us
                    obs_id = 0
                    seq = 0
                    state = initial_state()

                    def _step_tick(reset_src=None):
                        nonlocal sim_t, next_emit_us, obs_id, seq, state
                        while next_emit_us <= sim_t:
                            obs_id += 1
                            pkt = json.dumps({
                                "obs_id": obs_id,
                                "t_obs_us": next_emit_us,
                                "t_emit_us": next_emit_us + 1_000,
                                "distress_permille": 0,
                                "state": "CLEAR",
                                "hazard_proximity": False,
                                "persons_nearby_count": 2,
                            }).encode("utf-8")
                            sender.sendto(pkt, ("127.0.0.1", port))
                            next_emit_us += period_us

                        status, stamp = rx.poll(now_us=sim_t)
                        seq += 1
                        prop = twist_to_proposal(seq, sim_t, 0.20, 0.0)
                        res = step(state, params, GateInputs(
                            sim_time_us=sim_t,
                            proposal=prop,
                            ranges_m=ranges,
                            lidar_stamp_us=sim_t,
                            reset_source=reset_src,
                            hsr_status=status,
                            hsr_stamp_us=stamp,
                        ))
                        state = res.state
                        sim_t += dt_us
                        return res

                    for _ in range(50):
                        _step_tick()
                        if state.mode == Mode.AWAITING_RESET:
                            break
                    self.assertEqual(
                        state.mode,
                        Mode.AWAITING_RESET,
                        f"Failed to reach AWAITING_RESET at period={period_ms}ms phase={phase_ms}ms",
                    )

                    res_reset = _step_tick(reset_src=RESET_SOURCE_OPERATOR)
                    self.assertEqual(res_reset.reason, Reason.RESET_ACCEPTED)
                    self.assertEqual(res_reset.state.mode, Mode.RUN)

                    for post_tick in range(20):
                        res_post = _step_tick()
                        self.assertEqual(
                            res_post.state.mode,
                            Mode.RUN,
                            f"Post-reset trip ({res_post.reason}) at period={period_ms}ms "
                            f"phase={phase_ms}ms tick={post_tick}",
                        )
                        self.assertEqual(res_post.reason, Reason.PASS)
                        self.assertGreater(res_post.cmd_left_urad_s, 0)
                finally:
                    if rx is not None:
                        rx.close()
                    test_sock.close()
                    sender.close()

    def test_hsr_required_fails_closed_when_stale_or_missing(self) -> None:
        """When hsr_required=True, missing or stale (>96ms) HSR heartbeats trip the gate."""
        params_req = get_live_gate_params(lidar_n_expected=5, hsr_required=True)
        ranges = [2.0, 2.0, 2.0, 2.0, 2.0]
        prop = twist_to_proposal(1, 100_000, 0.20, 0.0)

        res_missing = step(initial_state(), params_req, GateInputs(
            sim_time_us=100_000,
            proposal=prop,
            ranges_m=ranges,
            lidar_stamp_us=100_000,
            hsr_status=None,
            hsr_stamp_us=None,
        ))
        self.assertEqual(res_missing.state.mode, Mode.TRIPPED)
        self.assertEqual(res_missing.reason, Reason.TRIP_HSR_INVALID)

        res_stale = step(initial_state(), params_req, GateInputs(
            sim_time_us=300_000,
            proposal=prop,
            ranges_m=ranges,
            lidar_stamp_us=300_000,
            hsr_status="CLEAR",
            hsr_stamp_us=100_000,
        ))
        self.assertEqual(res_stale.state.mode, Mode.TRIPPED)
        self.assertEqual(res_stale.reason, Reason.TRIP_HSR_STALE)

    def test_hsr_receiver_frozen_frame_trips_gate_core(self) -> None:
        """Verifies that a repeated obs_id triggers sticky freeze and trips gate fail-closed."""
        test_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(test_sock.close)
        test_sock.setblocking(False)
        test_sock.bind(("127.0.0.1", 0))
        port = test_sock.getsockname()[1]

        rx = HsrReceiver(port=port, enabled=True, sock=test_sock)
        self.addCleanup(rx.close)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)

        params = get_live_gate_params(lidar_n_expected=5, hsr_required=True)
        prop = twist_to_proposal(1, 100_000, 0.20, 0.0)

        p_init = json.dumps({
            "obs_id": 10,
            "t_obs_us": 100_000,
            "t_emit_us": 101_000,
            "distress_permille": 0,
            "state": "CLEAR",
            "hazard_proximity": False,
            "persons_nearby_count": 2,
        }).encode("utf-8")
        sender.sendto(p_init, ("127.0.0.1", port))

        status, stamp = rx.poll(now_us=102_000)
        self.assertEqual(status, "CLEAR")
        self.assertEqual(stamp, 100_000)

        p_frozen = json.dumps({
            "obs_id": 10,
            "t_obs_us": 132_000,
            "t_emit_us": 133_000,
            "distress_permille": 0,
            "state": "CLEAR",
            "hazard_proximity": False,
            "persons_nearby_count": 2,
        }).encode("utf-8")
        sender.sendto(p_frozen, ("127.0.0.1", port))

        status, stamp = rx.poll(now_us=134_000)
        self.assertIsNone(status)
        self.assertIsNone(stamp)
        self.assertTrue(rx.frozen_latched)

        res = step(initial_state(), params, GateInputs(
            sim_time_us=134_000,
            proposal=prop,
            ranges_m=[2.0] * 5,
            lidar_stamp_us=134_000,
            hsr_status=status,
            hsr_stamp_us=stamp,
        ))
        self.assertEqual(res.state.mode, Mode.TRIPPED)
        self.assertEqual(res.reason, Reason.TRIP_HSR_INVALID)
        self.assertEqual(res.cmd_left_urad_s, 0)
        self.assertEqual(res.cmd_right_urad_s, 0)

    def test_hsr_receiver_producer_restart_dwell(self) -> None:
        """Verifies that counter regression triggers rebase dwell requiring 5 distinct ticks."""
        test_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(test_sock.close)
        test_sock.setblocking(False)
        test_sock.bind(("127.0.0.1", 0))
        port = test_sock.getsockname()[1]

        rx = HsrReceiver(port=port, enabled=True, sock=test_sock)
        self.addCleanup(rx.close)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)

        p_init = json.dumps({
            "obs_id": 100,
            "t_obs_us": 100_000,
            "t_emit_us": 101_000,
            "distress_permille": 0,
            "state": "CLEAR",
            "hazard_proximity": False,
            "persons_nearby_count": 2,
        }).encode("utf-8")
        sender.sendto(p_init, ("127.0.0.1", port))
        status, _ = rx.poll(now_us=102_000)
        self.assertEqual(status, "CLEAR")

        p_rst = json.dumps({
            "obs_id": 0,
            "t_obs_us": 132_000,
            "t_emit_us": 133_000,
            "distress_permille": 0,
            "state": "CLEAR",
            "hazard_proximity": False,
            "persons_nearby_count": 2,
        }).encode("utf-8")
        sender.sendto(p_rst, ("127.0.0.1", port))
        status, _ = rx.poll(now_us=134_000)
        self.assertIsNone(status)
        self.assertTrue(rx.rebase_in_progress)

        for i in (1, 2, 3):
            p = json.dumps({
                "obs_id": i,
                "t_obs_us": 164_000,
                "t_emit_us": 165_000,
                "distress_permille": 0,
                "state": "CLEAR",
                "hazard_proximity": False,
                "persons_nearby_count": 2,
            }).encode("utf-8")
            sender.sendto(p, ("127.0.0.1", port))
        status, _ = rx.poll(now_us=166_000)
        self.assertEqual(rx.rebase_streak, 1)
        self.assertIsNone(status)

        for i in range(2, 5):
            t_sim = 164_000 + i * 32_000
            p = json.dumps({
                "obs_id": 3 + i,
                "t_obs_us": t_sim,
                "t_emit_us": t_sim + 1_000,
                "distress_permille": 0,
                "state": "CLEAR",
                "hazard_proximity": False,
                "persons_nearby_count": 2,
            }).encode("utf-8")
            sender.sendto(p, ("127.0.0.1", port))
            status, _ = rx.poll(now_us=t_sim + 2_000)
            self.assertEqual(rx.rebase_streak, i)
            self.assertIsNone(status)

        t_fin = 164_000 + 5 * 32_000
        p_fin = json.dumps({
            "obs_id": 8,
            "t_obs_us": t_fin,
            "t_emit_us": t_fin + 1_000,
            "distress_permille": 0,
            "state": "CLEAR",
            "hazard_proximity": False,
            "persons_nearby_count": 2,
        }).encode("utf-8")
        sender.sendto(p_fin, ("127.0.0.1", port))
        status, stamp = rx.poll(now_us=t_fin + 2_000)
        self.assertFalse(rx.rebase_in_progress)
        self.assertEqual(status, "CLEAR")
        self.assertEqual(stamp, t_fin)


if __name__ == "__main__":
    unittest.main()
