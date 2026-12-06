"""Testplan: feature -> case mapping declared in a project-root ``testplan.py`` (K-10).

A testplan lists ``Testpoint`` entries.  A feature is covered by the union of
the testpoint's ``tests`` and every case that names it in ``Case(features=...)``;
only a feature with neither is a gap.  ``solouvm plan`` / ``solouvm report``
append feature tables; ``solouvm validate`` checks both directions of the
mapping.  Every run stores the resolved mapping in ``testplan.json``.
"""

from __future__ import annotations

import ast
import contextlib
import io
import json
import re
import runpy
import sys
import traceback
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from difflib import get_close_matches
from pathlib import Path
from typing import TYPE_CHECKING

from solouvm import ui
from solouvm.errors import ConfigError
from solouvm.model import Case

if TYPE_CHECKING:
    from solouvm.config.schema import Config

TESTPLAN_FILE_NAME = "testplan.py"
SNAPSHOT_FILE_NAME = "testplan.json"

_NAME = re.compile(r"[A-Za-z0-9_.-]+", re.ASCII)

__all__ = [
    "SNAPSHOT_FILE_NAME",
    "TESTPLAN_FILE_NAME",
    "Testplan",
    "Testpoint",
    "load_testplan",
    "load_testplan_snapshot",
    "plan_testplan_data",
    "point_cases",
    "render_plan_testplan",
    "render_report_testplan",
    "report_testplan_data",
    "testplan_path",
    "write_testplan_snapshot",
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

    def check_cases(
        self,
        cases: Iterable[Case],
        *,
        known_cases: Iterable[str] | None = None,
    ) -> None:
        """Raise ``CFG_INVALID`` when tests or features reference unknown names.

        ``known_cases`` widens the case-name universe for the ``tests`` check
        (``validate`` and ``plan`` pass the union over every simulator instance);
        the feature check always uses ``cases`` for this command.
        """
        materialized = list(cases)
        known = (
            [case.name for case in materialized]
            if known_cases is None
            else list(known_cases)
        )
        unknown = self.unknown_tests(known)
        if unknown:
            point, test = unknown[0]
            hint = _did_you_mean(test, known)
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


def point_cases(point: Testpoint, cases: Iterable[Case] = ()) -> tuple[str, ...]:
    """Return the cases covering ``point``: declared ``tests`` plus ``Case.features``."""
    names = list(point.tests)
    for case in cases:
        if point.name in case.features and case.name not in names:
            names.append(case.name)
    return tuple(names)


def _did_you_mean(value: str, choices: Sequence[str]) -> str | None:
    matches = get_close_matches(value, list(choices), n=1)
    return f"did you mean {matches[0]!r}?" if matches else None


def testplan_path(root: str | Path) -> Path:
    return Path(root) / TESTPLAN_FILE_NAME


def _is_testpoint_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    return (isinstance(func, ast.Name) and func.id == "Testpoint") or (
        isinstance(func, ast.Attribute) and func.attr == "Testpoint"
    )


def _call_name(call: ast.Call) -> str | None:
    for kw in call.keywords:
        if (
            kw.arg == "name"
            and isinstance(kw.value, ast.Constant)
            and isinstance(kw.value.value, str)
        ):
            return kw.value.value
    if call.args and isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str):
        return call.args[0].value
    return None


def _testpoint_lines(source: str) -> dict[str, list[int]]:
    """Locate the ``Testpoint(...)`` calls that build the exported ``TESTPLAN``.

    Only elements of the last top-level ``TESTPLAN`` assignment are followed, and
    simple variable references are resolved through earlier module assignments.
    Objects that cannot be tied to an exported element keep no line number.
    """
    lines: dict[str, list[int]] = {}
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return lines
    assignments: dict[str, ast.AST] = {}
    exported: ast.AST | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assignments[target.id] = node.value
                    if target.id == "TESTPLAN":
                        exported = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            assignments[node.target.id] = node.value
            if node.target.id == "TESTPLAN":
                exported = node.value
    if not isinstance(exported, (ast.List, ast.Tuple)):
        return lines
    for element in exported.elts:
        expr: ast.AST | None = element
        seen: set[int] = set()
        while isinstance(expr, ast.Name) and id(expr) not in seen:
            seen.add(id(expr))
            expr = assignments.get(expr.id)
        if not _is_testpoint_call(expr):
            continue
        name = _call_name(expr)  # type: ignore[arg-type]
        if name is not None:
            lines.setdefault(name, []).append(expr.lineno)  # type: ignore[union-attr]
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
    captured = io.StringIO() if ui.is_json_mode() else None
    redirect = (
        contextlib.redirect_stdout(captured)
        if captured is not None
        else contextlib.nullcontext()
    )
    try:
        with redirect:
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
        if captured is not None and captured.getvalue():
            # keep stdout a single JSON envelope; route stray prints to diagnostics
            sys.stderr.write(captured.getvalue())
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


def write_testplan_snapshot(config: Config, directory: str | Path) -> Path | None:
    """Record the feature -> case mapping resolved for a run (best effort).

    ``config`` is a :class:`solouvm.config.Config`; the import stays local so
    ``testplan`` keeps no hard dependency on the collection layer.  Loading a
    broken testplan or case file must never fail ``gen``: the snapshot is
    optional and readers fall back to the project mapping.
    """
    from solouvm.collect.cases import collect_cases
    from solouvm.report.json import atomic_write_text

    try:
        testplan = load_testplan(config.root)
        if testplan is None:
            return None
        cases = collect_cases(config)
    except ConfigError:
        return None
    features = [
        {
            "name": point.name,
            "stage": point.stage,
            "desc": point.desc,
            "cases": list(point_cases(point, cases)),
        }
        for point in testplan.testpoints
    ]
    path = Path(directory) / SNAPSHOT_FILE_NAME
    atomic_write_text(
        path, json.dumps({"schema": 1, "features": features}, indent=2, ensure_ascii=False) + "\n"
    )
    return path


def load_testplan_snapshot(directory: str | Path) -> Testplan | None:
    """Load the mapping snapshot stored with a run; ``None`` when absent or unreadable."""
    path = Path(directory) / SNAPSHOT_FILE_NAME
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != 1:
        return None
    raw = data.get("features")
    if not isinstance(raw, list):
        return None
    points: list[Testpoint] = []
    for item in raw:
        if not isinstance(item, dict):
            return None
        try:
            points.append(
                Testpoint(
                    name=item.get("name"),  # type: ignore[arg-type]
                    stage=item.get("stage", ""),
                    desc=item.get("desc", ""),
                    tests=item.get("cases", []),
                )
            )
        except ConfigError:
            return None
    try:
        return Testplan(testpoints=tuple(points), path=path)
    except ConfigError:
        return None


# ---------------------------------------------------------------- summaries


def _case_of(job: object) -> str | None:
    value = job.get("case") if isinstance(job, Mapping) else getattr(job, "case", None)
    return value if isinstance(value, str) and value else None


def _feature_status(cases: Sequence[str]) -> str:
    return "covered" if cases else "gap"


def plan_testplan_data(
    testplan: Testplan,
    jobs: Iterable[object],
    cases: Iterable[Case] = (),
) -> dict[str, object]:
    """Summarize ``testplan`` against the jobs of a ``solouvm plan`` preview.

    Coverage and the ``CASES`` column use ``Testpoint.tests`` merged with every
    case that declares the feature; ``JOBS`` counts the selected jobs of those
    cases (the full plan, independent of display truncation).
    """
    materialized = list(cases)
    counts: Counter[str] = Counter()
    for job in jobs:
        name = _case_of(job)
        if name is not None:
            counts[name] += 1
    features = []
    for point in testplan.testpoints:
        covered = point_cases(point, materialized)
        features.append(
            {
                "name": point.name,
                "stage": point.stage,
                "desc": point.desc,
                "cases": list(covered),
                "jobs": sum(counts[test] for test in covered),
                "status": _feature_status(covered),
            }
        )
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
    cases: Iterable[Case] = (),
) -> dict[str, object]:
    """Summarize ``testplan`` against the jobs of a ``results.json`` payload.

    Per-feature counts stay mapping based; the overall ``summary`` counts each
    result row once even when one job feeds several features.
    """
    from solouvm.report.json import PASS_STATUSES

    materialized = list(cases)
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
    overall_rows: dict[object, bool] = {}
    for point in testplan.testpoints:
        covered = point_cases(point, materialized)
        tests = set(covered)
        matched = [job for job in jobs if job.get("case") in tests]
        passed = sum(1 for job in matched if str(job.get("status", "")) in PASS_STATUSES)
        rate = round(passed / len(matched), 4) if matched else None
        for job in matched:
            key = job.get("job_id")
            row = key if key is not None else id(job)
            overall_rows.setdefault(row, str(job.get("status", "")) in PASS_STATUSES)
        features.append(
            {
                "name": point.name,
                "stage": point.stage,
                "desc": point.desc,
                "cases": list(covered),
                "jobs": len(matched),
                "passed": passed,
                "pass_rate": rate,
                "status": _feature_status(covered),
            }
        )
    total_jobs = len(overall_rows)
    total_passed = sum(1 for value in overall_rows.values() if value)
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
            ui.format_table(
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
            ui.format_table(
                ["FEATURE", "CASES", "JOBS", "PASSED", "PASS_RATE"],
                rows,
                right_align=[False, False, True, True, True],
            ),
        ]
    )

