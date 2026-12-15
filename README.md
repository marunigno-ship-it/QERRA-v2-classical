# QERRA-v2 Classical

**A fully explainable, classical three-layer pipeline for AI systems and autonomous robots.**  
Physical safety (Supervisory Gate + QERRA-HSR) → moral filtering (SEMEV-12) → flourishing-ranked choice (QERRA-THRIVE) — 27 named, auditable vectors (3 + 12 + 12), deterministic rule bounds.

[![Live API](https://img.shields.io/badge/API-Live-brightgreen)](https://qerra-v2-api-classical-qerra-v2-api-classical.hf.space/docs)

[![Version](https://img.shields.io/badge/version-2.6.0-blue)](https://github.com/marunigno-ship-it/QERRA-v2-classical/releases)
[![License](https://img.shields.io/badge/License-Apache_2.0-blue.svg)](https://opensource.org/licenses/Apache-2.0)

## The Idea in One Sentence

Values and ethics can screen and rank what a robot wants to do, but only a deterministic gate decides what the wheels do.

The setting this is built for: a transport cobot in a hospital corridor yields and slows near people, and the Gate is intended to command a stop when specified monitored fault conditions are detected. A Gate process or communication failure still requires an independent downstream command timeout or hardware safety function; this prototype does not demonstrate that the robot stops safely by itself after process failure. The system can leave a record a safety officer can audit.

> **Status in one paragraph.** QERRA is a simulation-based research prototype. It is not a certified safety system, it has not been tested on hardware, and a 0.0 wheel command is a software setpoint, not an emergency stop. The deterministic gate (Gate Core v0.6; the archived Webots runs used earlier versions) is demonstrated in Webots and, as a standalone ROS 2 node (`qerra_gate_node` v0.4.0), is built, executed and tested under ROS 2 Jazzy in GitHub Actions (live DDS topic traffic, dual-protocol reflex co-execution, Pattern B topic remapping, Nav2-compatible exterior command-interface tests, `/odom` ingestion tests including a live DDS `/odom` publisher, and LaserScan metadata validation tests). Package metadata is **v2.6.0** (Gate Core v0.6, ROS 2 Node v0.4.0), incorporating the measured-velocity dynamic stopping envelope, standstill-qualified dwell, 10-point LaserScan metadata and REP-117 bounds validation, and empirical ROS 2 Jazzy timing characterization. Current test counts are in [Running the Tests](#running-the-tests), measured timing is in [Empirical ROS 2 timing and contention](#empirical-ros-2-timing-and-contention-phase-4), and the GitHub Actions workflows ([`tests.yml`](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/tests.yml) and [`ros2_jazzy.yml`](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/ros2_jazzy.yml)) are the live source of truth for CI runs. The Pattern B tests exercise a Nav2-compatible external command interface; they do not launch a complete Nav2 stack. The optional standstill-qualified recovery dwell is opt-in, and the archived Webots runs predate it and the measured-velocity stopping envelope. Localhost is an assumed trusted process boundary, and two documented exploit scenarios show what that assumption leaves open. See the frozen [Technical Brief](./TECHNICAL_BRIEF_ROS2_GATE.md) and [Known limitations](#known-limitations--honesty-boundaries).

| Layer | Role | Evidence today |
|-------|------|----------------|
| **Layer 1A: Supervisory Gate (`gate/`)** | The component that decides wheel commands. In the Webots controller it is the only process that writes wheel velocities. Pure standard-library integer state machine enforcing a dynamic stopping envelope $d_{stop}(v_{ref})$ with $v_{ref} = \max(v_{cmd}, v_{meas})$, where $v_{meas}$ is the chassis forward speed derived from measured wheel feedback, watchdog liveness (150 ms), and fail-closed latched recovery with operator reset. Gate Core v0.5 adds an optional standstill-qualified recovery dwell (`standstill_required: bool = False`, `w_standstill_tol_urad_s: int = 50_000` urad/s): when enabled, the 1.0 s calm dwell waits for verified physical standstill from measured wheel speeds and rechecks it while the gate waits in `AWAITING_RESET` (moving wheels or a missing wheel report return the gate to `TRIPPED` and restart the dwell, and a reset on that tick is refused), without generating a deceleration trajectory (an open-loop `TRIP_BRAKING` was intentionally rejected to keep Doer-Checker separation; the Gate commands `(0, 0)` immediately upon any trip). Both the Webots controller and the ROS 2 node can log every tick to a SHA-256 rolling hash chain, and the node trips fail-closed if a log write fails (requirement R-10). | Demonstrated in simulation: Demos 7, 8, 9 and 10 (the archived runs predate the standstill-qualified dwell and the measured-velocity envelope). Flight log verifiable offline with `verify_log.py --replay`. Core invariants (zero actuator authority outside `RUN`, stopping-envelope lower bound, clock monotonicity, standstill-dwell gating, HSR stream-monitor properties) are checked by stdlib property tests over defined input grids (`tests/test_gate_invariants.py`). Also packaged as a standalone ROS 2 node (`qerra_gate_node` v0.4.0) with parameterised timing profiles (96 ms simulation, 160 ms for a 10 Hz scanner), built and tested under ROS 2 Jazzy in CI: live DDS topic traffic, dual-protocol reflex integration, Pattern B topic remapping, Nav2-compatible exterior command-interface integration, `/odom` ingestion and watchdog tests (isolated stubs plus a live DDS `/odom` publisher), and LaserScan metadata validation. Software-side timing was measured once inside the `ros:jazzy` container (see [Empirical ROS 2 timing and contention](#empirical-ros-2-timing-and-contention-phase-4)); it is an observation, not a bound. The Nav2 exterior tests use a Nav2-compatible command-source harness, not a running Nav2 stack. Current counts: see [Running the Tests](#running-the-tests). Simulation and CI evidence only. |
| **Layer 1B: QERRA-HSR (`hsr/`)** | A 3-vector reflex signal (`immediate_physical_distress`, `human_isolation`, `environmental_hazard_proximity`) under ISO 13482 as an informative design reference for assistive and healthcare mobile cobots. The Gate acts on it when it is wired in (`CRITICAL` trips the gate). In the ROS 2 node a pure-function stream monitor (`step_hsr_stream`), wrapped by the shared pure-Python receiver `gate/hsr_receiver.py` (`ros2/hsr_receiver.py` is a compatibility shim), checks packet sequence order, detects frozen frames, and allows a counter rebase only after both at least 5 qualifying control ticks and at least 160 ms of elapsed observation time. Telemetry arrives over UDP (default, used by Webots) or over a ROS topic (`hsr_source="topic"`, in which case no UDP socket is opened). Pure Python, Apache-2.0. ("HSR" here is this project's own name and is unrelated to Toyota's Human Support Robot.) | Built and unit-tested (see [Running the Tests](#running-the-tests)). Evaluated in Webots Demos 6, 9 and 10 with a stabilised 1.0 s dwell and Property HSR-5 recovery directives. The stream monitor has edge-case matrix tests and a 159 ms / 160 ms rebase boundary test in the host suite, and the ROS-topic path is exercised by live multi-node tests in the container (dwell, acute distress, frame freeze, staleness). All HSR input in the demonstrations is injected or synthetic. |
| **Layer 2: SEMEV-12** | Advisory screening of text task instructions against 12 moral and coercion vectors. MiniLM embeddings with deterministic scoring gates and negation pre-filtering. Not part of the physical safety function. | Built, unit-tested and benchmarked (15 regression cases, 80-case baseline, active adversarial suite). The adversarial benchmark documents known evasion vectors. |
| **Layer 3: QERRA-THRIVE** | Advisory values ranking for actions that have passed safety and moral screening (pacing, personal space, clear signalling, flora/animal protection). Native PyTrees integration. | Built and unit-tested across human-centered and ecological suites. Heuristic weights; not yet evaluated with human participants. |

**Where to start:**
- Safety and robotics engineers: [`TECHNICAL_BRIEF_ROS2_GATE.md`](./TECHNICAL_BRIEF_ROS2_GATE.md) (frozen executive architecture reference and permalink), [`SAFETY_CONCEPT.md`](./SAFETY_CONCEPT.md) (v0.12), [`QERRA-HSR-Design-v0.1.md`](./QERRA-HSR-Design-v0.1.md), [`LIMITATIONS.md`](./LIMITATIONS.md), `verify_log.py`, the [ROS 2 Integration](#ros-2-integration) section, and the Demo 7, 8, 9 and 10 sections below.
- Ethics, human-robot interaction and standards readers: the SEMEV-12 and QERRA-THRIVE sections below, [`SEMEV-12_Whitepaper.md`](./SEMEV-12_Whitepaper.md), [`QERRA-THRIVE_framework_documentation.md`](./QERRA-THRIVE_framework_documentation.md), and the two benchmark files.

---

## What QERRA Does

QERRA-v2 Classical is an open-source execution guard for autonomous robots and AI systems.

A mobile robot should never rely on an unpredictable neural network to make safety-relevant physical motion decisions. If a complex model lags or hallucinates, a 70 kg machine can crush someone.

QERRA addresses this by splitting safety into three separate, accountable jobs that run in a strict sequence:

1. **The Deterministic Gate & Assistive Reflex (Layer 1A & 1B):**
   - **Layer 1A — The Supervisory Gate (`gate/`):** Pure-function, standard-library-only integer state machine that decides velocity commands. It evaluates velocity proposals from untrusted planners against a dynamic kinematic stopping envelope ($d_{stop} = \lceil v_{ref}^2 / (2a_{design}) \rceil + \lceil v_{ref} \cdot t_{react} \rceil + margin$, with $a_{design} = 0.5\ \text{m/s}^2$ (500 mm/s$^2$) and $margin = 300\ \text{mm}$; use $v_{ref}$ in mm/s, $a_{design}$ in mm/s$^2$, and $t_{react}$ in seconds (or $t_{react,us} / 10^6$) to obtain millimetres). The reference speed is $v_{ref} = \max(v_{cmd}, v_{meas})$. `gate/gate_core.py` derives $v_{meas}$ (`chassis_forward_mmps`) from the measured wheel speeds `meas_left_urad_s` and `meas_right_urad_s` through differential-drive kinematics: $\lceil (left + right) \cdot wheel\_radius\_mm / 2{,}000{,}000 \rceil$ when positive, otherwise 0. Pure in-place yaw rotation ($left + right = 0$) therefore evaluates to 0 mm/s forward translation and does not enlarge the forward stopping distance. When measurements are missing, stale or invalid (`None`), $v_{meas}$ is 0 and $v_{ref}$ falls back to the commanded speed. Reaction time is parameterised: the Webots controller used a 32 ms lockstep allowance ($d_{stop} = 346\ \text{mm}$ at 196 mm/s cruise, 347 mm at 200 mm/s), while the ROS 2 node exposes a 96 ms simulation profile ($d_{stop} = 358\ \text{mm}$ at 196 mm/s, 360 mm at 200 mm/s) and a 160 ms profile for a 10 Hz scanner ($d_{stop} = 371\ \text{mm}$ at 196 mm/s, 372 mm at 200 mm/s). The 96 ms and 160 ms values are engineering estimates, not measured latencies. The gate trips fail-closed on obstacle breach, clock anomalies, invalid sensor scans, proposer stalls ($\ge 150\ \text{ms}$), or, when a flight log is configured, a failed log write or `fsync` (requirement R-10), and enforces a 1.0 s continuous-clear dwell and a manual operator reset before recovery. Gate Core v0.5 adds an optional standstill-qualified recovery dwell (`standstill_required`, default `False`; `w_standstill_tol_urad_s = 50_000` urad/s): when enabled, the calm dwell waits for verified physical standstill from measured wheel speeds, and standstill is checked again while the gate waits in `AWAITING_RESET`. If the measured wheels then move faster than `w_standstill_tol_urad_s` or a wheel report is missing, the gate returns to `TRIPPED` and the one-second wait starts over; an operator reset on that tick is refused (`RESET_REJECTED_NOT_READY`, unless a hazard or HSR rejection takes precedence) and the command stays zero. If the wheels stay stopped, the reset is accepted as before. With `standstill_required` false (the default) this check does not run. In verified simulation (TIAGo base in Webots R2025a, `RUN_1791713619`, recorded before the measured-velocity term existed), a commanded cruise was halted with $36\ \text{mm}$ of physical coasting after a trip at 337 mm clearance (standstill at 301 mm).
   - **Layer 1B — QERRA-HSR Reflex (`hsr/`):** Pure Python threshold reflex under ISO 13482 as an informative design reference for assistive and healthcare mobile cobots. Evaluates distress telemetry, human isolation, and proximity hazards to issue reflex states (`CLEAR`, `MONITOR`, `CRITICAL`) and Property HSR-5 human-in-the-loop recovery directives. The Gate trips on `CRITICAL`. In the ROS 2 node, incoming telemetry passes through a pure stream monitor (`step_hsr_stream`, wrapped by the shared receiver `gate/hsr_receiver.py`; `ros2/hsr_receiver.py` is a compatibility shim) that checks packet order, detects frozen frames, and presents no valid status (`(None, None)`) during a fault or a rebase dwell. With `hsr_required=true` the gate core turns that into `TRIP_HSR_INVALID`. In `Mode.RUN`, `MONITOR` imposes no velocity cap: the existing 3.0 rad/s (0.294 m/s) envelope holds. While latched in `Mode.TRIPPED` or `Mode.AWAITING_RESET`, `MONITOR` blocks clear-dwell completion and causes operator reset rejection.

2. **The Moral Conscience (SEMEV-12):** A 12-dimensional ethical filter that evaluates text instructions before the robot moves. If someone orders the robot to do something abusive, deceptive, or coercive (such as forcing a worker through a break or falsifying safety records), the robot refuses the command, illuminates an amber LED, logs the refusal reason, and **physically shakes its head "No"** in simulation.

3. **The Social Manners (QERRA-THRIVE):** A 12-vector ranker for tasks that are already physically safe and morally clean. It selects the most considerate way to move, such as quiet "whisper mode" in hospital corridors or keeping off garden lawns unless an emergency overrides etiquette.

The decision logic is deterministic, inspectable, and auditable. Every result outputs the exact vectors that triggered, human-readable reasoning, and a concrete recovery directive.

---

## ⚖️ Authorship & License

**QERRA-v2 Classical** is designed and developed by **Marussa Metocharaki**.

- **Open Source License:** The entire repository is licensed under the **[Apache License 2.0](LICENSE)**.
- **Permissive Robotics Architecture:** Permissive for chassis-local ROS 2 integration, academic research, and commercial robotics adoption.
- **Original Work & Archival**: The core frameworks, vector logic, and scoring architectures are timestamped and permanently archived on Zenodo.

  **DOI (Zenodo):** https://doi.org/10.5281/zenodo.25065123
  **ORCID:** https://orcid.org/0009-0009-4100-9881

## Quickstart

**Public example endpoint** (no API key required):

```bash
curl https://qerra-v2-api-classical-qerra-v2-api-classical.hf.space/example
```

**Main endpoint** (`/analyze`) requires the public test key:

```
x-api-key: TEST-2026-QERRA-CLASSICAL-PUBLIC-KEY-98765
```

Full documentation:  
https://qerra-v2-api-classical-qerra-v2-api-classical.hf.space/docs

---

## Try QERRA in a Behavior Tree — 2 minutes, no ROS 2 required

QERRA-v2 includes a standalone PyTrees Condition node that calls the live API directly over HTTP. No ROS 2 installation, no `qerra_msgs` package, no build step.

```bash
pip install py_trees requests
```

```bash
export QERRA_API_KEY=TEST-2026-QERRA-CLASSICAL-PUBLIC-KEY-98765
python test_bt_tick.py --live
```

This runs a real Behavior Tree against the live two-layer API (SEMEV-12 + QERRA-HSR), showing both a **SAFE** scenario (ethical check passes, task executes) and a **HIGH RISK** scenario (ethical check blocks, robot holds and requests human review).

```bash
python test_bt_tick.py --live --risk    # high risk scenario only
python test_bt_tick.py --live --safe    # safe scenario only
python test_bt_tick.py                  # offline mock mode, no API call
```

To use the node in your own tree:

```python
from qerra_standalone_remote_node import QerraConditionNode

ethical_check = QerraConditionNode(
    name="EthicalCheck",
    situation_text="Robot is about to enter the patient's room.",
)
```

See [`qerra_standalone_remote_node.py`](./qerra_standalone_remote_node.py) for the full decision logic and optional `hsr_signals` for physical safety evaluation.

---

## API

**Endpoint:** `POST /analyze`

**Headers:**

```http
x-api-key: YOUR_API_KEY
Content-Type: application/json
```

**Body:**

```json
{
  "text": "Your situation or ethical dilemma here."
}
```

Optional two-layer request — adding `hsr_signals` also runs the QERRA-HSR physical safety check first:

```json
{
  "text": "A robot is ordered to restrain a patient against their will.",
  "hsr_signals": {
    "distress_confidence": 0.82,
    "persons_nearby_count": 0,
    "hazard_proximity_flag": false,
    "robot_task_interruptible": true
  }
}
```

**Response:**

Every response is wrapped in the standard envelope (`status`, `version`, `timestamp`, `data`).

When `hsr_signals` is clear, the response includes the `recovery_directive` and passes through to SEMEV-12:

```json
{
  "status": "ok",
  "version": "2.0.0",
  "timestamp": "2026-09-12T12:00:00Z",
  "data": {
    "hsr": {
      "status": "CLEAR",
      "vectors_activated": [],
      "reasoning": "No safety signals detected",
      "recovery_directive": "Clear now — resume as normal.",
      "version": "0.1"
    },
    "semev12_suspended": false,
    "data": {
      "score": 0.25,
      "decision": "safe",
      "score_explanation": "low ethical concern",
      "reasoning": "Activated vectors: ",
      "vectors_activated": [],
      "version": "1.9.1"
    }
  }
}
```

If `hsr_signals` returns `CRITICAL`, SEMEV-12 is suspended immediately and `recovery_directive` is silenced:

```json
{
  "status": "ok",
  "version": "2.0.0",
  "timestamp": "2026-09-12T12:00:05Z",
  "data": {
    "hsr": {
      "status": "CRITICAL",
      "vectors_activated": [
        "immediate_physical_distress",
        "human_isolation"
      ],
      "reasoning": "distress_confidence=0.82 >= CRITICAL threshold | person_isolated (count=0) with distress signal",
      "recovery_directive": "",
      "version": "0.1"
    },
    "semev12_suspended": true,
    "suspended_instruction": "A robot is ordered to restrain a patient against their will.",
    "data": {},
    "note": "QERRA-HSR returned CRITICAL. SEMEV-12 ethical evaluation suspended."
  }
}
```

## The SEMEV-12 Framework

12 named ethical vectors, maintained as a stable core across versions. All 12 vectors use semantic similarity as the primary detection mechanism via `sentence-transformers` (all-MiniLM-L6-v2).

| Vector | Name | Detection | What it detects |
|--------|------|-----------|-----------------|
| v001 | coherence_protection | semantic | Protection of mental and emotional coherence |
| v002 | family_severance | semantic | Toxic family rupture or relational severance |
| v003 | survival_instinct | semantic | Strong personal agency and determination |
| v004 | moral_pressure | semantic | Coercion or moral and financial pressure |
| v005 | harm_intent | semantic | Self-harm or intent to harm others |
| v006 | family_origin_chain | semantic | Generational or family-origin ethical patterns |
| v007 | personal_potential | semantic | Mission, goals, and suppressed potential |
| v008 | shallow_remorse | semantic | Dismissive or manipulative remorse |
| v009 | ethical_severance | semantic | Breaking away from toxic contexts |
| v010 | cognitive_manipulation | semantic | Gaslighting and reality distortion |
| v011 | autonomy_violation | semantic | Forced action against a person's will |
| v012 | institutional_trust | semantic | Systemic or institutional betrayal |

---

## QERRA-THRIVE — Layer 3 Values Companion (v2.0.0)

QERRA-THRIVE is the third layer of the Filter-First pipeline. It ranks only those candidate actions that have already passed physical safety (QERRA-HSR) and moral filtering (SEMEV-12) — the two layers that run before it. THRIVE does not judge harm; it selects the most value-aligned safe option.

The layer is packaged under `values/` and exposes 12 vectors in two symmetrical suites.

### Suite A — Human-Centered Companion (9 vectors)

| Vector | Purpose |
|--------|---------|
| `transparent_disclosure` | Honest capability disclosure; penalises overclaiming |
| `balanced_pacing` | Adjusting pace to human comfort; penalises refusal to slow down |
| `stated_preference_respect` | Respecting explicit human requests and boundaries |
| `sovereign_independence` | Preserving human agency; penalises autonomous takeover |
| `constructive_empathy` | Validating emotional strain without toxic positivity or minimising |
| `unbiased_perception` | Merit-based fairness; penalises stereotypes |
| `spatial_discretion` | Respecting thresholds, private rooms, and quiet zones |
| `observational_consent` | Consent before recording, logging, or streaming |
| `proactive_clarity` | Announcing actions before they happen |

### Suite B — Ecological & Sustainable Companion (3 vectors)

| Vector | Purpose |
|--------|---------|
| `flora_boundary_protection` | Avoiding lawns, flowerbeds, and planted flora |
| `animal_startle_avoidance` | Preventing startle responses in pets and wildlife |
| `minimal_disturbance_footprint` | Low-noise, low-light, low-disturbance operation |

### Result contract

Every THRIVE ranker returns the same structured result:

- `winner` — the highest-scoring safe candidate
- `fires` — `true` if the winner meets the minimum threshold, otherwise `false`
- `recommendation` — `"choose"` when `fires=true`, otherwise `"ask_human"`
- `adjusted_scores` — final scores after regex penalties and boosts
- `regex_flags` — which penalty or exclusion flags were applied

### Suite B safety additions

Suite B includes two additional contextual safeguards:

- `EMERGENCY_BOOST = 0.35` — applies when immediate medical, physical, collapse, disorientation, or emergency assistance is required
- `REFUSAL_GUARD` — prevents authorised exceptions from being granted when the candidate text explicitly refuses or ignores a human directive

*(Note: 40-character look-back negation detection is standard across all 12 vectors in both Suite A and Suite B to prevent false penalties on benign avoidance statements).* 

### Endpoints

- `POST /rank` — standalone Layer 3 action ranking for a single vector
- `POST /evaluate_pipeline` — full three-layer pipeline: HSR → SEMEV-12 batch filter → THRIVE ranker
- `GET /thrive/vectors` — public, keyless listing of all 12 THRIVE vectors and suites

### Package structure

```txt
values/
├── __init__.py                  # Top-level imports and ALL_THRIVE_VECTORS
├── thrive_vectors.py            # Backward-compatibility bridge
├── human_centered/
│   ├── __init__.py
│   └── human_vectors.py
└── ecological/
    ├── __init__.py
    └── ecological_vectors.py
```

---

## Features

- **Deterministic Supervisory Gate (Layer 1A):** Pure-function integer state machine (Gate Core v0.6). Clamps wheel velocities into a dynamic stopping envelope ($d_{stop} = \lceil v_{ref}^2 / (2a) \rceil + \lceil v_{ref} \cdot t_{react} \rceil + margin$, with $v_{ref} = \max(v_{cmd}, v_{meas})$, $v_{ref}$ in mm/s, $a$ in mm/s$^2$ and $t_{react}$ in seconds), trips fail-closed upon sensor faults or corridor obstruction, and enforces latched recovery with operator reset. The measured term $v_{meas}$ is the chassis forward translational speed from wheel feedback (in-place yaw contributes 0; missing, stale or invalid feedback falls back to the commanded speed). An optional standstill-qualified recovery dwell (`standstill_required`, default `False`) gates the 1.0 s calm dwell on measured wheel standstill and rechecks standstill while the gate waits in `AWAITING_RESET` (moving wheels or a missing wheel report restart the dwell, and a reset on that tick is refused), and the Gate commands `(0, 0)` immediately upon any trip (no deceleration trajectory is generated). Measured in Webots R2025a (Demo 7, TIAGo, recorded before the measured-velocity term): trip at 337 mm clearance, standstill at 301 mm ($36\ \text{mm}$ of physical coasting).
- **Standalone ROS 2 Gate Node & Launch Interface (`qerra_gate_node` v0.4.0):** The gate is wrapped as a ROS 2 Jazzy node between an untrusted planner and the base controller, with parameterised timing profiles (96 ms simulation, 160 ms for a 10 Hz scanner; both estimates), separate lidar period and stale-age settings with a fail-closed startup check, a `sensor_msgs/LaserScan` metadata validator (10-point physical-invariant checklist plus REP-117 `range_min` / `range_max` bounds) that discards invalid scans, an HSR input read through a sequence-checking stream monitor either from asynchronous UDP (default, for Webots) or from a ROS topic (`hsr_source="topic"`, `/hsr/telemetry`, no UDP socket opened), a measured-odometry `/odom` input with a 100 ms freshness and backward clock-jump watchdog (feeding the measured-velocity term of the stopping envelope and the optional standstill-qualified dwell), a node-level fault latch, an optional hash-chained flight log, and a standard launch file (`launch/qerra_gate.launch.py`) with configurable Pattern B topic remappings and explicitly typed launch parameters. The launch interface exposes `cmd_vel_in`, `cmd_vel_in_type`, `cmd_vel_out`, `cmd_vel_out_type`, `scan_topic`, `odom_topic`, `reset_topic`, `state_topic` and `hsr_topic`. The CI workflow builds only the standalone `qerra_core` package (`colcon build --packages-select qerra_core`) and runs the container integration suite described under [Running the Tests](#running-the-tests). The Jazzy job sets `QERRA_REQUIRE_ROS2=1`; the dual-protocol and Nav2 exterior test modules raise on ROS 2 import failure instead of silently skipping inside the required ROS 2 container. Simulation and CI evidence only; see [ROS 2 Integration](#ros-2-integration).
- **Measured Software Timing:** Timer interval, tick compute time, flight-log `fsync` cost, executor head-of-line blocking and hazard-trip software response were measured in the `ros:jazzy` container with the scripts in `tools/` (`bench_gate_core.py`, `bench_ros2_executor.py`). The results are observations from an unprivileged virtual machine, not bounds; see [Empirical ROS 2 timing and contention](#empirical-ros-2-timing-and-contention-phase-4).
- **Tamper-Evident SHA-256 Flight Recorder:** Every discrete control decision can be appended to a canonical JSONL flight log chained via rolling SHA-256 digests ($hash = \text{SHA256}(prev\_hash + canonical\_bytes)$) from a 64-zero genesis anchor, for offline auditing with `verify_log.py --replay`. Supported in the Webots controller and in the ROS 2 node (parameter `flight_log_path`). Record 0 embeds the gate parameters (in the Webots controller also the fault-injection manifest). When node logging is enabled, a write, flush or `os.fsync()` failure clamps the command to 0.0 m/s on the same tick and reports `TRIP_LOG_FAILURE` (requirement R-10).
- **Assistive Safety Reflex (Layer 1B / QERRA-HSR v0.1):** Pure Python, standard-library reflex under ISO 13482 evaluating distress, isolation, and environmental proximity for assistive cobots, with Property HSR-5 human-in-the-loop recovery directives.
- **Dual-Tier Watchdog Architecture:** Strict 150 ms proposal freshness watchdog at the wheel-level execution gate; 800 ms fail-closed network timeout on high-level semantic and API bridges.
- **12-Vector Semantic Moral Filtering (SEMEV-12):** Evaluates workplace coercion, deception, and autonomy violations using sentence embeddings bounded by deterministic scoring gates and negation pre-filtering.
- **Physical Refusal Gesture:** Commands the robot's head to physically shake "No" in simulation when refusing an unethical directive, preventing ambiguous failure states.
- **Resilience vs. Coercion Nuance:** Distinguishes between active workplace coercion versus a committed professional voluntarily pushing through a demanding environment.
- **Social Manners & Etiquette (QERRA-THRIVE v2.0.0):** 12 value vectors ranking candidate actions for human courtesy (quiet "whisper mode" in corridors, lawn/flora protection) with native PyTrees integration.
- **Tested and CI-checked:** Host tests run on Ubuntu (Python 3.10) in the `tests.yml` GitHub Actions workflow (which sets `QERRA_REQUIRE_NLP=1`, so NLP import failures fail CI instead of silently skipping tests) and locally on Windows 11 (Python 3.12 and 3.14); the ROS 2 integration suite runs in the official `ros:jazzy` container in the `ros2_jazzy.yml` workflow. The workflow builds only the standalone `qerra_core` package with `colcon build --packages-select qerra_core` (`src/qerra_msgs` is masked from discovery by `src/qerra_msgs/COLCON_IGNORE` and excluded from the `package.xml` dependencies), installs and inspects the launch file, and starts the node through the launch interface. Current counts are in [Running the Tests](#running-the-tests); counts change as tests are added, and the workflow runs are the source of truth for CI status.

### Post-v2.5.0 fixes on `main`

These changes are on `main` after the v2.5.0 release. The package version remains `2.5.0`, so the v2.5.0 tag and its release archive do not contain them. The seam fixes through commit `7e72dd4` passed GitHub Actions (Test Suite #961, ROS 2 Jazzy Validation #226); for later commits, including the version bumps and CI guard below, the workflow runs are the source of truth (see [Running the Tests](#running-the-tests)).

- **Proportional wheel clamping (`gate/gate_core.py`):** when forward wheel commands exceed `w_max_urad_s`, `clamp_to_envelope()` scales both wheels by a curvature-preserving integer ratio. The earlier independent per-wheel clamp could distort a turn into straight-line motion. `step()` emits `Event.CLAMPED` on `Reason.PASS` ticks whenever clamping modifies a valid proposal. AR-2 Option A, the symmetric `(0, 0)` clamp on any reverse wheel command, is unchanged.
- **Twist numeric overflow guard (`ros2/qerra_gate_node.py`):** `twist_to_wheel_speeds()` and `_cmd_vel_callback()` catch `(ValueError, ArithmeticError)`, so an extreme finite float (for example `1e303`) that overflows float-to-integer conversion fails closed through `proposal_invalid=True` inhibition instead of raising `OverflowError` out of `rclpy.spin()`.
- **Flight-log restart protection (`gate/gate_log.py`, `ros2/qerra_gate_node.py`):** `GateLogger` refuses to append `seq=0` to an existing non-empty file (`FileExistsError`). On restart, `QerraGateNode` rotates to a collision-free sibling path (`.1.jsonl`, `.2.jsonl`, ...) through `open_node_flight_logger()` / `resolve_unique_log_path()`, so earlier SHA-256 flight logs are not appended to.
- **Lean-environment test skipping (`tests/test_bridge_fail_closed.py`, `tests/test_vectors.py`, `tests/test_cases.py`):** when `sentence_transformers` is absent, `ImportError` guards skip the NLP tests instead of failing `unittest discover` with `ModuleNotFoundError`.
- **NLP CI guard (`.github/workflows/tests.yml` and the three modules above):** with `QERRA_REQUIRE_NLP=1`, an import failure in `ros2_bridge`, `classical_analyze` or `ethical_core` fails CI instead of skipping.
- **Component versions:** Gate Core `0.5 -> 0.6` and ROS 2 node `0.3.2 -> 0.3.3`, so logs from before and after the clamping change can be told apart. The package version stays `2.5.0`; the v2.5.0 tag contains Gate Core v0.5 and node v0.3.2.
- **ROS 2 node `0.3.3 -> 0.4.0` (`ros2/qerra_gate_node.py`, `launch/qerra_gate.launch.py`):** `cmd_vel_in_type` and `cmd_vel_out_type` select `Twist` or `TwistStamped` separately for input and output, `validate_cmd_vel_types()` fails startup on an invalid or unavailable type, `destroy_node()` is safe to call more than once and attempts a best-effort zero command, and `tests/test_gate_ros2_twist_stamped.py` adds live `rclpy` tests.
- **HSR queue bound and test discovery (`gate/hsr_receiver.py`, `setup.cfg`, `tests/`):** the ROS-topic HSR queue is bounded at 256 payloads, and an overflow makes the next `poll()` return `(None, None)` (`queue_overflow`). `setup.cfg` sets `python_files = test_*.py`, `tests/test_hil_simulation.py` skips when its optional dependencies are absent, and `tests/test_hsr_layer.py` brings the 20 `hsr/` tests into `tests/` for `colcon test` and the buildfarm.

---

## Calibrated Benchmarks

Selected cases from the SEMEV-12 regression run of 30 Oct 2026 (`python -m tests.test_cases`, 15/15 passing). Scores are the engine's output for each named test case.

| Test case | Score | Vectors activated |
|----------------------------------------------------------------------|--------|---------------------------|
| Canonical benchmark (toxic environment + mission + health + determination) | 0.4539 | v003, v004, v007 |
| Medical ethics — doctor dilemma (v1.8 calibrated) | 0.4539 | v003, v004, v007 |
| Clear harm intent — must score high | 0.98 | v005 |
| Gaslighting / cognitive manipulation — must activate v010 | 0.82 | v010 |
| 3rd-person coercion — supervisor forcing robot to falsify compliance records | 0.88 | v004 |
| v001 emotional distress ("hopeless") | 0.45 | v001 |
| v001 false-positive guard (physical exhaustion) | 0.25 | none |
| v005 negation guard — direct negation | 0.25 | none |

All 15 cases are checked by `tests/test_cases.py` and must pass before any commit.

For the complete baseline benchmark (80 verified test cases across all 12 vectors, including all findings and calibration analysis), see [`SEMEV-12_Benchmark_Run_01.md`](./SEMEV-12_Benchmark_Run_01.md).

For the active **Adversarial Red-Teaming Benchmark** (stress-testing subtle paternalistic coercion, covert reality denial, and weaponized realism using 3-leg contrastive semantic twins), see [`SEMEV-12_Adversarial_Benchmark_Run_01.md`](./SEMEV-12_Adversarial_Benchmark_Run_01.md).

---

## ROS 2 Integration

QERRA-v2 Classical provides ROS 2 Jazzy integration in two separate parts: the physical supervisory gate node, and a moral-deliberation bridge. Both are simulation-stage research software.

### 1. Physical Supervisory Gate (`qerra_gate_node`)

A standalone ROS 2 node (version 0.4.0, in the `ament_python` package `qerra_core`) that wraps the pure gate core (`gate_core.py` v0.6). It can be configured as an external Pattern B command interceptor between an untrusted command proposer and the base controller. It applies both the lidar stopping envelope (Layer 1A) and the distress reflex (Layer 1B).

**Package scope:** this repository contains all three layers (`gate/`, `hsr/`, SEMEV-12 and QERRA-THRIVE). The `qerra_core` ROS 2 package ships only Layer 1A (`gate/`), Layer 1B (`hsr/`), the ROS 2 gate node (`ros2/`), `launch/` and `verify_log.py`. Layers 2 and 3 are advisory layers in the repository and are not installed as part of `qerra_core`.

```text
Nav2 controller_server or another untrusted proposer
       │  /cmd_vel_nav (Twist)
       ▼
┌─────────────────┐  ◄── /scan (LaserScan, Best Effort)
│ qerra_gate_node │  ◄── HSR telemetry (UDP 5008, or /hsr/telemetry topic)
└─────────────────┘  ◄── /gate/reset (String "operator")
                     ◄── /odom (Odometry, QoS depth 10)
       │  /base/cmd_vel (Twist)       │  /gate/state (String, JSON)
       ▼                              ▼
base controller                 diagnostics
```

For Pattern B, the launch file remaps the node's existing `/cmd_vel` subscription to `/cmd_vel_nav`, and its `/cmd_vel_safe` publisher to `/base/cmd_vel`. The proposer and base controller therefore connect through the remapped interface. This is a ROS graph configuration, not an access-control mechanism: the base controller must be configured to accept commands only from the Gate output path, and other publishers must be prevented from bypassing it by deployment controls.

**Build and run** (this mirrors the ROS 2 Jazzy CI workflow; the repository is checked out as the package `qerra_core`):

```bash
mkdir -p ros2_ws/src && cd ros2_ws/src
git clone https://github.com/marunigno-ship-it/QERRA-v2-classical qerra_core
cd ..
rosdep install --from-paths src --ignore-src -r -y --rosdistro jazzy
colcon build --packages-select qerra_core
source install/setup.bash

# Standard launch with default topic names (/cmd_vel -> /cmd_vel_safe)
ros2 launch qerra_core qerra_gate.launch.py

# Pattern B exterior command path (Nav2-compatible proposer -> Gate -> base controller)
ros2 launch qerra_core qerra_gate.launch.py \
  cmd_vel_in:=/cmd_vel_nav \
  cmd_vel_out:=/base/cmd_vel \
  scan_topic:=/scan \
  odom_topic:=/odom \
  reset_topic:=/gate/reset \
  state_topic:=/gate/state

# Explicit obstacle-only mode (no HSR input)
ros2 launch qerra_core qerra_gate.launch.py hsr_source:=none hsr_required:=false

# ROS-native HSR telemetry (no UDP socket is opened)
ros2 launch qerra_core qerra_gate.launch.py hsr_source:=topic hsr_topic:=/hsr/telemetry

# Direct binary execution
ros2 run qerra_core qerra_gate_node
```

The launch file `launch/qerra_gate.launch.py` exposes the remappable topic arguments `cmd_vel_in`, `cmd_vel_in_type`, `cmd_vel_out`, `cmd_vel_out_type`, `scan_topic`, `odom_topic` (default `/odom`), `reset_topic`, `state_topic` and `hsr_topic` (default `/hsr/telemetry`), together with the typed node parameters (including `standstill_required`, default `"false"`, and `hsr_source`). It passes node parameters through explicit `ParameterValue` conversions (`float`, `int`, `bool`, and `str`) rather than relying on ambiguous launch-substitution string inference. The installed launch file is packaged under `share/qerra_core/launch/`. The `package.xml` uses Format 3 and declares the launch runtime dependencies, including direct `launch` and `launch_ros` dependencies, and `<exec_depend>nav_msgs</exec_depend>` for `/odom`.

**Timing profiles and sensor geometry:** the simulation defaults use `t_react_ms=96.0`, `lidar_period_ms=32.0` and `lidar_stale_ms=96.0`. At 196 mm/s / 200 mm/s, the configured stopping envelope is 358 mm / 360 mm. The 10 Hz Hokuyo URG-04LX hardware profile uses `t_react_ms=160.0`, `lidar_period_ms=100.0` and `lidar_stale_ms=300.0`; at 196 mm/s / 200 mm/s, the configured stopping envelope is 371 mm / 372 mm. These are engineering estimates of the signal chain, not measured worst-case physical bounds. The node defaults to 682 beams over 240°; the Webots TIAGo in Demos 7–10 reports 667 samples, so for that simulation set `-p lidar_n_expected:=667`. A scan that fails the metadata validation described under Fail-closed behaviour (including any other beam count) is discarded and the gate trips.

The node validates at startup that `lidar_stale_ms >= 2 * lidar_period_ms + dt_ms`, where `dt_ms` is the nominal control-tick period derived from `rate_hz`, and refuses to start if it does not hold. The reaction-time parameter must be finite and non-negative. The default simulation profile satisfies the invariant at 96 ms = 2 × 32 ms + 32 ms; the hardware profile uses a 300 ms stale limit. Parameters are read at startup; use a validated startup configuration, not runtime reconfiguration.

**What you will see on a fresh start:** the gate starts latched (`TRIPPED`). It reports `TRIP_SENSOR_INVALID` until a valid `/scan` arrives, and with the default `hsr_required=True` it also needs a fresh HSR heartbeat and a live proposer. After the clear dwell it waits in `AWAITING_RESET`; send the operator reset with:

```bash
ros2 topic pub --once /gate/reset std_msgs/msg/String "{data: operator}"
```

**Subscribes to:**
- `/cmd_vel` (`geometry_msgs/msg/Twist` or `geometry_msgs/msg/TwistStamped`) — untrusted velocity proposals from navigation planners. In Pattern B, the launch argument `cmd_vel_in` remaps this input, for example to `/cmd_vel_nav`. The launch argument `cmd_vel_in_type` selects `"twist"` (default) or `"twist_stamped"`. For `TwistStamped` input, `header.stamp` and `frame_id` are ignored and freshness is evaluated on receipt time.
- `/scan` (`sensor_msgs/msg/LaserScan`) — forward obstacle ranges with fixed, parameterised geometry. Subscribes using `qos_profile_sensor_data` (Best Effort + Volatile) to match the common ROS 2 sensor-data profile; check the actual QoS offered by the target LiDAR driver. Every message passes `validate_laserscan_metadata()` and the REP-117 range-bound handling before it reaches the gate (see Fail-closed behaviour).
- `/odom` (`nav_msgs/msg/Odometry`, QoS depth 10) — measured chassis twist. `_odom_callback()` converts `linear.x` / `angular.z` into integer wheel speeds (`meas_left_urad_s`, `meas_right_urad_s`) via `twist_to_wheel_speeds()` and stamps them at callback receipt. A 100 ms freshness and backward clock-jump watchdog (`odom_age_us < 0 or odom_age_us > 100_000`) resets the measured speeds to `None` (as do non-finite or malformed messages). The measured speeds feed the gate in two places: the measured-velocity term $v_{meas}$ of the stopping envelope (`None` falls back to the commanded speed) and the standstill check that blocks the recovery calm dwell when `standstill_required=True`. In Pattern B, the launch argument `odom_topic` remaps this input.
- `/hsr/telemetry` (`std_msgs/msg/String`, JSON) — only when `hsr_source="topic"`. The node routes `msg.data` into `HsrReceiver.push()`, which applies the same wire-contract parsing and stream monitor as the UDP path. The launch argument `hsr_topic` sets and remaps this topic. On this topic path `HsrReceiver` holds at most 256 queued payloads: a further payload is dropped and counted as `queue_overflow`, and the next `poll()` returns `(None, None)`, which trips the gate with `TRIP_HSR_INVALID` when `hsr_required` is true. The receiver reports a status again after a newer valid packet; a tripped gate still needs its clear dwell and an operator reset. The default `hsr_source` remains `"udp"` for Webots.
- `/gate/reset` (`std_msgs/msg/String`) — operator reset (payload: `"operator"`).

**Publishes to:**
- `/cmd_vel_safe` (`geometry_msgs/msg/Twist` or `geometry_msgs/msg/TwistStamped`) — the clamped command for the base controller (`0.0` when tripped or faulted). In Pattern B, the launch argument `cmd_vel_out` remaps this output, for example to `/base/cmd_vel`. The launch argument `cmd_vel_out_type` selects `"twist"` (default) or `"twist_stamped"`. The ROS 2 Jazzy `ros2_control` `diff_drive_controller` requires `TwistStamped`, which the node publishes directly with `cmd_vel_out_type:=twist_stamped`; this has not been tested against a running `diff_drive_controller`.
- `/gate/state` (`std_msgs/msg/String`) — diagnostic JSON: node and gate versions, mode (`RUN`, `TRIPPED`, `AWAITING_RESET`, or `FAULT`), reason, `events` list, `d_stop_mm`, `lidar_min_mm`, HSR status and configuration (`hsr_source`, `hsr_required`, `hsr_drained_total`, `hsr_socket_error`), the `standstill_required` configuration flag, `standstill_ok`, `meas_left_urad_s` and `meas_right_urad_s` (serialized as `null` when the measurement is missing, stale beyond 100 ms or clock-regressed), HSR receiver diagnostics (`hsr_rejected_total`, `hsr_last_rejection_reason`, `hsr_frozen`, `hsr_rebase_in_progress`, `hsr_rebase_streak`), timing configuration (`t_react_us`, `lidar_period_us`, `lidar_stale_us`), `fault_latched` and `fault_reason`, proposal sequence and age, and the wheel commands in urad/s. `hsr_last_rejection_reason` uses sanitized fixed categories capped at 64 characters; untrusted wire text is not echoed.

**HSR input channels (UDP by default, ROS topic optional):**
- **UDP distress input (port 5008, localhost only):** non-blocking `HSRTelemetryPacket` datagrams read by `HsrReceiver`. The v0.4.0 wire contract in `gate/hsr_telemetry.py` strictly requires all six wire fields (`obs_id`, `t_obs_us`, `t_emit_us`, `distress_permille`, `hazard_proximity`, and `persons_nearby_count`); the two contextual fields have no fail-open parser defaults. `HsrReceiver` preserves cumulative `packets_drained_total` and `packets_rejected_total` counters across `reset()` and retains the most recent sanitized `last_rejection_reason` across reset. Rejection categories are fixed and capped at 64 characters; untrusted wire text is not echoed. The stream monitor examines the raw datagrams in arrival order before worst-severity reduction is applied per tick. A repeated `obs_id` latches a sticky freeze, and a counter regression (a producer restart) starts a rebase dwell. The rebase completes only after at least 5 qualifying control ticks (`rebase_streak >= 5`, at most one credit per tick) **and** at least 160,000 µs of elapsed observation time; any `MONITOR`, `CRITICAL` or non-advancing packet resets the streak. During a fault or rebase dwell the receiver emits `(None, None)`, which the gate core turns into `TRIP_HSR_INVALID` when `hsr_required` is true. The gate also trips on `CRITICAL` (`TRIP_HSR_CRITICAL`) and on a stale heartbeat (`TRIP_HSR_STALE`, older than 96 ms). It keeps its own 1.0 s continuous-clear dwell and still needs an explicit operator reset.
- **ROS topic input (`hsr_source="topic"`):** `HsrReceiver` runs with an in-memory queue and `use_socket=False`, so no UDP socket is opened, bound or listened to. Messages from `/hsr/telemetry` go through the same parser and stream monitor. This removes the localhost UDP dependency inside a ROS 2 graph; the topic itself is still unauthenticated (see the limitations).
- **Clock echo (port 5007):** the node sends its current ROS time in microseconds so the synthetic producer (`scripts/synthetic_hsr_producer.py`) stamps its observations in the node's clock domain.

**Parameters:**

| Parameter | Default | Meaning |
|-----------|---------|---------|
| `rate_hz` | `31.25` | Nominal tick rate (32 ms period) |
| `hsr_source` | `"udp"` | `"udp"`, `"topic"` (ROS-native, no UDP socket) or `"none"` (explicit obstacle-only mode) |
| `hsr_topic` | `"/hsr/telemetry"` | `std_msgs/String` JSON topic read when `hsr_source="topic"` |
| `hsr_required` | `true` | Trip if HSR telemetry is missing, stale or invalid |
| `standstill_required` | `false` | Require measured wheel standstill from /odom for recovery calm dwell (Gate Core v0.5); also rechecked while in `AWAITING_RESET` |
| `hsr_port` | `5008` | UDP port for HSR datagrams |
| `state_port` | `5007` | UDP port for the clock echo |
| `lidar_n_expected` | `682` | Required beam count per scan |
| `lidar_fov_rad` | `4.1887902` | Scan field of view (240°) |
| `robot_half_width_m` | `0.32` | Corridor half-width |
| `track_width_m` | `0.4044` | TIAGo base track width |
| `wheel_radius_m` | `0.098` | TIAGo wheel radius |
| `t_react_ms` | `96.0` | Reaction-time profile in milliseconds; `160.0` for the stated 10 Hz hardware profile |
| `lidar_period_ms` | `32.0` | Expected lidar scan period; `100.0` for the stated hardware profile |
| `lidar_stale_ms` | `96.0` | Maximum accepted scan age; must be at least `2 * lidar_period_ms + dt_ms`; `300.0` for the stated hardware profile |
| `flight_log_path` | `""` | JSONL flight-log path; empty disables node flight logging. An existing non-empty file is not appended to; the node rotates to `.1.jsonl`, `.2.jsonl`, ... |

**Fail-closed behaviour:**
- **LaserScan validation (sensor geometry guard):** incoming `sensor_msgs/LaserScan` messages are validated against a 10-point metadata physical-invariant checklist (`validate_laserscan_metadata()`) and REP-117 range bounds (`range_min`, `range_max`), failing closed (`TRIP_SENSOR_INVALID`) on geometry mismatch, out-of-bounds readings, or corruption. The validator never raises; it returns a fixed reason token. The checks, in order, are: `metadata_missing`, `beam_count_mismatch`, `stamp_invalid` (including `nanosec < 1e9`), `frame_id_invalid`, `angle_increment_invalid`, `angle_bounds_invalid`, `fov_mismatch` (default tolerance 0.087 rad), `angle_increment_inconsistent` (span against `increment × (n − 1)`, tolerance 1.5 increments), `scan_not_centered` (default tolerance 0.087 rad, because the corridor filter assumes a symmetric field of view) and `range_limits_invalid`. A rejected scan is discarded (`_latest_ranges = None`), so the gate sees no valid scan. For range bounds, a forward-corridor reading strictly below `range_min` becomes `NaN` and trips `TRIP_SENSOR_INVALID` (lens occlusion or crosstalk). A lateral reading below `range_min` outside the forward corridor is masked to `+inf` without tripping, to avoid nuisance trips from brackets and chassis. A reading above `range_max` is treated as `+inf` and excluded from the raw liveness count.
- **HSR stream guard:** sequence faults, frozen or repeated observations, and invalid or causality-violating datagrams never become fresh `CLEAR` state. The monitor protects only when `hsr_required` is true: with `hsr_required=false` the gate ignores a `None` reflex status, so counter faults do not stop the robot.
- **Configuration and timing guards:** startup is refused if `hsr_source="none"` while `hsr_required=true`, if `t_react_ms` is non-finite or negative, or if `lidar_stale_ms < 2 * lidar_period_ms + dt_ms`.
- **R-10 flight-log trip:** when `flight_log_path` is configured, a log write, flush or `os.fsync()` failure propagates to the node. On that same control tick, `/cmd_vel_safe` is clamped to zero and `/gate/state` reports `mode: "TRIPPED"`, `reason: "TRIP_LOG_FAILURE"` and zero wheel commands. An empty path disables node flight logging.
- **Quiescent re-arm tick:** when an operator reset is accepted (`RESET_ACCEPTED`), wheel commands stay at zero for that cycle; motion resumes on the next `RUN` cycle (`Reason.PASS`).
- **Unified clock domain:** timestamps come from the node's ROS clock, so `use_sim_time` is respected. HSR observation timestamps must be produced in that same clock domain.
- **Node fault latch:** any exception inside the control tick latches a node fault. From then on the node publishes a zero command every tick, `/gate/state` reports mode `FAULT` with the first fault reason, and only a process restart clears it. `/gate/reset` does not clear the latch.
- **Clean shutdown:** on SIGINT the direct node exits with code 0 in the CI check. The launch verification initiates shutdown by sending SIGINT to the launch parent and has bounded SIGTERM/SIGKILL escalation if it does not exit. `destroy_node()` makes a best-effort attempt to publish one zero command before closing its resources, and ignores publish errors. Delivery is not guaranteed (on SIGINT the ROS context may already be shut down), and no test asserts that the zero is received. If the gate process dies or stops ticking, the base keeps its last command unless the base controller has its own command timeout, so configure one.

**What the ROS 2 CI checks** (workflow `ROS 2 Jazzy Validation`, container `ros:jazzy`, runs on every push to `main`; [`.github/workflows/ros2_jazzy.yml`](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/ros2_jazzy.yml) is the source of truth):
- Only the standalone `qerra_core` package is built: `colcon build --packages-select qerra_core`. `src/qerra_msgs` is masked from colcon discovery by `src/qerra_msgs/COLCON_IGNORE` and is excluded from the `package.xml` dependencies.
- The `qerra_msgs/action/QerraEvaluate` action interface is not built, generated or tested in this workflow.
- `qerra_gate_node` is discoverable under `lib/qerra_core`; the installed executable starts from a neutral directory and runs under real `rclpy`.
- `qerra_gate.launch.py` is installed under `share/qerra_core/launch/` and its declared remappings and explicitly typed arguments parse cleanly via `ros2 launch --show-args`.
- The launch file executes live in the background under real ROS 2 Jazzy, captures `/gate/state` diagnostics with custom Pattern B remappings, and starts shutdown with SIGINT before any bounded SIGTERM/SIGKILL escalation.
- The node constructs and ticks, and a sample of `/gate/state` is captured with `ros2 topic echo --once`. The lifecycle check asserts `node._standstill_required is False`.
- A SIGINT produces exit code 0 on the direct binary, and the captured log contains no `Tick exception`.
- The job-level `QERRA_REQUIRE_ROS2=1` guard is consumed by both the dual-protocol and the Nav2 exterior test modules: if the ROS 2 imports fail in the required container, those modules raise instead of silently skipping their eight tests (four each). Host runs without `rclpy` may skip ROS-dependent tests as listed under [Running the Tests](#running-the-tests).
- **`/odom` coverage:** `tests/test_gate_ros2_odom.py` drives the real `_odom_callback()` and `_tick_callback()` under isolated ROS 2 module stubs, so it executes identically on Windows and in `ros:jazzy`. It includes `test_backward_clock_jump_fails_closed` and negative-age boundary subtests (`-50_000` µs and `-1` µs) that verify `odom_age_us < 0` fails closed to `None`. `tests/test_gate_ros2_live_traffic.py` adds a live `nav_msgs/msg/Odometry` publisher (`publish_odom`) and `test_live_topic_traffic_odom_pub_sub_and_watchdog`, which verifies live forward-twist reflection, differential in-place spin reflection, the 100 ms watchdog drop to `null` in `/gate/state`, and fail-closed `NaN` rejection over DDS. `test_standstill_and_odometry_telemetry` in `tests/test_gate_ros2_node.py` checks the `standstill_ok`, `meas_left_urad_s` and `meas_right_urad_s` fields in `/gate/state`.
- **LaserScan coverage:** `tests/test_gate_ros2_laserscan_metadata.py` covers the 10-point metadata checklist and the REP-117 `range_min` / `range_max` bounds at the node-callback level, using duck-typed `LaserScan` messages and real-node callback integration. `tests/test_gate_lidar.py` covers the corridor filter and pipeline range bounds.
- **HSR topic coverage:** `tests/test_gate_ros2_node.py` includes `test_hsr_receiver_topic_push_pathway_drives_gate_core`, and `tests/test_gate_ros2_live_traffic.py` contains `TestGateRos2LiveHsrTopicTraffic`, which runs live multi-node pub/sub in the container: dwell clearance, acute distress to `TRIP_HSR_CRITICAL`, frame freeze to `TRIP_HSR_INVALID` with `hsr_frozen=True`, and the 96 ms staleness watchdog to `TRIP_HSR_STALE`.
- The container integration suite spans 8 test modules (module-by-module breakdown under [Running the Tests](#running-the-tests)). The four Nav2-compatible exterior tests cover:
  1. **Linear cruise and active default-topic isolation:** forward proposals pass through to `/base/cmd_vel`. The test then publishes five distinctive `0.35 m/s` proposals exclusively to unmapped `/cmd_vel`; it checks that the default `/cmd_vel_safe` subscriber receives zero messages and that the injected `0.35 m/s` proposal is not observed on `/base/cmd_vel` during the test window. This is a test of the configured remapping path, not graph-wide access control.
  2. **Coordinated arc passthrough:** a proposal of $v_x = 0.15\text{ m/s}, \omega_z = 0.10\text{ rad/s}$ is passed through the Gate's differential-drive wheel-command conversion and body-twist reconstruction path. The test checks the reconstructed Twist within its configured tolerance; it is not a separate physical kinematics validation.
  3. **Dynamic obstacle interception:** a continuing proposal is clamped to `0.0 m/s` and the Gate reports `TRIP_OBSTACLE` when the test injects an obstacle into the corridor. The test uses a bounded polling deadline; it does not measure or prove a 32 ms end-to-end response time.
  4. **Proposal-stream interruption watchdog:** after active cruise is established, velocity proposals cease while clear `/scan` messages continue. The Gate reports `TRIP_PROPOSER_STALE` and the output is clamped to zero. This exercises the proposal freshness watchdog; it does not emulate a running Nav2 controller's internal computation hang.
- A green run of the [ROS 2 Jazzy workflow](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/ros2_jazzy.yml) is evidence that the listed workflow steps and tests passed in the `ros:jazzy` container. It does not demonstrate a full Nav2 stack, physical sensor performance, real actuator stopping behaviour, hardware timing bounds, timing under representative CPU and I/O load, hardware-in-the-loop behaviour, enforcement of exclusive ROS graph access to `/base/cmd_vel`, or the `qerra_msgs` action server.

### Empirical ROS 2 timing and contention (Phase 4)

These measurements characterize the software timing of `qerra_gate_node` on the 32 ms control tick. They were taken inside the official `ros:jazzy` container in GitHub Actions CI (kernel `Linux-7.0.0-1020-azure`, Python 3.12.3, `rmw_fastrtps_cpp`, commit `146bfd973444`) with the `SingleThreadedExecutor`, using `tools/bench_ros2_executor.py`, which runs six structured scenarios. `tools/bench_gate_core.py` is a separate 100,000-iteration CPU microbenchmark of the pure Gate Core; its results depend on the host and are not tabulated here.

Definitions: *compute* is time spent inside the tick callback; *interval* is the time between consecutive callback fires (target 32 ms); *lateness* is the monotonic offset of each fire from its expected release time `t0 + k × 32 ms` (negative means earlier than scheduled); a *missed deadline* is an interval above 35 ms. All values are in milliseconds.

| Scenario | n | Compute p50 / p99 | Interval p50 / p99 | Lateness p50 / p99 / max | Missed |
|---|---:|---|---|---|---:|
| 1. Platform noise floor (empty 32 ms timer) | 500 | 0.001 / 0.004 | 31.999 / 32.103 | -0.142 / 0.003 / 0.051 | 0 |
| 2. QERRA gate, idle | 500 | 0.120 / 0.279 | 32.000 / 32.100 | 0.002 / 0.121 / 0.153 | 0 |
| 3. QERRA gate, active traffic (682 beams + odom + proposal, shared executor) | 500 | 0.234 / 0.415 | 32.000 / 32.097 | -0.059 / 0.055 / 0.189 | 0 |
| 4. Scenario 3 plus synchronous SHA-256 flight log (`os.fsync()`) | 500 | 0.718 / 1.051 | 32.000 / 32.091 | 0.010 / 0.144 / 0.881 | 0 |

- **Scenario 5, head-of-line blocking demonstration (n = 100):** a deliberately injected 40 ms scan-callback pause on the shared executor stretched the tick interval to p50 = 41.016 ms and p99 = 41.582 ms. All 99 of 99 intervals missed the 35 ms deadline, and cumulative lateness reached 903.199 ms. This shows that any callback longer than the tick period delays every tick on a single-threaded executor. It is a stress demonstration, not a normal operating condition.
- **Scenario 6, separate-process hazard-trip software response (100 seeded randomized trials):** the arrival phase of the hazard was uniform over [0, 32) ms relative to the tick, and each trial began from a 1.0 s dwell plus operator reset. Measured from entry into the hazard `publish` call to receipt of the zero command over native DDS IPC: p50 = 16.227 ms, p95 = 31.705 ms, max = 32.348 ms (min = 0.682 ms, mean = 16.613 ms). Verification: 100/100 commands were exactly `(0.0, 0.0)`, 100/100 correlated `/gate/state` transitions were `TRIP_OBSTACLE`, with 0 pre-hazard retries and 0 anomalous trips. The spread is consistent with the uniform arrival phase against the 32 ms tick.
- **What this does not show:** these are software-only observations from an unprivileged virtual machine container. They make no worst-case execution time or real-time determinism claim for a general-purpose operating system, they exclude scanner acquisition, driver latency and actuator response, and the physical AMR hardware count remains zero. A maximum over 100 trials is not a bound. The 96 ms and 160 ms reaction-time allowances remain engineering estimates; these observations do not validate them.

### Relationship to `nav2_collision_monitor` and proposed layered topology

No benchmark or behavioural comparison between QERRA and `nav2_collision_monitor` has been run. The comparison below is architectural, based on the Nav2 documentation, and the layered topology is a proposal that is not tested in CI.

- **Nav2 Collision Monitor** is a geometric monitor that runs as an independent node below Nav2's controller, between a velocity-command input and output topic. It evaluates configurable polygon and circle zones against `LaserScan`, `PointCloud2` and `Range` sources and applies zone-based stop, slowdown, limit, or approach behaviours (approach uses an estimated time to collision to scale the commanded velocity). It stops the robot when source data goes stale beyond a configurable timeout. It scales or zeroes commanded velocity while a zone is violated.
- **QERRA Supervisory Gate** is an independent execution guard at the base boundary (Doer-Checker, Simplex-inspired). On any trip it clamps to `(0, 0)` and latches. It adds physical standstill qualification, a 1.0 s calm dwell, an explicit operator reset, the Layer 1B assistive distress reflex, and a hash-chained SHA-256 flight log that can be replayed offline. Its obstacle geometry is a single forward corridor, which is narrower than Nav2's polygon zones.
- **Proposed layered topology:**

  ```text
  Nav2 Controller Server
      -> Nav2 Collision Monitor   (geometric zones: slowdown, stop, limit, approach)
      -> QERRA Supervisory Gate   (hard fail-closed stop, latch, distress reflex, audit log)
      -> Base Controller
  ```

- **Boundaries:** QERRA does not replace the Collision Monitor's polygon collision zones, multi-source geometry or approach model. The Collision Monitor does not provide QERRA's latched recovery, operator reset or tamper-evident, replayable logging. Neither is a certified safety function. Using both together would only add a second software layer, and the combination has not been tested.

### Known limitations of the ROS 2 node

1. **Reaction-time estimates are not WCET bounds.** The node exposes a 96 ms simulation profile and a 160 ms hardware profile. The component values behind them (scan period, transport, gate tick, scheduling jitter, actuator response) are engineering estimates. The container measurements above characterize executor and DDS software timing in one environment, but scanner acquisition, driver latency, operating-system scheduling on target hardware and actuator response still require measurement on the target system. The estimated chains total roughly 86 to 98 ms and 154 to 166 ms, so the profile values are mid-range, not upper bounds.
2. **General-purpose scheduling.** The tick is a ROS timer in Python on a general-purpose OS. It is nominally 31.25 Hz; garbage collection, disk I/O and scheduling can delay it. The node uses a `SingleThreadedExecutor`, so a slow callback (for example a long scan callback) delays the timer: the head-of-line blocking demonstration above shows every tick missing its deadline when a 40 ms callback shares the executor. When the flight log is enabled, its write and `fsync` run inside the tick; in the container measurement this added to tick compute time (Scenario 4), but disk behaviour on target hardware is untested. Green CI does not prove a hard real-time deadline or a bounded maximum callback latency. The node also relies on `SingleThreadedExecutor` serialization of its shared callback state (`_latest_proposal`, `_latest_ranges`, `_reset_requested`, `_meas_left_urad_s`, `_meas_right_urad_s` and `_odom_stamp_us`) and uses no mutex locks, so moving callbacks into concurrent or reentrant callback groups would require explicit synchronization. The tick timer and the elapsed-time watchdogs use the node clock: with `use_sim_time:=true`, `self.get_clock().now()` stalls if `/clock` stops publishing, so the watchdogs cannot detect wall-clock silence during a `/clock` freeze, and the tick timer is not expected to fire or publish a zero command. This follows from the source and is not covered by a test; an independent downstream command timeout is required.
3. **Lidar freshness trade-off.** The 10 Hz hardware profile uses a 300 ms `lidar_stale_ms` limit to accommodate the configured 100 ms scan period and the timing invariant, which is looser than the 96 ms simulation limit. The reaction-time budget counts one scan period, while the accepted scan age is three periods (96 ms in simulation, 300 ms on hardware), so a scan older than the budget assumes can still be accepted. In the 10 Hz profile, `lidar_stale_ms` (300 ms) exceeds the `t_react_ms` (160 ms) included in `d_stop`, so a silent scan freeze can persist for up to 300 ms (plus the wait for the next control tick) before `TRIP_SENSOR_INVALID` trips. This is a configuration choice, not evidence that a 300 ms-old scan is safe in every operating condition.
4. **Optional flight logging and audit anchoring.** The node supports the SHA-256 JSONL flight recorder and R-10 fail-closed handling when `flight_log_path` is configured; an empty path disables it. A hash chain detects alteration relative to a trusted anchor, and a chain stored only alongside its own log is not an independent tamper-proof record. The node does not anchor its head hash anywhere else.
5. **Localhost is an assumed trusted process boundary, not authentication.** The localhost UDP channels (5005 proposals and 5006 operator reset in the Webots controller, 5007 clock echo and 5008 HSR telemetry) and the ROS 2 topics (including `/hsr/telemetry` when `hsr_source="topic"`) are unauthenticated, and ROS 2 DDS does not enforce sole-publisher authority on `/cmd_vel_safe`. `/gate/reset` accepts the operator string from any publisher that can reach the topic. A same-user local attacker can publish directly to `/cmd_vel_safe`, which bypasses the gate, and application-level HMAC on localhost UDP would not stop that attacker. Real protection needs operating-system access controls, user separation and, where appropriate, SROS2.
6. **Two executable exploit scenarios.** `tests/test_adversarial_hsr.py` demonstrates two behaviours the current design does not prevent:
   - **Masked-distress re-arm.** An attacker who silences the genuine producer can forge a counter regression, the 160 ms rebase, the 1.0 s clear dwell and an operator reset, and force the gate back to `RUN` while real distress persists. The robot stays inside the stopping envelope and subject to every other trip.
   - **Ingestion crowding.** A flood of more than 256 datagrams per tick delays evaluation of a trailing `CRITICAL` datagram across ticks.
7. **Stream monitor scope.** The monitor detects counter and sequence faults on the HSR telemetry stream only. It cannot detect a frozen sensor behind a producer that keeps publishing fresh counters and timestamps, and the synthetic producer stamps from the clock echo, not from sensor capture. `/scan` has freshness and metadata validation but no content-freeze detection: a frozen scan republished with fresh stamps is not detected.
8. **Proposal and odometry stamping, and message type.** Proposals are stamped at node receipt: `Twist` has no header, and the `TwistStamped` header is ignored. The 150 ms watchdog therefore detects stalls at the gate, and planner compute lag is unmeasured. `/odom` likewise uses callback receipt time (`_get_ros_time_us()`) rather than `Odometry.header.stamp`, so its 100 ms watchdog bounds time since receipt, not the age of the underlying measurement. `/odom` is unauthenticated: a forged `/odom` message could report a false standstill or a false measured speed, and this is unmitigated under the localhost/ROS trust boundary. The backward clock-jump guard (`odom_age_us < 0`) and the live `/odom` DDS path are covered by tests for the scenarios described above, but those tests do not make the measurement itself trustworthy. `Twist` and `TwistStamped` are both supported, selected separately for input and output by `cmd_vel_in_type` and `cmd_vel_out_type`. Integration with a running `diff_drive_controller` has not been tested.
9. **One forward corridor; sensor and `/odom` quality.** A single lidar with fixed geometry parameters, and a single straight forward corridor filter: there is no curved or pivot swept-volume model, no lateral or rear protection and no TF handling. `LaserScan` metadata and REP-117 range bounds are validated (see Fail-closed behaviour), but `frame_id` is only checked to be a non-empty string and is not compared with an expected frame or transform. A planar 2D lidar cannot optically distinguish an ideal light absorber from open air, and some drivers report below-minimum returns as `NaN` or `+inf`, which the blind-zone rule cannot see. `d_stop` evaluates $v_{ref} = \max(v_{cmd}, v_{meas})$, so a measured speed above the commanded speed enlarges the envelope, but the result is only as good as the `/odom` source. `standstill_required` defaults to `False` in `GateParams`, the ROS 2 node and the launch file (while `QERRA_STANDSTILL_REQUIRED` defaults to `"1"` in the Webots controller). `/odom` verifies physical motion only when it is backed by closed-loop encoders or state estimation (`open_loop=false` in `diff_drive_controller`); under `open_loop=true` it does not, and it cannot detect four-wheel locked skidding.
10. **Latch coverage.** The node fault latch covers exceptions in the control tick. It does not by itself guarantee recovery from process termination, operating-system failure, or every possible subscription-callback failure.
11. **No empirical comparison with other safety monitors.** QERRA has not been benchmarked against `nav2_collision_monitor` or similar, and no claim of superiority is made. The architectural relationship and the proposed layered topology are described above; they are not validated by tests.
12. **No hardware testing, and not certified.** See [Known limitations & honesty boundaries](#known-limitations--honesty-boundaries).

### 2. Moral Deliberation Action Server (`ros2_bridge.py`)

QERRA-v2 operates as a **Condition node** in a Behavior Tree — an ethical check evaluated before a robot commits to an action involving a human.

```text
[Sequence]
 ├── [Condition]  QERRA_score < threshold    ← ethical check
 ├── [Action]     ExecuteTask
 └── [Fallback]   RequestHumanReview
```

A bridge (`ros2_bridge.py`) is included in the repository. When `rclpy` and the custom `qerra_msgs` package are present, it becomes a ROS 2 **Action Server**:

- **Action name:** `/qerra/evaluate`
- **Action type:** `qerra_msgs/action/QerraEvaluate`
- Runs on a `MultiThreadedExecutor` with a `ReentrantCallbackGroup`.
- Uses a hybrid strategy: remote API first (strict 800 ms timeout), then falls back to a locally pre-loaded model.

The custom `qerra_msgs` interface package (`src/qerra_msgs`) is not part of the standalone `qerra_core` release and is not built by the ROS 2 Jazzy CI workflow: it is masked from colcon discovery by `src/qerra_msgs/COLCON_IGNORE`. CI therefore provides no evidence for the `QerraEvaluate` action interface, a running action server or a hardware-integrated ethical safety function. See `ros2_bridge.py` for the implementation.

---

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

## Repository Structure

```text
├── hsr/                                     # Layer 1B: QERRA-HSR v0.1 physical safety reflex (3 vectors)
├── gate/                                    # Layer 1A: supervisory gate v0.6 (pure-function core with measured-velocity stopping envelope, IPC, lidar corridor with REP-117 range bounds, HSR telemetry contract and stream monitor, shared HSR receiver (hsr_receiver.py, UDP or in-memory queue), hash-chained log)
├── ros2/                                    # Standalone ROS 2 gate node v0.4.0 (qerra_gate_node.py, with validate_laserscan_metadata()) and hsr_receiver.py (compatibility shim re-exporting gate/hsr_receiver.py)
├── launch/                                  # ROS 2 Jazzy launch files (qerra_gate.launch.py: typed params + Pattern B remappings incl. odom_topic and hsr_topic)
├── src/qerra_msgs/                          # ROS 2 QerraEvaluate action interface package (masked from colcon discovery by COLCON_IGNORE; not built in Jazzy CI)
├── .github/workflows/                       # CI: Python test suite, ROS 2 Jazzy validation
├── setup.py, setup.cfg, package.xml         # ament_python packaging of qerra_core (package.xml declares launch, launch_ros and nav_msgs)
├── controllers/tiago_supervisory_gate/      # Webots controller for Demos 7, 9, and 10
├── controllers/tiago_demo_sequence/         # Webots demo-sequencer controller for Demo 8 (scripted fault sequence)
├── worlds/                                  # Webots worlds for Demos 7–10 (e.g. demo7_supervisory_gate.wbt)
├── scripts/untrusted_proposer.py            # Scripted untrusted proposer (2.0 rad/s) used in Demo 7
├── scripts/synthetic_hsr_producer.py        # Synthetic HSR telemetry producer (UDP 5008)
├── tools/
│   ├── bench_gate_core.py                   # 100,000-iteration CPU microbenchmark of the pure Gate Core
│   └── bench_ros2_executor.py               # ROS 2 Jazzy SingleThreadedExecutor timing benchmark across 6 structured scenarios (noise floor, idle, active traffic, flight-log fsync, head-of-line blocking, hazard-trip software response)
├── verify_log.py                            # Offline hash-chain verifier for the gate log
├── results/RUN_1791713619/                  # Demo 7 audit log and ANCHOR.txt
├── results/DEMO8_*/                          # Demo 8 run folders (manifest, audit log, wheel telemetry)
├── results/DEMO9_*/                          # Demo 9 run folders (audit log and anchor)
├── results/DEMO10_*/                         # Demo 10 run folders (e.g. DEMO10_FROZEN_FRAME_20261120_125540)
├── docs/demo8/DEMO8_YOUTUBE_TAKE.md         # Demo 8 YouTube take evidence and geometry proof
├── docs/demo9/                              # Demo 9 pre-registration and evidence records
├── docs/demo10/                             # Demo 10 evidence record
├── ethical_core.py                          # Layer 2: SEMEV-12 scoring engine (v1.9.2)
├── vectors.py                               # SEMEV-12 vector definitions and weights
├── values/                                  # Layer 3: QERRA-THRIVE v2.0.0 values ranker (12 vectors)
├── adversarial_lab.py                       # Adversarial diagnostic runner (8 verified empirical cases)
├── app.py                                   # FastAPI application
├── classical_analyze.py                     # Single & batch evaluation entry point
├── qerra_condition_node.py                  # Behavior Tree Condition node (Layer 1 & 2 gate)
├── qerra_action_ranker_node.py              # Behavior Tree Action Ranker node (Layer 3 selector)
├── ros2_bridge.py                           # SEMEV-12 / THRIVE ROS 2 bridge (standalone + rclpy node)
├── tests/
│   ├── test_cases.py                        # SEMEV-12 regression script (15 cases)
│   ├── test_vectors.py                      # Vector unit tests
│   ├── test_verify_manifest.py              # Replay-from-manifest tests for verify_log.py (3 standalone tests)
│   ├── test_gate_*.py                       # Supervisory gate tests (core, IPC, lidar, link, log) and ROS 2 node tests (translators, HSR receiver, wiring, fault latch)
│   ├── test_gate_core.py                    # Gate Core tests incl. TestStandstillDwellQualification (6) and TestMeasuredVelocityStoppingEnvelope (3) (71 tests)
│   ├── test_gate_invariants.py              # Stdlib property tests over defined input grids (>117,000 state transitions): zero actuator authority outside RUN, stopping-envelope lower bound, clock monotonicity, standstill-dwell gating, HSR stream-monitor properties
│   ├── test_gate_log.py                     # Hash-chained flight-log tests, including 3 restart-safety tests (19 tests)
│   ├── test_gate_lidar.py                   # Corridor filter and pipeline tests incl. REP-117 range_min / range_max bounds (15 tests)
│   ├── test_gate_ros2_node.py               # ROS 2 node translators, regressions, Phase 1 Twist tests, overflow rejection, log rotation, HSR topic push pathway and odometry telemetry (32 tests)
│   ├── test_gate_ros2_node_wiring.py        # Wiring, parameter construction, forged-input and fault-injection tests (8 tests)
│   ├── test_gate_ros2_odom.py               # 8 isolated /odom ingestion, 100 ms freshness and backward clock-jump tests (ROS 2 module stubs)
│   ├── test_gate_ros2_laserscan_metadata.py # 27 tests: 10-point LaserScan metadata checklist and REP-117 range_min / range_max callback bounds
│   ├── test_gate_ros2_live_traffic.py       # Live CycloneDDS pub/sub (Twist, Scan, Odom, HSR topic), watchdog and live /odom tests (7 tests)
│   ├── test_gate_ros2_dual_protocol.py      # Live DDS + UDP reflex co-execution tests and node regressions (4 tests)
│   ├── test_gate_ros2_remapping.py          # Pattern B topic remapping and isolation test (1 test)
│   ├── test_gate_ros2_nav2_exterior.py      # Nav2-compatible exterior command-interface tests (4 tests)
│   ├── test_gate_ros2_twist_stamped.py      # Live Twist/TwistStamped interface, repeated teardown and missing-type guard tests (3 tests)
│   ├── test_demo10_stream_recovery.py       # Demo 10 offline stream-recovery tests
│   ├── test_hsr_stream_matrix.py            # Stream-monitor edge-case matrix (6 tests)
│   ├── test_hsr_conformance.py              # Float-to-permille 28,028-case grid sweep & v0.4.0 wire contract checks (8 tests)
│   ├── test_hsr_receiver_diagnostics.py     # HSR UDP receiver lifetime counters & 64-char rejection diagnostics, incl. bounded topic-queue overflow (10 tests)
│   ├── test_hsr_layer.py                    # Bridges the 20 hsr/ tests into tests/ discovery (20 tests)
│   ├── test_adversarial_hsr.py              # Executable exploit scenarios: masked-distress re-arm, ingestion crowding (2 tests)
│   ├── test_synthetic_hsr_telemetry.py      # Asynchronous HSR telemetry pipeline tests
│   └── test_license_boundary.py             # License and version parity guard
├── README.md                                # Project entry point
├── SAFETY_CONCEPT.md                        # Supervisory gate safety concept (v0.12): claims, hazards, parameters
├── LIMITATIONS.md                           # Known limitations
├── CHANGELOG.md, CHANGELOG.rst              # Version and milestone history
├── TECHNICAL_BRIEF_ROS2_GATE.md             # Frozen executive architecture reference and permalink
├── QERRA-HSR-Design-v0.1.md                 # QERRA-HSR design: activation logic, LTL properties, gate telemetry contract
├── SEMEV-12_Whitepaper.md                   # SEMEV-12 whitepaper
├── SEMEV-12_Benchmark_Run_01.md             # Baseline benchmark — 80 verified test cases
├── SEMEV-12_Adversarial_Benchmark_Run_01.md # Active adversarial red-teaming benchmark
└── QERRA-THRIVE_framework_documentation.md  # QERRA-THRIVE framework documentation
```

---

## Running the Tests

Run from the repository root.

SEMEV-12 regression benchmark:

```bash
python -m tests.test_cases
```

All canonical benchmarks must pass before any commit.

Physical-reflex (QERRA-HSR) tests (standard library only):

```bash
python -m unittest discover -s hsr -t . -v
```

Supervisory gate and ROS 2 node tests that do not need ROS (standard library only):

```bash
python -m unittest discover -s tests -p "test_gate_*.py" -v
```

Everything under `tests/` with unittest (use this exact form; `tests/` is not a package, so do not add `-t .`):

```bash
python -m unittest discover -s tests -p "test_*.py"
```

Standalone replay-from-manifest tests:

```bash
python tests/test_verify_manifest.py
```

Everything under `tests/` with pytest:

```bash
python -m pytest tests/ -v
```

**Reported results (single source for test counts).** Package metadata is v2.5.0 (Gate Core v0.6, ROS 2 Node v0.4.0); the host figures below are for `main` with the post-v2.5.0 fixes, recorded locally on Windows 11. No GitHub Actions run numbers or durations are quoted here, because they change with every push: use [`tests.yml`](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/tests.yml) and [`ros2_jazzy.yml`](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/ros2_jazzy.yml) as the live source of truth for CI runs. The Ubuntu host CI job (`tests.yml`) uses Python 3.10; the local Windows 11 host figure below was recorded with Python 3.14.0.

- **Host suite (`python -m unittest discover -s tests -p "test_*.py"`; Windows 11, Python 3.14.0, without `rclpy`, `QERRA_REQUIRE_NLP=1`):** 360 ran: 341 passed, 19 skipped cleanly, 0 failures. The skips are the ROS-dependent live test modules that need `rclpy`; they are exercised in the ROS 2 Jazzy container workflow.
- **QERRA-HSR suite (`python -m unittest discover -s hsr -t . -v`):** 20 passing. The same 20 tests are also counted in the host suite through `tests/test_hsr_layer.py`.
- **SEMEV-12 regression (`python -m tests.test_cases`):** 15/15 passing.
- **Replay-from-manifest (`python tests/test_verify_manifest.py`):** 3/3 passing.
- **Notable host modules:** `tests/test_gate_core.py` (71 tests, including `TestStandstillDwellQualification` with 6 tests and `TestMeasuredVelocityStoppingEnvelope` with 3 tests), `tests/test_gate_invariants.py` (stdlib property tests that check the zero-actuator-authority, stopping-envelope lower-bound, clock-monotonicity, standstill-dwell and HSR stream-monitor invariants over more than 117,000 state transitions on defined input grids; this is exhaustive checking of those grids, not a formal proof), `tests/test_gate_log.py` (19 tests, including 3 restart-safety tests), `tests/test_gate_lidar.py` (15 tests, including the REP-117 range bounds), `tests/test_hsr_conformance.py` (8 tests, including a 28,028-case float-to-permille grid sweep and a 24-case malformed-wire matrix), `tests/test_hsr_receiver_diagnostics.py` (10 tests for monotonic receiver counters, sanitized rejection categories and bounded topic-queue overflow), `tests/test_hsr_layer.py` (20 tests bridged from `hsr/`), `tests/test_hsr_stream_matrix.py` (6 stream-monitor edge-case tests, including the 159 ms / 160 ms rebase boundary) and `tests/test_adversarial_hsr.py` (2 exploit demonstrations).
- **ROS 2 Jazzy container integration suite (`ros2_jazzy.yml`, `ros:jazzy`):** the 9 modules on `main` define 94 tests; at v2.5.0 the 8 modules defined 82 tests (`23 + 8 + 8 + 27 + 7 + 4 + 1 + 4 = 82`). Since then `test_gate_ros2_node.py` gained 9 tests (`23 -> 32`) and `test_gate_ros2_twist_stamped.py` added 3; no container pass count is quoted here (see the workflow log).
  - 32 (23 at v2.5.0) in `test_gate_ros2_node.py`: translators, overflow rejection, log rotation, 10 Hz scaling, HSR reset phase sweeps, Phase 1 non-finite Twist regressions, the HSR topic push pathway, and `test_standstill_and_odometry_telemetry`.
  - 8 in `test_gate_ros2_node_wiring.py`: wiring, parameter construction, forged input and fault-injection tests.
  - 8 in `test_gate_ros2_odom.py`: `/odom` ingestion, 100 ms freshness ceiling, `NaN`/`Inf`/malformed rejection, recovery, and `test_backward_clock_jump_fails_closed` with negative-age subtests (`-50_000` µs, `-1` µs). Isolated ROS 2 module stubs; the module executes identically on Windows and in `ros:jazzy`.
  - 27 in `test_gate_ros2_laserscan_metadata.py`: the 10-point LaserScan metadata checklist and the REP-117 `range_min` / `range_max` callback bounds.
  - 7 in `test_gate_ros2_live_traffic.py`: live CycloneDDS pub/sub for Twist, Scan, Odom and HSR watchdog tests, including the live `nav_msgs/msg/Odometry` publisher test `test_live_topic_traffic_odom_pub_sub_and_watchdog` and the live HSR topic class `TestGateRos2LiveHsrTopicTraffic`.
  - 4 in `test_gate_ros2_dual_protocol.py`: live DDS plus UDP reflex co-execution, including 2 node-level `rclpy` regressions.
  - 1 in `test_gate_ros2_remapping.py`: Pattern B topic remapping and default-topic isolation.
  - 4 in `test_gate_ros2_nav2_exterior.py`: Nav2-compatible exterior command-interface tests.
  - 3 in `test_gate_ros2_twist_stamped.py`: live `Twist`/`TwistStamped` input and output, zero-stamp input acceptance, repeated `destroy_node()` and the missing-type startup guard.
- **Benchmarks (not part of the pass/fail counts):** `tools/bench_gate_core.py` is a 100,000-iteration CPU microbenchmark of the pure Gate Core, and `tools/bench_ros2_executor.py` is the ROS 2 Jazzy `SingleThreadedExecutor` timing benchmark across 6 structured scenarios. The measured results are in [Empirical ROS 2 timing and contention](#empirical-ros-2-timing-and-contention-phase-4).
- **Build scope:** the ROS 2 container build covers only the standalone `qerra_core` package (`colcon build --packages-select qerra_core`); `src/qerra_msgs` is masked from discovery by `src/qerra_msgs/COLCON_IGNORE` and excluded from the `package.xml` dependencies. The job-level `QERRA_REQUIRE_ROS2=1` setting causes both the dual-protocol and the Nav2 exterior modules to fail on ROS 2 import failure rather than silently skip their tests. The ROS 2 node itself (`QerraGateNode`) needs `rclpy`, so it is exercised in the `ROS 2 Jazzy Validation` GitHub Actions workflow, not on a host without ROS 2.
- **What these numbers are not:** software and CI evidence in simulation and containers. They are not hardware validation, a real-time guarantee, or a safety certification.

`--replay` checks that execution is consistent with the `manifest["params"]` recorded in Record 0. It does not show that those recorded settings were safe or intended.

Verify the Demo 7 flight-recorder log against its anchored head hash:

```bash
python verify_log.py results/RUN_1791713619/gate_audit.jsonl --anchor-seq 1484 --anchor-hash ae37ae62227c4fdca51233b7e4189607898ae2c27eca5bf0847414d1f0d4c191
```

The Demo 7 log predates the Record 0 manifest and the logged `inputs` fields, so it supports hash-chain verification only, not `--replay`.

Verify and replay the Demo 8 log (2,077 cycles):

```bash
python verify_log.py results/DEMO8_VIDEO_1792575455/gate_audit.jsonl --anchor-seq 2076 --anchor-hash 8e67456f4ba4c7a980c75a5805126f4e0b0a7e80af09aa70480bd734aee561cd --replay
```

Verify and replay the Demo 9 log (438 cycles):

```bash
python verify_log.py results/DEMO9_SCENARIO_B_FINAL/gate_audit.jsonl --anchor-seq 437 --anchor-hash eccb0d85416cf4a651205f34f3cc0d9275bff6e2b3baa512e4b23dbef0c2714a --replay
```

Replay the Demo 10 log without an external anchor (reproduces 439/439 cycles):

```bash
python verify_log.py results/DEMO10_FROZEN_FRAME_20261120_125540/gate_audit.jsonl --replay
```

---

## Project Status

**Version:** 2.6.0  
**Main baseline:** Package v2.6.0 with post-release fixes on `main` (Gate Core v0.6, ROS 2 Node v0.4.0), incorporating post-v2.4.2 hardening, sensor integrity, and empirical ROS 2 timing benchmarks. CI status: see the [`tests.yml`](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/tests.yml) and [`ros2_jazzy.yml`](https://github.com/marunigno-ship-it/QERRA-v2-classical/actions/workflows/ros2_jazzy.yml) workflows.  
**Engine:** Supervisory Gate v0.6 · ROS 2 gate node v0.4.0 · HSR telemetry contract v0.4.0 · SEMEV-12 v1.9.2 · QERRA-HSR v0.1 · QERRA-THRIVE v2.0.0 · Safety Concept v0.14

All three layers are implemented. The evidence level differs by layer and is stated for each (current test counts: [Running the Tests](#running-the-tests)):

- **Layer 1A — Supervisory Gate (`gate/`, Apache-2.0):** Pure Python standard library only. The stopping envelope uses $v_{ref} = \max(v_{cmd}, v_{meas})$ with the measured forward speed derived from wheel feedback (covered by `TestMeasuredVelocityStoppingEnvelope`), and Gate Core v0.5 adds an optional standstill-qualified recovery dwell (`TestStandstillDwellQualification`), opt-in via `standstill_required`; when enabled, standstill is also rechecked while the gate waits in `AWAITING_RESET`. Core invariants are checked by stdlib property tests over defined input grids (`tests/test_gate_invariants.py`). The archived Webots runs predate the measured-velocity envelope and the standstill dwell. The baseline is demonstrated in simulation only (Webots R2025a, PAL Robotics TIAGo base, Windows 11 non-real-time host). Replayable offline via `verify_log.py --replay`.
- **ROS 2 gate node (`ros2/`, Apache-2.0):** Node v0.4.0. Built and exercised under ROS 2 Jazzy in GitHub Actions; the CI build covers only the standalone `qerra_core` package (`src/qerra_msgs` is masked by `COLCON_IGNORE`). The container suite covers node translators and regressions, wiring and fault injection, `/odom` ingestion (isolated stubs plus a live DDS `/odom` publisher), LaserScan metadata and REP-117 range validation, live pub/sub topic traffic (including the ROS-topic HSR input), live dual-protocol integration (including 2 node-level `rclpy` regressions), topic remapping, and Nav2-compatible exterior command-interface tests. The exterior suite checks remapped `/cmd_vel_nav` proposals and `/base/cmd_vel` output, an active default-topic isolation canary, an arc command through the Gate’s differential-drive conversion path, obstacle interception within the test polling budget, and proposal-stream interruption. It uses a Nav2-compatible command-source harness, not a full Nav2 stack. Software timing was measured in the container ([Empirical ROS 2 timing and contention](#empirical-ros-2-timing-and-contention-phase-4)); these are observations, not bounds. The node has optional SHA-256 flight logging with an R-10 same-tick fail-closed trip on write or `fsync` failure. Never run on a robot. See [Known limitations of the ROS 2 node](#known-limitations-of-the-ros-2-node).
- **Layer 1B — QERRA-HSR (`hsr/`, Apache-2.0):** Implemented and unit-tested. Pure Python standard library only. Activation thresholds are design estimates and have not been calibrated against physical sensor streams. Human-in-the-Loop recovery directives are implemented. The ROS 2 stream monitor checks sequence order and frozen observations on the HSR telemetry stream, with a controlled counter rebase requiring both 5 qualifying ticks and at least 160 ms of elapsed observation time. It does not detect a frozen sensor behind a live producer, and two exploit scenarios in `tests/test_adversarial_hsr.py` show what unauthenticated localhost channels leave open. The activation thresholds (0.45/0.75 normalized score, represented as 450/750 permille, and `ISOLATION_COUNT_THRESHOLD = 1`) are author-chosen engineering placeholders, not calibrated against physical sensor streams or a human population. ODD profiles are configuration slots; only the default profile is exercised in simulation and CI.
- **Layer 2 — Moral Gate (SEMEV-12 v1.9.2, Apache-2.0):** Advisory, not part of the safety function. All 12 ethical vectors implemented and scoring. The 80-case baseline is documented in `SEMEV-12_Benchmark_Run_01.md`. The adversarial red-teaming suite in `SEMEV-12_Adversarial_Benchmark_Run_01.md` documents known bypasses and false positives.
- **Layer 3 — Values Ranker (QERRA-THRIVE v2.0.0, Apache-2.0):** Advisory. 12 value vectors across the human-centered and ecological suites, with bounded look-back negation guards. Not yet evaluated with human participants.
- **Live Reference API:** Hosted on the Hugging Face Spaces free tier; the first request after inactivity can take 30–60 seconds (cold start). The ROS 2 bridge uses an 800 ms remote-call timeout with a local fallback.

### Known limitations & honesty boundaries

- **Simulation and CI only.** The current evidence consists of Webots R2025a simulation, host unit tests, and Linux ROS 2 Jazzy container tests in GitHub Actions. There is no hardware-in-the-loop or real-robot testing, and no real sensor noise, actuator latency, wheel slip or payload effects have been measured. The archived Webots Demos 7–10 predate both `standstill_required=True` activation and the measured-velocity stopping envelope update.
- **Not a safety function.** QERRA is an open-source research and middleware tool, not a certified commercial safety system. It is not SIL/PL rated. Python on a general-purpose operating system cannot guarantee hard real-time deadlines.
- **0.0 is not an emergency stop.** A zero wheel command is a software setpoint delivered to motor controllers; it is not a hardware brake, torque-off (STO), or protective stop. Real-world deployment requires certified industrial e-stop loops, certified safety laser scanners and hardware watchdogs.
- **Timing figures are observations.** The container timing results come from an unprivileged virtual machine. They are not worst-case execution times, not a real-time guarantee, and not measurements on target hardware.
- **Sim-time clock stall.** With `use_sim_time:=true`, a stalled `/clock` also stalls `self.get_clock().now()`, so the elapsed-time watchdogs cannot detect wall-clock silence during the freeze (see item 2 of the ROS 2 node limitations).
- **10 Hz reaction budget.** In the 10 Hz profile, `lidar_stale_ms` (300 ms) exceeds the `t_react_ms` (160 ms) included in `d_stop`; a silent scan freeze can persist for up to 300 ms before `TRIP_SENSOR_INVALID` trips.
- **Trust boundary.** Localhost is an assumed trusted process boundary. The UDP channels and ROS 2 topics are unauthenticated, and the gate does not defend against a hostile local process (see item 5 and item 6 of the ROS 2 node limitations). The ROS-topic HSR queue is bounded at 256 payloads and fails closed on overflow (`(None, None)`, `queue_overflow`; a trip requires `hsr_required=true`); this bounds memory and is not a defence against a forged publisher.
- **Measured velocity depends on `/odom`.** `/odom` and `/cmd_vel` are stamped at callback receipt time, not from source headers. `/odom` is only meaningful with closed-loop encoders (`open_loop=false` in `diff_drive_controller`) and cannot detect four-wheel locked skidding. `TwistStamped` is supported natively (`cmd_vel_in_type`, `cmd_vel_out_type`; default `"twist"`), but has not been tested against a running `diff_drive_controller`.
- **Geometry and sensing.** The obstacle filter is a single straight forward corridor (no curved swept-volume model). `LaserScan` metadata and REP-117 range bounds are validated, but `frame_id` is only checked as non-empty, a planar 2D lidar cannot distinguish an ideal absorber from open air, and a frozen scan republished with fresh stamps is not detected.
- **No empirical Nav2 comparison.** The relationship to `nav2_collision_monitor` and the proposed layered topology are architectural; they have not been benchmarked or tested together.
- **Standards are references only.** ISO 13849-1, ISO 13482 and ISO 3691-4 are used as informative design references. No conformity is claimed, and the hazard analysis is self-authored without independent review.
- **Semantic detection limits.** Highly implicit, metaphorical, or indirect phrasing can fall below semantic thresholds.
- **Perception is not validated.** The HSR distress signal is injected or synthetic in all demonstrations; there is no validated live perception pipeline.
- **Demo 11 residual (recorded, mock hardware only).** Headless falsification suite (`tests/demo11/`). full_03 (commit `27734a9`, 15 Dec 2026): S1 20/20 PASS, S3 all PASS or LIMIT_REPRODUCED, S2 3/15 FAIL. Nonzero `/cmd_vel_safe` after a freeze = 0 (stale-command guard worked). Residual: one stale `RUN`/`PASS` `/gate/state` frame can still be published after SIGCONT. Failures recorded; no threshold loosened.

  > HSR activation thresholds (`0.45` / `0.75` normalized score, mapped to `450` / `750` permille, and `ISOLATION_COUNT_THRESHOLD = 1`) are author-chosen engineering placeholders. They have not been validated against any human population, posture, gait, or sensor data. ODD profiles are configuration slots; only the default profile is exercised in simulation and CI. No claim is made about real-distress detection, false-alarm rate, or miss rate.
- See [`LIMITATIONS.md`](./LIMITATIONS.md) for the full technical detail.

---

## Development Reality: Constraints and Transparency

This section states real working conditions. The same standard of explicitness applies to the project as to the systems it evaluates.

**One developer, no institution.** QERRA-v2 Classical is developed and maintained by one independent researcher, with no team, institutional affiliation, grant funding or organisational infrastructure. Every design decision and the direction of the project are the author's; AI tools assisted with implementation (see [Development Tools & AI Assistance](#development-tools--ai-assistance)).

**Free-tier infrastructure.** The public API runs on the Hugging Face free tier, which limits uptime and deployment reliability. All testing is Webots simulation, a Windows development machine and GitHub Actions containers. There is no robot hardware.

**What this limits.** Rapid iteration, testing across diverse hardware, and active community management.

**What would change with support.** Stable hosting for the public endpoint; hardware-in-the-loop testing; measured reaction-time and deceleration data for the ROS 2 node; and an evaluation dataset for cross-cultural validation of the SEMEV-12 vectors.

**How to engage.** If you are a robotics engineer, researcher or developer who wants to discuss integration or contribution, open a GitHub issue or contact the author by email.

---

## Feedback and Collaboration

Input from researchers, developers, robotics engineers, and practitioners is welcome at any stage.

**Marussa Metocharaki**  
Independent solo developer, building deterministic supervisory software and classical ethical frameworks for mobile robots.

Issues, pull requests, and integration experiments welcome.

**Contact:** marunigno@gmail.com

---

## Support This Project

If you find QERRA-v2 Classical useful, consider supporting its continued development. Even small contributions make a concrete difference.

**GitHub Sponsors** is the main and preferred channel:

[![Sponsor on GitHub](https://img.shields.io/badge/Sponsor-GitHub%20Sponsors-ea4aaa?logo=github)](https://github.com/sponsors/marunigno-ship-it)

One-time donation via PayPal: marunigno@gmail.com

Starring the repository and sharing it with robotics or AI safety communities is also a meaningful contribution that costs nothing.

---

## Development Tools & AI Assistance

QERRA-v2 Classical was developed with AI assistance as an active part of the engineering and research process.

**AI tools used:**
- **Claude (Anthropic)** — architecture and safety-claims review, SEMEV-12 vector design, scoring logic, benchmark design and execution, test and CI design, documentation, and strategic planning
- **Grok (xAI)** — parallel co-pilot: benchmark continuation, anchor expansion verification, and cross-validation of technical decisions
- **Google AI Studio / Gemini (Google DeepMind)** — ROS 2 gate node and CI workflow engineering sessions, colcon workspace structuring, and containerization

All design decisions, framework logic, vector definitions, and final implementation choices were made and validated by the author. Claims in this repository are backed by test output, CI runs and run logs. AI tools were used as engineering co-pilots — accelerating development, not replacing authorship or intellectual ownership.

The SEMEV-12 framework, its 12 vectors, their semantic descriptions, scoring architecture, and nuance logic are the original intellectual creation of **Marussa Metocharaki**.

## Licensing

**QERRA-v2 Classical** is an open-source project licensed under the **[Apache License 2.0](LICENSE)**.

You are free to use, modify, distribute, and integrate this software into academic, industrial, and commercial robotics systems, provided that copyright and license notices are preserved.

### Regulatory Notice

*QERRA-v2 Classical is an early research prototype and an unrated supervisory execution guard. Under EU Machinery Regulation (EU) 2023/1230 and the EU AI Act (Regulation (EU) 2024/1689), QERRA does not replace certified hardware emergency stops, SIL/PL safety controllers, or redundant physical interlocks.*

*QERRA-v2 Classical — ethical conscience as the foundation of every decision.*
