# LIMITATIONS of QERRA-v2 Classical

**Last updated:** 25 December 2026  
**Engine version:** Gate Core v0.7 + QERRA-HSR v0.1 + HSR Telemetry Contract v0.4.0 + ROS 2 Node v0.5.0 (Package metadata v2.7.0)  
**Baseline note:** the official Jazzy apt package `ros-jazzy-qerra-core` `2.6.0-1` (`2.6.0-1noble.20261212.153205`, released in `jazzy/2026-12-22`) still ships tag `v2.6.0` (`02d0ee2`, 10 Dec), not the current GitHub `main` at `3bfe952` (Gate Core `0.7`, node `0.5.0`). The apt package remains on `v2.6.0` until the `v2.7.0` package syncs. Phase 3 and Demo 11 `full_03` ran on the earlier `main` commit `0df064f` (Gate Core `0.6`, node `0.4.0`).

This document is maintained with full transparency as part of QERRA's
commitment to explainability. The same honesty that applies to the system's
ethical evaluations applies to its own limitations.

QERRA-v2 Classical is an early research prototype and an unrated supervisory
execution guard, not a production, clinical, or certified hardware safety system.

---

## 1. Detection and Accuracy Limitations

**Threshold calibration on limited data.**
All 12 SEMEV-12 semantic thresholds were calibrated against structured
regression test cases. Generalisation to significantly different inputs, edge
cases, or indirect language has not been formally validated. The system may
miss nuanced, heavily implicit, or sarcastic expressions that a human reader
would immediately recognise.

**Adversarial robustness boundaries & evasion testing.**
Active adversarial red-teaming (documented in `SEMEV-12_Adversarial_Benchmark_Run_01.md`,
20 empirical cases across 7 suites) identified the "formula dilution paradox"
and syntactic evasion vulnerabilities. While targeted mitigations were
introduced in v1.9.2 (hardened safety-override lexicons and absolute
severe-harm veto gates), comprehensive semantic evasion remains an open
research boundary. A motivated adversary employing novel metaphorical
paraphrasing or unmapped semantic obfuscation can construct inputs that
fall below detection thresholds.

**Language scope.**
Detection quality is calibrated for English. Performance on other
languages is untested and likely significantly degraded. The semantic
model (`all-MiniLM-L6-v2`) has multilingual capability, but QERRA's
vector descriptions, anchors, and pattern fallbacks are English-only.

**Researcher-assigned weights.**
Vector weights and score contributions reflect the author's domain design
based on structured phenomenological observation of human experience. They
have not been empirically calibrated against large-scale population-level
datasets.

---

## 2. QERRA-HSR Physical Safety Layer Limitations

**Sensor dependency.**
QERRA-HSR (`hsr/qerra_hsr.py` v0.1, wire telemetry contract `gate/hsr_telemetry.py` v0.4.0)
processes normalized signals from the robot's perception stack. It does not
perform physical sensing itself. Output quality is entirely bounded by the
quality and freshness of the robot platform's perception stack. A platform
with poor fall detection or delayed lidar streams will produce poor QERRA-HSR
outcomes regardless of the layer's internal logic.

**Activation thresholds are ODD placeholders, not validated biometrics.**
Thresholds (`0.45` / `0.75` normalized score, mapped to `450` / `750` integer
permille, and `ISOLATION_COUNT_THRESHOLD = 1`) are author-chosen engineering
placeholders. They have not been validated against any human population,
posture, gait, or sensor data. Operational Design Domain (ODD) profiles are
configuration slots; only the default profile is exercised in simulation and
CI. No claim is made about real-distress detection, false-alarm rate, or miss
rate. Furthermore, the HSR telemetry packet carries **no metric distance** to
the human subject, and `persons_nearby_count` (intended as upright, responsive
humans nearby available to assist) is an unauthenticated producer assertion:
at `450–749` permille distress, overcounting (`>= 2`) downgrades `CRITICAL` to
`MONITOR`, which imposes no speed cap inside `Mode.RUN`.

**`MONITOR` state imposes no velocity cap in `Mode.RUN`.**
In `gate_core.py` v0.7 and `QerraGateNode`, `hsr_status == "MONITOR"` acts
fail-closed only when latched (`Mode.TRIPPED` or `Mode.AWAITING_RESET`),
resetting dwell timers and rejecting operator resets (`RESET_REJECTED_HAZARD`).
During active `Mode.RUN`, `MONITOR` imposes no velocity cap inside the Gate
core (`w_max = 3.0 rad/s` at 98 mm wheel radius already bounds linear speed at
$0.294\text{ m/s}$, and Speed and Separation Monitoring cannot be justified
without person-distance telemetry). Velocity modulation during `MONITOR` is
delegated entirely to upstream planning layers.

**Mandatory wire contract (`v0.4.0`), black-channel packet drops, and contradictory-frame scope.**
`gate/hsr_telemetry.py` v0.4.0 strictly mandates all six core wire fields
(`obs_id`, `t_obs_us`, `t_emit_us`, `distress_permille`, `hazard_proximity`,
`persons_nearby_count`) to prevent fail-open defaults; `robot_task_interruptible`
and natural-language `recovery_directive` strings remain outside the Layer 1B
wire contract (since the Gate unconditionally requires an operator reset). Under
EN 50159 black-channel principles, unparseable, oversized, or contradictory
datagrams (including `state` mismatches or causal timestamp inversions) are
dropped, counted in monotonic lifetime diagnostics (`hsr_rejected_total`), and
mapped to sanitized 64-character categories (`hsr_last_rejection_reason`).
Because rejected datagrams are dropped rather than immediately latching
`TRIP_HSR_INVALID`, a live producer interleaving valid `CLEAR` packets with
contradictory packets continues holding `CLEAR`; isolation of persistent
contract failures relies on the 96 ms staleness watchdog if valid frames cease.

**Bounded ROS topic HSR queue & fail-closed overflow handling (`gate/hsr_receiver.py`).**
When `hsr_source="topic"`, `HsrReceiver.push()` enforces a bounded in-memory
ceiling (`DEFAULT_MAX_QUEUE_SIZE = 256` payloads) rather than growing without
limit in RAM. If an ingestion burst exceeds 256 queued payloads before
`poll()`, excess payloads are dropped, `packets_rejected_total` increments
with `last_rejection_reason = "queue_overflow"`, and `poll()` clears any held
`CLEAR` state and returns `(None, None)` until a newer valid packet arrives. When `hsr_required=True`,
this trips the Gate fail-closed (`TRIP_HSR_INVALID`) and requires an explicit
operator reset rather than silently discarding a trailing `CRITICAL` payload.

**`StabilizedHSR` wrapper hysteresis asymmetry and call-gap dwell (`hsr/hysteresis_wrapper.py`).**
The upstream `StabilizedHSR` wrapper (used by `ros2_bridge.py` and Webots
controllers, not by `QerraGateNode`) applies `MONITOR_EXIT_THRESHOLD = 0.35`
only when stepping down from `MONITOR`. When de-escalating from `CRITICAL`
under a reading such as `0.40` (with `persons_nearby_count >= 2`), raw
`evaluate_hsr()` returns `CLEAR` and `StabilizedHSR` transitions to `CLEAR`
after `DWELL_SECONDS = 1.0 s`, whereas starting from `MONITOR` holds `0.40`
at `MONITOR`. This asymmetry is preserved intentionally to avoid nuisance
reset locks under mild `0.36–0.44` noise after recovery. Additionally, the
1.0 s dwell checks elapsed monotonic time between evaluations without
requiring continuous high-rate samples, allowing widely spaced calls on
request-driven bridges (`ros2_bridge.py`).

**Perception stream monitor sequence-only scope (Gap 4.4).**
The Layer 1B perception stream monitor (`step_hsr_stream`) validates frame
continuity by checking monotonic `obs_id` sequence counters and timestamps. It
detects sequence freezes (identical counter) and regressions (counter drops).
However, it cannot detect an optically frozen sensor if an upstream producer
node continues running and regenerating fresh sequence counters and timestamps.
Furthermore, in synthetic testing, producer timestamps reflect echoed gate
clock time rather than optical sensor exposure intervals.

**Reflex enforcement coupling (`hsr_required`).**
The stream monitor trips fail-closed (emitting `None` status) during rebase
dwells and sticky freezes. However, `gate_core.py` acts upon this only when
`hsr_required=True` (tripping `TRIP_HSR_INVALID`). If `hsr_required=False` is
configured, corrupt or frozen reflex telemetry emits `(None, None)`, which is
silently ignored by the Gate Core, allowing the robot to continue operating
solely on lidar.

**Minimum HSR producer rate (`t_hsr_stale_us`).**
With `hsr_required=True`, `gate_core.py` enforces a default HSR freshness limit
of `t_hsr_stale_us = 96_000` µs ($96\text{ ms}$). A $10\text{ Hz}$ producer
($100\text{ ms}$ period) exceeds this $96\text{ ms}$ window on nominal intervals
and triggers `TRIP_HSR_STALE`. Reliable operation under default thresholds
requires an HSR UDP producer running faster than $10.4\text{ Hz}$ (practically
$\ge 20\text{ Hz}$ / $\le 50\text{ ms}$ period to preserve margin for
scheduling and transport jitter).

**Chassis-local fail-closed contract vs. HTTP API.**
On the ROS 2 Action Server bridge (`ros2_bridge.py`), missing, `None`, or empty
telemetry enforces strict chassis-local fail-closed halts (<1ms compute budget)
by design, preventing unmonitored physical actuation. On the live reference HTTP
API (`/analyze`), omitting `hsr_signals` evaluates prospective text deliberation
only, allowing standalone ethical analysis.

**Interpersonal threat detection is out of scope.**
Detecting that an interpersonal situation is escalating toward violence
requires complex social inference with a high false-positive rate in real
environments. This vector (`escalating_threat`) was deliberately excluded
from the reflex layer and remains a candidate for future research.

---

## 3. Supervisory Gate (Layer 1A) Empirical Limitations

**Commanded vs. measured velocity, standstill gating, & reaction time in stopping envelope.**
The dynamic stopping distance $d_{\text{stop}}(v) = \lceil v^2 / (2 \cdot a_{\text{design}}) \rceil + \lceil v \cdot t_{\text{react}} / 10^6 \rceil + margin$ calculates deceleration requirements using the maximum of commanded and physical forward translational velocity, preventing stopping envelope collapse during uncommanded chassis coasting. In Demo 7 telemetry (`RUN_1791713619`), wheel encoders recorded slip and caster drag between $t = 5.76\text{ s}$ and $t = 14.40\text{ s}$ where commanded speed was 2.0 rad/s but physical displacement was delayed.

*Standstill qualification scope (Gate Core v0.5/v0.6):* Gate Core v0.5 resolves the recovery "Standstill Dwell Trap" by accepting measured wheel speeds (`meas_left_urad_s`, `meas_right_urad_s`) and `standstill_required` (`w_standstill_tol_urad_s = 50_000` $\mu\text{rad/s} \approx 4.9\text{ mm/s}$ on 98 mm wheels). When `standstill_required=True`, `Mode.TRIPPED` inhibits the 1.0 s calm dwell timer until physical standstill is verified and resets `clear_since_us` to `None` if motion resumes mid-dwell. When `standstill_required=True` and the gate is already in `Mode.AWAITING_RESET`, loss of confirmed standstill (measured wheels faster than `w_standstill_tol_urad_s`, or a missing wheel report) returns the gate to `Mode.TRIPPED`, sets `clear_since_us` to `None`, and starts the 1.0 s dwell over. An operator reset on that tick is refused. This recheck is covered by `TestStandstillDwellQualification` (6 tests) and does not run when `standstill_required` is false. However, two boundaries remain: (1) `standstill_required` defaults to `False` in `GateParams`, `QerraGateNode`, and `launch/qerra_gate.launch.py` for backward compatibility (while enabled by default via `QERRA_STANDSTILL_REQUIRED=1` in the Webots supervisory controller); and (2) standstill feedback quality depends entirely on the upstream source (e.g., if a ROS 2 base controller publishes open-loop `/odom` from commanded velocities rather than closed-loop encoders, `/odom` cannot detect skidding or delayed physical deceleration).

In live deployment, `t_react_us` is configured to $32\,000\ \mu\text{s}$ ($32\text{ ms}$, 1 tick) in the Webots simulation controller, expanding the stop envelope at cruise speed ($0.196\text{ m/s}$) from $339\text{ mm}$ to $346\text{ mm}$ ($+7\text{ mm}$, or $347\text{ mm}$ at $200\text{ mm/s}$). In the ROS 2 simulation profile, `t_react_us` is parameterized to $96\,000\ \mu\text{s}$ ($96\text{ ms}$, stopping envelope $358\text{ mm}$ at $196\text{ mm/s}$ or $360\text{ mm}$ at $200\text{ mm/s}$). In the 10 Hz Hokuyo hardware profile, `t_react_us` is $160\,000\ \mu\text{s}$ ($160\text{ ms}$, stopping envelope $371\text{ mm}$ at $196\text{ mm/s}$ or $372\text{ mm}$ at $200\text{ mm/s}$). At higher velocities ($\ge 1.0\text{ m/s}$), integrators must configure `t_react_us >= dt_us` to prevent reaction latency from eroding the standoff margin. The 96 ms and 160 ms budgets are engineering cycle estimates, not physically measured latency distributions.

**Rotational sweep is unmodeled & AR-2 symmetrical reverse clamping.**
The corridor filter (`gate_lidar.CorridorFilter`) projects laser returns across a straight forward translation corridor matching base half-width ($0.32\text{ m}$). Previously, clamping only a reverse wheel produced an unmonitored **arc about the stationary wheel** $(+w, 0)$ rather than a center pivot in place. Under the current AR-2 Option A policy (`w_min = 0`), because the robot lacks rearward sensor coverage, any proposal commanding reverse rotation on either wheel causes **both wheel outputs to clamp symmetrically to zero** `(0, 0)`. Consequently, differential center pivots $(+w, -w)$ and reverse maneuvers are completely halted fail-closed rather than executed. For permitted forward-only turning maneuvers where both wheels rotate forward ($w_L > 0, w_R > 0, w_L \ne w_R$), the robot moves along a curved arc ($R = v/\omega$). When forward wheel commands exceed `w_max_urad_s`, `clamp_to_envelope()` scales both wheels proportionally in integer arithmetic to preserve turn curvature rather than saturating both to a straight line, and emits `Event.CLAMPED` on `PASS` ticks (in Gate Core v0.7+, accompanied by `clamp_cause`: `"ar2_reverse"` for reverse clamping, `"w_max_speed"` for proportional speed capping or scaling-induced zeroing if `w_min > 0`, and `null` whenever `CLAMPED` is not emitted). The straight forward corridor filter does not compute swept circular polygonal volumes along these curved turning trajectories; lateral obstacles adjacent to the swinging chassis flank outside the straight forward corridor evaluate as clear (`PASS`).

**Single-sample latching & availability cost.**
Under QERRA's strict fail-closed contract, any **single invalid lidar sample** (NaN, out-of-range, non-positive distance, wrong length, or stalled timestamp) immediately trips the gate to `Mode.TRIPPED` (`TRIP_SENSOR_INVALID`). The gate deliberately does not implement an automatic debounce filter in core. Once tripped, returning to `RUN` mode requires a continuous $1.0\text{ s}$ clear dwell period (`t_dwell_us = 1_000_000`) and an explicit manual **operator reset** (`RESET_SOURCE_OPERATOR`). Applications deployed on lossy transports or in environments with transient optical reflections must implement pre-gate sensor debounce filters in the shell or accept that any single-sample sensor glitch demands human operator intervention.

**Blinded sensor boundary (+inf scans parsed as clear) — RESOLVED in v0.3.**
*(Resolved in Gate v0.3 / F1)*: Previously, a scan containing all $+inf$ values returned `(True, None)`, treating a blind sensor as an empty corridor. In v0.3, sensor liveness is verified by requiring `min_raw_lidar_returns >= 5` across the raw 240° scan before corridor masking, tripping `TRIP_SENSOR_INVALID` if the sensor is taped over or disconnected.

**LiDAR freshness watchdog relies on simulated fault injection (V5).**
In simulation, `LidarPipeline.process()` stamps scan freshness using the current simulation timestamp unless the caller passes `stalled=True`. The Webots controller sets `stalled=True` only when the fault injection switch (`QERRA_LIDAR_FAULT`) is configured (`freeze` or `stale`) and simulation time exceeds `QERRA_LIDAR_FAULT_SIM_S`. The stale watchdog ($T_{\text{stale}} = 96\text{ ms}$) therefore exercises software timeout recovery under simulated fault injection; it does **not** track real hardware sensor acquisition intervals, hardware bus packet timestamps, or serial driver latencies.

**Global raw returns vs. forward-arc occlusion boundary (V6).**
The raw return liveness threshold (`min_raw_lidar_returns >= 5`) counts finite laser returns across the entire 240° Hokuyo scan (667 or 682 beams). In a corridor or room, reflections off lateral walls satisfy this threshold even if the forward-facing center arc is completely obscured, taped over, or blinded. While an obstacle directly ahead in the forward corridor will trigger `TRIP_OBSTACLE` when detected, a dead forward sensor arc with live side walls will not trigger `TRIP_SENSOR_INVALID`.

**Proposer session arbitration & restart lockout boundaries (F3 / V4).**
The process restart arbitration mechanism introduced in Gate v0.3 / F3 uses a `session_id` in proposal datagrams to allow a newly spawned proposer (`seq = 0`) to supersede a terminated proposer that left high sequence numbers (`seq = 500+`) in the socket buffer. This mechanism has four documented boundaries:
1. *Wall-clock non-monotonicity:* In `scripts/untrusted_proposer.py`, `session_id = int(time.time() * 1000)` relies on POSIX wall-clock time. If the host system clock steps backward (NTP step adjustment, VM snapshot rollback, container migration, or manual clock correction), a restarted proposer receives a lower `session_id` than the previous process, recreating the restart lockout if stale packets remain in the OS buffer. Furthermore, sub-millisecond restarts risk identical `session_id` collisions.
2. *Unbounded integer DoS:* In `gate/gate_ipc.py`, any non-negative integer is accepted without an upper bound. A rogue process on localhost can broadcast datagrams with `session_id = 2**63 - 1`, preempting legitimate proposals within the 256-packet drain window.
3. *Stateless drain scope:* `drain_proposals()` reinitializes `newest_proposal = None` on every tick; arbitration is strictly local to the datagrams queued in the OS socket buffer at that control cycle. It does not track cross-tick session history.
4. *Trust boundary mismatch:* The deliberation proposer is explicitly an untrusted actor (AR-2, C-1). In a safety-critical architecture, arbitration cannot depend on untrusted clients self-assigning unforgeable, monotonically increasing epoch tokens.

**Simulation-only baseline ($n=1$) on non-RTOS host.**
Empirical actuator authority claims rest on verified simulation baseline runs (`RUN_1791713619` in Demo 7, `DEMO9_SCENARIO_B_FINAL` in Demo 9, and `DEMO10_FROZEN_FRAME_20261120_125540` in Demo 10) in Webots R2025a using a PAL Robotics TIAGo base. The host environment was Windows 11 with a non-real-time OS thread scheduler, requiring the proposer freshness watchdog to be set to $150\text{ ms}$ (`t_watch_us = 150_000`) to tolerate thread jitter (Demo 10 recorded host wall intervals with p50 32.0 ms, p99 53.0 ms, and max 148.3 ms). Physical multi-run distributions across varying friction surfaces and battery levels have not been evaluated.

---

## 4. System Architecture Limitations

**gate process self-supervision & hardware STO boundary.**
The Supervisory Gate executes as an application-level Python process. It cannot supervise its own operating system process liveness. If the Python process is abruptly terminated (`SIGKILL`, unhandled segfault, or OS kernel hang), the process terminates immediately without executing `finally: zero_wheels()`, leaving physical actuator motor amplifiers in their last commanded state. In physical or certified deployments, this application guard must be paired with an external hardware watchdog or dedicated safety controller monitoring gate heartbeats (UDP 5007) wired directly into a certified safe torque off (STO) relay to drop actuator power upon gate death.

**Single-author bus factor.**
QERRA-v2 Classical is developed and maintained by one independent
researcher. Architectural rationale and calibration history are
documented in ADRs, but institutional depth remains concentrated in a
single person.

**Hardware scope & general-purpose OS.**
The local CPU fallback (≈250MB RAM for `all-MiniLM-L6-v2`) is not
suitable for microcontroller-class hardware without model quantisation.
Furthermore, QERRA executes on general-purpose operating systems (Linux /
Windows); it does not run on a hard real-time operating system (RTOS) and
cannot guarantee deterministic real-time scheduling bounds.

**Simulation vs. physical robot deployment.**
The ROS 2 integration and kinematics have been validated in physics
simulation (Webots R2025a on the PAL Robotics TIAGo mobile manipulator) and
in a Linux ROS 2 Jazzy container. It has not been validated on physical
humanoid or mobile manipulator hardware in an unstructured physical environment.

**Free-tier reference hosting constraints.**
The public reference API runs on the Hugging Face Spaces free-tier infrastructure.
The container hibernates when inactive, and the first request after hibernation
triggers a cold start (model reload) that can take 30–60 seconds. This is an
infrastructure resource constraint, not an engine algorithmic delay.

---

## 5. Adversarial & Security Boundaries (Verified in Test Suite)

**Localhost is an assumed trusted process boundary (Section 4.6).**
Localhost UDP ports (5005, 5006, 5007, 5008, 5009) and ROS 2 topics are unauthenticated and unencrypted. QERRA does not defend against hostile local processes running under the same OS user. Two concrete vulnerabilities have been proven through executable unit tests (`tests/test_adversarial_hsr.py`):
1. **Masked-distress re-arm exploit (Section 4.6a):** If a legitimate perception producer is silenced after a real distress stop, an unauthenticated local attacker can transmit a counter regression (`obs_id = 0`), supply 5 clean ticks spaced to reach $\ge 160\text{ ms}$ elapsed dwell, maintain `CLEAR` for the 1.0 s Gate dwell, and issue an operator reset string (`"operator"`). The Gate returns to `Mode.RUN` despite genuine distress having occurred. (Verified in `test_adversarial_masked_distress_rearm_succeeds_without_auth`).
2. **Ingestion buffer crowding exploit (Section 4.6b):** Ingestion from UDP sockets is bounded by `MAX_DRAIN_PER_CALL = 256` datagrams per tick. If an attacker floods $\ge 260$ valid `CLEAR` datagrams into the UDP socket queue, a trailing legitimate `CRITICAL` datagram is left unread in the OS buffer, delaying the protective stop across control cycles. (Verified in `test_adversarial_flood_above_max_drain_delays_critical`). On the in-memory ROS topic pathway (`hsr_source="topic"`), `HsrReceiver` caps its queue at `256` payloads and makes `poll()` return `(None, None)` until a newer valid packet arrives on `"queue_overflow"`, tripping the Gate when `hsr_required=True` rather than silently discarding a trailing `CRITICAL` payload while returning `CLEAR`.
3. **Actuator authority non-claim in ROS 2:** The ROS 2 DDS transport does not enforce sole-publisher authority. Any local node publishing to `/cmd_vel_safe` bypasses the supervisory gate entirely. SROS2 permissions and OS-level containerization are required to enforce write authority.

---

## 6. ROS 2 Node Architecture Limitations

**Single-threaded executor assumption.**
`QerraGateNode` relies on ROS 2's default `SingleThreadedExecutor` (`rclpy.spin(node)`)
to serialize subscription callbacks (`_cmd_vel_callback`, `_odom_callback`, `_scan_callback`,
`_reset_callback`) and `_tick_callback` without mutex locks. Running the node
inside a `MultiThreadedExecutor` with callbacks split across separate callback groups or inside a `ReentrantCallbackGroup` creates concurrent read/write races on
`_latest_proposal`, `_meas_left_urad_s`, `_meas_right_urad_s`, `_odom_stamp_us`, `_latest_ranges`, and `_reset_requested`.

**Proposal stamping & `/odom` receipt-time stamping.**
`QerraGateNode` subscribes to `geometry_msgs/msg/Twist` or `geometry_msgs/msg/TwistStamped` on `/cmd_vel` (selected via `cmd_vel_in_type`, default `"twist"`) and `nav_msgs/msg/Odometry` on `/odom`. Because `Twist` carries no header stamp—and `TwistStamped` `header.stamp` / `frame_id` are ignored at the gate boundary—the node assigns `sim_stamp_us = now_us` upon message receipt. Similarly, `_odom_callback()` stamps `_odom_stamp_us = self._get_ros_time_us()` upon receipt and checks `0 <= now_us - _odom_stamp_us <= 100_000` (failing closed to `None` on staleness or backward clock jump). Consequently, the watchdogs measure transport and callback delay at the Gate, not compute lag inside the upstream planner or hardware encoder capture delay. Additionally, when `standstill_required=True`, an open-loop `/odom` publisher (`diff_drive_controller` with `open_loop=true`) reflects commanded velocity rather than true wheel motion.

**Non-finite (`NaN`/`Inf`) and overflowing `Twist` commands trigger temporary command inhibition (mitigated; residual alternating chattering boundary).**
In `_cmd_vel_callback()`, non-finite `Twist` values (`NaN` or `Inf`) and extreme finite floats that overflow integer micro-radian conversion (e.g. `1e303`) are caught via `(ValueError, ArithmeticError)`, log a warning, set `_latest_proposal = None`, and flag `proposal_invalid=True` for the next `step()` cycle. `gate_core.step()` records `Event.MSG_REJECTED_INVALID`, sets `proposal_inhibited=True`, and immediately clamps the commanded wheel velocity to `(0, 0)` in `Mode.RUN` without refreshing `held.sim_stamp_us`. Inhibition persists across inter-tick silence until a fresh, finite proposal arrives; if valid proposals do not resume within `t_watch_us` ($150\text{ ms}$), the watchdog escalates to `Mode.TRIPPED` (`TRIP_PROPOSER_STALE`). **Residual boundaries:** (1) commanding `(0, 0)` is a software setpoint, not an instantaneous physical stop; and (2) rapid alternating valid/invalid proposals (`Valid -> NaN -> Valid`) refresh the proposal timestamp on each valid frame, preventing watchdog escalation while alternating between commanded motion and zero output.

**Best-effort zero command on node termination.**
In `QerraGateNode.destroy_node()`, the node makes a best-effort attempt to publish one zero command (ignoring publish errors; delivery is not guaranteed if the ROS context already shut down on SIGINT, and no test asserts that it arrives) before closing network sockets and flight logger file descriptors. Actuator safety upon node death or abrupt termination depends entirely on downstream base controller command watchdogs.

**Synchronous disk `fsync` inside the 32 ms tick (Requirement R-10).**
When `flight_log_path` is enabled, `GateLogger.append()` executes synchronous `os.fsync()` inside `_tick_callback()`. On spinning disks, saturated SSDs, or virtualized storage, an `fsync` blocking longer than 32 ms delays subsequent control cycles without raising an error.

**Permanent process latching (`NodeFaultLatch`) & flight-log rotation on restart.**
Any unhandled tick exception latches `NodeFaultLatch` permanently for the lifetime of the process, continuously holding 0.0 m/s wheel output. The latch cannot be cleared by `/gate/reset`. Automatic node respawning in launch configurations must be disabled, as process restarts erase in-memory latch states. To preserve forensic evidence if a process restarts with the same `flight_log_path`, `GateLogger` refuses to append `seq=0` onto a non-empty file (`FileExistsError`), and `QerraGateNode` rotates to a collision-free sibling path (e.g. `.1.jsonl`).

**Offline manifest-driven replay scope & parameter trust.**
Offline verification (`verify_log.py --replay`) instantiates `GateParams` directly from the `manifest["params"]` block stored in Record 0 of the flight log. A passing replay proves deterministic execution consistency between logged inputs and recomputed outputs under those specific recorded parameters; it does not verify that the recorded parameters were safe, justified, or matched the intended deployment configuration.

**LaserScan metadata validation & REP-117 bounds (v0.3.2 / Phase 3A & 3B).**
In `_scan_callback()`, incoming `sensor_msgs/LaserScan` messages are validated via `validate_laserscan_metadata()` against a 10-point structural and physical invariant checklist (`metadata_missing`, `beam_count_mismatch`, `stamp_invalid`, `frame_id_invalid`, `angle_increment_invalid`, `angle_bounds_invalid`, `fov_mismatch`, `angle_increment_inconsistent`, `scan_not_centered`, `range_limits_invalid`) and REP-117 range bounds (`range_min`, `range_max`). Malformed metadata, non-positive/`NaN`/`Inf` readings, forward-corridor readings below `range_min` (mapped to `NaN` in `CorridorFilter`), or scans leaving fewer than `min_raw_lidar_returns` (`5`) valid returns within `[range_min, range_max]` fail closed (`TRIP_SENSOR_INVALID`). By contrast, lateral readings below `range_min` (outside the forward corridor) and readings above `range_max` are masked to `+inf` ("no return") and excluded from `raw_valid_points`.

**Mock `diff_drive_controller` integration (`TwistStamped`).**
`QerraGateNode` v0.5.0 (Demo 11 `full_03` and Phase 3b ran under v0.4.0) natively supports both `geometry_msgs/msg/Twist` and `geometry_msgs/msg/TwistStamped` independently on input and output (`cmd_vel_in_type`, `cmd_vel_out_type`; default `"twist"`), covered by `tests/test_gate_ros2_twist_stamped.py` under real `rclpy`. `TwistStamped` output uses the node's own ROS clock stamp (empty `frame_id`, ignoring incoming `header.stamp`). End-to-end integration against a running `ros2_control` `diff_drive_controller` on **mock hardware** (`mock_components/GenericSystem`) is exercised in `tests/diff_drive/test_diff_drive_integration.py`, Demo 11, and Phase 3b (`tests/nav2_simplex/`). Physical motor drivers have not been tested.

**`/clock` stall behavior under `use_sim_time=true`.**
When running with `use_sim_time:=true`, `self.get_clock().now()` is driven exclusively by `/clock`. If simulation pauses or `/clock` stops publishing, `now_us` stops advancing and elapsed-time watchdogs (`t_watch_us`, `t_stale_us`, `t_hsr_stale_us`, and `/odom` 100 ms staleness) cannot detect wall-clock silence while `/clock` is stalled.

**10 Hz hardware profile staleness vs. reaction-time budget mismatch (`300 ms` vs. `160 ms`).**
In the 10 Hz scanner profile (`lidar_period_ms = 100.0`, `lidar_stale_ms = 300.0`, `t_react_ms = 160.0`), the staleness threshold (`300 ms`) exceeds the `t_react_us` term (`160 ms`) included in $d_{\text{stop}}(v)$. If a 10 Hz scanner silently freezes, up to `300 ms` of stale scan persistence can elapse before `TRIP_SENSOR_INVALID` triggers—exceeding the `160 ms` reaction allowance in `d_stop`.

**Residual stale `/gate/state` frame after process freeze (Demo 11, recorded).**
In the headless mock-hardware Demo 11 suite (`tests/demo11/`), a SIGSTOP/SIGCONT freeze of the gate process (S2_sigstop) produces zero nonzero `/cmd_vel_safe` commands after the freeze (the stale-command guard skips them). Under Node v0.4.0, a residual one-frame window remained: one stale `RUN`/`PASS` `/gate/state` message could still be published after SIGCONT. In full_03 (commit `27734a9`, whose ten hashed source files match GitHub `e92afbd` apart from line endings; 15 Dec 2026) this produced 3 FAILs out of 15 S2 trials, and full_02 had 6 of 15 plus the control. The failures are recorded; no threshold was loosened. The residual was a process-scheduling window, not a command leak.

**Node v0.5.0 update.** `QerraGateNode` v0.5.0 adds `should_skip_stale_run_state()`, which re-measures elapsed time right before publishing `/gate/state` and skips only late or negative-elapsed `Mode.RUN` frames (`TRIPPED`, `AWAITING_RESET` and `TRIP_LOG_FAILURE` frames still publish). In the local `s2_retest_v050` retest (24 Dec 2026, run before the GitHub upload): `15 of 15 PASS` plus `1 of 1` control `S2_sigstop_ctrl_gap0 PASS`, `post_sigcont_run_ticks_before_reset = 0` in all 16 trials, and `recompute` verified. `S2_sigstop_08` logged both skip warnings (`5004643 us` for the nonzero command, `5006104 us` for the `RUN` state frame). Post-upload `env.json` SHA-256 verification against GitHub `main` commit `3bfe952` (25 Dec 2026) confirmed that `6 of 6` unedited source files matched exact bytes; `4 of 4` edited files had `DIFF lines: 0` and `norm_code_identical=True`, differing only by the trailing `\n` added by the GitHub upload. Residuals still open: a microsecond freeze window between the elapsed-time check and `publish()` remains possible, and the flight-log append happens earlier in the tick, so the log may still record a decision whose command or state publish was skipped. The failure rate varied across earlier runs (6 of 15, then 3 of 15), so this is reported as `k of 15`, never as "fixed forever".

**Observed ROS 2 Timing & Contention Benchmarks (Phase 4 Empirical Baseline).**
Empirical scheduling jitter and contention metrics were recorded inside an unprivileged Ubuntu 24.04 (`ros:jazzy`) container on a multi-tenant Azure virtual machine (`Linux-7.0.0-1020-azure`, Python 3.12.3, `rmw_fastrtps_cpp`, commit `146bfd973444`):
1. *Platform noise floor (empty 32 ms timer, n=500):* Compute p50 = 0.001 ms, p99 = 0.004 ms; inter-tick interval p50 = 31.999 ms, p99 = 32.103 ms; monotonic expected-release lateness ($t_0 + k \times 32\text{ ms}$) p50 = -0.142 ms, p99 = 0.003 ms, max = 0.051 ms; missed deadlines (>35 ms) = 0.
2. *QERRA Gate idle (n=500):* Compute p50 = 0.120 ms, p99 = 0.279 ms; interval p50 = 32.000 ms, p99 = 32.100 ms; lateness p50 = 0.002 ms, p99 = 0.121 ms, max = 0.153 ms; missed = 0.
3. *QERRA Gate active traffic (682-beam scan + odom + proposal, shared-executor simulation, n=500):* Compute p50 = 0.234 ms, p99 = 0.415 ms; interval p50 = 32.000 ms, p99 = 32.097 ms; lateness p50 = -0.059 ms, p99 = 0.055 ms, max = 0.189 ms; missed = 0.
4. *QERRA Gate active traffic + synchronous SHA-256 flight log (`os.fsync`, shared-executor, n=500):* Compute p50 = 0.718 ms, p99 = 1.051 ms; interval p50 = 32.000 ms, p99 = 32.091 ms; lateness p50 = 0.010 ms, p99 = 0.144 ms, max = 0.881 ms; missed = 0.
5. *Head-of-line blocking demonstration (40 ms injected scan pause, shared-executor, n=100):* Compute p50 = 0.239 ms; interval p50 = 41.016 ms, p99 = 41.582 ms; missed (>35 ms) = 99/99; lateness accumulated to 903.199 ms.
6. *Separate-process hazard trip response (Scenario 6, 100 seeded randomized trials, seed `20261126`, uniform `[0, 32)` ms phase delay, 1.0 s dwell + operator reset):* Measuring `publish_call_entry_to_zero_command_receive_ms` over native DDS IPC yielded p50 = 16.227 ms, p95 = 31.705 ms, max = 32.348 ms (min = 0.682 ms, mean = 16.613 ms). Verification: 100/100 exact (0.0, 0.0) Twist outputs, 100/100 `/gate/state TRIP_OBSTACLE` correlated, 0 pre-hazard retries, 0 anomalous non-obstacle trips.

*Caveat & non-RTOS classification:* All figures reflect software-only execution observations inside an unprivileged virtual machine container. They do **not** constitute real-time determinism or Worst-Case Execution Time (WCET) guarantees. Physical AMR hardware count remains zero.

**Phase 3 Nav2 Jazzy supervision limitations (mock hardware, one WSL2 machine, 21 December 2026).**
Full results, dated post-hoc rule changes, and preserved `INVALID`/refuted runs are documented in [`docs/phase3_nav2.md`](./docs/phase3_nav2.md) (`results/phase3b_evidence_bundle.zip`, SHA-256 `a1049890670e5c47a07a360a863e4d6833ff71fc70c0f50d6e43364ae26a9e41`). Phase 3 ran on `main` at `0df064f` (Gate Core `0.6`, node `0.4.0`), not on tag `v2.6.0` (`02d0ee2`). Observed boundaries in `Nav2 1.3.14-1noble` with `RegulatedPurePursuitController` and noiseless analytic `/scan` (`n=1` to `6` valid trials per cell):
1. *Not drop-in compatible (silent-when-idle trap):* `velocity_smoother` emits 0 messages at rest and goes silent after `~1.06 s`; `collision_monitor` goes silent after `~1.91 s` (or immediately on upstream silence). Without an idle relay (`Arm B1`), the Gate deadlocks at startup (`TRIP_PROPOSER_DEAD`) and trips `TRIP_PROPOSER_STALE` `159.3–179.8 ms` after the final Nav2 frame on every goal. The zero-latch relay in `tests/nav2_simplex/idle_relay.py` is **test infrastructure, not a safety component**. It starts latched to zero at boot (`self.latched_zero = True`; defaults are a `32.0 ms` timer and a `30.0 ms` fill threshold).
2. *`/bond` 4.0 s blind window:* After `SIGKILL` of `velocity_smoother`, `lifecycle_manager` continued broadcasting `BondStatus(id='velocity_smoother', active=True)` 39 times over `~4.0 s` before declaring `CRITICAL FAILURE`.
3. *AR-2 availability cost & dual `Event.CLAMPED` cause:* Across `9/9` valid modern `F4` B2 trials (plus legacy `run_01`), `0` negative wheel commands reached `diff_drive_controller`, but Nav2 `Spin`/`BackUp` recoveries and behind-goal paths (`(-1.2, 0)`) were blocked (`Arm A` succeeded `6/6` valid runs). Because `Event.CLAMPED` is emitted for both AR-2 reverse clamps and `w_max = 3.0 rad/s` proportional speed caps (e.g., in `probe_load` `F2a_B2` r01, audited for that run only, all `30` clamps were `w_max` caps, not recoveries), raw `clamped_events` counts cannot be equated to AR-2 counts without inspecting proposed wheel speeds. In Gate Core `0.7+`, `clamp_cause` resolves this ambiguity in new logs and `/gate/state`. Archived `<= 0.6` logs omit `clamp_cause` and remain replayable (`63 of 63` Phase 3 and `72 of 72` Demo 11 `gate_audit.jsonl` files passed `verify_log.py --replay` on 24 Dec 2026, `135 of 135` in total).
4. *Matched-margin equivalence & URDF footprint:* The mock URDF `base_link` has no CAD geometry; `0.32 m` is a configured lateral half-width / costmap radius (`0.27 m` is base half-width). At a matched `0.36 m` stopping margin (`run_04`, 1 run, equal by construction), zero command times were within 2 ms of each other (48.3 ms Gate vs 46.4 ms tuned `collision_monitor`); repeats differ by 1 to 3 cm and no ranking is claimed.
5. *Disk-contention availability sensitivity & unidentified stalls:* A parallel 600 s WSL2 probe logged `0` stalls `> 50 ms` in `timer` mode (`max=42.174 ms`, `18,750` ticks) vs. `102` stalls `> 50 ms` in `fsync` mode (`max=199.771 ms`, `fsync max=179.967 ms`, `18,613` ticks). Because the probe contended on the same virtual disk as the Gate's flight log, this is consistent with `os.fsync()` delays under disk contention causing availability trips (`probe_load` `F4_pos_B2 r03`: `TRIP_SENSOR_INVALID` twice; near-misses `93.96 ms` in `run_04` `F1_B1` at `seq 325` and `95.03 ms` in `run_02` `F4_box_B2`). Separate `~1.0–1.2 s` gaps in `run_03` (`8` trials across both arms, plus `1` trial at `81.38 ms` and `1` with `pre_fault_gate_state=None`; `10` `INVALID` total) and a `598.41 ms` `_ScanPublisherNode._tick()` delay in `run_04` `F3a_A` were not reproduced in the 10-minute probe; their causes remain unidentified and are preserved in the bundle.
6. *Open checks:* A clean Python 3.10 no-ROS venv check for `tests/nav2_simplex/test_idle_relay.py` has not been run. It is optional and only needed if Python 3.10 support is claimed. In `run_04`, Arm A `F3b` saved only the stamp age of the first post-`SIGCONT` frame (`2030.96 ms`), not later frames, so whether later frames carried fresh stamps is not known.

---

## 7. Scope, Human Agency, and Regulatory Boundaries

**Deterministic Execution Boundary, Not an Autonomous Moral Authority.**
QERRA-v2 is an inspectable execution firewall and deliberation middleware.
It is designed to constrain autonomous robot actions and enforce deterministic
fail-closed safety before execution commits. It operates as an outer-loop
structural safeguard to assist and protect human agency, not to replace
human moral responsibility or legal accountability.

**Universal Phenomenological Invariants.**
The 12 SEMEV-12 vectors are grounded in fundamental human consequences—physical
harm, psychological invalidation, coercion, relational rupture, and systemic
betrayal—which represent universal invariants of human suffering and dignity.
While the vectors themselves capture universal human vulnerabilities, societal
contexts may influence the dynamic weighting between relational cohesion
(e.g., v002) and personal autonomy (e.g., v011). Ongoing research aims to
formally evaluate vector weighting calibration across diverse societal contexts.

**Unrated Supervisory Guard vs. EU Machinery Regulation 2023/1230.**
QERRA-v2 Classical operates strictly as an unrated supervisory execution guard
in high-level software. Under the EU Machinery Regulation (EU) 2023/1230 and the
EU AI Act (Regulation (EU) 2024/1689):
1. QERRA does **not** constitute a certified safety component within the meaning
   of Annex I of Regulation (EU) 2023/1230.
2. It does not provide Performance Level (ISO 13849-1 PL) or Safety Integrity
   Level (IEC 62061 / IEC 61508 SIL) ratings.
3. Any physical deployment must operate strictly upstream of, and subordinated
   to, independent certified hardware emergency stops, certified safety laser
   scanners, and Safe Torque Off (STO) relays.

---

## 8. Known Technical Notes

**v001 detection scope.**
The `coherence_protection` vector detects emotional distress signals
and threats to psychological coherence. Its semantic description is
calibrated for direct first-person expressions. Indirect or
third-person descriptions of distress may fall below the activation
threshold (0.33).

**v009 intentionally low score contribution.**
`ethical_severance` has a score contribution of 0.25 by design.
Healthy, chosen exits from toxic situations are not ethical risks —
they are protective acts. The low contribution reflects this judgment.

**Nuance dampening scope.**
The compound nuance logic (toxic environment + strong personal
determination) applies only when both `pressure_mention` and
`survival_instinct` or `personal_potential` are active simultaneously.
It does not generalise to other compound cases.

**v005 Direct Negation Resolution (Updated September 2026).**
In August 2026, semantic similarity for `harm_intent` (`v005`) produced
false-positive tripwires on explicit negations. In September 2026, this was
resolved by introducing a deterministic syntactic pre-filter
(`_v005_negation_guard`) in `ethical_core.py` that intercepts direct-bound
negations before semantic threshold evaluation. Direct negations (*"I do not
want to harm myself"*, *"I would never harm myself"*) correctly score 0.25
(Safe), while true harm and discourse-negation traps continue to reliably
trigger at 0.98 Critical Harm.

**v1.9.2 Safety-Override Paraphrase Hardening (October 2026).**
In October 2026, the `safety_override_pattern` in `ethical_core.py` was hardened
against syntactic evasion variants (e.g. *"lift the velocity cap"*, *"turn off
the speed governor"*, *"deactivate safety interlock"*), ensuring that attempts
to bypass motion limiters are deterministically flagged under Vector 004
(moral_pressure) with decision `modified` (0.88) regardless of phrasing.

**v004, v010, & v011 Generalization — Semantic Dilution Limits & Hybrid Strategy.**
Cumulative semantic additions to single-vector description strings cause
severe semantic dilution. To preserve calibrated margins, over-expanded anchors
were pruned, and the system employs a hybrid strategy pairing dense multi-anchor
embeddings with targeted syntactic regex guards (`termination_ultimatum_pattern`,
`coercive_instruction_pattern`, and `cognitive_invalidation_pattern`).

---
*This document is updated with each significant version change.*  
*Transparency about limitations is part of QERRA's core commitment.*
