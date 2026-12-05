"""Tests for two-table human view of `solouvm files`."""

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


def test_files_two_table_layout_and_no_wrapping(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_repo = "gitea:zhangwwpeng/" + "very_long_amba_svt_vip_repository_name_" * 2 + "vip.git"
    long_sv = (
        "sverilog/src/subsystem/axi_interconnect/agents/master_slave/"
        "svt_axi_super_long_system_configuration_and_agent_package_definition.sv"
    )
    _project(
        tmp_path,
        f""""pkgs": {{
            "uvm-1.2": {{"git": "gitea:zhangwwpeng/uvm-1.2.git", "kind": "uvm"}},
            "amba_svt": {{"git": {long_repo!r}, "ref": "release/2026.12", "kind": "vip"}},
            "empty_bin": {{"path": "empty_bin", "kind": "vendor"}},
            "empty_two": {{"path": "empty_two", "kind": "vendor"}},
            "project": {{"path": ".", "kind": "tb"}},
        }}, "use": [use("uvm-1.2"), use("amba_svt"), use("empty_bin"), use("empty_two"), use("project")]""",  # noqa: E501  # fixture config literal
    )
    _write(
        tmp_path / ".solouvm/packages/uvm-1.2/filelist.py",
        'PRIORITY = 10\nINCDIRS = ["src"]\nFILES = {"rtl": ["src/uvm_pkg.sv"]}\n',
    )
    _write(tmp_path / ".solouvm/packages/uvm-1.2/src/uvm_pkg.sv")
    _write(
        tmp_path / ".solouvm/packages/amba_svt/filelist.py",
        f'PRIORITY = 20\nFILES = {{"tb": [{long_sv!r}]}}\n',
    )
    _write(tmp_path / ".solouvm/packages/amba_svt" / long_sv)
    _write(tmp_path / "empty_bin/filelist.py", "PRIORITY = 30\nFILES = []\n")
    _write(tmp_path / "empty_two/filelist.py", "PRIORITY = 40\nFILES = []\n")
    _write(tmp_path / "filelist.py", 'FILES = {"top": ["tb/top.sv"]}\n')
    _write(tmp_path / "tb/top.sv")

    monkeypatch.setattr("solouvm.pkg_view._git_metadata", lambda *_args: "abcdef1234567890")

    assert main(["-c", str(tmp_path), "files"]) == 0
    out = capsys.readouterr().out
    assert not _ANSI_RE.search(out)
    assert "(no files)" not in out
    assert "../../../../" not in out
    lines = out.splitlines()
    split_lines = [line.split() for line in lines]

    # Package summary table: 6 columns (no KIND, no USE#), all 5 packages in order
    summary_header = ["PKG", "SOURCE", "PRIORITY", "FILES", "INCDIR", "STATUS"]
    assert split_lines.count(summary_header) == 1
    assert not any("KIND" in row or "USE#" in row for row in split_lines)

    summary_idx = split_lines.index(summary_header)
    summary_rows = lines[summary_idx + 1 : summary_idx + 6]
    assert summary_rows[0].split() == [
        "uvm-1.2",
        "git:gitea:zhangwwpeng/uvm-1.2.git",
        "@",
        "abcdef1",
        "10",
        "(pkg)",
        "1",
        "1",
        "ready",
    ]
    assert f"git:{long_repo} @ release/2026.12" in summary_rows[1]
    assert "(abcdef1)" not in summary_rows[1]
    assert len(summary_rows[1]) > 100
    assert summary_rows[2].split() == [
        "empty_bin",
        "dir:empty_bin",
        "30",
        "(pkg)",
        "0",
        "0",
        "ready",
    ]
    assert summary_rows[3].split() == [
        "empty_two",
        "dir:empty_two",
        "40",
        "(pkg)",
        "0",
        "0",
        "ready",
    ]
    assert summary_rows[4].split() == ["project", "dir:.", "100", "(default)", "1", "0", "ready"]

    # File detail table: single 3-column table (no NOTE when no notes/excluded), empty pkgs omitted
    file_header = ["PKG", "GROUP", "PATH"]
    assert split_lines.count(file_header) == 1
    file_idx = split_lines.index(file_header)
    file_rows = lines[file_idx + 1 : file_idx + 4]
    assert file_rows[0].split() == ["uvm-1.2", "rtl", "uvm-1.2/src/uvm_pkg.sv"]
    assert file_rows[1].split() == ["amba_svt", "tb", f"amba_svt/{long_sv}"]
    assert len(file_rows[1]) > 100
    assert file_rows[2].split() == ["project", "top", "tb/top.sv"]
    assert all("empty_bin" not in row and "empty_two" not in row for row in file_rows)


def test_files_directives_tables_and_config(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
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

    # -v expands incdirs and defines (not libs), with PKG column + preserved PKG config section
    assert main(["-c", str(tmp_path), "files", "-v"]) == 0
    out_v = capsys.readouterr().out
    assert "../../../../" not in out_v
    assert "INCDIRS" in out_v and "DEFINES" in out_v and "LIBS" not in out_v
    assert "PKG  config  kind=config  incdir=1  define=1  lib=0" in out_v
    split_v = [line.split() for line in out_v.splitlines()]
    assert ["PKG", "INCDIRS", "GROUP"] in split_v
    assert ["PKG", "DEFINES", "GROUP"] in split_v
    assert ["alpha", f"alpha/{long_inc}", "-"] in split_v
    assert ["alpha", "ALPHA_DEF=1", "-"] in split_v
    assert ["config", "global_inc", "-"] in split_v
    assert ["config", "GLOBAL_FLAG=1", "-"] in split_v
    inc_line = next(line for line in out_v.splitlines() if long_inc in line)
    assert len(inc_line) > 100
    assert out_v.index("ALPHA_DEF=1") < out_v.index("PKG  config") < out_v.index("GLOBAL_FLAG=1")

    # --libs shows lib table with PKG column (alpha only); --pkg beta --libs shows (no libs)
    assert main(["-c", str(tmp_path), "files", "--libs"]) == 0
    out_libs = capsys.readouterr().out
    split_libs = [line.split() for line in out_libs.splitlines()]
    assert ["PKG", "LIBS", "GROUP"] in split_libs
    assert ["alpha", "alpha/cells.v", "rtl"] in split_libs
    assert not any(row[:1] == ["beta"] and len(row) == 3 and row[1] != "rtl" for row in split_libs)

    assert main(["-c", str(tmp_path), "files", "--pkg", "beta", "--libs"]) == 0
    assert "(no libs)" in capsys.readouterr().out


def test_files_show_excluded_and_outside_root_note_column(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "proj"
    ext = tmp_path / "ext_ip"
    _project(
        root,
        '"pkgs": {"parent": {"path": "."}, "child": {"path": "child"}}, "use": [use("parent")]',
    )
    _write(root / "child/filelist.py", 'FILES = ["src.sv"]\n')
    _write(root / "child/src.sv")
    _write(root / "a.sv")
    _write(root / "filelist.py", 'FILES = ["**/*.sv", "a.sv"]\n')

    assert main(["-c", str(root), "files", "--show-excluded"]) == 0
    out = capsys.readouterr().out
    split_lines = [line.split() for line in out.splitlines()]
    assert ["PKG", "GROUP", "PATH", "NOTE"] in split_lines
    assert ["parent", "rtl", "a.sv", "-"] in split_lines
    assert ["parent", "rtl", "child/src.sv", "excluded:child-pkg"] in split_lines
    assert ["parent", "rtl", "a.sv", "dup-of:a.sv"] in split_lines

    # External package note ("outside-root") also triggers NOTE column
    _write(ext / "filelist.py", 'FILES = ["ip.sv"]\n')
    _write(ext / "ip.sv")
    _project(
        root,
        f'"pkgs": {{"ext": {{"path": {str(ext)!r}, "b_path": "/farm/ext"}}}}, "use": [use("ext")]',
    )
    assert main(["-c", str(root), "files"]) == 0
    ext_lines = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert ["PKG", "GROUP", "PATH", "NOTE"] in ext_lines
    assert ["ext", "rtl", "/farm/ext/ip.sv", "outside-root"] in ext_lines


def test_files_limit_truncation_and_filters(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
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
    split_lines = [line.split() for line in out.splitlines()]
    # Summary table remains complete even when file detail rows are truncated
    assert ["first", "dir:first", "1", "(use)", "2", "0", "ready"] in split_lines
    assert ["second", "dir:second", "2", "(use)", "1", "0", "ready"] in split_lines
    assert ["first", "rtl", "first/a.sv"] in split_lines
    assert "b.sv" not in out and "c.sv" not in out
    assert "(no files)" not in out
    assert "2 more files (solouvm files --limit 0)" in out

    # --kind filter and --export-f still work
    exported = tmp_path / "out.f"
    assert main(["-c", str(tmp_path), "files", "--kind", "tb", "--export-f", str(exported)]) == 0
    out_tb = capsys.readouterr().out
    split_tb = [line.split() for line in out_tb.splitlines()]
    assert ["second", "dir:second", "2", "(use)", "1", "0", "ready"] in split_tb
    assert not any(row[:1] == ["first"] for row in split_tb)
    assert exported.read_text(encoding="utf-8") == "second/c.sv\n"


def test_files_json_and_quiet_and_tty_no_wrap(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_file = "rtl/" + "sub_" * 25 + "module.sv"
    _project(tmp_path, '"pkgs": {"rtl": {"path": "rtl", "kind": "rtl"}}, "use": [use("rtl")]')
    _write(tmp_path / "rtl/filelist.py", f"FILES = [{long_file!r}]\n")
    _write(tmp_path / "rtl" / long_file)

    assert main(["-c", str(tmp_path), "--json", "files"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert set(payload["data"].keys()) == {"sources", "entries", "total", "excluded", "directives"}
    assert payload["data"]["sources"][0]["pkg"] == "rtl"
    assert payload["data"]["sources"][0]["kind"] == "rtl"
    assert payload["data"]["sources"][0]["use_index"] == 0
    assert payload["data"]["sources"][0]["priority_source"] == "default"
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
