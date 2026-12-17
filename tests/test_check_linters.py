"""Checks for optional local linters and their CLI reports."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from pathlib import Path

import pytest

from solouvm.cli import main


def _tool(path: Path, commands: str) -> None:
    path.write_text(f"#!/bin/sh\n{commands}\n", encoding="utf-8")
    path.chmod(0o755)


def _project(root: Path, *, check: dict | None = None) -> Path:
    slang = root / "slang-stub"
    _tool(slang, "printf '[]\\n'")
    config = {
        "default_simulator": "questa",
        "simulators": [{"name": "questa", "builtin": "questa"}],
        "top": "check_top",
        "check": {"slang": str(slang), "where": "local", "uvm_src": "", **(check or {})},
    }
    path = root / "solouvm.conf.py"
    path.write_text(f"CFG = {config!r}\n", encoding="utf-8")
    return path


def _filelist(root: Path, entries: list[str]) -> None:
    (root / "filelist.py").write_text(f"FILES = {{'rtl': {entries!r}}}\n", encoding="utf-8")


@pytest.fixture
def project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir))
    _filelist(tmp_path, ["check_top.sv"])
    (tmp_path / "check_top.sv").write_text("module check_top; endmodule\n", encoding="utf-8")
    return tmp_path


def test_linter_report_and_arguments(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _project(
        project,
        check={
            "linters": ["verible"],
            "linter_args": {"verible": ["--rules=-line-length"], "svlint": []},
            "svlint_config": "lint rules.toml",
            "exclude": ["**/excluded.sv"],
        },
    )
    (project / "inc").mkdir()
    _filelist(
        project,
        ["+incdir+inc", "+define+FLAG=2", "check_top.sv", "excluded.sv", "ignored.txt"],
    )
    for path in ("excluded.sv", "ignored.txt", "lint rules.toml"):
        (project / path).touch()
    tools = {
        "verible-verilog-lint": (
            "check_top.sv:2:4-9: Remove trailing spaces. [Style: trailing-spaces]\n"
            'check_top.sv:3:2: preprocessing error at token "`ifdef"\n',
            0,
        ),
        "svlint": (
            "\x1b[91mFail\x1b[0m: default_nettype_none\n   --> check_top.sv:1:1\n",
            1,
        ),
        "verilator": (
            "%Warning-UNUSEDSIGNAL: check_top.sv:4:7: Signal is not used\n"
            "%Error: Exiting due to 1 warning(s)\n",
            1,
        ),
    }
    for binary, (diagnostic, code) in tools.items():
        capture_manifest = (
            "for manifest do :; done\n"
            'while IFS= read -r line; do printf \'%s\\n\' "$line"; done < "$manifest" '
            "> verilator.manifest\n"
            if binary == "verilator"
            else ""
        )
        _tool(
            project / "bin" / binary,
            f"printf '%s\\n' \"$@\" >> {binary}.args\n"
            f"{capture_manifest}"
            f"printf '%s' {shlex.quote(diagnostic)} >&2\nexit {code}",
        )
    argv = [
        "-c",
        str(config),
        "check",
        "--linters",
        "svlint,verilator",
        "--linters",
        "verible",
    ]
    assert main([*argv, "--json"]) == 2
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["ok"] is False
    assert data["layers"] == ["slang", "verible", "svlint", "verilator"]
    assert (data["error_count"], data["warning_count"]) == (1, 3)
    assert [item["linter"] for item in data["diagnostics"]] == [
        "verible",
        "verible",
        "svlint",
        "verilator",
    ]
    assert [item["col"] for item in data["diagnostics"]] == [4, 2, 1, 7]
    assert {
        name: (result["status"], result["errors"], result["warnings"])
        for name, result in data["linters"].items()
    } == {"verible": ("ok", 0, 2), "svlint": ("failed", 1, 0), "verilator": ("ok", 0, 1)}
    assert (project / "verible-verilog-lint.args").read_text().splitlines() == [
        "--rules=-line-length",
        "--parse_fatal=true",
        "check_top.sv",
    ]
    svlint_args = (project / "svlint.args").read_text().splitlines()
    assert len(svlint_args) == 8
    assert svlint_args[:-1] == [
        "--config",
        "lint rules.toml",
        "-I",
        "inc",
        "-D",
        "FLAG=2",
        "-f",
    ]
    assert Path(svlint_args[-1]).name == "svlint.f"
    assert (project / "verilator.args").read_text().splitlines()[:-1] == [
        "-sv",
        "-Wall",
        "--bbox-sys",
        "--bbox-unsup",
        "--lint-only",
        "-Wno-MODMISSING",
        "-Wno-PROCASSINIT",
        "-f",
    ]
    assert (project / "verilator.manifest").read_text().splitlines() == [
        "+define+FLAG=2",
        "+incdir+inc",
        "check_top.sv",
        "ignored.txt",
    ]

    assert main(argv) == 2
    text = capsys.readouterr().out
    assert "check_top.sv:1:1: [svlint] error: default_nettype_none" in text
    assert "slang: 0 errors, 0 warnings" in text
    assert text.splitlines()[-3:] == [
        "verible: 0 errors, 2 warnings",
        "svlint: 1 error, 0 warnings",
        "verilator: 0 errors, 1 warning",
    ]


def test_linter_selection_errors_and_skips(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    argv = ["-c", str(_project(project)), "check"]
    assert main([*argv, "--format", "json"]) == 0
    default_data = json.loads(capsys.readouterr().out)
    assert "linters" not in default_data
    assert default_data["layers"] == ["slang"]

    _project(project, check={"linters": ["svlint"]})
    assert main([*argv, "--format", "json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["ok"] is True
    assert data["linters"]["svlint"] == {
        "status": "skipped",
        "errors": 0,
        "warnings": 0,
        "ignored": 0,
        "diagnostics": [],
    }
    assert main(argv) == 0
    assert "svlint: skipped (svlint not found on PATH)" in capsys.readouterr().out

    assert main([*argv, "--json", "--linters", "svlint"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "CHECK_UNAVAILABLE"
    assert "svlint" in error["message"]

    assert main([*argv, "--json", "--linters", "doesnotexist"]) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "CFG_INVALID"
    assert "doesnotexist" in error["message"]
    assert "verible, svlint, verilator" in error["message"]

    _project(project, check={"linters": ["doesnotexist"]})
    assert main([*argv, "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["error"]["code"] == "CFG_INVALID"


def test_linter_checks_only_project_compile_sources(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    external = project.parent / "external-ip"
    external.mkdir()
    external_source = external / "external.sv"
    external_source.touch()
    for path in (
        ".solouvm/packages/managed/managed.svh",
        ".git/ignored.sv",
        "rtl/build/generated.v",
        "dist/ignored.vh",
        "node_modules/ignored.sv",
        "__pycache__/ignored.sv",
        "mirror/mirrored.sv",
        "local/local.sv",
        "manifest/expanded.sv",
        "manifest/library.v",
        "-local source.sv",
        "headers/listed.svh",
        "headers/listed.vh",
        "headers/unlisted.svh",
        "unlisted.sv",
        "skip/excluded.sv",
    ):
        source = project / path
        source.parent.mkdir(parents=True, exist_ok=True)
        source.touch()
    (project / "linked_external.sv").symlink_to(external_source)
    (project / "linked_managed.svh").symlink_to(".solouvm/packages/managed/managed.svh")
    (project / "manifest/sources.f").write_text("expanded.sv\n-v library.v\n", encoding="utf-8")
    _filelist(
        project,
        [
            "check_top.sv",
            shlex.quote("./-local source.sv"),
            "-F manifest/sources.f",
            "headers/listed.svh",
            "headers/listed.vh",
            "skip/excluded.sv",
            "rtl/build/generated.v",
        ],
    )
    config = _project(project, check={"linters": ["svlint"], "exclude": ["skip/**"]})
    packages = {
        "project": {"path": "."},
        "local": {"path": "local", "files": ["local.sv"]},
        "mirror": {"path": "mirror", "b_path": "/remote/mirror", "files": ["mirrored.sv"]},
        "external": {
            "path": str(external),
            "b_path": "/remote/external",
            "files": ["external.sv"],
        },
    }
    with config.open("a") as stream:
        stream.write(f"CFG['pkgs'] = {packages!r}\n")
        stream.write("CFG['use'] = [use(name) for name in CFG['pkgs']]\n")
    excluded_diagnostics = "\n".join(
        f"Fail\t{path}:1:1\tfrom an excluded include"
        for path in (
            str(external_source),
            "mirror/mirrored.sv",
            ".solouvm/packages/managed/managed.svh",
            "linked_managed.svh",
            "skip/excluded.sv",
        )
    )
    _tool(
        project / "bin" / "svlint",
        '[ "$#" -eq 3 ] && [ "$1" = --oneline ] && [ "$2" = -f ] || exit 3\n'
        f"printf '%s\\n' {shlex.quote(excluded_diagnostics)} >&2\n"
        "while IFS= read -r source; do\n"
        "  printf '%s\\n' \"$source\" >> lint-targets\n"
        "  printf 'Warn\\t%s:2:1\\tproject warning\\n' \"$source\" >&2\n"
        'done < "$3"\n'
        "exit 1",
    )

    assert main(["-c", str(config), "check", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)["data"]["linters"]["svlint"]
    check_file = (project / ".solouvm/check/questa/check.f").read_text()
    assert str(external_source.resolve()) in check_file
    assert str((project / "mirror/mirrored.sv").resolve()) in check_file
    assert "headers/listed.svh" in check_file
    assert "headers/listed.vh" in check_file
    assert "rtl/build/generated.v" in check_file
    expected = [
        "check_top.sv",
        "./-local source.sv",
        "manifest/expanded.sv",
        "local/local.sv",
        "manifest/library.v",
    ]
    assert (project / "lint-targets").read_text().splitlines() == expected
    assert [item["file"] for item in report["diagnostics"]] == [
        path.removeprefix("./") for path in expected
    ]
    assert (report["status"], report["errors"], report["warnings"]) == ("ok", 0, len(expected))


def test_linter_with_no_project_sources(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    config = _project(project, check={"linters": ["verible", "svlint"]})
    (project / "only_header.svh").touch()
    _filelist(project, ["only_header.svh"])
    _tool(project / "bin" / "verible-verilog-lint", ": > linter-ran\nexit 1")
    _tool(project / "bin" / "svlint", ": > linter-ran\nexit 1")
    assert main(["-c", str(config), "check", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)["data"]["linters"]
    assert report == {
        name: {"status": "ok", "errors": 0, "warnings": 0, "ignored": 0, "diagnostics": []}
        for name in ("verible", "svlint")
    }
    assert not (project / "linter-ran").exists()


def test_ignore_matches_file_glob_rule_and_line(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    ignore = [
        {
            "linter": "verible",
            "file": "verif/tb/*.sv",
            "rule": "trailing-spaces",
            "line": 2,
            "reason": "Keep alignment",
        },
        {
            "linter": "verible",
            "file": "./verif/**/example.sv",
            "rule": "trailing-spaces",
            "line": 2,
            "reason": "Same exception via recursive glob",
        },
        {"linter": "svlint", "file": "check_top.sv", "line": 123, "reason": "Intentional"},
    ]
    config = _project(project, check={"linters": ["verible", "svlint"], "ignore": ignore})
    direct = str(project / "verif/tb/example.sv")
    diagnostics = (
        f"{direct}:2:1: Align here. [Style: trailing-spaces]\n"
        f"{direct}:3:1: Align here. [Style: trailing-spaces]\n"
        f"{direct}:2:1: Missing newline. [posix-eof]\n"
        "verif/tb/nested/other.sv:2:1: Align here. [trailing-spaces]\n"
    )
    _tool(project / "bin/verible-verilog-lint", f"printf '%s' {shlex.quote(diagnostics)}")
    _tool(project / "bin/svlint", "printf 'Fail\\tcheck_top.sv:123:1\\tstyle_indent\\n'\nexit 1")
    slang = json.dumps(
        [
            {
                "file": direct,
                "line": 2,
                "severity": "warning",
                "message": "slang warning",
            }
        ]
    )
    _tool(project / "slang-stub", f"printf '%s' {shlex.quote(slang)}")
    argv = ["-c", str(config), "check"]

    assert main([*argv, "--json"]) == 0
    captured = capsys.readouterr()
    assert "ignored by check.ignore" not in captured.err
    data = json.loads(captured.out)["data"]
    assert data["linters"]["verible"]["ignored"] == 1
    assert data["linters"]["svlint"]["ignored"] == 1
    assert data["linters"]["svlint"]["status"] == "ok"
    assert data["linters"]["svlint"]["diagnostics"] == []
    assert (data["error_count"], data["warning_count"]) == (0, 4)
    assert [(diag["file"], diag["line"], diag["message"]) for diag in data["diagnostics"]] == [
        ("verif/tb/example.sv", 2, "slang warning"),
        ("verif/tb/example.sv", 3, "Align here. [Style: trailing-spaces]"),
        ("verif/tb/example.sv", 2, "Missing newline. [posix-eof]"),
        ("verif/tb/nested/other.sv", 2, "Align here. [trailing-spaces]"),
    ]

    assert main(argv) == 0
    captured = capsys.readouterr()
    assert "verible: 1 ignored by check.ignore" in captured.err
    assert "svlint: 1 ignored by check.ignore" in captured.err
    assert "check_top.sv:123" not in captured.out

    assert main([*argv, "--format", "json"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["linters"] == data["linters"]

    _project(project, check={"linters": ["verible", "svlint"]})
    _tool(project / "slang-stub", f"printf '%s' {shlex.quote(slang)}")
    assert main([*argv, "--format", "json"]) == 2
    restored = json.loads(capsys.readouterr().out)
    assert (restored["error_count"], restored["warning_count"]) == (1, 5)
    assert all(result["ignored"] == 0 for result in restored["linters"].values())


def test_ignore_uses_verilator_rule_groups(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _project(
        project,
        check={
            "linters": ["verilator"],
            "ignore": [
                {
                    "linter": "verilator",
                    "file": "rtl/axi4_slave_fixture.sv",
                    "rule": "UNUSED",
                    "reason": "Optional AXI signals",
                },
            ],
        },
    )
    warnings = [
        f"%Warning-UNUSEDSIGNAL: rtl/axi4_slave_fixture.sv:{line}:9: Signal is not used"
        for line in range(29, 42)
    ]
    warnings.extend(
        [
            "%Warning-UNUSEDLOOP: rtl/axi4_slave_fixture.sv:29:9: Loop is never executed",
            "%Warning-UNUSEDSIGNAL: rtl/other.sv:29:9: Signal is not used",
            "%Warning-WIDTHEXPAND: rtl/axi4_slave_fixture.sv:30:9: Value expanded",
        ]
    )
    output = "\n".join([*warnings, "%Error: Exiting due to 16 warning(s)"])
    _tool(project / "bin/verilator", f"printf '%s' {shlex.quote(output)}\nexit 1")

    assert main(["-c", str(config), "check", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["verilator"]
    assert (result["ignored"], result["errors"], result["warnings"]) == (13, 0, 3)
    assert [diag["message"] for diag in result["diagnostics"]] == [
        "Loop is never executed",
        "Signal is not used",
        "Value expanded",
    ]
    assert [diag["file"] for diag in result["diagnostics"]] == [
        "rtl/axi4_slave_fixture.sv",
        "rtl/other.sv",
        "rtl/axi4_slave_fixture.sv",
    ]
    assert "rule" not in result["diagnostics"][0]


def test_ignore_preserves_svlint_process_failure(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _project(
        project,
        check={
            "linters": ["svlint"],
            "ignore": [{"linter": "svlint", "file": "*.sv", "reason": "Legacy code"}],
        },
    )
    _tool(project / "bin/svlint", "exit 3")

    assert main(["-c", str(config), "check", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["svlint"]
    assert (result["ignored"], result["errors"]) == (0, 1)
    assert result["diagnostics"][0]["message"] == "svlint exited with status 3"


def test_real_svlint_ignore_preserves_messages(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which("svlint") is None:
        pytest.skip("svlint is not installed")
    _filelist(tmp_path, ["check_top.sv"])
    (tmp_path / "check_top.sv").write_text(
        "module check_top;\n  parameter Value = 1;\nendmodule\n", encoding="utf-8"
    )
    (tmp_path / ".svlint.toml").write_text(
        "[syntaxrules]\ndefault_nettype_none = true\nparameter_explicit_type = true\n",
        encoding="utf-8",
    )
    check = {"linters": ["svlint"]}
    argv = ["-c", str(_project(tmp_path, check=check)), "check", "--json"]
    assert main(argv) == 2
    baseline = json.loads(capsys.readouterr().out)["data"]["linters"]["svlint"]
    assert baseline["errors"] == 2
    _project(
        tmp_path,
        check={
            **check,
            "ignore": [
                {
                    "linter": "svlint",
                    "file": "check_top.sv",
                    "rule": "default_nettype_none",
                    "reason": "Use tool default",
                },
            ],
        },
    )
    assert main(argv) == 2
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["svlint"]
    assert (result["ignored"], result["errors"]) == (1, 1)
    assert result["diagnostics"] == [
        diag for diag in baseline["diagnostics"] if "default_nettype" not in diag["message"]
    ]


def test_real_svlint_resolves_package_across_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    svlint = shutil.which("svlint")
    if svlint is None:
        pytest.skip("svlint is not installed")
    example = subprocess.run(
        [svlint, "--config-example"], capture_output=True, text=True, check=True
    )
    if "PKGNODECL" not in example.stdout:
        pytest.skip("svlint does not support PKGNODECL")

    cfg = _project(tmp_path, check={"linters": ["svlint"]})
    (tmp_path / ".svlint.toml").write_text("[verilatorrules]\nPKGNODECL = true\n", encoding="utf-8")
    (tmp_path / "pkg.sv").write_text("package pkg; endpackage\n", encoding="utf-8")
    (tmp_path / "check_top.sv").write_text(
        "module check_top;\n  import pkg::*;\nendmodule\n", encoding="utf-8"
    )
    argv = ["-c", str(cfg), "check", "--json"]

    _filelist(tmp_path, ["check_top.sv"])
    assert main(argv) == 2
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["svlint"]
    assert any(
        diag["file"] == "check_top.sv" and "[PKGNODECL]" in diag["message"]
        for diag in result["diagnostics"]
    )

    _filelist(tmp_path, ["pkg.sv", "check_top.sv"])
    assert main(argv) == 0
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["svlint"]
    assert result["diagnostics"] == []


@pytest.mark.parametrize("name", ["svlint", "verilator"])
def test_real_linter_include_and_define(
    name: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which(name) is None:
        pytest.skip(f"{name} is not installed")
    config = _project(tmp_path, check={"svlint_config": str(tmp_path / "rules.toml")})
    (tmp_path / "rules.toml").write_text("[rules]\n", encoding="utf-8")
    (tmp_path / "inc").mkdir()
    (tmp_path / "inc" / "defs.svh").write_text(
        "`ifndef EXPECTED_MACRO\n  logic = ;\n`endif\n", encoding="utf-8"
    )
    (tmp_path / "check_top.sv").write_text(
        'module check_top;\n  `include "defs.svh"\nendmodule\n', encoding="utf-8"
    )
    argv = ["-c", str(config), "check", "--linters", name, "--json"]

    _filelist(tmp_path, ["check_top.sv"])
    assert main(argv) == 2
    data = json.loads(capsys.readouterr().out)["data"]["linters"][name]
    assert any("include" in item["message"] for item in data["diagnostics"])

    _filelist(tmp_path, ["+incdir+inc", "check_top.sv"])
    assert main(argv) == 2
    data = json.loads(capsys.readouterr().out)["data"]["linters"][name]
    assert any(
        "parse error" in item["message"] or "syntax error" in item["message"]
        for item in data["diagnostics"]
    )

    _filelist(tmp_path, ["+incdir+inc", "+define+EXPECTED_MACRO", "check_top.sv"])
    assert main(argv) == 0
    data = json.loads(capsys.readouterr().out)["data"]["linters"][name]
    assert data["status"] == "ok"
    assert data["errors"] == 0


def test_real_verilator_preserves_macro_and_interface_context(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which("verilator") is None:
        pytest.skip("verilator is not installed")
    cfg = _project(tmp_path)
    (tmp_path / "inc").mkdir()
    (tmp_path / "inc/bus.svh").write_text("`define BUS_WIDTH 4\n", encoding="utf-8")
    (tmp_path / "bus_if.sv").write_text(
        '`include "bus.svh"\ninterface bus_if;\n  logic [`BUS_WIDTH-1:0] data;\nendinterface\n',
        encoding="utf-8",
    )
    (tmp_path / "consumer.sv").write_text(
        "module consumer(bus_if bus);\n"
        "  logic [`BUS_WIDTH-1:0] received;\n"
        "  assign received = 9'h1ff;\n"
        "  assign bus.data = received;\nendmodule\n",
        encoding="utf-8",
    )
    (tmp_path / "check_top.sv").write_text(
        "module check_top(output logic [3:0] data);\n"
        "  bus_if bus();\n  consumer inst(bus);\n"
        "  assign data = bus.data;\nendmodule\n",
        encoding="utf-8",
    )
    _filelist(tmp_path, ["+incdir+inc", "bus_if.sv", "consumer.sv", "check_top.sv"])
    argv = ["-c", str(cfg), "check", "--linters", "verilator", "--json"]
    assert main(argv) == 0
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["verilator"]
    assert result["errors"] == 0
    assert any(
        diag["file"] == "consumer.sv" and diag["line"] == 3 and diag["severity"] == "warning"
        for diag in result["diagnostics"]
    )

    (tmp_path / "inc/bus.svh").write_text("`define DIFFERENT_MACRO 4\n", encoding="utf-8")
    assert main(argv) == 2
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["verilator"]
    assert any("BUS_WIDTH" in diag["message"] for diag in result["diagnostics"])

    (tmp_path / "inc/bus.svh").write_text("`define BUS_WIDTH 4\n", encoding="utf-8")
    (tmp_path / "bus_if.sv").write_text(
        "interface bus_if;\n  logic [`BUS_WIDTH-1:0] data;\nendinterface\n",
        encoding="utf-8",
    )
    (tmp_path / "vendor").mkdir()
    (tmp_path / "vendor/unsupported.sv").write_text(
        '`include "bus.svh"\npackage unsupported;\n  logic = ;\nendpackage\n',
        encoding="utf-8",
    )
    with cfg.open("a", encoding="utf-8") as stream:
        stream.write(
            "CFG['pkgs'] = {'vendor': {'path': 'vendor', 'b_path': '/remote/vendor', "
            "'files': ['unsupported.sv']}, 'project': {'path': '.'}}\n"
            "CFG['use'] = [use('vendor'), use('project')]\n"
        )
    assert main(argv) == 2
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["verilator"]
    assert any(
        diag["severity"] == "error" and "Dependency unsupported.sv:3" in diag["message"]
        for diag in result["diagnostics"]
    )
    assert any(
        diag["file"] == "consumer.sv" and diag["line"] == 3 and diag["severity"] == "warning"
        for diag in result["diagnostics"]
    )


def test_verible_retries_with_real_preprocessing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which("verilator") is None:
        pytest.skip("verilator is not installed")
    cfg = _project(tmp_path)
    (tmp_path / "bin").mkdir()
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    (tmp_path / "inc").mkdir()
    (tmp_path / "inc/macros.svh").write_text("`define PROJECT_VALUE 37\n", encoding="utf-8")
    (tmp_path / "first.sv").write_text('`include "macros.svh"\n', encoding="utf-8")
    (tmp_path / "check_top.sv").write_text(
        "module check_top;\n  localparam int Value = `PROJECT_VALUE;\nendmodule\n",
        encoding="utf-8",
    )
    _filelist(tmp_path, ["+incdir+inc", "first.sv", "check_top.sv"])
    _tool(
        tmp_path / "bin/verible-verilog-lint",
        "for source do :; done\n"
        'case "$source" in\n'
        "  first.sv) exit 0 ;;\n"
        "  check_top.sv) printf '%s\\n' \"$source:2:24: preprocessing error at token\"; exit 1 ;;\n"
        "esac\n"
        "line=0\n"
        "while IFS= read -r text; do\n"
        "  line=$((line + 1))\n"
        '  case "$text" in\n'
        '    *"Value = 37;"*) printf \'%s:%s:3: retained rule warning\\n\' "$source" "$line"; '
        "exit 0 ;;\n"
        "  esac\n"
        'done < "$source"\n'
        "exit 2",
    )
    assert main(["-c", str(cfg), "check", "--linters", "verible", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["verible"]
    assert [(diag["file"], diag["line"], diag["message"]) for diag in result["diagnostics"]] == [
        ("check_top.sv", 2, "retained rule warning")
    ]


def test_ignore_matches_message_substring_case_insensitive(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _project(
        project,
        check={
            "linters": ["verible"],
            "ignore": [
                {
                    "linter": "verible",
                    "file": "check_top.sv",
                    "message": "INCLUDE ERROR",
                    "reason": "Generated include index",
                },
            ],
        },
    )
    diagnostics = (
        "check_top.sv:0:1: include error in generated index\n"
        "check_top.sv:2:1: Align here. [Style: trailing-spaces]\n"
    )
    _tool(project / "bin/verible-verilog-lint", f"printf '%s' {shlex.quote(diagnostics)}")

    assert main(["-c", str(config), "check", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["verible"]
    assert result["ignored"] == 1
    assert [(diag["line"], diag["message"]) for diag in result["diagnostics"]] == [
        (2, "Align here. [Style: trailing-spaces]")
    ]


def test_ignore_message_does_not_match_other_diagnostics(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _project(
        project,
        check={
            "linters": ["verible"],
            "ignore": [
                {
                    "linter": "verible",
                    "file": "check_top.sv",
                    "message": "include error",
                    "reason": "Generated include index",
                },
            ],
        },
    )
    diagnostics = (
        "check_top.sv:1:1: include directive is deprecated\n"
        "check_top.sv:2:1: Align here. [Style: trailing-spaces]\n"
    )
    _tool(project / "bin/verible-verilog-lint", f"printf '%s' {shlex.quote(diagnostics)}")

    assert main(["-c", str(config), "check", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["verible"]
    assert result["ignored"] == 0
    assert [diag["line"] for diag in result["diagnostics"]] == [1, 2]


def test_ignore_message_matches_line_zero_diagnostic(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _project(
        project,
        check={
            "linters": ["svlint"],
            "ignore": [
                {
                    "linter": "svlint",
                    "file": "check_top.sv",
                    "message": "failed to include",
                    "reason": "Generated include index",
                },
            ],
        },
    )
    output = "Error: failed to include 'generated.svh'\nFail\tcheck_top.sv:7:3\tstyle_indent\n"
    _tool(project / "bin/svlint", f"printf '%s' {shlex.quote(output)}\nexit 1")

    assert main(["-c", str(config), "check", "--json"]) == 2
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["svlint"]
    assert result["ignored"] == 1
    assert [
        (diag["line"], diag["severity"], diag["message"]) for diag in result["diagnostics"]
    ] == [(7, "error", "style_indent")]


@pytest.mark.parametrize(
    ("entry", "code"),
    [
        ({"message": 5}, "CFG_INVALID"),
        ({"message": ""}, "CFG_INVALID"),
        ({"mesage": "include"}, "CFG_UNKNOWN_KEY"),
    ],
)
def test_ignore_rejects_invalid_message(
    project: Path, entry: dict, code: str, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _project(
        project,
        check={
            "ignore": [
                {"linter": "svlint", "file": "check_top.sv", "reason": "Generated", **entry},
            ],
        },
    )

    assert main(["--json", "-c", str(config), "check"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == code


def test_ignore_message_without_file_matches_fileless_diagnostic(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    output = (
        "%Error: /outside/dependency.sv:3:4: Cannot find module\n"
        "%Warning-UNUSEDSIGNAL: check_top.sv:2:9: Signal is not used\n"
        "%Error: Exiting due to 1 error(s)"
    )
    _tool(project / "bin/verilator", f"printf '%s' {shlex.quote(output)}\nexit 1")

    baseline = _project(project, check={"linters": ["verilator"]})
    assert main(["-c", str(baseline), "check", "--json"]) == 2
    data = json.loads(capsys.readouterr().out)["data"]["linters"]["verilator"]
    assert [(diag["file"], diag["line"]) for diag in data["diagnostics"]] == [
        ("check_top.sv", 2),
        ("", 0),
    ]
    assert "could not check the full compilation unit" in data["diagnostics"][1]["message"]

    config = _project(
        project,
        check={
            "linters": ["verilator"],
            "ignore": [
                {
                    "linter": "verilator",
                    "message": "Could not check the FULL compilation unit",
                    "reason": "External dependency is optional",
                },
            ],
        },
    )
    assert main(["-c", str(config), "check", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)["data"]["linters"]["verilator"]
    assert (result["ignored"], result["errors"], result["warnings"]) == (1, 0, 1)
    assert [(diag["file"], diag["line"], diag["message"]) for diag in result["diagnostics"]] == [
        ("check_top.sv", 2, "Signal is not used")
    ]


@pytest.mark.parametrize(
    ("entry", "code"),
    [
        ({"linter": "svlint", "reason": "Legacy"}, "CFG_INVALID"),
        ({"linter": "svlint", "reason": "Legacy", "rule": "style_indent"}, "CFG_INVALID"),
        ({"linter": "svlint", "reason": "Legacy", "message": ""}, "CFG_INVALID"),
    ],
)
def test_ignore_requires_file_or_message(
    project: Path, entry: dict, code: str, capsys: pytest.CaptureFixture[str]
) -> None:
    config = _project(project, check={"ignore": [entry]})

    assert main(["--json", "-c", str(config), "check"]) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["error"]["code"] == code
    assert "file" in payload["error"]["message"] or "message" in payload["error"]["message"]
