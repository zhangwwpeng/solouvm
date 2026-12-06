"""Tests for testplan mapping (K-10): Case.features, testplan.py, plan/report output."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from solouvm import Case, Testpoint
from solouvm.cli import main
from solouvm.errors import ConfigError
from solouvm.init import init_project
from solouvm.model import Plan
from solouvm.plan import write_plan

CASES_OK = """\
from solouvm import Case

CASES = [
    Case(name="dv_lib_smoke", features=["fifo_basic"]),
    Case(name="fifo_rst_test", features=["fifo_reset"]),
]
"""

TESTPLAN_OK = """\
from solouvm import Testpoint

TESTPLAN = [
    Testpoint(name="fifo_basic", stage="V1", desc="基本收发", tests=["dv_lib_smoke"]),
    Testpoint(name="fifo_reset", stage="V1", desc="复位清空", tests=["fifo_rst_test"]),
    Testpoint(name="fifo_empty", stage="V1", desc="空读边界", tests=[]),
]
"""


def _project(
    tmp_path: Path,
    *,
    cases: str = CASES_OK,
    testplan: str | None = TESTPLAN_OK,
) -> Path:
    proj = tmp_path / "proj"
    proj.mkdir()
    _ = init_project(root=proj, simulator="fake")
    (proj / "case.py").write_text(cases, encoding="utf-8")
    if testplan is not None:
        (proj / "testplan.py").write_text(testplan, encoding="utf-8")
    return proj


def _write_run(proj: Path, run_id: str, jobs: list[dict[str, object]]) -> None:
    rdir = proj / ".solouvm" / "runs" / run_id
    rdir.mkdir(parents=True, exist_ok=True)
    write_plan(
        rdir / "plan.json",
        Plan(
            run_id=run_id,
            created_at=datetime(2026, 12, 6, tzinfo=timezone.utc),
            parent_run=None,
            provider="local",
            selection={},
            builds={},
            jobs=[],
            simulator="fake",
            sim_builtin="fake",
        ),
    )
    passed = sum(1 for job in jobs if job["status"] == "pass")
    payload = {
        "schema": 1,
        "run_id": run_id,
        "simulator": "fake",
        "judged_at": "2026-12-06T12:00:00+08:00",
        "partial": False,
        "summary": {
            "total": len(jobs),
            "passed": passed,
            "by_status": {"pass": passed, "fail": len(jobs) - passed},
            "by_category": {},
            "duration_s": float(len(jobs)),
        },
        "jobs": jobs,
        "signatures": [],
        "waivers": {"used": [], "unused": [], "expired": []},
        "hints": [],
    }
    (rdir / "results.json").write_text(json.dumps(payload), encoding="utf-8")


def _job(job_id: str, case: str, status: str) -> dict[str, object]:
    return {
        "job_id": job_id,
        "case": case,
        "seed": 1,
        "status": status,
        "judged_status": status,
        "raw_status": status,
        "category": None if status == "pass" else "design",
        "reason": "clean" if status == "pass" else "assertion failed",
        "attempts": [
            {"try": 1, "status": status, "duration_s": 1.0, "wave": False}
        ],
    }


# ---------------------------------------------------------------- model


def test_case_features_are_deduplicated() -> None:
    case = Case("smoke", features=["fifo_basic", "fifo_reset", "fifo_basic"])
    assert case.features == ("fifo_basic", "fifo_reset")


@pytest.mark.parametrize("features", ["fifo_basic", [""], [1], ["bad name"]])
def test_case_features_reject_invalid_values(features: object) -> None:
    with pytest.raises(ConfigError) as info:
        Case("smoke", features=features)  # type: ignore
    assert info.value.code == "CASE_INVALID"


def test_testpoint_defaults_and_dedupe() -> None:
    point = Testpoint(name="fifo_basic", tests=["smoke", "smoke"])
    assert (point.name, point.stage, point.desc, point.tests) == (
        "fifo_basic",
        "",
        "",
        ("smoke",),
    )


# ---------------------------------------------------------------- plan


def test_plan_json_reports_covered_and_gap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path)
    assert main(["-c", str(proj), "plan", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    testplan = data["testplan"]
    assert testplan["summary"] == {"features": 3, "gaps": 1}
    features = {feature["name"]: feature for feature in testplan["features"]}
    planned = sum(1 for job in data["jobs"] if job["case"] == "dv_lib_smoke")
    assert planned >= 1
    assert features["fifo_basic"] == {
        "name": "fifo_basic",
        "stage": "V1",
        "desc": "基本收发",
        "cases": ["dv_lib_smoke"],
        "jobs": planned,
        "status": "covered",
    }
    assert features["fifo_empty"] == {
        "name": "fifo_empty",
        "stage": "V1",
        "desc": "空读边界",
        "cases": [],
        "jobs": 0,
        "status": "gap",
    }


def test_plan_text_appends_testplan_table(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path)
    assert main(["-c", str(proj), "plan"]) == 0
    out = capsys.readouterr().out
    assert "Testplan:" in out
    assert "FEATURE" in out and "PASS_RATE" not in out
    assert "fifo_basic" in out and "fifo_empty" in out
    assert "gap" in out
    assert "[info] 3 features, 1 gaps" in out


def test_plan_without_testplan_is_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path, testplan=None)
    assert main(["-c", str(proj), "plan", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert "testplan" not in data
    assert main(["-c", str(proj), "plan"]) == 0
    assert "Testplan:" not in capsys.readouterr().out


# ---------------------------------------------------------------- validate


def _issues(proj: Path, capsys: pytest.CaptureFixture[str]) -> list[dict[str, object]]:
    assert main(["-c", str(proj), "validate", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["valid"] is False
    return payload["data"]["issues"]


def test_validate_rejects_unknown_feature(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = 'from solouvm import Case\n\nCASES = [Case(name="dv_lib_smoke", features=["nope"])]\n'
    proj = _project(tmp_path, cases=cases)
    issues = _issues(proj, capsys)
    assert any(
        issue["code"] == "CFG_INVALID"
        and "not declared in testplan.py" in str(issue["message"])
        for issue in issues
    )


def test_validate_rejects_unknown_testpoint_case(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    testplan = (
        "from solouvm import Testpoint\n\n"
        'TESTPLAN = [Testpoint(name="fifo_basic", tests=["missing_case"])]\n'
    )
    proj = _project(tmp_path, testplan=testplan)
    issues = _issues(proj, capsys)
    assert any(
        issue["code"] == "CFG_INVALID"
        and "references unknown case 'missing_case'" in str(issue["message"])
        for issue in issues
    )


def test_validate_rejects_duplicate_testpoint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    testplan = (
        "from solouvm import Testpoint\n\n"
        'TESTPLAN = [Testpoint(name="dup"), Testpoint(name="dup")]\n'
    )
    proj = _project(tmp_path, testplan=testplan)
    issues = _issues(proj, capsys)
    assert any(
        issue["code"] == "CFG_INVALID"
        and "duplicate testpoint name 'dup'" in str(issue["message"])
        for issue in issues
    )


def test_validate_accepts_consistent_testplan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path)
    assert main(["-c", str(proj), "validate", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["valid"] is True


# ---------------------------------------------------------------- report


def test_report_pass_rate_per_feature(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path)
    _write_run(
        proj,
        "r1",
        [
            _job("dv_lib_smoke__1", "dv_lib_smoke", "pass"),
            _job("dv_lib_smoke__2", "dv_lib_smoke", "fail"),
            _job("fifo_rst_test__1", "fifo_rst_test", "pass"),
        ],
    )
    assert main(["-c", str(proj), "report", "--run", "r1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    features = {feature["name"]: feature for feature in data["testplan"]["features"]}
    assert (features["fifo_basic"]["jobs"], features["fifo_basic"]["passed"]) == (2, 1)
    assert features["fifo_basic"]["pass_rate"] == 0.5
    assert features["fifo_reset"]["pass_rate"] == 1.0
    assert features["fifo_empty"]["jobs"] == 0
    assert features["fifo_empty"]["pass_rate"] is None
    assert data["testplan"]["summary"] == {
        "features": 3,
        "gaps": 1,
        "jobs": 3,
        "passed": 2,
        "pass_rate": 0.6667,
    }

    assert main(["-c", str(proj), "report", "--run", "r1"]) == 0
    out = capsys.readouterr().out
    assert "Testplan:" in out
    for column in ("FEATURE", "CASES", "JOBS", "PASSED", "PASS_RATE"):
        assert column in out
    assert "50.0%" in out and "100.0%" in out
    assert "fifo_empty" in out


def test_report_without_testplan_is_unchanged(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path, testplan=None)
    _write_run(proj, "r1", [_job("dv_lib_smoke__1", "dv_lib_smoke", "pass")])
    assert main(["-c", str(proj), "report", "--run", "r1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert "testplan" not in data
    assert main(["-c", str(proj), "report", "--run", "r1"]) == 0
    assert "Testplan:" not in capsys.readouterr().out
