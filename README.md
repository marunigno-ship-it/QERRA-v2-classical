# QERRA — Classical Supervisory Robotics Architecture

**ROS 2 Jazzy | Deterministic Supervisory Gate | QERRA-HSR Reflex Companion**

[![Version](https://img.shields.io/badge/version-2.6.0-blue)](https://github.com/marunigno-ship-it/QERRA-v2-classical/releases/tag/v2.6.0)
[![ROS 2](https://img.shields.io/badge/ROS%202-Jazzy-blue)](https://docs.ros.org/en/jazzy/)
[![License](https://img.shields.io/badge/License-Apache%202.0-blue)](LICENSE)
[![Python](https://img.shields.io/badge/Python-standard%20library-blue)](https://www.python.org/)

QERRA is an independently developed robotics research project. Its ROS 2 package provides a deterministic supervisory velocity gate and a companion reflex layer for differential-drive mobile robots.

The physical execution components are separated from the higher-level research frameworks. The Gate controls velocity commands. The reflex layer supplies additional distress information. Neither depends on a language model or a semantic evaluation service.

**Main components:**

- **Layer 1A — Supervisory Gate:** `gate/gate_core.py`, version 0.6.
- **Layer 1B — QERRA-HSR:** `hsr/`, version 0.1.
- **ROS 2 integration:** `qerra_gate_node`, version 0.4.0, in the `qerra_core` package, version 2.6.0.

---

# PART I — THE SUPERVISORY GATE AND REFLEX

## 1. The problem: people and mobile robots sharing physical space

A 70–100 kg autonomous mobile robot operating in a hospital, warehouse or public building is not just another software application.

It shares physical space with people who may have little warning of a software failure or a delayed command.

A hospital patient, a warehouse employee and a member of the public should not have to rely on the hope that a navigation planner or neural network will never lag, produce an unsuitable velocity proposal or stop responding at the wrong moment.

Navigation planners solve navigation problems. Behaviour trees coordinate tasks. AI systems interpret instructions and select actions.

Their purpose is mission execution and decision-making, not the enforcement of physical stopping limits.

QERRA treats their velocity outputs as proposals outside the physical safety decision boundary. This is an architectural classification, not an assumption that those systems are malicious or badly designed.

The Gate evaluates the proposed motion against its configured physical constraints before allowing the command to reach the base controller.

The design uses three basic principles:

1. A deterministic stopping envelope based on commanded and measured forward speed.
2. Fail-closed state transitions and a latched recovery procedure.
3. An auditable record of the decisions made by the supervisory component.

The intended relationship is straightforward:

**The planner proposes. The Gate checks. The base controller executes.**

This is a research prototype, not a demonstration that a complete mobile robot can be made safe through software alone.

## 2. Layer 1A — Deterministic Supervisory Gate

**Implementation:** `gate/gate_core.py`  
**Core version:** 0.6  
**Dependencies:** Python standard library only.

The Gate Core is a pure Python state machine. It contains no ROS 2, TF2, machine-learning or external framework dependencies.

Its job is to evaluate velocity proposals and decide whether the proposed wheel motion is permitted.

### 2.1 Dynamic stopping envelope

The Gate uses a forward stopping-distance calculation:

\[
d_{\text{stop}}(v_{\text{ref}})=
\left\lceil\frac{v_{\text{ref}}^2}{2a_{\text{design}}}\right\rceil
+
\left\lceil v_{\text{ref}}\cdot t_{\text{react}}\right\rceil
+
margin
\]

Where:

| Variable | Meaning |
|---|---|
| \(v_{\text{ref}}\) | Reference forward speed in mm/s |
| \(a_{\text{design}}\) | Configured deceleration assumption: 500 mm/s² |
| \(t_{\text{react}}\) | Configured reaction allowance in seconds |
| `margin` | Fixed additional allowance: 300 mm |

The reference speed is:

\[
v_{\text{ref}}=\max(v_{\text{cmd}},v_{\text{meas}})
\]

This matters because commanded velocity and actual forward movement are not necessarily the same.

If the command drops while the robot is still moving, using only the new command could underestimate the stopping envelope.

The measured forward speed is derived from differential-drive wheel feedback supplied through `/odom`.

For the forward-motion calculation, in-place rotation does not count as forward translation.

If odometry is missing, stale or invalid, the measured-speed contribution falls back to zero and the calculation uses the commanded speed. This is an important dependency on the quality of the odometry source.

The design parameters currently use:

- Deceleration assumption: 0.5 m/s².
- Additional margin: 300 mm.
- Nominal control tick: 32 ms (31.25 Hz).

Two reaction-time profiles are exposed by the ROS 2 node:

| Profile | Reaction allowance | LiDAR period | LiDAR stale limit |
|---|---:|---:|---:|
| Simulation | 96 ms | 32 ms | 96 ms |
| 10 Hz scanner configuration | 160 ms | 100 ms | 300 ms |

These are configured engineering allowances, not measured physical reaction-time bounds.

### 2.2 Fail-closed state machine

The Gate uses explicit operating states:

| State | Meaning |
|---|---|
| `RUN` | Valid proposals may be evaluated and passed through the configured limits. |
| `TRIPPED` | A fault or hazard has caused a latched stop condition. |
| `AWAITING_RESET` | The clear-dwell condition has been satisfied; operator reset is still required. |
| `FAULT` | The ROS 2 node has encountered an exception in its control tick and latched a node fault. |

The Gate starts latched.

Relevant trip conditions include:

- Obstacle breach.
- Invalid or stale sensor information.
- Invalid or stale velocity proposals.
- Proposer timeout (150 ms).
- Clock anomalies.
- Critical or invalid HSR telemetry when HSR is required.
- Flight-log write, flush or `fsync()` failure when flight logging is enabled.

A trip produces a zero wheel-command setpoint and latches the Gate.

The Gate does not attempt to generate an open-loop braking trajectory. The base controller remains responsible for its own motor response and deceleration behaviour.

### 2.3 Recovery and operator reset

Recovery requires:

1. The monitored hazard conditions to clear.
2. A continuous 1.0-second clear-dwell period.
3. An explicit operator reset through `/gate/reset`.

An optional standstill-qualified recovery condition is also implemented.

When `standstill_required=True`, the Gate checks measured wheel standstill using `/odom` during the recovery dwell. It checks again while waiting in `AWAITING_RESET`.

If the wheels are moving beyond the configured tolerance, or a required wheel measurement is missing, the Gate returns to `TRIPPED` and restarts the dwell.

The default is:

`standstill_required=False`

Therefore, standstill qualification must be deliberately enabled in the launch configuration.

Even after an accepted reset, the Gate keeps the wheel command at zero for that cycle. Motion can resume on the next `RUN` cycle.

### 2.4 LaserScan metadata validation

The ROS 2 wrapper validates each incoming `sensor_msgs/LaserScan` before passing ranges into the Gate.

The validator checks ten metadata conditions:

| # | Check | Purpose |
|---:|---|---|
| 1 | `metadata_missing` | Required scan metadata is absent. |
| 2 | `beam_count_mismatch` | The number of beams does not match the configured geometry. |
| 3 | `stamp_invalid` | Invalid timestamp, including nanosecond values outside the valid range. |
| 4 | `frame_id_invalid` | The frame identifier is missing or invalid. |
| 5 | `angle_increment_invalid` | The angular increment is invalid. |
| 6 | `angle_bounds_invalid` | The minimum and maximum angles are invalid. |
| 7 | `fov_mismatch` | The observed field of view does not match the configured value. |
| 8 | `angle_increment_inconsistent` | The angular span is inconsistent with the increment and beam count. |
| 9 | `scan_not_centered` | The scan is not sufficiently centred for the assumed corridor geometry. |
| 10 | `range_limits_invalid` | The declared range limits are invalid. |

The validator also applies REP-117 range-bound handling using `range_min` and `range_max`.

An invalid scan is discarded and causes `TRIP_SENSOR_INVALID`.

The validator checks metadata and range consistency. It does not establish that the LiDAR is physically working correctly or that every reported range corresponds to a real obstacle.

The obstacle filter itself uses a fixed, straight forward corridor rather than a complete swept-volume model.

See [`gate/gate_lidar.py`](./gate/gate_lidar.py) and the ROS 2 metadata tests.

## 3. Layer 1B — QERRA-HSR Reflex Companion

**Implementation:** `hsr/`  
**ROS 2 receiver:** `gate/hsr_receiver.py`  
**ROS 2 compatibility module:** `ros2/hsr_receiver.py`

QERRA-HSR supplies an additional reflex signal for assistive and healthcare mobile cobot applications.

Its three named vectors are:

| Vector | Purpose |
|---|---|
| `immediate_physical_distress` | Represents an immediate physical distress signal. |
| `human_isolation` | Represents a detected isolation condition in the monitored context. |
| `environmental_hazard_proximity` | Represents proximity to a specified environmental hazard. |

The design uses ISO 13482 as an informative reference for assistive and personal-care robot considerations. No ISO conformity or certification is claimed.

### 3.1 Reflex states

The HSR component produces three states:

- `CLEAR`
- `MONITOR`
- `CRITICAL`

When a valid `CRITICAL` state reaches the Gate, it causes a latched trip.

The Gate evaluates the signal on its nominal 32 ms control cycle. This is a control-cycle design interval, not a guarantee of end-to-end sensor-to-actuator response within 32 ms.

In the current implementation, `MONITOR` does not impose an additional velocity cap while the Gate is in `RUN`. While the Gate is already in `TRIPPED` or `AWAITING_RESET`, `MONITOR` prevents recovery dwell completion and operator reset acceptance.

### 3.2 HSR stream monitoring

Incoming telemetry passes through a pure-Python stream monitor.

It checks:

- Observation sequence progression.
- Repeated or frozen observation identifiers.
- Counter regressions associated with producer restarts.
- Invalid telemetry.
- Stale heartbeat conditions.
- Controlled recovery from a counter rebase.

The receiver requires all six wire fields:

`obs_id`, `t_obs_us`, `t_emit_us`, `distress_permille`, `hazard_proximity`, and `persons_nearby_count`.

A repeated `obs_id` can latch frozen-frame detection.

A counter rebase is accepted only after:

- At least five qualifying control ticks.
- At least 160 ms of elapsed observation time.

During a fault or rebase dwell, the receiver does not present an invalid stream as a fresh `CLEAR` state.

The stale HSR heartbeat threshold is 96 ms in the simulation profile.

### 3.3 Input options

The ROS 2 node supports two HSR input routes:

- UDP datagrams, default port 5008.
- ROS 2 topic input, `/hsr/telemetry`, using `hsr_source="topic"`.

The topic route uses an in-memory receiver queue and does not open a UDP socket.

The queue is bounded at 256 payloads. An overflow is recorded and fails closed when HSR is required.

The telemetry is synthetic or injected in the current demonstrations. There is no validated live perception system producing HSR distress information.

The thresholds are author-selected engineering placeholders. They have not been calibrated against real sensor streams or a human population.

**Naming clarification:** QERRA-HSR is the name of this project's own reflex component. It has no connection to Toyota's Human Support Robot.

See [`QERRA-HSR-Design-v0.1.md`](./QERRA-HSR-Design-v0.1.md).

---

## 4. ROS 2 Jazzy Integration

**Package:** `qerra_core`  
**Node:** `qerra_gate_node`  
**Node version:** 0.4.0  
**Build type:** `ament_python`  
**Target distribution:** ROS 2 Jazzy

The ROS 2 wrapper connects the pure Gate Core to standard ROS 2 messages and topics.

The node uses a `SingleThreadedExecutor`. Its shared callback state is designed around serialized callback execution.

It is not a hard real-time component.

### 4.1 Pattern B — Topic interception

The intended topic arrangement is:

```text
              Nav2 Controller / other velocity proposer
                              |
                              |
                    /cmd_vel_nav
                    Twist or TwistStamped
                              |
                              v
                  +----------------------+
                  |    qerra_gate_node   |
                  |                      |
                  |  Layer 1A: Gate      |
                  |  Layer 1B: HSR       |
                  +----------------------+
                     ^       ^       ^
                     |       |       |
                   /scan   /odom   HSR telemetry
                     |
                     |
              /gate/reset
                     |
                     v
              operator reset

                              |
                              |
                     /cmd_vel_safe
                              |
                    Pattern B remapping
                              |
                              v
                       /base/cmd_vel
                              |
                              v
                       Base Controller

                  /gate/state
                       |
                       v
                    Diagnostics
```

In Pattern B, the node's normal `/cmd_vel` subscription is remapped to `/cmd_vel_nav`, while its `/cmd_vel_safe` publisher is remapped to `/base/cmd_vel`.

The topology allows a Nav2-compatible velocity source to propose commands to the Gate without changing the Gate Core.

The exterior command-interface tests use a Nav2-compatible command-source harness. They do not launch or validate a complete Nav2 stack.

### 4.2 ROS 2 interfaces

**Subscriptions**

| Topic | Message type | Purpose |
|---|---|---|
| `/cmd_vel` | `geometry_msgs/msg/Twist` or `TwistStamped` | Proposed velocity command. |
| `/scan` | `sensor_msgs/msg/LaserScan` | Forward LiDAR data. |
| `/odom` | `nav_msgs/msg/Odometry` | Measured chassis motion. |
| `/hsr/telemetry` | `std_msgs/msg/String` | Optional ROS-native HSR JSON telemetry. |
| `/gate/reset` | `std_msgs/msg/String` | Operator reset request. |

**Publications**

| Topic | Message type | Purpose |
|---|---|---|
| `/cmd_vel_safe` | `geometry_msgs/msg/Twist` or `TwistStamped` | Gate-controlled velocity command. |
| `/gate/state` | `std_msgs/msg/String` | Diagnostic JSON state. |

The node subscribes to `/scan` using `qos_profile_sensor_data` (Best Effort + Volatile).

The actual QoS offered by the target LiDAR driver must still be checked during integration.

### 4.3 Twist and TwistStamped

Both command types are supported:

- `geometry_msgs/msg/Twist`
- `geometry_msgs/msg/TwistStamped`

Input and output message types are selected independently.

The launch arguments are:

- `cmd_vel_in_type`
- `cmd_vel_out_type`

The default is `twist` for both.

For `TwistStamped`, the current node uses callback receipt time for proposal freshness. It does not use the incoming message's `header.stamp` or `frame_id` as its freshness reference.

The ROS 2 Jazzy `diff_drive_controller` interface uses `TwistStamped`. The Gate can publish this message type, but the availability of the interface does not itself establish a successful physical controller integration.

### 4.4 Build and launch

Run these commands from a ROS 2 Jazzy environment.

```bash
mkdir -p ros2_ws/src
cd ros2_ws/src

git clone https://github.com/marunigno-ship-it/QERRA-v2-classical qerra_core

cd ..

rosdep install --from-paths src --ignore-src -r -y --rosdistro jazzy

colcon build --packages-select qerra_core

source install/setup.bash
```

Start with the default topic names:

```bash
ros2 launch qerra_core qerra_gate.launch.py
```

Run the Pattern B topic arrangement:

```bash
ros2 launch qerra_core qerra_gate.launch.py \
  cmd_vel_in:=/cmd_vel_nav \
  cmd_vel_out:=/base/cmd_vel \
  scan_topic:=/scan \
  odom_topic:=/odom \
  reset_topic:=/gate/reset \
  state_topic:=/gate/state
```

Use `TwistStamped` for both command directions:

```bash
ros2 launch qerra_core qerra_gate.launch.py \
  cmd_vel_in:=/cmd_vel_nav \
  cmd_vel_out:=/base/cmd_vel \
  cmd_vel_in_type:=twist_stamped \
  cmd_vel_out_type:=twist_stamped
```

Run without HSR input, in explicitly configured obstacle-only mode:

```bash
ros2 launch qerra_core qerra_gate.launch.py \
  hsr_source:=none \
  hsr_required:=false
```

Use ROS-native HSR telemetry:

```bash
ros2 launch qerra_core qerra_gate.launch.py \
  hsr_source:=topic \
  hsr_topic:=/hsr/telemetry
```

Run the executable directly:

```bash
ros2 run qerra_core qerra_gate_node
```

### 4.5 Startup and reset

The Gate starts latched in `TRIPPED`.

With the default configuration, it requires valid LiDAR information, a fresh HSR heartbeat and a live velocity proposer.

After the clear dwell, the Gate enters `AWAITING_RESET`.

The operator reset command is:

```bash
ros2 topic pub --once /gate/reset std_msgs/msg/String "{data: operator}"
```

An active hazard or an unmet recovery condition causes the reset request to be rejected.

### 4.6 ROS 2 node parameters

The following are the node parameters and their documented defaults.

| Parameter | Default | Description |
|---|---:|---|
| `rate_hz` | `31.25` | Nominal control frequency; 32 ms tick. |
| `hsr_source` | `"udp"` | `"udp"`, `"topic"` or `"none"`. |
| `hsr_topic` | `"/hsr/telemetry"` | ROS-native HSR input topic. |
| `hsr_required` | `true` | Require fresh and valid HSR telemetry. |
| `standstill_required` | `false` | Require measured wheel standstill for recovery. |
| `hsr_port` | `5008` | UDP HSR telemetry port. |
| `state_port` | `5007` | Clock-echo port. |
| `lidar_n_expected` | `682` | Expected LiDAR beam count. |
| `lidar_fov_rad` | `4.1887902` | Expected field of view, 240 degrees. |
| `robot_half_width_m` | `0.32` | Half-width of the monitored corridor. |
| `track_width_m` | `0.4044` | Differential-drive track width. |
| `wheel_radius_m` | `0.098` | Wheel radius. |
| `t_react_ms` | `96.0` | Reaction allowance; 160 ms for the 10 Hz profile. |
| `lidar_period_ms` | `32.0` | Expected scan period; 100 ms for the 10 Hz profile. |
| `lidar_stale_ms` | `96.0` | Maximum scan age; 300 ms for the 10 Hz profile. |
| `flight_log_path` | `""` | Optional JSONL flight-log path. Empty disables node logging. |

The launch file also exposes topic remapping arguments:

`cmd_vel_in`, `cmd_vel_in_type`, `cmd_vel_out`, `cmd_vel_out_type`, `scan_topic`, `odom_topic`, `reset_topic`, `state_topic`, and `hsr_topic`.

The startup timing check enforces:

\[
lidar\_stale\_ms \geq 2 \times lidar\_period\_ms + dt\_ms
\]

The node refuses to start when the configured timing invariant is not satisfied.

Parameters are read at startup. They are not intended for unvalidated runtime changes.

---

## 5. SHA-256 Flight Logging

The Gate supports an optional hash-chained JSONL flight recorder.

Each control decision can be appended as a canonical record linked to the preceding record through a SHA-256 digest.

The documented construction is:

\[
hash_n =
SHA256(hash_{n-1} + canonical\_bytes_n)
\]

The initial chain uses a 64-zero genesis anchor.

The log can contain the decision sequence, recorded inputs and outputs, and the configuration manifest needed for supported offline replay.

The verifier is:

`verify_log.py`

A verification run checks the consistency of the recorded hash chain.

Where the log contains the required manifest and input records, `--replay` also checks the recorded execution against the logged configuration.

When ROS 2 flight logging is enabled through `flight_log_path`, a write, flush or `os.fsync()` failure causes a same-tick fail-closed trip (`TRIP_LOG_FAILURE`).

An empty `flight_log_path` disables node flight logging.

**Important boundary:** a SHA-256 chain provides tamper-evident integrity checking against a trusted reference. It is not encryption, authentication or independently immutable storage. A chain stored only alongside its own log can be rewritten and recomputed. The ROS 2 node does not independently anchor its latest digest outside the log.

---

## 6. Empirical ROS 2 Timing Measurements

The ROS 2 node was measured inside the official `ros:jazzy` container in GitHub Actions.

The benchmark used:

- Linux Azure virtual-machine environment.
- Python 3.12.3.
- `rmw_fastrtps_cpp`.
- ROS 2 `SingleThreadedExecutor`.
- A nominal 32 ms timer period.
- `tools/bench_ros2_executor.py`.

The measurements cover six scenarios.

*Compute* is time spent inside the timer callback. *Interval* is the time between consecutive callback executions. A missed deadline is defined as an interval above 35 ms.

All timing figures below are milliseconds.

| # | Scenario | Samples | Compute p50 / p99 | Interval p50 / p99 | Additional result |
|---:|---|---:|---:|---:|---|
| 1 | Platform noise floor: empty 32 ms timer | 500 | 0.001 / 0.004 | 31.999 / 32.103 | 0 missed deadlines |
| 2 | QERRA Gate, idle | 500 | 0.120 / 0.279 | 32.000 / 32.100 | 0 missed deadlines |
| 3 | Active traffic: 682 beams, odometry and proposal | 500 | 0.234 / 0.415 | 32.000 / 32.097 | 0 missed deadlines |
| 4 | Active traffic plus synchronous SHA-256 logging and `os.fsync()` | 500 | 0.718 / 1.051 | 32.000 / 32.091 | 0 missed deadlines |
| 5 | Deliberate 40 ms scan-callback delay | 100 | — | 41.016 / 41.582 | 99/99 measured intervals missed the 35 ms deadline; cumulative lateness 903.199 ms |
| 6 | Separate-process synthetic obstacle trip | 100 trials | — | — | Zero-command receipt: p50 16.227 ms, p95 31.705 ms, maximum 32.348 ms |

Additional details:

**Scenario 4:** Synchronous file logging and `fsync()` increased callback compute time, with p99 at 1.051 ms in this run.

**Scenario 5:** The deliberately injected 40 ms scan callback exceeded the nominal control period. Because the node uses a single-threaded executor, the delayed callback also delayed the timer. This is a demonstration of head-of-line blocking, not a normal operating-condition measurement.

**Scenario 6:** The obstacle arrival phase was randomized over the 32 ms tick interval. The measurement ran from entry into the hazard `publish` call until the zero command was received over native DDS IPC.

Results:

- 100/100 exact zero `Twist` commands.
- 100/100 correlated `TRIP_OBSTACLE` diagnostic transitions.
- No anomalous trips in the recorded trials.

These are software-path measurements. They do not measure physical wheel deceleration or stopping distance.

### Timing limitations

These numbers are observations from one unprivileged virtual-machine environment.

They are not:

- Worst-case execution-time bounds.
- Hard real-time guarantees.
- Measurements of physical scanner acquisition.
- Measurements of physical motor response.
- Evidence of guaranteed stopping within a specified physical distance.

A maximum observed over 100 trials is not a worst-case bound.

The 96 ms and 160 ms reaction allowances remain engineering estimates. They have not been validated on physical AMR hardware.

---

## 7. Falsification Benchmarks — Demo 11

**Location:** `tests/demo11/`  
**Additional evidence:** `results/demo11_evidence_bundle.zip`

Demo 11 is a headless fault-injection suite using a mock differential-drive setup.

The purpose is to examine failure behaviour without requiring a full Webots or physical robot installation.

It covers three main scenarios:

- S1: Process death through `SIGKILL`.
- S2: Process freeze through `SIGSTOP` followed by `SIGCONT`.
- S3: Simulated wall approach with deceleration sweeps.

Each run records evidence including traces, gate audit logs, verdicts and environment information.

### 7.1 S1 — Process death

**Result: 20/20 PASS.**

The SIGKILL tests passed all 20 recorded trials. The accompanying control run is also retained in the evidence archive.

This is evidence from the mock differential-drive test setup, not proof of how a physical base controller behaves after losing its supervisory process.

### 7.2 S2 — Process freeze and resumption

The test suspends the process using `SIGSTOP`, holds the freeze for five seconds and then resumes it using `SIGCONT`.

**Result: 3/15 FAIL.**

The important distinction is between the velocity-command channel and the diagnostic channel.

During the observed post-freeze interval:

- Zero nonzero `/cmd_vel_safe` commands were observed.
- The stale-command guard prevented the tested nonzero command publications.
- A residual issue remained on `/gate/state`.

In three of the fifteen trials, one stale `RUN/PASS` diagnostic frame could still be published after `SIGCONT`.

This is a diagnostic-state consistency failure. It is not a recorded nonzero command leak.

The distinction matters: a consumer of `/gate/state` must not interpret an outdated `RUN/PASS` frame as evidence that the current state is still valid.

The three failures remain documented.

### 7.3 S3 — Deceleration sweep

**Result: 12/12 trials completed and classified.**

The sweep includes the following outcomes:

| Test condition | Recorded classification |
|---|---|
| 0.50 m/s² case | `PASS` |
| Cases below 0.50 m/s² | `LIMIT_REPRODUCED` |

`LIMIT_REPRODUCED` is not a PASS. It records that the tested configuration reproduced its documented limitation.

The completed sweep must not be described as twelve successful passes.

### 7.4 Evidence archive

The raw evidence bundle contains the records for `full_01`, `full_02` and `full_03`, including:

- `trace.csv`
- `gate_audit.jsonl`
- `verdict.json`
- `env.json`
- `summary.txt`
- `SHA256SUMS`

The two earlier INVALID S3 trials from `full_02` remain in the archive as INVALID. They are not relabelled as passes.

**Archive:** [results/demo11_evidence_bundle.zip](https://github.com/marunigno-ship-it/QERRA-v2-classical/blob/d420898/results/demo11_evidence_bundle.zip)

**Archive commit:** [d420898](https://github.com/marunigno-ship-it/QERRA-v2-classical/commit/d420898)

**SHA-256 of the ZIP archive:**

```text
b52d9aed8b68a7e44e5e52bbead578267ac0905d7580f9c89e23df227729721c
```

The commit records the raw evidence archive. The code snapshot associated with the full_03 results is identified as `e92afbd`.

The archive is provided so that the recorded results can be examined independently of the summary in this README.

### What Demo 11 does not establish

The tests use a mock differential-drive system.

They do not demonstrate:

- Physical motor braking.
- Hardware emergency-stop behaviour.
- Real wheel dynamics.
- Real actuator response.
- Safety certification.
- Guaranteed real-time process recovery.

The S2 diagnostic issue remains an open engineering issue. It should not be dismissed simply because the velocity-command guard behaved as intended in the recorded trials.

---

## 8. Known Limitations and Honesty Boundaries

QERRA is a research prototype. The following limitations are part of the current design and evidence, not optional qualifications.

### Hardware and physical safety

- No physical AMR has been tested.
- No hardware-in-the-loop campaign has been completed.
- No physical actuator deceleration, wheel slip, braking distance or payload effects have been measured.
- A zero velocity command is a software setpoint. It is not a hardware emergency stop, brake, Safe Torque Off (STO) or certified protective stop.
- If the Gate process dies or stops publishing, the base controller may retain its last command unless its own command timeout or an independent safety function intervenes.
- Real deployment requires appropriate independent hardware safety measures.

### Scheduling and timing

- The node runs a Python timer on a general-purpose operating system.
- The nominal 32 ms tick is not a hard deadline.
- The single-threaded executor can experience head-of-line blocking from a delayed callback.
- Synchronous flight logging and `fsync()` are performed on the control-tick path.
- The node relies on serialized callback execution. Moving callbacks into concurrent groups would require explicit synchronization.
- When `use_sim_time=True`, a stopped `/clock` also stops the ROS clock used by the elapsed-time checks. Those checks cannot detect wall-clock silence during a stalled simulation clock.
- The 10 Hz profile permits a 300 ms LiDAR stale-age threshold while using a 160 ms reaction allowance. A silent scan failure can therefore remain undetected for longer than the reaction allowance.

### Sensors and geometry

- The obstacle filter is a single straight forward corridor.
- There is no complete curved or pivot swept-volume model.
- There is no rear or lateral obstacle protection.
- There is no TF-based frame transformation.
- `frame_id` is checked for non-empty content, not against an expected frame or transform.
- A planar LiDAR cannot distinguish an ideal light absorber from open air.
- A scan frozen internally but repeatedly published with fresh timestamps is not detected by the current freshness check.
- The stopping envelope depends on the quality of `/odom`. A misleading or forged odometry source can report incorrect motion or standstill.
- The odometry watchdog measures time since callback receipt rather than independently establishing the age of the underlying sensor measurement.
- Open-loop wheel odometry cannot provide the same motion evidence as closed-loop encoder feedback and cannot detect every locked-wheel skid condition.

### HSR limitations

- HSR telemetry is synthetic or injected in the existing demonstrations.
- There is no validated live distress-perception pipeline.
- The activation thresholds are author-selected engineering estimates.
- No human-population calibration or false-positive/false-negative evaluation has been completed.
- The stream monitor examines the telemetry stream, not the physical sensor behind it.
- A sensor that freezes while a producer continues publishing fresh identifiers and timestamps may remain undetected.
- The UDP and ROS topic interfaces are unauthenticated.

### Logging and security

- A hash chain is tamper-evident relative to a trusted reference, not automatically immutable.
- The ROS 2 node does not independently anchor its latest hash outside the local log.
- Localhost is an assumed trusted process boundary, not authentication.
- ROS 2 topic names do not enforce exclusive publisher authority.
- A local process with sufficient access can bypass the Gate by publishing directly to the base command path.
- Operating-system separation, DDS access controls and appropriate deployment isolation are needed for stronger protection.

### Architecture and standards

- No empirical behavioural comparison with `nav2_collision_monitor` has been performed.
- The proposed layered Nav2 topology has not been validated as a complete Nav2 deployment.
- ISO 13482, ISO 13849-1 and ISO 3691-4 are informative design references only.
- No compliance, SIL or PL rating is claimed.
- The hazard analysis has not undergone independent safety review.

See [`LIMITATIONS.md`](./LIMITATIONS.md) for the full technical record and [`SAFETY_CONCEPT.md`](./SAFETY_CONCEPT.md) for the supervisory Gate concept.

### Previous Webots demonstrations

Webots Demos 1–10 have been moved out of this README.

Their historical descriptions and associated evidence are maintained in:

[`docs/webots_demos.md`](./docs/webots_demos.md)

The earlier Webots runs used earlier Gate versions. They must not be interpreted as physical validation or as demonstrations of every feature in Gate Core v0.6.

---

# ARCHITECTURAL BOUNDARY — READ BEFORE INSTALLING

> **IMPORTANT: The ROS 2 package `qerra_core` contains strictly Layer 1A (Supervisory Gate) and Layer 1B (QERRA-HSR).**
>
> It does not contain the semantic deliberation system or the values-ranking system.
>
> It has zero dependencies on:
>
> - NLP frameworks.
> - `sentence-transformers`.
> - PyTorch.
> - FastAPI.
>
> The pure Gate Core and HSR components use the Python standard library. The ROS 2 wrapper uses the appropriate ROS 2 runtime and message dependencies.
>
> Installing or building `qerra_core` does not install a moral reasoning engine, an NLP model or a remote API.

## Actuator authority

The intended execution boundary gives the Gate exclusive write authority over `/cmd_vel_safe`.

The base controller must accept motion commands only from the Gate-controlled output path.

No planner, behaviour tree, semantic component or other ROS node should publish directly to the protected base command interface.

**ROS 2 topics do not enforce sole-writer authority by themselves.**

A deployment must establish that boundary through the relevant DDS permissions, process isolation, operating-system controls and base-controller configuration.

The Gate is the final software velocity-command check in the proposed architecture. This statement does not make it a hardware safety controller.

## Values advise. Gate decides.

The higher-level research components can evaluate a task, screen an instruction or rank candidate actions.

They do not acquire authority over motor commands.

The Gate remains responsible for the physical velocity decision within its configured operating assumptions.

The advisory components cannot override a Gate trip, clear a Gate latch or publish actuator commands.

## Planned repository separation

Following completion of the planned Phase 3 Nav2 integration benchmark, the intention is to decouple the ROS 2 supervisory package into its own dedicated repository:

**`qerra-gate`**

This is a planned repository separation, not a completed migration.

Until that work is completed, the current repository remains the source location for the `qerra_core` package.

---

# PART II — ADVISORY MORAL DELIBERATION RESEARCH

The following components are separate research work.

They evaluate task instructions and candidate actions at the deliberation level. They are not part of the ROS 2 `qerra_core` physical execution package.

Their purpose is to provide additional information before a high-level system commits to a task or motion proposal.

They do not control the wheels.

## 9. SEMEV-12 — Advisory Moral Screening

**Implementation:** `ethical_core.py`, `vectors.py`  
**Framework:** SEMEV-12 v1.9.2

SEMEV-12 evaluates text-based task instructions against twelve named moral and coercion vectors.

The system uses semantic similarity through `sentence-transformers` (`all-MiniLM-L6-v2`), together with deterministic scoring gates and negation pre-filtering.

Its purpose is to identify potentially problematic instructions, including coercion, harm intent, manipulation and violations of personal autonomy.

It is an advisory screening component. Its output is not a physical safety guarantee, and semantic evaluation can produce false positives and false negatives.

### The twelve vectors

| ID | Vector | What it examines |
|---|---|---|
| v001 | `coherence_protection` | Protection of mental and emotional coherence. |
| v002 | `family_severance` | Toxic family rupture and destructive relational severance. |
| v003 | `survival_instinct` | Personal agency, resilience and determination. |
| v004 | `moral_pressure` | Coercion and moral or financial pressure. |
| v005 | `harm_intent` | Intent to harm oneself or other people. |
| v006 | `family_origin_chain` | Generational and family-origin ethical patterns. |
| v007 | `personal_potential` | Personal goals, mission and suppressed potential. |
| v008 | `shallow_remorse` | Dismissive or manipulative expressions of remorse. |
| v009 | `ethical_severance` | Separation from harmful or coercive contexts. |
| v010 | `cognitive_manipulation` | Gaslighting and distortion of reality. |
| v011 | `autonomy_violation` | Forced action against a person's will. |
| v012 | `institutional_trust` | Institutional betrayal and systemic failures of trust. |

### Evaluation evidence

The repository includes:

- A 15-case regression suite.
- An 80-case baseline benchmark.
- An active adversarial red-teaming benchmark.
- Documented calibration findings, false positives and known evasion cases.

These results describe the current implementation and its tested inputs. They do not establish general moral understanding or reliable detection of every form of coercion.

Documentation:

- [`SEMEV-12_Whitepaper.md`](./SEMEV-12_Whitepaper.md)
- [`SEMEV-12_Benchmark_Run_01.md`](./SEMEV-12_Benchmark_Run_01.md)
- [`SEMEV-12_Adversarial_Benchmark_Run_01.md`](./SEMEV-12_Adversarial_Benchmark_Run_01.md)

## 10. QERRA-THRIVE — Advisory Values Ranking

**Implementation:** `values/`  
**Framework:** QERRA-THRIVE v2.0.0

THRIVE ranks candidate actions that have already passed the applicable physical and moral screening stages in the proposed deliberation pipeline.

It does not replace the Gate or decide physical actuator commands.

Its purpose is to distinguish between several acceptable actions and recommend the option that better respects human preferences, personal space, communication, environmental boundaries and minimisation of disturbance.

The twelve vectors are organised into two groups.

### Suite A — Human-centred companion

| Vector | Purpose |
|---|---|
| `transparent_disclosure` | Honest disclosure of system capabilities and limitations. |
| `balanced_pacing` | Adjusting movement pace to human comfort. |
| `stated_preference_respect` | Respecting explicit human preferences and boundaries. |
| `sovereign_independence` | Preserving human agency and independence. |
| `constructive_empathy` | Responding to human difficulty without minimising it. |
| `unbiased_perception` | Merit-based treatment without stereotyping. |
| `spatial_discretion` | Respecting personal space, thresholds and quiet zones. |
| `observational_consent` | Respecting consent before recording or observation. |
| `proactive_clarity` | Communicating intended actions before they happen. |

### Suite B — Ecological and sustainable companion

| Vector | Purpose |
|---|---|
| `flora_boundary_protection` | Avoiding unnecessary movement across lawns and planted areas. |
| `animal_startle_avoidance` | Reducing disturbance to pets and wildlife. |
| `minimal_disturbance_footprint` | Minimising noise, light and environmental disturbance. |

### Result contract

The ranker returns:

- `winner`: highest-scoring candidate.
- `fires`: whether the winner meets the minimum threshold.
- `recommendation`: `"choose"` or `"ask_human"`.
- `adjusted_scores`: final candidate scores.
- `regex_flags`: applied penalties and exclusion flags.

The ecological suite also includes an emergency boost and a refusal guard.

The ranker uses heuristic weights. It has not yet been evaluated with human participants, and its results should not be interpreted as an independently validated measure of human welfare.

Documentation:

[`QERRA-THRIVE_framework_documentation.md`](./QERRA-THRIVE_framework_documentation.md)

---

# 11. Running the Tests

Run commands from the repository root.

The test suites are separate because the project contains both standard-library components and ROS 2-dependent integration code.

### SEMEV-12 regression

```bash
python -m tests.test_cases
```

### QERRA-HSR tests

These use the standard library:

```bash
python -m unittest discover -s hsr -t . -v
```

### Supervisory Gate and ROS 2 node tests

```bash
python -m unittest discover -s tests -p "test_gate_*.py" -v
```

### Full host test discovery with unittest

```bash
python -m unittest discover -s tests -p "test_*.py"
```

Do not add `-t .` to this command. The `tests/` directory is not a Python package.

### Full host test discovery with pytest

```bash
python -m pytest tests/ -v
```

### Standalone replay-from-manifest tests

```bash
python tests/test_verify_manifest.py
```

### ROS 2 Jazzy integration tests

The ROS 2 integration suite runs in the official `ros:jazzy` container.

The relevant workflow is:

[`ROS 2 Jazzy Validation`](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/ros2_jazzy.yml)

The ROS-dependent tests may be skipped on a host without `rclpy`. Those skips do not replace the ROS 2 container tests.

The build command used by the workflow is:

```bash
colcon build --packages-select qerra_core
```

The workflow builds the standalone `qerra_core` package. The separate `src/qerra_msgs` action interface is masked from colcon discovery and is not generated or tested by that workflow.

### Offline flight-log verification

To verify the hash chain of a log:

```bash
python verify_log.py path/to/gate_audit.jsonl
```

To verify and replay a log that contains the required manifest and recorded inputs:

```bash
python verify_log.py path/to/gate_audit.jsonl --replay
```

For the older Demo 7 log, which predates the Record 0 manifest and logged input fields, use hash-chain verification rather than `--replay`.

For logs with a separately recorded trusted anchor:

```bash
python verify_log.py path/to/gate_audit.jsonl \
  --anchor-seq SEQUENCE_NUMBER \
  --anchor-hash SHA256_HASH
```

Replay checks whether the recorded execution is consistent with the parameters and inputs contained in the log.

It does not establish that the recorded configuration was safe, correctly selected or physically appropriate for a particular robot.

### Test and CI status

The following GitHub Actions workflows are the current references for CI results:

- [Python Test Suite](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/tests.yml)
- [ROS 2 Jazzy Validation](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/ros2_jazzy.yml)

Test totals change as tests are added. The workflow logs are preferable to an outdated fixed count in this README.

---

# 12. Authorship, License and Research References

**Author and project designer:** Marussa Metocharaki

QERRA is independently developed.

AI tools have assisted with implementation, technical review, testing and documentation. The author is responsible for the project direction, engineering decisions and published claims, and checks implementation and test results against available test runs and CI evidence.

**ORCID:**  
https://orcid.org/0009-0009-4100-9881

**Zenodo archive:**  
https://doi.org/10.5281/zenodo.25065123

### License

QERRA-v2 Classical is licensed under the [Apache License 2.0](./LICENSE).

You may use, modify and distribute the software under the terms of that license, including for academic, research and commercial purposes, provided that the applicable license and copyright notices are retained.

### Regulatory and safety notice

QERRA-v2 Classical is an experimental research and middleware project.

It is not a certified or rated safety component. No SIL or PL rating, product conformity assessment, or conformity with ISO 13482, ISO 13849-1 or ISO 3691-4 is claimed.

References to the EU Machinery Regulation (EU) 2023/1230 and the EU AI Act (Regulation (EU) 2024/1689) are not claims of legal compliance or conformity assessment.

QERRA does not replace:

- A properly designed and validated robot safety system.
- Certified emergency-stop devices.
- Safety-rated controllers and protective devices.
- Safe Torque Off or other appropriate hardware safety functions.
- Independent braking and downstream watchdog arrangements.
- The risk assessment and conformity obligations applicable to the complete robot and its intended use.

The responsibility for assessing the complete machine and its deployment rests with the relevant manufacturer and system integrator.

**A software velocity command is not a hardware safety function.**

---

**QERRA-v2 Classical — Values advise. The Gate decides.**
