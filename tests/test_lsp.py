"""Tests for ``solouvm lsp`` workspace artifact generation."""

from __future__ import annotations

import hashlib
import json
import textwrap
from pathlib import Path

import pytest

from solouvm.cli import main


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _setup_pkg_project(tmp_path: Path, *, with_uvm_home: str | None = None) -> Path:
    (tmp_path / "rtl").mkdir()
    (tmp_path / "rtl" / "dut.sv").write_text("module dut; endmodule\n", encoding="utf-8")
    (tmp_path / "rtl" / "sub.sv").write_text("module sub; endmodule\n", encoding="utf-8")
    (tmp_path / "verif" / "include").mkdir(parents=True)
    (tmp_path / "verif" / "tb").mkdir(parents=True)
    (tmp_path / "verif" / "tb" / "tb_top.sv").write_text(
        "module tb_top; endmodule\n", encoding="utf-8"
    )
    (tmp_path / "verif" / "vip_pkg.sv").write_text(
        "package vip_pkg; import uvm_pkg::*; endpackage\n", encoding="utf-8"
    )

    uvm_pkg_dir = tmp_path / ".solouvm" / "packages" / "uvm-questa-1.2"
    (uvm_pkg_dir / "src" / "dpi").mkdir(parents=True)
    (uvm_pkg_dir / "src" / "uvm_pkg.sv").write_text(
        "package uvm_pkg; endpackage\n", encoding="utf-8"
    )
    (uvm_pkg_dir / "filelist.py").write_text(
        textwrap.dedent("""\
            import solouvm
            PRIORITY = 10
            def files():
                if solouvm.current_simulator() != "questa":
                    return {}
                return {"rtl": ["+incdir+src", "+incdir+src/dpi", "src/uvm_pkg.sv"]}
            """),
        encoding="utf-8",
    )

    (tmp_path / "filelist.py").write_text(
        textwrap.dedent("""\
            FILES = {
                "rtl": ["rtl/dut.sv", "rtl/sub.sv"],
                "tb": ["+incdir+verif/include", "verif/vip_pkg.sv"],
                "top": ["verif/tb/tb_top.sv"],
            }
            """),
        encoding="utf-8",
    )
    (tmp_path / "case.py").write_text(
        "from solouvm import Case\nCASES = [Case(name='smoke')]\n",
        encoding="utf-8",
    )
    uvm_line = f'        "uvm_src": {with_uvm_home!r},\n' if with_uvm_home is not None else ""
    (tmp_path / "solouvm.conf.py").write_text(
        textwrap.dedent(f"""\
            from solouvm import use

            CFG = {{
                "project": "demo",
                "default_simulator": "questa",
                "simulators": [
                    {{
                        "name": "questa",
                        "builtin": "questa",
                        "use": [use("uvm-questa-1.2", lib="uvm12"), use("project")],
                        "defines": ["QUESTA", "SELF_TEST"],
                    }},
                    {{
                        "name": "vcs",
                        "builtin": "vcs",
                        "use": [use("project")],
                        "defines": ["SYNOPSYS_SV"],
                    }},
                ],
                "top": "tb_top",
                "pkgs": {{
                    "uvm-questa-1.2": {{
                        "git": "https://example.invalid/uvm-questa-1.2.git",
                        "ref": "{"0" * 40}",
                    }},
                    "project": {{"path": "."}},
                }},
                "check": {{
                    "slang_args": [
                        "--single-unit",
                        "--timescale",
                        "1ns/1ps",
                        "-Wno-unknown-sys-name",
                    ],
            {uvm_line}    }},
            }}
            """),
        encoding="utf-8",
    )
    return tmp_path


def test_lsp_generates_full_rtl_and_server_json_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    proj = _setup_pkg_project(proj_dir)
    # Even if host UVM_HOME is set, pkg-provided uvm_pkg.sv should not be duplicated.
    host_uvm = tmp_path / "host_uvm"
    (host_uvm / "src").mkdir(parents=True)
    (host_uvm / "src" / "uvm_pkg.sv").write_text("package uvm_pkg; endpackage\n", encoding="utf-8")
    monkeypatch.setenv("UVM_HOME", str(host_uvm))

    assert main(["-c", str(proj), "lsp"]) == 0
    out = capsys.readouterr().out
    assert ".solouvm/lsp/filelist.f" in out

    full_path = proj / ".solouvm" / "lsp" / "filelist.f"
    rtl_path = proj / ".solouvm" / "lsp" / "filelist.rtl.f"
    srv_path = proj / ".slang" / "server.json"
    assert full_path.is_file()
    assert rtl_path.is_file()
    assert srv_path.is_file()

    full_lines = full_path.read_text(encoding="utf-8").splitlines()
    rtl_lines = rtl_path.read_text(encoding="utf-8").splitlines()

    # No absolute paths in generated .f files
    for line in [*full_lines, *rtl_lines]:
        if line.startswith(("+incdir+", "-v ", "-y ")):
            target = line[len("+incdir+") :] if line.startswith("+incdir+") else line[3:]
            assert not target.startswith("/")
        elif not line.startswith("+"):
            assert not line.startswith("/")

    assert ".solouvm/packages/uvm-questa-1.2/src/uvm_pkg.sv" in full_lines
    assert "verif/tb/tb_top.sv" in full_lines
    assert str(host_uvm) not in full_path.read_text(encoding="utf-8")

    # Compare RTL source lines against .solouvm/gen/filelist.rtl.f
    assert main(["-c", str(proj), "gen"]) == 0
    capsys.readouterr()
    gen_rtl_lines = (
        (proj / ".solouvm" / "gen" / "filelist.rtl.f").read_text(encoding="utf-8").splitlines()
    )

    def _sources(lines: list[str]) -> set[str]:
        return {ln for ln in lines if ln and not ln.startswith("+")}

    assert _sources(rtl_lines) == _sources(gen_rtl_lines)
    assert ".solouvm/packages/uvm-questa-1.2/src/uvm_pkg.sv" not in rtl_lines

    server_cfg = json.loads(srv_path.read_text(encoding="utf-8"))
    assert server_cfg["build"] == ".solouvm/lsp/filelist.f"
    assert server_cfg["buildPattern"] == ".solouvm/lsp/*.f"
    assert server_cfg["builds"] == [
        {"name": "full", "glob": ".solouvm/lsp/filelist.f"},
        {"name": "rtl", "glob": ".solouvm/lsp/filelist.rtl.f"},
    ]
    # slang-server 不支持 --single-unit，生成时剔除，避免启动告警
    assert server_cfg["flags"] == "--timescale 1ns/1ps -Wno-unknown-sys-name"
    assert server_cfg["index"] == [{"dirs": ["rtl", "verif"]}]
    assert ".solouvm/packages/uvm-questa-1.2/src" in server_cfg["incdirs"]
    assert "verif/include" in server_cfg["incdirs"]

    # Idempotence: second run produces identical sha256
    h1 = {p: _sha256(p) for p in (full_path, rtl_path, srv_path)}
    assert main(["-c", str(proj), "lsp"]) == 0
    capsys.readouterr()
    h2 = {p: _sha256(p) for p in (full_path, rtl_path, srv_path)}
    assert h1 == h2


def test_lsp_check_and_stdout_modes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    proj = _setup_pkg_project(proj_dir)

    # --check before generation: returns 1 and writes nothing
    assert main(["-c", str(proj), "lsp", "--check"]) == 1
    out = capsys.readouterr().out
    assert "out of date" in out
    assert not (proj / ".solouvm" / "lsp").exists()
    assert not (proj / ".slang").exists()

    # --stdout: returns 0 and writes nothing
    assert main(["-c", str(proj), "lsp", "--stdout", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["command"] == "lsp"
    assert payload["data"]["mode"] == "stdout"
    assert ".solouvm/lsp/filelist.f" in payload["data"]["contents"]
    assert not (proj / ".solouvm" / "lsp").exists()
    assert not (proj / ".slang").exists()

    # --check and --stdout are mutually exclusive -> exit 2
    assert main(["-c", str(proj), "lsp", "--check", "--stdout", "--json"]) == 2
    err_payload = json.loads(capsys.readouterr().out)
    assert err_payload["ok"] is False
    assert err_payload["error"]["code"] == "CFG_INVALID"

    # Generate, then --check passes
    assert main(["-c", str(proj), "lsp"]) == 0
    capsys.readouterr()
    assert main(["-c", str(proj), "lsp", "--check", "--json"]) == 0
    ok_payload = json.loads(capsys.readouterr().out)
    assert ok_payload["data"]["ok"] is True
    assert ok_payload["data"]["stale"] == []

    # Corrupt one file -> --check returns 1 and does not overwrite
    srv_path = proj / ".slang" / "server.json"
    srv_path.write_text("{}\n", encoding="utf-8")
    assert main(["-c", str(proj), "lsp", "--check", "--json"]) == 1
    stale_payload = json.loads(capsys.readouterr().out)
    assert stale_payload["data"]["stale"] == [".slang/server.json"]
    assert srv_path.read_text(encoding="utf-8") == "{}\n"


def test_lsp_sim_selection_uvm_fallback_and_exclude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    proj_dir = tmp_path / "proj"
    proj_dir.mkdir()
    proj = _setup_pkg_project(proj_dir)
    monkeypatch.delenv("UVM_HOME", raising=False)

    # vcs simulator in _setup_pkg_project does not include uvm-questa-1.2 -> warns about missing UVM
    assert main(["-c", str(proj), "lsp", "--sim", "vcs", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["sim"] == "vcs"
    assert any("uvm_pkg.sv" in w for w in payload["data"]["warnings"])
    full_text = (proj / ".solouvm" / "lsp" / "filelist.f").read_text(encoding="utf-8")
    assert "+define+SYNOPSYS_SV" in full_text
    assert "+define+QUESTA" not in full_text

    # When UVM_HOME is set outside project root, ${UVM_HOME}/src is preserved without absolute path
    ext_uvm = tmp_path / "ext_uvm"
    (ext_uvm / "src").mkdir(parents=True)
    (ext_uvm / "src" / "uvm_pkg.sv").write_text("package uvm_pkg; endpackage\n", encoding="utf-8")
    monkeypatch.setenv("UVM_HOME", str(ext_uvm))

    assert main(["-c", str(proj), "lsp", "--sim", "vcs", "--json"]) == 0
    payload2 = json.loads(capsys.readouterr().out)
    assert payload2["data"]["warnings"] == []
    full_lines = (proj / ".solouvm" / "lsp" / "filelist.f").read_text(encoding="utf-8").splitlines()
    assert "+incdir+${UVM_HOME}/src" in full_lines
    assert "${UVM_HOME}/src/uvm_pkg.sv" in full_lines
    assert str(ext_uvm) not in "\n".join(full_lines)

    # check.exclude filters files from both full and rtl filelists
    conf_path = proj / "solouvm.conf.py"
    conf_text = conf_path.read_text(encoding="utf-8").replace(
        '"slang_args":',
        '"exclude": ["rtl/sub.sv"],\n        "slang_args":',
    )
    conf_path.write_text(conf_text, encoding="utf-8")
    assert main(["-c", str(proj), "lsp"]) == 0
    capsys.readouterr()
    full_after = (proj / ".solouvm" / "lsp" / "filelist.f").read_text(encoding="utf-8")
    rtl_after = (proj / ".solouvm" / "lsp" / "filelist.rtl.f").read_text(encoding="utf-8")
    assert "rtl/sub.sv" not in full_after
    assert "rtl/sub.sv" not in rtl_after


def test_lsp_root_level_file_and_human_stdout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "top.sv").write_text("module top; endmodule\n", encoding="utf-8")
    (tmp_path / "filelist.py").write_text('FILES = {"rtl": ["top.sv"]}\n', encoding="utf-8")
    (tmp_path / "case.py").write_text(
        "from solouvm import Case\nCASES = [Case(name='smoke')]\n", encoding="utf-8"
    )
    (tmp_path / "solouvm.conf.py").write_text(
        textwrap.dedent("""\
            CFG = {
                "top": "top",
                "simulators": [{"name": "fake", "builtin": "fake"}],
                "check": {"slang_args": ["--single-unit", "-D", "MY VAL"]},
            }
            """),
        encoding="utf-8",
    )

    assert main(["-c", str(tmp_path), "lsp", "--stdout"]) == 0
    out = capsys.readouterr().out
    assert "=== .solouvm/lsp/filelist.f ===" in out
    assert "=== .solouvm/lsp/filelist.rtl.f ===" in out
    assert "=== .slang/server.json ===" in out

    assert main(["-c", str(tmp_path), "lsp"]) == 0
    capsys.readouterr()
    srv = json.loads((tmp_path / ".slang" / "server.json").read_text(encoding="utf-8"))
    assert srv["index"] == [{"dirs": ["."], "excludeDirs": [".solouvm", ".git"]}]
    assert srv["flags"] == '-D "MY VAL"'
