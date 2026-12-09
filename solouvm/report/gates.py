"""Evaluate named CI gates and preserve the first finalized evaluation."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
from collections import defaultdict
from dataclasses import asdict, dataclass
from pathlib import Path

from solouvm.config.schema import Config, GateConfig
from solouvm.errors import ConfigError, RecordError
from solouvm.history import (
    _parse_iso,
    _valid_run_id,
    resolve_run_id,
    run_dir,
    run_identity,
    run_is_active,
    run_provenance,
)
from solouvm.model import Plan
from solouvm.plan import read_plan
from solouvm.report.json import render_json, validate_results_payload

BUCKETS = ("pass", "skip", "xfail", "design", "incomplete", "env", "other")
_STATUS_BUCKETS = {
    **{status: status for status in ("pass", "skip", "xfail")},
    **dict.fromkeys(("fail", "xpass", "false_pass"), "design"),
    **dict.fromkeys(("incomplete", "timeout", "killed"), "incomplete"),
    "error": "env",
}
_COMPARABLE = {"pass", "xfail", "design"}
_PASSING = {"pass", "xfail"}
_SNAPSHOT_SCHEMA = 1

JobKey = tuple[str, str, int]


@dataclass(frozen=True)
class GateJob:
    job_id: str
    status: str
    bucket: str


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _fingerprint(data: object) -> str:
    return _digest(json.dumps(data, sort_keys=True, separators=(",", ":")).encode("utf-8"))


def _safe_run_id(run_id: str) -> bool:
    return (
        bool(run_id.strip())
        and _valid_run_id(run_id)
        and not any(ord(char) < 32 for char in run_id)
    )


def _compare_reference(root: Path, compare: str) -> str:
    """Resolve a redundant legacy comparison reference for the conflict check."""
    try:
        directory = run_dir(root, resolve_run_id(root, compare))
        resolved = directory.resolve()
        if resolved.parent == directory.parent.resolve():
            return resolved.name
    except (ConfigError, OSError, RuntimeError):
        pass
    return compare


def _baseline_dir(
    root: Path,
    current_id: str,
    config: GateConfig,
    baseline: str | None,
    compare: str | None,
) -> Path | None:
    preferred = baseline or os.environ.get("SOLOUVM_BASELINE_RUN") or config.baseline
    run_id = preferred or compare
    if not run_id:
        return None
    if not _safe_run_id(run_id):
        raise ConfigError(f"invalid baseline run ID {run_id!r}", code="BASELINE_INVALID")
    directory = run_dir(root, run_id)
    if directory.is_symlink() or (directory.exists() and not directory.is_dir()):
        raise ConfigError(
            f"baseline {run_id!r} must name a real run directory", code="BASELINE_INVALID"
        )
    if preferred and compare and _compare_reference(root, compare) != run_id:
        raise ConfigError(
            f"--compare {compare!r} conflicts with baseline {run_id!r}", code="ARG_CONFLICT"
        )
    if run_id == current_id:
        raise ConfigError(f"baseline {run_id!r} is the current run", code="BASELINE_SAME_RUN")
    if not directory.is_dir():
        raise ConfigError(f"baseline {run_id!r} not found", code="BASELINE_NOT_FOUND")
    return directory


def _load_results(directory: Path, plan: Plan) -> tuple[dict, str]:
    path = directory / "results.json"
    try:
        raw = path.read_bytes()
        payload = validate_results_payload(json.loads(raw.decode("utf-8")), path=path)
    except FileNotFoundError as exc:
        raise RecordError(f"results file {path} not found", code="RUN_NOT_FOUND") from exc
    except (OSError, ValueError) as exc:
        raise RecordError(f"cannot load results file {path}: {exc}") from exc
    if payload.get("run_id") != directory.name or plan.run_id != directory.name:
        raise RecordError(f"run {directory.name}: run ID disagrees with plan or results")
    if not plan.legacy and payload.get("simulator") != plan.simulator:
        raise RecordError(f"run {plan.run_id}: plan and results disagree on simulator")
    return {
        **payload,
        **run_identity(directory.parent.parent.parent, plan),
        "sim_builtin": plan.sim_builtin,
    }, _digest(raw)


def _attempt_rank(result: dict) -> tuple[bool, int]:
    chosen = result.get("chosen_try")
    if chosen is not None:
        return True, chosen
    attempts = result.get("attempts") or []
    last = attempts[-1].get("try") if attempts else None
    return False, last if type(last) is int else 0


def _collect_jobs(plan: Plan, results: dict, mode: str) -> tuple[dict[JobKey, GateJob], int]:
    planned = {job.job_id: job for job in plan.jobs}
    field = "judged_status" if mode == "judged" else "status"
    jobs: dict[JobKey, GateJob] = {}
    ranks: dict[JobKey, tuple[bool, int]] = {}
    duplicates = 0
    for result in results["jobs"]:
        job_id = result.get("job_id")
        job = planned.get(job_id) if isinstance(job_id, str) else None
        if (
            job is None
            or result.get("case") != job.case
            or type(result.get("seed")) is not int
            or result["seed"] != job.seed
        ):
            raise RecordError(f"run {plan.run_id}: result {job_id!r} does not match plan")
        status = result.get(field)
        if not isinstance(status, str) or not status.strip():
            raise RecordError(
                f"run {plan.run_id}: job {job_id!r} is missing a valid {field}",
                hint="the recorded results do not support judged mode"
                if mode == "judged"
                else None,
            )
        key = job.case, job.build, job.seed
        rank = _attempt_rank(result)
        if key in jobs:
            duplicates += 1
            if rank < ranks[key]:
                continue
        bucket = _STATUS_BUCKETS.get(status, "other")
        if mode == "judged" and bucket == "xfail":
            bucket = "design"
        jobs[key] = GateJob(job.job_id, status, bucket)
        ranks[key] = rank
    return jobs, duplicates


def _pair_jobs(
    current: dict[JobKey, GateJob], baseline: dict[JobKey, GateJob]
) -> tuple[dict[JobKey, str | None], set[JobKey], int]:
    pairs: dict[JobKey, str | None] = {
        key: baseline[key].bucket for key in current.keys() & baseline.keys()
    }
    missing = baseline.keys() - pairs.keys()
    groups: dict[tuple[str, str], list[JobKey]] = defaultdict(list)
    for key in missing:
        groups[key[:2]].append(key)
    fallback_jobs = 0
    for key in sorted(current.keys() - pairs.keys()):
        group = groups.pop(key[:2], None)
        if group:
            buckets = {baseline[item].bucket for item in group}
            if "design" in buckets:
                pairs[key] = "design"
            else:
                pairs[key] = "pass" if buckets <= _PASSING else None
            missing.difference_update(group)
            fallback_jobs += 1
    return pairs, missing, fallback_jobs


def _migration(previous: str | None, current: str) -> str | None:
    if current == "design":
        if previous in _PASSING:
            return "new_design_fail"
        return "still_failing" if previous == "design" else "unbaselined"
    if previous in _PASSING:
        if current == "incomplete":
            return "regressed_to_incomplete"
        if current in {"env", "other"}:
            return "regressed_to_env"
        if previous == "pass" and current == "xfail":
            return "newly_xfailed"
    return None


def _warning(warnings: list[dict], code: str, message: str) -> None:
    warnings.append({"code": code, "message": message})


def _evaluate(
    name: str,
    config: GateConfig,
    current: dict[JobKey, GateJob],
    baseline: dict[JobKey, GateJob],
    baseline_id: str | None,
    duplicates: int,
    warnings: list[dict],
) -> dict:
    pairs, missing, fallbacks = _pair_jobs(current, baseline)
    if baseline_id is not None and not pairs:
        _warning(warnings, "GATE_NO_COMMON_JOBS", f"no jobs pair with baseline {baseline_id!r}")

    counts = dict.fromkeys(BUCKETS, 0)
    buckets: dict[str, list[str]] = defaultdict(list)
    migrations: dict[str, list[str]] = {
        key: []
        for key in (
            "new_design_fail",
            "unbaselined",
            "still_failing",
            "regressed_to_incomplete",
            "regressed_to_env",
            "newly_xfailed",
        )
    }
    for key, job in sorted(current.items()):
        counts[job.bucket] += 1
        buckets[job.bucket].append(job.job_id)
        migration = _migration(pairs.get(key), job.bucket)
        if migration is not None:
            migrations[migration].append(job.job_id)

    triggers = []
    if baseline_id is None:
        if config.on_missing_baseline == "fail":
            triggers.append(
                {
                    "rule": "missing_baseline",
                    "actual": 0,
                    "limit": None,
                    "baseline": None,
                    "jobs": [],
                }
            )
        else:
            _warning(warnings, "BASELINE_MISSING", "no baseline run ID was supplied")
    by_rule = {
        "max_new_design_fail": migrations["new_design_fail"],
        "max_unbaselined_design_fail": migrations["unbaselined"],
        "max_incomplete": buckets["incomplete"],
        "max_env_fail": buckets["env"] + buckets["other"],
        "max_new_incomplete": migrations["regressed_to_incomplete"],
        "max_new_env_fail": migrations["regressed_to_env"],
        "max_missing_baseline_jobs": [baseline[key].job_id for key in sorted(missing)],
        "max_xfail": buckets["xfail"],
    }
    for rule, jobs in by_rule.items():
        limit = getattr(config, rule)
        if limit is not None and len(jobs) > limit:
            triggers.append(
                {
                    "rule": rule,
                    "actual": len(jobs),
                    "limit": limit,
                    "baseline": baseline_id,
                    "jobs": jobs,
                }
            )

    return {
        "name": name,
        "status": _gate_status(triggers, warnings),
        "compare_mode": config.compare_mode,
        "baseline_run_id": baseline_id,
        "baseline_status": "ok" if baseline_id is not None else "missing",
        "scope": {
            "current_jobs": len(current),
            "baseline_jobs": len(baseline),
            "common_jobs": len(pairs),
            "missing_from_current_jobs": len(missing),
            "added_in_current_jobs": len(current) - len(pairs),
            "duplicates": duplicates,
            "fallback_jobs": fallbacks,
        },
        "counts": counts,
        "triggers": triggers,
        "migrations": migrations,
    }


def _gate_status(triggers: list[dict], warnings: list[dict]) -> str:
    if triggers:
        return "fail"
    return "warn" if warnings else "pass"


def _snapshot_record(
    gate: dict,
    current: dict[JobKey, GateJob],
    run_id: str,
    config: GateConfig,
    results_sha256: str,
    baseline_sha256: str | None,
) -> dict:
    policy = {key: value for key, value in asdict(config).items() if key.startswith("max_")}
    if config.max_unverified_build_reuse is None:
        policy.pop("max_unverified_build_reuse")
    policy["on_missing_baseline"] = config.on_missing_baseline
    record = {
        "schema_version": _SNAPSHOT_SCHEMA,
        "run_id": run_id,
        "name": gate["name"],
        "baseline_run_id": gate["baseline_run_id"],
        "compare_mode": gate["compare_mode"],
        "thresholds_sha256": _fingerprint(policy),
        "results_sha256": results_sha256,
        "baseline_results_sha256": baseline_sha256,
        "status": gate["status"],
        "triggers": gate["triggers"],
        "counts": gate["counts"],
        "scope": gate["scope"],
        "jobs": [
            {"case": case, "build": build, "seed": seed, **asdict(job)}
            for (case, build, seed), job in sorted(current.items())
        ],
    }
    return {**record, "snapshot_sha256": _fingerprint(record)}


def _install_snapshot(path: Path, record: dict) -> None:
    path.parent.mkdir(exist_ok=True)
    if path.parent.is_symlink():
        raise OSError(f"snapshot directory {path.parent} is a symbolic link")
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(render_json(record).encode("utf-8"))
            stream.flush()
            os.fsync(stream.fileno())
        with contextlib.suppress(FileExistsError):
            os.link(tmp, path)
    finally:
        os.unlink(tmp)


def _valid_fingerprint(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(char in "0123456789abcdef" for char in value)
    )


def _read_snapshot(path: Path, current: dict) -> dict:
    if path.is_symlink() or path.parent.is_symlink():
        raise ValueError("snapshot is a symbolic link")
    record = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(record, dict):
        raise TypeError("snapshot must be an object")
    checksum = record.pop("snapshot_sha256", None)
    if (
        record.keys() != current.keys() - {"snapshot_sha256"}
        or type(record["schema_version"]) is not int
        or record["schema_version"] != _SNAPSHOT_SCHEMA
        or record["run_id"] != current["run_id"]
        or record["name"] != current["name"]
        or record["status"] not in ("pass", "fail", "warn")
        or record["compare_mode"] not in ("status", "judged")
        or not isinstance(record["triggers"], list)
        or not isinstance(record["counts"], dict)
        or record["counts"].keys() != set(BUCKETS)
        or not all(type(count) is int and count >= 0 for count in record["counts"].values())
        or not isinstance(record["scope"], dict)
        or record["scope"].keys() != current["scope"].keys()
        or not all(type(count) is int and count >= 0 for count in record["scope"].values())
        or not isinstance(record["jobs"], list)
        or len(record["jobs"]) != record["scope"]["current_jobs"]
        or sum(record["counts"].values()) != len(record["jobs"])
        or not _valid_fingerprint(record["thresholds_sha256"])
        or not _valid_fingerprint(record["results_sha256"])
        or (
            record["baseline_results_sha256"] is not None
            and not _valid_fingerprint(record["baseline_results_sha256"])
        )
        or checksum != _fingerprint(record)
    ):
        raise ValueError("invalid snapshot schema or fingerprint")
    for job in record["jobs"]:
        if (
            not isinstance(job, dict)
            or not all(
                isinstance(job.get(key), str) for key in ("case", "build", "job_id", "status")
            )
            or type(job.get("seed")) is not int
            or job.get("bucket") not in BUCKETS
        ):
            raise ValueError("invalid snapshot job")
    return record


def _revision_diff(initial: dict, current: dict) -> dict:
    for field, reason in (
        ("baseline_run_id", "baseline_changed"),
        ("compare_mode", "compare_mode_changed"),
        ("thresholds_sha256", "thresholds_changed"),
    ):
        if initial[field] != current[field]:
            return {"status": "incomparable", "reason": reason}

    before = {(job["case"], job["build"], job["seed"]): job for job in initial["jobs"]}
    after = {(job["case"], job["build"], job["seed"]): job for job in current["jobs"]}
    return {
        "status": "comparable",
        "results_changed": initial["results_sha256"] != current["results_sha256"],
        "baseline_results_changed": initial["baseline_results_sha256"]
        != current["baseline_results_sha256"],
        "status_changed": initial["status"] != current["status"],
        "triggers_changed": initial["triggers"] != current["triggers"],
        "counts_delta": {key: current["counts"][key] - initial["counts"][key] for key in BUCKETS},
        "jobs": [
            {"initial": before.get(key), "current": after.get(key)}
            for key in sorted(before.keys() | after.keys())
            if before.get(key) != after.get(key)
        ],
    }


def _revise(
    directory: Path, record: dict, finalized: bool, warnings: list[dict]
) -> tuple[dict, dict]:
    path = directory / "gates" / f"{record['name']}.initial.json"
    revisions: dict = {"initial_status": None, "initial_triggers": None, "diff_from_initial": None}
    snapshot = {"path": str(path), "status": "unavailable"}
    if directory.is_symlink() or path.parent.is_symlink():
        _warning(
            warnings, "GATE_DIR_READONLY", f"snapshot path uses a symbolic link: {path.parent}"
        )
        return snapshot, revisions
    try:
        if finalized and not path.exists() and not path.is_symlink():
            _install_snapshot(path, record)
    except OSError as exc:
        _warning(warnings, "GATE_DIR_READONLY", f"cannot create initial gate snapshot: {exc}")
        return snapshot, revisions
    try:
        initial = _read_snapshot(path, record)
        diff = _revision_diff(initial, record)
    except FileNotFoundError:
        return snapshot, revisions
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        snapshot["status"] = "corrupt"
        revisions["diff_from_initial"] = {"status": "incomparable", "reason": "snapshot_corrupt"}
        return snapshot, revisions
    snapshot["status"] = "available"
    revisions.update(
        initial_status=initial["status"],
        initial_triggers=initial["triggers"],
        diff_from_initial=diff,
    )
    return snapshot, revisions


def gate_report(
    config: Config,
    current_id: str,
    plan: Plan,
    name: str,
    *,
    baseline: str | None = None,
    compare: str | None = None,
) -> dict:
    """Read local run artifacts, evaluate a gate and attach its immutable revision."""
    if name not in config.gates:
        available = ", ".join(sorted(config.gates)) or "(none)"
        raise ConfigError(f"unknown gate {name!r}; available gates: {available}")
    policy = config.gates[name]
    directory = run_dir(config.root, current_id)
    baseline_dir = _baseline_dir(config.root, current_id, policy, baseline, compare)
    if baseline_dir is None and policy.on_missing_baseline == "error":
        raise ConfigError("no baseline run ID was supplied", code="BASELINE_MISSING")
    payload, results_sha256 = _load_results(directory, plan)
    current, duplicates = _collect_jobs(plan, payload, policy.compare_mode)

    warnings: list[dict] = []
    previous: dict[JobKey, GateJob] = {}
    baseline_sha256 = None
    if baseline_dir is not None:
        try:
            previous_plan = read_plan(baseline_dir / "plan.json")
            previous_payload, baseline_sha256 = _load_results(baseline_dir, previous_plan)
            previous, previous_duplicates = _collect_jobs(
                previous_plan, previous_payload, policy.compare_mode
            )
        except (ConfigError, RecordError) as exc:
            raise RecordError(
                f"baseline {baseline_dir.name!r}: {exc.message}",
                code="BASELINE_CORRUPT",
                hint=exc.hint,
            ) from exc
        previous_origin = run_provenance(baseline_dir)
        if previous_origin is None or not previous_payload.get("simulator"):
            raise RecordError(
                f"baseline {baseline_dir.name!r}: "
                "missing project, project_root or simulator metadata",
                code="BASELINE_CORRUPT",
            )
        duplicates += previous_duplicates
        project, root = run_provenance(directory) or (config.project, str(config.root.resolve()))
        baseline_project, baseline_root = previous_origin
        if project != baseline_project:
            raise ConfigError(
                f"baseline project {baseline_project!r} differs from current project {project!r}",
                code="BASELINE_PROJECT_MISMATCH",
            )
        if not payload.get("simulator") or (
            payload["simulator"] != previous_payload["simulator"]
            or (
                plan.sim_builtin
                and previous_plan.sim_builtin
                and plan.sim_builtin != previous_plan.sim_builtin
            )
        ):
            raise ConfigError(
                f"baseline simulator {previous_payload['simulator']!r} differs from "
                f"current simulator {payload.get('simulator')!r}",
                code="BASELINE_SIM_MISMATCH",
            )
        if root != baseline_root:
            _warning(
                warnings,
                "GATE_ROOT_MISMATCH",
                f"baseline project root {baseline_root!r} differs from current root {root!r}",
            )

    finalized = (
        payload.get("partial") is False
        and _parse_iso(payload.get("judged_at")) is not None
        and not run_is_active(directory)
    )
    if not finalized:
        _warning(warnings, "GATE_RUN_NOT_FINAL", f"run {current_id!r} is not finalized")
    gate = _evaluate(
        name,
        policy,
        current,
        previous,
        baseline_dir.name if baseline_dir is not None else None,
        duplicates,
        warnings,
    )
    if payload.get("build_reused_unverified"):
        reasons = payload.get("build_reuse_warnings") or ["build_reused_unverified=true"]
        for reason in reasons:
            _warning(warnings, "BUILD_REUSED_UNVERIFIED", reason)
        limit = policy.max_unverified_build_reuse
        if limit is not None and limit < 1:
            gate["triggers"].append(
                {
                    "rule": "max_unverified_build_reuse",
                    "actual": 1,
                    "limit": limit,
                    "baseline": gate["baseline_run_id"],
                    "jobs": [],
                }
            )
        gate["status"] = _gate_status(gate["triggers"], warnings)
    record = _snapshot_record(gate, current, current_id, policy, results_sha256, baseline_sha256)
    gate["snapshot"], gate["revisions"] = _revise(directory, record, finalized, warnings)
    gate["status"] = _gate_status(gate["triggers"], warnings)
    return {**payload, "gate": gate, "warnings": warnings}


def gate_summary(payload: dict) -> list[str]:
    gate = payload.get("gate")
    if not isinstance(gate, dict):
        return []
    return [
        f"Gate {gate['name']}: {gate['status']}",
        f"Baseline: {gate['baseline_run_id'] or '-'} ({gate['baseline_status']})",
        f"Compare mode: {gate['compare_mode']}",
        *(
            f"{label}: {json.dumps(gate[key], ensure_ascii=False)}"
            for label, key in (
                ("Counts", "counts"),
                ("Scope", "scope"),
                ("Triggers", "triggers"),
                ("Migrations", "migrations"),
                ("Snapshot", "snapshot"),
                ("Revisions", "revisions"),
            )
        ),
        *(f"{warning['code']}: {warning['message']}" for warning in payload.get("warnings", [])),
    ]
