# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
QERRA Supervisory Gate -- pure-function core (SAFETY_CONCEPT.md v0.2).

    step(state, params, inputs) -> StepResult

Rules this module follows (see SAFETY_CONCEPT.md):
  AR-2  A proposal can only be clamped DOWN into the gate envelope, never raised.
  AR-3  Parameters live in an immutable GateParams. No input can change them.
  AR-7  Lidar data is validated before use. Invalid data is a trip, never a default.
  AR-8  This module is a pure function. No sockets, no files, no Webots, no clock,
        no randomness. Time arrives as `inputs.sim_time_us`. It uses strictly the
        Python standard library with zero external dependencies.
  AR-9  Obstacle hazard evaluation is a deterministic stopping envelope check:
        hazard = (min_range <= d_stop).
        The latch, dwell, and reset logic below enforces fail-closed recovery.

Units are integers everywhere that is logged:
  time        microseconds (sim time)
  wheel speed micro-radians per second (urad/s)
  distance    millimetres
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from enum import Enum
from typing import Any, Optional, Sequence, Tuple

GATE_CORE_VERSION = "0.7"

# Reset sources. Only the exact string "operator" is ever accepted (AR-4).
RESET_SOURCE_OPERATOR = "operator"
RESET_SOURCE_PROPOSER = "proposer"

# Clamp causes (Choice B: accompanies Event.CLAMPED; None whenever CLAMPED is not emitted).
CLAMP_CAUSE_AR2_REVERSE = "ar2_reverse"
CLAMP_CAUSE_W_MAX_SPEED = "w_max_speed"

# Sanity bound for proposal wheel speeds before clamping (urad/s).
_WHEEL_SANITY_LIMIT = 10 ** 12


class Mode(str, Enum):
    RUN = "RUN"
    TRIPPED = "TRIPPED"
    AWAITING_RESET = "AWAITING_RESET"


class Reason:
    """Primary reason for this tick's decision (one value per tick)."""
    PASS = "PASS"
    TRIP_OBSTACLE = "TRIP_OBSTACLE"
    TRIP_PROPOSER_DEAD = "TRIP_PROPOSER_DEAD"      # no valid proposal ever accepted
    TRIP_PROPOSER_STALE = "TRIP_PROPOSER_STALE"    # newest proposal age >= T_watch
    TRIP_SENSOR_INVALID = "TRIP_SENSOR_INVALID"
    TRIP_HSR_CRITICAL = "TRIP_HSR_CRITICAL"        # acute physical distress / hazard reflex
    TRIP_HSR_INVALID = "TRIP_HSR_INVALID"          # missing or corrupted HSR telemetry
    TRIP_HSR_STALE = "TRIP_HSR_STALE"              # HSR heartbeat age >= t_hsr_stale
    TRIP_LOG_FAILURE = "TRIP_LOG_FAILURE"
    TRIP_CLOCK_ANOMALY = "TRIP_CLOCK_ANOMALY"      # sim time did not strictly increase
    TRIP_TICK_OVERRUN = "TRIP_TICK_OVERRUN"        # elapsed time between RUN ticks > max_run_tick_gap_us
    LATCHED_DWELL = "LATCHED_DWELL"                # tripped, waiting for T_dwell of continuous clear
    LATCHED_AWAIT_RESET = "LATCHED_AWAIT_RESET"    # dwell done, waiting for operator reset
    RESET_ACCEPTED = "RESET_ACCEPTED"


class Event:
    """Secondary events on this tick (zero or more)."""
    MSG_REJECTED_INVALID = "MSG_REJECTED_INVALID"
    MSG_REJECTED_SEQ = "MSG_REJECTED_SEQ"
    MSG_REJECTED_FUTURE = "MSG_REJECTED_FUTURE"
    RESET_REJECTED_CHANNEL = "RESET_REJECTED_CHANNEL"
    RESET_REJECTED_HAZARD = "RESET_REJECTED_HAZARD"
    RESET_REJECTED_NOT_READY = "RESET_REJECTED_NOT_READY"
    RESET_IGNORED_RUN = "RESET_IGNORED_RUN"
    CLAMPED = "CLAMPED"


# ----------------------------------------------------------------------------
# Parameters (AR-3: immutable)
# ----------------------------------------------------------------------------
@dataclass(frozen=True, kw_only=True)
class GateParams:
    # REQUIRED: number of lidar samples in the forward cone the shell must pass.
    lidar_n_expected: int

    dt_us: int = 32_000                 # Webots basicTimeStep (32 ms)
    t_watch_us: int = 150_000           # proposer freshness limit (150 ms, accommodating Windows thread jitter)
    proposer_period_us: int = 33_000    # proposer send period; <= t_watch/3
    lidar_period_us: int = 32_000       # Hokuyo sampling period matching dt
    t_stale_us: int = 96_000            # lidar freshness limit (3 * dt)
    t_dwell_us: int = 1_000_000         # continuous-clear time before reset is possible (1.0 s)
    max_tick_gap_us: int = 64_000       # gap between ticks that still counts as continuous
    max_run_tick_gap_us: int = 0        # >0 trips Mode.RUN if gap since previous tick exceeds limit (0 = disabled)

    wheel_radius_mm: int = 98           # TIAGo base wheel radius (98 mm)
    w_min_urad_s: int = 0               # no reverse (no rear sensor)
    w_max_urad_s: int = 3_000_000       # envelope cap: 3.0 rad/s per wheel
    a_design_mmps2: int = 500           # design deceleration: 500 mm/s² (0.5 m/s²)
    margin_mm: int = 300                # safety standoff margin: 300 mm
    min_raw_lidar_returns: int = 5      # minimum valid raw returns required for sensor liveness
    t_react_us: int = 0                 # reaction time allowance; defaults to 0 for backward-compatibility (F4)
    hsr_required: bool = False          # False = legacy/Demo 8 mode; True = fail-closed if HSR missing (Demo 9)
    t_hsr_stale_us: int = 96_000        # HSR freshness limit (3 * dt = 96 ms)

    # Standstill Gating Parameters
    standstill_required: bool = False   # False = legacy/open-loop mode; True = requires confirmed standstill for dwell
    w_standstill_tol_urad_s: int = 50_000  # Standstill wheel speed tolerance: 0.05 rad/s (~4.9 mm/s on 98mm wheel)

    def __post_init__(self) -> None:
        for name in (
            "lidar_n_expected", "dt_us", "t_watch_us", "proposer_period_us",
            "lidar_period_us", "t_stale_us", "t_dwell_us", "max_tick_gap_us",
            "wheel_radius_mm", "w_max_urad_s", "a_design_mmps2", "t_hsr_stale_us",
        ):
            value = getattr(self, name)
            if not _is_int(value) or value <= 0:
                raise ValueError(f"GateParams.{name} must be a positive int, got {value!r}")
        for name in (
            "w_min_urad_s", "margin_mm", "min_raw_lidar_returns",
            "t_react_us", "w_standstill_tol_urad_s", "max_run_tick_gap_us",
        ):
            value = getattr(self, name)
            if not _is_int(value) or value < 0:
                raise ValueError(f"GateParams.{name} must be a non-negative int, got {value!r}")
        if not isinstance(self.hsr_required, bool):
            raise ValueError(f"GateParams.hsr_required must be a bool, got {self.hsr_required!r}")
        if not isinstance(self.standstill_required, bool):
            raise ValueError(f"GateParams.standstill_required must be a bool, got {self.standstill_required!r}")
        if self.w_min_urad_s > self.w_max_urad_s:
            raise ValueError("GateParams: w_min_urad_s must be <= w_max_urad_s")
        if self.t_stale_us < 2 * self.lidar_period_us + self.dt_us:
            raise ValueError("GateParams: t_stale_us must be >= 2*lidar_period_us + dt_us")
        if 3 * self.proposer_period_us > self.t_watch_us:
            raise ValueError("GateParams: proposer_period_us must be <= t_watch_us/3")
        if self.max_run_tick_gap_us > 0 and self.max_run_tick_gap_us < 2 * self.dt_us:
            raise ValueError("GateParams: max_run_tick_gap_us must be 0 or >= 2*dt_us")


# ----------------------------------------------------------------------------
# Inputs, state, outputs
# ----------------------------------------------------------------------------
@dataclass(frozen=True)
class Proposal:
    """A velocity proposal from the untrusted proposer (already parsed by the shell)."""
    seq: int
    sim_stamp_us: int       # sim time of the gate snapshot the proposal was computed from
    left_urad_s: int
    right_urad_s: int
    session_id: int = 0     # process incarnation ID across restarts (F3 fix)


@dataclass(frozen=True)
class GateInputs:
    sim_time_us: int
    proposal: Optional[Proposal] = None            # newest candidate drained this tick (or None)
    ranges_m: Optional[Sequence[float]] = None     # forward-cone lidar ranges in metres
    lidar_stamp_us: Optional[int] = None           # sim time at which the scan was taken
    reset_source: Optional[str] = None             # None, "operator" or "proposer"
    log_write_failed: bool = False                 # shell reports a failed log write (R-10)
    raw_valid_points: Optional[int] = None         # count of valid finite returns across raw scan
    hsr_status: Optional[str] = None               # "CLEAR", "MONITOR", "CRITICAL", or None
    hsr_stamp_us: Optional[int] = None             # sim time at which HSR status was evaluated
    proposal_invalid: bool = False                 # True if an invalid/non-finite Twist was received
    meas_left_urad_s: Optional[int] = None         # Measured left wheel speed in urad/s
    meas_right_urad_s: Optional[int] = None        # Measured right wheel speed in urad/s


@dataclass(frozen=True)
class GateState:
    mode: Mode = Mode.TRIPPED                      # fail-closed start
    last_tick_us: Optional[int] = None
    clear_since_us: Optional[int] = None
    held: Optional[Proposal] = None                # newest accepted proposal
    last_seq: int = -1                             # highest accepted sequence number
    last_cmd: Tuple[int, int] = (0, 0)
    last_session_id: int = -1                      # session ID of highest accepted proposal
    # Start of the current unbroken run of fresh, valid HSR "CLEAR" readings (C-7).
    # MONITOR, CRITICAL, invalid, stale or future-stamped HSR resets it to None.
    hsr_clear_since_us: Optional[int] = None
    proposal_inhibited: bool = False               # True if output is inhibited due to invalid proposal


@dataclass(frozen=True)
class StepResult:
    state: GateState
    cmd_left_urad_s: int
    cmd_right_urad_s: int
    reason: str
    events: Tuple[str, ...]
    record: dict                                    # log fields


def initial_state() -> GateState:
    return GateState()


# ----------------------------------------------------------------------------
# Small helpers
# ----------------------------------------------------------------------------
def _is_int(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _ceil_div(a: int, b: int) -> int:
    return -((-a) // b)


def wheel_to_mmps(params: GateParams, w_urad_s: int) -> int:
    """Wheel angular speed (urad/s) -> linear speed (mm/s), rounded up. Never negative."""
    if w_urad_s <= 0:
        return 0
    return _ceil_div(w_urad_s * params.wheel_radius_mm, 1_000_000)


def chassis_forward_mmps(
    params: GateParams, left_urad_s: Optional[int], right_urad_s: Optional[int]
) -> int:
    """
    Computes chassis forward translational speed (mm/s) from differential wheel speeds,
    rounded up. Zero or negative forward translation (e.g. pure yaw spin or reverse)
    evaluates to 0 mm/s. Fails safe to 0 if measurements are missing or invalid.
    """
    if left_urad_s is None or right_urad_s is None:
        return 0
    if not _is_int(left_urad_s) or not _is_int(right_urad_s):
        return 0
    w_sum = left_urad_s + right_urad_s
    if w_sum <= 0:
        return 0
    return _ceil_div(w_sum * params.wheel_radius_mm, 2_000_000)


def d_stop_mm(params: GateParams, v_mmps: int) -> int:
    """d_stop = ceil(v^2 / (2*a_design)) + ceil(v * t_react / 1e6) + margin, in integer millimetres."""
    v = max(0, v_mmps)
    braking_mm = _ceil_div(v * v, 2 * params.a_design_mmps2)
    react_mm = _ceil_div(v * params.t_react_us, 1_000_000) if params.t_react_us > 0 else 0
    return braking_mm + react_mm + params.margin_mm


def clamp_to_envelope(params: GateParams, left: int, right: int) -> Tuple[int, int]:
    """AR-2 / R-05: Option A symmetric zero on reverse; proportional integer scaling above w_max."""
    lo, hi = params.w_min_urad_s, params.w_max_urad_s
    if left < lo or right < lo:
        return (0, 0)
    peak = max(left, right)
    if peak > hi:
        scaled_left = (left * hi) // peak
        scaled_right = (right * hi) // peak
        if scaled_left < lo or scaled_right < lo:
            return (0, 0)
        return (scaled_left, scaled_right)
    return (left, right)


def is_at_standstill(params: GateParams, left: Optional[int], right: Optional[int]) -> bool:
    """Evaluates whether measured wheel speeds are confirmed within the standstill tolerance."""
    if left is None or right is None:
        return not params.standstill_required
    if not _is_int(left) or not _is_int(right):
        return False
    return (
        abs(left) <= params.w_standstill_tol_urad_s
        and abs(right) <= params.w_standstill_tol_urad_s
    )


def _validate_proposal(p) -> bool:
    if not isinstance(p, Proposal):
        return False
    for v in (p.seq, p.sim_stamp_us, p.left_urad_s, p.right_urad_s, p.session_id):
        if not _is_int(v):
            return False
    if p.seq < 0 or p.sim_stamp_us < 0 or p.session_id < 0:
        return False
    if abs(p.left_urad_s) > _WHEEL_SANITY_LIMIT or abs(p.right_urad_s) > _WHEEL_SANITY_LIMIT:
        return False
    return True


def _validate_lidar(params: GateParams, now: int, ranges_m, stamp_us, raw_valid_points: Optional[int] = None):
    """
    R-04 / D-6 / F1. Returns (ok, min_range_mm).
    min_range_mm is None when the scan is valid but contains no return (all +inf).
    """
    if ranges_m is None or stamp_us is None or not _is_int(stamp_us):
        return False, None
    if isinstance(ranges_m, (str, bytes)):
        return False, None
    try:
        n = len(ranges_m)
    except TypeError:
        return False, None
    if n != params.lidar_n_expected:
        return False, None
    age = now - stamp_us
    if age < 0 or age > params.t_stale_us:
        return False, None

    if raw_valid_points is not None:
        if not _is_int(raw_valid_points) or raw_valid_points < 0:
            return False, None

    smallest = math.inf
    finite_count = 0
    for x in ranges_m:
        if isinstance(x, bool) or not isinstance(x, (int, float)):
            return False, None
        if math.isnan(x) or x <= 0.0:
            return False, None
        if math.isfinite(x):
            finite_count += 1
            if x < smallest:
                smallest = x

    effective_raw = raw_valid_points if raw_valid_points is not None else finite_count
    if effective_raw < params.min_raw_lidar_returns:
        return False, None

    if math.isinf(smallest):
        return True, None
    return True, int(math.floor(smallest * 1000.0))


def _json_safe_val(x: Any) -> Any:
    """Converts NaNs, infinities, and arbitrary non-JSON types into compliant primitives."""
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return str(x)[:256]
    if math.isnan(x):
        return "nan"
    if math.isinf(x):
        return "+inf" if x > 0 else "-inf"
    return x


# ----------------------------------------------------------------------------
# The step function
# ----------------------------------------------------------------------------
def step(state: GateState, params: GateParams, inp: GateInputs) -> StepResult:
    """One gate evaluation. Pure: same (state, params, inp) always gives the same result."""
    now = inp.sim_time_us
    if not _is_int(now) or now < 0:
        raise TypeError(f"sim_time_us must be a non-negative int, got {now!r}")

    # strictly monotonic sim time (log requirement)
    if state.last_tick_us is not None and now <= state.last_tick_us:
        new_state = GateState(
            mode=Mode.TRIPPED, last_tick_us=now, clear_since_us=None,
            held=None, last_seq=state.last_seq, last_cmd=(0, 0),
            last_session_id=state.last_session_id,
            hsr_clear_since_us=None,
            proposal_inhibited=False,
        )
        record = _record(now, new_state.mode, Reason.TRIP_CLOCK_ANOMALY, (), None, None,
                         False, None, None, False, (0, 0), inp=inp, clamp_cause=None)
        return StepResult(new_state, 0, 0, Reason.TRIP_CLOCK_ANOMALY, (), record)

    events = []

    # 1. proposal acceptance (R-06 semantic checks, F3 session restart handling)
    held, last_seq, last_session_id = state.held, state.last_seq, state.last_session_id
    proposal_inhibited = state.proposal_inhibited
    cand = inp.proposal

    if inp.proposal_invalid:
        events.append(Event.MSG_REJECTED_INVALID)
        proposal_inhibited = True

    if cand is not None:
        held_is_live = held is not None and (now - held.sim_stamp_us) < params.t_watch_us
        if not _validate_proposal(cand):
            events.append(Event.MSG_REJECTED_INVALID)
            proposal_inhibited = True
        elif cand.sim_stamp_us > now:
            events.append(Event.MSG_REJECTED_FUTURE)
        elif not held_is_live and (now - cand.sim_stamp_us) < params.t_watch_us:
            held, last_seq, last_session_id = cand, cand.seq, cand.session_id
            proposal_inhibited = False
        elif cand.session_id < last_session_id:
            events.append(Event.MSG_REJECTED_SEQ)
        elif cand.session_id == last_session_id and cand.seq <= last_seq:
            events.append(Event.MSG_REJECTED_SEQ)
        else:
            held, last_seq, last_session_id = cand, cand.seq, cand.session_id
            proposal_inhibited = False

    # 2. clamp the newest accepted proposal into the envelope (AR-2, R-05)
    candidate_clamp_cause: Optional[str] = None
    if proposal_inhibited:
        clamped = (0, 0)
    elif held is not None and (held.left_urad_s < params.w_min_urad_s or held.right_urad_s < params.w_min_urad_s):
        clamped = (0, 0)
        candidate_clamp_cause = CLAMP_CAUSE_AR2_REVERSE
    elif held is not None:
        clamped = clamp_to_envelope(params, held.left_urad_s, held.right_urad_s)
        if clamped != (held.left_urad_s, held.right_urad_s):
            # Covers proportional scaling above w_max and scaling-induced zeroing if w_min > 0 (D4).
            candidate_clamp_cause = CLAMP_CAUSE_W_MAX_SPEED
    else:
        clamped = (0, 0)

    # 3. speed bound and stop distance (F4 reaction-time inclusion, measured-velocity envelope)
    v_cmd_mmps = max(
        wheel_to_mmps(params, max(state.last_cmd)),
        wheel_to_mmps(params, max(clamped)),
    )
    v_meas_mmps = chassis_forward_mmps(params, inp.meas_left_urad_s, inp.meas_right_urad_s)
    v_ref = max(v_cmd_mmps, v_meas_mmps)
    stop_mm = d_stop_mm(params, v_ref)

    # 4. lidar validity and obstacle hazard (R-01, R-04, AR-9, F1)
    lidar_ok, min_mm = _validate_lidar(params, now, inp.ranges_m, inp.lidar_stamp_us, inp.raw_valid_points)
    hazard = False
    if lidar_ok:
        hazard = min_mm is not None and min_mm <= stop_mm

    # 5. proposer freshness (R-02)
    age_us = None
    proposer_dead = held is None
    proposer_stale = False
    if held is not None:
        age_us = now - held.sim_stamp_us
        proposer_stale = age_us >= params.t_watch_us

    # 6. one primary trip reason, fixed priority
    hsr_age_us = None
    if inp.hsr_stamp_us is not None and _is_int(inp.hsr_stamp_us):
        hsr_age_us = now - inp.hsr_stamp_us

    run_tick_overrun = (
        state.mode == Mode.RUN
        and params.max_run_tick_gap_us > 0
        and state.last_tick_us is not None
        and (now - state.last_tick_us) > params.max_run_tick_gap_us
    )

    trip_reason = None
    if inp.log_write_failed:
        trip_reason = Reason.TRIP_LOG_FAILURE
    elif not lidar_ok:
        trip_reason = Reason.TRIP_SENSOR_INVALID
    elif hazard:
        trip_reason = Reason.TRIP_OBSTACLE
    elif params.hsr_required and (
        inp.hsr_status is None or inp.hsr_status not in ("CLEAR", "MONITOR", "CRITICAL")
    ):
        trip_reason = Reason.TRIP_HSR_INVALID
    elif params.hsr_required and (
        inp.hsr_stamp_us is None or hsr_age_us is None or hsr_age_us < 0 or hsr_age_us > params.t_hsr_stale_us
    ):
        trip_reason = Reason.TRIP_HSR_STALE
    elif inp.hsr_status is not None and inp.hsr_status not in ("CLEAR", "MONITOR", "CRITICAL"):
        trip_reason = Reason.TRIP_HSR_INVALID
    elif inp.hsr_status == "CRITICAL":
        trip_reason = Reason.TRIP_HSR_CRITICAL
    elif proposer_dead:
        trip_reason = Reason.TRIP_PROPOSER_DEAD
    elif proposer_stale:
        trip_reason = Reason.TRIP_PROPOSER_STALE
    elif run_tick_overrun:
        trip_reason = Reason.TRIP_TICK_OVERRUN

    # 6b. HSR clear-dwell tracking (C-7). Only a fresh, valid "CLEAR" counts; MONITOR does not.
    gap_ok = state.last_tick_us is not None and (now - state.last_tick_us) <= params.max_tick_gap_us
    hsr_clear_now = (
        inp.hsr_status == "CLEAR"
        and hsr_age_us is not None
        and 0 <= hsr_age_us <= params.t_hsr_stale_us
    )
    if not hsr_clear_now:
        hsr_clear_since = None
    elif state.hsr_clear_since_us is None or not gap_ok:
        hsr_clear_since = now
    else:
        hsr_clear_since = state.hsr_clear_since_us

    hsr_dwell_ok = (not params.hsr_required) or (
        hsr_clear_since is not None and now - hsr_clear_since >= params.t_dwell_us
    )

    # 7. mode transitions and standstill qualification
    mode = state.mode
    clear_since = state.clear_since_us
    cmd = (0, 0)
    clamp_cause: Optional[str] = None

    standstill_ok = is_at_standstill(params, inp.meas_left_urad_s, inp.meas_right_urad_s)

    if trip_reason is not None:
        mode, clear_since, reason = Mode.TRIPPED, None, trip_reason
    elif mode == Mode.RUN:
        reason, cmd = Reason.PASS, clamped
        if (
            not proposal_inhibited
            and held is not None
            and clamped != (held.left_urad_s, held.right_urad_s)
        ):
            events.append(Event.CLAMPED)
            clamp_cause = candidate_clamp_cause
    else:
        if mode == Mode.TRIPPED:
            # Standstill gate: dwell strictly requires confirmed physical standstill
            if not standstill_ok:
                clear_since = None
            else:
                if clear_since is None or not gap_ok:
                    clear_since = now
                if now - clear_since >= params.t_dwell_us and hsr_dwell_ok:
                    mode = Mode.AWAITING_RESET
        elif mode == Mode.AWAITING_RESET and params.standstill_required and not standstill_ok:
            # Standstill lost after the dwell: cancel reset and start the dwell over.
            mode = Mode.TRIPPED
            clear_since = None
        reason = Reason.LATCHED_AWAIT_RESET if mode == Mode.AWAITING_RESET else Reason.LATCHED_DWELL

    # 8. reset handling (AR-4, R-07)
    if inp.reset_source is not None:
        if inp.reset_source != RESET_SOURCE_OPERATOR:
            events.append(Event.RESET_REJECTED_CHANNEL)
        elif (
            hazard
            or inp.hsr_status == "CRITICAL"
            or (params.hsr_required and inp.hsr_status != "CLEAR")
            or (inp.hsr_status is not None and inp.hsr_status != "CLEAR")
        ):
            events.append(Event.RESET_REJECTED_HAZARD)
        elif mode == Mode.AWAITING_RESET:
            if not hsr_dwell_ok:
                events.append(Event.RESET_REJECTED_NOT_READY)
            else:
                mode, clear_since, reason = Mode.RUN, None, Reason.RESET_ACCEPTED
        elif mode == Mode.RUN:
            events.append(Event.RESET_IGNORED_RUN)
        else:
            events.append(Event.RESET_REJECTED_NOT_READY)

    new_state = GateState(
        mode=mode, last_tick_us=now, clear_since_us=clear_since,
        held=held, last_seq=last_seq, last_cmd=cmd,
        last_session_id=last_session_id,
        hsr_clear_since_us=hsr_clear_since,
        proposal_inhibited=proposal_inhibited,
    )
    record = _record(now, mode, reason, tuple(events), held, age_us, lidar_ok, min_mm,
                     stop_mm, hazard, cmd, inp=inp, hsr_age_us=hsr_age_us, clamp_cause=clamp_cause)
    return StepResult(new_state, cmd[0], cmd[1], reason, tuple(events), record)


def _record(
    now,
    mode,
    reason,
    events,
    held,
    age_us,
    lidar_ok,
    min_mm,
    stop_mm,
    hazard,
    cmd,
    inp: Optional[GateInputs] = None,
    hsr_age_us: Optional[int] = None,
    clamp_cause: Optional[str] = None,
) -> dict:
    rec = {
        "sim_time_us": now,
        "state": mode.value,
        "reason": reason,
        "events": list(events),
        "clamp_cause": clamp_cause,
        "proposal_seq": None if held is None else held.seq,
        "proposal_age_us": age_us,
        "lidar_valid": lidar_ok,
        "lidar_min_mm": min_mm,
        "d_stop_mm": stop_mm,
        "obstacle_breach": hazard,
        "hsr_status": inp.hsr_status if inp is not None else None,
        "hsr_age_us": hsr_age_us,
        "cmd_left_urad_s": cmd[0],
        "cmd_right_urad_s": cmd[1],
    }
    if inp is not None:
        proposal_logged = None
        if isinstance(inp.proposal, Proposal):
            proposal_logged = {
                "seq": inp.proposal.seq,
                "sim_stamp_us": inp.proposal.sim_stamp_us,
                "left_urad_s": inp.proposal.left_urad_s,
                "right_urad_s": inp.proposal.right_urad_s,
                "session_id": inp.proposal.session_id,
            }
        elif inp.proposal is not None:
            proposal_logged = str(inp.proposal)[:256]

        ranges_logged = None
        if isinstance(inp.ranges_m, (list, tuple)):
            ranges_logged = [_json_safe_val(x) for x in inp.ranges_m]
        elif inp.ranges_m is not None:
            ranges_logged = _json_safe_val(inp.ranges_m)

        rec["inputs"] = {
            "raw_valid_points": inp.raw_valid_points,
            "lidar_stamp_us": inp.lidar_stamp_us,
            "reset_source": (
                inp.reset_source if isinstance(inp.reset_source, (str, type(None)))
                else str(inp.reset_source)[:64]
            ),
            "log_write_failed": bool(inp.log_write_failed),
            "proposal": proposal_logged,
            "ranges_m": ranges_logged,
            "hsr_status": (
                inp.hsr_status if isinstance(inp.hsr_status, (str, type(None)))
                else str(inp.hsr_status)[:64]
            ),
            "hsr_stamp_us": inp.hsr_stamp_us,
            "meas_left_urad_s": inp.meas_left_urad_s,
            "meas_right_urad_s": inp.meas_right_urad_s,
        }
        if inp.proposal_invalid:
            rec["inputs"]["proposal_invalid"] = True
    return rec
