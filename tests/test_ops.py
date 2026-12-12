"""Tests for solouvm.ops: validate, config view, schema, doctor and help."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from solouvm.cli import main
from solouvm.config import load_config
from solouvm.errors import ConfigError, InfraError
from solouvm.init import init_project
from solouvm.ops import (
    SCHEMAS,
    DoctorCheck,
    format_doctor,
    format_doctor_check,
    format_doctor_summary,
    format_show_config,
    get_schema,
    run_doctor,
    show_config,
    show_help,
    validate_project,
)
from solouvm.providers import get_provider


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


def _minimal_project(root: Path) -> Path:
    init_project(root=root, simulator="fake", bare=False, agents=None)
    return root


# ---------------------------------------------------------------- validate (Z-10)


def test_validate_initialized_project_clean(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    report = validate_project(root)
    assert report.ok
    assert report.errors == []
    assert report.warnings == []
    assert report.format_text().endswith("0 errors, 0 warnings")


def test_validate_simulator_specific_cases(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(
        root / "solouvm.local.py",
        """\
        LOCAL = {"default_simulator": "fake", "simulators": [
            {"name": "fake", "builtin": "fake"},
            {"name": "questa", "builtin": "fake", "builds": {"debug": {}}},
        ]}
        """,
    )
    case_file = root / "case.py"
    cases = """\
        from solouvm import Case

        CASES = [
            Case("shared"),
            Case("per_sim", sims=("fake",)),
            Case("per_sim", sims=("questa",), build="debug"),
        ]
    """
    _write(case_file, cases)
    args = ["-c", str(root), "validate", "--json"]
    for sim_args in (["--sim", "fake"], ["--sim", "questa"], []):
        assert main([*args, *sim_args]) == 0
        data = json.loads(capsys.readouterr().out)["data"]
        assert data["valid"] is True
        assert data["issues"] == []

    with case_file.open("a", encoding="utf-8") as handle:
        handle.write('CASES.append(Case("broken", sims=("questa",), build="typo"))\n')
    assert main(args) == 2
    [issue] = json.loads(capsys.readouterr().out)["data"]["issues"]
    assert issue["code"] == "CASE_INVALID"
    assert issue["file"] == "case.py"
    assert issue["line"] == 8
    assert issue["message"].startswith("[sim=questa]")
    assert "unknown build mode 'typo'" in issue["message"]


@pytest.mark.parametrize(
    ("case_expr", "option_index"),
    [
        ('Case(name="smoke", opts=["{roto}"])', 0),
        ('Suite(name="suite", opts=["{roto}"], cases=[Case(name="smoke")])', 0),
        (
            'Suite(name="suite", opts=["{seed}"], cases=[Case(name="smoke", opts=["{roto}"])])',
            1,
        ),
    ],
)
def test_validate_reports_invalid_case_opts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    case_expr: str,
    option_index: int,
) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(root / "case.py", f"from solouvm import Case, Suite\nCASE = {case_expr}\n")

    assert main(["-c", str(root), "--json", "validate"]) == 2
    data = json.loads(capsys.readouterr().out)["data"]
    assert not data["valid"]
    [issue] = data["issues"]
    assert issue["severity"] == "error"
    assert issue["code"] == "CFG_INVALID"
    assert issue["file"] == "case.py"
    assert f"case 'smoke'.opts[{option_index}]" in issue["message"]
    assert "unknown or out-of-scope placeholder {roto}" in issue["message"]
    assert issue["hint"] == "use '{{roto}}' for a literal brace"


def test_validate_accepts_supported_case_opts(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(
        root / "solouvm.conf.py",
        """
        CFG = {
            "top": "tb_top",
            "simulators": [{"name": "fake", "builtin": "fake"}],
            "pkgs": {"project": {"path": "."}},
            "use": [use("project")],
            "run": {"opts": ["+REV={pkg_commit:project}"]},
        }
    """,
    )
    _write(
        root / "case.py",
        """
        from solouvm import Case, Suite

        CASE = Suite(
            name="suite",
            opts=["+PATH={abs:job_dir}/trace.log", "+SEED={seed}"],
            cases=[Case(name="smoke", opts=["{{roto}}", "${VAR:-{roto}}", "{{pkg_commit:project}}"])],
        )
    """,  # noqa: E501  # fixture config literal
    )

    assert validate_project(root).ok


def test_validate_and_doctor_missing_nondefault_package(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(
        root / "solouvm.conf.py",
        """
        CFG = {
            "top": "tb_top", "default_simulator": "plain",
            "pkgs": {"project": {"path": "."}, "vip": {"git": "../missing"}},
            "use": [use("project")],
            "simulators": [
                {"name": "plain", "builtin": "fake"},
                {"name": "extra", "builtin": "fake", "use": [use("vip")]},
            ],
        }
    """,
    )
    assert main(["-c", str(root), "validate"]) == 0
    text = capsys.readouterr().out
    assert "warning: [sim=extra] pkg 'vip'" in text
    assert "solouvm pkg sync vip --sim extra" in text
    assert main(["-c", str(root), "validate", "--sim", "extra"]) == 2
    assert "error: [sim=extra] pkg 'vip'" in capsys.readouterr().out

    for args, code in [([], 0), (["--sim", "extra"], 2)]:
        assert main(["-c", str(root), "--json", "doctor", *args]) == code
        checks = json.loads(capsys.readouterr().out)["data"]["checks"]
        package_dirs = next(
            check for check in checks if check["name"] == "[sim=extra] package_dirs"
        )
        assert package_dirs["ok"] is False
        assert package_dirs["required"] is bool(args)
        assert "solouvm pkg sync --sim extra" in package_dirs["hint"]
    assert not (root / ".solouvm/packages").exists()


def test_validate_and_doctor_selected_pkgs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "proj"
    _write(
        root / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb", '
        '"pkgs": {"rtl": {"path": "rtl"}, "dv": {"path": "dv"}}, "use": [use("rtl"), use("dv")]}\n',
    )
    _write(root / "rtl/filelist.py", "FILES = []\n")
    _write(root / "dv/filelist.py", 'DEPENDS = ["rtl"]\nFILES = []\n')

    assert main(["-c", str(root), "validate"]) == 2
    assert capsys.readouterr().out.strip() == (
        "error: [sim=fake] no case file found (expected case.py or case_dirs)\n\n"
        "1 error, 0 warnings"
    )

    _write(root / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke")]\n')
    assert main(["-c", str(root), "validate"]) == 0
    assert capsys.readouterr().out.strip() == "[info]  0 errors, 0 warnings"

    cfg = load_config(root)
    checks, ok = run_doctor(cfg, get_provider(cfg))
    assert ok
    assert next(check for check in checks if check.name == "config").detail == (
        "0 errors, 0 warnings"
    )

    _write(root / "filelist.py", 'DEPENDS = ["dv"]\nFILES = []\n')
    assert validate_project(root).ok


def test_validate_checks_pkg_ownership_and_dependencies(tmp_path: Path) -> None:
    root = tmp_path / "proj"
    _write(
        root / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb", '
        '"pkgs": {"outer": {"path": "outer"}, "inner": {"path": "outer/inner"}}, "use": [use("outer"), use("inner")]}\n',  # noqa: E501  # fixture config literal
    )
    _write(root / "filelist.py", "FILES = []\n")
    _write(root / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke")]\n')
    _write(root / "outer/filelist.py", 'FILES = ["inner/dut.sv"]\n')
    _write(root / "outer/inner/dut.sv", "module dut; endmodule\n")
    [missing] = validate_project(root).errors
    assert missing.code == "FILES_MISSING"
    assert missing.file == "outer/inner/filelist.py"

    _write(root / "outer/inner/filelist.py", 'FILES = ["dut.sv"]\n')
    [duplicate] = validate_project(root).errors
    assert duplicate.code == "CFG_INVALID"
    assert "pkg 'inner'" in duplicate.message

    _write(root / "outer/filelist.py", "FILES = []\n")
    _write(root / "outer/inner/filelist.py", 'FILES = ["-F ../../outside.f"]\n')
    _write(root / "outside.f", "${SHARED:-/fallback}/outside.sv\n")
    [escape] = validate_project(root).errors
    assert escape.code == "CFG_INVALID"
    assert "pkg 'inner'" in escape.message and "escapes" in escape.message

    _write(root / "outer/inner/filelist.py", 'PRIORITY = 1\nDEPENDS = ["missing"]\nFILES = []\n')
    [dependency] = validate_project(root).errors
    assert dependency.code == "CFG_INVALID"
    assert dependency.file == "outer/inner/filelist.py"
    assert "missing" in dependency.message


def test_validate_ready_missing_expect_and_expect_fail_true(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(
        root / "case.py",
        """
        from solouvm import Case

        CASES = [
            Case(name="incomplete_ready", stage="ready"),
            Case(
                name="broad_xfail",
                stage="ready",
                intent="neg",
                method="drive bad",
                spec_refs=["1.1"],
                expect_fail=True,
            ),
        ]
        """,
    )
    report = validate_project(root)
    assert not report.ok
    text = report.format_text()
    assert "AI-02" in text
    assert "incomplete_ready" in text
    assert "J-20" in text
    assert "broad_xfail" in text
    assert len(report.warnings) >= 1


def test_validate_detects_dotf_bash_default_syntax(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(root / "ip.f", "${VIP_ROOT:-/fallback}/a.sv\n")
    _write(root / "a.sv", "module a; endmodule\n")
    _write(root / "filelist.py", 'FILES = {"rtl": ["-f ip.f", "rtl/*.sv"]}\n')
    report = validate_project(root)
    assert not report.ok
    assert any("pkg-relative path" in err.message for err in report.errors)


def test_validate_warns_duplicate_sv_modules(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(root / "rtl" / "dup1.sv", "module dup_mod; endmodule\n")
    _write(root / "rtl" / "dup2.sv", "module dup_mod; endmodule\n")
    report = validate_project(root)
    assert report.ok  # warning only (F-08)
    assert any("dup_mod" in w.message and w.req == "F-08" for w in report.warnings)


def test_validate_restricts_bind_and_dut_hierarchy_to_top_group(tmp_path: Path) -> None:
    _write(
        tmp_path / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb_top"}\n',
    )
    _write(tmp_path / "case.py", "CASES = []\n")
    _write(
        tmp_path / "filelist.py",
        'FILES = {"rtl": ["core.sv"], "tb": ["monitor.sv"], "top": ["top.sv"]}',
    )
    _write(tmp_path / "core.sv", "module core; endmodule\n")
    _write(
        tmp_path / "top.sv",
        "module tb_top; core u_core(); bind core checker_mod inst(); endmodule\n",
    )
    _write(
        tmp_path / "monitor.sv",
        """\
        // bind core checker_mod inst();
        string message = "tb_top.u_core.state";
        assign a = transaction.payload.state;
        assign b = $root.tb_top.u_core.state;
        assign c = u_core.state;
        bind core checker_mod inst();
        """,
    )
    report = validate_project(tmp_path)
    assert [(issue.file, issue.line, issue.req, issue.code) for issue in report.errors] == [
        ("monitor.sv", 4, "F-04a", "CFG_INVALID"),
        ("monitor.sv", 5, "F-04a", "CFG_INVALID"),
        ("monitor.sv", 6, "F-04a", "CFG_INVALID"),
    ]
    _write(
        tmp_path / "filelist.py", 'FILES = {"rtl": ["core.sv"], "top": ["top.sv", "monitor.sv"]}'
    )
    assert validate_project(tmp_path).ok


def test_validate_reports_svh_inconsistency(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(
        root / "verif" / "agents" / "axi_mst" / "axi_mst_orphan.sv",
        "class axi_mst_orphan; endclass\n",
    )
    report = validate_project(root)
    assert not report.ok
    assert any("U-11" in (issue.req or "") for issue in report.errors)


def test_validate_multi_error_aggregation_across_case_files(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(
        root / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb_top", "case_dirs": ["cases"]}\n',  # noqa: E501  # fixture config literal
    )
    _write(root / "case.py", "CASES = []\n")
    _write(root / "cases" / "bad1.py", "raise RuntimeError('first broken file')\n")
    _write(
        root / "cases" / "bad2.py",
        "from solouvm import Case\nCASE = Case(name='r', stage='ready')\n",
    )
    report = validate_project(root)
    assert len(report.errors) >= 2
    files = {err.file for err in report.errors}
    assert "cases/bad1.py" in files
    assert "cases/bad2.py" in files


# ---------------------------------------------------------------- config view (C-08)


def test_show_config_sources_and_filtering(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(root / "solouvm.local.py", 'LOCAL = {"regress": {"jobs": 32}}\n')
    cfg = load_config(root, cli={"regress": {"retry": 2}})
    entries = show_config(cfg)
    by_key = {item["key"]: item for item in entries}
    assert by_key["simulators.fake.name"]["source"] == "conf"
    assert by_key["regress.jobs"]["value"] == 32
    assert by_key["regress.jobs"]["source"] == "local"
    assert by_key["regress.retry"]["value"] == 2
    assert by_key["regress.retry"]["source"] == "cli"
    assert by_key["limits.max_jobs"]["source"] == "default"

    filtered = show_config(cfg, key="regress")
    assert all(str(item["key"]).startswith("regress.") for item in filtered)
    rendered = format_show_config(filtered)
    assert "regress.jobs" in rendered
    assert "[local]" in rendered

    with pytest.raises(ConfigError) as exc:
        show_config(cfg, key="regress.nonexistent")
    assert exc.value.code == "CFG_UNKNOWN_KEY"


# ---------------------------------------------------------------- schema (Z-11)


def test_get_schema_all_names_and_errors() -> None:
    listing = get_schema(None)
    assert listing["available"] == sorted(SCHEMAS)
    assert len(listing["available"]) == 8
    for name in listing["available"]:
        schema = get_schema(name)
        assert schema["$schema"].startswith("https://json-schema.org/")
        assert "title" in schema

    with pytest.raises(ConfigError) as exc:
        get_schema("unknown_schema")
    assert exc.value.code == "CFG_INVALID"


def test_config_schema_package_selection() -> None:
    properties = get_schema("config")["properties"]
    assert all(properties[key] is False for key in ("packages", "rootdirs", "filelist_dirs"))
    assert properties["pkgs"]["type"] == "object"
    assert properties["use"]["type"] == "array"
    entries = properties["simulators"]["items"]
    assert entries["additionalProperties"] is False
    assert "packages" not in entries["properties"]
    assert entries["properties"]["use"]["type"] == "array"


# ---------------------------------------------------------------- doctor (Z-02)


def test_doctor_bad_config_still_reports_control_host(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _write(tmp_path / "solouvm.conf.py", "CFG = {")
    assert main(["-c", str(tmp_path), "--json", "doctor"]) == 2
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["failed_layer"] == "control_host"
    assert [(check["name"], check["layer"]) for check in data["checks"]] == [
        ("python", "control_host"),
        ("config", "control_host"),
        ("make", "control_host"),
    ]
    assert data["summary"] == {"workdir": None, "tool_version": None}


@pytest.mark.parametrize(
    ("overrides", "exit_code", "message"),
    [
        ({}, 0, "compiled"),
        ({"build": "bash -c 'echo FAKE-ERROR: compiler; exit 3'"}, 2, "compiler failure"),
        ({"build": "bash -c 'echo Failed to obtain license; exit 3'"}, 2, "license failure"),
        ({"build": "bash -c 'exec sleep 20'"}, 2, "timed out"),
    ],
)
def test_doctor_compile_probe_classifies_and_cleans(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    overrides: dict[str, str],
    exit_code: int,
    message: str,
) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(
        root / "solouvm.local.py",
        f"""
        LOCAL = {{"simulators": [{{"name": "fake", "overrides": {overrides!r}}}]}}
    """,
    )
    expired = root / (".solouvm-doctor-" + "a" * 32)
    expired.mkdir()
    (expired / ".owner").write_text("a" * 32 + " 1\n")
    unowned = root / (".solouvm-doctor-" + "b" * 32)
    unowned.mkdir()
    timeout = "0.5" if "sleep" in overrides.get("build", "") else "10"
    assert (
        main(
            [
                "--no-hooks",
                "-c",
                str(root),
                "--json",
                "doctor",
                "--probe-compile",
                "--probe-timeout",
                timeout,
            ]
        )
        == exit_code
    )
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["failed_layer"] == ("compile_probe" if exit_code else None)
    assert data["summary"] == {"workdir": str(root.resolve()), "tool_version": "FAKE-SIM 1.0"}
    assert data["checks"][-1]["layer"] == "compile_probe"
    assert message in data["checks"][-1]["detail"]
    assert any("removed expired probe directories" in check["detail"] for check in data["checks"])
    assert list(root.glob(".solouvm-doctor-*")) == [unowned]


def test_doctor_compile_probe_leaves_directory_before_cleanup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _minimal_project(tmp_path / "proj")
    real_rm = shutil.which("rm")
    assert real_rm
    cleanup_log = tmp_path / "cleanup.log"
    fake_rm = _write(
        tmp_path / "bin" / "rm",
        """
        #!/bin/bash
        if [[ "$PWD" -ef "${!#}" ]]; then
            printf '%s\\n' "directory busy: ${!#}" >&2
            exit 1
        fi
        printf '%s\\n' "$PWD" > "$PROBE_CLEANUP_LOG"
        exec "$PROBE_REAL_RM" "$@"
    """,
    )
    fake_rm.chmod(0o700)
    monkeypatch.setenv("PATH", f"{fake_rm.parent}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.setenv("PROBE_REAL_RM", real_rm)
    monkeypatch.setenv("PROBE_CLEANUP_LOG", str(cleanup_log))

    assert main(["--no-hooks", "-c", str(root), "--json", "doctor", "--probe-compile"]) == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["failed_layer"] is None
    assert cleanup_log.read_text().strip() == str(root.resolve())
    assert not list(root.glob(".solouvm-doctor-*"))


@pytest.mark.parametrize(
    ("failure", "layer", "message"),
    [
        ("transport", "exec_host", "connection refused"),
        ("missing", "exec_host", "workdir does not exist"),
        ("inaccessible", "exec_host", "workdir is not accessible"),
        ("unwritable", "exec_host", "workdir is not writable"),
        ("closed", "queue", "Closed:Active"),
        ("rejected", "queue", "submission denied"),
        ("timeout", "compile_probe", "LSF job ID 4321"),
        ("timeout_stderr", "compile_probe", "LSF job ID 4321"),
        ("none", None, "compiled on compute-node"),
    ],
)
def test_doctor_lsf_layers_and_submission(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
    layer: str | None,
    message: str,
) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(
        root / "solouvm.local.py",
        """
        LOCAL = {"provider": "farm", "providers": {"farm": {
            "transport": {"kind": "ssh", "host": "login-host", "workdir": "/farm/proj"},
            "launcher": {"kind": "lsf", "queue": "normal", "resources": "select[mem>8]"},
        }}}
    """,
    )
    submission = []
    cancellations = []

    class Transport:
        def exec_capture(self, argv, *, cwd=".", check=False, timeout=None):
            if argv == ["bash", "-c", "hostname"]:
                assert cwd == "/"
                if failure == "transport":
                    return 255, "", "connection refused"
                return 0, "login-host", ""
            if argv[:2] == ["bash", "-c"] and argv[3:4] == ["solouvm-submit"]:
                submission.append(argv[6:])
                assert timeout == 60
                if failure in {"timeout", "timeout_stderr"}:
                    output = b"Job <4321> is submitted"
                    raise InfraError("timed out") from subprocess.TimeoutExpired(
                        argv,
                        timeout,
                        output=output if failure == "timeout" else None,
                        stderr=output if failure == "timeout_stderr" else None,
                    )
                if failure == "rejected":
                    return 1, "", "submission denied"
                result = (
                    "SOLOUVM_PROBE_HOST compute-node\nSOLOUVM_PROBE_OUTPUT\n\nSOLOUVM_PROBE_EXIT 0"
                )
                return 0, result, ""
            if argv[0] == "bkill":
                cancellations.append(argv)
                return 0, "", ""
            script = argv[-1]
            if "pwd -P" in script:
                assert cwd == "/"
                code = {"missing": 10, "inaccessible": 12, "unwritable": 13}.get(failure, 0)
                return code, "/farm/proj" if code in {0, 13} else "", ""
            if "bqueues -noheader" in script:
                return 0, "Closed:Active" if failure == "closed" else "Open:Active", ""
            return 0, "", ""

    monkeypatch.setattr(
        "solouvm.cli.get_provider", lambda cfg: replace(get_provider(cfg), transport=Transport())
    )
    expected = 2 if layer else 0
    assert main(["--no-hooks", "-c", str(root), "--json", "doctor", "--probe-compile"]) == expected
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["failed_layer"] == layer
    checks = data["checks"]
    assert not any(check["name"].endswith(" make") for check in checks)
    assert message in checks[-1]["detail"]
    if failure in {"none", "rejected", "timeout", "timeout_stderr"}:
        (argv,) = submission
        assert argv[:6] == ["bsub", "-K", "-q", "normal", "-R", "select[mem>8]"]
        assert argv[6] == "-J" and argv[7].startswith("solouvm_doctor_")
    else:
        assert not submission
    assert cancellations == ([["bkill", "4321"]] if failure.startswith("timeout") else [])


def test_run_doctor_passes_on_fake_project(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    cfg = load_config(root)
    provider = get_provider(cfg)
    checks, ok = run_doctor(cfg, provider)
    assert ok
    names = {c.name for c in checks}
    assert {"python", "config", "make", "simulator", "b_tools_and_workdir"} <= names
    text = format_doctor(checks)
    assert "[info]  (A) python:" in text
    assert "[ok]" not in text


def test_doctor_wraps_detail_and_hint_under_their_text_columns(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = _minimal_project(tmp_path / "proj")
    detail_prefix = "[warn]  (A) [sim=fake] probe: "
    hint_prefix = "[info]  hint: "
    detail_head = "x" * (98 - len(detail_prefix)) + " y"
    hint_head = "x" * (98 - len(hint_prefix)) + " y"
    check = DoctorCheck(
        name="probe",
        location="A",
        ok=False,
        required=False,
        detail=f"{detail_head} detail continued",
        hint=f"{hint_head} hint continued",
    )

    def _fake_run_doctor(*_args, on_check=None):
        if on_check is not None:
            on_check(check)
        return [check], True

    monkeypatch.setattr("solouvm.cli.run_doctor", _fake_run_doctor)

    assert main(["-c", str(root), "doctor"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        f"{detail_prefix}{detail_head}",
        f"{' ' * len(detail_prefix)}detail continued",
        f"{hint_prefix}{hint_head}",
        f"{' ' * len(hint_prefix)}hint continued",
        "",
        "[info]  0/1 checks passed",
    ]


def test_run_doctor_fails_when_simulator_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(
        root / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "vcs", "builtin": "vcs"}], "top": "tb_top"}\n',
    )
    cfg = load_config(root)
    provider = get_provider(cfg)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.path.dirname(os.sys.executable)}:/usr/bin:/bin")
    checks, ok = run_doctor(cfg, provider)
    assert not ok
    sim = next(c for c in checks if c.name == "simulator")
    assert not sim.ok
    assert sim.hint


def test_doctor_b_exec_separates_stdout_and_stderr(tmp_path: Path) -> None:
    ssh_warn = (
        "** WARNING: connection is not using a post-quantum key exchange algorithm.\n"
        '** This session may be vulnerable to "store now, decrypt later" attacks.\n'
    )
    root = _minimal_project(tmp_path / "proj")
    ext_mirror = tmp_path / "ext_mirror"
    _write(ext_mirror / "filelist.py", 'FILES = ["ip.sv"]\n')
    _write(ext_mirror / "ip.sv", "module ip; endmodule\n")
    _write(
        root / "solouvm.conf.py",
        f"""
        CFG = {{
            "top": "tb_top",
            "pkgs": {{
                "project": {{"path": "."}},
                "ext": {{"path": {str(ext_mirror)!r}, "b_path": "/farm/ext"}},
            }},
            "use": [use("project"), use("ext")],
            "simulators": [{{"name": "vcs", "builtin": "vcs"}}],
            "provider": "remote",
            "providers": {{
                "remote": {{
                    "transport": {{"kind": "ssh", "host": "icdesigner", "workdir": "/home/u/proj"}},
                    "sync": {{"kind": "none"}},
                    "launcher": {{"kind": "make"}},
                    "setup": "source ~/eda_env.sh",
                }}
            }},
        }}
        """,
    )
    cfg = load_config(root)

    class CaptureTransport:
        kind = "ssh"

        def __init__(self, *, fail_checks: bool = False) -> None:
            self.fail_checks = fail_checks
            self.capture_calls = 0

        def exec_output(self, argv, *, cwd=".", check=True):
            raise AssertionError("exec_capture should be preferred over exec_output")

        def exec_capture(self, argv, *, cwd=".", check=True):
            self.capture_calls += 1
            script = argv[-1]
            if "hostname && pwd" in script:
                return 0, "icdesigner\n/home/u/proj\n", ssh_warn
            if "test -d /farm/ext" in script:
                if self.fail_checks:
                    return 1, "", "test: /farm/ext: Permission denied\n"
                return 0, "", ssh_warn
            if "command -v bash && command -v make" in script:
                if self.fail_checks:
                    return 1, "", "make not found in PATH\n"
                return 0, "/bin/bash\n/usr/bin/make\n", ssh_warn
            if "command -v timeout" in script:
                return 0, "timeout\n", ssh_warn
            if script == "source ~/eda_env.sh":
                if self.fail_checks:
                    return 1, "", "bash: ~/eda_env.sh: No such file or directory\n"
                return 0, "env loaded\n", ssh_warn
            if "command -v vcs" in script:
                return 0, "/opt/vcs/bin/vcs\n", ssh_warn
            if "command -v slang" in script:
                return 1, "", ssh_warn
            return 0, "", ssh_warn

    ok_transport = CaptureTransport(fail_checks=False)
    checks, ok = run_doctor(cfg, replace(get_provider(cfg), transport=ok_transport))
    assert ok
    assert ok_transport.capture_calls > 0
    by_name = {c.name: c for c in checks}
    assert by_name["transport"].detail == "icdesigner /home/u/proj"
    assert by_name["external_pkg:ext"].detail == "b_path /farm/ext is readable"
    assert by_name["b_tools_and_workdir"].detail == "bash, make and writable workdir verified"
    assert by_name["timeout_impl"].detail == "timeout"
    assert by_name["setup"].detail == "setup succeeded"
    assert by_name["simulator"].detail == "/opt/vcs/bin/vcs"
    for chk in checks:
        if chk.ok:
            assert "post-quantum" not in chk.detail
            assert "WARNING" not in chk.detail
    assert set(by_name["timeout_impl"].to_dict().keys()) == {
        "name",
        "location",
        "ok",
        "detail",
        "hint",
        "required",
    }

    # On failure (rc != 0), stderr is preserved in detail
    fail_transport = CaptureTransport(fail_checks=True)
    fail_checks, fail_ok = run_doctor(cfg, replace(get_provider(cfg), transport=fail_transport))
    assert not fail_ok
    fail_by_name = {c.name: c for c in fail_checks}
    assert not fail_by_name["external_pkg:ext"].ok
    assert "Permission denied" in fail_by_name["external_pkg:ext"].detail
    assert not fail_by_name["b_tools_and_workdir"].ok
    assert "make not found in PATH" in fail_by_name["b_tools_and_workdir"].detail
    assert not fail_by_name["setup"].ok
    assert "No such file or directory" in fail_by_name["setup"].detail


def test_doctor_b_exec_falls_back_to_exec_output_for_legacy_transport(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    _write(
        root / "solouvm.conf.py",
        """
        CFG = {
            "top": "tb_top",
            "simulators": [{"name": "fake", "builtin": "fake"}],
            "provider": "remote",
            "providers": {
                "remote": {
                    "transport": {"kind": "ssh", "host": "legacy-host", "workdir": "/work"},
                    "sync": {"kind": "none"},
                    "launcher": {"kind": "make"},
                }
            },
        }
        """,
    )
    cfg = load_config(root)

    class LegacyTransport:
        kind = "ssh"

        def __init__(self) -> None:
            self.output_calls = 0

        def exec_output(self, argv, *, cwd=".", check=True):
            self.output_calls += 1
            script = argv[-1]
            if "hostname && pwd" in script:
                return 0, "legacy-host\n/work\n"
            if "command -v bash && command -v make" in script:
                return 0, "/bin/bash\n/usr/bin/make\n"
            if "command -v timeout" in script:
                return 0, "gtimeout\n"
            if "command -v bash" in script:
                return 0, "/bin/bash\n"
            return 1, ""

    legacy = LegacyTransport()
    assert not hasattr(legacy, "exec_capture")
    checks, ok = run_doctor(cfg, replace(get_provider(cfg), transport=legacy))
    assert ok
    assert legacy.output_calls > 0
    by_name = {c.name: c for c in checks}
    assert by_name["transport"].detail == "legacy-host /work"
    assert by_name["timeout_impl"].detail == "gtimeout"


def test_run_doctor_on_check_order_and_early_return(tmp_path: Path) -> None:
    root = _minimal_project(tmp_path / "proj")
    cfg = load_config(root)
    provider = get_provider(cfg)

    seen: list[DoctorCheck] = []
    checks, ok = run_doctor(cfg, provider, on_check=seen.append)
    assert ok
    assert seen == checks
    assert len(seen) >= 5

    # Helper consistency with format_doctor
    expected_lines: list[str] = []
    for chk in checks:
        expected_lines.extend(format_doctor_check(chk))
    expected_lines.extend(["", format_doctor_summary(checks)])
    assert "\n".join(expected_lines) == format_doctor(checks)

    # B-side first SSH check fails and returns early: completed checks still emit in order
    _write(
        root / "solouvm.conf.py",
        """
        CFG = {
            "top": "tb_top",
            "simulators": [{"name": "fake", "builtin": "fake"}],
            "provider": "remote",
            "providers": {
                "remote": {
                    "transport": {"kind": "ssh", "host": "bad-host", "workdir": "/work"},
                    "sync": {"kind": "none"},
                    "launcher": {"kind": "make"},
                }
            },
        }
        """,
    )
    ssh_cfg = load_config(root)

    class FailingTransport:
        kind = "ssh"

        def exec_capture(self, argv, *, cwd=".", check=True):
            return 255, "", "ssh: Could not resolve hostname bad-host"

    seen_fail: list[DoctorCheck] = []
    fail_checks, fail_ok = run_doctor(
        ssh_cfg,
        replace(get_provider(ssh_cfg), transport=FailingTransport()),
        on_check=seen_fail.append,
    )
    assert not fail_ok
    assert seen_fail == fail_checks
    assert fail_checks[-1].name == "transport"
    assert fail_checks[-1].ok is False
    assert [c.name for c in fail_checks[:4]] == ["python", "config", "package_dirs", "make"]


# ---------------------------------------------------------------- help (Z-12)


def test_show_help_topics_and_fallback(tmp_path: Path) -> None:
    listing = show_help(None)
    assert "verdict" in listing["topics"]
    doc = show_help("verdict")
    assert doc["topic"] == "verdict"
    assert len(str(doc["content"])) > 100

    # Fallback works even when doc/ directory is absent
    empty_root = tmp_path / "nodoc"
    empty_root.mkdir()
    doc_fallback = show_help("cli", root=empty_root)
    assert doc_fallback["topic"] == "cli"
    assert doc_fallback["content"]

    with pytest.raises(ConfigError) as exc:
        show_help("nonexistent_topic")
    assert exc.value.code == "CFG_INVALID"
