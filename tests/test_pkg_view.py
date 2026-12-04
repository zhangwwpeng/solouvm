"""Tests for per-package human view of `solouvm files`."""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from solouvm.cli import main

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")


def _write(path: Path, text: str = "// fixture\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(root: Path, declarations: str) -> None:
    _write(
        root / "solouvm.conf.py",
        'CFG = {"top": "tb_top", "simulators": [{"name": "fake", "builtin": "fake"}], '
        f"{declarations}}}\n",
    )
    _write(root / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke")]\n')


def test_files_per_package_layout_and_no_wrapping(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_repo = "gitea:zhangwwpeng/" + "very_long_amba_svt_vip_repository_name_" * 2 + "vip.git"
    long_sv = (
        "sverilog/src/subsystem/axi_interconnect/agents/master_slave/"
        "svt_axi_super_long_system_configuration_and_agent_package_definition.sv"
    )
    _project(
        tmp_path,
        f""""pkgs": {{
            "amba_svt": {{"git": {long_repo!r}, "ref": "release/2026.12", "kind": "vip"}},
            "empty_bin": {{"path": "empty_bin", "kind": "vendor"}},
            "project": {{"path": ".", "kind": "tb"}},
        }}, "use": [use("amba_svt"), use("empty_bin"), use("project")]""",
    )
    _write(
        tmp_path / ".solouvm/packages/amba_svt/filelist.py",
        f'PRIORITY = 20\nFILES = {{"tb": [{long_sv!r}]}}\n',
    )
    _write(tmp_path / ".solouvm/packages/amba_svt" / long_sv)
    _write(tmp_path / "empty_bin/filelist.py", "PRIORITY = 30\nFILES = []\n")
    _write(tmp_path / "filelist.py", 'FILES = {"top": ["tb_top.sv"]}\n')
    _write(tmp_path / "tb_top.sv")

    monkeypatch.setattr("solouvm.pkg_view._git_metadata", lambda *_args: "abcdef1234567890")

    assert main(["-c", str(tmp_path), "files"]) == 0
    out = capsys.readouterr().out
    assert not _ANSI_RE.search(out)
    lines = out.splitlines()

    # No cross-package 10-column summary header
    assert not any(
        line.split() == ["PKG", "KIND", "SOURCE", "PRIORITY", "USE#", "FILES", "INCDIR", "DEFINE", "LIB", "STATUS"]
        for line in lines
    )

    # Package headers appear in resolved order on single unwrapped lines > 100 chars
    pkg_lines = [line for line in lines if line.startswith("PKG  ")]
    assert len(pkg_lines) == 3
    assert pkg_lines[0].startswith("PKG  amba_svt  ")
    assert f"source=git:{long_repo} @ release/2026.12 (abcdef1)" in pkg_lines[0]
    assert "priority=20 (pkg)" in pkg_lines[0]
    assert "use#=0  files=1  incdir=0  define=0  lib=0  status=ready" in pkg_lines[0]
    assert len(pkg_lines[0]) > 100
    assert pkg_lines[1].startswith("PKG  empty_bin  ")
    assert pkg_lines[2].startswith("PKG  project  ")

    # File tables have 4 columns (no PKG column) and do not wrap long PATHs
    table_headers = [line.split() for line in lines if line.startswith("GROUP")]
    assert table_headers == [
        ["GROUP", "PATH", "PRIORITY", "NOTE"],
        ["GROUP", "PATH", "PRIORITY", "NOTE"],
    ]
    sv_lines = [line for line in lines if long_sv in line]
    assert len(sv_lines) == 1
    assert len(sv_lines[0]) > 100
    assert sv_lines[0].split() == ["tb", f"../../../../packages/amba_svt/{long_sv}", "20", "-"]

    # Empty package shows explicit (no files)
    empty_idx = lines.index(pkg_lines[1])
    assert lines[empty_idx + 1] == "(no files)"


def test_files_directives_per_package_and_config(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    long_inc = "include/" + "nested_protocol_headers_" * 4 + "defs"
    _project(
        tmp_path,
        """"pkgs": {
            "alpha": {"path": "alpha", "kind": "rtl"},
            "beta": {"path": "beta", "kind": "tb"},
        }, "use": [use("alpha"), use("beta")],
        "incdirs": ["global_inc"], "defines": ["GLOBAL_FLAG=1"]""",
    )
    _write(
        tmp_path / "alpha/filelist.py",
        f'PRIORITY = 10\nINCDIRS = [{long_inc!r}]\nDEFINES = ["ALPHA_DEF=1"]\n'
        'FILES = {"rtl": ["-v cells.v", "src.sv"]}\n',
    )
    _write(tmp_path / "alpha" / long_inc / "h.svh")
    _write(tmp_path / "alpha/cells.v")
    _write(tmp_path / "alpha/src.sv")
    _write(tmp_path / "beta/filelist.py", 'FILES = ["tb.sv"]\n')
    _write(tmp_path / "beta/tb.sv")
    _write(tmp_path / "global_inc/g.svh")

    # -v expands incdirs and defines (not libs), per package + config section
    assert main(["-c", str(tmp_path), "files", "-v"]) == 0
    out_v = capsys.readouterr().out
    assert "INCDIRS" in out_v and "DEFINES" in out_v and "LIBS" not in out_v
    assert "PKG  config  kind=config  incdir=1  define=1  lib=0" in out_v
    assert out_v.index("PKG  alpha") < out_v.index(long_inc) < out_v.index("PKG  beta")
    assert out_v.index("PKG  beta") < out_v.index("PKG  config") < out_v.index("GLOBAL_FLAG=1")
    inc_line = next(line for line in out_v.splitlines() if long_inc in line)
    assert len(inc_line) > 100
    assert ["INCDIRS", "GROUP"] in [line.split() for line in out_v.splitlines()]
    assert ["DEFINES", "GROUP"] in [line.split() for line in out_v.splitlines()]
    assert not any("PKG" in line.split() and "GROUP" in line.split() for line in out_v.splitlines())

    # --libs shows lib table under alpha only; --pkg beta --libs shows (no libs)
    assert main(["-c", str(tmp_path), "files", "--libs"]) == 0
    out_libs = capsys.readouterr().out
    assert ["LIBS", "GROUP"] in [line.split() for line in out_libs.splitlines()]
    assert out_libs.index("PKG  alpha") < out_libs.index("cells.v") < out_libs.index("PKG  beta")

    assert main(["-c", str(tmp_path), "files", "--pkg", "beta", "--libs"]) == 0
    assert "(no libs)" in capsys.readouterr().out


def test_files_show_excluded_attached_to_package(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _project(
        tmp_path,
        '"pkgs": {"parent": {"path": "."}, "child": {"path": "child"}}, "use": [use("parent")]',
    )
    _write(tmp_path / "child/filelist.py", 'FILES = ["src.sv"]\n')
    _write(tmp_path / "child/src.sv")
    _write(tmp_path / "a.sv")
    _write(tmp_path / "filelist.py", 'FILES = ["**/*.sv", "a.sv"]\n')

    assert main(["-c", str(tmp_path), "files", "--show-excluded"]) == 0
    out = capsys.readouterr().out
    assert out.count("PKG  ") == 1
    assert "PKG  parent" in out
    assert "excluded:child-pkg" in out
    assert "dup-of:a.sv" in out


def test_files_limit_truncation_and_filters(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _project(
        tmp_path,
        """"pkgs": {
            "first": {"path": "first", "kind": "rtl"},
            "second": {"path": "second", "kind": "tb"},
        }, "use": [use("first", priority=1), use("second", priority=2)]""",
    )
    _write(tmp_path / "first/filelist.py", 'FILES = ["a.sv", "b.sv"]\n')
    _write(tmp_path / "first/a.sv")
    _write(tmp_path / "first/b.sv")
    _write(tmp_path / "second/filelist.py", 'FILES = ["c.sv"]\n')
    _write(tmp_path / "second/c.sv")

    assert main(["-c", str(tmp_path), "files", "--limit", "1"]) == 0
    out = capsys.readouterr().out
    assert "a.sv" in out and "b.sv" not in out and "c.sv" not in out
    assert "(1 file(s) omitted by --limit)" in out
    assert "(no files)" not in out
    assert "2 more files (solouvm files --limit 0)" in out

    # --kind filter and --export-f still work
    exported = tmp_path / "out.f"
    assert main(["-c", str(tmp_path), "files", "--kind", "tb", "--export-f", str(exported)]) == 0
    out_tb = capsys.readouterr().out
    assert "PKG  second" in out_tb and "PKG  first" not in out_tb
    assert exported.read_text(encoding="utf-8") == "second/c.sv\n"


def test_files_json_and_quiet_and_tty_no_wrap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_file = "rtl/" + "sub_" * 25 + "module.sv"
    _project(tmp_path, '"pkgs": {"rtl": {"path": "rtl", "kind": "rtl"}}, "use": [use("rtl")]')
    _write(tmp_path / "rtl/filelist.py", f'FILES = [{long_file!r}]\n')
    _write(tmp_path / "rtl" / long_file)

    assert main(["-c", str(tmp_path), "--json", "files"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert set(payload["data"].keys()) == {"sources", "entries", "total", "excluded", "directives"}
    assert payload["data"]["sources"][0]["pkg"] == "rtl"
    assert payload["data"]["entries"][0]["pkg_path"] == long_file

    assert main(["-c", str(tmp_path), "--quiet", "files"]) == 0
    assert capsys.readouterr().out == ""

    # Even when stdout claims to be a TTY, long lines must stay unwrapped
    monkeypatch.setattr("solouvm.ui.is_tty", lambda: True)
    assert main(["-c", str(tmp_path), "files"]) == 0
    tty_out = capsys.readouterr().out
    matching = [line for line in tty_out.splitlines() if long_file in line]
    assert len(matching) == 1
    assert len(matching[0]) > 100
