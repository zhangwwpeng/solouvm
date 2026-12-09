"""Project recorded jobs into failure groups, filter values and offline details."""

from __future__ import annotations

import re
import shlex
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from solouvm.model import Job, Plan
from solouvm.report.json import PASS_STATUSES

JobRow = tuple[int, dict[str, object]]
GroupKey = tuple[str, ...]


@dataclass(frozen=True)
class HtmlContext:
    run_id: str
    plan: Plan


@dataclass(frozen=True)
class JobFilters:
    case: str | None = None
    seed: int | str | None = None
    environment: str | None = None
    known: str | None = None


@dataclass(frozen=True)
class FailureGroup:
    key: GroupKey
    total: int
    members: list[JobRow]


def _decimal_seed(value: object) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        try:
            return int(value, 10)
        except ValueError:
            return None
    return None


def job_category(job: dict[str, object]) -> str:
    fallback = "environment" if job.get("status") == "error" else "unknown"
    return str(job.get("category") or fallback)


def known_bugs(job: dict[str, object]) -> tuple[str, ...]:
    known = job.get("known")
    if isinstance(known, list):
        return tuple(dict.fromkeys(value for value in known if isinstance(value, str) and value))
    return ()


def job_filter_values(job: dict[str, object]) -> dict[str, tuple[str, ...]]:
    """Return matching option values for each dimension, suitable for HTML data attributes."""
    seed = _decimal_seed(job.get("seed"))
    bugs = known_bugs(job)
    return {
        "case": (str(job.get("case") or ""),),
        "seed": (str(seed),) if seed is not None else (),
        "environment": ("only",) if job_category(job) == "environment" else ("exclude",),
        "known": ("has", *(f"ref:{bug}" for bug in bugs)) if bugs else ("none",),
    }


def matches_job(job: dict[str, object], filters: JobFilters) -> bool:
    """Match an exact case, decimal seed, environment mode and known-bug mode or ``ref:``."""
    seed = _decimal_seed(filters.seed)
    if filters.seed is not None and seed is None:
        return False
    values = job_filter_values(job)
    selected = {
        "case": filters.case,
        "seed": None if seed is None else str(seed),
        "environment": filters.environment,
        "known": filters.known,
    }
    return all(value is None or value in values[field] for field, value in selected.items())


def signature_text(job: dict[str, object]) -> str:
    signature = job.get("signature")
    return str(signature.get("text") or "") if isinstance(signature, dict) else ""


def _group_key(job: dict[str, object], status: str) -> GroupKey:
    signature = job.get("signature")
    if isinstance(signature, dict) and signature.get("id"):
        return ("signature", str(signature["id"]))
    return ("unsigned", job_category(job), status)


def _positive_int(value: object) -> bool:
    return type(value) is int and value > 0


def _attempt_numbers(job: dict[str, object], *, wave: bool) -> list[int]:
    attempts = job.get("attempts")
    if isinstance(attempts, list):
        return [
            attempt["try"]
            for attempt in attempts
            if isinstance(attempt, dict)
            and bool(attempt.get("wave")) == wave
            and _positive_int(attempt.get("try"))
        ]
    return []


def selected_attempt(job: dict[str, object]) -> tuple[int | None, bool]:
    """Return the attempt number and whether the result records it as the judged attempt."""
    attempts = _attempt_numbers(job, wave=False)
    chosen = job.get("chosen_try")
    if _positive_int(chosen) and (chosen in attempts or not job.get("attempts")):
        return chosen, True
    return max(attempts, default=None), False


def _member_order(row: JobRow) -> tuple[int, str, bool, int, str]:
    _, job = row
    first_error = job.get("first_error")
    line = first_error.get("line") if isinstance(first_error, dict) else None
    attempt, judged = selected_attempt(job)
    has_attempt = attempt is not None or bool(job.get("attempts"))
    priority = 2 if judged and _positive_int(line) else int(has_attempt)
    seed = _decimal_seed(job.get("seed"))
    return (
        -priority,
        str(job.get("case") or ""),
        seed is None,
        seed or 0,
        str(job.get("job_id") or ""),
    )


def group_failures(
    jobs: Sequence[dict[str, object]],
    filters: JobFilters | None = None,
) -> list[FailureGroup]:
    groups: dict[GroupKey, list[JobRow]] = defaultdict(list)
    for index, job in enumerate(jobs, start=1):
        status = str(job.get("status") or "")
        if status not in PASS_STATUSES:
            groups[_group_key(job, status)].append((index, job))
    visible: list[FailureGroup] = []
    for key, members in groups.items():
        matches = [row for row in members if filters is None or matches_job(row[1], filters)]
        if matches:
            visible.append(FailureGroup(key, len(members), sorted(matches, key=_member_order)))
    return sorted(visible, key=lambda group: (-len(group.members), group.key))


def planned_jobs(run_id: str, context: HtmlContext | None) -> dict[str, Job]:
    if context is None or context.run_id != run_id or context.plan.run_id != run_id:
        return {}
    return {job.job_id: job for job in context.plan.jobs}


def _valid_segment(value: object) -> bool:
    return (
        isinstance(value, str)
        and value not in ("", ".", "..")
        and "/" not in value
        and "\\" not in value
        and value.isprintable()
    )


def job_commands(
    run_id: str,
    job: dict[str, object],
    *,
    legacy: bool = False,
) -> list[tuple[str, str]]:
    """Build commands from fixed argv templates only. Recorded command text is untrusted."""
    job_id = job.get("job_id")
    if (
        not _valid_segment(run_id)
        or run_id.startswith(".")
        or run_id == "latest"
        or not isinstance(job_id, str)
        or not _valid_segment(job_id)
    ):
        return []
    run_arg = f"--run={run_id}"
    attempt, _ = selected_attempt(job)
    commands: list[tuple[str, str]] = []
    if attempt is not None:
        commands.append(
            (
                "Log",
                shlex.join(["solouvm", "log", run_arg, "--try", str(attempt), "--", job_id]),
            )
        )
    wave_attempt = max(_attempt_numbers(job, wave=True), default=attempt)
    if wave_attempt is not None:
        commands.append(
            (
                "Wave (replace SIGNAL)",
                shlex.join(
                    [
                        "solouvm",
                        "wave",
                        run_arg,
                        "--try",
                        str(wave_attempt),
                        "--signals",
                        "SIGNAL",
                        "--",
                        job_id,
                    ]
                ),
            )
        )
    if not legacy and str(job.get("status") or "") not in PASS_STATUSES:
        commands.append(
            (
                "Rerun failed jobs with waves",
                shlex.join(["solouvm", "rerun", run_arg, "--failed", "--wave"]),
            )
        )
    return commands
