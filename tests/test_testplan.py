"""Tests for testplan mapping (K-10): Case.features, testplan.py, plan/report output."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from solouvm import Case, Testpoint
from solouvm.cli import main
from solouvm.config import load_config
from solouvm.errors import ConfigError
from solouvm.init import init_project
from solouvm.model import Job, Plan
from solouvm.plan import write_plan
from solouvm.testplan import write_testplan_snapshot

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
    local: dict[str, object] | None = None,
) -> Path:
    proj = tmp_path / "proj"
    proj.mkdir()
    _ = init_project(root=proj, simulator="fake")
    (proj / "case.py").write_text(cases, encoding="utf-8")
    if testplan is not None:
        (proj / "testplan.py").write_text(testplan, encoding="utf-8")
    if local is not None:
        _local(proj, local)
    return proj


def _local(proj: Path, data: dict[str, object]) -> None:
    (proj / "solouvm.local.py").write_text(f"LOCAL = {data!r}\n", encoding="utf-8")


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
        "attempts": [{"try": 1, "status": status, "duration_s": 1.0, "wave": False}],
    }


def _write_gate_run(proj: Path, run_id: str, jobs: list[dict[str, object]]) -> None:
    """Write plan/results/env artifacts that satisfy the gate reader."""
    directory = proj / ".solouvm" / "runs" / run_id
    directory.mkdir(parents=True, exist_ok=True)
    plan_jobs = [
        Job(
            job_id=str(job["job_id"]),
            case=str(job["case"]),
            seed=int(job["seed"]),
            build="default",
            uvm_test=None,
            params={},
            opts=[],
            env={},
            timeout_s=10,
            hang_s=None,
            retry=0,
            expect_fail=False,
            tags=(),
            dir=f".solouvm/runs/{run_id}/{job['job_id']}",
        )
        for job in jobs
    ]
    write_plan(
        directory / "plan.json",
        Plan(
            run_id=run_id,
            created_at=datetime(2026, 12, 6, tzinfo=timezone.utc),
            parent_run=None,
            provider="local",
            selection={},
            builds={"default": "test_build"},
            jobs=plan_jobs,
            simulator="fake",
            sim_builtin="fake",
        ),
    )
    (directory / "env.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "project": proj.name,
                "project_root": str(proj.resolve()),
            }
        ),
        encoding="utf-8",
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
    (directory / "results.json").write_text(json.dumps(payload), encoding="utf-8")


# ---------------------------------------------------------------- model


def test_case_features_are_deduplicated() -> None:
    case = Case("smoke", features=["fifo_basic", "fifo_reset", "fifo_basic"])
    assert case.features == ("fifo_basic", "fifo_reset")


@pytest.mark.parametrize("features", ["fifo_basic", [""], [1], ["bad name"]])
def test_case_features_reject_invalid_values(features: object) -> None:
    with pytest.raises(ConfigError) as info:
        Case("smoke", features=features)  # type: ignore
    assert info.value.code == "CASE_INVALID"
    assert repr(features) in info.value.message
    assert "{value!r}" not in info.value.message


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
    assert payload["ok"] is True
    assert payload["data"]["valid"] is False
    return payload["data"]["issues"]


def test_validate_rejects_unknown_feature(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = 'from solouvm import Case\n\nCASES = [Case(name="dv_lib_smoke", features=["nope"])]\n'
    proj = _project(tmp_path, cases=cases)
    issues = _issues(proj, capsys)
    assert any(
        issue["code"] == "CFG_INVALID" and "not declared in testplan.py" in str(issue["message"])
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
        issue["code"] == "CFG_INVALID" and "duplicate testpoint name 'dup'" in str(issue["message"])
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


def test_report_pass_rate_per_feature(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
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


# ---------------------------------------------------------------- mapping (P1)


MERGED_CASES = """\
from solouvm import Case

CASES = [
    Case(name="alpha", features=["both", "feature_only"]),
    Case(name="beta", features=["feature_only"]),
]
"""

MERGED_TESTPLAN = """\
from solouvm import Testpoint

TESTPLAN = [
    Testpoint(name="tests_only", tests=["beta"]),
    Testpoint(name="feature_only", tests=[]),
    Testpoint(name="both", tests=["alpha"]),
    Testpoint(name="neither", tests=[]),
]
"""


def test_features_and_tests_share_one_coverage_mapping(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path, cases=MERGED_CASES, testplan=MERGED_TESTPLAN)
    assert main(["-c", str(proj), "validate", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["valid"] is True

    assert main(["-c", str(proj), "plan", "--json"]) == 0
    testplan = json.loads(capsys.readouterr().out)["data"]["testplan"]
    features = {feature["name"]: feature for feature in testplan["features"]}
    assert features["tests_only"]["cases"] == ["beta"]
    assert features["tests_only"]["status"] == "covered"
    assert features["feature_only"]["cases"] == ["alpha", "beta"]
    assert features["feature_only"]["status"] == "covered"
    assert features["feature_only"]["jobs"] == 2
    assert features["both"]["cases"] == ["alpha"]
    assert features["both"]["status"] == "covered"
    assert features["neither"]["cases"] == []
    assert features["neither"]["status"] == "gap"
    assert testplan["summary"] == {"features": 4, "gaps": 1}


def test_plan_text_shows_merged_cases(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    proj = _project(tmp_path, cases=MERGED_CASES, testplan=MERGED_TESTPLAN)
    assert main(["-c", str(proj), "plan"]) == 0
    out = capsys.readouterr().out
    assert "alpha,beta" in out
    assert "[info] 4 features, 1 gaps" in out


def test_plan_limit_truncates_jobs_but_not_features(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path, cases=MERGED_CASES, testplan=MERGED_TESTPLAN)
    assert main(["-c", str(proj), "plan", "--limit", "1", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    data = payload["data"]
    assert len(data["jobs"]) == 1
    assert payload["truncated"]["omitted"] == 1
    features = {feature["name"]: feature for feature in data["testplan"]["features"]}
    assert features["feature_only"]["jobs"] == 2
    assert len(data["testplan"]["features"]) == 4
    assert data["testplan"]["summary"] == {"features": 4, "gaps": 1}


# ---------------------------------------------------------------- report summary


DEDUPE_CASES = """\
from solouvm import Case

CASES = [
    Case(name="alpha", features=["f2"]),
    Case(name="beta", features=["f2"]),
]
"""

DEDUPE_TESTPLAN = """\
from solouvm import Testpoint

TESTPLAN = [
    Testpoint(name="f1", tests=["alpha"]),
    Testpoint(name="f2", tests=[]),
]
"""


def test_report_summary_deduplicates_overlapping_jobs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path, cases=DEDUPE_CASES, testplan=DEDUPE_TESTPLAN)
    _write_run(
        proj,
        "r1",
        [
            _job("alpha__1", "alpha", "pass"),
            _job("beta__1", "beta", "fail"),
        ],
    )
    assert main(["-c", str(proj), "report", "--run", "r1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    features = {feature["name"]: feature for feature in data["testplan"]["features"]}
    assert (features["f1"]["jobs"], features["f1"]["passed"]) == (1, 1)
    assert (features["f2"]["jobs"], features["f2"]["passed"]) == (2, 1)
    assert data["testplan"]["summary"] == {
        "features": 2,
        "gaps": 0,
        "jobs": 2,
        "passed": 1,
        "pass_rate": 0.5,
    }


def test_report_accepts_xfail_skip_and_rejects_xpass(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = 'from solouvm import Case\n\nCASES = [Case(name="smoke", features=["f1"])]\n'
    testplan = 'from solouvm import Testpoint\n\nTESTPLAN = [Testpoint(name="f1", tests=[])]\n'
    proj = _project(tmp_path, cases=cases, testplan=testplan)
    _write_run(
        proj,
        "r1",
        [
            _job(f"smoke__{index}", "smoke", status)
            for index, status in enumerate(("pass", "xfail", "skip", "xpass", "fail"), start=1)
        ],
    )
    assert main(["-c", str(proj), "report", "--run", "r1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]["testplan"]
    assert (data["features"][0]["passed"], data["features"][0]["jobs"]) == (3, 5)
    assert data["summary"] == {
        "features": 1,
        "gaps": 0,
        "jobs": 5,
        "passed": 3,
        "pass_rate": 0.6,
    }


# ---------------------------------------------------------------- robustness


POLLUTED_TESTPLAN = 'print("loading testplan")\n' + TESTPLAN_OK


def test_currently_mapped_feature_is_not_a_gap_in_report(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = 'from solouvm import Case\n\nCASES = [Case(name="smoke", features=["fifo"])]\n'
    testplan = 'from solouvm import Testpoint\n\nTESTPLAN = [Testpoint(name="fifo", tests=[])]\n'
    proj = _project(tmp_path, cases=cases, testplan=testplan)
    _write_run(proj, "r1", [_job("smoke__1", "smoke", "pass")])
    assert main(["-c", str(proj), "report", "--run", "r1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]["testplan"]
    assert data["features"][0]["status"] == "covered"
    assert data["features"][0]["pass_rate"] == 1.0
    assert data["summary"]["pass_rate"] == 1.0


def test_json_mode_keeps_stdout_a_single_envelope(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path, testplan=POLLUTED_TESTPLAN)
    _write_run(proj, "r1", [_job("dv_lib_smoke__1", "dv_lib_smoke", "pass")])
    for command in (
        ["plan", "--json"],
        ["validate", "--json"],
        ["report", "--run", "r1", "--json"],
    ):
        assert main(["-c", str(proj), *command]) == 0
        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        assert payload["ok"] is True
        assert "loading testplan" in captured.err


def test_empty_case_catalogue_reports_dangling_testpoint(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path, cases="from solouvm import Case\n\nCASES = []\n")
    issues = _issues(proj, capsys)
    messages = [str(issue["message"]) for issue in issues]
    assert any("references unknown case 'dv_lib_smoke'" in message for message in messages)
    assert not any("testplan.py raised an exception" in message for message in messages)


def test_partial_case_load_does_not_report_unknown_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path)
    (proj / "cases").mkdir()
    (proj / "cases" / "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    (proj / "testplan.py").write_text(
        "from solouvm import Testpoint\n\n"
        'TESTPLAN = [Testpoint(name="fifo_basic", tests=["from_broken"])]\n',
        encoding="utf-8",
    )
    _local(proj, {"case_dirs": ["cases"]})
    issues = _issues(proj, capsys)
    messages = [str(issue["message"]) for issue in issues]
    assert any("boom" in message for message in messages)
    assert not any("references unknown case" in message for message in messages)


def test_validate_checks_case_names_across_simulators(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cases = """\
import solouvm
from solouvm import Case

if solouvm.current_simulator() == "fake":
    CASES = [Case(name="fake_case", features=["f1"])]
else:
    CASES = [Case(name="other_case", features=["f2"])]
"""
    testplan = """\
from solouvm import Testpoint

TESTPLAN = [
    Testpoint(name="f1", tests=["fake_case"]),
    Testpoint(name="f2", tests=["other_case"]),
]
"""
    local = {
        "default_simulator": "fake",
        "simulators": [
            {"name": "fake", "builtin": "fake"},
            {"name": "other", "builtin": "fake"},
        ],
    }
    proj = _project(tmp_path, cases=cases, testplan=testplan, local=local)
    assert main(["-c", str(proj), "validate", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["valid"] is True

    for simulator, own in (("fake", "fake_case"), ("other", "other_case")):
        assert main(["-c", str(proj), "plan", "--sim", simulator, "--json"]) == 0
        data = json.loads(capsys.readouterr().out)["data"]
        assert {job["case"] for job in data["jobs"]} == {own}
        features = {feature["name"]: feature for feature in data["testplan"]["features"]}
        own_feature = "f1" if own == "fake_case" else "f2"
        foreign_feature = "f2" if own_feature == "f1" else "f1"
        assert features[own_feature]["jobs"] == 1
        assert features[foreign_feature]["jobs"] == 0
        assert features[foreign_feature]["status"] == "covered"


def test_testpoint_line_points_at_the_exported_object(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    testplan = (
        "from solouvm import Testpoint\n\n"
        'hidden = Testpoint(name="fifo_basic", tests=["hidden_missing"])\n'
        'TESTPLAN = [Testpoint(name="fifo_basic", tests=["missing_case"])]\n'
    )
    proj = _project(tmp_path, testplan=testplan)
    issues = _issues(proj, capsys)
    issue = next(item for item in issues if "missing_case" in str(item["message"]))
    assert issue["file"] == "testplan.py"
    assert issue["line"] == 4


def test_testpoint_line_follows_variable_references(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    testplan = (
        "from solouvm import Testpoint\n\n"
        "point = Testpoint(\n"
        '    name="fifo_basic",\n'
        '    tests=["missing_case"],\n'
        ")\n"
        "TESTPLAN = [point]\n"
    )
    proj = _project(tmp_path, testplan=testplan)
    issues = _issues(proj, capsys)
    issue = next(item for item in issues if "missing_case" in str(item["message"]))
    assert issue["line"] == 3


# ---------------------------------------------------------------- historical runs


def test_historical_report_uses_snapshot_after_case_rename(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path)
    _write_run(proj, "r1", [_job("dv_lib_smoke__1", "dv_lib_smoke", "pass")])
    run_path = proj / ".solouvm" / "runs" / "r1"
    assert write_testplan_snapshot(load_config(proj), run_path) is not None
    (proj / "case.py").write_text(
        'from solouvm import Case\n\nCASES = [Case(name="renamed")]\n', encoding="utf-8"
    )
    assert main(["-c", str(proj), "report", "--run", "r1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    features = {feature["name"]: feature for feature in data["testplan"]["features"]}
    assert features["fifo_basic"]["cases"] == ["dv_lib_smoke"]
    assert features["fifo_basic"]["jobs"] == 1
    assert features["fifo_basic"]["pass_rate"] == 1.0


def test_historical_report_survives_missing_snapshot_and_rename(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path)
    _write_run(proj, "r1", [_job("dv_lib_smoke__1", "dv_lib_smoke", "pass")])
    (proj / "case.py").write_text(
        'from solouvm import Case\n\nCASES = [Case(name="renamed")]\n', encoding="utf-8"
    )
    for fmt in ("text", "junit", "html"):
        assert main(["-c", str(proj), "report", "--run", "r1", "--format", fmt]) == 0
        out = capsys.readouterr()
        assert out.out.strip()
        if fmt == "text":
            assert "testplan unavailable" in out.err
            assert "Testplan:" not in out.out
    assert main(["-c", str(proj), "report", "--run", "r1", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert "testplan" not in data
    assert data["summary"]["total"] == 1


def test_report_json_file_carries_testplan_but_stdout_receipt_does_not(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path)
    _write_run(proj, "r1", [_job("dv_lib_smoke__1", "dv_lib_smoke", "pass")])
    target = tmp_path / "out.json"
    assert (
        main(
            [
                "-c",
                str(proj),
                "report",
                "--run",
                "r1",
                "--json",
                "--format",
                "json",
                "-o",
                str(target),
            ]
        )
        == 0
    )
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "report"
    assert set(payload["data"]) == {"run_id", "formats", "output"}
    assert "testplan" in json.loads(target.read_text(encoding="utf-8"))


def test_gate_json_includes_testplan(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    proj = _project(tmp_path)
    _local(proj, {"gates": {"pr": {"baseline": "r0"}}})
    _write_gate_run(proj, "r0", [_job("dv_lib_smoke__1", "dv_lib_smoke", "pass")])
    _write_gate_run(proj, "r1", [_job("dv_lib_smoke__1", "dv_lib_smoke", "pass")])
    assert main(["-c", str(proj), "report", "--run", "r1", "--gate", "pr", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["gate"]["status"] == "pass"
    features = {feature["name"]: feature for feature in data["testplan"]["features"]}
    assert features["fifo_basic"]["jobs"] == 1


def test_gate_junit_does_not_load_the_current_testplan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path)
    _local(proj, {"gates": {"pr": {"baseline": "r0"}}})
    _write_gate_run(proj, "r0", [_job("dv_lib_smoke__1", "dv_lib_smoke", "pass")])
    _write_gate_run(proj, "r1", [_job("dv_lib_smoke__1", "dv_lib_smoke", "pass")])
    (proj / "case.py").write_text(
        'from solouvm import Case\n\nCASES = [Case(name="renamed")]\n', encoding="utf-8"
    )
    assert (
        main(["-c", str(proj), "report", "--run", "r1", "--gate", "pr", "--format", "junit"]) == 0
    )
    captured = capsys.readouterr()
    assert "<testsuite" in captured.out
    assert "testplan" not in captured.err


def test_format_json_captures_testplan_prints(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _project(tmp_path, testplan=POLLUTED_TESTPLAN)
    _write_run(proj, "r1", [_job("dv_lib_smoke__1", "dv_lib_smoke", "pass")])
    assert main(["-c", str(proj), "report", "--run", "r1", "--format", "json"]) == 0
    captured = capsys.readouterr()
    payload = json.loads(captured.out)
    assert payload["testplan"]["features"][0]["jobs"] == 1
    assert "loading testplan" in captured.err
