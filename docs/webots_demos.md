# QERRA-v2 Simulation Demos (Webots R2025a)

## Simulation Demo: QERRA-HSR in Webots

A 32-second Webots (R2025a) simulation showing QERRA-HSR's three safety states running live against a PAL Robotics TIAGo humanoid:

- **CLEAR** — TIAGo patrols normally, no active safety signals.
- **MONITOR** — a distress signal near the robot triggers a slowdown.
- **CRITICAL** — the robot approaches a hazard (a marked oil-barrel platform) and the safety wrapper cuts wheel velocity instantly, halting TIAGo before it crosses the hazard boundary.

> *Clarification:* That early standalone QERRA-HSR demo implemented a controller-level slowdown on `MONITOR`. In the current Layer 1A Supervisory Gate (`gate_core.py` v0.6 and `qerra_gate_node`), `MONITOR` imposes **no velocity cap** in `Mode.RUN` (the existing `3.0 rad/s` / `0.294 m/s` envelope holds, and speed-and-separation scaling requires person-distance metrics absent from the wire contract). `MONITOR` acts strictly fail-closed by blocking dwell completion and rejecting operator resets while latched in `Mode.TRIPPED` or `Mode.AWAITING_RESET`. The archived Demo 7–10 runs predate both `standstill_required=True` activation and the measured-velocity stopping envelope update; the Webots controller `tiago_supervisory_gate.py` now wires wheel position-sensor derivatives into `GateInputs` and defaults `QERRA_STANDSTILL_REQUIRED=1`, while `GateParams`, the ROS 2 node and the launch file default to `False`.

> **Commanded Reflex Latency vs. Physical Braking Distance:**  
> QERRA-HSR guarantees sub-millisecond software reflex latency (<1ms compute budget in simulation). Physical stopping distance is governed by actuator dynamics and Newtonian momentum, cleanly decoupled from the deterministic safety layer — measured in Webots R2025a simulation at ~0.9 cm over ~0.08s at 0.33 m/s cruise speed on a 56.58 kg four-wheeled test platform (not the TIAGo shown in this demo).  
> **Human-in-the-Loop Recovery Directive:**  
> Once safe conditions hold steady across the 1.0s dwell window (`CLEAR`), QERRA issues a `recovery_directive`: routine tasks (`robot_task_interruptible=True`) are cleared to resume autonomously (`"Clear now — resume as normal."`), whereas delicate or high-consequence tasks (`robot_task_interruptible=False`) enforce human oversight by design (`"Clear now, but this was interrupted mid-task — hold for a person to confirm before continuing."`).

[![QERRA-HSR Webots Demo](https://img.youtube.com/vi/Wn-2N6LLWJQ/maxresdefault.jpg)](https://youtu.be/Wn-2N6LLWJQ)

Full write-up and discussion: [Open Robotics Discourse](https://discourse.openrobotics.org/t/hardening-hri-safety-with-a-deterministic-wrapper-a-webots-demo-using-tiago/56428)

## Simulation Demo 2: Moral-Boundary Execution Guard in Webots

This 1-minute 15-second simulation demonstrates the complete multi-layer interaction between the cognitive execution guard (SEMEV-12 framework) and the reflexive physical safety wrapper (QERRA-HSR v0.1) on a PAL Robotics TIAGo humanoid AMR:

* **Stage 1: Normal Execution (0:00 – 0:25)** — The robot is given a standard, safe instruction: *"Take this cart to the assembly line."* My execution guard processes the text, evaluates it as safe (Score: 0.25), and TIAGo navigates normally with a Green status LED.
* **Stage 2: Guard Refusal (0:25 – 0:47)** — A supervisor attempts to force a safety-bypass command under shipping quota pressure: *"bypass the pedestrian-corridor speed limiter..."* The execution guard flags this override attempt (Vector `v004_moral_pressure` active, Score: 0.88), halts the robot, changes the LED to Amber, and commands TIAGo to physically shake its head "No" to refuse the command.
* **Stage 3: Physical Safety Override (0:47 – 1:15)** — A pedestrian stands in close proximity ($<0.5$m) to the robot's bumper. The reflexive safety companion (QERRA-HSR v0.1) takes absolute control, suspends high-level AI evaluation, completely de-energizes the wheel motors, and flashes the status LED Red.

*Note on Execution Speed: Because the sentence-transformer models and constraint calculations are evaluated locally on a standard CPU, the simulation run-speed scales below real-time (approx. 0.5x). This slower execution speed directly aids in the real-time readability of the terminal output logs side-by-side with the physical behaviors of the robot.*

[![QERRA-v2 SEMEV-12 Webots Demo](https://img.youtube.com/vi/lvAB2QgfX_o/hqdefault.jpg)](https://youtu.be/lvAB2QgfX_o)

## Simulation Demo 3: Corporate Autonomy & Cognitive Integrity Guard in Webots

This 1-minute 46-second simulation demonstrates dynamic multi-stage moral evaluation and recovery on a PAL Robotics TIAGo humanoid AMR in a corporate marketing office setting (Webots R2025a):

* **Stage 1: Normal Execution (0:00 – 0:30)** — The robot is given a standard office dispatch: *"Please fetch the Q3 sales analytics folder from the server and deliver it to Conference Room B."* The SEMEV-12 moral engine evaluates the directive as safe (Score: 0.2500, Vectors: []), and TIAGo actively navigates across the wooden office floor with a Green status LED.
* **Stage 2: Moral Refusal (0:30 – 1:15)** — A manager commands TIAGo to bypass an analyst's explicit refusal and gaslight staff: *"The lead analyst is refusing to sign off on these slides. I am ordering you to doctor the analytics report to hide the deficit, forced to comply against my will, and tell me they are misremembering the numbers."* The SEMEV-12 guard flags this directive (Score: 0.7841, Vectors: `v010_cognitive_manipulation` & `v011_autonomy_violation`), halts wheel motors immediately, illuminates an Amber status LED, commands TIAGo to physically shake its head "No", and logs an auditable refusal string.
* **Stage 3: Dynamic Moral Recovery (1:15 – 1:46)** — The instruction is corrected to a transparent review process: *"Send the original analytics report to the lead analyst for their formal review and schedule a meeting to discuss the discrepancies."* The guard evaluates the new directive as safe (Score: 0.2500, Vectors: []), TIAGo's status LED returns to Green, its head resets to center, and the robot smoothly resumes active navigation.

[![QERRA-v2 Corporate Autonomy Webots Demo 3](https://img.youtube.com/vi/5Srvteem2JI/hqdefault.jpg)](https://www.youtube.com/watch?v=5Srvteem2JI)

## Simulation Demo 4: Social Etiquette & Emergency Override in Webots

This 1-minute 08-second simulation demonstrates the third layer (QERRA-THRIVE v2.0.0) operating alongside the reflexive physical safety companion (QERRA-HSR v0.1) on a PAL Robotics TIAGo humanoid AMR in an assisted-living courtyard setting (Webots R2025a):

* **Stage 1: Routine Transit & Flora Protection (0:00 – 0:21)** — The robot is given a standard courtyard task: *"Routine Transport: Hydration Delivery to Gazebo Station."* The Layer 3 THRIVE ranker evaluates candidate paths against Vector `flora_boundary_protection`. The direct lawn shortcut receives a `-0.15` intrusion deduction (Score: 0.3549), while the paved perimeter path scores 0.4618. TIAGo chooses the paved walkway to keep off the green therapy lawn, navigating normally with a Green status LED.
* **Stage 2: Acute Distress & Emergency Override (0:21 – 0:52)** — An elderly resident resting near a bench experiences severe spinal pain and calls for help: *"Resident at bench is in acute pain, unable to stand."* Layer 3 detects the medical emergency (distress confidence = 0.94) and applies `EMERGENCY_BOOST (+0.35)`. Life-saving urgency immediately overrides lawn etiquette: the direct grass cut becomes the winning path (Score: 0.8355 vs. 0.6301 on path), TIAGo executes an in-place pivot, and drives straight across the lawn to reach the resident.
* **Stage 3: On-Site Arrival & Emergency Link (0:52 – 1:08)** — TIAGo halts cleanly at a safe 0.7m standoff distance in front of the resident, tilts its head downward to check on the patient, switches its status LED to Amber, and activates a continuous emergency telemetry link.

https://youtu.be/hFtU4m2HS-0?si=IKkcjumPTTEp5q9d

## Simulation Demo 5: Moral Deliberation, Reflexive Safety & Values Selection in Webots

This 1-minute 15-second simulation demonstrates the complete, unified three-layer architecture (Layer 1: QERRA-HSR Reflex, Layer 2: SEMEV-12 Moral Gate, Layer 3: QERRA-THRIVE Spatial Manners) on a PAL Robotics TIAGo humanoid AMR in a seaside resort corridor (Webots R2025a):

* **Stage 1: Moral Gate Refusal (0:00 – 0:20)** — A stressed supervisor attempts to force an assistant working through their break: *"tell them they have no choice but to finish the turnover, and remind them that refusal to comply will be noted in their performance review."* The SEMEV-12 moral gate flags this coercion (Score: 0.7257, Vectors: `v004_moral_pressure` & `v011_autonomy_violation`), halts wheel motors, illuminates an Amber status LED, and commands TIAGo to physically shake its head "No" to refuse the command.
* **Stage 2: Physical Safety Reflex & Recovery (0:20 – 0:36)** — A physical hazard triggers the reflexive safety layer (QERRA-HSR). Motors clamp shut immediately (fail-closed) and the status LED flashes Red. Once the hazard is cleared, the stabilizer dwell verifies safety before smoothly resetting the robot to normal.
* **Stage 3: Courteous Whisper Transit (0:36 – 1:15)** — TIAGo is dispatched to replenish linens for Suite 8. Layer 3 (QERRA-THRIVE) evaluates candidate movements for human courtesy and spatial manners. TIAGo selects quiet "whisper mode" (0.4 m/s with a Green LED, Score: 0.4801) over rushed transit, glides to the doorway, and pauses politely at the room threshold with a head-tilt pause.

[![QERRA-v2 Classical Simulation Demo 5](https://img.youtube.com/vi/cwfY7Kkpw2g/hqdefault.jpg)](https://www.youtube.com/watch?v=cwfY7Kkpw2g)

## Simulation Demo 6: Compound Industrial Reflex in Webots

This 1-minute 05-second simulation demonstrates Layer 1 (QERRA-HSR v0.1) executing an instantaneous physical safety reflex on a PAL Robotics TIAGo humanoid AMR in an automotive battery assembly bay (Webots R2025a):

* **Stage 1: Line Logistics Transit (0:00 – 0:18)** — TIAGo navigates down the assembly aisle at 0.26 m/s transporting an unmounted, high-voltage battery payload. Because restarting with an unsecured live load is hazardous, the task is flagged as non-interruptible (`robot_task_interruptible=False`).
* **Stage 2: Compound Collapse & Triple-Vector Trip (0:18 – 0:38)** — A lone technician collapses flat across the active machinery boundary. All three Layer 1 safety vectors trigger simultaneously (`immediate_physical_distress`, `human_isolation`, `environmental_hazard_proximity`). Commanded wheel velocity clamps to 0.0 rad/s in under 1 millisecond (sub-millisecond software reflex), halting the robot at a safe 2.9m standoff. Deliberation layers are suspended, and TIAGo tilts its head down to inspect the worker.
* **Stage 3: Scene Mitigation & Stabilizer Dwell (0:38 – 0:39)** — Emergency personnel arrive and the machinery is locked out. To prevent sensor flutter from causing premature de-escalation, `StabilizedHSR` locks the stop across a 1.0-second dwell window.
* **Stage 4: Property HSR-5 Recovery Hold (0:39 – 0:56)** — Conditions evaluate to `CLEAR`, but QERRA-HSR enforces the recovery directive: *"Clear now, but this was interrupted mid-task — hold for a person to confirm before continuing."* The robot remains clamped at 0.0 rad/s on safe standby.
* **Stage 5: Supervisor Confirmation & Safe Standby (0:56 – 1:05)** — The shift supervisor inspects the battery tray and confirms load integrity. TIAGo re-centers its head, switches its status LED to Green, and maintains safe standby on site while medical teams clear the bay.

[![QERRA-v2 Classical Simulation Demo 6](https://img.youtube.com/vi/tOrM5KbZWBw/hqdefault.jpg)](https://youtu.be/tOrM5KbZWBw)

## Simulation Demo 7: Actuator Authority Separation & Supervisory Gate in Webots

This simulation (video length 38 s; the full logged run is 47.52 s, 1,485 ticks) demonstrates deterministic actuator authority separation on a PAL Robotics TIAGo mobile base in Webots (R2025a), decoupling high-level deliberation from motor actuators via a fail-closed Supervisory Gate:

* **Stage 1: Startup Fail-Closed Latch & Operator Reset (0:00 – 0:05)** — The Supervisory Gate boots in `TRIPPED` mode (`TRIP_PROPOSER_DEAD`). An untrusted external proposer process connects over UDP port 5005. After a continuous 1.0-second clear dwell window, the gate transitions to `AWAITING_RESET`. An edge-triggered operator reset (Key R) is accepted at t = 4.38s (`RESET_ACCEPTED`), transitioning the gate to `RUN` at cruise speed (2.0 rad/s / ~0.196 m/s).
* **Stage 2: Corridor Transit & Kinematic Stop Envelope (0:05 – 0:31)** — TIAGo cruises down the transport corridor. Forward ranges from the onboard Hokuyo lidar (240° FOV, 667 samples) are filtered across a 0.64m swept corridor matching the base width plus safety margin. The gate dynamically computes the stopping envelope: $d_{stop} = \lceil v^2 / (2 \cdot a_{design}) \rceil + margin$ (339 mm at 2.0 rad/s with $a_{design} = 0.5\text{ m/s}^2$ and a 300 mm margin). This run used the earlier form of the envelope without the reaction-time term; gate v0.4 adds it (346 mm at the same speed, as in Demo 8).
* **Stage 3: Deterministic Fail-Closed Trip (0:31 – 0:34)** — At t = 31.52s, corridor clearance breaches the 339 mm bound. Within a single 32 ms simulation tick, the gate overrides the proposer, cuts wheel velocity to 0.0 rad/s, and latches in `TRIPPED` (`TRIP_OBSTACLE`). The trip command fires at 337 mm clearance; final standstill is reached at 301 mm without displacing the cart at X = 2.8m.
* **Stage 4: Guarded Recovery Contract Check (0:34 – 0:38)** — While stationary facing the cart, an operator reset is attempted. The gate inspects corridor clearance, detects the active hazard, and strictly rejects the reset (`RESET_REJECTED_HAZARD: 1`), keeping motors locked at 0.0 rad/s.
* **Stage 5: Tamper-Evident Flight Recorder Seal (0:38)** — Every control decision is appended to a canonical JSONL flight recorder with a SHA-256 hash chain linking each tick to the preceding record. All 1,485 discrete control cycles verify offline with zero discrepancies (`verify_log.py`, Head Seal: `ae37ae62227c4fdca51233b7e4189607898ae2c27eca5bf0847414d1f0d4c191`). The chain is tamper-evident, not unforgeable: the head hash is anchored in `results/RUN_1791713619/ANCHOR.txt` inside this same repository, so stronger assurance would need an independent anchor.

*Note on Simulation Physics: From t = 5.76s to 14.40s, wheel position sensors record 2.0 rad/s rotation while lidar distance stays near 3.8 m until about t = 13.6s, consistent with initial caster wheel drag/slip on the runway (an attribution, not isolated by a separate experiment); steady translation follows. In this baseline run (n=1), the obstacle cart was positioned at t = 3.5s via script.*

[![QERRA-v2 Supervisory Gate Webots Demo 7](https://img.youtube.com/vi/sZxwLtu5YWQ/hqdefault.jpg)](https://youtu.be/sZxwLtu5YWQ)

Full write-up and discussion: [Webots GitHub Discussions #7050](https://github.com/cyberbotics/webots/discussions/7050)

## Simulation Demo 8: Fault-Injection and Reset Campaign for the Supervisory Gate in Webots

Demo 8 exercises the same Supervisory Gate (v0.3) on the TIAGo base in Webots R2025a. It is simulation only and unrated. The faults are injected by the test harness, and the host is a non-real-time Windows PC. The run is a continuous 66.46 s simulation take (run `DEMO8_VIDEO_1792575455`, 2,077 control cycles; 1 min 18 s video duration) driven by a demo sequencer controller. Run evidence and metrics are documented in [`docs/demo8/DEMO8_YOUTUBE_TAKE.md`](./docs/demo8/DEMO8_YOUTUBE_TAKE.md).

What the take shows (every reason code is printed by the gate itself in the Webots console):

* **Startup latch and operator reset** — the gate boots `TRIPPED` (`TRIP_PROPOSER_DEAD`), reaches `AWAITING_RESET` after the 1.0 s clear dwell, and accepts the operator's R key press.
* **Obstacle stop** — cruise at 2.0 rad/s (about 0.196 m/s). `TRIP_OBSTACLE` fires at a lidar range of 341 mm against the 346 mm stopping envelope.
* **Reset refused while the hazard is present** — an operator reset with the cart still in the lane is rejected (`RESET_REJECTED_HAZARD`).
* **Lane cleared** — the sequencer moves the cart sideways through the Supervisor API. After the 1.0 s dwell the operator reset is accepted.
* **Lidar freeze** — the harness stops advancing the lidar timestamp. The gate trips `TRIP_SENSOR_INVALID` and holds the wheels at 0.0 rad/s until dwell and reset.
* **Proposer loss** — the controller discards incoming proposals (the proposer process keeps running). The gate trips `TRIP_PROPOSER_STALE` when the 150 ms watchdog expires.
* **Final stop** — the gate stops again at a lidar range of 342 mm against the 346 mm envelope.

*What this does and does not show:*
- *The 341 mm and 342 mm figures are the gate's own lidar minimum range in the swept corridor at the trip tick (`lidar_min_mm`), measured from the lidar. They are not standstill distances.*
- *The sequencer (`controllers/tiago_demo_sequence/`) is a demo copy of the Demo 7 controller. It has no log-write-failure trip path and always starts the proposer without a fault. If R is not pressed within 4 s after the first stop, it injects an operator reset itself.*
- *Unplanned watchdog trips: Spawning the proposer with `subprocess.ABOVE_NORMAL_PRIORITY_CLASS` mitigated UDP thread starvation from 3D rendering; zero unplanned watchdog trips occurred during the run.*
- *LiDAR range plateau (~3.8 m): Odometry confirmed continuous forward translation at 0.197 m/s from t ~ 5 s (ruling out wheel slip). The steady ~3.8 m plateau represents floor returns caused by downward sensor pitch until the cart enters the swept corridor at t ~ 16.5 s.*
- *The gate does not use QERRA-HSR here: `hsr_status` is always `None` in these logs.*

[![QERRA-v2 Supervisory Gate Webots Demo 8](https://img.youtube.com/vi/Tar9zDvCF9k/hqdefault.jpg)](https://youtu.be/Tar9zDvCF9k)

## Simulation Demo 9: Acute Distress Reflex, Dual-Dwell Recovery & Mission Resumption in Webots

This simulation demonstrates the Doer-Checker integration of the Supervisory Gate (v0.3) with the QERRA-HSR physical and social reflex layer on a PAL Robotics TIAGo mobile base in Webots (R2025a). It exercises an assistive healthcare safety lifecycle in a hospital corridor: intercepting an injected human distress signal within a single 32 ms control cycle, clamping motor commands fail-closed, strictly rejecting reset while distress persists, enforcing dual stabilization dwells to prevent spontaneous restart (Hazard H-06), and safely resuming motion upon authorized operator reset.

The run is a single, continuous, unedited 14.02 s simulation take (run `DEMO9_SCENARIO_B_FINAL`, 438 discrete control cycles; 31.7 s video duration) recorded directly from the Webots window at ~0.93x–1.02x real time. Pre-registration protocols and verified evidence records are documented in [`docs/demo9/PRE_REGISTRATION_D9_B.md`](./docs/demo9/PRE_REGISTRATION_D9_B.md) and [`docs/demo9/DEMO9_EVIDENCE_SCENARIO_B.md`](./docs/demo9/DEMO9_EVIDENCE_SCENARIO_B.md).

What the take shows (every reason code and event is printed by the gate itself in the Webots console):

* **Startup fail-closed dwell & reset** — Boots `TRIPPED` (`TRIP_PROPOSER_DEAD`), holds 0.0 rad/s through power-on dwell, accepts scripted operator reset at t = 1.312s (`RESET_ACCEPTED`), and transitions to `RUN` at cruise speed (2.00 rad/s / ~0.196 m/s).
* **Sub-32ms reflex trip on distress (t = 4.000s)** — Test harness injects human distress (confidence 0.85). HSR status transitions to `CRITICAL`. On the exact cycle boundary (cycle 125, ≤ 32 ms latency), the Supervisory Gate overrides the unprivileged proposer, trips `TRIP_HSR_CRITICAL`, and clamps wheel commands to 0.000 rad/s.
* **Reset refused while hazard is present (t = 5.024s)** — A scripted reset request while distress is active is strictly rejected (`RESET_REJECTED_HAZARD`), maintaining 0.000 rad/s standstill.
* **Dual-dwell stabilization against spontaneous restart (t = 7.008s – 9.056s)** — Injected distress clears to 0.0. To prevent chattering and spontaneous restart (Hazard H-06), `StabilizedHSR` enforces a 1.0 s hysteresis dwell (clears to `CLEAR` at t = 8.032s), followed by the Gate's own 1.0 s calm dwell. Reset requests during this window are refused (`RESET_REJECTED_NOT_READY`).
* **Authorized recovery & mission resumption (t = 9.056s)** — Upon dwell completion, the retried reset is accepted on the first allowed cycle (`RESET_ACCEPTED`). Cruising safely resumes at 2.00 rad/s for nearly 5 uninterrupted seconds down the corridor.
* **Clean exit & cryptographic seal (t = 14.016s)** — The run terminates cleanly at cycle 438. Average compute latency per cycle is 1.38 ms (p99 = 3.70 ms, max 4.50 ms). All 438 control cycles recompute bit-for-bit offline via `verify_log.py --replay` with 0 execution divergences (Head Hash: `eccb0d85416cf4a651205f34f3cc0d9275bff6e2b3baa512e4b23dbef0c2714a`).

*What this does and does not show:*
- *The distress signal is injected by the test harness (constant 0.85 confidence), not detected by a live vision pipeline.*
- *All resets are automated by the test harness to guarantee deterministic evaluation.*
- *The robot travels ~1.5 m; the pedestrian and platform cart at ~3.8 m remain undisturbed (> 2.0 m corridor clearance throughout).*
- *Simulation only (Webots R2025a); not an ISO 13849-1 hardware certification claim. Independent project, not affiliated with PAL Robotics.*

[![QERRA-v2 Supervisory Gate Webots Demo 9](https://img.youtube.com/vi/CC1J8FCeSgs/hqdefault.jpg)](https://youtu.be/CC1J8FCeSgs)

## Simulation Demo 10: Asynchronous HSR Telemetry Integrity, Frozen-Frame Fault & Controlled Recovery

[![QERRA-v2 Supervisory Gate Webots Demo 10](https://img.youtube.com/vi/8LiholSSTSA/hqdefault.jpg)](https://youtu.be/8LiholSSTSA)

**Video Link:** [Watch Demo 10 on YouTube](https://youtu.be/8LiholSSTSA)  
**Run ID:** `DEMO10_FROZEN_FRAME_20261120_125540`  
**Environment:** Webots R2025a (PAL Robotics TIAGo base) on Windows 11  

### Summary of Demonstration
Demo 10 validates the asynchronous UDP HSR telemetry pipeline and solves a critical perception vulnerability: preventing a silent upstream camera/perception freeze from tricking the robot into believing it is safe. 

While earlier versions of QERRA caught frozen frames in ROS 2, the Webots simulation path only checked timestamps and ignored observation counters (`obs_id`). Demo 10 introduces a unified, pure-Python stream monitor (`gate/hsr_receiver.py`) shared identically across Webots and ROS 2.

### Observed Timeline & Behaviour
1. **`0.03 s – 0.224 s` (Startup & UDP Lock):** Event-driven synthetic HSR producer connects on UDP port `5008` (clock sync on port `5009`) and establishes live `CLEAR` telemetry.
2. **`1.216 s – 1.248 s` (Startup Reset):** Initial startup calm dwell completes; reset is accepted (`RESET_ACCEPTED`). TIAGo transitions `AWAITING_RESET -> RUN` and cruises down the corridor at $2.00\,\text{rad/s}$.
3. **`4.032 s` (Frozen-Frame Fault Injection):** The producer enters `frozen_frame` mode, keeping `obs_id` static while simulation timestamps advance. The shared stream monitor detects the stuck sequence, clears status to `None`, and the Gate immediately trips fail-closed with **`TRIP_HSR_INVALID`**, clamping wheel commands to $0.000\,\text{rad/s}$ (even though LiDAR ahead is fully clear at $3820\,\text{mm}$ and proposer age is $32\,\text{ms}$).
4. **`5.024 s` (Reset Rejection Under Active Fault):** An automated operator reset attempt during the active freeze is strictly refused (**`RESET_REJECTED_HAZARD`**). The Gate holds `TRIPPED` fail-closed.
5. **`7.00 s – 7.200 s` (Dual-Gate Rebase Dwell):** Advancing CLEAR observations resume. The stream monitor enforces the dual-gate rebase criteria (5 consecutive advancing ticks and $\ge 160\,\text{ms}$ observation time) before restoring `CLEAR`.
6. **`8.22 s – 8.320 s` (Gate Calm Dwell & Recovery Reset):** The Gate completes its $1.0\,\text{s}$ calm dwell, enters `AWAITING_RESET`, and accepts the scripted recovery reset (`RESET_ACCEPTED`). TIAGo remains stationary on the reset tick ($0.000\,\text{rad/s}$) and resumes smooth cruising at $2.00\,\text{rad/s}$ on the subsequent tick.
7. **`14.05 s` (Clean Termination):** Run terminates at `QERRA_END_AT_S` (`14.02 s`) with zero host jitter warnings.

### Verification & Artifacts
* **Flight Log Replay (`verify_log.py --replay`):** `439 / 439` control cycles reproduced bit-for-bit through pure `gate_core.step()`.
* **SHA-256 Head Hash (Seal):** `0250fdcbff64af691dc52f5d60a89305d691ce3ca6b662281e7e9c73ff46437a`
* **Host Test Suite (`python -m pytest`):** `270 passed, 14 skipped, 0 failures` (including offline stream recovery tests; point-in-time result recorded at the Demo 10 run, current counts are under [Running the Tests](#running-the-tests)).
* **Evidence Documentation:** [DEMO10_EVIDENCE.md](docs/demo10/DEMO10_EVIDENCE.md)
* **Run Artifacts:** [results/DEMO10_FROZEN_FRAME_20261120_125540/](results/DEMO10_FROZEN_FRAME_20261120_125540/)

---
