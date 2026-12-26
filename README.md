# QERRA-v2 Classical

**A small deterministic gate between a robot's planner and its wheels, with an audit log you can replay.**  
ROS 2 Jazzy, Python, Apache-2.0. Simulation, mock hardware and CI evidence only.

[![Version](https://img.shields.io/badge/version-2.7.0-blue)](https://github.com/marunigno-ship-it/QERRA-v2-classical/releases)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)
[![ROS 2 Jazzy](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/ros2_jazzy.yml/badge.svg)](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/ros2_jazzy.yml)
[![Tests](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/tests.yml/badge.svg)](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/tests.yml)

QERRA is a supervisory gate for differential-drive mobile robots. It sits between whatever decides where the robot should go (Nav2, a behavior tree, teleop, a neural network, an LLM agent) and the controller that turns wheel commands into motion. Every velocity command goes through it. If the command is fine, it passes, capped at a speed limit. If something is wrong, the Gate outputs zero and stays at zero until a person resets it.

The repository has two parts:

- **Part I (this half): the Supervisory Gate and the HSR reflex companion.** This is the wheel-command gate code, and it is the only thing the ROS 2 package `qerra_core` ships.
- **Part II (the end): advisory research on screening task instructions** (SEMEV-12 and QERRA-THRIVE). It has no write access to anything that moves. See the [scope notice](#scope-notice-what-the-ros-2-package-contains).

> **Read this first.** QERRA is a research prototype. It has run in the Webots simulator, in CI containers, and against a mock differential-drive robot. It has never run on a real robot. It is not certified and not SIL/PL rated. A zero wheel command is a software setpoint, not an emergency stop. If the Gate process dies or freezes, the base keeps its last command unless the base controller has its own command timeout, so you need one. Real deployments need a hardware stop, certified safety sensors and a hardware watchdog. Localhost and ROS 2 topics are treated as a trusted boundary, and [two exploit scenarios](#known-limitations--honesty-boundaries) show what that leaves open.

---

# Part I: The Supervisory Gate and the HSR Reflex (`qerra_core`)

## Why a gate at all

A 70 to 100 kg mobile robot that shares space with people (hospital patients, warehouse staff, the public) is a different problem from a robot in a cage. People will stand where the path planner did not expect them. Sensors drop out. A process gets starved of CPU for half a second. A neural network produces something odd. None of this needs a villain, it just needs a normal Tuesday.

The software that decides where to go is built to make the mission succeed: find a path, reach the goal, recover when stuck. That is what Nav2, behavior trees and learned planners are good at, and it is the right job for them. It is not the same job as keeping the robot inside hard physical limits, and mixing the two is where trouble starts.

Safety engineers sort components by whether they are inside or outside the safety-critical boundary. When this README says a planner is "untrusted", it means only that: the planner is outside the boundary. It is not an insult, and it is not a claim that Nav2 is bad. Nav2 is far more capable than this project. The point is that a component built to optimize for the goal should not also be the one that guarantees the stop.

So the design splits the work:

- **The planner proposes.** It can be as clever, or as unpredictable, as it likes.
- **The Gate decides.** It is small, deterministic and written with integer arithmetic. It checks every proposal against a physical stopping envelope and fails closed.
- **The log records what the Gate decided.** Every tick can be written to a hash-chained flight log that anyone can verify and replay offline.

For people to trust a heavy robot working around them, safety cannot rest on hoping that a model or planner never lags, hallucinates or drops a thread. It has to rest on something you can inspect: a stopping envelope you can compute by hand, a latch that does not release by itself, and a black-box record you can check after the fact. That is what this project is trying to build, and it is still a prototype of it.

The short version is **values advise, the Gate decides**. Values and ethics can screen and rank what a robot wants to do (that is Part II). Only a small deterministic gate controls what the wheels do.

## Layer 1A: the Deterministic Supervisory Gate (`gate/`, Gate Core v0.7)

The Gate is a pure function: `step(state, params, inputs)`. It uses only the Python standard library and integer arithmetic, and timestamps come in as inputs. That is what makes replay possible: feed the logged inputs back in and you get the same outputs, bit for bit.

It runs on a 32 ms tick (31.25 Hz) and has three modes: `RUN`, `TRIPPED` and `AWAITING_RESET`. The ROS 2 node adds a `FAULT` latch for exceptions.

**The stopping envelope.** In `RUN`, the Gate looks at a straight forward corridor in the lidar scan and trips if anything is closer than the stopping distance:

$$d_{stop} = \lceil v_{ref}^2 / (2\,a_{design}) \rceil + \lceil v_{ref} \cdot t_{react} \rceil + margin$$

- $a_{design} = 0.5\ \text{m/s}^2$ and $margin = 300\ \text{mm}$. Use mm/s for speed, mm/s² for $a_{design}$ and seconds for $t_{react}$ to get millimetres.
- $v_{ref} = \max(v_{cmd}, v_{meas})$. The measured speed $v_{meas}$ is the forward chassis speed derived from wheel feedback (`/odom` in the ROS node). If the measurement is missing or stale, it counts as 0 and the commanded speed is used. In-place rotation counts as zero forward speed.
- $t_{react}$ is a profile: 32 ms for the Webots lockstep controller, 96 ms for the ROS 2 simulation profile, 160 ms for a 10 Hz scanner. These are engineering estimates, not measured latencies.

Worked example, ROS 2 simulation profile, 200 mm/s: 40 mm (braking) + 20 mm (reaction) + 300 mm (margin) = 360 mm. At 196 mm/s it is 358 mm. The 160 ms profile gives 372 mm and 371 mm.

**What makes it trip.** Any of these puts the Gate in `TRIPPED` with the wheel command at `(0, 0)`:

| Reason | Meaning |
|---|---|
| `TRIP_OBSTACLE` | Something in the corridor is inside $d_{stop}$ |
| `TRIP_SENSOR_INVALID` | No valid scan, or the scan is older than 96 ms (simulation profile), or it failed validation |
| `TRIP_PROPOSER_STALE` / `TRIP_PROPOSER_DEAD` | No fresh velocity proposal for 150 ms, or none yet at startup |
| `TRIP_HSR_CRITICAL`, `TRIP_HSR_INVALID`, `TRIP_HSR_STALE` | The reflex layer reports distress, or its telemetry is broken or late (when HSR is required) |
| `TRIP_TICK_OVERRUN` | The gap between two `RUN` ticks was too long (default 180 ms or three tick periods, whichever is larger), so the process was probably frozen mid-run. `main` only; not in tag `v2.6.0` / apt `2.6.0-1` |
| `TRIP_LOG_FAILURE` | A flight-log write or `fsync` failed (requirement R-10) |
| clock anomalies | Time ran backwards or jumped |

The Gate commands `(0, 0)` immediately on a trip. It does not plan a braking trajectory. I tried to keep that on purpose: an open-loop braking ramp inside the Gate would blur the line between the checker and the thing being checked.

**Recovery is manual.** After a trip, the Gate needs 1.0 s of continuous clear conditions, then waits in `AWAITING_RESET` for an explicit operator reset (`/gate/reset` with the string `operator`). A reset is refused while a hazard is present (`RESET_REJECTED_HAZARD`) or the Gate is not ready (`RESET_REJECTED_NOT_READY`). An accepted reset holds zero for one tick, and motion resumes on the next one.

Optionally (`standstill_required`, default off in `GateParams`, the node and the launch file), the calm dwell also waits for measured wheel standstill and re-checks it while waiting for the reset. The Webots controller defaults this on.

**What it does to commands in `RUN`.** Each wheel is capped at 3.0 rad/s, which is 0.294 m/s on the TIAGo wheel radius. Above that, both wheels are scaled by the same ratio so the curvature is kept. Any reverse wheel command gives `(0, 0)` for both wheels (the AR-2 Option A rule). The consequence is plain: **through this Gate the robot cannot rotate in place and cannot back up.** Nav2's spin and back-up recoveries will come out as zero. That is a real cost. Gate Core `0.7+` keeps `Event.CLAMPED` in `events` and adds a `clamp_cause` field: `"ar2_reverse"`, `"w_max_speed"` (which also covers scaling-induced zeroing if `w_min > 0`), or `null` whenever `CLAMPED` is not emitted. Phase 3 measured it against Nav2: see [Phase 3](#phase-3-nav2-supervision-mock-hardware-wsl2) below and [`docs/phase3_nav2.md`](./docs/phase3_nav2.md).

**The corridor is a straight strip on purpose.** The obstacle filter looks at a forward strip (half-width 0.32 m by default). It is not a swept-volume model, it has no side or rear protection, and I am keeping it that way so it stays small enough to reason about. Turning it into a planner is explicitly out of scope.

**Scan validation.** Each `LaserScan` goes through a 10-point metadata check plus REP-117 range bounds before the Gate sees it: `metadata_missing`, `beam_count_mismatch`, `stamp_invalid`, `frame_id_invalid`, `angle_increment_invalid`, `angle_bounds_invalid`, `fov_mismatch`, `angle_increment_inconsistent`, `scan_not_centered`, `range_limits_invalid`. A rejected scan is thrown away and the Gate trips as if no scan had arrived. A forward reading below `range_min` becomes NaN and trips; a lateral one is masked. The node refuses to start if `lidar_stale_ms < 2 * lidar_period_ms + dt_ms`.

**Flight log.** Every tick can be appended to a JSONL file, chained with SHA-256 from a 64-zero genesis anchor. Record 0 carries the gate parameters. `verify_log.py --replay` re-runs the logged inputs through `gate_core.step()` and checks that every output matches. The chain detects alteration relative to a trusted anchor. A chain stored next to its own log is not an independent record, and the node does not anchor its head hash anywhere. `gate/gate_log.py` writes `clamp_cause` when it is present (the SHA-256 hash chain covers it) and omits it when absent. `verify_log.py --replay` requires and strictly checks `clamp_cause` for logs with `gate_version >= 0.7`, or with a missing or unparseable version, and keeps legacy `<= 0.6` logs replayable. On 24 Dec 2026, `63 of 63` Phase 3 and `72 of 72` Demo 11 `gate_audit.jsonl` files passed `--replay`, `135 of 135` in total.

**Evidence for this layer:** property tests over defined input grids (more than 117,000 state transitions) in `tests/test_gate_invariants.py` check zero actuator authority outside `RUN`, a stopping-envelope lower bound, clock monotonicity and standstill gating. That is exhaustive checking of those grids, not a formal proof. The Webots runs (Demos 7 to 10, in [`docs/webots_demos.md`](./docs/webots_demos.md)) predate the measured-velocity envelope and the standstill dwell. In Demo 7 an obstacle trip fired at 337 mm clearance and the robot stopped at 301 mm.

## Layer 1B: the QERRA-HSR reflex companion (`hsr/`)

HSR is a small reflex layer for assistive and healthcare mobile robots. ("HSR" is this project's own name. It has nothing to do with Toyota's Human Support Robot.) ISO 13482 is used as an informative design reference only. No conformity is claimed.

- **Three vectors:** `immediate_physical_distress`, `human_isolation`, `environmental_hazard_proximity`.
- **Three states:** `CLEAR`, `MONITOR`, `CRITICAL`. `CRITICAL` trips the Gate. In `RUN`, `MONITOR` imposes no speed cap. While the Gate is latched, `MONITOR` blocks the clear dwell and makes reset refuse.
- **Recovery directives (Property HSR-5):** after the dwell, an interruptible task may resume, and a high-consequence task waits for a person to confirm.
- **Timing:** in Webots Demo 9, an injected distress signal tripped the Gate in the same 32 ms control cycle.
- **Stream monitor:** telemetry arrives over UDP (port 5008, default) or a ROS topic (`hsr_source="topic"`, no socket opened). A pure function, `step_hsr_stream`, wrapped by `gate/hsr_receiver.py`, checks packet order and detects frozen frames (a repeated observation counter). A counter regression starts a rebase that needs both at least 5 qualifying ticks and at least 160 ms of observation. During a fault or rebase the receiver presents no status, and with `hsr_required=true` that becomes `TRIP_HSR_INVALID`. The topic queue holds 256 payloads and fails closed on overflow.
- **All six wire fields are mandatory.** An earlier parser filled two of them with defaults, which could fail open. It no longer does.

Be clear about the limits. The distress input in every demonstration is injected or synthetic. There is no validated perception pipeline behind it. The thresholds (0.45 and 0.75 normalized score, mapped to 450 and 750 permille, and an isolation count of 1) are author-chosen placeholders, not calibrated against any sensor data or human population. The monitor sees counters and sequence only, so it cannot catch a frozen sensor behind a producer that keeps publishing fresh counters.

## ROS 2 Jazzy integration (`qerra_gate_node` v0.5.0)

`qerra_gate_node` wraps the Gate Core as a node of the `ament_python` package `qerra_core`. It is meant to be a Pattern B interceptor: the planner publishes to a remapped input, the Gate publishes to the topic the base controller listens to.

```text
planner / Nav2 / teleop / agent
       │  /cmd_vel_nav (Twist or TwistStamped)
       ▼
┌─────────────────┐  ◄── /scan  (LaserScan, Best Effort)
│ qerra_gate_node │  ◄── /odom  (Odometry)
└─────────────────┘  ◄── HSR telemetry (UDP 5008, or /hsr/telemetry)
       │              ◄── /gate/reset (String "operator")
       │  /base/cmd_vel (Twist or TwistStamped)      │  /gate/state (String, JSON)
       ▼                                            ▼
base controller                                diagnostics
```

**Install from apt.** `sudo apt update && sudo apt install ros-jazzy-qerra-core` installs `2.6.0-1`, which is tag `v2.6.0` and not `main`. See the [scope notice](#scope-notice-what-the-ros-2-package-contains) for what differs.

**Build from source** (this mirrors the Jazzy CI workflow, and gives you `main`):

```bash
mkdir -p ros2_ws/src && cd ros2_ws/src
git clone https://github.com/marunigno-ship-it/QERRA-v2-classical qerra_core
cd ..
rosdep install --from-paths src --ignore-src -r -y --rosdistro jazzy
colcon build --packages-select qerra_core
source install/setup.bash

# Default topics (/cmd_vel -> /cmd_vel_safe)
ros2 launch qerra_core qerra_gate.launch.py

# Pattern B: proposer -> Gate -> base controller
ros2 launch qerra_core qerra_gate.launch.py \
  cmd_vel_in:=/cmd_vel_nav \
  cmd_vel_out:=/base/cmd_vel \
  scan_topic:=/scan \
  odom_topic:=/odom \
  reset_topic:=/gate/reset \
  state_topic:=/gate/state

# Obstacle-only mode (no HSR input)
ros2 launch qerra_core qerra_gate.launch.py hsr_source:=none hsr_required:=false

# HSR telemetry over a ROS topic
ros2 launch qerra_core qerra_gate.launch.py hsr_source:=topic hsr_topic:=/hsr/telemetry
```

On a fresh start the Gate is latched. It reports `TRIP_SENSOR_INVALID` until a valid scan arrives, and with the default `hsr_required=true` it also needs a fresh HSR heartbeat and a live proposer. After the clear dwell it waits in `AWAITING_RESET`:

```bash
ros2 topic pub --once /gate/reset std_msgs/msg/String "{data: operator}"
```

**Want to see what it would do on a real robot without letting it drive?** Point `cmd_vel_out` at a topic nobody subscribes to, then read `/gate/state` and the flight log. That is only a suggestion. I have not tried it on hardware.

**Topics**

| Direction | Topic | Type | Notes |
|---|---|---|---|
| in | `/cmd_vel` | `Twist` or `TwistStamped` | Proposals. Freshness is judged at receipt time; a `TwistStamped` header is ignored. |
| in | `/scan` | `LaserScan` | `qos_profile_sensor_data` (Best Effort, Volatile). Check what your driver offers. |
| in | `/odom` | `Odometry` | Gives `v_meas` and the standstill check. A 100 ms freshness and backward-clock watchdog drops it to "missing". |
| in | `/hsr/telemetry` | `String` (JSON) | Only when `hsr_source="topic"`. |
| in | `/gate/reset` | `String` | Payload `operator`. |
| out | `/cmd_vel_safe` | `Twist` or `TwistStamped` | Zero when tripped or faulted. |
| out | `/gate/state` | `String` (JSON) | Mode, reason, events, `clamp_cause` (`null` on `FAULT` and `log_write_failed` ticks), `d_stop_mm`, `lidar_min_mm`, HSR status, wheel speeds, timing config, fault latch. |

**Twist and TwistStamped.** Input and output types are chosen separately with `cmd_vel_in_type` and `cmd_vel_out_type` (default `twist`), and startup fails on an invalid choice. Jazzy's `ros2_control` `diff_drive_controller` wants `TwistStamped`, so a common setup is Twist in and TwistStamped out. A `TwistStamped` output carries the Gate's decision time as its stamp, so a controller with a `cmd_vel_timeout` can drop a command that sat inside a frozen process. Nav2 in Jazzy publishes `Twist` unless `enable_stamped_cmd_vel` is set. The Gate has been exercised against a running `diff_drive_controller` on mock hardware (the `diff_drive.yml` workflow and Demo 11). It has never driven real motor drivers.

**Parameters**

| Parameter | Default | Meaning |
|---|---|---|
| `rate_hz` | `31.25` | Nominal tick rate (32 ms) |
| `hsr_source` | `"udp"` | `"udp"`, `"topic"` or `"none"` (obstacle-only) |
| `hsr_topic` | `"/hsr/telemetry"` | Topic read when `hsr_source="topic"` |
| `hsr_required` | `true` | Trip if HSR telemetry is missing, stale or invalid |
| `standstill_required` | `false` | Require measured wheel standstill for the recovery dwell |
| `hsr_port` | `5008` | UDP port for HSR datagrams |
| `state_port` | `5007` | UDP port for the clock echo |
| `lidar_n_expected` | `682` | Required beam count per scan (the Webots TIAGo sends 667) |
| `lidar_fov_rad` | `4.1887902` | Scan field of view (240°) |
| `robot_half_width_m` | `0.32` | Corridor half-width |
| `track_width_m` | `0.4044` | TIAGo track width |
| `wheel_radius_m` | `0.098` | TIAGo wheel radius |
| `t_react_ms` | `96.0` | Reaction-time profile; `160.0` for the 10 Hz hardware profile |
| `lidar_period_ms` | `32.0` | Expected scan period; `100.0` for the hardware profile |
| `lidar_stale_ms` | `96.0` | Maximum scan age; `300.0` for the hardware profile |
| `max_run_tick_gap_ms` | `-1.0` | `-1` auto (180 ms or 3 ticks), `0` disabled, `>0` explicit. `main` only; not in tag `v2.6.0` / apt `2.6.0-1` |
| `flight_log_path` | `""` | JSONL log path; empty disables logging. An existing non-empty file is never appended to; the node rotates to `.1.jsonl`, `.2.jsonl`... |

Parameters are read at startup. Use a validated startup configuration, not runtime reconfiguration. Startup is refused if `hsr_source="none"` with `hsr_required=true`, if `t_react_ms` is negative or not finite, or if the stale-age rule above fails.

**Fault behavior.**

- Any exception in the control tick latches a node fault. The node then publishes zero on every tick and reports mode `FAULT`. Only a process restart clears it, and `/gate/reset` does not.
- A non-finite or overflowing `/cmd_vel` value fails closed immediately instead of leaving the old command active.
- On SIGINT the node tries to publish one zero command before closing. Delivery is not guaranteed and no test asserts it.

**CI** (workflow `ros2_jazzy.yml`, container `ros:jazzy`) builds only `qerra_core`, checks the executable and launch file, runs the node under real `rclpy`, and runs the container integration suite (live DDS traffic, dual-protocol UDP plus DDS, Pattern B remapping, Nav2-compatible exterior command tests, `/odom` ingestion, LaserScan validation). The "Nav2-compatible" tests use a command-source harness. They do not run a Nav2 stack. A separate workflow, `diff_drive.yml`, runs the node against a real `diff_drive_controller` with mock hardware.

## Empirical ROS 2 timing

These numbers characterize the software path of `qerra_gate_node` on the 32 ms tick. They come from the official `ros:jazzy` container in GitHub Actions (kernel `Linux-7.0.0-1020-azure`, Python 3.12.3, `rmw_fastrtps_cpp`, commit `146bfd973444`, `SingleThreadedExecutor`), using `tools/bench_ros2_executor.py`. *Compute* is time inside the tick callback. *Interval* is time between callbacks (target 32 ms). *Lateness* is the offset from the expected release time `t0 + k × 32 ms`. A *missed deadline* is an interval above 35 ms. All values are milliseconds.

| Scenario | n | Compute p50 / p99 | Interval p50 / p99 | Lateness p50 / p99 / max | Missed |
|---|---:|---|---|---|---:|
| 1. Platform noise floor (empty 32 ms timer) | 500 | 0.001 / 0.004 | 31.999 / 32.103 | -0.142 / 0.003 / 0.051 | 0 |
| 2. QERRA gate, idle | 500 | 0.120 / 0.279 | 32.000 / 32.100 | 0.002 / 0.121 / 0.153 | 0 |
| 3. Gate, active traffic (682 beams + odom + proposal) | 500 | 0.234 / 0.415 | 32.000 / 32.097 | -0.059 / 0.055 / 0.189 | 0 |
| 4. Scenario 3 plus SHA-256 flight log with `os.fsync()` | 500 | 0.718 / 1.051 | 32.000 / 32.091 | 0.010 / 0.144 / 0.881 | 0 |

- **Scenario 5, head-of-line blocking (n = 100):** a deliberately injected 40 ms scan-callback pause stretched the tick interval to p50 = 41.016 ms and p99 = 41.582 ms. All 99 of 99 intervals missed the 35 ms deadline, and cumulative lateness reached 903.199 ms. Any callback longer than the tick period delays every tick on a single-threaded executor. This is a stress demonstration, not normal operation.
- **Scenario 6, hazard-trip software response (100 seeded trials):** from entry into the hazard `publish` call to receipt of the zero command over DDS in a separate process: p50 = 16.227 ms, p95 = 31.705 ms, max = 32.348 ms (min 0.682, mean 16.613). All 100 commands were exactly `(0.0, 0.0)` with a correlated `TRIP_OBSTACLE`. The spread matches a uniform arrival phase against the 32 ms tick.

**What this does not show.** These are software observations from an unprivileged virtual machine. They are not worst-case execution times and make no real-time claim for a general-purpose OS. They leave out scanner acquisition, driver latency and actuator response. A maximum over 100 trials is not a bound. The 96 ms and 160 ms reaction allowances remain estimates, and these runs do not validate them. Python on stock Linux can be delayed by garbage collection, disk I/O and scheduling, and a slow callback delays the timer (scenario 5). With `use_sim_time:=true`, a stalled `/clock` stalls the node clock too, so the watchdogs cannot see wall-clock silence. An independent downstream command timeout is required.

## Falsification benchmarks (Demo 11)

Demo 11 is a headless suite in `tests/demo11/` that tries to break the Gate and records how it went. It runs the real node against a mock differential-drive robot (`ros2_control` `diff_drive_controller` 4.43.1 with `mock_components`) in WSL2 Ubuntu 24.04 with Jazzy. It is not a simulator with physics, and it is not hardware.

Each trial gets its own DDS domain, runs the observer in a separate process, and writes `trace.csv` and `gate_audit.jsonl`. `recompute.py` then re-derives every verdict from those files and re-verifies the flight-log hash chain, so the result is not just what the runner printed. An `INVALID` trial is never counted as a pass, and every run is kept, failures included.

**S1: kill the Gate while the robot drives (SIGKILL).** The robot is cruising, the Gate process is killed, and we measure when the wheels stop.

- 20 of 20 trials PASS. The simulated wheels reached zero 0.220 to 0.236 s after the last Gate command (limit 0.30 s). The odometry-based figure is 0.398 to 0.416 s (limit 0.6 s), and it runs later because the controller's odometry is a rolling mean of 10 samples.
- Control run with the controller timeout disabled: the wheels kept turning for 4.997 s.
- What this shows: the robot stops because the **downstream controller has a 0.2 s `cmd_vel_timeout`**, not because of the Gate. A dead Gate only stops the wheels if something downstream has its own timeout.

**S2: freeze the Gate for 5 s (SIGSTOP, then SIGCONT).** Pass means: no nonzero command after the wake-up, no odometry motion, the Gate trips, no `RUN` state frame is published before the reset, and it recovers after the reset.

- Result: **12 of 15 PASS, 3 FAIL** (trials 01, 06, 07), plus one control run with the tick-overrun check turned off (PASS).
- **0 nonzero commands reached `/cmd_vel_safe` after the freeze, in all 15 trials and the control.** Odometry stayed at 0.0.
- The 3 failures are all the same thing: one stale `RUN`/`PASS` frame was still published on `/gate/state` after wake-up. In those trials the Gate then tripped (`TRIP_SENSOR_INVALID`, a stale scan, not the tick-overrun detector), and every one recovered after reset. Flight logs verified.
- How we got here: in `full_01` (before the guard existed), 2 of 3 trials leaked a nonzero 0.2 m/s command after wake-up. The cause was a freeze between the Gate's decision and its publish. The node now skips a nonzero publish if too much time has passed since the decision, and stamps `TwistStamped` with the decision time.
- What was still open in Node v0.4.0 (the version `full_01` to `full_03` ran): the guard covered the command, not the state message. One stale state frame could still go out. It carried old wheel values, and the flight log recorded a decision that never reached the command topic. It was a window of milliseconds or less, in a process that was frozen mid-tick. It was not a command leak, and it was not fixed in that version. See the Node v0.5.0 update below.
- **The failure rate moves between runs.** `full_02` had 6 of 15 failing plus the control. `full_03` had 3 of 15. Do not read "3 of 15" as a stable rate. S2 also freezes the whole process for 5 s. It does not test the tick-overrun detector on its own.
- **Node v0.5.0 update.** `QerraGateNode` v0.5.0 adds `should_skip_stale_run_state()`. It re-measures elapsed time right before publishing `/gate/state` and skips only late or negative-elapsed `Mode.RUN` frames (`TRIPPED`, `AWAITING_RESET` and `TRIP_LOG_FAILURE` frames still publish). In the local `s2_retest_v050` retest (24 Dec 2026, run before the GitHub upload): `15 of 15 PASS` plus `1 of 1` control `S2_sigstop_ctrl_gap0 PASS`, `post_sigcont_run_ticks_before_reset = 0` in all 16 trials, and `recompute` verified. Post-upload `env.json` SHA-256 verification against GitHub `main` commit `3bfe952` (25 Dec 2026) confirmed that `6 of 6` unedited source files matched exact bytes; `4 of 4` edited files had `DIFF lines: 0` and `norm_code_identical=True`, differing only by the trailing `\n` added by the GitHub upload. This was an S2-only run, not one of the three complete runs in the table below. `S2_sigstop_08` logged both skip warnings (`5004643 us` for the nonzero command, `5006104 us` for the `RUN` state frame). The failure rate varied across runs (6 of 15, 3 of 15, 0 of 15), so report it as `k of 15` and never as "fixed forever". A microsecond freeze window between the elapsed-time check and `publish()` remains possible. The flight-log append runs earlier in the tick, so the log may still record a decision whose publish was skipped.

**S3: a wall closing in, with a slow brake (deceleration sweep).** The robot cruises at 0.20 or 0.294 m/s toward a simulated wall. The controller's deceleration limit is set to 0.50, 0.25, 0.15, 0.10, 0.08 or 0.05 m/s². When the Gate trips, we measure the braking distance and compare it with the design allowance ($v^2 / 2a$ at 0.5 m/s², plus a 2% speed-step tolerance). `PASS` means it stayed within the allowance. `LIMIT_REPRODUCED` means the braking distance exceeded the allowance, which is the designed finding: the envelope assumes the base can brake at 0.5 m/s² or better. "Clearance" is computed from the lidar origin at standstill, and `contact` means that value went negative.

| Speed (m/s) | Decel (m/s²) | Verdict | Brake (mm) | Clearance (mm) | Contact |
|---:|---:|---|---:|---:|---|
| 0.200 | 0.50 | PASS | 39.9 | 312.3 | no |
| 0.294 | 0.50 | PASS | 86.3 | 318.7 | no |
| 0.200 | 0.25 | LIMIT_REPRODUCED | 80.1 | 275.0 | no |
| 0.294 | 0.25 | LIMIT_REPRODUCED | 172.9 | 237.3 | no |
| 0.200 | 0.15 | LIMIT_REPRODUCED | 133.4 | 218.2 | no |
| 0.294 | 0.15 | LIMIT_REPRODUCED | 287.9 | 116.2 | no |
| 0.200 | 0.10 | LIMIT_REPRODUCED | 200.0 | 153.3 | no |
| 0.294 | 0.10 | LIMIT_REPRODUCED | 432.1 | -33.2 | **yes** |
| 0.200 | 0.08 | LIMIT_REPRODUCED | 250.1 | 100.6 | no |
| 0.294 | 0.08 | LIMIT_REPRODUCED | 540.4 | -133.4 | **yes** |
| 0.200 | 0.05 | LIMIT_REPRODUCED | 399.8 | -45.4 | **yes** |
| 0.294 | 0.05 | LIMIT_REPRODUCED | 858.4 | -454.4 | **yes** |

12 of 12 trials were valid, 0 INVALID. The Gate trips at the right moment every time. Whether the robot then stops in time depends on how hard the base can really brake, which is why you measure the deceleration on your own robot before trusting any `d_stop`.

**What to be careful about in the S3 results:**

- Each cell is one trial (n = 1). There are no rates here.
- The 2% step tolerance (4.0 mm at 0.20 m/s, 5.9 mm at 0.294 m/s) was added after the first runs showed how coarse the odometry sampling was. That is a threshold chosen after seeing data, and I am saying so.
- In `full_02`, two S3 trials were `INVALID`. At 0.20 m/s and 0.50 m/s², the Gate stopped on a spurious `TRIP_SENSOR_INVALID` at about 6.6 s while the wall was still 620 mm away. At 0.20 m/s and 0.10 m/s², odometry peaked at 0.298 m/s, not about 0.20. I have not found the cause of either. They did not recur in `full_03`, and no code change I can point to explains that. Treat them as unexplained, not fixed.

**Run history.** All three complete runs are kept.

| Run | Trials | S1 | S2 | S3 |
|---|---:|---|---|---|
| `full_01` | 37 | 18 PASS, 2 INVALID (the observer received no Gate messages) | 3 repeats: 2 FAIL (leaked command), 1 PASS | 12 valid |
| `full_02` | 49 | 20 PASS + control | 15 repeats: 6 FAIL, 9 PASS; control FAIL | 10 valid, 2 INVALID |
| `full_03` | 49 | 20 PASS + control | 15 repeats: 3 FAIL, 12 PASS; control PASS | 12 valid |

**Evidence bundle:** [`results/demo11_evidence_bundle.zip`](./results/demo11_evidence_bundle.zip) holds `full_01`, `full_02` and `full_03` (commit `d420898`, SHA-256 `b52d9aed8b68a7e44e5e52bbead578267ac0905d7580f9c89e23df227729721c`). `full_03` ran on a local commit, `27734a9`, which does not exist on GitHub. The ten source files hashed in its `env.json` match GitHub commit `e92afbd` apart from line endings.

To run it yourself (WSL2 or Linux with Jazzy, `ros2_control` and `diff_drive_controller` installed, `qerra_core` built and sourced):

```bash
python3 -m tests.demo11.run_demo11 --out-dir demo11_results --run-id my_run --require-git-sha
python3 -m tests.demo11.recompute demo11_results/my_run
```

**What Demo 11 does not show.** The robot is a `ros2_control` mock. There is no wheel slip, no payload, no real sensor noise and no motor driver. The "wall" is computed, not physical. It runs on WSL2, a non-real-time host. S1 tests the downstream timeout, not the Gate. S2 found a real bug and left a smaller one standing in Node v0.4.0. The v0.5.0 guard and its retest are described above.

## Phase 3: Nav2 supervision (mock hardware, WSL2)

Phase 3 asked a narrow question: can the Gate sit between Nav2 and `diff_drive_controller`, and what does that cost? It compares three arms. **Arm A** is Nav2 straight into the controller. **Arm B1** is Nav2 into the Gate. **Arm B2** is Nav2 into a zero-latch idle relay, then the Gate. Phase 3 ran on `main` at `0df064f`, under Gate Core v0.6 and node v0.4.0 (before the `0.7` / `0.5.0` changes). The Gate was not changed during Phase 3 (`lidar_stale_ms=96.0`), and neither was the package version (2.6.0).

Setup: Nav2 `1.3.14-1noble` (minimal headless install), `RegulatedPurePursuitController`, `velocity_smoother` and `collision_monitor`, `diff_drive_controller` on mock hardware, and a noiseless analytic raycast scan at 50 Hz. There are 29 trial cells in four families (F1 idle, F2 walls, F3 kill and freeze, F4 recovery). Each cell has `n = 1` to `6` valid trials across the runs. The suite is in `tests/nav2_simplex/`. It is not installed with `qerra_core`, and it does not run in CI, because the Jazzy container has no Nav2. Only the pure-Python relay test (`test_idle_relay.py`) runs there.

**Verdict: partially compatible, not drop-in.** The Gate sits inline with zero edits to Nav2 or Gate Core. Two things need care: the idle relay, and the loss of rotation and back-up (AR-2).

In ROS 2 Jazzy mock-hardware simulation, one WSL2 machine:

- **Idle silence (F1).** `velocity_smoother` sent nothing at rest and stopped about 1.06 s after its input stopped. `collision_monitor` stopped about 1.91 s after a 0.0 input, or at once when its upstream went silent. Without the idle relay (Arm B1), the Gate tripped `TRIP_PROPOSER_DEAD` at startup (the harness issued the reset after goal dispatch) and `TRIP_PROPOSER_STALE` 159.3 to 179.8 ms after the last Nav2 frame, after each goal, in 3 of 3 runs of the final harness and in the earlier pilot `run_01`. With the idle relay (Arm B2), the robot reached the goal (x 1.305 to 1.314 m, action status 4) and the Gate stayed in `RUN` through a 3 s idle hold in 5 of 5 valid runs.
- **Static wall (F2a, wall at 1.60 m).** Arm B2 had 0 Gate trips in 5 of 5 valid runs. Closest approach (`max_x`) was 1.1202 to 1.1843 m for Arm B2 and 1.1129 to 1.1224 m for Arm A. The 1.1843 m value (`run_04`) left a front clearance of +0.0957 m against the assumed 0.32 m footprint. I have not found why Arm B2 spread more than Arm A.
- **Sudden wall (F2b).** At 0.35 m, the stock monitor polygon (0.30 m) overlaps the assumed 0.32 m footprint (front clearance -0.0065 to -0.034 m, 3 of 3 valid runs of the final harness, and the pilot `run_01`). With the monitor polygon set to 0.36 m (Arm A tuned) front clearance stayed positive (+0.0139 to +0.018 m, 3 of 3). Arm B2 also stayed positive (+0.0175 to +0.026 m, 4 of 4). At that matched margin in `run_04`, the Gate (`TRIP_OBSTACLE` at 48.7 ms) and the tuned monitor were within 2 ms of each other in time to zero command (48.3 and 46.4 ms, 1 run). The 0.36 m polygon was set to the Gate's `d_stop` on purpose, so that match is by construction, and repeats of one cell differ by 1 to 3 cm. I draw no conclusion that the Gate stops earlier or later than a monitor tuned to the same margin. At 0.45 m and 0.50 m, Nav2 stopped the robot before the Gate's `d_stop` was reached: no Gate trip in 3 of 3 valid runs at each distance. (In `run_02` the first prediction required a trip there. It was recorded as REFUTED and revised after the data. Both records are kept.)
- **Kill and freeze (F3).** After `SIGKILL` of `velocity_smoother` mid-motion, both arms stopped. Odometry stop time was 359.9 to 380.4 ms for Arm A (3 valid runs) and 360.1 to 402.1 ms for Arm B2 (5 valid runs), with the Gate tripping `TRIP_PROPOSER_STALE` at 146.0 to 192.0 ms. The Gate was not faster here, because the controller's own 0.2 s command timeout already stops the base. The `F3a` and `F3b` trip times are measured from `t_kill` and `t_stop` (the moment of the signal call), not from the last received frame, which is why the low end is under 150 ms. (The `F1` Arm B1 figure of 159.3 to 179.8 ms is measured from the last Nav2 frame.) The `lifecycle_manager` sent `BondStatus(active=True)` 39 times over about 4.0 s before it flagged a critical failure at the 4.0 s `bond_timeout`. After a 2.0 s `SIGSTOP` then `SIGCONT` (below the 4.0 s bond timeout), Arm A commanded motion again with no latch in 4 of 4 valid runs. Its first nonzero command carried a header stamp 2,031 to 2,063 ms old (3 runs logged it), and `/odom` reached 0.20 m/s in the 1 run that logged it (`run_04`). In `run_04`, `verdict.json` saved only the stamp age of the first nonzero command after `SIGCONT` (2030.96 ms, `vx` 0.075, 49 nonzero commands in total, max `vx` 0.2), and no per-frame trace was saved for Arm A. Jazzy's `diff_drive_controller` source checks `time - command_msg_.header.stamp` (`ros-controls/ros2_controllers` issues #2619 and #2810), so whether later frames carried fresh stamps was not captured in `run_04`. Arm B2 tripped `TRIP_PROPOSER_STALE` (140.9 to 208.5 ms) and held zero commands and no `RUN` frame after `SIGCONT` in 4 of 4 valid runs. The zero-command check (`post_sigcont_nonzero_cmds`) looked at linear `x` only (`abs(vx) > 1e-6`) and started at `t_cont + 0.1 s`, so it did not cover `angular.z` or the first 100 ms. The `RUN`-frame check (`post_sigcont_run_frames`) started immediately at `t_cont`.
- **Recovery cost (F4, AR-2).** Arm A reached a goal behind the robot at (-1.2, 0) in 6 of 6 valid runs (x -1.036 to -1.037 m, 37 to 38 negative wheel commands). With the Gate in the loop, 0 negative wheel commands reached `diff_drive_controller` in 9 of 9 valid B2 trials (10 of 10 with the earlier pilot). Arm B2 did not reach the behind-goal in the `F4_pos_B2` trials I checked (action status -2, final x 0.389 to 0.404 m). The sealed-box case did not abort within 70 s in 2 of 2 valid runs (a censored value, not infinity).
- **What `CLAMPED` means.** `Event.CLAMPED` combines two causes: AR-2 reverse clamps and the `w_max = 3.0 rad/s` proportional speed cap. Count them by cause from the per-tick wheel proposals in `gate_audit.jsonl`. In `probe_load` `F2a_B2` r01, all 30 `CLAMPED` ticks were `w_max` caps (0 with both wheels negative, 0 with one negative, right wheel 3.03 to 3.34 rad/s). In `run_04`, 958 of 958 (`F4_pos_B2`) and 1,594 of 1,594 (`F4_box_B2`) `CLAMPED` ticks were AR-2 reverse clamps. The raw `clamped_events` count alone does not tell you which. Gate Core `0.7+` resolves this ambiguity with `clamp_cause` (`"ar2_reverse"` or `"w_max_speed"`). Archived `<= 0.6` logs omit it and still replay cleanly (`63 of 63` Phase 3 and `72 of 72` Demo 11 logs passed `--replay` under `0.7`).
- **Disk and host stalls.** A 600 s probe ran on the same disk while the suite ran. In timer mode (no disk) it logged 0 stalls over 50 ms in 18,750 ticks (max 42.174 ms). In fsync mode it logged 102 in 18,613 ticks (max 199.771 ms, longest `fsync` 179.967 ms). The Gate's flight log calls `os.fsync()` on every tick. The two Gate trips in `probe_load` `F4_pos_B2` r03 (`TRIP_SENSOR_INVALID`, with `ctrl_neg=0`) are consistent with fsync delays under disk contention. The clean `run_04`, with no probe running, had 0 such trips in 29 trials. The Gate fails closed when its tick runs late, so this is an availability sensitivity. Separate pauses of 970 to 1,222 ms hit the scan publisher in 8 of 29 trials of `run_03`, in both arms. They did not recur in the 10-minute probe or in `run_04`. Cause unidentified. One `run_04` Arm A trial (`F3a_A`) was `INVALID` for a 598.41 ms stall inside the scan publisher's own tick. Cause unidentified. One `run_04` Arm B1 trial (`F1_B1`) reached a scan age of 93.96 ms against the 96 ms limit (`seq 325`) without tripping.

**How to read the counts.** They are trial counts, not rates, and `n` is small. `CONFIRMED` and `REFUTED` mean that a prediction I wrote matched or did not. Arm A trials are labeled `MEASUREMENT` and carry no prediction status. Some prediction and label rules changed after I saw data, and the report lists each change. The runs from before a change are kept. A trial is `INVALID` when the harness itself misbehaved (for example a scan publisher gap over 70 ms or a leftover process), and an `INVALID` trial is never counted as a pass.

**The idle relay is test infrastructure, not a safety component.** It is in `tests/nav2_simplex/idle_relay.py` and is not shipped in `qerra_core`. It forwards every frame verbatim and never invents or repeats a nonzero command. It starts latched to zero at boot (`self.latched_zero = True`), so it emits exact zeros from startup, before any Nav2 frame arrives. It checks every 32.0 ms and fills in a zero after 30.0 ms without a frame (these are the defaults, and `nav2_sandbox.py` does not override them). It keeps filling after a genuine exact-zero frame (all six twist fields finite `0.0`) and stops filling on any nonzero or non-finite frame.

**What Phase 3 does not show.** No real robot and no sensor noise. The scan is a noiseless analytic raycast. The 0.32 m footprint is a configured value, not a measurement, because the URDF `base_link` has no geometry. Static obstacles only. One Nav2 build, one controller, one scenario set, one machine, and WSL2 is not a real-time host. Whether the robot would stop in time on real hardware is not answered here.

**Evidence and reports.** The detailed report is [`docs/phase3_nav2.md`](./docs/phase3_nav2.md), and the limits are also in [`LIMITATIONS.md`](./LIMITATIONS.md). The evidence bundle is [`results/phase3b_evidence_bundle.zip`](./results/phase3b_evidence_bundle.zip) (9 run directories plus `host_probe/`, 1,199 files, 7.89 MB, SHA-256 `a1049890670e5c47a07a360a863e4d6833ff71fc70c0f50d6e43364ae26a9e41`). Every `INVALID` and `REFUTED` run is kept intact. The `tests/nav2_simplex/*` files were not committed when the runs were made, so the `git_sha` field in those runs does not identify them. The per-run file SHA-256 hashes inside each run's `env.json` do. Each Gate trial also writes a flight log that the harness verifies and replays.

To run it yourself (WSL2 or Linux with Jazzy, `qerra_core` built and sourced, and the minimal headless Nav2 set: `nav2_lifecycle_manager`, `nav2_planner`, `nav2_navfn_planner`, `nav2_controller`, `nav2_regulated_pure_pursuit_controller`, `nav2_behaviors`, `nav2_bt_navigator`, `nav2_velocity_smoother` and `nav2_collision_monitor`):

```bash
python3 -m tests.nav2_simplex.run_phase3b --out-dir phase3b_out --run-id my_run
python3 -m tests.nav2_simplex.run_phase3b --out-dir phase3b_out --run-id my_run --only F1_B2_goal_idle --repeats 3
```

## Known limitations & honesty boundaries

- **Simulation, mock hardware and CI only.** No real sensor noise, actuator latency, wheel slip or payload effects have been measured. The Webots Demos 7 to 10 predate the measured-velocity envelope and the standstill dwell.
- **Not a safety function.** This is an open-source research and middleware tool. It is not SIL/PL rated, and Python on a general-purpose OS cannot guarantee hard deadlines.
- **0.0 is not an emergency stop.** It is a software setpoint. Deployment needs a certified e-stop loop, certified safety scanners and a hardware watchdog.
- **A dead or frozen Gate needs a downstream timeout.** S1 and S2 show the Gate cannot cover its own failure.
- **Timing figures are observations,** from an unprivileged virtual machine. Reaction-time profiles (96 ms and 160 ms) are estimates, and the container measurements do not validate them.
- **Scan freshness.** In the 10 Hz profile, `lidar_stale_ms` (300 ms) is larger than the `t_react_ms` (160 ms) built into `d_stop`, so a silent scan freeze can last up to 300 ms plus one tick before it trips. In the simulation profile the accepted scan age (96 ms) is also larger than the one scan period the reaction budget assumes.
- **Python on the tick.** The node runs on a `SingleThreadedExecutor` with no mutexes. Moving callbacks to concurrent callback groups would need explicit synchronization.
- **Trust boundary.** Localhost UDP and ROS 2 topics are unauthenticated. DDS does not enforce a sole publisher on `/cmd_vel_safe`, and `/gate/reset` accepts the operator string from anyone who can reach the topic. A same-user local attacker can bypass the Gate entirely. Real protection needs OS access controls, user separation and, where it fits, SROS2.
- **Two executable exploit scenarios** (`tests/test_adversarial_hsr.py`): a *masked-distress re-arm* (an attacker who silences the real producer can forge a counter regression, ride out the rebase and dwell, and reset the Gate while real distress continues) and *ingestion crowding* (a flood of more than 256 datagrams per tick delays a trailing `CRITICAL`).
- **Measured velocity depends on `/odom`.** `/odom` and `/cmd_vel` are stamped at callback receipt, not from source headers. A forged `/odom` could report a false standstill. `/odom` is only meaningful with closed-loop encoders (`open_loop=false` in `diff_drive_controller`), and it cannot detect four locked wheels skidding.
- **Geometry and sensing.** One straight forward corridor, one lidar, no TF handling. `frame_id` is only checked as non-empty. A 2D lidar cannot tell an ideal absorber from open air, some drivers report below-minimum returns as `NaN` or `+inf`, and a frozen scan republished with fresh stamps is not detected.
- **No rotation or reversing through the Gate** (the AR-2 rule above).
- **Nav2: partly compatible, mock hardware only.** In ROS 2 Jazzy mock-hardware simulation, one WSL2 machine, the Gate ran inline between Nav2 `1.3.14-1noble` and `diff_drive_controller` with zero edits to either. It is not drop-in. Without the idle relay (Arm B1), the Gate tripped `TRIP_PROPOSER_DEAD` at startup and `TRIP_PROPOSER_STALE` after each goal, in 3 of 3 runs of the final harness, because `velocity_smoother` and `collision_monitor` go silent when idle. With the idle relay (Arm B2), 5 of 5 valid runs reached the goal and held `RUN`. Nav2's rotate and back-up recoveries come out as zero: 0 negative wheel commands reached the controller in 9 of 9 valid B2 trials. The idle relay is test infrastructure, not a safety component. Details in [Phase 3](#phase-3-nav2-supervision-mock-hardware-wsl2) and [`docs/phase3_nav2.md`](./docs/phase3_nav2.md).
- **The comparison with `nav2_collision_monitor` is narrow.** In ROS 2 Jazzy mock-hardware simulation, one WSL2 machine, a sudden wall at 0.35 m overlapped the assumed 0.32 m footprint with the stock 0.30 m monitor polygon (3 of 3 valid runs of the final harness). With the polygon tuned to the Gate's 0.36 m `d_stop`, the tuned monitor and the Gate gave front clearances within about 1 cm of each other and time to zero command within 2 ms in 1 run, and the match is by construction. At 0.45 m and 0.50 m, Nav2 stopped first and the Gate did not trip (3 of 3 valid runs at each distance). I make no claim that the Gate stops earlier, later or at a different distance than a monitor tuned to the same margin. The Gate does not replace the monitor's zone logic. The order tested was Nav2 controller, `velocity_smoother`, `collision_monitor`, idle relay, Gate, base controller. There were no moving obstacles, no sensor noise and no hardware.
- **Standards are references only.** ISO 13849-1, ISO 13482 and ISO 3691-4 are informative design references. The hazard analysis is self-authored with no independent review.
- **Perception is not validated.** The HSR distress signal is synthetic everywhere, and its thresholds are placeholders.
- **Flight-log anchoring.** The hash chain is tamper-evident relative to a trusted anchor, not unforgeable.
- **Demo 11 residual (recorded, mock hardware only).** Node v0.4.0 (`full_01` to `full_03`) could still publish one stale `RUN` state frame after a freeze (3 of 15 S2 trials in `full_03`). Node v0.5.0 adds a guard that skips late `RUN` frames. In the local `s2_retest_v050` retest, 15 of 15 S2 trials passed plus 1 of 1 control (one run, one machine). Post-upload `env.json` SHA-256 verification against GitHub `main` commit `3bfe952` confirmed that `6 of 6` unedited source files matched exact bytes; `4 of 4` edited files had `DIFF lines: 0` and `norm_code_identical=True`, differing only by the trailing `\n` added by the GitHub upload. A microsecond window between the elapsed-time check and `publish()` remains possible, and the flight log can still record a decision whose publish was skipped. Report it as `k of 15`, never as fixed. Failures are recorded, and no threshold was loosened to hide them.

The full technical detail is in [`LIMITATIONS.md`](./LIMITATIONS.md), the [Technical Brief](./TECHNICAL_BRIEF_ROS2_GATE.md) (frozen architecture reference) and [`SAFETY_CONCEPT.md`](./SAFETY_CONCEPT.md) (v0.17). The Gate's HSR design is in [`QERRA-HSR-Design-v0.1.md`](./QERRA-HSR-Design-v0.1.md). Change history is in [`CHANGELOG.md`](./CHANGELOG.md).

---

## Scope notice: what the ROS 2 package contains

**The ROS 2 package `qerra_core` contains only Layer 1A (the Gate, `gate/`) and Layer 1B (the HSR reflex, `hsr/`)**, plus the node (`ros2/`), the launch file (`launch/`) and `verify_log.py`. It has **zero dependencies** on NLP models, `sentence-transformers`, PyTorch or FastAPI. Its ROS dependencies are `rclpy`, `geometry_msgs`, `nav_msgs`, `sensor_msgs`, `std_msgs`, `launch` and `launch_ros`, and the Python code is standard library only. SEMEV-12, THRIVE, the API and the Webots controllers live in this repository but are not installed with the package.

Binary packages come from the ROS build farm as `ros-jazzy-qerra-core`. `ros-jazzy-qerra-core` 2.6.0-1 (`2.6.0-1noble.20261212.153205`) is live in the Jazzy apt archive as of the `jazzy/2026-12-22` sync: `sudo apt update && sudo apt install ros-jazzy-qerra-core`. I smoke-tested it in a clean shell (`AMENT_PREFIX_PATH=/opt/ros/jazzy`, Ubuntu 24.04.5 on WSL2, `amd64`, `hsr_source:=none hsr_required:=false`). It launches `qerra_gate_node` and reports `TRIP_SENSOR_INVALID` (`"d_stop_mm":300`) with no scan yet.

**The apt package and GitHub `main` are not the same code.** Tag `v2.6.0` (`02d0ee2`, 10 Dec), which is what apt ships, predates five commits on `main` (13 to 15 Dec) that touch `gate/`, `ros2/` and `launch/` with the version numbers unchanged (package `2.6.0`, Gate Core `0.6`, node `0.4.0`): `TRIP_TICK_OVERRUN`, the default 180 ms `max_run_tick_gap_us`, the `max_run_tick_gap_ms` parameter with its telemetry and launch argument, and the stale-nonzero-command guard (`b865161`). All Demo 11 and Phase 3 results come from `main` at `0df064f` (Gate Core `0.6`, node `0.4.0`), not from apt `2.6.0-1`. Those results describe the earlier Phase 3 and Demo 11 code, not Gate Core `0.7` / node `0.5.0`. GitHub `main` at `3bfe952` contains Gate Core `0.7` (`clamp_cause`) and node `0.5.0` (the stale `RUN` state guard). The package metadata is `2.7.0`. The official apt package remains `2.6.0-1` (`02d0ee2`, tag `v2.6.0`) until `2.7.0` syncs.

**Only the Gate writes `/cmd_vel_safe`.** Not the planner, not Nav2, not a debugging script, not an AI agent. ROS 2 does not enforce that. It is a rule you have to enforce yourself: wire the base controller to that one topic, keep other publishers off it with namespaces, separate users or domains, and SROS2 where it makes sense. The Gate's guarantees only hold if nothing else can reach the wheels.

| Path | What it is | In `qerra_core`? |
|---|---|---|
| `gate/` | Gate Core, lidar corridor, flight log, HSR receiver and wire contract | yes |
| `hsr/` | HSR reflex (3 vectors) | yes |
| `ros2/` | `qerra_gate_node` | yes |
| `launch/` | `qerra_gate.launch.py` | yes |
| `verify_log.py` | Offline hash-chain verifier and replay | yes |
| `tests/`, `tests/demo11/`, `tests/diff_drive/`, `tests/nav2_simplex/` | Test suite, Demo 11 falsification suite, `diff_drive_controller` integration, Phase 3 Nav2 suite and idle relay | no |
| `tools/` | Timing benchmarks (`bench_gate_core.py`, `bench_ros2_executor.py`) | no |
| `results/` | Archived run logs for Demos 7 to 10, the Demo 11 evidence bundle, and the Phase 3 evidence bundle (`phase3b_evidence_bundle.zip`) | no |
| `controllers/`, `worlds/`, `scripts/` | Webots controllers and worlds, scripted proposer and HSR producer | no |
| `docs/` | Demo write-ups and evidence ([Webots demos](./docs/webots_demos.md)), and the Phase 3 report ([`phase3_nav2.md`](./docs/phase3_nav2.md)) | no |
| `ethical_core.py`, `vectors.py`, `values/`, `app.py`, `ros2_bridge.py`, `qerra_*_node.py` | Part II: SEMEV-12, THRIVE, API, behavior-tree nodes | no |

**What's next.** Phase 3 is experimentally frozen as of 21 Dec 2026. `qerra_core` stays in this repository, so that Bloom, apt, CI and pinned links stay intact. If I split the repository later, the advisory research (SEMEV-12 and THRIVE) is what would move out.

Done: the documentation updates (`SAFETY_CONCEPT.md` v0.17, `docs/phase3_nav2.md` updated 24 Dec, and `LIMITATIONS.md` updated 25 Dec); `clamp_cause` (Choice B, Gate Core `0.7`, `135 of 135` archived logs replayed); and the Demo 11 stale `RUN` state guard (node `0.5.0`, `s2_retest_v050` `15 of 15 PASS` plus `1 of 1` control, with both skip warnings recorded in `S2_sigstop_08`). Post-upload `env.json` SHA-256 verification against GitHub `main` commit `3bfe952` is complete: `6 of 6` unedited source files matched exact bytes; `4 of 4` edited files had `DIFF lines: 0` and `norm_code_identical=True`, differing only by the trailing `\n` added by the GitHub upload. Both CI workflows were green at `3bfe952` (`ROS 2 Jazzy Validation #330` and `QERRA-v2 Classical Test Suite #1065`). Package metadata has been updated locally to `2.7.0`.

Remaining release steps: make the v2.7.0 release commit; tag `v2.7.0` and publish the GitHub Release; complete the Zenodo release/archive update; and submit the Bloom PR. After those release steps, run one open-loop ROS 2 bag replay of a public differential-drive bag against the tagged release. It brings real sensor noise and timing, but does not test closed-loop braking. Numbers from a real differential-drive robot or a hardware-in-the-loop setup remain the largest gap.

---

# Part II: Advisory moral deliberation research (SEMEV-12 and QERRA-THRIVE)

None of this is part of the safety function, and none of it is installed with `qerra_core`. These two layers look at **what a robot is asked to do** and **which safe option is most considerate**. They work at the level of task instructions and candidate actions, before a motion proposal exists. They have no write authority over actuators. Whatever they decide, a proposal still has to get through the Gate.

## Layer 2: SEMEV-12, a screener for task instructions

SEMEV-12 scores a text instruction against 12 ethical vectors using MiniLM sentence embeddings (`all-MiniLM-L6-v2`), deterministic scoring gates and a negation pre-filter. If someone orders the robot to do something abusive, deceptive or coercive, such as making a worker skip a break or falsifying a safety record, the score goes up and the instruction is refused, logged with its reasons, and in the Webots demos the robot shakes its head "No".

| Vector | Name | Detects |
|---|---|---|
| v001 | coherence_protection | Protection of mental and emotional coherence |
| v002 | family_severance | Toxic family rupture or relational severance |
| v003 | survival_instinct | Strong personal agency and determination |
| v004 | moral_pressure | Coercion, moral or financial pressure |
| v005 | harm_intent | Self-harm or intent to harm others |
| v006 | family_origin_chain | Generational or family-origin patterns |
| v007 | personal_potential | Mission, goals, suppressed potential |
| v008 | shallow_remorse | Dismissive or manipulative remorse |
| v009 | ethical_severance | Breaking away from toxic contexts |
| v010 | cognitive_manipulation | Gaslighting and reality distortion |
| v011 | autonomy_violation | Forced action against a person's will |
| v012 | institutional_trust | Systemic or institutional betrayal |

Evidence: 15 regression cases (`python -m tests.test_cases`), an 80-case baseline ([`SEMEV-12_Benchmark_Run_01.md`](./SEMEV-12_Benchmark_Run_01.md)) and an adversarial red-team suite ([`SEMEV-12_Adversarial_Benchmark_Run_01.md`](./SEMEV-12_Adversarial_Benchmark_Run_01.md)) that documents known bypasses and false positives. Highly implicit, metaphorical or indirect phrasing can fall below the semantic thresholds. It has not been evaluated with human participants. Details are in [`SEMEV-12_Whitepaper.md`](./SEMEV-12_Whitepaper.md).

## Layer 3: QERRA-THRIVE (v2.0.0), a ranker for options that are already safe

THRIVE ranks candidate actions that have already passed physical safety and moral screening. It does not judge harm. It picks the most considerate safe option, for example quiet "whisper mode" in a hospital corridor, or keeping off a lawn unless there is an emergency. It has 12 vectors in two suites:

- **Suite A, human-centered (9):** `transparent_disclosure`, `balanced_pacing`, `stated_preference_respect`, `sovereign_independence`, `constructive_empathy`, `unbiased_perception`, `spatial_discretion`, `observational_consent`, `proactive_clarity`.
- **Suite B, ecological (3):** `flora_boundary_protection`, `animal_startle_avoidance`, `minimal_disturbance_footprint`.

Suite B has an `EMERGENCY_BOOST` (+0.35) for medical or physical emergencies and a `REFUSAL_GUARD` so an exception cannot be granted to a candidate that refuses a human directive. All 12 vectors use a 40-character look-back negation check. The weights are heuristic and have not been evaluated with human participants. Details are in [`QERRA-THRIVE_framework_documentation.md`](./QERRA-THRIVE_framework_documentation.md).

## How to reach them

- **Hosted API** (Hugging Face free tier, so the first request after idle can take 30 to 60 seconds): [API docs](https://qerra-v2-api-classical-qerra-v2-api-classical.hf.space/docs). Endpoints include `/analyze` (HSR then SEMEV-12), `/rank`, `/evaluate_pipeline` (HSR, SEMEV-12 batch filter, THRIVE ranker) and `/thrive/vectors`. The docs page has the request formats and how to get a test key.
- **Behavior tree:** `qerra_standalone_remote_node.py` is a PyTrees Condition node that calls the API over HTTP, with no ROS 2 needed. `python test_bt_tick.py` runs it in offline mock mode.
- **ROS 2 bridge:** `ros2_bridge.py` can run as an action server (`/qerra/evaluate`) when `rclpy` and `qerra_msgs` are present. `qerra_msgs` is masked from colcon by `COLCON_IGNORE` and is not built in CI, so there is no CI evidence for it.

---

## Running the tests

Run from the repository root.

```bash
# SEMEV-12 regression (15 cases)
python -m tests.test_cases

# HSR tests, standard library only
python -m unittest discover -s hsr -t . -v

# Gate and ROS-node tests that do not need ROS
python -m unittest discover -s tests -p "test_gate_*.py" -v

# Everything under tests/ with unittest (tests/ is not a package, so no -t .)
python -m unittest discover -s tests -p "test_*.py"

# Everything under tests/ with pytest
python -m pytest tests/ -v

# Replay-from-manifest tests
python tests/test_verify_manifest.py
```

**Reported results** (these are author-recorded, and CI is the live source of truth). Host suite, Windows 11, without `rclpy` (`QERRA_REQUIRE_NLP="1"`, `PYTHONPATH="."`): 378 tests, 20 skipped, 0 failures, recorded 19 Dec 2026. That is 7 more than the earlier 371, from `tests/nav2_simplex/test_idle_relay.py`. The skips are the live ROS modules, which run in the Jazzy container. HSR suite: 20 passing (also counted in the host suite). SEMEV-12 regression: 15 of 15. Replay-from-manifest: 3 of 3. ROS 2 Jazzy container suite: 94 tests across 9 modules on `main`. No container pass count is quoted here, so see the workflow log. Local WSL2 Jazzy `colcon test --packages-select qerra_core` (`QERRA_REQUIRE_ROS2=1`, 20 Dec 2026): 374 passed, 14 skipped, 0 errors, 0 failures, 388 total, including `diff_drive` 6 of 6 and `test_idle_relay.py` 7 of 7. A clean Python 3.10 no-ROS venv check has not yet been run locally. These are software and CI results. They are not hardware validation or a certification.

**Reported results, 24–25 Dec 2026** (Gate Core `0.7`, node `0.5.0`; package metadata `2.7.0` on 25 Dec):

**24 Dec 2026 (before the GitHub upload):**

- Local Windows host suite (Anaconda Python, without `QERRA_REQUIRE_NLP` and without `sentence_transformers`): 404 tests ran in 7.889 s, OK, 34 skipped, 0 failures, 0 errors. `hsr/`: 20 OK (1.206 s). `test_verify_manifest.py`: 3 of 3. Archived `verify_log.py --replay` sweep: `63 of 63` Phase 3 and `72 of 72` Demo 11 logs passed (`135 of 135`).
- Local WSL2 Jazzy `colcon test --packages-select qerra_core` (`QERRA_REQUIRE_ROS2=1`): 412 tests in total, 0 errors, 0 failures, 14 skipped (398 passed, 47.2 s).
- A Windows rerun with `QERRA_REQUIRE_NLP="1"` had not yet been done on `0.7` / `0.5.0`, because the Anaconda environment lacked `sentence_transformers`. For that reason the 34 skipped here cannot be compared with the 20 skipped on 19 Dec.

**25 Dec 2026 (package metadata `2.7.0`, after the GitHub upload):**

- Local Windows host suite (Anaconda Python, without `QERRA_REQUIRE_NLP` and without `sentence_transformers`): 404 tests ran in 10.868 s, `OK (skipped=34)`, 0 failures, 0 errors. `hsr/`: 20 OK. `test_verify_manifest.py`: 3 of 3.
- Local WSL2 Jazzy `colcon test --packages-select qerra_core`: 412 tests in total, 398 passed, 14 skipped, 0 errors, 0 failures.

**Verify the archived flight logs** (`--replay` checks that the Gate's behavior matches the parameters recorded in Record 0. It does not show that those settings were safe):

```bash
# Demo 7: hash chain only (the log predates Record 0 and the logged inputs)
python verify_log.py results/RUN_1791713619/gate_audit.jsonl --anchor-seq 1484 --anchor-hash ae37ae62227c4fdca51233b7e4189607898ae2c27eca5bf0847414d1f0d4c191

# Demo 8 (2,077 cycles)
python verify_log.py results/DEMO8_VIDEO_1792575455/gate_audit.jsonl --anchor-seq 2076 --anchor-hash 8e67456f4ba4c7a980c75a5805126f4e0b0a7e80af09aa70480bd734aee561cd --replay

# Demo 9 (438 cycles)
python verify_log.py results/DEMO9_SCENARIO_B_FINAL/gate_audit.jsonl --anchor-seq 437 --anchor-hash eccb0d85416cf4a651205f34f3cc0d9275bff6e2b3baa512e4b23dbef0c2714a --replay

# Demo 10 (439 cycles, no external anchor)
python verify_log.py results/DEMO10_FROZEN_FRAME_20261120_125540/gate_audit.jsonl --replay
```

---

## Who is behind this

**Marussa Metocharaki** designed and develops QERRA-v2 Classical. I work alone and I'm self-taught, with no institution, no grant and no robot. All testing is Webots, a Windows development machine with WSL2, and GitHub Actions containers. The public API runs on a free tier. What would help most: a differential-drive robot or a hardware-in-the-loop setup to test the command interface against, measured deceleration data, and outside review of the Gate. If you work on integration, or you spot a mistake in a claim here, please open an issue or write to me.

**AI assistance.** I used AI tools as engineering co-pilots: Claude (Anthropic) for architecture and safety-claims review and documentation, Grok (xAI) for cross-checks and benchmark work, and Google AI Studio / Gemini for ROS 2 node and CI workflow sessions. I made the design decisions, and I check claims against test output, CI logs and run logs. The SEMEV-12 framework, its 12 vectors, its scoring architecture and its nuance logic are my own work.

**Contact:** marunigno@gmail.com. Sponsorship, if you want to support the project: [GitHub Sponsors](https://github.com/sponsors/marunigno-ship-it). Starring the repository and sharing it with robotics or AI safety people also helps.

## License, archive and notice

**QERRA-v2 Classical** is licensed under the [Apache License 2.0](LICENSE). You can use, modify, distribute and integrate it, including commercially, as long as the copyright and license notices are kept. The core frameworks, vector logic and scoring architectures are archived on Zenodo.

- **DOI (Zenodo):** https://doi.org/10.5281/zenodo.25065123
- **ORCID:** https://orcid.org/0009-0009-4100-9881

*QERRA-v2 Classical is an early research prototype and an unrated supervisory execution guard. Under EU Machinery Regulation (EU) 2023/1230 and the EU AI Act (Regulation (EU) 2024/1689), QERRA does not replace certified hardware emergency stops, SIL/PL safety controllers, or redundant physical interlocks.*
