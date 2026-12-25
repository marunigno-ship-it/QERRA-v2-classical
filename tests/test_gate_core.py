# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Unit tests for gate/gate_core.py (SAFETY_CONCEPT.md v0.2).

Covers: T-01, T-04, T-07, T-08, T-10, plus early core-level parts of
T-09 (message semantics), T-14 (log-write failure), the clock-anomaly rule,
pure standard-library boundary verification (AR-8), documentation evidence alignment (F6),
stopping kinematics physics & rotation modeling (F4), availability latch contracts (F7),
and gate self-supervision / clock synchronization (F8).
No Webots, no sockets, no files in core, standard library only.

Run from the repository root:
    python -m unittest tests.test_gate_core -v
"""
from __future__ import annotations

import ast
import math
import os
import sys
import unittest

import gate.gate_core as gate_core_mod
from gate.gate_core import (
    CLAMP_CAUSE_AR2_REVERSE,
    CLAMP_CAUSE_W_MAX_SPEED,
    Event, GateInputs, GateParams, GateState, Mode, Proposal, Reason,
    RESET_SOURCE_OPERATOR, RESET_SOURCE_PROPOSER,
    clamp_to_envelope, d_stop_mm, initial_state, step, wheel_to_mmps,
)

N = 5                       # lidar samples in the forward cone used by the tests
DT = 32_000
W = 2_000_000               # 2 rad/s per wheel -> 200 mm/s with a 100 mm wheel radius
FAR = [5.0] * N
NEAR = [0.1] * N
AUTO = object()


def make_params(**overrides) -> GateParams:
    base = dict(
        lidar_n_expected=N, dt_us=DT, t_watch_us=100_000, proposer_period_us=33_000,
        lidar_period_us=32_000, t_stale_us=100_000, t_dwell_us=1_000_000,
        max_tick_gap_us=64_000, wheel_radius_mm=100, w_min_urad_s=0,
        w_max_urad_s=3_000_000, a_design_mmps2=500, margin_mm=300,
        min_raw_lidar_returns=5, t_react_us=0, max_run_tick_gap_us=0,
    )
    base.update(overrides)
    return GateParams(**base)


class Harness:
    """Drives step() one tick at a time and keeps state, like the future Webots shell will."""

    def __init__(self, params=None, start_us=1_000_000):
        self.p = params or make_params()
        self.state = initial_state()
        self.now = start_us - self.p.dt_us
        self.seq = 0
        self.results = []

    def tick(self, *, ranges=FAR, proposal=AUTO, lidar_stamp=AUTO, reset=None,
             log_failed=False, advance=None, wheels=(W, W), raw_valid=AUTO):
        self.now += self.p.dt_us if advance is None else advance
        if proposal is AUTO:
            proposal = Proposal(self.seq, self.now, wheels[0], wheels[1])
            self.seq += 1
        if lidar_stamp is AUTO:
            lidar_stamp = self.now
        if raw_valid is AUTO:
            raw_valid = self.p.min_raw_lidar_returns
        res = step(self.state, self.p, GateInputs(
            sim_time_us=self.now, proposal=proposal, ranges_m=ranges,
            lidar_stamp_us=lidar_stamp, reset_source=reset, log_write_failed=log_failed,
            raw_valid_points=raw_valid))
        self.state = res.state
        self.results.append(res)
        return res

    def to_awaiting_reset(self, cap=200):
        for _ in range(cap):
            res = self.tick()
            if self.state.mode == Mode.AWAITING_RESET:
                return res
        raise AssertionError("never reached AWAITING_RESET")

    def to_run(self):
        self.to_awaiting_reset()
        res = self.tick(reset=RESET_SOURCE_OPERATOR)
        assert res.reason == Reason.RESET_ACCEPTED and self.state.mode == Mode.RUN
        return res


# ----------------------------------------------------------------------------
class TestParams(unittest.TestCase):
    def test_d5_constraints_enforced(self):
        with self.assertRaises(ValueError):
            make_params(t_stale_us=2 * 32_000 + DT - 1)      # below 2*lidar_period + dt
        with self.assertRaises(ValueError):
            make_params(proposer_period_us=34_000)           # > t_watch/3
        with self.assertRaises(ValueError):
            GateParams(lidar_n_expected=0)
        with self.assertRaises(ValueError):
            make_params(dt_us=True)                          # bool is not an int here

    def test_params_are_immutable(self):
        p = make_params()
        with self.assertRaises(Exception):
            p.w_max_urad_s = 10 ** 9

    def test_min_raw_lidar_returns_param_validation(self):
        with self.assertRaises(ValueError):
            make_params(min_raw_lidar_returns=-1)
        with self.assertRaises(ValueError):
            make_params(min_raw_lidar_returns=1.5)
        with self.assertRaises(ValueError):
            make_params(min_raw_lidar_returns=True)
        p = make_params(min_raw_lidar_returns=0)
        self.assertEqual(p.min_raw_lidar_returns, 0)

    def test_t_react_us_param_validation(self):
        with self.assertRaises(ValueError):
            make_params(t_react_us=-1)
        with self.assertRaises(ValueError):
            make_params(t_react_us=1.5)
        with self.assertRaises(ValueError):
            make_params(t_react_us=True)
        p = make_params(t_react_us=32_000)
        self.assertEqual(p.t_react_us, 32_000)

    def test_max_run_tick_gap_us_param_validation(self):
        with self.assertRaises(ValueError):
            make_params(max_run_tick_gap_us=-1)
        with self.assertRaises(ValueError):
            make_params(max_run_tick_gap_us=DT)              # > 0 but < 2*dt
        with self.assertRaises(ValueError):
            make_params(max_run_tick_gap_us=True)
        p_zero = make_params(max_run_tick_gap_us=0)
        self.assertEqual(p_zero.max_run_tick_gap_us, 0)
        p_valid = make_params(max_run_tick_gap_us=180_000)
        self.assertEqual(p_valid.max_run_tick_gap_us, 180_000)


# ----------------------------------------------------------------------------
class TestT01ObstacleStop(unittest.TestCase):
    """T-01 / R-01: stop when min forward range <= d_stop(v), regardless of the proposer."""

    def test_d_stop_formula(self):
        p = make_params()
        self.assertEqual(wheel_to_mmps(p, W), 200)
        self.assertEqual(d_stop_mm(p, 200), 340)             # ceil(200^2 / (2*500)) = 40, +300
        self.assertEqual(d_stop_mm(p, 300), 390)             # ceil(90000 / 1000) = 90, +300
        self.assertEqual(d_stop_mm(p, 0), 300)               # margin only
        self.assertEqual(d_stop_mm(p, -5), 300)              # never negative speed
        self.assertEqual(d_stop_mm(p, 201), 341)             # rounds UP: ceil(40401/1000)=41

    def test_d_stop_reaction_time_term_f4(self):
        """F4 defect: d_stop must account for reaction time distance when t_react_us is configured."""
        p = make_params(t_react_us=32_000)
        self.assertEqual(d_stop_mm(p, 200), 347)
        self.assertEqual(d_stop_mm(p, 0), 300)

    def test_far_obstacle_passes_proposal(self):
        h = Harness()
        h.to_run()
        res = h.tick(ranges=FAR)
        self.assertEqual(res.reason, Reason.PASS)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (W, W))
        self.assertFalse(res.record["obstacle_breach"])
        self.assertIsNone(res.record["hsr_status"])

    def test_near_obstacle_trips_with_fresh_proposer(self):
        h = Harness()
        h.to_run()
        res = h.tick(ranges=NEAR)                            # proposer is fresh and still asks for W
        self.assertEqual(res.reason, Reason.TRIP_OBSTACLE)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
        self.assertTrue(res.record["obstacle_breach"])
        self.assertIsNone(res.record["hsr_status"])
        self.assertEqual(res.state.mode, Mode.TRIPPED)

    def test_boundary_at_d_stop(self):
        for rng, expect_trip in [(0.3395, True), (0.3405, True), (0.3415, False), (0.3425, False)]:
            with self.subTest(range_m=rng):
                h = Harness()
                h.to_run()
                res = h.tick(ranges=[rng] * N)
                self.assertEqual(res.reason == Reason.TRIP_OBSTACLE, expect_trip, res.record)

    def test_higher_speed_needs_more_distance(self):
        h_fast = Harness()
        h_fast.to_run()
        self.assertEqual(h_fast.tick(ranges=[0.3905] * N, wheels=(3_000_000, 3_000_000)).reason,
                         Reason.TRIP_OBSTACLE)
        h_slow = Harness()
        h_slow.to_run()
        self.assertEqual(h_slow.tick(ranges=[0.3905] * N, wheels=(W, W)).reason, Reason.PASS)

    def test_single_close_sample_among_far_ones_trips(self):
        h = Harness()
        h.to_run()
        res = h.tick(ranges=[5.0, 5.0, 0.2, 5.0, 5.0])
        self.assertEqual(res.reason, Reason.TRIP_OBSTACLE)

    def test_all_inf_is_valid_clear_d6(self):
        h = Harness()
        h.to_run()
        res = h.tick(ranges=[math.inf] * N)
        self.assertEqual(res.reason, Reason.PASS)
        self.assertTrue(res.record["lidar_valid"])
        self.assertIsNone(res.record["lidar_min_mm"])


# ----------------------------------------------------------------------------
class TestT04ProposerWatchdog(unittest.TestCase):
    """T-04 / R-02: trip at proposal age >= T_watch; boundary behaviour is stated and tested."""

    def test_boundary_ages(self):
        for age, expect in [(0, Reason.PASS), (99_999, Reason.PASS),
                            (100_000, Reason.TRIP_PROPOSER_STALE),
                            (100_001, Reason.TRIP_PROPOSER_STALE)]:
            with self.subTest(age_us=age):
                h = Harness()
                h.to_run()
                res = h.tick(proposal=None)                  # advance one tick without a new proposal
                stamp = h.now + DT - age
                res = h.tick(proposal=Proposal(h.seq, stamp, W, W))
                self.assertEqual(res.record["proposal_age_us"], age)
                self.assertEqual(res.reason, expect, res.record)
                if expect != Reason.PASS:
                    self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))

    def test_silent_proposer_trips_at_first_tick_with_age_ge_t_watch(self):
        h = Harness()
        h.to_run()
        last_ok_stamp = h.state.held.sim_stamp_us
        trip_age = None
        for _ in range(10):
            res = h.tick(proposal=None)
            if res.reason == Reason.TRIP_PROPOSER_STALE:
                trip_age = h.now - last_ok_stamp
                break
            self.assertEqual(res.reason, Reason.PASS)
        self.assertEqual(trip_age, 128_000)

    def test_never_received_proposal_is_dead(self):
        h = Harness()
        res = h.tick(proposal=None)
        self.assertEqual(res.reason, Reason.TRIP_PROPOSER_DEAD)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))

    def test_gate_stays_latched_after_proposer_returns(self):
        h = Harness()
        h.to_run()
        for _ in range(6):
            h.tick(proposal=None)
        self.assertEqual(h.state.mode, Mode.TRIPPED)
        for _ in range(5):
            res = h.tick()
            self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
            self.assertNotEqual(res.state.mode, Mode.RUN)


# ----------------------------------------------------------------------------
class TestT07LidarValidity(unittest.TestCase):
    """T-07 / R-04: invalid lidar data trips; all-inf is a valid clear (D-6)."""

    def _expect_sensor_trip(self, **tick_kwargs):
        h = Harness()
        h.to_run()
        res = h.tick(**tick_kwargs)
        self.assertEqual(res.reason, Reason.TRIP_SENSOR_INVALID, res.record)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
        self.assertFalse(res.record["lidar_valid"])

    def test_invalid_scans(self):
        cases = {
            "none": dict(ranges=None),
            "empty": dict(ranges=[]),
            "too_short": dict(ranges=[5.0] * (N - 1)),
            "too_long": dict(ranges=[5.0] * (N + 1)),
            "nan_one": dict(ranges=[5.0, math.nan, 5.0, 5.0, 5.0]),
            "nan_all": dict(ranges=[math.nan] * N),
            "negative": dict(ranges=[5.0, -0.5, 5.0, 5.0, 5.0]),
            "neg_inf": dict(ranges=[5.0, -math.inf, 5.0, 5.0, 5.0]),
            "zero_one": dict(ranges=[5.0, 0.0, 5.0, 5.0, 5.0]),
            "all_zero": dict(ranges=[0.0] * N),
            "string_element": dict(ranges=[5.0, "5.0", 5.0, 5.0, 5.0]),
            "bool_element": dict(ranges=[5.0, True, 5.0, 5.0, 5.0]),
            "none_element": dict(ranges=[5.0, None, 5.0, 5.0, 5.0]),
            "string_instead_of_list": dict(ranges="55555"),
            "not_iterable": dict(ranges=5),
            "missing_stamp": dict(lidar_stamp=None),
            "float_stamp": dict(lidar_stamp=1.5),
        }
        for name, kwargs in cases.items():
            with self.subTest(case=name):
                self._expect_sensor_trip(**kwargs)

    def test_blind_raw_lidar_trips(self):
        h = Harness()
        h.to_run()
        res = h.tick(raw_valid=0)
        self.assertEqual(res.reason, Reason.TRIP_SENSOR_INVALID)
        self.assertFalse(res.record["lidar_valid"])
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))

    def test_invalid_raw_valid_points_type_trips(self):
        for bad_val in (-1, 1.5, "5", True):
            with self.subTest(raw_valid=bad_val):
                h = Harness()
                h.to_run()
                res = h.tick(raw_valid=bad_val)
                self.assertEqual(res.reason, Reason.TRIP_SENSOR_INVALID)
                self.assertFalse(res.record["lidar_valid"])

    def test_stale_boundary(self):
        h = Harness()
        h.to_run()
        res = h.tick(lidar_stamp=h.now + DT - 100_000)
        self.assertEqual(res.reason, Reason.PASS)
        h2 = Harness()
        h2.to_run()
        res2 = h2.tick(lidar_stamp=h2.now + DT - 100_001)
        self.assertEqual(res2.reason, Reason.TRIP_SENSOR_INVALID)

    def test_future_stamp_is_invalid(self):
        h = Harness()
        h.to_run()
        res = h.tick(lidar_stamp=h.now + DT + 1)
        self.assertEqual(res.reason, Reason.TRIP_SENSOR_INVALID)

    def test_frozen_scan_goes_stale(self):
        h = Harness()
        h.to_run()
        frozen_stamp = h.now
        reasons = []
        for _ in range(6):
            reasons.append(h.tick(lidar_stamp=frozen_stamp).reason)
        self.assertEqual(reasons[0], Reason.PASS)
        self.assertIn(Reason.TRIP_SENSOR_INVALID, reasons)
        self.assertEqual(h.state.mode, Mode.TRIPPED)

    def test_valid_scan_with_inf_and_finite_mix(self):
        h = Harness()
        h.to_run()
        res = h.tick(ranges=[math.inf, 4.0, math.inf, 3.0, math.inf])
        self.assertEqual(res.reason, Reason.PASS)
        self.assertEqual(res.record["lidar_min_mm"], 3000)

    def test_sensor_invalid_outranks_obstacle_and_does_not_default_to_clear(self):
        h = Harness()
        h.to_run()
        res = h.tick(ranges=[0.1, math.nan, 0.1, 0.1, 0.1])
        self.assertEqual(res.reason, Reason.TRIP_SENSOR_INVALID)


# ----------------------------------------------------------------------------
class TestT08Envelope(unittest.TestCase):
    """T-08 / R-05: proposals are clamped to the envelope; nothing can change parameters."""

    def test_clamp_function(self):
        p = make_params()
        self.assertEqual(clamp_to_envelope(p, 10 ** 9, 10 ** 9), (3_000_000, 3_000_000))
        self.assertEqual(clamp_to_envelope(p, -1_000_000, -1), (0, 0))
        self.assertEqual(clamp_to_envelope(p, 1_000_000, -1_000_000), (0, 0))
        self.assertEqual(clamp_to_envelope(p, 2_999_999, 3_000_001), (2_999_998, 3_000_000))

    def test_over_envelope_proposal_is_clamped_in_run(self):
        h = Harness()
        h.to_run()
        res = h.tick(wheels=(50_000_000, 9_000_000))
        self.assertEqual(res.reason, Reason.PASS)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (3_000_000, 540_000))
        self.assertIn(Event.CLAMPED, res.events)

    def test_proportional_scaling_preserves_turn_curvature(self):
        h = Harness()
        h.to_run()
        res = h.tick(wheels=(3_240_609, 4_881_218))
        self.assertEqual(res.reason, Reason.PASS)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (1_991_680, 3_000_000))
        self.assertIn(Event.CLAMPED, res.events)
        res_ok = h.tick(wheels=(2_000_000, 2_500_000))
        self.assertEqual(res_ok.reason, Reason.PASS)
        self.assertNotIn(Event.CLAMPED, res_ok.events)

    def test_reverse_proposal_is_clamped_to_zero(self):
        h = Harness()
        h.to_run()
        res = h.tick(wheels=(-2_000_000, -2_000_000))
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
        self.assertIn(Event.CLAMPED, res.events)

    def test_output_never_exceeds_envelope_over_many_random_looking_inputs(self):
        h = Harness()
        h.to_run()
        for k in range(200):
            w = (k * 7_919_113) % 40_000_000 - 20_000_000
            res = h.tick(wheels=(w, -w), ranges=FAR)
            self.assertGreaterEqual(res.cmd_left_urad_s, 0)
            self.assertLessEqual(res.cmd_left_urad_s, 3_000_000)
            self.assertGreaterEqual(res.cmd_right_urad_s, 0)
            self.assertLessEqual(res.cmd_right_urad_s, 3_000_000)

    def test_proposal_cannot_change_parameters(self):
        params = make_params()
        snapshot = (params, hash(params))

        class Sneaky(Proposal):
            pass

        h = Harness(params)
        h.to_run()
        sneaky = Sneaky(h.seq, h.now + DT, W, W)
        object.__setattr__(sneaky, "set_param", {"w_max_urad_s": 10 ** 9, "margin_mm": 0})
        res = h.tick(proposal=sneaky)
        h.seq += 1
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (W, W))
        self.assertEqual((h.p, hash(h.p)), snapshot)
        self.assertEqual(h.p.w_max_urad_s, 3_000_000)
        self.assertEqual(h.p.margin_mm, 300)
        res = h.tick(wheels=(10 ** 9, 10 ** 9))
        self.assertEqual(res.cmd_left_urad_s, 3_000_000)

    def test_non_proposal_objects_and_bad_types_rejected(self):
        bad = [
            {"seq": 99, "left_urad_s": 1, "right_urad_s": 1},
            "go",
            Proposal(99, 0, 1.5, 1),
            Proposal(99, 0, True, 1),
            Proposal(99, 0, "5", 1),
            Proposal(99, 0, 10 ** 13, 1),
            Proposal(-1, 0, 1, 1),
            Proposal(99, -5, 1, 1),
            Proposal(99, 1.0, 1, 1),
            Proposal(99, 0, 1, 1, session_id=-1),
            Proposal(99, 0, 1, 1, session_id=1.5),
            Proposal(99, 0, 1, 1, session_id=True),
            Proposal(99, 0, 1, 1, session_id="1"),
        ]
        for i, b in enumerate(bad):
            with self.subTest(case=i):
                h = Harness()
                h.to_run()
                before = h.state.held
                res = h.tick(proposal=b)
                self.assertIn(Event.MSG_REJECTED_INVALID, res.events)
                self.assertEqual(res.state.held, before)


# ----------------------------------------------------------------------------
class TestClampCause(unittest.TestCase):
    """Choice B (gate_core v0.7): clamp_cause accompanies Event.CLAMPED unconditionally."""

    def test_in_envelope_has_no_clamp_cause(self):
        h = Harness()
        h.to_run()
        res = h.tick(wheels=(W, W))
        self.assertNotIn(Event.CLAMPED, res.events)
        self.assertIsNone(res.record["clamp_cause"])

    def test_single_and_both_reverse_wheels_report_ar2_reverse(self):
        for wheels in (
            (-100_000, 1_000_000),
            (1_000_000, -100_000),
            (-2_000_000, -2_000_000),
        ):
            with self.subTest(wheels=wheels):
                h = Harness()
                h.to_run()
                res = h.tick(wheels=wheels)
                self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
                self.assertIn(Event.CLAMPED, res.events)
                self.assertEqual(res.record["clamp_cause"], CLAMP_CAUSE_AR2_REVERSE)

    def test_overspeed_only_reports_w_max_speed(self):
        h = Harness()
        h.to_run()
        res = h.tick(wheels=(50_000_000, 9_000_000))
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (3_000_000, 540_000))
        self.assertIn(Event.CLAMPED, res.events)
        self.assertEqual(res.record["clamp_cause"], CLAMP_CAUSE_W_MAX_SPEED)

    def test_reverse_plus_overspeed_reports_ar2_reverse(self):
        for wheels in ((-1_000_000, 5_000_000), (5_000_000, -1_000_000)):
            with self.subTest(wheels=wheels):
                h = Harness()
                h.to_run()
                res = h.tick(wheels=wheels)
                self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
                self.assertIn(Event.CLAMPED, res.events)
                self.assertEqual(res.record["clamp_cause"], CLAMP_CAUSE_AR2_REVERSE)

    def test_inhibited_proposal_has_no_clamp_cause(self):
        h = Harness()
        h.to_run()
        # First hold a reversed proposal so RUN would otherwise emit ar2_reverse
        r_rev = h.tick(wheels=(-1_000_000, 2_000_000))
        self.assertIn(Event.CLAMPED, r_rev.events)
        self.assertEqual(r_rev.record["clamp_cause"], CLAMP_CAUSE_AR2_REVERSE)

        # Then invalidate with no fresh valid proposal -> inhibited, no CLAMPED, cause is None
        now = h.now + DT
        res = step(h.state, h.p, GateInputs(
            sim_time_us=now,
            proposal=None,
            proposal_invalid=True,
            ranges_m=FAR,
            lidar_stamp_us=now,
            raw_valid_points=5,
        ))
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
        self.assertIn(Event.MSG_REJECTED_INVALID, res.events)
        self.assertNotIn(Event.CLAMPED, res.events)
        self.assertIsNone(res.record["clamp_cause"])

    def test_non_run_and_tripped_paths_have_no_clamp_cause(self):
        # TRIPPED holding reversed and overspeed proposals
        for wheels in ((-1_000_000, -1_000_000), (5_000_000, 5_000_000)):
            with self.subTest(mode="TRIPPED", wheels=wheels):
                h = Harness()
                res = h.tick(wheels=wheels)
                self.assertEqual(res.state.mode, Mode.TRIPPED)
                self.assertNotIn(Event.CLAMPED, res.events)
                self.assertIsNone(res.record["clamp_cause"])

        # AWAITING_RESET holding reversed proposal
        h_await = Harness()
        h_await.to_awaiting_reset()
        res_await = h_await.tick(wheels=(-1_000_000, 1_000_000))
        self.assertEqual(res_await.state.mode, Mode.AWAITING_RESET)
        self.assertNotIn(Event.CLAMPED, res_await.events)
        self.assertIsNone(res_await.record["clamp_cause"])

        # TRIP_OBSTACLE during RUN holding reversed proposal
        h_obs = Harness()
        h_obs.to_run()
        res_obs = h_obs.tick(ranges=NEAR, wheels=(-1_000_000, 1_000_000))
        self.assertEqual(res_obs.reason, Reason.TRIP_OBSTACLE)
        self.assertNotIn(Event.CLAMPED, res_obs.events)
        self.assertIsNone(res_obs.record["clamp_cause"])

        # TRIP_CLOCK_ANOMALY during RUN holding reversed proposal
        h_clk = Harness()
        h_clk.to_run()
        res_clk = h_clk.tick(advance=0, wheels=(-1_000_000, 1_000_000))
        self.assertEqual(res_clk.reason, Reason.TRIP_CLOCK_ANOMALY)
        self.assertNotIn(Event.CLAMPED, res_clk.events)
        self.assertIsNone(res_clk.record["clamp_cause"])

    def test_scaling_below_w_min_and_zero_held_edge_cases(self):
        p = make_params(w_min_urad_s=1_000_000, w_max_urad_s=3_000_000)

        # D4: scaling pulls left wheel to 750_000 < 1_000_000 -> (0, 0), labeled w_max_speed
        h1 = Harness(p)
        h1.to_run()
        r_scale = h1.tick(wheels=(1_000_000, 4_000_000))
        self.assertEqual((r_scale.cmd_left_urad_s, r_scale.cmd_right_urad_s), (0, 0))
        self.assertIn(Event.CLAMPED, r_scale.events)
        self.assertEqual(r_scale.record["clamp_cause"], CLAMP_CAUSE_W_MAX_SPEED)

        # Invariant: held=(0, 0) with w_min > 0 leaves clamped==held, so no CLAMPED and cause is None
        h2 = Harness(p)
        h2.to_run()
        r_zero = h2.tick(wheels=(0, 0))
        self.assertEqual((r_zero.cmd_left_urad_s, r_zero.cmd_right_urad_s), (0, 0))
        self.assertNotIn(Event.CLAMPED, r_zero.events)
        self.assertIsNone(r_zero.record["clamp_cause"])

    def test_invariant_clamp_cause_matches_clamped_event_across_grid(self):
        vals = (-4_000_000, -1, 0, 1_000_000, 3_000_000, 4_500_000)
        for wl in vals:
            for wr in vals:
                for ranges in (FAR, NEAR):
                    for prop_inv in (False, True):
                        with self.subTest(wl=wl, wr=wr, near=(ranges is NEAR), prop_inv=prop_inv):
                            h = Harness()
                            h.to_run()
                            now = h.now + DT
                            res = step(h.state, h.p, GateInputs(
                                sim_time_us=now,
                                proposal=Proposal(h.seq, now, wl, wr),
                                proposal_invalid=prop_inv,
                                ranges_m=ranges,
                                lidar_stamp_us=now,
                                raw_valid_points=5,
                            ))
                            cause = res.record["clamp_cause"]
                            has_clamped = Event.CLAMPED in res.events
                            self.assertEqual(cause is not None, has_clamped)
                            if cause is not None:
                                self.assertIn(cause, (CLAMP_CAUSE_AR2_REVERSE, CLAMP_CAUSE_W_MAX_SPEED))


# ----------------------------------------------------------------------------
class TestT10LatchAndReset(unittest.TestCase):
    """T-10 / R-07: trip -> clear -> dwell -> AWAITING_RESET -> operator reset -> RUN."""

    def test_starts_fail_closed(self):
        self.assertEqual(initial_state().mode, Mode.TRIPPED)
        h = Harness()
        res = h.tick()
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
        self.assertEqual(res.reason, Reason.LATCHED_DWELL)

    def test_full_sequence(self):
        h = Harness()
        res = h.to_awaiting_reset()
        self.assertEqual(res.reason, Reason.LATCHED_AWAIT_RESET)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
        for _ in range(5):
            r = h.tick()
            self.assertEqual((r.cmd_left_urad_s, r.cmd_right_urad_s), (0, 0))
            self.assertEqual(r.state.mode, Mode.AWAITING_RESET)
        r = h.tick(reset=RESET_SOURCE_OPERATOR)
        self.assertEqual(r.reason, Reason.RESET_ACCEPTED)
        self.assertEqual((r.cmd_left_urad_s, r.cmd_right_urad_s), (0, 0))
        self.assertEqual(r.state.mode, Mode.RUN)
        r = h.tick()
        self.assertEqual(r.reason, Reason.PASS)
        self.assertEqual((r.cmd_left_urad_s, r.cmd_right_urad_s), (W, W))

    def test_dwell_length_is_exact(self):
        h = Harness()
        first = h.tick()
        t0 = h.now
        n = 0
        while h.state.mode == Mode.TRIPPED:
            h.tick()
            n += 1
            self.assertLess(n, 100)
        self.assertGreaterEqual(h.now - t0, 1_000_000)
        self.assertLess(h.now - t0 - DT, 1_000_000)
        self.assertEqual(first.reason, Reason.LATCHED_DWELL)

    def test_reset_before_dwell_is_rejected_not_ready(self):
        h = Harness()
        for _ in range(5):
            r = h.tick(reset=RESET_SOURCE_OPERATOR)
            self.assertIn(Event.RESET_REJECTED_NOT_READY, r.events)
            self.assertEqual((r.cmd_left_urad_s, r.cmd_right_urad_s), (0, 0))
            self.assertNotEqual(r.state.mode, Mode.RUN)

    def test_reset_from_proposer_channel_is_rejected_even_when_ready(self):
        h = Harness()
        h.to_awaiting_reset()
        r = h.tick(reset=RESET_SOURCE_PROPOSER)
        self.assertIn(Event.RESET_REJECTED_CHANNEL, r.events)
        self.assertEqual(r.state.mode, Mode.AWAITING_RESET)
        for bogus in ("keyboard", "OPERATOR", "", "operator ", 1, True):
            with self.subTest(source=bogus):
                r = h.tick(reset=bogus)
                self.assertIn(Event.RESET_REJECTED_CHANNEL, r.events)
                self.assertEqual(r.state.mode, Mode.AWAITING_RESET)
        r = h.tick(reset=RESET_SOURCE_OPERATOR)
        self.assertEqual(r.state.mode, Mode.RUN)

    def test_reset_during_hazard_is_rejected(self):
        h = Harness()
        h.to_awaiting_reset()
        r = h.tick(ranges=NEAR, reset=RESET_SOURCE_OPERATOR)
        self.assertIn(Event.RESET_REJECTED_HAZARD, r.events)
        self.assertEqual(r.reason, Reason.TRIP_OBSTACLE)
        self.assertEqual(r.state.mode, Mode.TRIPPED)
        self.assertEqual((r.cmd_left_urad_s, r.cmd_right_urad_s), (0, 0))

    def test_trip_from_run_latches_even_if_hazard_clears_immediately(self):
        h = Harness()
        h.to_run()
        h.tick(ranges=NEAR)
        for _ in range(100):
            r = h.tick(ranges=FAR)
            self.assertEqual((r.cmd_left_urad_s, r.cmd_right_urad_s), (0, 0))
            self.assertNotEqual(r.state.mode, Mode.RUN)

    def test_flicker_restarts_the_dwell(self):
        h = Harness()
        for _ in range(28):
            h.tick()
        self.assertEqual(h.state.mode, Mode.TRIPPED)
        h.tick(ranges=NEAR)
        for _ in range(28):
            h.tick()
        self.assertEqual(h.state.mode, Mode.TRIPPED)
        for _ in range(10):
            h.tick()
        self.assertEqual(h.state.mode, Mode.AWAITING_RESET)

    def test_gap_between_ticks_breaks_continuity(self):
        h = Harness()
        for _ in range(20):
            h.tick()
        h.tick(advance=10 * DT)
        self.assertEqual(h.state.clear_since_us, h.now)
        for _ in range(20):
            h.tick()
        self.assertEqual(h.state.mode, Mode.TRIPPED)
        for _ in range(15):
            h.tick()
        self.assertEqual(h.state.mode, Mode.AWAITING_RESET)

    def test_reset_in_run_is_ignored(self):
        h = Harness()
        h.to_run()
        r = h.tick(reset=RESET_SOURCE_OPERATOR)
        self.assertIn(Event.RESET_IGNORED_RUN, r.events)
        self.assertEqual(r.reason, Reason.PASS)

    def test_hazard_during_dwell_after_trip_keeps_zero_and_reports_obstacle(self):
        h = Harness()
        h.to_run()
        for _ in range(3):
            r = h.tick(ranges=NEAR)
            self.assertEqual(r.reason, Reason.TRIP_OBSTACLE)
            self.assertEqual((res_cmd := (r.cmd_left_urad_s, r.cmd_right_urad_s))[0], 0)


# ----------------------------------------------------------------------------
class TestRunTickGapOverrun(unittest.TestCase):
    """
    Verifies that Mode.RUN trips fail-closed (TRIP_TICK_OVERRUN) when the elapsed time
    between consecutive control ticks exceeds max_run_tick_gap_us (e.g. process freeze / SIGSTOP).
    """

    def setUp(self):
        # max_run_tick_gap_us = 180 ms (180_000 us), dt = 32 ms
        self.params = make_params(max_run_tick_gap_us=180_000)

    def test_normal_advances_within_limit_pass(self):
        h = Harness(self.params)
        h.to_run()
        # Normal 32 ms tick advances smoothly
        r = h.tick(advance=32_000)
        self.assertEqual(r.state.mode, Mode.RUN)
        self.assertEqual(r.reason, Reason.PASS)
        # 100 ms gap (jitter under 180 ms) still passes
        r_jitter = h.tick(advance=100_000)
        self.assertEqual(r_jitter.state.mode, Mode.RUN)
        self.assertEqual(r_jitter.reason, Reason.PASS)

    def test_overrun_gap_in_run_trips_fail_closed_and_latches(self):
        """A 5.0 second freeze (SIGSTOP -> SIGCONT) trips TRIP_TICK_OVERRUN and clamps to 0."""
        h = Harness(self.params)
        h.to_run()

        # Advance 5.0 seconds (5_000_000 us >> 180_000 us) with fresh proposal at wake-up
        r_wake = h.tick(advance=5_000_000)
        self.assertEqual(r_wake.state.mode, Mode.TRIPPED)
        self.assertEqual(r_wake.reason, Reason.TRIP_TICK_OVERRUN)
        self.assertEqual(r_wake.cmd_left_urad_s, 0)
        self.assertEqual(r_wake.cmd_right_urad_s, 0)

        # Stays latched even if fresh nominal proposals keep arriving
        for _ in range(5):
            r_latched = h.tick(advance=32_000)
            self.assertEqual(r_latched.state.mode, Mode.TRIPPED)
            self.assertEqual((r_latched.cmd_left_urad_s, r_latched.cmd_right_urad_s), (0, 0))

    def test_overrun_disabled_when_max_run_tick_gap_is_zero(self):
        """When max_run_tick_gap_us is 0 (disabled), large gaps do not trip TRIP_TICK_OVERRUN."""
        p_disabled = make_params(max_run_tick_gap_us=0)
        h = Harness(p_disabled)
        h.to_run()
        r_wake = h.tick(advance=5_000_000)
        self.assertEqual(r_wake.state.mode, Mode.RUN)
        self.assertEqual(r_wake.reason, Reason.PASS)

    def test_overrun_recovery_requires_full_dwell_and_operator_reset(self):
        """After TRIP_TICK_OVERRUN, returning to RUN strictly requires clear dwell + reset."""
        h = Harness(self.params)
        h.to_run()
        h.tick(advance=5_000_000)
        self.assertEqual(h.state.mode, Mode.TRIPPED)

        # Operator reset before dwell is rejected
        r_refuse = h.tick(reset=RESET_SOURCE_OPERATOR)
        self.assertIn(Event.RESET_REJECTED_NOT_READY, r_refuse.events)
        self.assertEqual(h.state.mode, Mode.TRIPPED)

        # Dwell completes to AWAITING_RESET
        h.to_awaiting_reset()
        r_reset = h.tick(reset=RESET_SOURCE_OPERATOR)
        self.assertEqual(r_reset.reason, Reason.RESET_ACCEPTED)
        self.assertEqual(h.state.mode, Mode.RUN)


# ----------------------------------------------------------------------------
class TestEarlyCoreParts(unittest.TestCase):
    """Core-level parts of T-09 and T-14, the clock-anomaly rule, and standard library audit."""

    def test_t09_duplicate_and_regressing_seq_rejected(self):
        h = Harness()
        h.to_run()
        held = h.state.held
        for seq in (held.seq, held.seq - 1, 0):
            with self.subTest(seq=seq):
                r = h.tick(proposal=Proposal(seq, h.now + DT, 1, 1, session_id=held.session_id))
                self.assertIn(Event.MSG_REJECTED_SEQ, r.events)
                self.assertEqual(r.state.held, held)

    def test_t09_obsolete_session_rejected(self):
        h = Harness()
        h.to_run()
        r = h.tick(proposal=Proposal(0, h.now + DT, 1, 1, session_id=2))
        self.assertEqual(r.state.last_session_id, 2)
        held = r.state.held

        r_old = h.tick(proposal=Proposal(999, h.now + DT, 1, 1, session_id=1))
        self.assertIn(Event.MSG_REJECTED_SEQ, r_old.events)
        self.assertEqual(r_old.state.held, held)
        self.assertEqual(r_old.state.last_session_id, 2)

    def test_t09_future_stamp_rejected(self):
        h = Harness()
        h.to_run()
        held = h.state.held
        r = h.tick(proposal=Proposal(h.seq, h.now + DT + 1, 1, 1))
        self.assertIn(Event.MSG_REJECTED_FUTURE, r.events)
        self.assertEqual(r.state.held, held)

    def test_t09_proposer_restart_new_session_accepted_without_lockout(self):
        h = Harness()
        h.to_run()

        for _ in range(10):
            r = h.tick()
            self.assertEqual(r.reason, Reason.PASS)
        seq_before = h.state.held.seq
        self.assertGreater(seq_before, 0)
        self.assertEqual(h.state.last_seq, seq_before)

        restart_cand = Proposal(seq=0, sim_stamp_us=h.now + DT, left_urad_s=W, right_urad_s=W, session_id=1)
        res = h.tick(proposal=restart_cand)

        self.assertNotIn(Event.MSG_REJECTED_SEQ, res.events)
        self.assertEqual(res.state.last_seq, 0)
        self.assertEqual(res.state.held.seq, 0)
        self.assertEqual(res.state.last_session_id, 1)
        self.assertEqual(res.reason, Reason.PASS)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (W, W))

    def test_t14_log_failure_trips_and_latches(self):
        h = Harness()
        h.to_run()
        r = h.tick(log_failed=True)
        self.assertEqual(r.reason, Reason.TRIP_LOG_FAILURE)
        self.assertEqual((res_cmd := (r.cmd_left_urad_s, r.cmd_right_urad_s)), (0, 0))
        for _ in range(10):
            r = h.tick()
            self.assertEqual((r.cmd_left_urad_s, r.cmd_right_urad_s), (0, 0))
            self.assertNotEqual(r.state.mode, Mode.RUN)

    def test_clock_regression_or_repeat_trips(self):
        h = Harness()
        h.to_run()
        for advance in (0, -DT):
            with self.subTest(advance=advance):
                h2 = Harness()
                h2.to_run()
                r = h2.tick(advance=advance)
                self.assertEqual(r.reason, Reason.TRIP_CLOCK_ANOMALY)
                self.assertEqual((r.cmd_left_urad_s, r.cmd_right_urad_s), (0, 0))
                self.assertEqual(r.state.mode, Mode.TRIPPED)

    def test_bad_clock_type_raises(self):
        with self.assertRaises(TypeError):
            step(initial_state(), make_params(), GateInputs(sim_time_us=1.5))
        with self.assertRaises(TypeError):
            step(initial_state(), make_params(), GateInputs(sim_time_us=True))

    def test_step_is_pure(self):
        p = make_params()
        h = Harness(p)
        h.to_run()
        state_before = h.state
        inp = GateInputs(sim_time_us=h.now + DT,
                         proposal=Proposal(h.seq, h.now + DT, W, W),
                         ranges_m=FAR, lidar_stamp_us=h.now + DT)
        r1 = step(state_before, p, inp)
        r2 = step(state_before, p, inp)
        self.assertEqual(r1, r2)
        self.assertIs(h.state, state_before)

    def test_gate_core_imports_stdlib_only(self):
        core_file = gate_core_mod.__file__
        with open(core_file, "r", encoding="utf-8") as f:
            tree = ast.parse(f.read(), filename=core_file)

        imported_modules = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported_modules.add(alias.name.split(".")[0])
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported_modules.add(node.module.split(".")[0])

        self.assertNotIn("hsr", imported_modules)
        self.assertNotIn("numpy", imported_modules)
        self.assertNotIn("torch", imported_modules)
        self.assertNotIn("rclpy", imported_modules)

        stdlib_names = getattr(sys, "stdlib_module_names", None)
        if stdlib_names:
            for mod in imported_modules:
                self.assertIn(
                    mod,
                    stdlib_names,
                    f"Non-standard library module '{mod}' imported in gate_core.py",
                )

    def test_safety_concept_evidence_alignment_f6(self):
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        concept_path = os.path.join(project_root, "safety_concept.md")
        if not os.path.isfile(concept_path):
            concept_path = os.path.join(project_root, "SAFETY_CONCEPT.md")

        with open(concept_path, "r", encoding="utf-8") as f:
            text = f.read()

        c2_row = [
            line for line in text.splitlines()
            if "C-2 Fail-closed command" in line and not line.strip().startswith("<!--")
        ]
        self.assertTrue(c2_row, "Claim C-2 not found in safety_concept.md")
        row_text = c2_row[0]

        self.assertNotIn(
            "| **VERIFIED** |",
            row_text,
            "F6 defect: Claim C-2 overclaims all 4 fault modes as VERIFIED by RUN_1791713619"
        )

    def test_limitations_doc_alignment_f4(self):
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        lim_path = os.path.join(project_root, "LIMITATIONS.md")
        with open(lim_path, "r", encoding="utf-8") as f:
            text = f.read()

        self.assertIn(
            "arc about the stationary wheel",
            text.lower(),
            "F4 defect: LIMITATIONS.md must document arc about stationary wheel turning kinematics"
        )
        self.assertIn(
            "t_react_us",
            text,
            "F4 defect: LIMITATIONS.md must document t_react_us reaction time allowance"
        )

    def test_availability_latch_contract_documented_f7(self):
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        lim_path = os.path.join(project_root, "LIMITATIONS.md")
        concept_path = os.path.join(project_root, "safety_concept.md")
        if not os.path.isfile(concept_path):
            concept_path = os.path.join(project_root, "SAFETY_CONCEPT.md")

        with open(lim_path, "r", encoding="utf-8") as f:
            lim_text = f.read().lower()
        with open(concept_path, "r", encoding="utf-8") as f:
            concept_text = f.read().lower()

        self.assertIn(
            "single invalid lidar sample",
            lim_text,
            "F7 defect: LIMITATIONS.md must document that a single invalid sensor sample trips and latches"
        )
        self.assertIn(
            "operator reset",
            lim_text,
            "F7 defect: LIMITATIONS.md must document that sensor trips require manual operator reset"
        )
        self.assertIn(
            "single-sample sensor glitch",
            concept_text,
            "F7 defect: safety_concept.md Claim C-7 must document sensor glitch latching under availability cost"
        )

    def test_process_supervision_and_clock_sync_f8(self):
        project_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        lim_path = os.path.join(project_root, "LIMITATIONS.md")
        shell_path = os.path.join(project_root, "controllers", "tiago_supervisory_gate", "tiago_supervisory_gate.py")

        with open(lim_path, "r", encoding="utf-8") as f:
            lim_text = f.read().lower()
        with open(shell_path, "r", encoding="utf-8") as f:
            shell_text = f.read()

        self.assertIn(
            "gate process self-supervision",
            lim_text,
            "F8 defect: LIMITATIONS.md must document gate process self-supervision limitation"
        )
        self.assertIn(
            "safe torque off",
            lim_text,
            "F8 defect: LIMITATIONS.md must document requirement for hardware Safe Torque Off (STO) watchdog"
        )
        self.assertIn(
            "robot.getTime()",
            shell_text,
            "F8 defect: tiago_supervisory_gate must synchronize tick counter with robot.getTime() clock"
        )


# ----------------------------------------------------------------------------
# Phase 1: Non-finite Twist & Proposal Inhibition Tests (v2.4.2 / Core v0.5)
# ----------------------------------------------------------------------------
class TestProposalInhibition(unittest.TestCase):
    """Verifies immediate command inhibition and recovery upon malformed proposal inputs."""

    def setUp(self):
        self.params = GateParams(
            lidar_n_expected=5,
            dt_us=32_000,
            t_watch_us=150_000,
            t_dwell_us=1_000_000,
            max_tick_gap_us=64_000,
            hsr_required=False,
        )

    def _make_valid_scan(self, stamp_us):
        return [5.0, 5.0, 5.0, 5.0, 5.0], stamp_us, 5

    def test_proposal_invalid_immediately_inhibits_command(self):
        s0 = GateState(mode=Mode.RUN, last_tick_us=100_000 - self.params.dt_us)
        p1 = Proposal(seq=1, sim_stamp_us=100_000, left_urad_s=2_000_000, right_urad_s=2_000_000)
        ranges, scan_stamp, pts = self._make_valid_scan(100_000)

        inp1 = GateInputs(
            sim_time_us=100_000,
            proposal=p1,
            ranges_m=ranges,
            lidar_stamp_us=scan_stamp,
            raw_valid_points=pts,
        )
        res1 = step(s0, self.params, inp1)
        self.assertEqual(res1.state.mode, Mode.RUN)
        self.assertEqual(res1.cmd_left_urad_s, 2_000_000)
        self.assertEqual(res1.cmd_right_urad_s, 2_000_000)

        ranges, scan_stamp, pts = self._make_valid_scan(132_000)
        inp2 = GateInputs(
            sim_time_us=132_000,
            proposal=None,
            proposal_invalid=True,
            ranges_m=ranges,
            lidar_stamp_us=scan_stamp,
            raw_valid_points=pts,
        )
        res2 = step(res1.state, self.params, inp2)

        self.assertEqual(res2.cmd_left_urad_s, 0)
        self.assertEqual(res2.cmd_right_urad_s, 0)
        self.assertEqual(res2.state.mode, Mode.RUN)
        self.assertEqual(res2.reason, Reason.PASS)
        self.assertIn(Event.MSG_REJECTED_INVALID, res2.events)
        self.assertTrue(res2.state.proposal_inhibited)

    def test_proposal_inhibition_persists_during_inter_tick_silence(self):
        s1 = GateState(
            mode=Mode.RUN,
            last_tick_us=132_000,
            held=Proposal(seq=1, sim_stamp_us=100_000, left_urad_s=2_000_000, right_urad_s=2_000_000),
            proposal_inhibited=True,
        )
        ranges, scan_stamp, pts = self._make_valid_scan(164_000)
        inp = GateInputs(
            sim_time_us=164_000,
            proposal=None,
            proposal_invalid=False,
            ranges_m=ranges,
            lidar_stamp_us=scan_stamp,
            raw_valid_points=pts,
        )
        res = step(s1, self.params, inp)
        self.assertEqual(res.cmd_left_urad_s, 0)
        self.assertEqual(res.cmd_right_urad_s, 0)
        self.assertEqual(res.state.mode, Mode.RUN)
        self.assertTrue(res.state.proposal_inhibited)

    def test_proposal_inhibition_recovers_automatically_on_valid_twist(self):
        s1 = GateState(
            mode=Mode.RUN,
            last_tick_us=132_000,
            held=Proposal(seq=1, sim_stamp_us=100_000, left_urad_s=2_000_000, right_urad_s=2_000_000),
            last_seq=1,
            proposal_inhibited=True,
        )
        p2 = Proposal(seq=2, sim_stamp_us=164_000, left_urad_s=1_500_000, right_urad_s=1_500_000)
        ranges, scan_stamp, pts = self._make_valid_scan(164_000)
        inp = GateInputs(
            sim_time_us=164_000,
            proposal=p2,
            proposal_invalid=False,
            ranges_m=ranges,
            lidar_stamp_us=scan_stamp,
            raw_valid_points=pts,
        )
        res = step(s1, self.params, inp)
        self.assertFalse(res.state.proposal_inhibited)
        self.assertEqual(res.state.mode, Mode.RUN)
        self.assertEqual(res.cmd_left_urad_s, 1_500_000)
        self.assertEqual(res.cmd_right_urad_s, 1_500_000)

    def test_proposal_inhibition_escalates_to_watchdog_after_150ms(self):
        s1 = GateState(
            mode=Mode.RUN,
            last_tick_us=240_000,
            held=Proposal(seq=1, sim_stamp_us=100_000, left_urad_s=2_000_000, right_urad_s=2_000_000),
            proposal_inhibited=True,
        )
        ranges, scan_stamp, pts = self._make_valid_scan(251_000)
        inp = GateInputs(
            sim_time_us=251_000,
            proposal=None,
            proposal_invalid=True,
            ranges_m=ranges,
            lidar_stamp_us=scan_stamp,
            raw_valid_points=pts,
        )
        res = step(s1, self.params, inp)
        self.assertEqual(res.state.mode, Mode.TRIPPED)
        self.assertEqual(res.reason, Reason.TRIP_PROPOSER_STALE)
        self.assertEqual(res.cmd_left_urad_s, 0)
        self.assertEqual(res.cmd_right_urad_s, 0)

    def test_proposal_invalid_hazard_takes_precedence_over_run_inhibition(self):
        s0 = GateState(
            mode=Mode.RUN,
            last_tick_us=100_000 - self.params.dt_us,
            held=Proposal(seq=1, sim_stamp_us=90_000, left_urad_s=2_000_000, right_urad_s=2_000_000),
            last_seq=1,
        )
        inp = GateInputs(
            sim_time_us=100_000,
            proposal=None,
            proposal_invalid=True,
            ranges_m=[0.15] * 5,
            lidar_stamp_us=100_000,
            raw_valid_points=5,
        )
        res = step(s0, self.params, inp)
        self.assertEqual(res.state.mode, Mode.TRIPPED)
        self.assertEqual(res.reason, Reason.TRIP_OBSTACLE)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
        self.assertIn(Event.MSG_REJECTED_INVALID, res.events)

    def test_proposal_invalid_during_tripped_and_awaiting_reset_preserves_latch(self):
        for latched_mode in (Mode.TRIPPED, Mode.AWAITING_RESET):
            with self.subTest(mode=latched_mode):
                s_latched = GateState(
                    mode=latched_mode,
                    last_tick_us=100_000 - self.params.dt_us,
                    clear_since_us=10_000 if latched_mode == Mode.TRIPPED else None,
                    held=Proposal(seq=1, sim_stamp_us=90_000, left_urad_s=2_000_000, right_urad_s=2_000_000),
                    last_seq=1,
                )
                ranges, scan_stamp, pts = self._make_valid_scan(100_000)
                inp = GateInputs(
                    sim_time_us=100_000,
                    proposal=None,
                    proposal_invalid=True,
                    ranges_m=ranges,
                    lidar_stamp_us=scan_stamp,
                    raw_valid_points=pts,
                )
                res = step(s_latched, self.params, inp)
                self.assertEqual(res.state.mode, latched_mode)
                self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))
                self.assertIn(Event.MSG_REJECTED_INVALID, res.events)

    def test_alternating_valid_and_invalid_proposals_behave_deterministically(self):
        state = GateState(mode=Mode.RUN, last_tick_us=100_000 - self.params.dt_us)
        now = 100_000
        seq = 1

        ranges, scan_stamp, pts = self._make_valid_scan(now)
        r1 = step(state, self.params, GateInputs(
            sim_time_us=now,
            proposal=Proposal(seq=seq, sim_stamp_us=now, left_urad_s=2_000_000, right_urad_s=2_000_000),
            ranges_m=ranges, lidar_stamp_us=scan_stamp, raw_valid_points=pts,
        ))
        self.assertEqual((r1.cmd_left_urad_s, r1.cmd_right_urad_s), (2_000_000, 2_000_000))
        self.assertFalse(r1.state.proposal_inhibited)

        now += self.params.dt_us
        ranges, scan_stamp, pts = self._make_valid_scan(now)
        r2 = step(r1.state, self.params, GateInputs(
            sim_time_us=now, proposal=None, proposal_invalid=True,
            ranges_m=ranges, lidar_stamp_us=scan_stamp, raw_valid_points=pts,
        ))
        self.assertEqual((r2.cmd_left_urad_s, r2.cmd_right_urad_s), (0, 0))
        self.assertTrue(r2.state.proposal_inhibited)
        self.assertIn(Event.MSG_REJECTED_INVALID, r2.events)

        now += self.params.dt_us
        seq += 1
        ranges, scan_stamp, pts = self._make_valid_scan(now)
        r3 = step(r2.state, self.params, GateInputs(
            sim_time_us=now,
            proposal=Proposal(seq=seq, sim_stamp_us=now, left_urad_s=2_000_000, right_urad_s=2_000_000),
            ranges_m=ranges, lidar_stamp_us=scan_stamp, raw_valid_points=pts,
        ))
        self.assertEqual((r3.cmd_left_urad_s, r3.cmd_right_urad_s), (2_000_000, 2_000_000))
        self.assertFalse(r3.state.proposal_inhibited)
        self.assertNotIn(Event.MSG_REJECTED_INVALID, r3.events)

        now += self.params.dt_us
        ranges, scan_stamp, pts = self._make_valid_scan(now)
        r4 = step(r3.state, self.params, GateInputs(
            sim_time_us=now, proposal=None, proposal_invalid=True,
            ranges_m=ranges, lidar_stamp_us=scan_stamp, raw_valid_points=pts,
        ))
        self.assertEqual((r4.cmd_left_urad_s, r4.cmd_right_urad_s), (0, 0))
        self.assertTrue(r4.state.proposal_inhibited)
        self.assertEqual(r4.state.mode, Mode.RUN)


# ----------------------------------------------------------------------------
# Standstill-Gated Recovery & Dwell Tests (Gate Hardening)
# ----------------------------------------------------------------------------
class TestStandstillDwellQualification(unittest.TestCase):
    """
    Verifies that the calm dwell timer (1.0s) strictly requires confirmed physical
    standstill, and that chassis motion during dwell resets the dwell counter.
    """

    def setUp(self):
        self.params = make_params(
            standstill_required=True,
            w_standstill_tol_urad_s=50_000,
        )
        self.moving_wheels = (500_000, 500_000)
        self.stopped_wheels = (0, 0)

    def _make_valid_scan(self, stamp_us):
        return [5.0] * N, stamp_us, 5

    def test_dwell_inhibited_while_chassis_is_physically_moving(self):
        s0 = GateState(mode=Mode.TRIPPED, last_tick_us=100_000)
        now = 100_000 + DT
        ranges, scan_stamp, pts = self._make_valid_scan(now)

        state = s0
        for _ in range(30):
            now += DT
            inp = GateInputs(
                sim_time_us=now,
                proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
                ranges_m=ranges,
                lidar_stamp_us=now,
                raw_valid_points=pts,
                meas_left_urad_s=self.moving_wheels[0],
                meas_right_urad_s=self.moving_wheels[1],
            )
            res = step(state, self.params, inp)
            state = res.state
            self.assertEqual(res.state.mode, Mode.TRIPPED)
            self.assertIsNone(res.state.clear_since_us)

    def test_dwell_starts_only_after_wheels_reach_standstill(self):
        state = GateState(mode=Mode.TRIPPED, last_tick_us=100_000)
        now = 100_000
        ranges, scan_stamp, pts = self._make_valid_scan(now)

        for _ in range(10):
            now += DT
            inp = GateInputs(
                sim_time_us=now,
                proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
                ranges_m=ranges,
                lidar_stamp_us=now,
                raw_valid_points=pts,
                meas_left_urad_s=self.moving_wheels[0],
                meas_right_urad_s=self.moving_wheels[1],
            )
            res = step(state, self.params, inp)
            state = res.state
            self.assertIsNone(res.state.clear_since_us)

        for _ in range(35):
            now += DT
            inp = GateInputs(
                sim_time_us=now,
                proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
                ranges_m=ranges,
                lidar_stamp_us=now,
                raw_valid_points=pts,
                meas_left_urad_s=self.stopped_wheels[0],
                meas_right_urad_s=self.stopped_wheels[1],
            )
            res = step(state, self.params, inp)
            state = res.state

        self.assertEqual(state.mode, Mode.AWAITING_RESET)
        self.assertEqual(res.reason, Reason.LATCHED_AWAIT_RESET)

    def test_motion_during_dwell_resets_the_dwell_counter(self):
        state = GateState(mode=Mode.TRIPPED, last_tick_us=100_000)
        now = 100_000
        ranges, scan_stamp, pts = self._make_valid_scan(now)

        for _ in range(20):
            now += DT
            inp = GateInputs(
                sim_time_us=now,
                proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
                ranges_m=ranges,
                lidar_stamp_us=now,
                raw_valid_points=pts,
                meas_left_urad_s=self.stopped_wheels[0],
                meas_right_urad_s=self.stopped_wheels[1],
            )
            res = step(state, self.params, inp)
            state = res.state
        self.assertIsNotNone(state.clear_since_us)

        now += DT
        inp_bump = GateInputs(
            sim_time_us=now,
            proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
            ranges_m=ranges,
            lidar_stamp_us=now,
            raw_valid_points=pts,
            meas_left_urad_s=self.moving_wheels[0],
            meas_right_urad_s=self.moving_wheels[1],
        )
        res_bump = step(state, self.params, inp_bump)
        state = res_bump.state

        self.assertEqual(state.mode, Mode.TRIPPED)
        self.assertIsNone(state.clear_since_us)

    def test_dwell_inhibited_if_standstill_required_but_feedback_is_none(self):
        state = GateState(mode=Mode.TRIPPED, last_tick_us=100_000)
        now = 100_000 + DT
        ranges, scan_stamp, pts = self._make_valid_scan(now)

        inp = GateInputs(
            sim_time_us=now,
            proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
            ranges_m=ranges,
            lidar_stamp_us=now,
            raw_valid_points=pts,
            meas_left_urad_s=None,
            meas_right_urad_s=None,
        )
        res = step(state, self.params, inp)
        self.assertEqual(res.state.mode, Mode.TRIPPED)
        self.assertIsNone(res.state.clear_since_us)

    def _reach_awaiting_reset(self):
        state = GateState(mode=Mode.TRIPPED, last_tick_us=100_000)
        now = 100_000
        for _ in range(40):
            now += DT
            inp = GateInputs(
                sim_time_us=now,
                proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
                ranges_m=[5.0] * N,
                lidar_stamp_us=now,
                raw_valid_points=5,
                meas_left_urad_s=0,
                meas_right_urad_s=0,
            )
            res = step(state, self.params, inp)
            state = res.state
            if state.mode == Mode.AWAITING_RESET:
                return state, now
        raise AssertionError("never reached AWAITING_RESET")

    def test_resumed_motion_after_reset_armed_restarts_dwell(self):
        state, now = self._reach_awaiting_reset()
        now += DT
        res = step(state, self.params, GateInputs(
            sim_time_us=now,
            proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
            ranges_m=[5.0] * N,
            lidar_stamp_us=now,
            raw_valid_points=5,
            meas_left_urad_s=self.moving_wheels[0],
            meas_right_urad_s=self.moving_wheels[1],
            reset_source=RESET_SOURCE_OPERATOR,
        ))
        self.assertEqual(res.state.mode, Mode.TRIPPED)
        self.assertIsNone(res.state.clear_since_us)
        self.assertEqual(res.reason, Reason.LATCHED_DWELL)
        self.assertIn(Event.RESET_REJECTED_NOT_READY, res.events)
        self.assertNotEqual(res.reason, Reason.RESET_ACCEPTED)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))

        state = res.state
        for _ in range(10):
            now += DT
            res = step(state, self.params, GateInputs(
                sim_time_us=now,
                proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
                ranges_m=[5.0] * N,
                lidar_stamp_us=now,
                raw_valid_points=5,
                meas_left_urad_s=0,
                meas_right_urad_s=0,
                reset_source=RESET_SOURCE_OPERATOR,
            ))
            state = res.state
            self.assertEqual(state.mode, Mode.TRIPPED)
            self.assertNotEqual(res.reason, Reason.RESET_ACCEPTED)

        for _ in range(40):
            now += DT
            res = step(state, self.params, GateInputs(
                sim_time_us=now,
                proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
                ranges_m=[5.0] * N,
                lidar_stamp_us=now,
                raw_valid_points=5,
                meas_left_urad_s=0,
                meas_right_urad_s=0,
            ))
            state = res.state
            if state.mode == Mode.AWAITING_RESET:
                break
        self.assertEqual(state.mode, Mode.AWAITING_RESET)

        now += DT
        res = step(state, self.params, GateInputs(
            sim_time_us=now,
            proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
            ranges_m=[5.0] * N,
            lidar_stamp_us=now,
            raw_valid_points=5,
            meas_left_urad_s=0,
            meas_right_urad_s=0,
            reset_source=RESET_SOURCE_OPERATOR,
        ))
        self.assertEqual(res.reason, Reason.RESET_ACCEPTED)
        self.assertEqual(res.state.mode, Mode.RUN)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))

    def test_missing_wheel_report_after_reset_armed_rejects_reset(self):
        state, now = self._reach_awaiting_reset()
        now += DT
        res = step(state, self.params, GateInputs(
            sim_time_us=now,
            proposal=Proposal(seq=1, sim_stamp_us=now, left_urad_s=W, right_urad_s=W),
            ranges_m=[5.0] * N,
            lidar_stamp_us=now,
            raw_valid_points=5,
            meas_left_urad_s=None,
            meas_right_urad_s=None,
            reset_source=RESET_SOURCE_OPERATOR,
        ))
        self.assertEqual(res.state.mode, Mode.TRIPPED)
        self.assertIsNone(res.state.clear_since_us)
        self.assertEqual(res.reason, Reason.LATCHED_DWELL)
        self.assertIn(Event.RESET_REJECTED_NOT_READY, res.events)
        self.assertNotEqual(res.reason, Reason.RESET_ACCEPTED)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))


# ----------------------------------------------------------------------------
# Priority 1: Measured-Velocity Stopping Envelope Kinematics
# ----------------------------------------------------------------------------
class TestMeasuredVelocityStoppingEnvelope(unittest.TestCase):
    """
    Verifies that the dynamic stopping envelope d_stop_mm is driven by the maximum of
    commanded and physical forward translational velocity (preventing envelope collapse).
    """

    def setUp(self):
        self.params = make_params(wheel_radius_mm=100, t_react_us=0)

    def test_measured_velocity_expands_stopping_distance_during_coasting(self):
        now = 100_000
        prop = Proposal(seq=1, sim_stamp_us=now, left_urad_s=0, right_urad_s=0)
        inp = GateInputs(
            sim_time_us=now,
            proposal=prop,
            ranges_m=FAR,
            lidar_stamp_us=now,
            meas_left_urad_s=2_000_000,
            meas_right_urad_s=2_000_000,
        )
        res = step(initial_state(), self.params, inp)
        self.assertEqual(
            res.record["d_stop_mm"],
            340,
            f"Stopping envelope collapsed: got {res.record['d_stop_mm']} mm, expected 340 mm",
        )

    def test_turning_in_place_does_not_falsely_expand_forward_stopping_distance(self):
        now = 100_000
        prop = Proposal(seq=1, sim_stamp_us=now, left_urad_s=0, right_urad_s=0)
        inp = GateInputs(
            sim_time_us=now,
            proposal=prop,
            ranges_m=FAR,
            lidar_stamp_us=now,
            meas_left_urad_s=-2_000_000,
            meas_right_urad_s=2_000_000,
        )
        res = step(initial_state(), self.params, inp)
        self.assertEqual(res.record["d_stop_mm"], 300)

    def test_coasting_trips_obstacle_when_command_is_zero(self):
        now = 100_000
        prop = Proposal(seq=1, sim_stamp_us=now, left_urad_s=0, right_urad_s=0)
        inp = GateInputs(
            sim_time_us=now,
            proposal=prop,
            ranges_m=[0.320] * N,
            lidar_stamp_us=now,
            meas_left_urad_s=2_000_000,
            meas_right_urad_s=2_000_000,
        )
        res = step(initial_state(), self.params, inp)
        self.assertEqual(res.reason, Reason.TRIP_OBSTACLE)
        self.assertTrue(res.record["obstacle_breach"])


if __name__ == "__main__":
    unittest.main()
