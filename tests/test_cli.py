"""CLI dispatch, global flags, JSON envelopes, and role matrix tests."""

from __future__ import annotations

import html
import json
import textwrap
import xml.etree.ElementTree as ET
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from solouvm import pipeline, runtime, ui
from solouvm.backends import _TEMPLATE_FIELDS
from solouvm.backends.questa import QUESTA
from solouvm.cli import VERSION, main
from solouvm.config import load_config
from solouvm.errors import ConfigError
from solouvm.gen.placeholders import BUILD_FIELDS, RUN_FIELDS
from solouvm.init import init_project
from solouvm.model import Job, Plan
from solouvm.paths import build_path
from solouvm.plan import read_plan, write_plan
from solouvm.report import gates


def _make_project(tmp_path: Path, extra_cases: str = "") -> Path:
    init_project(root=tmp_path, simulator="fake")
    if extra_cases:
        cfile = tmp_path / "case.py"
        cfile.write_text(cfile.read_text(encoding="utf-8") + "\n" + extra_cases, encoding="utf-8")
    return tmp_path


def test_version_text_and_json(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == f"solouvm {VERSION}"

    assert main(["--json", "--version"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert list(payload.keys()) == ["schema", "command", "ok", "data", "truncated", "next"]
    assert payload["ok"] is True
    assert payload["command"] == "version"
    assert payload["data"] == {"version": VERSION}


def test_config_placeholders_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["-c", str(tmp_path), "config", "--placeholders"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    for text in (
        "Command templates",
        "Option lists",
        "Package options",
        "Special placeholders",
        "overrides.wave_export",
        "{wave_file}",
        "compile_opts",
        "run_opts",
        "run.opts",
        "case.opts",
        "{seed}",
        "OPTIONS",
        "inline options",
        "{pkg_root}",
        "{pkg_commit:NAME}",
        "{{",
        "}}",
        "${VAR}",
        "Unknown placeholders",
        "Custom names are unsupported",
    ):
        assert text in captured.out


def test_config_placeholders_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["-c", str(tmp_path), "config", "--placeholders", "--limit", "1", "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    build = [f"{{{name}}}" for name in sorted(BUILD_FIELDS)]
    run = [f"{{{name}}}" for name in sorted(RUN_FIELDS)]
    assert json.loads(captured.out) == {
        "schema": 1,
        "command": "config",
        "ok": True,
        "truncated": None,
        "next": [],
        "data": {
            "placeholders": {
                "command_templates": {
                    f"overrides.{key}": [f"{{{name}}}" for name in sorted(fields)]
                    for key, fields in _TEMPLATE_FIELDS.items()
                },
                "option_lists": {
                    "compile_opts": build,
                    "run_opts": run,
                    "run.opts": run,
                    "case.opts": run,
                },
                "package_options": {"OPTIONS": ["{pkg_root}"], "inline options": ["{pkg_root}"]},
                "special": {
                    "defines": ["{pkg_commit:NAME}"],
                    "run.opts": ["{pkg_commit:NAME}"],
                    "checks": ["{pkg_commit:NAME}"],
                },
            },
        },
    }


def test_config_placeholders_rejects_key(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["-c", str(tmp_path), "config", "top", "--placeholders", "--json"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "config"
    assert payload["ok"] is False
    assert payload["error"]["code"] == "CFG_INVALID"
    assert "KEY and --placeholders" in payload["error"]["message"]


def test_config_key_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _make_project(tmp_path)
    assert main(["-c", str(project), "config", "top", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "config"
    assert payload["ok"] is True
    assert payload["data"] == {
        "entries": [{"key": "top", "value": load_config(project).top, "source": "conf"}],
        "total": 1,
    }


def test_config_serializes_backend_callable_only_in_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "solouvm.conf.py").write_text(
        textwrap.dedent("""\
            CFG = {
                "top": "tb_top",
                "default_simulator": "questa",
                "simulators": [
                    {"name": "questa", "builtin": "questa"},
                    {"name": "fake", "builtin": "fake"},
                ],
            }
            """),
        encoding="utf-8",
    )
    args = ["-c", str(tmp_path), "config"]
    assert main([*args, "--sim", "questa", "--limit", "0", "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["ok"] is True
    values = {entry["key"]: entry["value"] for entry in payload["data"]["entries"]}
    key = "simulators.questa.backend.lib_setup_files"
    assert values[key] == "<function _library_mappings>"
    assert values["simulators.fake.backend.lib_setup_files"] is None
    assert values["top"] == "tb_top"

    assert main([*args, key, "--sim", "questa"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert repr(QUESTA.lib_setup_files) in " ".join(captured.out.split())


@pytest.mark.parametrize(
    ("argv", "operation", "inline", "summary", "path_key", "result"),
    [
        (
            ["cov", "merge"],
            "cov_merge",
            "merged fake coverage from 1 job to ",
            "merged fake coverage from 1 job",
            "merged_dir",
            {"simulator": "fake", "job_count": 1},
        ),
        (
            ["cov", "report"],
            "cov_report",
            "fake coverage report in ",
            "fake coverage report generated",
            "report_dir",
            {"simulator": "fake"},
        ),
        (
            ["update"],
            "run_update",
            "updated solouvm to 1.2.3 (abcdef0) at ",
            "updated solouvm to 1.2.3 (abcdef0)",
            "bin_path",
            {"version": "1.2.3", "commit": "abcdef0"},
        ),
    ],
)
def test_summary_path_splits_after_column_100(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv,
    operation,
    inline,
    summary,
    path_key,
    result,
) -> None:
    project = _make_project(tmp_path)
    if argv[0] == "cov":
        assert main(["-c", str(project), "gen"]) == 0
        capsys.readouterr()
    data = dict(result)
    monkeypatch.setattr(f"solouvm.cli.{operation}", lambda **_kwargs: data)
    path = "/" + "x" * (91 - len(inline))

    data[path_key] = path
    assert main(["-c", str(project), *argv]) == 0
    assert capsys.readouterr().out == f"[info]  {inline}{path}\n"

    data[path_key] = path + "x"
    assert main(["-c", str(project), *argv]) == 0
    assert capsys.readouterr().out == (f"[info]  {summary}\n[info]  {path_key}: {data[path_key]}\n")
    assert main(["-c", str(project), "--quiet", *argv]) == 0
    assert capsys.readouterr().out == f"[info]  {summary}\n"

    assert main(["-c", str(project), "--json", *argv]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == data


def test_runtime_requires_binding_and_reentrant_json_preserves_outer_state(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    project = _make_project(tmp_path)
    profile = load_config(project).profile
    with pytest.raises(ConfigError, match="no active simulator"), runtime.use_simulator(profile):
        pytest.fail("entered an unbound simulator context")
    with runtime.command_scope():
        runtime.bind(profile)
        ui.setup(json_mode=False, quiet=True, verbose=0, limit=1)
        try:
            temporary = replace(profile, name="alternate")
            with runtime.use_simulator(temporary):
                assert main(["--json", "--version"]) == 2
                captured = capsys.readouterr()
                envelope = json.loads(captured.out)
                assert envelope["schema"] == 1 and not envelope["ok"]
                assert envelope["error"]["code"] == "CFG_INVALID"
                assert "already active" in envelope["error"]["message"]
                assert captured.err == ""
                assert runtime.current_profile() is temporary
                assert not ui.is_json_mode() and ui.is_quiet()
            assert runtime.current_profile() is profile
        finally:
            ui.reset()


def test_empty_args_and_unknown_subcommand(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    _ = capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        main(["bogus"])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "make_argv",
    [
        lambda p: ["--json", "-c", str(p), "plan"],
        lambda p: ["plan", "--json", "-c", str(p)],
    ],
)
def test_plan_global_flags_before_and_after(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    make_argv,
) -> None:
    proj = _make_project(tmp_path)
    assert main(make_argv(proj)) == 0
    out = capsys.readouterr().out
    payload = json.loads(out)
    assert list(payload.keys()) == ["schema", "command", "ok", "data", "truncated", "next"]
    assert payload["schema"] == 1
    assert payload["command"] == "plan"
    assert payload["ok"] is True
    assert payload["truncated"] is None
    assert payload["data"]["total_jobs"] >= 1


def test_plan_text_columns_no_ansi(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = _make_project(tmp_path)
    monkeypatch.chdir(proj)
    assert main(["plan"]) == 0
    out = capsys.readouterr().out
    assert "\x1b[" not in out
    for col in ("JOB", "CASE", "ALIAS", "SEED", "BUILD", "TAGS", "STAGE"):
        assert col in out


def test_plan_limit_truncation_and_zero(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    extra = 'CASES.extend([Case(name=f"c{i}", uvm_test="axi_smoke_test") for i in range(6)])\n'
    proj = _make_project(tmp_path, extra)

    assert main(["-c", str(proj), "plan", "--limit", "2", "--json"]) == 0
    p1 = json.loads(capsys.readouterr().out)
    assert len(p1["data"]["jobs"]) == 2
    assert p1["truncated"]["omitted"] == p1["data"]["total_jobs"] - 2

    assert p1["truncated"]["more"] == "solouvm plan --limit 0"
    assert main(["-c", str(proj), "plan", "--limit", "0", "--json"]) == 0
    p2 = json.loads(capsys.readouterr().out)
    assert p2["truncated"] is None
    assert len(p2["data"]["jobs"]) == p2["data"]["total_jobs"]


def test_list_case_catalog(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    proj = _make_project(tmp_path)
    (proj / "case.py").write_text(
        textwrap.dedent("""\
            from solouvm import Bug, Case, Suite
            CASES = [
                Case("z_future", stage="planned"),
                Suite("nightly", tags=("nightly",), owner="owner-a", stage="ready", cases=[
                    Case("a_grouped", tags=("fast",), seeds="random:4", alias="tb_000", notes=[
                        Bug(1, "open", found="2026-11-30"),
                        Bug(2, "fixed", status="fixed", found="2026-11-30", fixed="2026-12-01"),
                        Bug(3, "verified", status="verified", found="2026-11-30",
                            fixed="2026-12-01",
                            verified="2026-12-02"),
                    ]),
                ]),
                Case("m_retired", stage="deprecated", tags=("slow",)),
                Case("y_" + "dynamic"),
            ]
        """),
        encoding="utf-8",
    )
    argv = ["-c", str(proj), "list"]
    assert main(argv) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].split() == ["CASE", "ALIAS", "GROUP", "FILE", "STAGE", "TAGS", "OWNER", "BUGS"]
    assert lines[1].split() == [
        "a_grouped",
        "tb_000",
        "nightly",
        "case.py:5",
        "ready",
        "nightly,fast",
        "owner-a",
        "2",
    ]
    assert lines[3].split() == ["y_dynamic", "-", "-", "case.py", "wip", "-", "-", "0"]
    assert lines[0].index("BUGS") + len("BUGS") == len(lines[1]) == len(lines[3])
    assert main([*argv, "--json", "--limit", "2"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    payload = json.loads(captured.out)
    assert payload["command"] == "list"
    assert payload["next"] == ["solouvm plan", "solouvm gen"]
    assert payload["truncated"] == {"omitted": 2, "more": "solouvm list --limit 0"}
    assert payload["data"]["total_cases"] == 4
    assert payload["data"]["cases"] == [
        {
            "name": "a_grouped",
            "alias": "tb_000",
            "group": ["nightly"],
            "file": "case.py",
            "line": 5,
            "stage": "ready",
            "tags": ["nightly", "fast"],
            "owner": "owner-a",
            "bugs": {"open": 1, "fixed": 1, "total": 2},
        },
        {
            "name": "m_retired",
            "alias": None,
            "group": [],
            "file": "case.py",
            "line": 13,
            "stage": "deprecated",
            "tags": ["slow"],
            "owner": None,
            "bugs": {"open": 0, "fixed": 0, "total": 0},
        },
    ]
    assert main([*argv, "--json", "--stage", "planned", "--case", "z_*"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["cases"][0]["name"] == "z_future"
    assert (
        main(
            [
                *argv,
                "--json",
                "--tag",
                "nightly",
                "--tag",
                "slow",
                "--exclude-tag",
                "slow",
                "--stage",
                "ready,deprecated",
                "--build",
                "default",
                "--owner",
                "owner-a",
            ]
        )
        == 0
    )
    assert json.loads(capsys.readouterr().out)["data"]["total_cases"] == 1
    for pattern in ("tb_000", "tb_*"):
        assert main([*argv, "--case", pattern, "--json"]) == 0
        assert json.loads(capsys.readouterr().out)["data"]["cases"] == payload["data"]["cases"][:1]

    plan_argv = ["-c", str(proj), "plan", "--case", "tb_000", "--seed", "7"]
    assert main(plan_argv) == 0
    plan_text = capsys.readouterr().out
    assert "\x1b[" not in plan_text
    assert plan_text.splitlines()[0].split() == [
        "JOB",
        "CASE",
        "ALIAS",
        "SEED",
        "BUILD",
        "TAGS",
        "STAGE",
    ]
    assert plan_text.splitlines()[1].split()[:4] == ["a_grouped__7", "a_grouped", "tb_000", "7"]
    assert main([*plan_argv, "--json"]) == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out)["data"]["jobs"] == [
        {
            "job_id": "a_grouped__7",
            "case": "a_grouped",
            "alias": "tb_000",
            "seed": 7,
            "build": "default",
            "tags": ["nightly", "fast"],
            "stage": "ready",
        }
    ]

    assert main([*argv, "--json", "--owner", "missing"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "SELECT_EMPTY"
    assert main([*argv, "--json", "--owner", "missing", "--allow-empty"]) == 0
    assert json.loads(capsys.readouterr().out)["data"] == {"total_cases": 0, "cases": []}
    assert not (proj / ".solouvm").exists()


def test_group_selectors_in_list_and_plan(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _make_project(
        tmp_path,
        textwrap.dedent("""\
            from solouvm import Suite
            CASES = [
                Case("tag_only", tags=("b2b", "fast")),
                Case("literal_tag", tags=("b2b,fast",)),
                Case("other_group", groups=("p1a",), tags=("fast",)),
                Case("negative", groups=("b2b", "neg"), tags=("fast",)),
                Suite("b2b", cases=[
                    Case("suite_member", tags=("fast",)),
                    Case("group_only"),
                ]),
            ]
        """),
    )
    for selectors, expected in (
        (["--group", "b2b"], ["group_only", "negative", "suite_member"]),
        (
            ["--group", "b2b", "--group", "p1a"],
            ["group_only", "negative", "other_group", "suite_member"],
        ),
        (
            ["--group", " b2b, ,p1a ", "--group", ""],
            ["group_only", "negative", "other_group", "suite_member"],
        ),
        (
            ["--group", "b2b,p1a", "--exclude-group", "neg, p1a", "--exclude-group", ""],
            ["group_only", "suite_member"],
        ),
        (["--group", "b2b", "--exclude-group", "b2b", "--allow-empty"], []),
        (
            ["--group", "b2b", "--tag", "fast", "--exclude-group", "neg"],
            ["suite_member"],
        ),
        (["--tag", "b2b"], ["tag_only"]),
        (["--tag", "b2b,fast"], ["literal_tag"]),
        (["--group", "", "--exclude-group", " , ", "--tag", "b2b"], ["tag_only"]),
        (["--tag", "b2b", "--exclude-tag", "b2b,fast"], ["tag_only"]),
    ):
        assert main(["-c", str(proj), "list", "--json", *selectors]) == 0
        listed = json.loads(capsys.readouterr().out)["data"]
        assert [record["name"] for record in listed["cases"]] == expected
        assert main(["-c", str(proj), "plan", "--json", "-s", "1", *selectors]) == 0
        planned = json.loads(capsys.readouterr().out)["data"]
        assert [job["case"] for job in planned["jobs"]] == expected
        if selectors[:2] == ["--group", " b2b, ,p1a "]:
            assert planned["selection"]["group"] == ["b2b", "p1a"]
        elif "--exclude-group" in selectors and "neg, p1a" in selectors:
            assert planned["selection"]["exclude_group"] == ["neg", "p1a"]
        elif selectors[:2] == ["--group", ""]:
            assert "selection" not in planned


@pytest.mark.parametrize("command", ["run", "regress"])
def test_group_selectors_in_execution_preview(
    command: str,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = _make_project(
        tmp_path,
        textwrap.dedent("""\
            CASES = [
                Case("selected", groups=("b2b",)),
                Case("excluded", groups=("b2b", "neg")),
                Case("unrelated", tags=("b2b",)),
            ]
        """),
    )
    run_regression = pipeline.run_regression

    def check_dry_run_plan(**kwargs):
        assert kwargs["dry_run"]
        assert [job.case for job in kwargs["plan"].jobs] == ["selected"]
        return run_regression(**kwargs)

    monkeypatch.setattr(pipeline, "run_regression", check_dry_run_plan)
    args = ["-c", str(proj), command, "--dry-run", "--json", "-s", "1"]
    if command == "regress":
        args.extend(["-i", "*"])
    if command == "run":
        assert main([*args, "--group", " , "]) == 2
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "CFG_INVALID"
    assert main([*args, "--group", "b2b, ", "--exclude-group", "neg, absent"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["selection"]["group"] == ["b2b"]
    assert data["selection"]["exclude_group"] == ["neg", "absent"]
    assert not (proj / ".solouvm").exists()


@pytest.mark.parametrize("command", ["list", "plan", "run"])
def test_simulator_hint_for_empty_case_selection(
    command: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _make_project(
        tmp_path,
        textwrap.dedent("""\
            CASES = [
                Case("shared"),
                Case("questa_only", alias="q_smoke", sims=("questa",)),
                Case("remote_smoke", groups=("remote",), sims=("vcs", "questa")),
            ]
        """),
    )
    (proj / "solouvm.local.py").write_text(
        textwrap.dedent("""\
            LOCAL = {"default_simulator": "fake", "simulators": [
                {"name": "fake", "builtin": "fake"},
                {"name": "vcs", "builtin": "fake"},
                {"name": "questa", "builtin": "fake"},
            ]}
        """),
        encoding="utf-8",
    )
    args = ["-c", str(proj), command, "--sim", "fake", "--json"]
    if command == "run":
        args.append("--dry-run")
    for selector, hint in (
        (["-i", "questa_only"], "questa"),
        (["-i", "q_*"], "questa"),
        (["--group", "remote"], "questa, vcs"),
    ):
        assert main([*args, *selector]) == 2
        error = json.loads(capsys.readouterr().out)["error"]
        assert error["code"] == "SELECT_EMPTY", error
        assert error["hint"] == f"defined for simulators: {hint}"

    for selector in (["-i", "unknown_case"], ["-i", "questa_only", "--group", "remote"]):
        assert main([*args, *selector]) == 2
        error = json.loads(capsys.readouterr().out)["error"]
        assert error["code"] == "SELECT_EMPTY"
        assert "defined for simulators" not in error["hint"]
    assert main([*args, "-i", "questa_only", "--allow-empty"]) == 0


def test_history_case_alias(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    proj = _make_project(tmp_path, 'CASES.append(Case("long_name", alias="tb_000"))')
    run = proj / ".solouvm" / "runs" / "r1"
    run.mkdir(parents=True)
    (run / "results.json").write_text(
        json.dumps(
            {
                "judged_at": "2026-12-03T00:00:00+00:00",
                "jobs": [
                    {"case": "long_name", "job_id": "long_name__7", "seed": 7, "status": "pass"},
                    {"case": "removed", "job_id": "removed__1", "seed": 1, "status": "pass"},
                ],
            }
        ),
        encoding="utf-8",
    )

    argv = ["-c", str(proj), "history", "--json"]
    assert main([*argv, "long_name"]) == 0
    canonical = json.loads(capsys.readouterr().out)
    assert main([*argv, "--case", "tb_000"]) == 0
    assert json.loads(capsys.readouterr().out) == canonical
    assert canonical["data"]["case"] == "long_name"
    assert canonical["data"]["entries"][0]["job_id"] == "long_name__7"
    assert main([*argv, "removed"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["entries"][0]["job_id"] == "removed__1"
    assert main([*argv, "--case", "unknown"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CASE_INVALID"


@pytest.mark.parametrize(
    ("flag", "value"),
    [
        ("--seed", "1"),
        ("--seeds", "1-5"),
        ("--shard", "1/2"),
        ("--shard-seed", "key"),
        ("--order", "duration"),
    ],
)
def test_list_rejects_job_options(
    flag: str,
    value: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert main(["list", flag, value, "--json"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "CFG_INVALID"
    assert flag in error["message"]
    assert "solouvm plan" in error["hint"]


def test_files_marks_outside_root(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    external = tmp_path / "external"
    external.mkdir()
    (external / "external_rtl.sv").write_text("module ext; endmodule\n", encoding="utf-8")
    (external / "filelist.py").write_text('FILES = ["external_rtl.sv"]\n', encoding="utf-8")
    proj = tmp_path / "proj"
    proj.mkdir()
    _make_project(proj)
    (proj / "solouvm.local.py").write_text(
        f'LOCAL = {{"pkgs": {{"project": {{"path": "."}}, '
        f'"external": {{"path": {str(external)!r}, "b_path": "/farm/ip"}}}}, '
        '"use": [use("project"), use("external")]}\n',
        encoding="utf-8",
    )

    assert main(["-c", str(proj), "files"]) == 0
    txt_out = capsys.readouterr().out
    assert "outside-root" in txt_out

    assert main(["-c", str(proj), "files", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert any(e["outside_root"] for e in payload["data"]["entries"])


def test_validate_and_json_error_envelope(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = _make_project(tmp_path)
    assert main(["-c", str(proj), "validate"]) == 0
    _ = capsys.readouterr()

    conf = proj / "solouvm.conf.py"
    conf.write_text(conf.read_text(encoding="utf-8") + '\nCFG["bogus_key"] = 1\n', encoding="utf-8")

    assert main(["-c", str(proj), "validate"]) == 2
    val_out = capsys.readouterr().out
    assert "solouvm.conf.py" in val_out
    assert "error" in val_out.lower()

    assert main(["--json", "-c", str(proj), "list"]) == 2
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["ok"] is False
    assert list(err_payload["error"].keys()) == ["code", "message", "file", "line", "hint"]
    assert err_payload["error"]["code"] == "CFG_UNKNOWN_KEY"


@pytest.mark.parametrize(
    "argv",
    [
        ["list"],
        ["plan"],
        ["notes"],
        ["help"],
        ["schema"],
    ],
)
def test_role_triage_allows_readonly(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    proj = _make_project(tmp_path)
    assert main(["--role", "triage", "-c", str(proj), *argv]) == 0
    _ = capsys.readouterr()


@pytest.mark.parametrize(
    "argv",
    [
        ["gen"],
        ["lsp"],
        ["regress"],
        ["todo", "done", "smoke#1"],
        ["clean"],
    ],
)
def test_role_triage_denies_restricted_commands(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    proj = _make_project(tmp_path)
    assert main(["--json", "--role", "triage", "-c", str(proj), *argv]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "ROLE_DENIED"


def test_invalid_role_rejected_as_role_denied(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = _make_project(tmp_path)
    assert main(["--json", "--role", "bogus", "-c", str(proj), "list"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "ROLE_DENIED"


def test_ops_and_records_cli_smoke(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = _make_project(tmp_path)

    for cmd in (
        ["-c", str(proj), "config", "--json"],
        ["-c", str(proj), "schema", "results", "--json"],
        ["-c", str(proj), "doctor", "--json"],
        ["-c", str(proj), "help", "verdict", "--json"],
        ["-c", str(proj), "uvm", "diff", "--json"],
        ["-c", str(proj), "lint-style", "--json"],
        ["-c", str(proj), "bug", "add", "smoke", "--title", "clk glitch", "--json"],
        ["-c", str(proj), "bug", "update", "smoke#1", "--status", "fixed", "--json"],
        ["-c", str(proj), "note", "add", "smoke", "--text", "investigated waveform", "--json"],
        ["-c", str(proj), "todo", "add", "smoke", "--title", "add corner seed", "--json"],
        ["-c", str(proj), "todo", "done", "smoke#2", "--json"],
        ["-c", str(proj), "notes", "--json"],
        ["-c", str(proj), "notes", "--next-id", "smoke", "--json"],
        ["-c", str(proj), "progress", "--json"],
        ["-c", str(proj), "doc", "-o", str(proj / "out_docs"), "--json"],
    ):
        rc = main(cmd)
        out = capsys.readouterr().out
        assert rc == 0, f"cmd {cmd} failed: {out}"
        payload = json.loads(out)
        assert payload["ok"] is True

    assert (proj / "out_docs" / "index.md").is_file()
    assert (proj / "out_docs" / "smoke.md").is_file()


def test_record_commands_resolve_case_alias(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    proj = _make_project(tmp_path, 'CASES.append(Case("long_name", alias="tb_000"))')
    argv = ["-c", str(proj), "--json"]
    for cmd, field, expected in (
        (["bug", "add", "tb_000", "--title", "clock glitch"], "ref", "long_name#1"),
        (["bug", "update", "tb_000#1", "--status", "fixed"], "ref", "long_name#1"),
        (["note", "add", "tb_000", "--text", "waveform checked"], "case", "long_name"),
        (["todo", "add", "tb_000", "--title", "add seed"], "ref", "long_name#2"),
        (["todo", "done", "tb_000#2"], "ref", "long_name#2"),
        (["notes", "--next-id", "tb_000"], "case", "long_name"),
    ):
        assert main([*argv, *cmd]) == 0
        assert json.loads(capsys.readouterr().out)["data"][field] == expected
    assert main([*argv, "notes", "--case", "tb_*", "--status", "all"]) == 0
    rows = json.loads(capsys.readouterr().out)["data"]["rows"]
    assert rows and all(row["case"] == "long_name" for row in rows)


def test_cli_report_text_html_output_and_compare(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = _make_project(tmp_path)
    for rid, cur_status in (("r_base", "pass"), ("r_cur", "false_pass")):
        rdir = proj / ".solouvm" / "runs" / rid
        rdir.mkdir(parents=True, exist_ok=True)
        write_plan(
            rdir / "plan.json",
            Plan(
                run_id=rid,
                created_at=datetime(2026, 11, 18, tzinfo=timezone.utc),
                parent_run=None,
                provider="local",
                selection={},
                builds={},
                jobs=[],
                simulator="fake",
                sim_builtin="fake",
            ),
        )
        payload = {
            "schema": 1,
            "run_id": rid,
            "simulator": "fake",
            "judged_at": "2026-11-18T12:00:00+08:00",
            "partial": False,
            "summary": {
                "total": 1,
                "passed": 1 if cur_status == "pass" else 0,
                "by_status": {cur_status: 1},
                "by_category": {"design": 1} if cur_status == "false_pass" else {},
                "duration_s": 1.0,
            },
            "jobs": [
                {
                    "job_id": "smoke__1",
                    "case": "smoke",
                    "seed": 1,
                    "status": cur_status,
                    "judged_status": "pass",
                    "raw_status": "pass",
                    "category": "design" if cur_status == "false_pass" else None,
                    "reason": "clean",
                    "attempts": [{"try": 1, "status": "pass", "duration_s": 1.0, "wave": False}],
                }
            ],
            "signatures": [],
            "waivers": {"used": [], "unused": [], "expired": []},
            "hints": [],
        }
        (rdir / "results.json").write_text(json.dumps(payload), encoding="utf-8")

    # Text report without --compare
    assert main(["-c", str(proj), "report", "--run", "r_cur"]) == 0
    txt_out = capsys.readouterr().out
    assert "Run: r_cur" in txt_out

    # Text report with --compare (default status mode)
    assert main(["-c", str(proj), "report", "--run", "r_cur", "--compare", "r_base"]) == 0
    cmp_out = capsys.readouterr().out
    assert "Compare vs r_base:" in cmp_out
    assert "New failures (1):" in cmp_out
    assert "smoke__1" in cmp_out and "pass -> false_pass" in cmp_out

    # Judged mode ignores triage false_pass
    assert (
        main(
            [
                "-c",
                str(proj),
                "report",
                "--run",
                "r_cur",
                "--compare",
                "r_base",
                "--compare-mode",
                "judged",
            ]
        )
        == 0
    )
    judged_out = capsys.readouterr().out
    assert "New failures (0):" in judged_out

    # HTML output via -o
    html_out = tmp_path / "rep.html"
    assert (
        main(
            [
                "-c",
                str(proj),
                "report",
                "--run",
                "r_cur",
                "--format",
                "html",
                "--compare",
                "r_base",
                "-o",
                str(html_out),
            ]
        )
        == 0
    )
    _ = capsys.readouterr()
    assert "Comparison vs r_base" in html_out.read_text(encoding="utf-8")

    # JSON mode with --compare includes compare object
    assert main(["-c", str(proj), "report", "--run", "r_cur", "--compare", "r_base", "--json"]) == 0
    json_out = json.loads(capsys.readouterr().out)
    assert json_out["ok"] is True
    assert json_out["data"]["compare"]["baseline_run_id"] == "r_base"
    assert json_out["data"]["compare"]["new_failures"][0]["job_id"] == "smoke__1"
    results = proj / ".solouvm/runs/r_base/results.json"
    results.write_text(json.dumps({**json.loads(results.read_text()), "simulator": "other"}))
    for arguments in (["--run", "r_base"], ["--run", "r_cur", "--compare", "r_base"]):
        assert main(["--json", "-c", str(proj), "report", *arguments]) == 2
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "RECORD_INVALID"


def _write_gate_run(
    root: Path,
    run_id: str,
    statuses: dict[str, str],
    *,
    simulator: str = "fake",
    partial: bool = False,
    project: str | None = None,
    recorded_root: str | None = None,
) -> Path:
    directory = root / ".solouvm/runs" / run_id
    stamp = datetime(2026, 11, 18, tzinfo=timezone.utc)
    jobs = [
        Job(
            job_id=f"{case}__1",
            case=case,
            seed=1,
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
            dir=f".solouvm/runs/{run_id}/{case}__1",
        )
        for case in statuses
    ]
    write_plan(
        directory / "plan.json",
        Plan(
            run_id,
            stamp,
            None,
            "local",
            {},
            {"default": "test_build"},
            jobs,
            simulator=simulator,
            sim_builtin="fake",
        ),
    )
    (directory / "env.json").write_text(
        json.dumps(
            {
                "run_id": run_id,
                "project": project or root.name,
                "project_root": recorded_root or str(root.resolve()),
            }
        )
    )
    (directory / "results.json").write_text(
        json.dumps(
            {
                "schema": 1,
                "run_id": run_id,
                "simulator": simulator,
                "judged_at": stamp.isoformat(),
                "partial": partial,
                "summary": {},
                "jobs": [
                    {
                        "job_id": job.job_id,
                        "case": job.case,
                        "seed": job.seed,
                        "status": statuses[job.case],
                        "judged_status": statuses[job.case],
                    }
                    for job in jobs
                ],
            }
        )
    )
    return directory


def _gate_config(root: Path, definitions: dict) -> None:
    (root / "solouvm.local.py").write_text(f"LOCAL = {{'gates': {definitions!r}}}\n")


@pytest.fixture
def gate_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("SOLOUVM_BASELINE_RUN", raising=False)
    root = _make_project(tmp_path)
    _gate_config(root, {"pr": {}})
    return root


def test_html_report_uses_current_plan_and_offline_commands(
    gate_project: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = gate_project
    directory = _write_gate_run(root, "current", {"smoke": "fail"})
    _write_gate_run(root, "base", {"smoke": "pass"})
    plan_path = directory / "plan.json"
    plan = read_plan(plan_path)
    plan.jobs[0].params = {"MESSAGE": "'<&"}
    plan.jobs[0].opts = ["+label=with spaces"]
    plan.jobs[0].env = {"PRIVATE": "private-value"}
    write_plan(plan_path, plan)
    result_path = directory / "results.json"
    result = json.loads(result_path.read_text())
    result["jobs"][0].update(
        chosen_try=2,
        attempts=[{"try": 2}, {"try": 3, "wave": True}],
        first_error={"line": 13, "text": "first failure"},
        signature={"id": "failure", "text": "signature text"},
    )
    result["jobs"].append({**result["jobs"][0], "job_id": "unplanned"})
    result_path.write_text(json.dumps(result))
    args = ["-c", str(root), "report", "--run", "current", "--compare", "base"]
    path = root / "exports" / "report.html"

    assert main([*args, "--format", "html", "-o", str(path)]) == 0
    capsys.readouterr()
    report = path.read_text()
    assert "<h2>Comparison vs base</h2>" in report
    assert "<h2>Failure Signatures</h2>" in report
    assert "First error (line 13)" in report and "try2 (judged)" in report
    assert "Build key: &quot;test_build&quot;" in report
    assert "+label=with spaces" in report and "private-value" not in report
    assert "solouvm log --run=current --try 2 -- smoke__1" in report
    assert "solouvm wave --run=current --try 3 --signals SIGNAL -- smoke__1" in report
    assert "-- unplanned" not in report
    assert "Recorded plan details unavailable." in report
    assert main([*args, "--format", "html"]) == 0
    assert capsys.readouterr().out.rstrip() == report.rstrip()

    assert main([*args, "--json"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["jobs"] == result["jobs"]
    assert "html_context" not in data


def test_cli_gate_baseline(
    gate_project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = gate_project
    for run_id in ("current", "explicit", "env", "configured", "compared"):
        _write_gate_run(root, run_id, {"smoke": "pass"})
    args = ["--json", "-c", str(root), "report", "--run", "current"]

    def check(expected: str, *options: str) -> None:
        assert main([*args, "--gate", "pr", *options]) == 0
        report = json.loads(capsys.readouterr().out)
        assert report["data"]["gate"]["baseline_run_id"] == expected

    _gate_config(root, {"pr": {"baseline": "configured"}})
    monkeypatch.setenv("SOLOUVM_BASELINE_RUN", "env")
    check("explicit", "--baseline", "explicit")
    check("env")
    monkeypatch.setenv("SOLOUVM_BASELINE_RUN", "../invalid-but-shadowed")
    check("explicit", "--baseline", "explicit")
    monkeypatch.delenv("SOLOUVM_BASELINE_RUN")
    check("configured", "--compare", "configured")
    (root / ".solouvm/runs/latest").symlink_to("configured")
    check("configured", "--compare", "latest")
    assert main([*args, "--gate", "pr", "--compare", "compared"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "ARG_CONFLICT"
    _gate_config(root, {"pr": {}})
    check("compared", "--compare", "compared")
    assert main([*args, "--baseline", "explicit"]) == 2
    assert "--baseline requires --gate" in json.loads(capsys.readouterr().out)["error"]["message"]
    assert main([*args, "--gate", "missing"]) == 2
    assert "available gates: pr" in json.loads(capsys.readouterr().out)["error"]["message"]
    assert main([*args, "--gate", "pr", "--gate", "pr"]) == 2
    assert "may only be specified once" in json.loads(capsys.readouterr().out)["error"]["message"]
    assert main(args) == 0
    assert "gate" not in json.loads(capsys.readouterr().out)["data"]


def test_cli_gate_warns_and_can_reject_unverified_build_reuse(gate_project, capsys) -> None:
    _write_gate_run(gate_project, "base", {"smoke": "pass"})
    current = _write_gate_run(gate_project, "current", {"smoke": "pass"})
    results = current / "results.json"
    payload = json.loads(results.read_text())
    reason = "unverified source search: $VIP_HOME"
    payload.update(build_reused_unverified=True, build_reuse_warnings=[reason])
    results.write_text(json.dumps(payload))
    _gate_config(gate_project, {"pr": {}, "strict": {"max_unverified_build_reuse": 0}})
    args = [
        "--json",
        "-c",
        str(gate_project),
        "report",
        "--run",
        "current",
        "--baseline",
        "base",
        "--gate",
    ]
    assert main([*args, "pr"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["data"]["gate"]["status"] == "warn"
    assert {"code": "BUILD_REUSED_UNVERIFIED", "message": reason} in report["warnings"]
    assert main([*args, "strict"]) == 1
    report = json.loads(capsys.readouterr().out)["data"]
    assert report["gate"]["status"] == "fail"
    assert report["gate"]["triggers"][0]["rule"] == "max_unverified_build_reuse"


def test_cli_baseline_errors(gate_project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = gate_project
    current = _write_gate_run(root, "current", {"smoke": "pass"})
    _write_gate_run(root, "different", {"smoke": "pass"}, project="other_project")
    _write_gate_run(root, "other_sim", {"smoke": "pass"}, simulator="other_sim")
    moved = _write_gate_run(root, "moved", {"smoke": "pass"}, recorded_root="/another/checkout")
    corrupt = _write_gate_run(root, "corrupt", {"smoke": "pass"})
    (corrupt / "results.json").write_text("{")
    unknown_project = _write_gate_run(root, "unknown_project", {"smoke": "pass"})
    (unknown_project / "env.json").unlink()
    (current.parent / "alias").symlink_to(moved)
    args = ["--json", "-c", str(root), "report", "--run", "current", "--gate", "pr"]
    for options, code in (
        ([], "BASELINE_MISSING"),
        (["--baseline", "latest"], "BASELINE_INVALID"),
        (["--compare", "latest"], "BASELINE_INVALID"),
        (["--baseline", "alias"], "BASELINE_INVALID"),
        (["--baseline", "../moved"], "BASELINE_INVALID"),
        (["--baseline", "absent"], "BASELINE_NOT_FOUND"),
        (["--baseline", "current"], "BASELINE_SAME_RUN"),
        (["--baseline", "corrupt"], "BASELINE_CORRUPT"),
        (["--baseline", "unknown_project"], "BASELINE_CORRUPT"),
        (["--baseline", "different"], "BASELINE_PROJECT_MISMATCH"),
        (["--baseline", "other_sim"], "BASELINE_SIM_MISMATCH"),
    ):
        assert main([*args, *options]) == 2
        report = json.loads(capsys.readouterr().out)
        assert report["ok"] is False and report["error"]["code"] == code
        assert not (current / "gates").exists()

    assert main([*args, "--baseline", "moved"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["data"]["gate"]["status"] == "warn"
    assert [item["code"] for item in report["warnings"]] == ["GATE_ROOT_MISMATCH"]

    for policy, status, exit_code in (("fail", "fail", 1), ("warn", "warn", 0)):
        _gate_config(root, {"pr": {"on_missing_baseline": policy}})
        assert main(args) == exit_code
        report = json.loads(capsys.readouterr().out)
        gate = report["data"]["gate"]
        assert report["ok"] is True and gate["status"] == status
        assert gate["baseline_status"] == "missing" and gate["baseline_run_id"] is None
        if policy == "fail":
            assert gate["triggers"] == [
                {
                    "rule": "missing_baseline",
                    "actual": 0,
                    "limit": None,
                    "baseline": None,
                    "jobs": [],
                }
            ]
        else:
            assert gate["triggers"] == []
            assert report["warnings"][0]["code"] == "BASELINE_MISSING"


def test_report_gate_buckets(gate_project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = gate_project
    baseline = {
        "passing": "pass",
        "new_design": "pass",
        "still_failing": "fail",
        "timed": "pass",
        "env": "xfail",
        "other": "pass",
        "expected": "pass",
        "bad_baseline": "skip",
        "old_fail_timed": "fail",
        "old_fail_env": "fail",
        "skipped": "pass",
    }
    statuses = {
        "passing": "pass",
        "new_design": "false_pass",
        "still_failing": "fail",
        "timed": "timeout",
        "env": "error",
        "other": "custom",
        "expected": "xfail",
        "bad_baseline": "xpass",
        "old_fail_timed": "killed",
        "old_fail_env": "error",
        "skipped": "skip",
    }
    _write_gate_run(root, "base", baseline)
    current = _write_gate_run(root, "current", statuses)
    results_path = current / "results.json"
    results = json.loads(results_path.read_text())
    passing, expected = results["jobs"][0], results["jobs"][6]
    passing["chosen_try"] = 1
    expected["attempts"] = [{"try": 3}]
    results["jobs"].extend(
        [
            {**passing, "chosen_try": None, "status": "fail", "attempts": [{"try": 8}]},
            {**expected, "status": "fail", "attempts": [{"try": 2}]},
        ]
    )
    results_path.write_text(json.dumps(results))
    _gate_config(
        root,
        {
            "pr": dict.fromkeys(
                (
                    "max_new_incomplete",
                    "max_new_env_fail",
                    "max_incomplete",
                    "max_env_fail",
                    "max_xfail",
                ),
                0,
            )
        },
    )
    args = ["--json", "-c", str(root), "report", "--run", "current", "--gate", "pr"]
    assert main([*args, "--baseline", "base"]) == 1
    gate = json.loads(capsys.readouterr().out)["data"]["gate"]
    assert gate["counts"] == {
        "pass": 1,
        "skip": 1,
        "xfail": 1,
        "design": 3,
        "incomplete": 2,
        "env": 2,
        "other": 1,
    }
    assert sum(gate["counts"].values()) == gate["scope"]["current_jobs"] == 11
    assert gate["scope"]["duplicates"] == 2
    assert gate["migrations"] == {
        "new_design_fail": ["new_design__1"],
        "unbaselined": ["bad_baseline__1"],
        "still_failing": ["still_failing__1"],
        "regressed_to_incomplete": ["timed__1"],
        "regressed_to_env": ["env__1", "other__1"],
        "newly_xfailed": ["expected__1"],
    }
    assert {item["rule"]: item["actual"] for item in gate["triggers"]} == {
        "max_new_design_fail": 1,
        "max_unbaselined_design_fail": 1,
        "max_incomplete": 2,
        "max_env_fail": 3,
        "max_new_incomplete": 1,
        "max_new_env_fail": 2,
        "max_xfail": 1,
    }
    _write_gate_run(root, "no_overlap", {"elsewhere": "pass"})
    assert main([*args, "--baseline", "no_overlap"]) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["data"]["gate"]["baseline_status"] == "ok"
    assert report["warnings"][0]["code"] == "GATE_NO_COMMON_JOBS"
    _write_gate_run(root, "unrelated", {"smoke": "pass"})
    unrelated_args = [*args[:5], "unrelated", *args[6:]]
    assert main([*unrelated_args, "--baseline", "no_overlap"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["data"]["gate"]["status"] == "warn"
    assert report["warnings"][0]["code"] == "GATE_NO_COMMON_JOBS"


def test_report_gate_judged_mode(gate_project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = gate_project
    baseline = _write_gate_run(root, "base", {"smoke": "pass", "expected": "xfail"})
    current = _write_gate_run(root, "current", {"smoke": "false_pass", "expected": "xfail"})
    path = current / "results.json"
    results = json.loads(path.read_text())
    results["jobs"][0]["judged_status"] = "pass"
    path.write_text(json.dumps(results))
    _gate_config(root, {"pr": {"compare_mode": "judged", "max_xfail": 0}})
    args = ["--json", "-c", str(root), "report", "--run", "current", "--gate", "pr"]
    assert main([*args, "--baseline", "base"]) == 0
    gate = json.loads(capsys.readouterr().out)["data"]["gate"]
    assert gate["counts"]["xfail"] == 0
    assert gate["counts"]["pass"] == gate["counts"]["design"] == 1
    assert gate["migrations"]["still_failing"] == ["expected__1"]
    base_path = baseline / "results.json"
    base_results = json.loads(base_path.read_text())
    del base_results["jobs"][0]["judged_status"]
    base_path.write_text(json.dumps(base_results))
    assert main([*args, "--baseline", "base"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "BASELINE_CORRUPT" and "judged_status" in error["message"]


def test_output_parity(gate_project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = gate_project
    _write_gate_run(root, "base", {"smoke": "pass"})
    _write_gate_run(root, "current", {"smoke": "fail"})
    args = [
        "-c",
        str(root),
        "report",
        "--run",
        "current",
        "--gate",
        "pr",
        "--baseline",
        "base",
    ]
    path = root / "export.json"
    assert main([*args, "--json", "-o", str(path)]) == 1
    stdout = capsys.readouterr().out
    assert path.read_text() == stdout
    report = json.loads(stdout)
    gate = report["data"]["gate"]
    assert report["ok"] is True and gate["status"] == "fail"
    for fmt in ("text", "html", "junit", "json"):
        output_path = root / f"out.{fmt}"
        assert main([*args, "--format", fmt, "-o", str(output_path)]) == 1
        rendered = capsys.readouterr().out
        assert output_path.read_text() == rendered
        if fmt == "junit":
            suite = ET.fromstring(rendered)
            properties = {
                item.get("name"): item.get("value")
                for item in suite.findall("./properties/property")
            }
            assert properties["gate.status"] == "fail"
            assert json.loads(properties["gate.counts"]) == gate["counts"]
            assert json.loads(properties["gate.triggers"]) == gate["triggers"]
            assert len(suite.findall("testcase")) == 1
        elif fmt == "json":
            assert rendered == stdout
        else:
            assert f"Counts: {json.dumps(gate['counts'])}" in html.unescape(rendered)
            assert f"Triggers: {json.dumps(gate['triggers'])}" in html.unescape(rendered)
            if fmt == "html":
                assert "<h2>CI Gate</h2>" in rendered
                assert "<h2>Failure Signatures</h2>" in rendered
                assert "Build key: &quot;test_build&quot;" in rendered
    assert main([*args[:-1], "absent", "--json", "-o", str(path)]) == 2
    error_stdout = capsys.readouterr().out
    assert path.read_text() == error_stdout
    error = json.loads(error_stdout)
    assert error["ok"] is False and error["error"]["code"] == "BASELINE_NOT_FOUND"


def test_cli_gate_snapshot_warnings(
    gate_project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = gate_project
    _write_gate_run(root, "base", {"smoke": "pass"})
    current = _write_gate_run(root, "current", {"smoke": "pass"}, partial=True)
    args = [
        "--json",
        "-c",
        str(root),
        "report",
        "--run",
        "current",
        "--gate",
        "pr",
        "--baseline",
        "base",
    ]
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["data"]["gate"]["status"] == "warn"
    assert [item["code"] for item in report["warnings"]] == ["GATE_RUN_NOT_FINAL"]
    assert not (current / "gates").exists()
    _write_gate_run(root, "current", {"smoke": "pass"})

    def denied_link(*args):
        raise PermissionError("snapshot storage is read-only")

    monkeypatch.setattr(gates.os, "link", denied_link)
    assert main(args) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["data"]["gate"]["status"] == "warn"
    assert [item["code"] for item in report["warnings"]] == ["GATE_DIR_READONLY"]
    assert list((current / "gates").iterdir()) == []

    _write_gate_run(root, "current", {"smoke": "fail"})
    assert main(args) == 1
    assert json.loads(capsys.readouterr().out)["data"]["gate"]["status"] == "fail"


def test_compare_golden(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _make_project(tmp_path)
    _write_gate_run(root, "current", {"smoke": "fail"})
    _write_gate_run(root, "base", {"smoke": "pass"})
    expected = {
        "schema": 1,
        "command": "report",
        "ok": True,
        "data": {
            "schema": 1,
            "run_id": "current",
            "simulator": "fake",
            "judged_at": "2026-11-18T00:00:00+00:00",
            "partial": False,
            "summary": {},
            "jobs": [
                {
                    "job_id": "smoke__1",
                    "case": "smoke",
                    "seed": 1,
                    "status": "fail",
                    "judged_status": "fail",
                }
            ],
            "legacy": False,
            "sim_builtin": "fake",
            "compare": {
                "baseline_run_id": "base",
                "new_failures": [
                    {
                        "job_id": "smoke__1",
                        "case": "smoke",
                        "seed": 1,
                        "status": "fail",
                        "prev_status": "pass",
                        "reason": "",
                    }
                ],
                "newly_fixed": [],
                "still_failing": [],
            },
        },
        "truncated": None,
        "next": [],
    }
    args = ["--json", "-c", str(root), "report", "--run", "current", "--compare", "base"]
    for definitions in ({}, {"pr": {"baseline": "absent"}}):
        _gate_config(root, definitions)
        assert main(args) == 0
        assert capsys.readouterr().out == json.dumps(expected, indent=2, ensure_ascii=False) + "\n"
        plain = {**expected, "data": {k: v for k, v in expected["data"].items() if k != "compare"}}
        assert main(args[:-2]) == 0
        assert capsys.readouterr().out == json.dumps(plain, indent=2, ensure_ascii=False) + "\n"


def test_cli_shard_seed_reconstructs_random_plan(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    extra = 'CASES.append(Case(name="extra", uvm_test="axi_smoke_test"))\n'
    proj = _make_project(tmp_path, extra)

    assert (
        main(["--json", "-c", str(proj), "plan", "--seeds", "random:4", "--shard-seed", "s1"]) == 0
    )
    full = json.loads(capsys.readouterr().out)
    assert (
        main(
            [
                "--json",
                "-c",
                str(proj),
                "plan",
                "--seeds",
                "random:4",
                "--shard-seed",
                "s1",
                "--shard",
                "1/2",
            ]
        )
        == 0
    )
    s1 = json.loads(capsys.readouterr().out)
    assert (
        main(
            [
                "--json",
                "-c",
                str(proj),
                "plan",
                "--seeds",
                "random:4",
                "--shard-seed",
                "s1",
                "--shard",
                "2/2",
            ]
        )
        == 0
    )
    s2 = json.loads(capsys.readouterr().out)

    full_ids = [j["job_id"] for j in full["data"]["jobs"]]
    ids1 = [j["job_id"] for j in s1["data"]["jobs"]]
    ids2 = [j["job_id"] for j in s2["data"]["jobs"]]
    assert len(full_ids) == 8
    assert len(ids1) == 4 and len(ids2) == 4
    assert set(ids1).isdisjoint(set(ids2))
    assert set(ids1) | set(ids2) == set(full_ids)


def test_cli_invalid_budget_and_max_fail_return_structured_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = _make_project(tmp_path)

    rc_budget = main(["--json", "-c", str(proj), "regress", "--budget", "bogus"])
    captured = capsys.readouterr()
    assert rc_budget == 2
    assert "Traceback" not in captured.err
    err_b = json.loads(captured.out)
    assert err_b["ok"] is False
    assert err_b["error"]["code"] == "CFG_INVALID"
    assert "--budget" in err_b["error"]["message"]

    rc_run_budget = main(["--json", "-c", str(proj), "run", "--case", "smoke", "--budget", "bogus"])
    captured_run = capsys.readouterr()
    assert rc_run_budget == 2
    assert "Traceback" not in captured_run.err
    err_run = json.loads(captured_run.out)
    assert err_run["ok"] is False
    assert err_run["error"]["code"] == "CFG_INVALID"
    assert "--budget" in err_run["error"]["message"]

    rc_mf = main(["--json", "-c", str(proj), "regress", "--max-fail", "0"])
    captured2 = capsys.readouterr()
    assert rc_mf == 2
    err_m = json.loads(captured2.out)
    assert err_m["ok"] is False
    assert err_m["error"]["code"] == "CFG_INVALID"
    assert "--max-fail" in err_m["error"]["message"]


@pytest.fixture
def use_build_project(tmp_path, monkeypatch, capsys):
    root = _make_project(tmp_path)
    (root / "case.py").write_text(
        'from solouvm import Case\nCASES = [Case(name="smoke", expect=[])]\n',
        encoding="utf-8",
    )
    compiler = root / "compiler.sh"
    compiler.write_text(
        'echo compile >> "$SOLOUVM_ROOT/compile-count"\n'
        "pwd > compiled-path\n"
        'echo "fake compiler completed"\n',
        encoding="utf-8",
    )
    simulator = root / "simulator.sh"
    simulator.write_text(
        'cat "$1/compiled-path" || exit 2\necho "SOLOUVM_DONE status=pass"\n',
        encoding="utf-8",
    )
    config = root / "solouvm.conf.py"
    config.write_text(
        textwrap.dedent(
            f"""\
            CFG = {{
                "top": "tb_top",
                "simulators": [{{
                    "name": "fake", "builtin": "fake",
                    "overrides": {{
                        "build": "bash {compiler}",
                        "run": "bash {simulator} {{build_dir}}",
                    }},
                }}],
                "builds": {{"default": {{}}, "other": {{}}}},
                "regress": {{"jobs": 1}},
            }}
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("SOLOUVM_RUN_ID", "source")
    assert main(["-c", str(root), "run", "-i", "smoke", "-s", "1"]) == 0
    capsys.readouterr()
    source_path = root / ".solouvm/runs/source/plan.json"
    source = read_plan(source_path)
    directory = root / build_path("default", "fake", source.builds["default"])
    return root, source_path, directory


def test_cli_use_build_from_runs_historical_key_without_compiling(
    use_build_project, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root, source_path, build_dir = use_build_project
    (build_dir / ".b-root").unlink()
    source_bytes = source_path.read_bytes()
    source_build = {path.name: path.read_bytes() for path in build_dir.iterdir() if path.is_file()}
    key = build_dir.name
    config = root / "solouvm.conf.py"
    config.write_text(
        config.read_text().replace('compiler.sh"', 'compiler.sh changed"'),
        encoding="utf-8",
    )
    cases = [
        ("implicit", "source", ["run", "-i", "smoke", "-s", "2", "-ru"]),
        ("explicit", "source", ["run", "-i", "smoke", "-s", "3", "-ru", "source"]),
        ("regression", "explicit", ["regress", "-s", "4", "--use-build-from", "latest"]),
        ("repeat", "regression", ["rerun", "--status", "pass", "-ru"]),
    ]
    for run_id, source_id, argv in cases:
        monkeypatch.setenv("SOLOUVM_RUN_ID", run_id)
        assert main(["-c", str(root), *argv]) == 0
        terminal = capsys.readouterr().out
        reuse_lines = [
            line.split(maxsplit=1) for line in terminal.splitlines() if "reusing build from" in line
        ]
        assert reuse_lines == [["[info]", f"reusing build from {source_id}: default={key}"]]
        run_path = source_path.parent.parent / run_id
        data = json.loads((run_path / "plan.json").read_text())
        assert data["build_source"] == {"run_id": source_id, "builds": {"default": key}}
        assert data["builds"] == {"default": key}
        job_log = root / data["jobs"][0]["dir"] / "try1" / "sim.log"
        assert str(build_dir) in job_log.read_text()
        assert (root / "compile-count").read_text() == "compile\n"
    assert source_path.read_bytes() == source_bytes
    assert {path.name: path.read_bytes() for path in build_dir.iterdir() if path.is_file()} == (
        source_build
    )

    monkeypatch.setenv("SOLOUVM_RUN_ID", "normal")
    assert main(["-c", str(root), "run", "-i", "smoke", "-s", "3"]) == 0
    data = json.loads((source_path.parent.parent / "normal/plan.json").read_text())
    assert "build_source" not in data
    assert data["builds"]["default"] != key
    assert (root / "compile-count").read_text() == "compile\ncompile\n"
    assert "reusing build from" not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("failure", "code", "message"),
    [
        ("missing-run", "RUN_NOT_FOUND", "missing"),
        ("legacy", "CFG_INVALID", "legacy"),
        ("simulator", "CFG_INVALID", "simulator"),
        ("sim_builtin", "CFG_INVALID", "vcs"),
        ("missing-mode", "CFG_INVALID", "no key for mode 'default'"),
        ("missing-marker", "CFG_INVALID", "/.ok"),
        ("rebuild", "CFG_INVALID", "--rebuild"),
    ],
)
def test_cli_use_build_from_fails_without_compiling(
    use_build_project, monkeypatch, capsys, failure: str, code: str, message: str
) -> None:
    root, source_path, build_dir = use_build_project
    data = json.loads(source_path.read_text())
    args = ["-ru", "source"]
    if failure == "missing-run":
        args = ["-ru", "missing"]
    elif failure == "legacy":
        data["schema"] = 1
        del data["simulator"], data["sim_builtin"]
    elif failure == "simulator":
        data["simulator"] = "other"
    elif failure == "sim_builtin":
        data["sim_builtin"] = "vcs"
    elif failure == "missing-mode":
        data["builds"] = {"other": data["builds"]["default"]}
    elif failure == "missing-marker":
        (build_dir / ".ok").unlink()
    else:
        args.append("--rebuild")
    source_path.write_text(json.dumps(data), encoding="utf-8")
    monkeypatch.setenv("SOLOUVM_RUN_ID", "rejected")
    assert main(["--json", "-c", str(root), "run", "-i", "smoke", *args]) == 2
    envelope = json.loads(capsys.readouterr().out)
    assert envelope["error"]["code"] == code
    assert message in envelope["error"]["message"]
    assert not (source_path.parent.parent / "rejected").exists()
    assert (root / "compile-count").read_text() == "compile\n"


@pytest.mark.parametrize("command", ["build", "gen", "plan"])
@pytest.mark.parametrize("option", ["-ru", "--use-build-from"])
def test_cli_use_build_from_rejected_for_non_run_commands(capsys, command, option) -> None:
    with pytest.raises(SystemExit) as err:
        main([command, option])
    assert err.value.code == 2
    assert f"unrecognized arguments: {option}" in capsys.readouterr().err


def test_cli_use_build_from_json_preserves_stage_order(
    use_build_project, monkeypatch, capsys
) -> None:
    root, _, build_dir = use_build_project
    monkeypatch.setenv("SOLOUVM_RUN_ID", "json-reuse")
    assert main(["--json", "-c", str(root), "run", "-i", "smoke", "-ru"]) == 0
    event_text, separator, envelope_text = capsys.readouterr().out.partition("\n{\n")
    assert separator
    events = [json.loads(line) for line in event_text.splitlines()]
    envelope = json.loads("{\n" + envelope_text)
    assert envelope["ok"] is True
    assert [event["stage"] for event in events if event["event"] == "stage_start"] == [
        "gen",
        "push",
        "build",
        "run",
        "judge",
    ]
    cached = [event for event in events if event["event"] == "build_cached"]
    assert len(cached) == 1
    assert cached[0]["build_source"] == "source"
    assert cached[0]["build_key"] == build_dir.name
    assert not any(event["event"] in {"build_start", "build_done"} for event in events)
    assert (root / "compile-count").read_text() == "compile\n"


def test_cli_post_run_commands_follow_plan_provider(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proj = _make_project(tmp_path / "proj")
    alt_root = tmp_path / "alt_remote"
    alt_root.mkdir()
    (proj / "alt_prov.py").write_text(
        textwrap.dedent(
            """\
            from solouvm.providers.transport_local import LocalTransport


            class AltTransport(LocalTransport):
                kind = "alt_local"

                def __init__(self, cfg):
                    super().__init__(root=cfg["workdir"])
            """
        ),
        encoding="utf-8",
    )
    (proj / "solouvm.conf.py").write_text(
        textwrap.dedent(
            f"""\
            CFG = {{
                "simulators": [{{"name": "fake", "builtin": "fake"}}],
                "top": "tb_top",
                "plugins": ["alt_prov.AltTransport"],
                "provider": "local",
                "providers": {{
                    "local": {{}},
                    "alt": {{"transport": {{"kind": "alt_local", "workdir": {str(alt_root)!r}}}}},
                }},
            }}
            """
        ),
        encoding="utf-8",
    )

    run_id = "r_alt"
    plan = Plan(
        run_id=run_id,
        created_at=datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc),
        parent_run=None,
        provider="alt",
        simulator="fake",
        sim_builtin="fake",
        selection={},
        builds={"default": "b1"},
        jobs=[
            Job(
                job_id="smoke__1",
                case="smoke",
                seed=1,
                build="default",
                uvm_test="axi_smoke_test",
                params={},
                opts=[],
                env={},
                timeout_s=60.0,
                hang_s=None,
                retry=0,
                expect_fail=False,
                tags=(),
                dir=f".solouvm/runs/{run_id}/smoke__1",
            )
        ],
    )
    write_plan(proj / ".solouvm" / "runs" / run_id / "plan.json", plan)

    ok_file = alt_root / ".solouvm" / "build" / "default" / "fake" / "b1" / ".ok"
    ok_file.parent.mkdir(parents=True, exist_ok=True)
    ok_file.write_text("", encoding="utf-8")

    try_dir = alt_root / ".solouvm" / "runs" / run_id / "smoke__1" / "try1"
    try_dir.mkdir(parents=True, exist_ok=True)
    (try_dir / "job.facts").write_text(
        "schema=1\n"
        "generator=solouvm 0.1.0\n"
        "kind=job\n"
        f"run_id={run_id}\n"
        "job_id=smoke__1\n"
        "try=1\n"
        "host=altbox\n"
        "pid=123\n"
        "timeout_impl=timeout\n"
        "started_at=2026-11-20T12:00:00+00:00\n"
        "state=done\n"
        "rc=0\n"
        "signal=\n"
        "timed_out=0\n"
        "hung=0\n"
        "finished_at=2026-11-20T12:00:01+00:00\n"
        "duration_s=1.0\n",
        encoding="utf-8",
    )
    (try_dir / "sim.log").write_text("SOLOUVM_DONE status=pass\n", encoding="utf-8")
    (try_dir / "wave.vcd").write_text(
        "$timescale 1ns $end\n"
        "$scope module tb $end\n"
        "$var wire 1 ! sig $end\n"
        "$upscope $end\n"
        "$enddefinitions $end\n"
        "#0\n"
        "1!\n",
        encoding="utf-8",
    )

    assert main(["--json", "-c", str(proj), "status", "--run", run_id]) == 0
    st = json.loads(capsys.readouterr().out)
    assert st["data"]["summary"]["done"] == 1

    assert main(["--json", "-c", str(proj), "log", "smoke__1", "--run", run_id]) == 0
    lg = json.loads(capsys.readouterr().out)
    assert "SOLOUVM_DONE" in lg["data"]["lines"][0]["text"]

    assert (
        main(
            ["--json", "-c", str(proj), "wave", "smoke__1", "--signals", "tb.sig", "--run", run_id]
        )
        == 0
    )
    wv = json.loads(capsys.readouterr().out)
    assert wv["data"]["rows"][0]["values"] == {"tb.sig": "1"}
    assert (
        main(
            [
                "--json",
                "-c",
                str(proj),
                "--provider",
                "local",
                "wave",
                "smoke__1",
                "--signals",
                "tb.sig",
                "--run",
                run_id,
            ]
        )
        == 2
    )
    _ = capsys.readouterr()

    # Case expect in init_project expects AXI_SCB/sim_time; test with explicit empty expect
    (proj / "case.py").write_text(
        'from solouvm import Case\nCASES = [Case(name="smoke", expect=[])]\n',
        encoding="utf-8",
    )
    assert main(["--json", "-c", str(proj), "judge", "--run", run_id]) == 0
    jg = json.loads(capsys.readouterr().out)
    assert jg["data"]["summary"]["passed"] == 1

    # Explicit --provider local overrides plan.provider and sees missing remote artifacts
    assert main(["--json", "-c", str(proj), "--provider", "local", "judge", "--run", run_id]) == 2
    _ = capsys.readouterr()
    assert main(["--json", "-c", str(proj), "judge", "--run", run_id]) == 0
    _ = capsys.readouterr()

    plan.packages = ["previous"]
    write_plan(proj / ".solouvm" / "runs" / run_id / "plan.json", plan)
    for command in (["status"], ["log", "smoke__1"], ["report"]):
        assert main(["--json", "-c", str(proj), *command, "--run", run_id]) == 0
        assert json.loads(capsys.readouterr().out)["ok"]
    stop_providers: list[str] = []

    def _stub_stop(**kwargs):
        stop_providers.append(kwargs["provider"].name)
        return {"run_id": kwargs["run_id"]}

    monkeypatch.setattr(pipeline, "stop_run", _stub_stop)
    assert main(["--json", "-c", str(proj), "stop", "--run", run_id]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["run_id"] == run_id
    assert main(["--json", "-c", str(proj), "--provider", "local", "stop", "--run", run_id]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["run_id"] == run_id
    assert stop_providers == ["alt", "local"]
    assert main(["--json", "-c", str(proj), "judge", "--run", run_id]) == 2
    assert "used packages" in json.loads(capsys.readouterr().out)["error"]["message"]

    assert main(["--json", "-c", str(proj), "clean", "--passed-jobs"]) == 0
    log = try_dir / "sim.log"
    assert json.loads(capsys.readouterr().out)["data"]["removed"] == [
        log.relative_to(alt_root).as_posix()
    ]
    assert not log.exists()
    assert (try_dir / "job.facts").is_file()


def test_doctor_streams_human_checks_before_summary_and_json_single_envelope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = _make_project(tmp_path)

    # Human mode: each check is emitted immediately before the next check runs
    emitted_at_step: list[str] = []
    streamed_checks: list[tuple[str, str]] = []
    real_run_doctor = __import__("solouvm.ops", fromlist=["run_doctor"]).run_doctor

    def _recording_run_doctor(cfg, prov, on_check=None):
        def _wrapped(chk):
            if on_check is not None:
                on_check(chk)
            name = f"[sim=fake] {chk.name}"
            chunk = capsys.readouterr().out
            assert f"({chk.location}) {name}:" in chunk
            streamed_checks.append((chk.location, name))
            emitted_at_step.append(chunk)

        return real_run_doctor(cfg, prov, on_check=_wrapped)

    monkeypatch.setattr("solouvm.cli.run_doctor", _recording_run_doctor)
    assert main(["-c", str(proj), "doctor"]) == 0
    trailing = capsys.readouterr().out

    assert len(emitted_at_step) >= 5
    assert all(chunk.strip() for chunk in emitted_at_step)
    assert "(A) [sim=fake] python:" in emitted_at_step[0]
    assert all("checks passed" not in chunk for chunk in emitted_at_step)

    full_human = "".join(emitted_at_step) + trailing
    lines = full_human.splitlines()
    summary_indices = [i for i, ln in enumerate(lines) if "checks passed" in ln]
    assert summary_indices == [len(lines) - 1]
    assert lines[summary_indices[0] - 1] == ""
    assert f"{len(emitted_at_step)}/{len(emitted_at_step)} checks passed" in lines[-1] or (
        f"/{len(emitted_at_step)} checks passed" in lines[-1]
    )

    monkeypatch.setattr("solouvm.cli.run_doctor", real_run_doctor)
    assert main(["-c", str(proj), "doctor", "--json"]) == 0
    raw_json = capsys.readouterr().out.strip()
    payload, end = json.JSONDecoder().raw_decode(raw_json)
    assert end == len(raw_json)
    assert payload["command"] == "doctor"
    assert payload["ok"] is True
    assert payload["data"]["ok"] is True
    data = payload["data"]
    checks = data["checks"]
    assert checks[0]["name"] == "[sim=fake] python"
    assert checks[0]["layer"] == "control_host"
    assert set(checks[0]) == {"name", "location", "ok", "detail", "hint", "required", "layer"}
    assert data["failed_layer"] is None
    assert data["summary"] == {"workdir": str(proj.resolve()), "tool_version": "FAKE-SIM 1.0"}

    json_only_names = {
        f"[sim=fake] {name}" for name in ("transport", "workdir", "simulator_version")
    }
    checks_by_name = {check["name"]: check for check in checks}
    for name in json_only_names | {"[sim=fake] b_tools"}:
        check = checks_by_name[name]
        assert (check["location"], check["layer"], check["ok"]) == ("B", "exec_host", True)

    legacy_names = {"[sim=fake] b_tools": "[sim=fake] b_tools_and_workdir"}
    assert [
        (check["location"], legacy_names.get(check["name"], check["name"]))
        for check in checks
        if check["name"] not in json_only_names
    ] == streamed_checks


def test_doctor_human_streams_completed_checks_on_ssh_early_return(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from dataclasses import replace

    proj = _make_project(tmp_path)
    (proj / "solouvm.conf.py").write_text(
        "CFG = {\n"
        '    "top": "tb_top",\n'
        '    "simulators": [{"name": "fake", "builtin": "fake"}],\n'
        '    "provider": "remote",\n'
        '    "providers": {\n'
        '        "remote": {\n'
        '            "transport": {"kind": "ssh", "host": "dead-host", "workdir": "/work"},\n'
        '            "sync": {"kind": "none"},\n'
        '            "launcher": {"kind": "make"},\n'
        "        }\n"
        "    },\n"
        "}\n",
        encoding="utf-8",
    )

    class _FailSSH:
        kind = "ssh"

        def exec_capture(self, argv, *, cwd=".", check=True):
            return 255, "", "ssh connect failed"

    real_get_provider = __import__("solouvm.cli", fromlist=["get_provider"]).get_provider
    monkeypatch.setattr(
        "solouvm.cli.get_provider",
        lambda cfg, *a, **kw: replace(real_get_provider(cfg, *a, **kw), transport=_FailSSH()),
    )

    assert main(["-c", str(proj), "doctor"]) == 2
    out = capsys.readouterr().out
    lines = out.splitlines()
    assert any("(A) [sim=fake] python:" in ln for ln in lines)
    assert any("[error] (B) [sim=fake] transport: ssh check failed" in ln for ln in lines)
    assert not any("b_tools_and_workdir" in ln for ln in lines)
    assert lines[-1].endswith("checks passed")
    assert sum(1 for ln in lines if "checks passed" in ln) == 1


def test_human_summary_singular_and_plural(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = _make_project(tmp_path)

    # Single case / single job
    assert main(["-c", str(proj), "list"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "[info]  1 case"

    assert main(["-c", str(proj), "plan"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "[info]  1 job from 1 case"

    assert main(["-c", str(proj), "gen"]) == 0
    gen_single = capsys.readouterr().out
    assert "(1 job)\n" in gen_single

    # Multiple seeds on single case -> plural jobs, singular case
    assert main(["-c", str(proj), "plan", "--seeds", "1,2"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "[info]  2 jobs from 1 case"

    assert main(["-c", str(proj), "gen", "--seeds", "1,2"]) == 0
    gen_multi = capsys.readouterr().out
    assert "(2 jobs)\n" in gen_multi

    # Multiple cases / multiple jobs
    cfile = proj / "case.py"
    cfile.write_text(
        cfile.read_text(encoding="utf-8") + '\nCASES.append(Case(name="burst"))\n',
        encoding="utf-8",
    )
    assert main(["-c", str(proj), "list"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "[info]  2 cases"

    assert main(["-c", str(proj), "plan"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "[info]  2 jobs from 2 cases"

    # Zero cases (--allow-empty) -> plural
    assert main(["-c", str(proj), "list", "--owner", "missing", "--allow-empty"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "[info]  0 cases"

    assert main(["-c", str(proj), "plan", "--tag", "missing", "--allow-empty"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "[info]  0 jobs from 0 cases"

    # JSON mode remains unaffected
    assert main(["-c", str(proj), "plan", "--case", "smoke", "--json"]) == 0
    plan_json = json.loads(capsys.readouterr().out)
    assert plan_json["ok"] is True
    assert plan_json["data"]["total_jobs"] == 1
    assert plan_json["data"]["total_cases"] == 1

    assert main(["-c", str(proj), "list", "--case", "smoke", "--json"]) == 0
    list_json = json.loads(capsys.readouterr().out)
    assert list_json["ok"] is True
    assert list_json["data"]["total_cases"] == 1


def test_lsp_cli_dispatch_json_and_run_does_not_create_lsp(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj = _make_project(tmp_path)

    assert main(["-c", str(proj), "run", "--case", "smoke", "--json"]) == 0
    capsys.readouterr()
    assert not (proj / ".solouvm" / "lsp").exists()
    assert not (proj / ".slang").exists()

    assert main(["-c", str(proj), "lsp", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["command"] == "lsp"
    assert payload["data"]["files"] == [
        ".solouvm/lsp/filelist.f",
        ".solouvm/lsp/filelist.rtl.f",
        ".slang/server.json",
    ]
    assert (proj / ".solouvm" / "lsp" / "filelist.f").is_file()
    assert (proj / ".solouvm" / "lsp" / "filelist.rtl.f").is_file()
    assert (proj / ".slang" / "server.json").is_file()
