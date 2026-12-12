"""CLI coverage for project formatting and formatter subprocesses."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from solouvm.cli import main

_CONFIG = 'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb_top"}\n'
_PYTHON = "value=1\n"
_SV = "module demo; initial begin $display(1); end endmodule\n"


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "solouvm.conf.py").write_text(_CONFIG, encoding="utf-8")
    return root


@pytest.fixture
def ruff(monkeypatch: pytest.MonkeyPatch) -> str:
    executable = shutil.which(str(Path(sys.executable).with_name("ruff"))) or shutil.which("ruff")
    if not executable:
        pytest.skip("requires Ruff")
    monkeypatch.setenv("SOLOUVM_RUFF", executable)
    return executable


@pytest.fixture
def svfmt(monkeypatch: pytest.MonkeyPatch) -> None:
    executable = shutil.which("svfmt")
    if not executable:
        pytest.skip("requires team svfmt")
    monkeypatch.setenv("SOLOUVM_SVFMT", executable)


def _run(project: Path, *args: str) -> int:
    return main(["-c", str(project), "fmt", *args])


def _fake_tool(path: Path, script: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!{sys.executable}\nimport sys\n{script}", encoding="utf-8")
    path.chmod(0o755)
    return path


@pytest.mark.usefixtures("ruff")
@pytest.mark.parametrize("config", [None, "pyproject.toml", "ruff.toml", ".ruff.toml"])
def test_ruff_width_and_preview(
    project: Path, capsys: pytest.CaptureFixture[str], config: str | None
) -> None:
    source = project / "long.py"
    original = f'result = call("{("a" * 90)}")\n'
    assert 100 < len(original.rstrip()) < 110
    source.write_text(original, encoding="utf-8")
    if config:
        prefix = "[tool.ruff]\n" if config == "pyproject.toml" else ""
        (project / config).write_text(f"{prefix}line-length = 120\n", encoding="utf-8")
    code = 0 if config else 1
    assert _run(project, "--check", "--json", source.name) == code
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "fmt"
    assert payload["ok"] is True
    assert payload["data"] == {"files": ["long.py"], "changed": 0, "would_change": code}
    assert source.read_text(encoding="utf-8") == original
    assert not (project / ".ruff_cache").exists()

    assert _run(project, "--json", source.name) == 0
    assert json.loads(capsys.readouterr().out)["data"]["changed"] == code
    assert len(source.read_text(encoding="utf-8").splitlines()) == (1 if config else 3)
    assert _run(project, "--json", source.name) == 0
    assert json.loads(capsys.readouterr().out)["data"]["changed"] == 0


@pytest.mark.usefixtures("ruff", "svfmt")
def test_mixed_diff_and_write(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    python = project / "case.py"
    sv = project / "demo.sv"
    long_args = ", ".join(f"signal_name_{number}" for number in range(9))
    verilog = f"module demo; initial begin $display({long_args}); end endmodule\n"
    python.write_text(_PYTHON, encoding="utf-8")
    sv.write_text(verilog, encoding="utf-8")
    paths = (python.name, sv.name)

    assert _run(project, "--check", *paths) == 1
    assert "2 file(s) would be formatted" in capsys.readouterr().out
    assert _run(project, "--diff", *paths) == 1
    diff = capsys.readouterr().out
    assert "--- a/case.py\n+++ b/case.py\n" in diff
    assert "--- a/demo.sv\n+++ b/demo.sv\n" in diff
    assert _run(project, "--diff", "--json", *paths) == 1
    data = json.loads(capsys.readouterr().out)["data"]
    assert data == {"files": list(paths), "changed": 0, "would_change": 2, "diff": diff}
    assert python.read_text(encoding="utf-8") == _PYTHON
    assert sv.read_text(encoding="utf-8") == verilog

    assert _run(project, "--json", *paths) == 0
    assert json.loads(capsys.readouterr().out)["data"]["changed"] == 2
    assert python.read_text(encoding="utf-8") == "value = 1\n"
    lines = sv.read_text(encoding="utf-8").splitlines()
    assert "    initial begin" in lines
    assert any(line.startswith("        $display(") for line in lines)
    assert max(map(len, lines)) <= 120
    assert _run(project, "--check", *paths) == 0


def test_svfmt_called_without_define_or_incdir(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub = _fake_tool(
        project / "bin" / "svfmt",
        """assert "--define" not in sys.argv, sys.argv
assert "--incdir" not in sys.argv, sys.argv
assert "--column_limit=99" in sys.argv
assert "--example=with space" in sys.argv
assert sys.argv[-4:] == ["--inplace=false", "--stdin_name", "src/demo.sv", "-"]
sys.stdout.buffer.write(sys.stdin.buffer.read())
""",
    )
    monkeypatch.setenv("SOLOUVM_SVFMT", str(stub))
    monkeypatch.setenv("SOLOUVM_SVFMT_ARGS", """--column_limit=99 '--example=with space'""")
    files = {
        "solouvm.conf.py": (
            _CONFIG + 'CFG["incdirs"] = ["config_inc"]\n'
            'CFG["defines"] = ["OVERRIDE=#7", "CONFIG_ONLY"]\n'
        ),
        "filelist.py": (
            'FILES = {"tb": ["src/demo.sv", "+incdir+filelist_inc", '
            '"+define+FROM_FILELIST=compiled+OVERRIDE=#8"]}\n'
        ),
        "src/demo.sv": (
            '`include "local.svh"\n'
            "interface demo(input logic clk);\n"
            "  clocking cb @(posedge clk);\n"
            "    default input `INPUT_SKEW output `OUTPUT_SKEW;\n"
            "  endclocking\nendinterface\n"
        ),
        "src/local.svh": "`define INPUT_SKEW #1step\n`define OUTPUT_SKEW #1ns\n",
    }
    for name, text in files.items():
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    assert _run(project, "--check", "--json", "src/demo.sv") == 0
    assert json.loads(capsys.readouterr().out)["data"] == {
        "files": ["src/demo.sv"],
        "changed": 0,
        "would_change": 0,
    }
    assert all((project / name).read_text(encoding="utf-8") == text for name, text in files.items())


@pytest.mark.usefixtures("ruff")
def test_file_selection_and_external_paths(
    project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    if shutil.which("git") is None:
        pytest.skip("requires Git")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    external = tmp_path / "package"
    external.mkdir()
    outside = external / "external.py"
    outside.write_text(_PYTHON, encoding="utf-8")
    (project / "solouvm.conf.py").write_text(
        _CONFIG + 'CFG["pkgs"] = {"external": {"path": "../package", "b_path": "/opt/package"}}\n'
        'CFG["use"] = [use("external")]\n',
        encoding="utf-8",
    )
    (project / "alias.py").symlink_to(outside)
    (project / "package_link").symlink_to(external, target_is_directory=True)
    for name in ("test.py", "untracked.py", ".solouvm/internal.py", "build/output.py"):
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(_PYTHON, encoding="utf-8")
    subprocess.run(
        ["git", "add", "--", "project/test.py", "project/alias.py", "project/.solouvm", "package"],
        cwd=tmp_path,
        check=True,
    )

    assert _run(project, "--json") == 0
    assert json.loads(capsys.readouterr().out)["data"]["files"] == ["test.py"]
    for name in ("untracked.py", ".solouvm/internal.py", "build/output.py", "alias.py"):
        assert (project / name).read_text(encoding="utf-8") == _PYTHON
    for name in ("../package/external.py", "alias.py", "package_link"):
        assert _run(project, "--json", name) == 2
        assert json.loads(capsys.readouterr().out)["error"]["code"] == "CFG_INVALID"
    assert _run(project, "--check", "untracked.py") == 1
    assert outside.read_text(encoding="utf-8") == _PYTHON


@pytest.mark.usefixtures("ruff")
def test_non_git_directory_selection(project: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cases = project / "cases"
    cases.mkdir()
    (cases / "case.py").write_text(_PYTHON, encoding="utf-8")
    (cases / "env").mkdir()
    ignored = cases / "env" / "case.py"
    ignored.write_text(_PYTHON, encoding="utf-8")
    assert _run(project, "--json", "cases") == 0
    assert json.loads(capsys.readouterr().out)["data"] == {
        "files": ["cases/case.py"],
        "changed": 1,
        "would_change": 0,
    }
    assert ignored.read_text(encoding="utf-8") == _PYTHON


def _set_exclude(project: Path, patterns: list[str]) -> None:
    (project / "solouvm.conf.py").write_text(
        _CONFIG + f'CFG["fmt"] = {{"exclude": {json.dumps(patterns)}}}\n',
        encoding="utf-8",
    )


@pytest.mark.usefixtures("ruff")
@pytest.mark.parametrize("git_project", [False, True])
def test_exclude_filters_scanned_files(
    project: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    git_project: bool,
) -> None:
    skipped = {
        "verif/svt_tb/gen.py": _PYTHON,
        "verif/svt_tb/nested/x.sv": _SV,
        "rtl/top.v": _SV,
        "rtl/ip/core.v": _SV,
        "generated_root.sv": _SV,
        "src/generated_nested.sv": _SV,
        "src/local.py": _PYTHON,
    }
    for name, text in {**skipped, "keep.py": _PYTHON, "src/nested/local.py": _PYTHON}.items():
        source = project / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text(text, encoding="utf-8")
    _set_exclude(project, ["verif/svt_tb/**", "rtl/**/*.v", "**/generated_*.sv", "src/*.py"])
    if git_project:
        if shutil.which("git") is None:
            pytest.skip("requires Git")
        subprocess.run(["git", "init", "-q"], cwd=project, check=True)
        subprocess.run(["git", "add", "."], cwd=project, check=True)
    stub = _fake_tool(project / "bin" / "svfmt", 'sys.exit("excluded source reached formatter")\n')
    monkeypatch.setenv("SOLOUVM_SVFMT", str(stub))

    assert _run(project, "--json", "--diff", "--check") == 1
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["files"] == ["keep.py", "solouvm.conf.py", "src/nested/local.py"]
    assert data["would_change"] == 2
    assert "+++ b/keep.py" in data["diff"]
    assert all(name not in data["diff"] for name in skipped)
    assert "skipped" not in data
    assert _run(project, "--json") == 0
    data = json.loads(capsys.readouterr().out)["data"]
    assert data["files"] == ["keep.py", "solouvm.conf.py", "src/nested/local.py"]
    assert data["changed"] == 2
    assert "skipped" not in data
    assert (project / "keep.py").read_text(encoding="utf-8") == "value = 1\n"
    assert all(
        (project / name).read_text(encoding="utf-8") == text for name, text in skipped.items()
    )


def test_explicit_excluded_path_is_skipped(
    project: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    source = project / "verif" / "svt_tb" / "x.sv"
    source.parent.mkdir(parents=True)
    source.write_text(_SV, encoding="utf-8")
    _set_exclude(project, ["verif/svt_tb/**"])
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("SOLOUVM_SVFMT", raising=False)

    assert _run(project, "--check", "verif/svt_tb/x.sv") == 0
    captured = capsys.readouterr()
    assert "skipping verif/svt_tb/x.sv (fmt.exclude)" in captured.err
    assert "0 file(s) would be formatted" in captured.out

    assert _run(project, "--json", str(source), "verif/svt_tb") == 0
    captured = capsys.readouterr()
    assert captured.err == ""
    data = json.loads(captured.out)["data"]
    assert data == {
        "files": [],
        "changed": 0,
        "would_change": 0,
        "skipped": ["verif/svt_tb", "verif/svt_tb/x.sv"],
    }
    assert source.read_text(encoding="utf-8") == _SV


@pytest.mark.usefixtures("ruff")
def test_exclude_defaults_to_no_exclusion(
    project: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    gen = project / "verif" / "svt_tb" / "gen.py"
    gen.parent.mkdir(parents=True)
    gen.write_text(_PYTHON, encoding="utf-8")
    assert _run(project, "--json") == 0
    files = json.loads(capsys.readouterr().out)["data"]["files"]
    assert "verif/svt_tb/gen.py" in files
    assert gen.read_text(encoding="utf-8") == "value = 1\n"


@pytest.mark.parametrize("filename, tool", [("case.py", "ruff"), ("demo.svh", "svfmt")])
def test_missing_tool(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    filename: str,
    tool: str,
) -> None:
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv(f"SOLOUVM_{tool.upper()}", raising=False)
    (project / filename).touch()
    assert _run(project, "--json", filename) == 2
    payload = json.loads(capsys.readouterr().out)
    assert payload["command"] == "fmt"
    assert payload["ok"] is False
    assert payload["error"]["code"] == "TOOL_MISSING"
    hint = payload["error"]["hint"]
    assert f"SOLOUVM_{tool.upper()}" in hint
    assert ("~/workspace/svfmt" if tool == "svfmt" else "pip install ruff") in hint


def test_sv_failure_continues_without_ruff(
    project: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    stub = _fake_tool(
        project / "bin" / "svfmt",
        """name = sys.argv[sys.argv.index("--stdin_name") + 1]
assert "--failsafe_success=false" in sys.argv
assert sys.argv[sys.argv.index("--column_limit") + 1] == "120"
assert sys.argv[sys.argv.index("-indentation_spaces") + 1] == "4"
assert sys.argv[-1] == "-"
if name == "a.svh":
    sys.stdout.write("partial output")
    sys.exit("unsafe formatting")
sys.stdout.write(sys.stdin.read().upper())
""",
    )
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("SOLOUVM_SVFMT", str(stub))
    for name in ("a.svh", "b.v", "c.vh"):
        (project / name).write_text(_SV, encoding="utf-8")
    assert _run(project, "--json", "a.svh", "b.v", "c.vh") == 2
    captured = capsys.readouterr()
    assert captured.err == ""
    assert json.loads(captured.out)["data"] == {
        "files": ["a.svh", "b.v", "c.vh"],
        "changed": 2,
        "would_change": 0,
        "failed": [{"file": "a.svh", "stderr": "unsafe formatting"}],
    }
    assert (project / "a.svh").read_text(encoding="utf-8") == _SV
    assert (project / "b.v").read_text(encoding="utf-8") == _SV.upper()
    assert (project / "c.vh").read_text(encoding="utf-8") == _SV.upper()


def test_ruff_prefers_project_venv_then_env_override(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PATH", "")
    monkeypatch.delenv("SOLOUVM_RUFF", raising=False)
    source = project / "case.py"
    source.write_text(_PYTHON, encoding="utf-8")
    _fake_tool(project / ".venv" / "bin" / "ruff", 'print("value = 2")\n')
    assert _run(project, source.name) == 0
    assert source.read_text(encoding="utf-8") == "value = 2\n"

    override = _fake_tool(project / "bin" / "ruff", 'print("value = 3")\n')
    monkeypatch.setenv("SOLOUVM_RUFF", str(override))
    assert _run(project, source.name) == 0
    assert source.read_text(encoding="utf-8") == "value = 3\n"


def _set_fmt(project: Path, **settings: object) -> None:
    (project / "solouvm.conf.py").write_text(
        _CONFIG + f'CFG["fmt"] = {settings!r}\n', encoding="utf-8"
    )


@pytest.mark.parametrize("tool, filename", [("ruff", "demo.py"), ("svfmt", "demo.sv")])
def test_configured_command_bypasses_tool_lookup(
    project: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tool: str,
    filename: str,
) -> None:
    preset = _fake_tool(project / "env-bin" / tool, 'sys.exit("used environment override")\n')
    monkeypatch.setenv(f"SOLOUVM_{tool.upper()}", str(preset))
    command = _fake_tool(
        project / "custom tools" / tool, "sys.stdout.buffer.write(sys.stdin.buffer.read())\n"
    )
    (project / filename).touch()
    _set_fmt(project, **{tool: {"command": command.relative_to(project).as_posix()}})
    assert _run(project, "--check", filename) == 0
    capsys.readouterr()

    _set_fmt(project, **{tool: {"command": "/nonexistent"}})
    assert _run(project, "--json", filename) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["code"] == "TOOL_MISSING"
    assert "/nonexistent" in error["message"]


@pytest.mark.parametrize("args", [[], ["--column_limit", "80", "--example=with space"]])
def test_svfmt_replaces_team_args_and_appends_environment(
    project: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    expected = [*args, "--one=two words", "--inplace=false", "--stdin_name", "demo.sv", "-"]
    stub = _fake_tool(
        project / "bin" / "svfmt",
        f"assert sys.argv[1:] == {expected!r}, sys.argv\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n",
    )
    monkeypatch.setenv("SOLOUVM_SVFMT", str(stub))
    monkeypatch.setenv("SOLOUVM_SVFMT_ARGS", "'--one=two words'")
    (project / "demo.sv").write_text(_SV, encoding="utf-8")
    _set_fmt(project, svfmt={"args": args})
    assert _run(project, "--check", "demo.sv") == 0


@pytest.mark.usefixtures("ruff")
@pytest.mark.parametrize("args", [["--line-length", "120"], ["--line-length=120"]])
def test_ruff_args_override_fallback_width(project: Path, args: list[str]) -> None:
    original = f'result = call("{("a" * 93)}")\n'
    (project / "long.py").write_text(original, encoding="utf-8")
    assert _run(project, "--check", "long.py") == 1
    _set_fmt(project, ruff={"args": args})
    assert _run(project, "--check", "long.py") == 0
