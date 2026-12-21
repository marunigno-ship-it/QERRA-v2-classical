# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""Unit and Gate-core co-simulation tests for ZeroLatchRelay (Phase 3b)."""
from __future__ import annotations

import math
import random
import unittest
from typing import Optional, Tuple

from gate.gate_config import get_live_gate_params
from gate.gate_core import (
    GateInputs,
    Mode,
    Proposal,
    RESET_SOURCE_OPERATOR,
    Reason,
    initial_state,
    step,
)
from tests.nav2_simplex.idle_relay import ZeroLatchRelay, is_exact_zero_twist

ZERO_FRAME: Tuple[float, ...] = (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)


class TestZeroLatchRelay(unittest.TestCase):
    def test_is_exact_zero_twist(self) -> None:
        self.assertTrue(is_exact_zero_twist(0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
        self.assertTrue(is_exact_zero_twist(0, -0.0, 0, 0, 0, 0.0))
        self.assertFalse(is_exact_zero_twist(1e-6, 0.0, 0.0, 0.0, 0.0, 0.0))
        self.assertFalse(is_exact_zero_twist(0.0, 0.0, 0.0, 0.0, 0.0, -0.05))
        self.assertFalse(is_exact_zero_twist(0.0, 0.01, 0.0, 0.0, 0.0, 0.0))
        self.assertFalse(is_exact_zero_twist(math.nan, 0.0, 0.0, 0.0, 0.0, 0.0))
        self.assertFalse(is_exact_zero_twist(math.inf, 0.0, 0.0, 0.0, 0.0, 0.0))
        self.assertFalse(is_exact_zero_twist(False, 0.0, 0.0, 0.0, 0.0, 0.0))

    def test_invalid_fill_period_rejected(self) -> None:
        for bad in (0, -1, True, 30.0, "30"):
            with self.assertRaises(ValueError):
                ZeroLatchRelay(fill_period_ns=bad)  # type: ignore[arg-type]

    def test_startup_begins_in_zero_state_and_fills(self) -> None:
        relay = ZeroLatchRelay(fill_period_ns=30_000_000)
        self.assertTrue(relay.latched_zero)
        self.assertTrue(relay.on_timer(0))
        self.assertFalse(relay.on_timer(20_000_000))
        self.assertTrue(relay.on_timer(30_000_000))
        self.assertEqual(relay.zeros_filled, 2)

    def test_nonzero_cancels_fill_until_genuine_zero(self) -> None:
        relay = ZeroLatchRelay(fill_period_ns=30_000_000)
        self.assertTrue(relay.on_timer(0))

        self.assertTrue(relay.on_input(10_000_000, 0.20, 0.0, 0.0, 0.0, 0.0, 0.0))
        self.assertFalse(relay.latched_zero)
        for t in (40_000_000, 100_000_000, 500_000_000):
            self.assertFalse(relay.on_timer(t))

        self.assertTrue(relay.on_input(510_000_000, math.nan, 0.0, 0.0, 0.0, 0.0, 0.0))
        self.assertFalse(relay.latched_zero)
        self.assertFalse(relay.on_timer(600_000_000))

        self.assertTrue(relay.on_input(610_000_000, *ZERO_FRAME))
        self.assertTrue(relay.latched_zero)
        self.assertFalse(relay.on_timer(620_000_000))
        self.assertTrue(relay.on_timer(640_000_000))

    def test_backward_clock_does_not_fill(self) -> None:
        relay = ZeroLatchRelay(fill_period_ns=30_000_000)
        self.assertTrue(relay.on_timer(100_000_000))
        self.assertFalse(relay.on_timer(90_000_000))

    def test_randomized_frame_sequences_preserve_invariants(self) -> None:
        rng = random.Random(20261218)
        for _trial in range(500):
            relay = ZeroLatchRelay(fill_period_ns=30_000_000)
            now_ns = 0
            last_input_was_exact_zero = True
            prev_forwarded = relay.frames_forwarded
            prev_filled = relay.zeros_filled

            for _step in range(40):
                now_ns += rng.randint(5_000_000, 50_000_000)
                if rng.random() < 0.45:
                    choice = rng.random()
                    if choice < 0.35:
                        frame = ZERO_FRAME
                    elif choice < 0.85:
                        frame = (
                            round(rng.uniform(-0.3, 0.3), 4),
                            0.0,
                            0.0,
                            0.0,
                            0.0,
                            round(rng.uniform(-1.0, 1.0), 4),
                        )
                    else:
                        frame = (math.nan, 0.0, 0.0, 0.0, 0.0, 0.0)
                    self.assertTrue(relay.on_input(now_ns, *frame))
                    self.assertEqual(relay.frames_forwarded, prev_forwarded + 1)
                    prev_forwarded = relay.frames_forwarded
                    last_input_was_exact_zero = is_exact_zero_twist(*frame)
                    self.assertEqual(relay.latched_zero, last_input_was_exact_zero)
                else:
                    emitted = relay.on_timer(now_ns)
                    if emitted:
                        self.assertTrue(
                            last_input_was_exact_zero,
                            "Relay filled a zero while last real input was nonzero/invalid!",
                        )
                        self.assertEqual(relay.zeros_filled, prev_filled + 1)
                        prev_filled = relay.zeros_filled
                    else:
                        self.assertEqual(relay.zeros_filled, prev_filled)

    def test_gate_core_cosim_idle_safe_and_mid_motion_freeze_trips(self) -> None:
        params = get_live_gate_params(lidar_n_expected=10, t_react_us=96_000)
        state = initial_state()
        relay = ZeroLatchRelay(fill_period_ns=30_000_000)
        ranges = [3.0] * 10
        seq = 0
        t_us = 0

        def tick(incoming_lr: Optional[Tuple[int, int]], reset_src: Optional[str] = None):
            nonlocal state, seq, t_us
            t_us += 32_000
            now_ns = t_us * 1_000
            prop = None
            if incoming_lr is not None:
                l_urad, r_urad = incoming_lr
                lin_x = (l_urad + r_urad) / 2_000_000.0
                ang_z = (r_urad - l_urad) / 1_000_000.0
                relay.on_input(now_ns, lin_x, 0.0, 0.0, 0.0, 0.0, ang_z)
                seq += 1
                prop = Proposal(seq=seq, sim_stamp_us=t_us, left_urad_s=l_urad, right_urad_s=r_urad, session_id=1)
            elif relay.on_timer(now_ns):
                seq += 1
                prop = Proposal(seq=seq, sim_stamp_us=t_us, left_urad_s=0, right_urad_s=0, session_id=1)

            res = step(
                state,
                params,
                GateInputs(
                    sim_time_us=t_us,
                    proposal=prop,
                    ranges_m=ranges,
                    lidar_stamp_us=t_us,
                    raw_valid_points=10,
                    reset_source=reset_src,
                ),
            )
            state = res.state
            return res

        for _ in range(50):
            tick(None)
            if state.mode == Mode.AWAITING_RESET:
                break
        self.assertEqual(state.mode, Mode.AWAITING_RESET)
        tick(None, reset_src=RESET_SOURCE_OPERATOR)
        self.assertEqual(state.mode, Mode.RUN)

        for _ in range(10):
            res = tick((2_000_000, 2_000_000))
            self.assertEqual(res.state.mode, Mode.RUN)
            self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (2_000_000, 2_000_000))

        res = tick((0, 0))
        self.assertEqual(res.state.mode, Mode.RUN)
        self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))

        for _ in range(94):
            res = tick(None)
            self.assertEqual(res.state.mode, Mode.RUN)
            self.assertEqual((res.cmd_left_urad_s, res.cmd_right_urad_s), (0, 0))

        res = tick((2_000_000, 2_000_000))
        self.assertEqual(res.state.mode, Mode.RUN)

        tripped = None
        for _ in range(10):
            res = tick(None)
            if res.state.mode == Mode.TRIPPED:
                tripped = res
                break
        self.assertIsNotNone(tripped)
        assert tripped is not None
        self.assertEqual(tripped.reason, Reason.TRIP_PROPOSER_STALE)
        self.assertEqual((tripped.cmd_left_urad_s, tripped.cmd_right_urad_s), (0, 0))


if __name__ == "__main__":
    unittest.main()
