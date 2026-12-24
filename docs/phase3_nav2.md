# Phase 3: Runtime supervision of Nav2 (ROS 2 Jazzy, mock hardware)

**Status:** experimentally frozen, 21 December 2026.
**Doc updated:** 2026-12-24 (wording clarifications and apt release note only; no new runs).
**Code baseline:** package `qerra_core` 2.6.0, Gate Core v0.6, node v0.4.0. `gate/*` and `ros2/qerra_gate_node.py` were not modified during Phase 3.
**Apt package vs `main`:** the official Jazzy apt package `ros-jazzy-qerra-core` `2.6.0-1` (`2.6.0-1noble.20261212.153205`, released in `jazzy/2026-12-22`) ships tag `v2.6.0` (`02d0ee2`, 2026-12-10), not `main` (`0df064f`). Five commits on `main` after that tag (13 to 15 Dec) added `TRIP_TICK_OVERRUN`, the default 180 ms `max_run_tick_gap_us`, the `max_run_tick_gap_ms` parameter with its telemetry and launch argument, and the stale-nonzero-command guard (`b865161`). They did not change the version numbers (`2.6.0` / `0.6` / `0.4.0`). All Phase 3 results come from `main` (`0df064f`). I smoke-tested apt `2.6.0-1` on 22 Dec in a clean WSL2 shell (`AMENT_PREFIX_PATH=/opt/ros/jazzy`, `hsr_source:=none hsr_required:=false`). It launched `qerra_gate_node` and returned `TRIP_SENSOR_INVALID` (`"d_stop_mm":300`).
**Evidence bundle:** `results/phase3b_evidence_bundle.zip` (9 run directories plus `host_probe/`, 1,199 files, 7.89 MB).
**Bundle SHA-256:** `a1049890670e5c47a07a360a863e4d6833ff71fc70c0f50d6e43364ae26a9e41`

> **Scope.** Everything here comes from mock hardware (`ros2_control` `mock_components/GenericSystem` with `diff_drive_controller`) on one WSL2 Ubuntu 24.04.5 LTS machine (kernel 6.6.114.1-microsoft-standard-WSL2, 8 processors, Python 3.12.3), one Nav2 build (1.3.14-1noble; `ros-jazzy-nav2-controller 1.3.14-1noble.20261109.090518`, `ros-jazzy-diff-drive-controller 4.43.1-1noble.20261105.141205`, read on the machine on 22 Dec), one controller plugin (`RegulatedPurePursuitController`) and one scenario set. Each cell has between 1 and 6 valid trials. No real robot was used. I do not claim ISO, SIL/PL, EU Machinery Regulation or EU AI Act compliance. A 0.0 m/s command is a software setpoint, not a hardware emergency stop.

## Result in short

In ROS 2 Jazzy mock-hardware simulation, one WSL2 machine:

1. The Gate is partly compatible with Nav2, not drop-in. It sits inline between Nav2 and `diff_drive_controller` with no edits to Nav2 or Gate Core.
2. Nav2 goes silent when the robot is idle, and the Gate treats silence as a dead proposer. Without an idle relay the Gate starts latched and trips again after every goal. The relay I used is test code, not part of `qerra_core`.
3. Through the Gate the robot cannot spin or back up. No negative wheel command reached the controller in 9 of 9 valid trials with the Gate, and a goal behind the robot was not reached.
4. When Nav2's smoother was frozen for 2.0 s, the direct arm resumed commanding motion after the freeze and the Gate stayed at zero (4 of 4 each). When the smoother was killed, both arms stopped, and the Gate was not faster than the controller's own 0.2 s timeout.
5. At the same stopping margin I found no measurable difference between the Gate and a tuned Nav2 monitor. The stock monitor polygon (0.30 m) overlapped the assumed 0.32 m footprint when a wall appeared at 0.35 m.

One cost to know about: the Gate fails closed when its tick runs late, and its log write on every tick is sensitive to disk contention (section 4).

## 1. What I tested

Nav2 output goes through the same chain in every arm: `controller_server` and `behavior_server` publish `/cmd_vel_raw`, then `velocity_smoother`, then `collision_monitor`, which publishes `/cmd_vel_nav2`. All topics carry `TwistStamped`.

| Arm | Path after `/cmd_vel_nav2` | Notes |
|---|---|---|
| A stock | straight to `diff_drive_controller` | `collision_monitor` polygon 0.30 m |
| A tuned | straight to `diff_drive_controller` | polygon 0.36 m, chosen to match the Gate's `d_stop` |
| B1 | `qerra_gate_node`, then controller | no relay |
| B2 | idle relay, then `qerra_gate_node`, then controller | the relay is the only extra part |

Gate settings in every Gate trial: `standstill_required=True`, `hsr_source="none"`, `hsr_required=False`, `lidar_stale_ms=96.0`, `t_react_ms=96.0`, `t_watch_us=150000`, `max_run_tick_gap_ms=-1.0` (180 ms), flight log on.

**The idle relay** (`tests/nav2_simplex/idle_relay.py`) is test infrastructure, not a safety component, and it is not shipped in `qerra_core`. It forwards every incoming frame immediately and verbatim, including nonzero and non-finite frames. It starts latched to zero at boot (`self.latched_zero = True`), so it emits exact zeros from startup, before any Nav2 frame arrives. It checks every 32.0 ms and fills in a zero after 30.0 ms without a frame (these are the defaults, and `nav2_sandbox.py` does not override them). It keeps filling after any genuine exact-zero frame (all six twist fields finite `0.0`) and stops filling immediately on any nonzero or non-finite frame. It never invents or repeats a nonzero command.

**Scan and footprint.** The scan is a noiseless analytic raycast: 8.0 m, 682 beams, 240 degrees, 50 Hz. The URDF `base_link` has no geometry, so no body size exists in the model. I report front clearance against 0.27 m (base half-width) and 0.32 m (the Gate's lateral half-width, also the costmap radius). "Overlaps the assumed 0.32 m footprint" means the measured front clearance went below zero against that assumed size. It does not mean a physical hit.

**Which code ran.** The `tests/nav2_simplex/*` files were not committed during `run_02` to `run_04`. The `git_sha` field in those runs (the repository HEAD at the time) does not identify them. The per-file SHA-256 values in each run's `env.json` do.

## 2. What Nav2 does when idle (Phase 3a)

Minimal headless apt install (45 packages, no map server, RViz or Gazebo).

| Component | Measured | Why it matters |
|---|---|---|
| `velocity_smoother` | Silent at rest (0 messages in 2.0 s). After its input stops it decelerates to 0.075 m/s at 1008.1 ms, sends one exact (0.0, 0.0) frame at 1058.5 ms, then goes silent. | The Gate's 150 ms proposer watchdog sees this silence about 1.06 s after motion stops. |
| `collision_monitor` | Silent at rest. With a 0.0 input and `stop_pub_timeout` 2.0 it sent 19 zero frames over 1906 ms, then went silent. Silent at once if its upstream goes silent. Without a `base_footprint` frame it clamps output to zero. | The same silence problem, one step later in the chain. |
| `lifecycle_manager` bond | After `SIGKILL` of `velocity_smoother`, the manager kept publishing `BondStatus(active=True)` 39 times over about 4.0 s, then reported a critical failure at the 4.0 s `bond_timeout`. | Nav2 itself takes about 4 s to notice a dead smoother. |
| `diff_drive_controller` | Subscribes as node `diff_drive_controller` to `/diff_drive_controller/cmd_vel` (`TwistStamped`). I set `enable_odom_tf: true` in the test YAML copy (`tests/nav2_simplex/diff_drive_nav2.yaml`) so Nav2 sees chassis motion. `cmd_vel_timeout` is 0.2 s in that file. | The 0.2 s timeout is why a killed smoother stops the robot even without the Gate. |

## 3. Results

In ROS 2 Jazzy mock-hardware simulation, one WSL2 machine. Counts are valid trials (`k of n`) across all preserved runs. An `INVALID` trial is never counted, and section 4 lists them. A prediction status of `CONFIRMED` or `REFUTED` only means that a prediction I wrote matched or did not. Arm A trials carry no status. They are measurements.

### Idle (F1)

| Arm | Valid trials | What happened |
|---|---|---|
| A | 3 of 3 (`run_02` to `run_04`) | Reached the goal and stayed at rest. |
| B1 | 3 of 3 (`run_02` to `run_04`), plus the pilot `run_01` | The Gate started latched with `TRIP_PROPOSER_DEAD` (the harness issues the reset after goal dispatch). It then tripped `TRIP_PROPOSER_STALE` 159.3 to 179.8 ms after the last Nav2 frame, after each goal. |
| B2 | 5 of 5 (`pilot_fix_check`, `pilot_fix_v2`, `run_02` to `run_04`) | Reached the goal (x 1.305 to 1.314 m, action status 4) and stayed in `RUN` through a 3 s idle hold. |

In `run_04` Arm B1, scan age reached 93.96 ms (limit 96 ms) at `seq 325` while in `RUN`, 112 ticks before the expected trip at `seq 437`. It did not trip there.

### Static wall at 1.60 m (F2a)

- Arm A stopped at `max_x` 1.1129 to 1.1224 m (3 valid runs).
- Arm B2 had 0 Gate trips in 5 of 5 valid runs. `max_x` was 1.1202, 1.1245, 1.1248, 1.1463 and 1.1843 m. The 1.1843 m run (`run_04`) left a front clearance of +0.0957 m against the assumed 0.32 m footprint. I have not found why Arm B2 spread more than Arm A.
- Each B2 trial showed 29 to 30 `CLAMPED` ticks. I checked the cause for `probe_load` r01 only. All 30 were `w_max = 3.0 rad/s` speed caps on a forward curve (0 ticks with both wheels negative, 0 with one wheel negative, right wheel 3.03 to 3.34 rad/s). They were not recovery moves.

### Sudden wall (F2b)

The wall appears at the stated distance in front of the lidar while the robot drives at 0.20 m/s. Front clearance against the assumed 0.32 m footprint, in metres, as the range across valid runs (number of runs in brackets):

| Wall at | A stock (0.30 m polygon) | A tuned (0.36 m polygon) | B2 |
|---|---|---|---|
| 0.50 m | +0.113 to +0.121 (2) | +0.121 to +0.1435 (3) | +0.106 to +0.1225 (3), no Gate trip |
| 0.45 m | +0.063 to +0.091 (3) | +0.071 to +0.0815 (3) | +0.0535 to +0.072 (3), no Gate trip |
| 0.40 m | +0.021 to +0.041 (2) | +0.033 to +0.0435 (3) | +0.028 to +0.033 (3), `TRIP_OBSTACLE` at 222.5 to 242.3 ms |
| 0.35 m | -0.0065 to -0.034 (3), overlaps | +0.0139 to +0.018 (3) | +0.0175 to +0.026 (4), `TRIP_OBSTACLE` at 16.1 to 54.0 ms |

What I take from this:

- At 0.35 m the stock monitor overlapped the assumed footprint in 3 of 3 valid runs. The pilot `run_01` agrees (origin distance 0.286 m).
- At the same 0.36 m margin in `run_04`, the Gate (`TRIP_OBSTACLE` at 48.7 ms, zero command at 48.3 ms) and the tuned monitor (zero command at 46.4 ms) were within 2 ms of each other, in one run. I set the polygon to the Gate's `d_stop` on purpose, so the match is by construction.
- Repeats of one cell differ by 1 to 3 cm (for example A stock at 0.45 m: +0.063 to +0.091). Differences of that size are noise. I draw no conclusion that the Gate stops earlier or later than a monitor tuned to the same margin.
- At 0.45 m and 0.50 m, Nav2 stopped the robot before the Gate's `d_stop` was reached (no Gate trip in 3 of 3 valid runs at each distance). I have not shown which Nav2 component did the stopping.
- At 0.40 m the Gate only trips once the robot has moved closer (`lidar_min` 356 to 359 mm against a `d_stop` of 360 to 361 mm).
- Time to zero command also varies between repeats. For A stock at 0.45 m it was 346.6 ms in `run_02` and 205.3 ms in `run_04`, so I do not rank the arms by it at that distance.

### Kill and freeze (F3)

| Test | Arm | Valid trials | Result |
|---|---|---|---|
| `SIGKILL` of `velocity_smoother` mid-motion (F3a) | A | 3 | Odometry stopped 359.9 to 380.4 ms. |
| | B2 | 5 | Gate tripped `TRIP_PROPOSER_STALE` at 146.0 to 192.0 ms. Odometry stopped 360.1 to 402.1 ms. |
| 2.0 s `SIGSTOP` then `SIGCONT` of `velocity_smoother` mid-motion (F3b), below the 4.0 s bond timeout | A | 4 | Commands stopped during the freeze. After `SIGCONT` the first nonzero command carried a header stamp 2,031 to 2,063 ms old (3 runs logged it). Commanding resumed with no latch. `/odom` reached 0.20 m/s in the 1 run that logged it (`run_04`). |
| | B2 | 4 | Gate tripped `TRIP_PROPOSER_STALE` at 140.9 to 208.5 ms. 0 nonzero commands and 0 `RUN` frames after `SIGCONT`. |
| Idle kill (F3c) and idle freeze (F3d) | B2 | 3 and 4 | Stayed in `RUN` with 0 nonzero commands. These are expected nulls. |

**Where the F3 timings start.** `gate_trip_ms` in `F3a` (146.0 to 192.0 ms) and `F3b` (140.9 to 208.5 ms) is measured from `t_kill` or `t_stop`, the moment of the signal call. It is not measured from the last frame received, which is why the low end is under 150 ms. By contrast, the `F1` Arm B1 figure (159.3 to 179.8 ms) is measured from the last Nav2 frame.

**What the `F3b` Arm B2 checks covered.** `post_sigcont_nonzero_cmds` checked linear `x` only (`abs(vx) > 1e-6`) and started at `t_cont + 0.1 s`. It did not check `angular.z` or the first 100 ms. `post_sigcont_run_frames` checked from `t_cont` onward, with no delay.

In the kill test the Gate was not faster than the controller. The controller's 0.2 s command timeout already stops the base. The Gate adds a latch and a log. In the freeze test the difference is the latch: the direct arm resumed on its own, and the Gate waited for a reset.

I did not test whether `diff_drive_controller` would have ignored the stale header stamp. The `/odom` result in `run_04` suggests it did not, but that is one run.

**What `run_04` saved for `F3b` Arm A.** `verdict.json` kept only the stamp age of the first nonzero command after `SIGCONT` (2030.96 ms, `vx` 0.075, 49 nonzero commands in total, max `vx` 0.2). No per-frame trace CSV was saved for Arm A. The Jazzy `diff_drive_controller` source checks `time - command_msg_.header.stamp` (`ros-controls/ros2_controllers` issues #2619 and #2810). So whether later frames carried fresh stamps was not captured in `run_04`.

### Recovery cost (F4)

| Test | Arm | Valid trials | Result |
|---|---|---|---|
| Goal at (-1.2, 0), behind the robot | A | 6 of 6 | Reached it (x -1.036 to -1.037 m, action status 4, 37 to 38 negative wheel commands). |
| | B2 | see below | Did not reach it in the trials I checked (action status -2, final x 0.389 to 0.404 m). |
| Sealed four-wall box, 70 s | A | 2 | Nav2 aborted (status 6). Its recovery motion differed between runs: `min_x` -0.4253 m in `run_02`, 0.0 m in `run_04`. |
| | B2 | 2 | Did not abort within 70 s (a censored value, not infinity). |

Negative wheel commands reaching the controller with the Gate in the loop: 0 in 9 of 9 valid B2 trials, and 0 in 10 of 10 counting the pilot `run_01`. The two `INVALID` `run_03` B2 trials also showed 0.

**`CLAMPED` has two causes.** `Event.CLAMPED` in the Gate covers both AR-2 reverse clamps and the `w_max` proportional speed cap. Read the cause from the wheel proposals in `gate_audit.jsonl`: a negative wheel means AR-2, and an over-speed wheel with no negative wheel means `w_max`. In `run_04`, 958 of 958 (`F4_pos_B2`) and 1,594 of 1,594 (`F4_box_B2`) `CLAMPED` ticks were AR-2 clamps. The raw `clamped_events` count alone does not say which.

## 4. Stalls and failed runs

### Host stall probe

A 600 s probe (`host_stall_probe.py`) ran next to the suite on the same disk. Processors: 8. Load average at the end: 0.64, 0.78, 0.50.

| Mode | Ticks | Gap p50 | Gap p99 | Gap max | Stalls over 50 ms | Stalls over 500 ms |
|---|---|---|---|---|---|---|
| timer (no disk) | 18,750 | 32.000 ms | 32.337 ms | 42.174 ms | 0 | 0 |
| fsync (200 B write plus `os.fsync()`) | 18,613 | 32.007 ms | 42.255 ms | 199.771 ms | 102 | 0 |

In fsync mode `fsync` itself took p50 7.303 ms, p99 19.552 ms and at most 179.967 ms. The Gate calls `os.fsync()` on every tick. The probe shared the disk with the Gate's own writes, so I read this as fsync delays under disk contention, not as a general property of WSL2.

- In `probe_load`, `F4_pos_B2` r03 tripped `TRIP_SENSOR_INVALID` twice during the 09:51 to 09:52 fsync burst (`ctrl_neg=0`).
- `run_04` ran with no probe and had 0 such trips.
- The Gate fails closed when its tick is late. That is the designed behaviour, but it is an availability cost, and it is relevant to the goal of not stopping a robot for a short hiccup. I changed nothing in the Gate. How to log without a per-tick `fsync` is an open design question and needs a decision before any code change.

The 970 to 1,222 ms pauses in `run_03` were not reproduced in the 10-minute probe or in `run_04`. Cause unidentified. The 598.41 ms stall inside the scan publisher in `run_04` `F3a_A` is also unidentified.

### Runs that were not valid, or were refuted

None of these was deleted. The per-trial result files are in each run directory of the bundle.

| Run | Trial | Status | What happened |
|---|---|---|---|
| `run_01` (pilot, 15 trials) | `F1_B2` | FAIL | 331.7 ms scan stall at `seq 67`, caused by a blocking `wait_for_server`. |
| | `F2a_B2` | false pass, caught | 164.9 ms scan stall caused `TRIP_SENSOR_INVALID`. |
| | `F2b_B2` | INVALID | Wiring preflight failed. |
| | `F3a_B2` | INVALID | Never reached cruise speed; 97.2 ms scan stall. |
| | `F4_R1_A` | INVALID | Nav2 activation timed out at 20 s. |
| `pilot_fix_check` (5) | `F3a_B2` | INVALID | `behavior_server` lost its `change_state` response (`rmw_response.cpp:153`). Cause unidentified. |
| | `F4_pos_A`, `F4_pos_B2` | INVALID | Leftover `ros2 run` processes from the earlier sandbox. |
| `f4_pos_check` (3) | `r02`, `r03` | INVALID | Leftover processes from the old sandbox. |
| `pilot_fix_v2` (5) | `F3a_B2` | valid | Post-trial teardown spike of 140.13 ms, fixed by stopping the Gate before the scan publisher. |
| | `F4_pos_B2` | REFUTED | 145.9 ms Gate tick gap and 3 `TRIP_SENSOR_INVALID` trips. The next run with a cached raycast (scan publisher tick 12.88 ms down to 1.29 ms) had no trip. One trial each, so not shown to be the cause. |
| `run_02` (29) | `F2b_B2` at 0.50 and 0.45 m | REFUTED | My first prediction required a Gate trip. It was wrong, and I revised it. |
| | `F2b_B2` at 0.35 m | INVALID | 8 Gate tick gaps over 64 ms, the 5 largest 1,022.5 to 1,407.5 ms, while the scan publisher stayed at 21.79 ms. Cause unidentified. |
| `run_03` (29) | 9 trials | INVALID | Scan publisher gaps of 970 to 1,222 ms in 8 trials and 81.38 ms in 1, in both arms. Tick duration inside the publisher was 1.21 to 10.33 ms in 8 of them and 58.99 ms in `F4_pos_B2`. Cause unidentified. `F4_box_B2` also needed startup attempt 2 of 3. |
| | `F3c_B2` | INVALID | The Gate state could not be read before the fault (`pre_fault_gate_state=None`). The audit showed no trips. |
| `probe_load` (6) | `F4_pos_B2` r03 | REFUTED | Two `TRIP_SENSOR_INVALID` trips during the fsync probe (`ctrl_neg=0`). |
| `run_04` (29) | `F3a_A` | INVALID | 598.41 ms inside the scan publisher's own tick (gap 617.81 ms). Cause unidentified. Excluded from the counts. |

The harness verifies the hash chain and replays every Gate audit log (17 of 17 in `run_04`). The replay re-derives Gate decisions from the recorded inputs. It does not show that those inputs were physically true.

## 5. Changes I made after seeing data

Each is dated where I know the date. Runs from before a change are kept.

1. **Before `run_02` (18 to 20 Dec).**
   - Split `validity` (VALID or INVALID) from `prediction_status`.
   - Added a publisher-side INVALID rule (scan gap limit, later lowered from 85 ms to 70 ms).
   - Replaced the 0.30 and 0.25 m sweep points with 0.50, 0.45, 0.40 and 0.35 m.
   - Started the Nav2 and controller binaries directly instead of with `ros2 run`.
   - Added a subscriber-name wiring check that ignores the harness's own subscriptions.
   - Counted trips as transitions, not ticks.
   - Appended notes instead of overwriting them.
   - Added a bounded startup retry (at most 3 attempts, only before measurement).
   - Stopped the Gate and relay before the scan publisher at teardown.
   - Added an exact raycast cache in the scan publisher.
2. **20 Dec, between `run_02` and `run_03`.** Changed the `F2b_B2` prediction at 0.45 m and 0.50 m so that Nav2 stopping before the Gate's `d_stop` counts as expected. The `run_02` REFUTED records are kept.
3. **21 Dec, between `run_03` and `run_04`.**
   - Renamed `gate_acted` to `gate_tripped` and added `gate_clamped_events`.
   - Labeled all Arm A trials `MEASUREMENT`.
   - Renamed `contact_*` to `overlaps_*`.
   - Widened the F3c and F3d pre-fault state read to 2.0 s.
   - Recorded the `F4_box_B2` timeout as ">70.0 s (censored)".
   - Documented that `Event.CLAMPED` has two causes.

## 6. Claims

**I claim, in ROS 2 Jazzy mock-hardware simulation, one WSL2 machine:**
- The Gate ran inline between Nav2 and `diff_drive_controller` with no edits to Nav2 or `gate/*` (5 of 5 valid `F1_B2` runs reached the goal with the idle relay).
- Without the relay, the Gate started latched and tripped after each goal (3 of 3 runs, plus `run_01`).
- After a 2.0 s freeze of `velocity_smoother`, the Gate held zero (4 of 4) and direct Nav2 resumed commanding (4 of 4).
- Through the Gate, 0 negative wheel commands reached the controller (9 of 9 valid B2 trials). Spin, back-up and a goal behind the robot were blocked. That is a loss of availability.
- At a 0.36 m margin I saw no measurable difference between the Gate and a tuned Nav2 monitor, in a small set of runs.

**I do not claim:**
- That this is a safety layer, or any certification or standards compliance.
- That the Gate stops a real robot in time, or that it stops earlier, later or at a different distance than a monitor tuned to the same margin.
- Any rate or percentage from the `CONFIRMED` counts. I wrote and revised the predictions.
- Any real-time behaviour. Stalls of over a second were seen on this host, and the Gate fails closed on them.
- Anything about real hardware, sensor noise, moving obstacles, other Nav2 versions or other controllers.
- A cause for the unidentified stalls.

## 7. Checks run

- **Windows host suite** (PyCharm, `QERRA_REQUIRE_NLP="1"`, `PYTHONPATH="."`, 19 Dec): 378 tests in 8.549 s, OK, 20 skipped (the live ROS modules). Also `hsr/` 20 of 20, `test_license_boundary` 4 of 4, `tests.test_cases` 15 of 15, `test_verify_manifest.py` 3 of 3. A clean Python 3.10 no-ROS venv check has not been run yet.
- **WSL2 Jazzy** (`colcon test --packages-select qerra_core`, `QERRA_REQUIRE_ROS2=1`, 20 Dec): 374 passed, 14 skipped, 0 errors, 0 failures, 388 total in 53.15 s, including `diff_drive` 6 of 6 and `tests/nav2_simplex/test_idle_relay.py` 7 of 7.

## 8. Reproduce

Needs WSL2 or Linux with Jazzy, `qerra_core` built and sourced, and the minimal headless Nav2 set: `nav2_lifecycle_manager`, `nav2_planner`, `nav2_navfn_planner`, `nav2_controller`, `nav2_regulated_pure_pursuit_controller`, `nav2_behaviors`, `nav2_bt_navigator`, `nav2_velocity_smoother` and `nav2_collision_monitor`.

```bash
python3 -m tests.nav2_simplex.run_phase3b --out-dir phase3b_out --run-id my_run
python3 -m tests.nav2_simplex.run_phase3b --out-dir phase3b_out --run-id my_run --only F1_B2_goal_idle --repeats 3
```

## 9. Open items

- Why Arm B2 `max_x` in F2a spread more than Arm A (1.1202 to 1.1843 m against 1.1129 to 1.1224 m).
- The cause of the stalls listed in section 4.
- Whether `diff_drive_controller` ignores a stale header stamp (one `/odom` result so far). The stamps of later frames in `run_04` Arm A cannot be checked from the saved files, because no per-frame CSV was saved.
- A log write that does not depend on a per-tick `fsync`. Per-tick `os.fsync()` stays unchanged for now (decision pending). This needs a design decision, and I have not changed any core file.
- The Python 3.10 check. It is optional, and I would only run it if I claim Python 3.10 support (same as in `README.md`).
- Numbers from a real differential-drive robot or a hardware-in-the-loop setup.
