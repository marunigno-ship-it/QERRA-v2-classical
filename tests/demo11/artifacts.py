# SPDX-License-Identifier: Apache-2.0
# Copyright (c) 2026 Marussa Metocharaki
"""
Auditable evidence-bundle writer and integrity helpers for Demo 11.

Pure Python standard library (zero ROS 2 dependencies).
Produces standardized run directories under demo11_results/<run_id>/ containing:
  - env.json
  - verdict.json
  - summary.txt
  - SHA256SUMS
  - trials/<trial_id>/verdict.json
  - trials/<trial_id>/trace.csv
"""
from __future__ import annotations

import csv
import hashlib
import json
import os
import platform
import shutil
import statistics
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

DEMO11_SCHEMA = "qerra.demo11/1"

VERDICT_PASS = "PASS"
VERDICT_FAIL = "FAIL"
VERDICT_LIMIT_REPRODUCED = "LIMIT_REPRODUCED"
VERDICT_LIMIT_NOT_REPRODUCED = "LIMIT_NOT_REPRODUCED"
VERDICT_INVALID = "INVALID"

VALID_VERDICTS: Tuple[str, ...] = (
    VERDICT_PASS,
    VERDICT_FAIL,
    VERDICT_LIMIT_REPRODUCED,
    VERDICT_LIMIT_NOT_REPRODUCED,
    VERDICT_INVALID,
)

TRACE_COLUMNS: Tuple[str, ...] = (
    "t_mono_ns",
    "source",
    "ros_stamp_ns",
    "gate_state",
    "reason",
    "cmd_v",
    "limited_v",
    "wheel_l",
    "wheel_r",
    "odom_v",
    "obstacle_mm",
    "event",
)


@dataclass(frozen=True)
class TraceRow:
    """Single timestamped row observed by an independent Demo 11 observer."""
    t_mono_ns: int
    source: str
    ros_stamp_ns: Optional[int] = None
    gate_state: Optional[str] = None
    reason: Optional[str] = None
    cmd_v: Optional[float] = None
    limited_v: Optional[float] = None
    wheel_l: Optional[float] = None
    wheel_r: Optional[float] = None
    odom_v: Optional[float] = None
    obstacle_mm: Optional[float] = None
    event: Optional[str] = None


def _fmt_opt_int(val: Optional[int]) -> str:
    return "" if val is None else str(int(val))


def _fmt_opt_float(val: Optional[float]) -> str:
    return "" if val is None else f"{float(val):.6f}"


def _fmt_opt_str(val: Optional[str]) -> str:
    return "" if val is None else str(val)


def _parse_opt_int(raw: str) -> Optional[int]:
    s = raw.strip()
    return None if s == "" else int(s)


def _parse_opt_float(raw: str) -> Optional[float]:
    s = raw.strip()
    return None if s == "" else float(s)


def _parse_opt_str(raw: str) -> Optional[str]:
    s = raw.strip()
    return None if s == "" else s


def write_trace_csv(filepath: Union[str, Path], rows: Sequence[TraceRow]) -> Path:
    """Writes TraceRows sorted stably by t_mono_ns to canonical LF trace.csv."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows, key=lambda r: r.t_mono_ns)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        writer = csv.writer(fh, lineterminator="\n")
        writer.writerow(TRACE_COLUMNS)
        for row in ordered:
            writer.writerow([
                str(int(row.t_mono_ns)),
                str(row.source),
                _fmt_opt_int(row.ros_stamp_ns),
                _fmt_opt_str(row.gate_state),
                _fmt_opt_str(row.reason),
                _fmt_opt_float(row.cmd_v),
                _fmt_opt_float(row.limited_v),
                _fmt_opt_float(row.wheel_l),
                _fmt_opt_float(row.wheel_r),
                _fmt_opt_float(row.odom_v),
                _fmt_opt_float(row.obstacle_mm),
                _fmt_opt_str(row.event),
            ])
    return path


def read_trace_csv(filepath: Union[str, Path]) -> List[TraceRow]:
    """Reads trace.csv strictly checking the standardized Demo 11 column header."""
    path = Path(filepath)
    rows: List[TraceRow] = []
    with open(path, "r", encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        if reader.fieldnames is None or tuple(reader.fieldnames) != TRACE_COLUMNS:
            raise ValueError(
                f"Invalid trace.csv header in {path}: expected {TRACE_COLUMNS}, got {reader.fieldnames}"
            )
        for item in reader:
            rows.append(
                TraceRow(
                    t_mono_ns=int(item["t_mono_ns"]),
                    source=str(item["source"]),
                    ros_stamp_ns=_parse_opt_int(item["ros_stamp_ns"]),
                    gate_state=_parse_opt_str(item["gate_state"]),
                    reason=_parse_opt_str(item["reason"]),
                    cmd_v=_parse_opt_float(item["cmd_v"]),
                    limited_v=_parse_opt_float(item["limited_v"]),
                    wheel_l=_parse_opt_float(item["wheel_l"]),
                    wheel_r=_parse_opt_float(item["wheel_r"]),
                    odom_v=_parse_opt_float(item["odom_v"]),
                    obstacle_mm=_parse_opt_float(item["obstacle_mm"]),
                    event=_parse_opt_str(item["event"]),
                )
            )
    return rows


def compute_stats(values: Sequence[float]) -> Optional[Dict[str, float]]:
    """Returns count, min, median, and max for a numeric sequence."""
    if not values:
        return None
    nums = [float(v) for v in values]
    return {
        "count": len(nums),
        "min": min(nums),
        "median": float(statistics.median(nums)),
        "max": max(nums),
    }


def _run_quiet(args: Sequence[str], cwd: Optional[Path] = None) -> Optional[str]:
    try:
        res = subprocess.run(
            list(args),
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:
        pass
    return None


def collect_env_metadata(
    *,
    run_id: str,
    repo_root: Optional[Union[str, Path]] = None,
    params: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Collects host, git, ROS 2, and Debian package versions into env.json payload."""
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[2]
    git_sha = _run_quiet(["git", "rev-parse", "HEAD"], cwd=root) or "unknown"
    git_dirty: Optional[bool] = None
    if git_sha != "unknown":
        status = _run_quiet(["git", "status", "--porcelain"], cwd=root)
        if status is not None:
            git_dirty = bool(status.strip())

    pkg_versions: Dict[str, Optional[str]] = {}
    if shutil.which("dpkg-query"):
        for deb in (
            "ros-jazzy-ros2-control",
            "ros-jazzy-diff-drive-controller",
            "ros-jazzy-joint-state-broadcaster",
            "ros-jazzy-robot-state-publisher",
            "ros-jazzy-nav2-velocity-smoother",
            "ros-jazzy-nav2-collision-monitor",
            "ros-jazzy-qerra-core",
        ):
            pkg_versions[deb] = _run_quiet(["dpkg-query", "-W", "-f=${Version}", deb])

    try:
        from gate.gate_core import GATE_CORE_VERSION
    except Exception:
        GATE_CORE_VERSION = "unknown"
    try:
        from ros2.qerra_gate_node import NODE_VERSION
    except Exception:
        NODE_VERSION = "unknown"

    return {
        "schema": DEMO11_SCHEMA,
        "run_id": run_id,
        "created_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "git_sha": git_sha,
        "git_dirty": git_dirty,
        "qerra_gate_core_version": GATE_CORE_VERSION,
        "qerra_node_version": NODE_VERSION,
        "ros_distro": os.environ.get("ROS_DISTRO", ""),
        "rmw_implementation": os.environ.get("RMW_IMPLEMENTATION", ""),
        "kernel": platform.platform(),
        "python_version": platform.python_version(),
        "debian_packages": pkg_versions,
        "params": params or {},
    }


def make_trial_verdict(
    *,
    scenario: str,
    trial: int,
    trial_id: str,
    claim: str,
    preflight_ok: bool,
    params: Dict[str, Any],
    threshold: Dict[str, Any],
    measured: Dict[str, Any],
    verdict: str,
    control_trial: Optional[str] = None,
    notes: Optional[str] = None,
) -> Dict[str, Any]:
    """Builds a validated verdict.json dictionary matching the Demo 11 schema."""
    if verdict not in VALID_VERDICTS:
        raise ValueError(f"Invalid verdict {verdict!r}; expected one of {VALID_VERDICTS}")
    payload: Dict[str, Any] = {
        "schema": DEMO11_SCHEMA,
        "scenario": scenario,
        "trial": int(trial),
        "trial_id": trial_id,
        "claim": claim,
        "preflight_ok": bool(preflight_ok),
        "params": params,
        "threshold": threshold,
        "measured": measured,
        "verdict": verdict,
        "control_trial": control_trial,
    }
    if notes:
        payload["notes"] = notes
    return payload


def write_json(filepath: Union[str, Path], data: Any) -> Path:
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(data, fh, indent=2, sort_keys=True)
        fh.write("\n")
    return path


def render_summary_txt(
    *,
    run_id: str,
    git_sha: str,
    scenario_summaries: Sequence[Dict[str, Any]],
) -> str:
    """Formats a crisp terminal/file summary table (one line per scenario)."""
    lines = [
        f"QERRA Demo 11 Benchmark Summary (run_id={run_id}, git_sha={git_sha})",
        "-" * 92,
        f"{'Scenario':<26} {'Verdict':<22} {'Trials':>6}  {'Min':>9}  {'Median':>9}  {'Max':>9}  Metric",
        "-" * 92,
    ]
    for s in scenario_summaries:
        stats = s.get("stats")
        if stats:
            min_s = f"{stats['min']:.3f}"
            med_s = f"{stats['median']:.3f}"
            max_s = f"{stats['max']:.3f}"
        else:
            min_s = med_s = max_s = "-"
        lines.append(
            f"{s['scenario']:<26} {s['verdict']:<22} {s['trial_count']:>6}  "
            f"{min_s:>9}  {med_s:>9}  {max_s:>9}  {s.get('metric_label', '')}"
        )
    lines.append("-" * 92)
    return "\n".join(lines) + "\n"


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def write_sha256sums(run_dir: Union[str, Path]) -> Path:
    """Writes SHA256SUMS covering every file inside run_dir (excluding SHA256SUMS itself)."""
    root = Path(run_dir)
    entries: List[Tuple[str, str]] = []
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS":
            rel = p.relative_to(root).as_posix()
            entries.append((_sha256_file(p), rel))
    entries.sort(key=lambda item: item[1])

    out = root / "SHA256SUMS"
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        for digest, rel in entries:
            fh.write(f"{digest}  {rel}\n")
    return out


def verify_sha256sums(run_dir: Union[str, Path]) -> Tuple[bool, List[str]]:
    """Verifies SHA256SUMS against all files currently in run_dir."""
    root = Path(run_dir)
    manifest = root / "SHA256SUMS"
    if not manifest.is_file():
        return False, ["Missing SHA256SUMS"]

    expected: Dict[str, str] = {}
    errors: List[str] = []
    with open(manifest, "r", encoding="utf-8") as fh:
        for idx, line in enumerate(fh, 1):
            stripped = line.strip()
            if not stripped:
                continue
            parts = stripped.split("  ", 1)
            if len(parts) != 2 or len(parts[0]) != 64:
                errors.append(f"Malformed SHA256SUMS line {idx}: {stripped}")
                continue
            expected[parts[1]] = parts[0].lower()

    actual: Dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.name != "SHA256SUMS":
            rel = p.relative_to(root).as_posix()
            actual[rel] = _sha256_file(p)

    for rel, exp_hash in sorted(expected.items()):
        if rel not in actual:
            errors.append(f"Missing artifact listed in SHA256SUMS: {rel}")
        elif actual[rel] != exp_hash:
            errors.append(f"Checksum mismatch for {rel}: expected {exp_hash}, got {actual[rel]}")

    for rel in sorted(actual.keys()):
        if rel not in expected:
            errors.append(f"Unlisted artifact not covered by SHA256SUMS: {rel}")

    return len(errors) == 0, errors
