"""Testplan: feature -> case mapping declared in a project-root ``testplan.py`` (K-10).

A testplan lists ``Testpoint`` entries.  A testpoint without cases is a legal
state and counts as a gap; every case may declare the features it covers via
``Case(features=[...])``.  ``solouvm plan`` / ``solouvm report`` append feature
tables; ``solouvm validate`` checks both directions of the mapping.
"""

from __future__ import annotations

import ast
import contextlib
import re
import runpy
import sys
import traceback
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from difflib import get_close_matches
from pathlib import Path

from solouvm.errors import ConfigError
from solouvm.model import Case
from solouvm.ui import format_table

TESTPLAN_FILE_NAME = "testplan.py"

_NAME = re.compile(r"[A-Za-z0-9_.-]+", re.ASCII)

__all__ = [
    "TESTPLAN_FILE_NAME",
    "Testplan",
    "Testpoint",
    "load_testplan",
    "plan_testplan_data",
    "render_plan_testplan",
    "render_report_testplan",
    "report_testplan_data",
    "testplan_path",
]


def _normalize_tests(owner: str, value: object) -> tuple[str, ...]:
    if (
        isinstance(value, str)
        or not isinstance(value, (list, tuple))
        or not all(
            isinstance(item, str) and _NAME.fullmatch(item)
            for item in value
        )
    ):
        raise ConfigError(
            f"{owner}: field 'tests' must be a sequence of case names, got {value!r}",
            code="CFG_INVALID",
        )
    return tuple(dict.fromkeys(value))


@dataclass
class Testpoint:
    """One functional point and the cases that exercise it."""

    # pytest 会按名字把以 Test 开头的类当测试类收集；这里只是数据模型
    __test__ = False

    name: str
    stage: str = ""
    desc: str = ""
    tests: list[str] | tuple[str, ...] = ()
    line: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name):
            raise ConfigError(
                "testpoint name must be letters, digits, '_', '-', '.', "
                f"got {self.name!r}",
                code="CFG_INVALID",
            )
        if not isinstance(self.stage, str):
            raise ConfigError(
                f"{self.owner}: field 'stage' must be a str, got {self.stage!r}",
                code="CFG_INVALID",
            )
        if not isinstance(self.desc, str):
            raise ConfigError(
                f"{self.owner}: field 'desc' must be a str, got {self.desc!r}",
                code="CFG_INVALID",
            )
        self.tests = _normalize_tests(self.owner, self.tests)

    @property
    def owner(self) -> str:
        return f"testpoint {self.name!r}"


@dataclass
class Testplan:
    """Ordered testpoints loaded from ``testplan.py``."""

    testpoints: tuple[Testpoint, ...] = ()
    path: Path | None = None

    def __post_init__(self) -> None:
        if isinstance(self.testpoints, (str, bytes)) or not isinstance(
            self.testpoints, (list, tuple)
        ):
            raise ConfigError(
                f"TESTPLAN must be a list or tuple of Testpoint, got {self.testpoints!r}",
                code="CFG_INVALID",
                file=self.path,
            )
        points: list[Testpoint] = []
        for item in self.testpoints:
            if not isinstance(item, Testpoint):
                raise ConfigError(
                    f"TESTPLAN items must be Testpoint, got {type(item).__name__}",
                    code="CFG_INVALID",
                    file=self.path,
                )
            points.append(item)
        seen: dict[str, Testpoint] = {}
        for point in points:
            first = seen.get(point.name)
            if first is not None:
                where = f" (first defined at line {first.line})" if first.line else ""
                raise ConfigError(
                    f"duplicate testpoint name {point.name!r}{where}",
                    code="CFG_INVALID",
                    file=self.path,
                    line=point.line,
                )
            seen[point.name] = point
        self.testpoints = tuple(points)

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(point.name for point in self.testpoints)

    def unknown_tests(self, case_names: Iterable[str]) -> list[tuple[Testpoint, str]]:
        known = set(case_names)
        return [
            (point, test)
            for point in self.testpoints
            for test in point.tests
            if test not in known
        ]

    def undeclared_features(self, cases: Iterable[Case]) -> list[tuple[Case, str]]:
        declared = set(self.names)
        return [
            (case, feature)
            for case in cases
            for feature in case.features
            if feature not in declared
        ]

    def check_cases(self, cases: Iterable[Case]) -> None:
        """Raise ``CFG_INVALID`` when tests or features reference unknown names."""
        materialized = list(cases)
        unknown = self.unknown_tests(case.name for case in materialized)
        if unknown:
            point, test = unknown[0]
            hint = _did_you_mean(test, [case.name for case in materialized])
            raise ConfigError(
                f"testpoint {point.name!r} references unknown case {test!r}",
                code="CFG_INVALID",
                file=self.path,
                line=point.line,
                hint=hint,
            )
        undeclared = self.undeclared_features(materialized)
        if undeclared:
            case, feature = undeclared[0]
            hint = _did_you_mean(feature, list(self.names))
            raise ConfigError(
                f"case {case.name!r} declares feature {feature!r} "
                "that is not declared in testplan.py",
                code="CFG_INVALID",
                file=self.path,
                hint=hint,
            )


def _did_you_mean(value: str, choices: Sequence[str]) -> str | None:
    matches = get_close_matches(value, list(choices), n=1)
    return f"did you mean {matches[0]!r}?" if matches else None


def testplan_path(root: str | Path) -> Path:
    return Path(root) / TESTPLAN_FILE_NAME


def _testpoint_lines(source: str) -> dict[str, list[int]]:
    lines: dict[str, list[int]] = {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return lines
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and (
            (isinstance(node.func, ast.Name) and node.func.id == "Testpoint")
            or (isinstance(node.func, ast.Attribute) and node.func.attr == "Testpoint")
        )
    ]
    calls.sort(key=lambda node: (node.lineno, node.col_offset))
    for call in calls:
        name: str | None = None
        for kw in call.keywords:
            if (
                kw.arg == "name"
                and isinstance(kw.value, ast.Constant)
                and isinstance(kw.value.value, str)
            ):
                name = kw.value.value
        if (
            name is None
            and call.args
            and isinstance(call.args[0], ast.Constant)
            and isinstance(call.args[0].value, str)
        ):
            name = call.args[0].value
        if name is not None:
            lines.setdefault(name, []).append(call.lineno)
    return lines


def _user_line(exc: BaseException, path: Path) -> int | None:
    resolved = path.resolve()
    if (
        isinstance(exc, SyntaxError)
        and exc.lineno
        and exc.filename
        and (exc.filename == str(path) or Path(exc.filename).resolve() == resolved)
    ):
        return exc.lineno
    line = None
    for frame in traceback.extract_tb(exc.__traceback__):
        if frame.filename == str(path) or Path(frame.filename).resolve() == resolved:
            line = frame.lineno
    return line


def _load_testpoints(path: Path) -> tuple[Testpoint, ...]:
    try:
        source = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigError(
            f"cannot read {path.name}: {exc}",
            code="CFG_LOAD_FAILED",
            file=path,
        ) from exc

    extra_paths: list[str] = [str(path.parent)]
    for entry in reversed(extra_paths):
        sys.path.insert(0, entry)
    try:
        namespace = runpy.run_path(str(path), run_name="__solouvm_testplan__")
    except ConfigError as exc:
        if exc.file is None:
            exc.file = str(path)
            if exc.line is None:
                exc.line = _user_line(exc, path)
        raise
    except BaseException as exc:
        if isinstance(exc, KeyboardInterrupt):
            raise
        last = traceback.format_exception_only(type(exc), exc)[-1].strip()
        raise ConfigError(
            f"{path.name} raised an exception: {last}",
            code="CFG_LOAD_FAILED",
            file=path,
            line=_user_line(exc, path),
        ) from exc
    finally:
        for entry in extra_paths:
            with contextlib.suppress(ValueError):
                sys.path.remove(entry)

    raw = namespace.get("TESTPLAN")
    if raw is None:
        raise ConfigError(
            f"{path.name} must define TESTPLAN = [Testpoint(...), ...]",
            code="CFG_LOAD_FAILED",
            file=path,
        )
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)):
        raise ConfigError(
            f"{path.name}: TESTPLAN must be a list or tuple, "
            f"got {type(raw).__name__}",
            code="CFG_INVALID",
            file=path,
        )
    points = list(raw)

    line_map = _testpoint_lines(source)
    for point in points:
        if isinstance(point, Testpoint):
            hits = line_map.get(point.name)
            if hits:
                point.line = hits.pop(0)
    return tuple(points)


def load_testplan(
    root: str | Path,
    *,
    cases: Iterable[Case] | None = None,
) -> Testplan | None:
    """Load ``<root>/testplan.py``; return ``None`` when the file does not exist.

    When ``cases`` is given, the mapping is validated in both directions and a
    ``CFG_INVALID`` error is raised on the first dangling reference.
    """
    path = testplan_path(root)
    if not path.is_file():
        return None
    testplan = Testplan(testpoints=_load_testpoints(path), path=path)
    if cases is not None:
        testplan.check_cases(cases)
    return testplan


# ---------------------------------------------------------------- summaries


def _case_of(job: object) -> str | None:
    value = job.get("case") if isinstance(job, Mapping) else getattr(job, "case", None)
    return value if isinstance(value, str) and value else None


def _feature_status(point: Testpoint) -> str:
    return "covered" if point.tests else "gap"


def plan_testplan_data(
    testplan: Testplan,
    jobs: Iterable[object],
) -> dict[str, object]:
    """Summarize ``testplan`` against the jobs of a ``solouvm plan`` preview."""
    counts: Counter[str] = Counter()
    for job in jobs:
        name = _case_of(job)
        if name is not None:
            counts[name] += 1
    features = [
        {
            "name": point.name,
            "stage": point.stage,
            "desc": point.desc,
            "cases": list(point.tests),
            "jobs": sum(counts[test] for test in point.tests),
            "status": _feature_status(point),
        }
        for point in testplan.testpoints
    ]
    return {
        "features": features,
        "summary": {
            "features": len(features),
            "gaps": sum(1 for feature in features if feature["status"] == "gap"),
        },
    }


def report_testplan_data(
    testplan: Testplan,
    payload: Mapping[str, object],
) -> dict[str, object]:
    """Summarize ``testplan`` against the jobs of a ``results.json`` payload."""
    from solouvm.report.json import PASS_STATUSES

    raw_jobs = payload.get("jobs")
    jobs = (
        [
            job
            for job in raw_jobs
            if isinstance(job, dict) and isinstance(job.get("case"), str)
        ]
        if isinstance(raw_jobs, list)
        else []
    )
    features: list[dict[str, object]] = []
    total_jobs = 0
    total_passed = 0
    for point in testplan.testpoints:
        tests = set(point.tests)
        matched = [job for job in jobs if job.get("case") in tests]
        passed = sum(1 for job in matched if str(job.get("status", "")) in PASS_STATUSES)
        rate = round(passed / len(matched), 4) if matched else None
        total_jobs += len(matched)
        total_passed += passed
        features.append(
            {
                "name": point.name,
                "stage": point.stage,
                "desc": point.desc,
                "cases": list(point.tests),
                "jobs": len(matched),
                "passed": passed,
                "pass_rate": rate,
                "status": _feature_status(point),
            }
        )
    overall = round(total_passed / total_jobs, 4) if total_jobs else None
    return {
        "features": features,
        "summary": {
            "features": len(features),
            "gaps": sum(1 for feature in features if feature["status"] == "gap"),
            "jobs": total_jobs,
            "passed": total_passed,
            "pass_rate": overall,
        },
    }


def _rate_text(value: object) -> str:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "-"
    return f"{100.0 * float(value):.1f}%"


def _features_of(data: Mapping[str, object]) -> list[dict[str, object]]:
    raw = data.get("features")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def _summary_of(data: Mapping[str, object]) -> Mapping[str, object]:
    raw = data.get("summary")
    return raw if isinstance(raw, dict) else {}


def _cases_text(feature: Mapping[str, object]) -> str:
    raw = feature.get("cases")
    if not isinstance(raw, (list, tuple)):
        return "-"
    names = [str(item) for item in raw]
    return ",".join(names) or "-"


def render_plan_testplan(data: Mapping[str, object]) -> str:
    """Render the ``plan`` feature table (without a trailing blank line)."""
    features = _features_of(data)
    rows = [
        [
            str(feature.get("name", "")),
            str(feature.get("stage") or "-"),
            _cases_text(feature),
            str(feature.get("jobs", 0)),
            str(feature.get("status", "")),
        ]
        for feature in features
    ]
    summary = _summary_of(data)
    return "\n".join(
        [
            "Testplan:",
            format_table(
                ["FEATURE", "STAGE", "CASES", "JOBS", "STATUS"],
                rows,
                right_align=[False, False, False, True, False],
            ),
            f"[info] {summary.get('features', len(features))} features, "
            f"{summary.get('gaps', 0)} gaps",
        ]
    )


def render_report_testplan(data: Mapping[str, object]) -> str:
    """Render the ``report`` feature table (without a trailing blank line)."""
    features = _features_of(data)
    rows = [
        [
            str(feature.get("name", "")),
            _cases_text(feature),
            str(feature.get("jobs", 0)),
            str(feature.get("passed", 0)),
            _rate_text(feature.get("pass_rate")),
        ]
        for feature in features
    ]
    return "\n".join(
        [
            "Testplan:",
            format_table(
                ["FEATURE", "CASES", "JOBS", "PASSED", "PASS_RATE"],
                rows,
                right_align=[False, False, True, True, True],
            ),
        ]
    )

