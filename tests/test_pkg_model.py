"""Unified package declarations, resolution, and diagnostic CLI coverage."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from solouvm.cli import main
from solouvm.config import load_config
from solouvm.errors import ConfigError


def _write(path: Path, text: str = "// fixture\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(root: Path, declarations: str) -> None:
    _write(root / "solouvm.conf.py", (
        'CFG = {"top": "tb_top", "simulators": [{"name": "fake", "builtin": "fake"}], '
        f"{declarations}}}\n"
    ))
    _write(root / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke")]\n')


def _pkg(root: Path, name: str, *, metadata: str = "", files: str = '["src.sv"]') -> None:
    _write(root / name / "filelist.py", f"{metadata}FILES = {files}\n")
    _write(root / name / "src.sv")


def _run(root: Path, capsys: pytest.CaptureFixture[str], *args: str, code: int = 0) -> dict:
    actual = main(["-c", str(root), "--json", *args])
    envelope = json.loads(capsys.readouterr().out)
    assert actual == code, envelope
    return envelope["data" if "data" in envelope else "error"]


def test_pkg_diagnostic_order_filters_and_columns(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _project(tmp_path, """"pkgs": {
        "late": {"path": "late", "kind": "sim"},
        "zeta": {"dir": "zeta", "kind": "vip"},
        "alpha": {"path": "alpha", "kind": "rtl"},
        "base": {"path": "base", "kind": "vendor"},
    }, "use": [use("late", priority=-1), use("zeta"), use("alpha"), use("base")]""")
    _pkg(tmp_path, "late", metadata='DEPENDS = ["base"]\n')
    _pkg(tmp_path, "zeta", metadata="PRIORITY = 10\n")
    _pkg(tmp_path, "alpha", metadata='PRIORITY = 10\nINCDIRS = ["inc"]\nDEFINES = ["FLAG"]\n',
         files='{"top": ["top.sv"], "rtl": ["-v cells.v", "src.sv"]}')
    _pkg(tmp_path, "base")
    for path in ("alpha/inc/defs.svh", "alpha/top.sv", "alpha/cells.v"):
        _write(tmp_path / path)

    data = _run(tmp_path, capsys, "files")
    assert data["sources"][1] == {
        "pkg": "alpha", "kind": "rtl", "source": "alpha", "source_kind": "dir", "ref": None,
        "commit": None, "priority": 10, "priority_source": "pkg", "use_index": 2,
        "files": 2, "incdirs": 1, "defines": 1, "libs": 1, "options": 0, "status": "ready",
    }
    assert [(row["pkg"], row["priority"], row["priority_source"], row["use_index"])
            for row in data["sources"]] == [
        ("zeta", 10, "pkg", 1), ("alpha", 10, "pkg", 2),
        ("base", 100, "default", 3), ("late", -1, "use", 0),
    ]
    assert [(row["pkg"], row["group"], row["pkg_path"]) for row in data["entries"]] == [
        ("zeta", "rtl", "src.sv"), ("alpha", "rtl", "src.sv"), ("alpha", "top", "top.sv"),
        ("base", "rtl", "src.sv"), ("late", "rtl", "src.sv"),
    ]
    assert data["entries"][1]["path"] == "../../../../../alpha/src.sv"
    assert data["entries"][1]["priority"] == 10
    assert data["entries"][1]["note"] == "-"
    assert data["excluded"] == []
    assert data["directives"]["incdirs"][0]["pkg"] == "alpha"
    assert data["directives"]["defines"][0]["value"] == "FLAG"
    assert data["directives"]["libs"][0]["value"] == "-v cells.v"
    assert [row["pkg"] for row in _run(tmp_path, capsys, "files", "--kind", "rtl,sim")["sources"]] == [
        "alpha", "late"
    ]
    assert [row["pkg"] for row in _run(tmp_path, capsys, "files", "--pkg", "alpha")["sources"]] == ["alpha"]
    assert _run(tmp_path, capsys, "files", "--pkg", "missing", code=2)["code"] == "CFG_INVALID"
    assert _run(tmp_path, capsys, "validate")["valid"]
    assert main(["-c", str(tmp_path), "files", "--pkg", "alpha", "--verbose", "--libs"]) == 0
    text = capsys.readouterr().out
    assert all(column in text for column in ("PKG", "KIND", "SOURCE", "PRIORITY", "USE#", "FILES",
                                             "INCDIR", "DEFINE", "LIB", "STATUS", "GROUP", "PATH", "NOTE"))
    assert "10 (pkg)" in text and "alpha/inc" in text and "FLAG" in text and "cells.v" in text


def test_overrides_replace_use_and_implicit_root_is_opt_in(
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    _project(tmp_path, """"pkgs": {"first": {"dir": "first"}, "second": {"path": "second"}},
        "use": [use("first")], "default_simulator": "fake",
        "simulators": [
            {"name": "fake", "builtin": "fake"},
            {"name": "other", "builtin": "fake", "use": [use("second", opts=["reserved"])]},
        ]""")
    _pkg(tmp_path, "first")
    _pkg(tmp_path, "second", metadata='from solouvm import current_simulator\nassert current_simulator() == "other"\n')
    _write(tmp_path / "filelist.py", 'raise RuntimeError("explicit pkgs replaces implicit project")\n')
    assert [row["pkg"] for row in _run(tmp_path, capsys, "files")["sources"]] == ["first"]
    assert [row["pkg"] for row in _run(tmp_path, capsys, "files", "--sim", "other")["sources"]] == ["second"]
    _project(tmp_path, '"use": [use("project")]')
    _write(tmp_path / "filelist.py", 'FILES = ["src.sv"]\n')
    _write(tmp_path / "src.sv")
    assert _run(tmp_path, capsys, "files")["entries"][0]["pkg"] == "project"


def test_nested_ownership_exclusions_and_glob_order(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _project(tmp_path, '"pkgs": {"parent": {"path": "."}, "child": {"path": "child"}}, "use": [use("parent")]')
    _pkg(tmp_path, "child")
    for file in ("z.sv", "a/nested.sv", "a.sv", ".solouvm/generated/old.sv"):
        _write(tmp_path / file)
    _write(tmp_path / "filelist.py", 'FILES = ["**/*.sv", "z.sv", ".solouvm/generated/old.sv"]\n')
    data = _run(tmp_path, capsys, "files", "--show-excluded")
    assert [row["pkg_path"] for row in data["entries"]] == ["a.sv", "a/nested.sv", "z.sv"]
    assert {(row["pkg_path"], row["note"]) for row in data["excluded"]} == {
        ("child/src.sv", "excluded:child-pkg"),
        (".solouvm/generated/old.sv", "excluded:ignored-dir"),
        ("z.sv", "dup-of:z.sv"),
    }
    assert not _run(tmp_path, capsys, "files")["excluded"]
    _write(tmp_path / "filelist.py", 'FILES = ["child/src.sv"]\n')
    error = _run(tmp_path, capsys, "files", code=2)
    assert error["code"] == "CFG_INVALID"
    assert "belongs to child pkg 'child'" in error["message"]


@pytest.mark.parametrize("style", ["abs", "root", "dotslash"])
def test_recursive_dotf_and_export_styles(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], style: str,
) -> None:
    root = tmp_path / "project"
    ext = tmp_path / "shared"
    _project(root, f""""pkgs": {{
        "external": {{"path": {str(ext)!r}, "b_path": "/farm/ip", "kind": "vip"}},
        "nested": {{"dotf": "lists/start.f", "depends": ["external"], "priority": 5}},
    }}, "use": [use("nested"), use("external")]""")
    _pkg(tmp_path, "shared")
    for path, text in {
        "lists/start.f": "-F sub/local.f\n-v cells.v\n",
        "lists/sub/local.f": "sub.sv\n-f path.f\n",
        "lists/sub/path.f": "base.sv\n+incdir+inc\n+define+SIM=1\n",
    }.items():
        _write(root / path, text)
    for path in ("lists/sub/sub.sv", "lists/base.sv", "lists/cells.v", "lists/inc/defs.svh"):
        _write(root / path)
    dest = tmp_path / "export.f"
    data = _run(root, capsys, "files", "--export-f", str(dest), "--style", style)
    assert [row["pkg_path"] for row in data["entries"]] == ["src.sv", "sub/sub.sv", "base.sv"]
    assert data["entries"][0]["path"] == "/farm/ip/src.sv"
    assert data["entries"][0]["note"] == "outside-root"
    assert data["sources"][1]["source_kind"] == "dotf"
    assert data["sources"][1]["priority_source"] == "pkg"
    prefix = {"abs": f"{root.resolve()}/", "root": "", "dotslash": "./"}[style]
    assert dest.read_text(encoding="utf-8") == (
        f"+incdir+{prefix}lists/inc\n+define+SIM=1\n-v {prefix}lists/cells.v\n"
        f"{ext.resolve()}/src.sv\n{prefix}lists/sub/sub.sv\n{prefix}lists/base.sv\n"
    )
    assert _run(root, capsys, "files", "--export-f", str(root / "lists/sub/path.f"), code=2)["code"] == "CFG_INVALID"
    assert not (root / ".solouvm").exists()


@pytest.mark.parametrize(
    ("selections", "message"),
    [
        ('[use("one"), use("one")]', "duplicate use"),
        ('[use("missing")]', "unknown pkg"),
        ('[use("one", lib=True)]', "libraries are not enabled"),
        ('[use("one", lib="shared")]', "libraries are not enabled"),
    ],
)
def test_config_rejects_invalid_use(tmp_path: Path, selections: str, message: str) -> None:
    _project(tmp_path, f'"pkgs": {{"one": {{"path": "src"}}}}, "use": {selections}')
    with pytest.raises(ConfigError, match=message) as exc:
        load_config(tmp_path)
    assert exc.value.code == "CFG_INVALID"
    assert exc.value.file.endswith("solouvm.conf.py")


@pytest.mark.parametrize(
    ("right", "message"),
    [("", "not in the effective use list"), ('DEPENDS = ["one"]\n', "cycle: one -> two -> one")],
)
def test_dependency_errors_shared_by_files_and_validate(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], right: str, message: str,
) -> None:
    deps = '"two"' if right else '"unknown"'
    _project(tmp_path, '"pkgs": {"one": {"path": "one"}, "two": {"path": "two"}}, "use": [use("one"), use("two")]')
    _pkg(tmp_path, "one", metadata=f"DEPENDS = [{deps}]\n")
    _pkg(tmp_path, "two", metadata=right)
    with pytest.raises(ConfigError) as load_error:
        load_config(tmp_path)
    assert load_error.value.code == "CFG_INVALID"
    assert message in load_error.value.message
    files = _run(tmp_path, capsys, "files", code=2)
    issues = _run(tmp_path, capsys, "validate", code=2)["issues"]
    assert files["message"] in issues[0]["message"]
    assert message in files["message"]
    assert files["file"].endswith("one/filelist.py")


@pytest.mark.parametrize("raw", ["/tmp/external.sv", "$IP_ROOT/x.sv", "${IP_ROOT}/x.sv", "~/x.sv",
                                 "../outside.sv", "link.sv", "-f /tmp/external.f", "-v $VIP/cells.v",
                                 "-y vendor"])
def test_strict_pkg_paths(tmp_path: Path, capsys: pytest.CaptureFixture[str], raw: str) -> None:
    _project(tmp_path, '"pkgs": {"one": {"path": "one"}}, "use": [use("one")]')
    _pkg(tmp_path, "one", files=repr([raw]))
    _write(tmp_path / "outside.sv")
    (tmp_path / "one/link.sv").symlink_to("../outside.sv")
    error = _run(tmp_path, capsys, "files", "--show-excluded", code=2)
    assert error["code"] == "CFG_INVALID"
    assert "pkg 'one' FILES" in error["message"]
    assert error["file"].endswith("one/filelist.py")
    if raw.startswith("-y"):
        assert "pkg" in error["hint"]
        assert error["excluded"][0]["reason"] == "unsupported"


def test_physical_duplicates_and_case_conflicts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _project(tmp_path, '"pkgs": {"one": {"path": "one"}, "two": {"path": "two"}}, "use": [use("one"), use("two")]')
    _pkg(tmp_path, "one")
    _write(tmp_path / "two/filelist.py", 'FILES = ["alias.sv"]\n')
    os.link(tmp_path / "one/src.sv", tmp_path / "two/alias.sv")
    error = _run(tmp_path, capsys, "files", "--show-excluded", code=2)
    assert "'one'" in error["message"] and "'two'" in error["message"]
    assert error["excluded"][0]["reason"] == "duplicate"
    _write(tmp_path / "one/filelist.py", 'FILES = ["src.sv", "SRC.sv"]\n')
    _write(tmp_path / "one/SRC.sv")
    error = _run(tmp_path, capsys, "files", code=2)
    assert "case-insensitive path collision" in error["message"]


@pytest.mark.parametrize(("b_path", "error"), [(None, "required"), ("/$IP", "literal"), ("/farm/ip", "unreadable")])
def test_external_path_checks_at_load(
    tmp_path: Path, b_path: str | None, error: str,
) -> None:
    root = tmp_path / "project"
    pkg = {"path": str(tmp_path / "missing")}
    if b_path is not None:
        pkg["b_path"] = b_path
    _project(root, f'"pkgs": {{"external": {pkg!r}}}, "use": [use("external")]')
    with pytest.raises(ConfigError, match=error) as exc:
        load_config(root)
    assert exc.value.code == "CFG_INVALID"
    if error == "unreadable":
        assert "solouvm.local.py" in exc.value.hint


@pytest.mark.parametrize(
    ("packages", "message"),
    [
        ('{"first": {"dotf": "ip/first.f"}, "second": {"dotf": "ip/second.f"}}', "share root"),
        ('{"first": {"dir": "ip", "priority": 1}}', "unsupported field(s) for dir: priority"),
        ('{"first": {"dir": "ip", "path": "ip"}}', "declare exactly one"),
    ],
)
def test_invalid_package_declarations(tmp_path: Path, packages: str, message: str) -> None:
    _project(tmp_path, f'"pkgs": {packages}, "use": [use("first")]')
    with pytest.raises(ConfigError) as exc:
        load_config(tmp_path)
    assert exc.value.code == "CFG_INVALID"
    assert message in exc.value.message


def test_option_and_define_conflicts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    _project(tmp_path, '"pkgs": {"one": {"path": "one"}, "two": {"path": "two"}}, "use": [use("one"), use("two")]')
    _pkg(tmp_path, "one", metadata='DEFINES = ["FLAG=1"]\nOPTIONS = ["-timescale 1ns/1ps", "-ntb_opts uvm-1.2"]\n')
    _pkg(tmp_path, "two", metadata='DEFINES = ["FLAG=2"]\nOPTIONS = ["-timescale", "10ns/1ns"]\n')
    assert "macro 'FLAG' conflicts" in _run(tmp_path, capsys, "files", code=2)["message"]
    _write(tmp_path / "solouvm.local.py", 'LOCAL = {"defines": ["FLAG=3"]}\n')
    assert "-timescale conflicts" in _run(tmp_path, capsys, "files", code=2)["message"]
    _pkg(tmp_path, "two", metadata='OPTIONS = ["-ntb_opts", "uvm-1.1d"]\n')
    assert "-ntb_opts conflicts" in _run(tmp_path, capsys, "files", code=2)["message"]
    _pkg(tmp_path, "two", metadata='OPTIONS = ["-timescale=1ns/1ps", "-other"]\n')
    directives = _run(tmp_path, capsys, "files")["directives"]
    assert [item["value"] for item in directives["defines"]] == ["FLAG=3"]
    assert [item["value"] for item in directives["options"]] == ["-timescale 1ns/1ps", "-ntb_opts uvm-1.2", "-other"]


def test_git_checkout_view_and_missing_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    _project(tmp_path, '"pkgs": {"vip": {"git": "example/vip", "ref": "stable"}}, "use": [use("vip")]')
    assert _run(tmp_path, capsys, "files", code=2)["code"] == "FILES_MISSING"
    assert not (tmp_path / ".solouvm").exists()
    _pkg(tmp_path, ".solouvm/packages/vip")

    def git_metadata(path: Path, *args: str) -> str:
        assert path == tmp_path.resolve() / ".solouvm/packages/vip"
        assert args == ("rev-parse", "HEAD")
        return "a" * 40

    monkeypatch.setattr("solouvm.pkg_view._git_metadata", git_metadata)
    source = _run(tmp_path, capsys, "files")["sources"][0]
    assert (source["source_kind"], source["source"], source["ref"], source["commit"]) == (
        "git", "example/vip", "stable", "a" * 40,
    )
