"""Unified package declarations, resolution, and diagnostic CLI coverage."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from solouvm import __version__, ui
from solouvm.buildkey import compute_build_keys
from solouvm.check.slang import generate_check_dotf
from solouvm.cli import main
from solouvm.config import load_config
from solouvm.errors import ConfigError, RunActiveError
from solouvm.gen.pkg import check_external_packages, package_files, package_options
from solouvm.gen.scripts import BUILD_LOCK_SH
from solouvm.model import Plan
from solouvm.paths import build_path, lib_build_path, root_build_key
from solouvm.pipeline import (
    _BUILD_SESSION_LOCK_SH,
    _b_root,
    _build_ready,
    build,
    clean_project,
    gen,
    status_run,
)
from solouvm.plan import read_plan
from solouvm.providers import get_provider
from solouvm.providers.sync_git import GitSync
from solouvm.providers.transport_local import LocalTransport


def _write(path: Path, text: str = "// fixture\n") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(root: Path, declarations: str) -> None:
    _write(
        root / "solouvm.conf.py",
        (
            'CFG = {"top": "tb_top", "simulators": [{"name": "fake", "builtin": "fake"}], '
            f"{declarations}}}\n"
        ),
    )
    _write(root / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke")]\n')


def _pkg(root: Path, name: str, *, metadata: str = "", files: str = '["src.sv"]') -> None:
    _write(root / name / "filelist.py", f"{metadata}FILES = {files}\n")
    _write(root / name / "src.sv")


def _run(root: Path, capsys: pytest.CaptureFixture[str], *args: str, code: int = 0) -> dict:
    actual = main(["-c", str(root), "--json", *args])
    text = capsys.readouterr().out.lstrip()
    decoder = json.JSONDecoder()
    envelope, end = decoder.raw_decode(text)
    while remaining := text[end:].lstrip():
        text = remaining
        envelope, end = decoder.raw_decode(text)
    assert actual == code, envelope
    return envelope["data" if "data" in envelope else "error"]


def test_pkg_diagnostic_order_filters_and_columns(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _project(
        tmp_path,
        """"pkgs": {
        "late": {"path": "late", "kind": "sim"},
        "zeta": {"dir": "zeta", "kind": "vip"},
        "alpha": {"path": "alpha", "kind": "rtl"},
        "base": {"path": "base", "kind": "vendor"},
    }, "use": [use("late", priority=-1), use("zeta"), use("alpha"), use("base")]""",
    )
    _pkg(tmp_path, "late", metadata='DEPENDS = ["base"]\n')
    _pkg(tmp_path, "zeta", metadata="PRIORITY = 10\n")
    _pkg(
        tmp_path,
        "alpha",
        metadata='PRIORITY = 10\nINCDIRS = ["inc"]\nDEFINES = ["FLAG"]\n',
        files='{"top": ["top.sv"], "rtl": ["-v cells.v", "src.sv"]}',
    )
    _pkg(tmp_path, "base")
    for path in ("alpha/inc/defs.svh", "alpha/top.sv", "alpha/cells.v"):
        _write(tmp_path / path)

    data = _run(tmp_path, capsys, "files")
    assert data["sources"][1] == {
        "pkg": "alpha",
        "kind": "rtl",
        "source": "alpha",
        "source_kind": "dir",
        "ref": None,
        "commit": None,
        "priority": 10,
        "priority_source": "pkg",
        "use_index": 2,
        "files": 2,
        "incdirs": 1,
        "defines": 1,
        "libs": 1,
        "options": 0,
        "status": "ready",
    }
    assert [
        (row["pkg"], row["priority"], row["priority_source"], row["use_index"])
        for row in data["sources"]
    ] == [
        ("zeta", 10, "pkg", 1),
        ("alpha", 10, "pkg", 2),
        ("base", 100, "default", 3),
        ("late", -1, "use", 0),
    ]
    assert [(row["pkg"], row["group"], row["pkg_path"]) for row in data["entries"]] == [
        ("zeta", "rtl", "src.sv"),
        ("alpha", "rtl", "src.sv"),
        ("alpha", "top", "top.sv"),
        ("base", "rtl", "src.sv"),
        ("late", "rtl", "src.sv"),
    ]
    assert data["entries"][1]["path"] == "../../../../../alpha/src.sv"
    assert data["entries"][1]["priority"] == 10
    assert data["entries"][1]["note"] == "-"
    assert data["excluded"] == []
    assert data["directives"]["incdirs"][0]["pkg"] == "alpha"
    assert data["directives"]["defines"][0]["value"] == "FLAG"
    assert data["directives"]["libs"][0]["value"] == "-v cells.v"
    assert [
        row["pkg"] for row in _run(tmp_path, capsys, "files", "--kind", "rtl,sim")["sources"]
    ] == ["alpha", "late"]
    assert [row["pkg"] for row in _run(tmp_path, capsys, "files", "--pkg", "alpha")["sources"]] == [
        "alpha"
    ]
    assert _run(tmp_path, capsys, "files", "--pkg", "missing", code=2)["code"] == "CFG_INVALID"
    assert _run(tmp_path, capsys, "validate")["valid"]
    assert main(["-c", str(tmp_path), "files", "--pkg", "alpha", "--verbose", "--libs"]) == 0
    text = capsys.readouterr().out
    lines = [line.split() for line in text.splitlines()]
    assert ["PKG", "SOURCE", "PRIORITY", "FILES", "INCDIR", "STATUS"] in lines
    assert ["alpha", "dir:alpha", "10", "(pkg)", "2", "1", "ready"] in lines
    assert ["PKG", "GROUP", "PATH"] in lines
    assert ["alpha", "rtl", "alpha/src.sv"] in lines
    assert ["alpha", "top", "alpha/top.sv"] in lines
    assert ["PKG", "INCDIRS", "GROUP"] in lines
    assert ["PKG", "DEFINES", "GROUP"] in lines
    assert ["PKG", "LIBS", "GROUP"] in lines
    assert "alpha/inc" in text and "FLAG" in text and "alpha/cells.v" in text
    assert "../../../../" not in text


def test_overrides_replace_use_and_implicit_root_is_opt_in(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _project(
        tmp_path,
        """"pkgs": {"first": {"dir": "first"}, "second": {"path": "second"}},
        "use": [use("first")], "default_simulator": "fake",
        "simulators": [
            {"name": "fake", "builtin": "fake"},
            {"name": "other", "builtin": "fake", "use": [use("second", opts=["reserved"])]},
        ]""",
    )
    _pkg(tmp_path, "first")
    _pkg(
        tmp_path,
        "second",
        metadata='from solouvm import current_simulator\nassert current_simulator() == "other"\n',
    )
    _write(
        tmp_path / "filelist.py", 'raise RuntimeError("explicit pkgs replaces implicit project")\n'
    )
    assert [row["pkg"] for row in _run(tmp_path, capsys, "files")["sources"]] == ["first"]
    assert [row["pkg"] for row in _run(tmp_path, capsys, "files", "--sim", "other")["sources"]] == [
        "second"
    ]
    _project(tmp_path, '"use": [use("project")]')
    _write(tmp_path / "filelist.py", 'FILES = ["src.sv"]\n')
    _write(tmp_path / "src.sv")
    assert _run(tmp_path, capsys, "files")["entries"][0]["pkg"] == "project"


def test_nested_ownership_exclusions_and_glob_order(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _project(
        tmp_path,
        '"pkgs": {"parent": {"path": "."}, "child": {"path": "child"}}, "use": [use("parent")]',
    )
    _pkg(tmp_path, "child")
    for file in ("z.sv", "a/nested.sv", "a.sv", ".solouvm/generated/old.sv"):
        _write(tmp_path / file)
    _write(tmp_path / "filelist.py", 'FILES = ["**/*.sv", "z.sv"]\n')
    data = _run(tmp_path, capsys, "files", "--show-excluded")
    assert [row["pkg_path"] for row in data["entries"]] == ["a.sv", "a/nested.sv", "z.sv"]
    assert {(row["pkg_path"], row["note"]) for row in data["excluded"]} == {
        ("child/src.sv", "excluded:child-pkg"),
        (".solouvm/generated/old.sv", "excluded:ignored-dir"),
        ("z.sv", "dup-of:z.sv"),
    }
    assert not _run(tmp_path, capsys, "files")["excluded"]
    _write(tmp_path / "filelist.py", 'FILES = [".solouvm/generated/old.sv"]\n')
    error = _run(tmp_path, capsys, "files", code=2)
    assert error["code"] == "CFG_INVALID"
    assert "inside reserved .solouvm" in error["message"]
    _write(tmp_path / "filelist.py", 'FILES = ["child/src.sv"]\n')
    error = _run(tmp_path, capsys, "files", code=2)
    assert error["code"] == "CFG_INVALID"
    assert "belongs to child pkg 'child'" in error["message"]


@pytest.mark.parametrize("style", ["abs", "root", "dotslash"])
def test_recursive_dotf_and_export_styles(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    style: str,
) -> None:
    root = tmp_path / "project"
    ext = tmp_path / "shared"
    _project(
        root,
        f""""pkgs": {{
        "external": {{"path": {str(ext)!r}, "b_path": "/farm/ip", "kind": "vip"}},
        "nested": {{"dotf": "lists/start.f", "depends": ["external"], "priority": 5}},
    }}, "use": [use("nested"), use("external")]""",
    )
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
    assert data["sources"][1]["source"] == "lists/start.f"
    assert data["sources"][1]["priority_source"] == "pkg"
    assert main(["-c", str(root), "files", "--pkg", "nested"]) == 0
    assert "dotf:lists/start.f" in capsys.readouterr().out
    prefix = {"abs": f"{root.resolve()}/", "root": "", "dotslash": "./"}[style]
    assert dest.read_text(encoding="utf-8") == (
        f"+incdir+{prefix}lists/inc\n+define+SIM=1\n-v {prefix}lists/cells.v\n"
        f"{ext.resolve()}/src.sv\n{prefix}lists/sub/sub.sv\n{prefix}lists/base.sv\n"
    )
    assert (
        _run(root, capsys, "files", "--export-f", str(root / "lists/sub/path.f"), code=2)["code"]
        == "CFG_INVALID"
    )
    assert not (root / ".solouvm").exists()


def test_local_pkg_merge_normalizes_source_aliases(tmp_path: Path) -> None:
    root = tmp_path / "project"
    original = tmp_path / "original"
    override = tmp_path / "override"
    _pkg(tmp_path, original.name)
    _pkg(tmp_path, override.name)
    base = {"git_pkg": "example/vip", "external": {"dir": str(original), "b_path": "/farm/ip"}}
    local = {
        "git_pkg": {"ref": "local-ref"},
        "external": {"path": str(override)},
        "new": "example/new",
    }
    _project(root, f'"pkgs": {base!r}, "use": [use("git_pkg"), use("external"), use("new")]')
    _write(root / "solouvm.local.py", f'LOCAL = {{"pkgs": {local!r}}}\n')
    config = load_config(root, materialize=False).for_simulator("fake")
    assert config.pkgs is not None
    assert (config.pkgs["git_pkg"].git, config.pkgs["git_pkg"].ref) == ("example/vip", "local-ref")
    assert config.pkgs["external"].root == override.resolve()
    assert config.pkgs["external"].b_path == Path("/farm/ip")
    assert config.pkgs["new"].git == "example/new"


@pytest.mark.parametrize(
    ("selections", "message"),
    [
        ('[use("one"), use("one")]', "duplicate use"),
        ('[use("missing")]', "unknown pkg"),
        ('[use("one", lib=1)]', "expected a boolean, None, or a library name"),
        ('[use("one", lib=[])]', "expected a boolean, None, or a library name"),
        ('[use("one", lib="")]', "invalid or reserved library name"),
        ('[use("one", lib="uvm-1.2")]', "invalid or reserved library name"),
        ('[use("one", lib="iEeE")]', "invalid or reserved library name"),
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
@pytest.mark.parametrize("library", [False, True])
def test_dependency_errors_shared_by_files_and_validate(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    right: str,
    message: str,
    library: bool,
) -> None:
    deps = '"two"' if right else '"unknown"'
    _project(
        tmp_path,
        '"pkgs": {"one": {"path": "one"}, "two": {"path": "two"}}, '
        f'"use": [use("one", lib={library}), use("two")]',
    )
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


@pytest.mark.parametrize(
    "raw",
    [
        "/tmp/external.sv",
        "$IP_ROOT/x.sv",
        "${IP_ROOT}/x.sv",
        "~/x.sv",
        "../outside.sv",
        "link.sv",
        "-f /tmp/external.f",
        "-v $VIP/cells.v",
        "-y vendor",
    ],
)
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


def test_physical_duplicates_and_case_conflicts(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _project(
        tmp_path,
        '"pkgs": {"one": {"path": "one"}, "two": {"path": "two"}}, "use": [use("one"), use("two")]',
    )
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


@pytest.mark.parametrize(
    ("b_path", "error"), [(None, "required"), ("/$IP", "literal"), ("/farm/ip", "unreadable")]
)
def test_external_path_checks_at_load(
    tmp_path: Path,
    b_path: str | None,
    error: str,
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
    _project(
        tmp_path,
        '"pkgs": {"one": {"path": "one"}, "two": {"path": "two"}}, "use": [use("one"), use("two")]',
    )
    _pkg(
        tmp_path,
        "one",
        metadata='DEFINES = ["FLAG=1"]\nOPTIONS = ["-timescale 1ns/1ps", "-ntb_opts uvm-1.2"]\n',
    )
    _pkg(tmp_path, "two", metadata='DEFINES = ["FLAG=2"]\nOPTIONS = ["-timescale", "10ns/1ns"]\n')
    assert "macro 'FLAG' conflicts" in _run(tmp_path, capsys, "files", code=2)["message"]
    _write(tmp_path / "solouvm.local.py", 'LOCAL = {"defines": ["FLAG=3"]}\n')
    assert "-timescale conflicts" in _run(tmp_path, capsys, "files", code=2)["message"]
    _pkg(tmp_path, "two", metadata='OPTIONS = ["-ntb_opts", "uvm-1.1d"]\n')
    assert "-ntb_opts conflicts" in _run(tmp_path, capsys, "files", code=2)["message"]
    _pkg(tmp_path, "two", metadata='OPTIONS = ["-timescale=1ns/1ps", "-other"]\n')
    directives = _run(tmp_path, capsys, "files")["directives"]
    assert [item["value"] for item in directives["defines"]] == ["FLAG=3"]
    assert [item["value"] for item in directives["options"]] == [
        "-timescale 1ns/1ps",
        "-ntb_opts uvm-1.2",
        "-other",
    ]


def test_git_checkout_view_and_missing_checkout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _project(
        tmp_path, '"pkgs": {"vip": {"git": "example/vip", "ref": "stable"}}, "use": [use("vip")]'
    )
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
        "git",
        "example/vip",
        "stable",
        "a" * 40,
    )


def _compile_key(root: Path) -> str:
    config = load_config(root)
    return compute_build_keys(
        config=config,
        files=package_files(config),
        backend=config.profile.backend,
        modes=["default"],
        run_id="test",
        save_cache=False,
        sim_version="FAKE-SIM 1.0",
        tool_abi="test-abi",
    ).keys["default"]


def _generate(root: Path, run_id: str):
    config = load_config(root)
    provider = get_provider(config)
    plan = Plan(run_id, datetime.now(timezone.utc), None, provider.name, {}, {"default": ""}, [])
    result = gen(config=config, plan=plan, provider=provider)
    return config, provider, plan.builds["default"], result["manifest"]


def _pkg_root_project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    mirror = tmp_path / "external mirror"
    _project(
        root,
        f""""pkgs": {{
        "local": {{"path": "local pkg"}},
        "external": {{"path": {str(mirror)!r}, "b_path": "/farm/shared pkg",
                      "files": ["ext.sv"], "options": ["-ntb_incdir", "{{pkg_root}}/include"]}},
    }}, "use": [use("local"), use("external")]""",
    )
    _write(root / "local pkg/src.sv")
    _write(root / "local pkg/dpi/x.cc", "int dpi() { return 1; }\n")
    _write(
        root / "local pkg/filelist.py",
        """
OPTIONS = ["-CFLAGS", "-I{pkg_root}/src", "{pkg_root}/dpi/x.cc", "+OTHER={other}",
           "+SHELL=${pkg_root}", "+BRACES={{pkg_root}}"]
def files():
    return ["src.sv"]
""",
    )
    _write(mirror / "ext.sv")
    return root


def test_pkg_root_options_in_build_recipe_and_key(tmp_path: Path) -> None:
    root = _pkg_root_project(tmp_path)
    config, _, key, _ = _generate(root, "first")
    files = package_files(config)
    raw = package_options(files)
    assert raw == [
        "-CFLAGS",
        "-I{pkg_root}/src",
        "{pkg_root}/dpi/x.cc",
        "+OTHER={other}",
        "+SHELL=${pkg_root}",
        "+BRACES={{pkg_root}}",
        "-ntb_incdir",
        "{pkg_root}/include",
    ]

    build_dir = root / build_path("default", "fake", key)
    run_mk = (root / ".solouvm/runs/first/run.mk").read_text()
    command = next(
        line.strip()
        for line in run_mk.splitlines()
        if line.lstrip().startswith("-- ") and "-CFLAGS" in line
    )
    assert shlex.split(command.replace("$$", "$"))[-len(raw) :] == [
        "-CFLAGS",
        "-I../../../../../local pkg/src",
        "../../../../../local pkg/dpi/x.cc",
        "+OTHER={other}",
        "+SHELL=${pkg_root}",
        "+BRACES={{pkg_root}}",
        "-ntb_incdir",
        f"{os.path.relpath('/farm/shared pkg', build_dir.resolve())}/include",
    ]
    assert _generate(root, "second")[2] == key
    semantic_key = _compile_key(root)
    moved = tmp_path / "relocated" / "project"
    shutil.copytree(root, moved, ignore=shutil.ignore_patterns(".solouvm"))
    assert _compile_key(moved) == semantic_key


def test_pkg_compile_key_uses_effective_order_and_content(tmp_path: Path) -> None:
    root = tmp_path / "checkout"
    external = tmp_path / "mirror"
    _pkg(tmp_path, "mirror", metadata='DEFINES = ["EXT=1"]\n')
    _pkg(
        root,
        "first",
        metadata='INCDIRS = ["inc"]\nDEFINES = ["FLAG=1"]\n',
        files='["-v cells.v", "src.sv"]',
    )
    _write(root / "first/cells.v")
    _write(root / "first/inc/nested/header.txt", "A")
    _write(root / "first/inc/.git/ignored", "A")

    def declare(path: Path, use: str, b_path: str = "/farm/ip") -> None:
        _project(
            path,
            f'"pkgs": {{"first": {{"path": "first"}}, '
            f'"external": {{"path": {str(external)!r}, "b_path": {b_path!r}}}}}, "use": {use}',
        )

    original_use = '[use("first", priority=1), use("external", priority=2)]'
    declare(root, original_use)
    baseline = _compile_key(root)
    assert _compile_key(root) == baseline
    _, _, first_gen, _ = _generate(root, "same-first")
    assert _generate(root, "same-second")[2] == first_gen
    moved = tmp_path / "moved"
    shutil.copytree(root, moved, ignore=shutil.ignore_patterns(".solouvm"))
    assert _compile_key(moved) == baseline
    declare(root, '[use("external", priority=2), use("first", priority=1)]')
    assert _compile_key(root) == baseline
    _write(root / "first/inc/.git/ignored", "B")
    assert _compile_key(root) == baseline
    declare(root, '[use("external", priority=0), use("first", priority=1)]')
    assert _compile_key(root) != baseline
    declare(root, original_use, "/farm/other")
    assert _compile_key(root) != baseline
    declare(root, original_use)
    _write(root / "first/inc/nested/header.txt", "B")
    assert _compile_key(root) != baseline
    _write(root / "first/inc/nested/header.txt", "A")
    _write(root / "first/cells.v", "// changed library source")
    assert _compile_key(root) != baseline
    _write(root / "first/cells.v")
    _pkg(
        root,
        "first",
        metadata='INCDIRS = ["inc"]\nDEFINES = ["FLAG=2"]\n',
        files='["-v cells.v", "src.sv"]',
    )
    assert _compile_key(root) != baseline


def test_pkg_generation_and_check_paths(tmp_path: Path) -> None:
    root = tmp_path / "project"
    mirror = tmp_path / "mirror"
    _pkg(tmp_path, "mirror", metadata='INCDIRS = ["include"]\n', files='["-v cells.v", "src.sv"]')
    _write(mirror / "include/header.svh")
    _write(mirror / "cells.v")
    _project(
        root,
        f""""pkgs": {{
        "grouped": {{"path": "grouped"}},
        "nested": {{"dotf": "lists/start.f", "depends": ["grouped"]}},
        "external": {{"path": {str(mirror)!r}, "b_path": "/farm/ip"}},
        "managed": {{"git": "example/vip"}},
    }}, "use": [use("grouped"), use("nested"), use("external"), use("managed")]""",
    )
    _pkg(
        root,
        "grouped",
        metadata='OPTIONS = ["-timescale 1ns/1ps", "-example"]\n',
        files='{"top": ["top.sv"], "rtl": ["src.sv"], "tb": ["tb.sv"]}',
    )
    _pkg(root, ".solouvm/packages/managed")
    for rel, text in {
        "grouped/top.sv": "",
        "grouped/tb.sv": "",
        "lists/start.f": "-F sub/local.f\n",
        "lists/sub/local.f": "local.sv\n-f nested.f\n",
        "lists/sub/nested.f": "base.sv\n",
        "lists/sub/local.sv": "",
        "lists/base.sv": "",
    }.items():
        _write(root / rel, text)

    config, provider, key, manifest = _generate(root, "generated")
    build = root / build_path("default", "fake", key)
    assert (build / "filelist.f").read_text().splitlines() == [
        "+incdir+/farm/ip/include",
        "../../../../../grouped/src.sv",
        "../../../../../grouped/tb.sv",
        "../../../../../grouped/top.sv",
        "../../../../../lists/sub/local.sv",
        "../../../../../lists/base.sv",
        "-v /farm/ip/cells.v",
        "/farm/ip/src.sv",
        "../../../../packages/managed/src.sv",
    ]
    assert ".solouvm/packages/managed/src.sv" in manifest
    assert not any(path.endswith(("grouped/src.sv", "mirror/src.sv")) for path in manifest)
    run_mk = (root / ".solouvm/runs/generated/run.mk").read_text()
    assert "-timescale 1ns/1ps -example" in run_mk
    files = package_files(config)
    with pytest.raises(ConfigError, match="B path is unreadable"):
        check_external_packages(files, provider)
    for local, external in ((True, str(mirror)), (False, "/farm/ip")):
        dotf, count = generate_check_dotf(
            config=config,
            files=files,
            provider=provider,
            expand_local=local,
        )
        text = dotf.read_text()
        assert count == 8
        assert f"-v {external}/cells.v" in text
        assert f"{external}/src.sv" in text
        assert text.index("grouped/top.sv") < text.index("lists/sub/local.sv")


def test_pkg_cache_preserves_artifacts_from_another_b_root(tmp_path: Path) -> None:
    left = tmp_path / "left (B)"
    right = tmp_path / "right (B)"
    _project(left, '"pkgs": {"first": {"path": "first"}}, "use": [use("first")]')
    _pkg(left, "first")
    _, _, left_key, _ = _generate(left, "initial")

    def make(root: Path, run_id: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["make", "-f", f".solouvm/runs/{run_id}/run.mk", "build"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )

    initial = make(left, "initial")
    assert initial.returncode == 0, initial.stderr
    left_build = build_path("default", "fake", left_key)
    assert (left / left_build / ".b-root").read_text().strip() == str(left.resolve())
    cached = make(left, "initial")
    assert cached.returncode == 0 and "run_job" not in cached.stdout
    stamp = left / left_build / ".b-root"
    _write(stamp, "/different/root\n")
    rejected = make(left, "initial")
    assert rejected.returncode != 0 and "build belongs to another B project root" in rejected.stderr
    assert stamp.read_text() == "/different/root\n"
    _write(stamp, f"{left.resolve()}\n")
    shutil.copytree(left, right)
    before = (right / left_build / "build.log").read_bytes()
    stale = make(right, "initial")
    assert stale.returncode != 0 and "B project root differs" in stale.stderr
    config = load_config(right)
    provider = get_provider(config)
    assert not _build_ready(config, provider, left_build)
    semantic_key = left_key.split("-b", 1)[0]
    occupied = build_path("default", "fake", root_build_key(semantic_key, str(right.resolve())))
    shutil.copytree(right / left_build, right / occupied)
    _, _, right_key, _ = _generate(right, "relocated")
    assert right_key == f"{root_build_key(semantic_key, str(right.resolve()))}-1"
    relocated = make(right, "relocated")
    assert relocated.returncode == 0, relocated.stderr
    assert _build_ready(config, provider, build_path("default", "fake", right_key))
    for old in (left_build, occupied):
        assert (right / old / "build.log").read_bytes() == before
        assert (right / old / ".b-root").read_text().strip() == str(left.resolve())


def test_implicit_and_explicit_project_have_equal_semantic_keys(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "project"
    _project(root, "")
    _pkg(root, ".")
    implicit_key = _run(root, capsys, "gen")["builds"]["default"]
    _project(root, '"pkgs": {"project": {"path": "."}}, "use": [use("project")]')
    explicit_key = _run(root, capsys, "gen")["builds"]["default"]
    assert explicit_key == implicit_key


def test_smoke_project_files_validate_and_gen(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    smoke = Path(__file__).resolve().parents[1] / "smoke_test"
    root = tmp_path / "smoke"
    shutil.copytree(smoke, root, ignore=shutil.ignore_patterns(".solouvm", "__pycache__"))
    listed = _run(root, capsys, "files")
    assert listed["total"] > 0
    assert [source["pkg"] for source in listed["sources"]] == ["project"]
    _run(root, capsys, "validate")
    generated = _run(root, capsys, "gen")
    key = generated["builds"]["default"]
    for directory in (".solouvm/gen", build_path("default", "fake", key)):
        assert (root / directory / "filelist.f").is_file()
        readme = f"{directory}/filelist.f.README"
        assert readme in generated["manifest"]
        assert (
            root / readme
        ).read_text() == f"filelist*.f are generated by solouvm {__version__}. Do not edit.\n"


def test_pkg_cli_execution_and_judge(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "project"
    slang = tmp_path / "slang"
    _write(slang, "#!/bin/sh\nprintf '[]\\n'\n")
    slang.chmod(0o755)
    _project(
        root,
        f""""pkgs": {{"rtl": {{"path": "rtl"}}}}, "use": [use("rtl")],
        "check": {{"slang": {str(slang)!r}}}""",
    )
    _write(root / "rtl/filelist.py", 'def files():\n    return ["src.sv"]\n')
    _write(root / "rtl/src.sv", "module tb_top; endmodule\n")
    _write(root / "filelist.py", 'raise RuntimeError("legacy filelist was loaded")\n')

    assert _run(root, capsys, "validate")["valid"]
    assert _run(root, capsys, "files")["entries"][0]["pkg_path"] == "src.sv"
    generated = _run(root, capsys, "gen", "--case", "smoke", "--seeds", "1")
    key = generated["builds"]["default"]
    build_dir = root / build_path("default", "fake", key)
    assert (build_dir / "filelist.f").read_text() == "../../../../../rtl/src.sv\n"
    run_mk = root / ".solouvm/runs" / generated["run_id"] / "run.mk"
    assert key in run_mk.read_text()
    built = _run(root, capsys, "build", "--case", "smoke", "--seeds", "1")
    assert built["builds"] == {"default": key}
    assert (build_dir / ".ok").is_file()
    run = _run(root, capsys, "run", "--case", "smoke", "--seeds", "1")
    assert run["summary"]["passed"] == 1
    judged = _run(root, capsys, "judge", "--run", run["run_id"])
    assert judged["summary"]["passed"] == 1
    regression = _run(root, capsys, "regress", "--seeds", "1")
    assert regression["summary"]["passed"] == 1
    checked = _run(root, capsys, "check", "--where", "local")
    assert checked["ok"] and checked["files_checked"] == 1


def test_pkg_doctor_reports_b_path_and_strict_a_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    root = tmp_path / "project"
    readable = tmp_path / "B pkg's directory"
    unreadable = tmp_path / "B missing"
    readable.mkdir()
    _pkg(tmp_path, "mirror_a")
    _pkg(tmp_path, "mirror_b")
    _pkg(tmp_path, "unused")
    pkgs = {
        "ready": {"path": str(tmp_path / "mirror_a"), "b_path": str(readable)},
        "missing": {"path": str(tmp_path / "mirror_b"), "b_path": str(unreadable)},
        "unused": {"path": str(tmp_path / "unused"), "b_path": str(tmp_path / "never probed")},
    }
    _project(root, f'"pkgs": {pkgs!r}, "use": [use("ready"), use("missing")]')

    failed = _run(root, capsys, "doctor", code=2)
    checks = {item["name"]: item for item in failed["checks"] if "external_pkg:" in item["name"]}
    assert set(checks) == {"[sim=fake] external_pkg:ready", "[sim=fake] external_pkg:missing"}
    ready = checks["[sim=fake] external_pkg:ready"]
    assert ready["ok"] and ready["location"] == "B" and str(readable) in ready["detail"]
    missing = checks["[sim=fake] external_pkg:missing"]
    assert not missing["ok"] and missing["required"] and str(unreadable) in missing["detail"]

    unreadable.mkdir()
    assert _run(root, capsys, "doctor")["ok"]
    (tmp_path / "mirror_b/filelist.py").unlink()
    failed = _run(root, capsys, "doctor", code=2)
    config = next(item for item in failed["checks"] if item["name"] == "[sim=fake] config")
    assert not config["ok"] and "unreadable on A" in config["detail"]
    assert "solouvm.local.py" in config["hint"]
    (tmp_path / "mirror_b").rename(tmp_path / "relocated_mirror")
    failed = _run(root, capsys, "doctor", code=2)
    assert failed["failed_layer"] == "control_host"
    config = next(item for item in failed["checks"] if item["name"] == "config")
    assert config["required"] and not config["ok"] and "unreadable on A" in config["detail"]
    assert "solouvm.local.py" in config["hint"]


def _library_project(root: Path, *, dependent: bool = False) -> None:
    _project(
        root,
        '"pkgs": {"alpha": {"path": "alpha"}, "beta": {"path": "beta"}, '
        '"testbench": {"path": "testbench"}}, '
        '"use": [use("alpha", lib=True), use("beta"), use("testbench")]',
    )
    _pkg(root, "alpha", metadata='INCDIRS = ["inc"]\nDEFINES = ["PRIVATE_ALPHA"]\n')
    _write(root / "alpha/inc/alpha.svh", "`define ALPHA_HEADER 1\n")
    _pkg(root, "beta", metadata="LIB = True\n" + ('DEPENDS = ["alpha"]\n' if dependent else ""))
    if dependent:
        _write(root / "beta/src.sv", '`include "alpha.svh"\n')
    _pkg(root, "testbench", files='{"top": ["src.sv"]}')


def _library_dir(root: Path, plan: dict, library: str) -> Path:
    return root / lib_build_path(library, "default", "fake", plan["lib_builds"]["default"][library])


def test_pre_build_hook_reuses_libraries_across_main_build_keys(tmp_path, capsys) -> None:
    _library_project(tmp_path)
    with (tmp_path / "solouvm.conf.py").open("a") as stream:
        stream.write('CFG["builds"] = {"default": {"reuse": True}}\n')
    _write(
        tmp_path / "hooks/pre_build_hook.py",
        "def hook(ctx):\n"
        '    output = ctx.root / "build/dw/vip"\n'
        "    output.parent.mkdir(parents=True, exist_ok=True)\n"
        '    output.write_bytes((ctx.root / "vip-input").read_bytes())\n',
    )
    _write(tmp_path / "vip-input", "version 1")
    initial = _run(tmp_path, capsys, "build")
    alpha = _library_dir(tmp_path, initial, "alpha")
    beta = _library_dir(tmp_path, initial, "beta")
    alpha_facts = (alpha / "job.facts").read_bytes()
    beta_facts = (beta / "job.facts").read_bytes()

    _write(tmp_path / "testbench/src.sv", "// changed main\n")
    main_edit = _run(tmp_path, capsys, "build")
    assert main_edit["builds"] != initial["builds"]
    assert main_edit["lib_builds"] == initial["lib_builds"]
    assert (alpha / "job.facts").read_bytes() == alpha_facts
    assert (beta / "job.facts").read_bytes() == beta_facts
    main_dir = tmp_path / build_path("default", "fake", main_edit["builds"]["default"])
    assert f"run_id={main_edit['run_id']}" in (main_dir / "job.facts").read_text()

    _write(tmp_path / "vip-input", "version 2")
    _write(tmp_path / "alpha/src.sv", "// changed library\n")
    changed = _run(tmp_path, capsys, "build")
    assert _library_dir(tmp_path, changed, "alpha") != alpha
    assert f"run_id={changed['run_id']}" in (beta / "job.facts").read_text()

    _write(tmp_path / "alpha/src.sv")
    restored = _run(tmp_path, capsys, "build")
    assert restored["lib_builds"] == initial["lib_builds"]
    assert f"run_id={restored['run_id']}" in (alpha / "job.facts").read_text()
    assert f"run_id={changed['run_id']}" in (beta / "job.facts").read_text()

    rebuilt = _run(tmp_path, capsys, "build", "--rebuild")
    assert rebuilt["lib_builds"] == restored["lib_builds"]
    for library in (alpha, beta):
        assert f"run_id={rebuilt['run_id']}" in (library / "job.facts").read_text()


@pytest.mark.parametrize("with_libraries", [False, True])
def test_unverified_reuse_warns_and_is_recorded_in_results_and_reports(
    tmp_path, capsys, monkeypatch, with_libraries
) -> None:
    if with_libraries:
        _library_project(tmp_path)
        _write(tmp_path / "alpha/src.sv", "`include HEADER_MACRO\n")
    else:
        _project(tmp_path, "")
        _pkg(tmp_path, ".", files='{"top": ["src.sv"]}')
        _write(tmp_path / "src.sv", "`include HEADER_MACRO\n")
    conf = tmp_path / "solouvm.conf.py"
    conf.write_text(conf.read_text() + 'CFG["builds"] = {"default": {"reuse": True}}\n')
    warnings = []
    monkeypatch.setattr(ui, "warning", lambda message, **kwargs: warnings.append(message))

    cold = _run(tmp_path, capsys, "run", "--case", "smoke", "--seeds", "1")
    assert "build_reused_unverified" not in cold
    assert not any("build_reused_unverified" in warning for warning in warnings)

    hit = _run(tmp_path, capsys, "run", "--case", "smoke", "--seeds", "1")
    assert hit["summary"]["passed"] == 1
    assert hit["build_reused_unverified"] is True
    assert any("nonliteral include" in warning for warning in warnings)
    folder = tmp_path / ".solouvm/runs" / hit["run_id"]
    assert json.loads((folder / "results.json").read_text())["build_reused_unverified"] is True
    assert "WARNING: build_reused_unverified=true" in (folder / "results.txt").read_text()
    assert 'name="build_reused_unverified" value="true"' in (folder / "junit.xml").read_text()
    assert "nonliteral include" in (folder / "junit.xml").read_text()
    assert main(["-c", str(tmp_path), "report", "--run", hit["run_id"], "--format", "html"]) == 0
    assert "nonliteral include" in capsys.readouterr().out
    judged = _run(tmp_path, capsys, "judge", "--run", hit["run_id"])
    assert judged["build_reused_unverified"] is True

    if with_libraries:
        _write(tmp_path / "testbench/src.sv", "// rebuild main while reusing alpha\n")
    assert main(["-c", str(tmp_path), "--json", "build"]) == 0
    decoder = json.JSONDecoder()
    stream = capsys.readouterr().out.lstrip()
    records = []
    while stream:
        record, end = decoder.raw_decode(stream)
        records.append(record)
        stream = stream[end:].lstrip()
    summary = records[-1]["data"]
    assert summary["build_reused_unverified"] is True
    assert any("nonliteral include" in reason for reason in summary["build_reuse_warnings"])
    assert any(
        record.get("event") == "build_cached"
        and record.get("unverified")
        and any("nonliteral include" in reason for reason in record["build_reuse_warnings"])
        for record in records[:-1]
    )


def test_reuse_library_keys_track_unlisted_contents_and_commit(tmp_path, capsys) -> None:
    _library_project(tmp_path)
    conf = tmp_path / "solouvm.conf.py"
    conf.write_text(conf.read_text() + 'CFG["builds"] = {"default": {"reuse": True}}\n')
    package = tmp_path / "alpha"
    subprocess.run(["git", "init", "-q", str(package)], check=True)
    commit = [
        "git",
        "-C",
        str(package),
        "-c",
        "user.name=Fixture",
        "-c",
        "user.email=test@example.org",
        "commit",
        "--allow-empty",
        "-qm",
    ]
    subprocess.run([*commit, "first"], check=True)
    asset = package / "data/not_in_filelist.dat"
    _write(asset, "first\n")

    first = _run(tmp_path, capsys, "gen")
    same = _run(tmp_path, capsys, "gen")
    assert first["lib_builds"] == same["lib_builds"]
    assert first["builds"] == same["builds"]

    _write(asset, "second\n")
    changed = _run(tmp_path, capsys, "gen")
    assert _library_dir(tmp_path, changed, "alpha") != _library_dir(tmp_path, first, "alpha")
    assert _library_dir(tmp_path, changed, "beta") == _library_dir(tmp_path, first, "beta")
    assert changed["builds"] != first["builds"]

    subprocess.run([*commit, "second"], check=True)
    next_commit = _run(tmp_path, capsys, "gen")
    assert _library_dir(tmp_path, next_commit, "alpha") != _library_dir(tmp_path, changed, "alpha")
    assert next_commit["builds"] != changed["builds"]


@pytest.mark.parametrize("library", [False, True])
def test_reuse_key_tracks_b_only_explicit_package_changes(tmp_path, capsys, library) -> None:
    root = tmp_path / "project"
    mirror = tmp_path / "mirror"
    mount = tmp_path / "mount"
    _project(
        root,
        f'"pkgs": {{"ip": {{"path": {str(mirror)!r}, "b_path": {str(mount)!r}}}}}, '
        f'"use": [use("ip", lib={library!r})], "builds": {{"default": {{"reuse": True}}}}',
    )
    _pkg(tmp_path, "mirror")
    _write(mount / "src.sv")
    first = _run(root, capsys, "gen")
    same = _run(root, capsys, "gen")
    assert first["builds"] == same["builds"]
    _write(mount / "b_only.svh", "`define B_ONLY 1\n")
    changed = _run(root, capsys, "gen")
    if library:
        assert first["lib_builds"] != changed["lib_builds"]
    assert first["builds"] != changed["builds"]


def test_reuse_managed_git_library_b_tree_and_missing_probe(tmp_path, capsys) -> None:
    root = tmp_path / "project"
    remote = tmp_path / "remote"
    _project(
        root,
        '"pkgs": {"ip": {"git": "unused/local-fixture"}}, '
        '"use": [use("ip", lib=True)], "builds": {"default": {"reuse": True}}',
    )
    _pkg(root, ".solouvm/packages/ip")
    seed = _run(root, capsys, "gen")
    config = load_config(root)
    provider = replace(get_provider(config), transport=LocalTransport(remote))
    original = read_plan(root / ".solouvm/runs" / seed["run_id"] / "plan.json")

    def generate(run_id, *, stage=False):
        return gen(
            config=config,
            provider=provider,
            plan=replace(original, run_id=run_id),
            _stage_package_inputs=stage,
        )

    missing = generate("missing")
    assert "unverified B tree for package ip" in missing["unverified"]["default"]["lib-ip"]
    shutil.copytree(root / ".solouvm/packages/ip", remote / ".solouvm/packages/ip")
    baseline = generate("baseline")
    assert "unverified B tree for package ip" not in baseline["unverified"]["default"]["lib-ip"]
    _write(remote / ".solouvm/packages/ip/stale.sv")
    changed = generate("changed")
    assert changed["lib_builds"] != baseline["lib_builds"]
    assert changed["builds"] != baseline["builds"]
    provider = replace(provider, sync=GitSync())
    remote_source = remote / ".solouvm/packages/ip/src.sv"
    _write(remote_source, "// stale synced input\n")
    staged = generate("staged", stage=True)
    assert staged["builds"] == changed["builds"]
    assert staged["lib_builds"] == changed["lib_builds"]
    assert remote_source.read_bytes() == (root / ".solouvm/packages/ip/src.sv").read_bytes()


def test_reuse_library_root_incdirs_ignore_generated_and_repo_files(tmp_path, capsys) -> None:
    _library_project(tmp_path)
    conf = tmp_path / "solouvm.conf.py"
    with conf.open("a") as stream:
        stream.write('CFG["incdirs"] = ["."]\nCFG["builds"] = {"default": {"reuse": True}}\n')
    _pkg(tmp_path, "alpha", metadata='INCDIRS = ["."]\n')
    initial = _run(tmp_path, capsys, "gen")
    for path in (".git/index", "alpha/.git/index", ".solouvm/runs/other/data", "alpha/.solouvm/db"):
        _write(tmp_path / path)
    _write(tmp_path / "Makefile", "# generated by solouvm test\nignored := yes\n")
    clean = _run(tmp_path, capsys, "gen")
    assert clean["lib_builds"] == initial["lib_builds"]
    assert clean["builds"] == initial["builds"]
    _write(tmp_path / "project.svh", "`define REAL_INPUT 1\n")
    assert _run(tmp_path, capsys, "gen")["lib_builds"] != initial["lib_builds"]


@pytest.mark.parametrize("builtin", ["fake", "vcs", "questa"])
def test_reuse_fingerprints_package_and_mode_option_inputs(tmp_path, capsys, builtin) -> None:
    if builtin == "questa":
        _project(tmp_path, '"pkgs": {"alpha": {"path": "alpha"}}, "use": [use("alpha")]')
    else:
        _library_project(tmp_path)
    conf = tmp_path / "solouvm.conf.py"
    conf.write_text(
        conf.read_text().replace('"fake"', f'"{builtin}"')
        + 'CFG["simulators"][0]["overrides"] = {"version": "echo test-version"}\n'
    )
    _pkg(
        tmp_path,
        "alpha",
        metadata=(
            'OPTIONS = ["-F {pkg_root}/extra.f", "-ntb_incdir {pkg_root}/../includes", '
            '"-y {pkg_root}/../models", "+incdir+{pkg_root}/../includes", '
            '"{pkg_root}/../ffi.a"]\n'
        ),
    )
    _write(tmp_path / "alpha/extra.f", "../outside.sv\n")
    with conf.open("a") as stream:
        stream.write(
            'CFG["builds"] = {"default": {"reuse": True, "compile_opts": '
            f'["-f", {str(tmp_path / "mode.f")!r}, "-y", "$UNRESOLVED"]}}}}\n'
        )
    _write(tmp_path / "mode.f", f"{tmp_path / 'mode.sv'}\n")
    inputs = ("outside.sv", "includes/defs.svh", "models/cell.sv", "mode.sv", "ffi.a")
    for path in inputs:
        _write(tmp_path / path)
    previous = _run(tmp_path, capsys, "gen")
    reasons = previous["unverified"]["default"]["main"]
    assert any("$UNRESOLVED" in reason for reason in reasons)
    for path in inputs:
        _write(tmp_path / path, "// changed option input\n")
        current = _run(tmp_path, capsys, "gen")
        assert current["builds"] != previous["builds"], path
        if builtin != "questa" and (builtin != "vcs" or path != "ffi.a"):
            assert current["lib_builds"] != previous["lib_builds"], path
        previous = current


@pytest.mark.parametrize("model", ["legacy", "unified", "libraries"])
def test_builtin_include_keeps_build_keys_stable(tmp_path, capsys, model) -> None:
    if model == "libraries":
        _library_project(tmp_path)
        _write(tmp_path / "alpha/src.sv", '`include "uvm_macros.svh"\n')
        source = tmp_path / "testbench/src.sv"
    elif model == "unified":
        _project(tmp_path, '"pkgs": {"tb": {"path": "tb"}}, "use": [use("tb")]')
        _pkg(tmp_path, "tb", files='{"top": ["src.sv"]}')
        source = tmp_path / "tb/src.sv"
    else:
        _project(tmp_path, "")
        _write(tmp_path / "filelist.py", 'FILES = {"top": ["src.sv"]}\n')
        source = tmp_path / "src.sv"
    _write(source, '`include "uvm_macros.svh"\n')

    first = _run(tmp_path, capsys, "gen")
    second = _run(tmp_path, capsys, "gen")
    assert not list(tmp_path.rglob("uvm_macros.svh"))
    assert first["run_id"] != second["run_id"]
    assert first["builds"] == second["builds"]
    assert not any(first["non_reusable"].values())
    assert not any(second["non_reusable"].values())
    if model == "libraries":
        assert first["lib_builds"] == second["lib_builds"]


@pytest.mark.parametrize(
    ("include", "reason"),
    [
        ('"$B_HEADERS/defs.svh"', "B-side env var"),
        ("`HEADER", "nonliteral include"),
        ('"../../outside.svh"', "outside project and package roots"),
    ],
)
def test_uncertain_library_include_salts_build_keys(tmp_path, capsys, include, reason) -> None:
    root = tmp_path / "project"
    _library_project(root)
    _write(tmp_path / "outside.svh")
    _write(root / "alpha/src.sv", f"`include {include}\n")
    first = _run(root, capsys, "gen")
    second = _run(root, capsys, "gen")
    assert any(
        message.startswith("library alpha:") and reason in message
        for message in first["non_reusable"]["default"]
    )
    assert _library_dir(root, first, "alpha") != _library_dir(root, second, "alpha")
    assert _library_dir(root, first, "beta") == _library_dir(root, second, "beta")
    assert first["builds"] != second["builds"]


@pytest.mark.parametrize("local", [False, True])
def test_library_compile_unit_projects_filelist_fields(tmp_path, local) -> None:
    root = tmp_path / "project"
    external = tmp_path / "external"
    _project(
        root,
        f'"pkgs": {{"alpha": {{"path": {str(external / "alpha")!r}, "b_path": "/farm/alpha"}}, '
        '"beta": {"path": "beta"}, "tb": {"path": "tb"}}, '
        '"use": [use("alpha", lib=True), use("beta", lib=True), use("tb")]',
    )
    _pkg(
        external,
        "alpha",
        metadata='INCDIRS = ["inc"]\nDEFINES = ["PRIVATE_ALPHA"]\n',
        files='["src.sv", "-v alpha.v"]',
    )
    _write(external / "alpha/inc/alpha.svh")
    _write(external / "alpha/alpha.v")
    _pkg(root, "beta", metadata='DEPENDS = ["alpha"]\nDEFINES = ["PRIVATE_BETA"]\n')
    _pkg(root, "tb", metadata='DEFINES = ["MAIN"]\n', files='{"top": ["src.sv", "-v tb.v"]}')
    _write(root / "tb/tb.v")
    config = load_config(root)
    files = package_files(config, local=local)
    prefix = external.resolve() / "alpha" if local else Path("/farm/alpha")
    for name, groups, define, libs in (
        (
            "alpha",
            {"rtl": [f"{prefix}/src.sv"]},
            "PRIVATE_ALPHA",
            {"rtl": [f"-v {prefix}/alpha.v"]},
        ),
        ("beta", {"rtl": ["beta/src.sv"]}, "PRIVATE_BETA", {}),
        (None, {"top": ["tb/src.sv"]}, "MAIN", {"top": ["-v tb/tb.v"]}),
    ):
        unit = files.compile_unit(name)
        assert unit.local == local
        assert package_files(config, unit, local=local) is unit
        assert unit.groups == {"rtl": [], "tb": [], "top": [], **groups}
        assert [entry.path for entry in unit.entries] == unit.files == next(iter(groups.values()))
        assert unit.incdirs == {group: [f"{prefix}/inc"] for group in ("rtl", "tb", "top")}
        assert unit.defines == {group: [define] for group in ("rtl", "tb", "top")}
        assert unit.libs == {"rtl": [], "tb": [], "top": [], **libs}


@pytest.mark.parametrize("unified", [False, True])
def test_no_library_generation_has_only_standard_artifacts(tmp_path, capsys, unified) -> None:
    if unified:
        _project(tmp_path, '"pkgs": {"tb": {"path": "tb"}}, "use": [use("tb")]')
        _pkg(tmp_path, "tb", files='{"top": ["src.sv"]}')
    else:
        _project(tmp_path, "")
        _write(tmp_path / "filelist.py", 'FILES = {"top": ["src.sv"]}\n')
        _write(tmp_path / "src.sv")
    generated = _run(tmp_path, capsys, "gen")
    run_dir = tmp_path / ".solouvm/runs" / generated["run_id"]
    gen_dir = tmp_path / ".solouvm/gen"
    assert {path.name for path in gen_dir.iterdir()} == {
        "bin",
        "filelist.f",
        "filelist.rtl.f",
        "filelist.tb.f",
        "filelist.top.f",
        "filelist.f.README",
    }
    assert {path.name for path in (gen_dir / "bin").iterdir()} == {
        "fake_sim.sh",
        "launch.sh",
        "run_job.sh",
    }
    manifest = set(generated["manifest"])
    assert {rel for rel in manifest if rel.startswith(".solouvm/gen/")} == {
        path.relative_to(tmp_path).as_posix() for path in gen_dir.rglob("*") if path.is_file()
    }
    assert not any(rel.startswith(".solouvm/build/libs/") for rel in manifest)
    assert not (tmp_path / ".solouvm/build/libs").exists()
    assert "lib_builds" not in generated
    assert "lib_builds" not in json.loads((run_dir / "plan.json").read_text())
    makefile = (run_dir / "run.mk").read_text()
    for marker in (
        "lib_job.sh",
        "fake_lib.sh",
        "force-lib-check",
        ".libs-ready",
        ".solouvm/build/libs",
    ):
        assert marker not in makefile
    status = _run(tmp_path, capsys, "status", "--run", generated["run_id"])
    assert status.keys().isdisjoint({"build_ready", "libraries_missing", "lib_builds"})


@pytest.mark.parametrize("activity", [".lock", ".guard.lock", "/.users/host.123"])
def test_remote_library_cache_activity(tmp_path, capsys, activity) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = tmp_path / "project"
    remote_root = tmp_path / "remote"
    _library_project(root)
    generated = _run(root, capsys, "gen")
    run_id = generated["run_id"]
    config = load_config(root)
    provider = replace(get_provider(config), transport=RemoteTransport(remote_root))
    remote_library = _library_dir(root, generated, "alpha").relative_to(root)
    resource = remote_root / f"{remote_library.as_posix()}{activity}"
    resource.mkdir(parents=True)
    if activity != "/.users/host.123":
        assert status_run(config=config, provider=provider, run_id=run_id)["active"]
        resource.rmdir()
        assert not status_run(config=config, provider=provider, run_id=run_id)["active"]
        resource.mkdir()
    with pytest.raises(RunActiveError):
        clean_project(config=config, provider=provider, all_files=True)
    assert resource.is_dir() and (root / ".solouvm").is_dir()
    clean_project(config=config, provider=provider, all_files=True, local_only=True)
    assert resource.is_dir() and not (root / ".solouvm").exists()
    resource.rmdir()
    cleaned = clean_project(config=config, provider=provider, all_files=True)
    assert cleaned["removed"] == [".solouvm"]
    assert not (remote_root / ".solouvm").exists()


@pytest.mark.parametrize("activity", [".guard.lock/owner", "/.users/active.123"])
def test_main_cache_status_and_clean_protect_active_artifacts(tmp_path, capsys, activity) -> None:
    _project(tmp_path, '"builds": {"default": {"reuse": True}}')
    _pkg(tmp_path, ".", files='{"top": ["src.sv"]}')
    built = _run(tmp_path, capsys, "build")
    directory = build_path("default", "fake", built["builds"]["default"])
    busy = tmp_path / f"{directory}{activity}"
    _write(busy, "another-host 123\n")
    args = ("--run", built["run_id"])
    assert _run(tmp_path, capsys, "status", *args)["active"]
    assert "active" in _run(tmp_path, capsys, "clean", *args, code=2)["message"]
    assert "active" in _run(tmp_path, capsys, "clean", "--all", code=2)["message"]
    busy.unlink()
    busy.parent.rmdir()
    assert directory in _run(tmp_path, capsys, "clean", *args)["removed"]
    assert not (tmp_path / directory).exists()


def test_clean_locks_removes_dead_and_expired_users_but_preserves_live(tmp_path, capsys) -> None:
    _project(tmp_path, "")
    directory = tmp_path / ".solouvm/build/default/fake/key"
    host = subprocess.check_output(["hostname", "-s"], text=True).strip()
    stale = directory / ".users/remote.10"
    live = directory / ".users/local.live"
    recent = directory / ".users/remote.11"
    _write(stale, "remote 10 1\n")
    _write(live, f"{host}.test.invalid {os.getpid()} 1\n")
    _write(recent, "remote 11 4102444800\n")
    with subprocess.Popen(["true"]) as owner:
        assert owner.wait() == 0
    dead = directory / ".users/local.dead"
    _write(dead, f"{host}.test.invalid {owner.pid} 4102444800\n")
    preview = _run(tmp_path, capsys, "clean", "--locks", "--dry-run")
    assert stale.is_file() and dead.is_file()
    cleaned = _run(tmp_path, capsys, "clean", "--locks")
    assert preview["would_remove"] == cleaned["removed"]
    assert sorted(cleaned["removed"]) == sorted(
        path.relative_to(tmp_path).as_posix() for path in (stale, dead)
    )
    assert live.is_file() and recent.is_file()


def test_clean_locks_checks_boot_pid_start_and_ignores_old_live_heartbeat(tmp_path, capsys):
    _project(tmp_path, "")
    directory = tmp_path / ".solouvm" / "build"
    live = directory / "live.lock" / "owner.fixture"
    _write(live)
    subprocess.run(
        [
            "bash",
            "-c",
            BUILD_LOCK_SH + '\nwrite_lock_owner "$1" "$2"',
            "_",
            str(live),
            str(os.getpid()),
        ],
        check=True,
    )
    version, host, boot, pid, start = live.read_text().split()
    wrong_boot = directory / "previous-boot.lock" / "owner.fixture"
    recycled_pid = directory / "recycled-pid.lock" / "owner.fixture"
    _write(wrong_boot, f"{version} {host} previous-boot {pid} {start}\n")
    _write(recycled_pid, f"{version} {host} {boot} {pid} previous-process\n")
    fresh_lock = directory / "foreign-fresh.lock" / "owner.fixture"
    expired_lock = directory / "foreign-expired.lock" / "owner.fixture"
    fresh_user = directory / "library" / ".users" / "foreign-fresh"
    expired_user = directory / "library" / ".users" / "foreign-expired"
    for record in (fresh_lock, expired_lock, fresh_user, expired_user):
        _write(record, f"{version} other-host {boot} {pid} {start}\n")
    for owner in (live, expired_lock, expired_user):
        os.utime(owner, (1, 1))
    preview = _run(tmp_path, capsys, "clean", "--locks", "--dry-run")
    assert all(
        record.is_file() for record in (expired_lock, expired_user, wrong_boot, recycled_pid)
    )
    cleaned = _run(tmp_path, capsys, "clean", "--locks")
    assert preview["would_remove"] == cleaned["removed"]
    assert sorted(cleaned["removed"]) == [
        ".solouvm/build/foreign-expired.lock",
        ".solouvm/build/library/.users/foreign-expired",
        ".solouvm/build/previous-boot.lock",
        ".solouvm/build/recycled-pid.lock",
    ]
    assert all(record.is_file() for record in (live, fresh_lock, fresh_user))


def test_rebuild_main_recovers_full_hostname_worker_lock(tmp_path, capsys) -> None:
    _project(tmp_path, '"builds": {"default": {"reuse": True, "timeout": "2s"}}')
    _pkg(tmp_path, ".", files='{"top": ["src.sv"]}')
    initial = _run(tmp_path, capsys, "build")
    directory = tmp_path / build_path("default", "fake", initial["builds"]["default"])
    host = subprocess.check_output(["hostname", "-s"], text=True).strip()
    with subprocess.Popen(["true"]) as owner:
        assert owner.wait() == 0
    lock = directory.with_name(f"{directory.name}.lock")
    _write(lock / "owner", f"{host}.test.invalid {owner.pid} old-run\n")
    forced = _run(tmp_path, capsys, "build", "--rebuild")
    assert forced["builds"] == initial["builds"]
    assert f"run_id={forced['run_id']}" in (directory / "job.facts").read_text()
    assert not lock.exists()


def test_rebuild_library_preserves_cache_until_active_consumer_releases_lease(
    tmp_path, capsys
) -> None:
    _library_project(tmp_path)
    with (tmp_path / "solouvm.conf.py").open("a") as stream:
        stream.write('CFG["builds"] = {"default": {"reuse": True, "timeout": "1s"}}\n')
    initial = _run(tmp_path, capsys, "build")
    directory = _library_dir(tmp_path, initial, "alpha")
    facts = (directory / "job.facts").read_text()
    lease = directory / ".users/consumer"
    _write(lease, "v2 other-host boot 123 start\n")
    _run(tmp_path, capsys, "build", "--rebuild", code=2)
    assert (directory / ".ok").is_file()
    assert (directory / "job.facts").read_text() == facts
    assert lease.is_file()
    aged = time.time() - 61
    os.utime(lease, (aged, aged))
    _run(tmp_path, capsys, "build", "--rebuild", code=2)
    assert (directory / ".ok").is_file()
    assert (directory / "job.facts").read_text() == facts
    assert lease.is_file()
    cleaned = _run(tmp_path, capsys, "clean", "--locks")
    assert lease.relative_to(tmp_path).as_posix() in cleaned["removed"]
    assert not lease.exists()
    forced = _run(tmp_path, capsys, "build", "--rebuild")
    assert forced["lib_builds"] == initial["lib_builds"]
    assert f"run_id={forced['run_id']}" in (directory / "job.facts").read_text()
    assert _run(tmp_path, capsys, "build")["builds"] == forced["builds"]


def test_session_lock_does_not_auto_reap_expired_cross_host_lock(tmp_path, capsys) -> None:
    _project(tmp_path, "")
    guard = tmp_path / ".solouvm/build/.pre-build-hook.guard.lock"
    record = guard / "owner.remote"
    _write(record, "v2 other-host boot 123 start\n")
    aged = time.time() - 61
    os.utime(record, (aged, aged))
    result = subprocess.run(
        ["bash", "-c", _BUILD_SESSION_LOCK_SH, "solouvm", str(guard)],
        input="",
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    assert result.returncode == 3
    assert result.stdout.strip() == "busy"
    assert record.is_file()
    cleaned = _run(tmp_path, capsys, "clean", "--locks")
    assert ".solouvm/build/.pre-build-hook.guard.lock" in cleaned["removed"]
    assert not guard.exists()


def test_prune_remote_builtin_uvm_keeps_referenced_locked_and_leased_caches(
    tmp_path, capsys
) -> None:
    class RemoteTransport(LocalTransport):
        pass

    root = tmp_path / "project"
    remote = tmp_path / "remote"
    _project(root, "")
    config = load_config(root)
    provider = replace(get_provider(config), transport=RemoteTransport(remote))
    caches = remote / ".solouvm/build/libs/uvm/default/vcs"
    _write(caches / "obsolete/.ok")
    (caches / "unfinished/.work").mkdir(parents=True)
    _write(caches / "referenced/.ok")
    _write(caches / "leased/.users/node.123", "node 123\n")
    _write(caches / "leased/.ok")
    _write(caches / "locked.guard.lock/owner", "node 123\n")
    _write(caches / "locked/.ok")
    _write(
        remote / ".solouvm/build/default/vcs/current/synopsys_sim.setup",
        f"uvm : {caches / 'referenced/.work/compiled'}\n",
    )
    preview = clean_project(config=config, provider=provider, dry_run=True)
    assert (caches / "obsolete/.ok").is_file() and (caches / "unfinished/.work").is_dir()
    result = clean_project(config=config, provider=provider)
    assert sorted(preview["would_remove"]) == sorted(
        f".solouvm/build/{label}" for label in result["removed_builds"]
    )
    assert set(result["removed_builds"]) == {
        "libs/uvm/default/vcs/obsolete",
        "libs/uvm/default/vcs/unfinished",
    }
    assert not (caches / "obsolete").exists() and not (caches / "unfinished").exists()
    assert all((caches / name).exists() for name in ("leased", "locked", "referenced"))


@pytest.mark.parametrize("healthy_cache", [False, True])
def test_regress_library_failure_respects_mode_readiness(
    tmp_path, capsys, monkeypatch, healthy_cache
) -> None:
    _library_project(tmp_path)
    config = tmp_path / "solouvm.conf.py"
    config.write_text(config.read_text() + 'CFG["builds"] = {"healthy": {}, "broken": {}}\n')
    _write(
        tmp_path / "case.py",
        "from solouvm import Case\n"
        'CASES = [Case(name="good", build="healthy"), Case(name="bad", build="broken")]\n',
    )
    if healthy_cache:
        _run(tmp_path, capsys, "build", "--build", "healthy", "-j2")
    monkeypatch.setenv("SOLOUVM_FAKE_LIB_FAIL", "alpha")

    result = _run(tmp_path, capsys, "regress", "-j2", code=2)
    if healthy_cache:
        jobs = {job["case"]: job for job in result["jobs"]}
        assert jobs["good"]["status"] == "pass"
        assert jobs["bad"]["status"] == "error"
        assert "alpha" in jobs["bad"]["reason"]
    else:
        assert result["code"] == "BUILD_FAILED"
        assert "alpha" in result["message"] and result["file"].endswith("build.log")


def test_library_build_parallel_repair_and_failure(tmp_path, capsys, monkeypatch) -> None:
    _library_project(tmp_path)
    barrier = tmp_path / "barrier"
    monkeypatch.setenv("SOLOUVM_FAKE_LIB_BARRIER", str(barrier))
    preview = _run(tmp_path, capsys, "build", "--dry-run", "-j2")
    assert any(path.endswith("/lib_job.sh") for path in preview["files"])
    first = _run(tmp_path, capsys, "build", "-j2")
    assert {path.name for path in barrier.iterdir()} == {"alpha", "beta"}
    assert first["lib_builds"] == preview["lib_builds"]
    monkeypatch.delenv("SOLOUVM_FAKE_LIB_BARRIER")
    alpha = _library_dir(tmp_path, first, "alpha")
    beta = _library_dir(tmp_path, first, "beta")
    main_dir = tmp_path / build_path("default", "fake", first["builds"]["default"])
    run = tmp_path / ".solouvm/runs" / first["run_id"]
    plan = read_plan(run / "plan.json")
    assert plan.lib_builds == first["lib_builds"]
    assert "+define+PRIVATE_ALPHA" in (alpha / "filelist.f").read_text()
    assert "alpha/src.sv" not in (beta / "filelist.f").read_text()
    assert "alpha/src.sv" not in (main_dir / "filelist.f").read_text()
    assert "alpha/inc" in (main_dir / "filelist.f").read_text()
    assert "PRIVATE_ALPHA" not in (main_dir / "filelist.f").read_text()
    assert "consumed library" in (main_dir / "build.log").read_text()
    makefile = (run / "run.mk").read_text()
    assert "$(L_default_alpha)/.ok: force-lib-check" in makefile
    assert "$(L_default_beta)/.ok: force-lib-check" in makefile
    assert "$(L_default_alpha)/.ok $(L_default_beta)/.ok $(B_default)/.libs-ready" in makefile
    previous_main = (main_dir / "job.facts").read_bytes()
    previous_beta = (beta / "job.facts").read_bytes()
    (alpha / ".work/library.out").unlink()
    monkeypatch.setenv("SOLOUVM_FAKE_LIB_FAIL", "alpha")
    failure = _run(tmp_path, capsys, "build", code=2)
    assert failure["code"] == "BUILD_FAILED"
    assert "alpha" in failure["message"] and failure["file"].endswith("build.log")
    assert (main_dir / "job.facts").read_bytes() == previous_main
    status = _run(tmp_path, capsys, "status", "--run", first["run_id"])
    assert status["build_ready"] == {"default": False}
    assert status["libraries_missing"] == {"default": ["alpha"]}
    monkeypatch.delenv("SOLOUVM_FAKE_LIB_FAIL")
    config = load_config(tmp_path)
    build(config=config, plan=plan, provider=get_provider(config), _skip_gen=True)
    capsys.readouterr()
    assert (alpha / ".work/library.out").is_file()
    (alpha / ".ok").unlink()
    _run(tmp_path, capsys, "build", "-j2")
    assert (alpha / ".ok").is_file()
    assert (beta / "job.facts").read_bytes() == previous_beta
    _write(tmp_path / "alpha/src.sv", "// independent library change\n")
    changed = _run(tmp_path, capsys, "build", "-j2")
    assert _library_dir(tmp_path, changed, "alpha") != alpha
    assert _library_dir(tmp_path, changed, "beta") == beta
    assert changed["builds"] != first["builds"]
    assert (beta / "job.facts").read_bytes() == previous_beta


def test_library_compile_keys_and_visibility(tmp_path, capsys) -> None:
    _library_project(tmp_path, dependent=True)
    initial = _run(tmp_path, capsys, "build", "-j2")
    beta = _library_dir(tmp_path, initial, "beta")
    alpha = _library_dir(tmp_path, initial, "alpha")
    beta_filelist = (beta / "filelist.f").read_text()
    assert "alpha/inc" in beta_filelist and "PRIVATE_ALPHA" not in beta_filelist
    assert "consumed library" in (beta / "build.log").read_text()
    run_mk = tmp_path / ".solouvm/runs" / initial["run_id"] / "run.mk"
    assert "$(L_default_beta)/.ok: $(L_default_alpha)/.ok force-lib-check" in run_mk.read_text()
    _write(tmp_path / "alpha/inc/alpha.svh", "`define ALPHA_HEADER 2\n")
    header_change = _run(tmp_path, capsys, "build")
    assert _library_dir(tmp_path, header_change, "alpha") == alpha
    assert _library_dir(tmp_path, header_change, "beta") != beta
    _write(tmp_path / "testbench/src.sv", "// changed main\n")
    main_change = _run(tmp_path, capsys, "build")
    assert main_change["lib_builds"] == header_change["lib_builds"]
    assert main_change["builds"] != header_change["builds"]
    _write(tmp_path / "alpha/src.sv", "// changed library\n")
    source_change = _run(tmp_path, capsys, "build")
    assert _library_dir(tmp_path, source_change, "alpha") != alpha
    assert _library_dir(tmp_path, source_change, "beta") != _library_dir(
        tmp_path, header_change, "beta"
    )
    rebuilt = _run(tmp_path, capsys, "build", "--rebuild")
    assert rebuilt["builds"] != source_change["builds"]
    assert all(
        _library_dir(tmp_path, rebuilt, name) != _library_dir(tmp_path, source_change, name)
        for name in ("alpha", "beta")
    )


def test_library_inherits_plain_package_incdirs_without_build_edges(tmp_path, capsys) -> None:
    _project(
        tmp_path,
        '"pkgs": {"lib_a": {"path": "lib_a"}, "plain": {"path": "plain"}, '
        '"leaf": {"path": "leaf"}, "shared": {"path": "shared"}}, '
        '"use": [use("lib_a", lib=True), use("plain"), use("leaf"), use("shared", lib=True)]',
    )
    _pkg(tmp_path, "lib_a", metadata='DEPENDS = ("plain",)\n')
    _pkg(
        tmp_path,
        "plain",
        metadata='DEPENDS = ["leaf"]\nINCDIRS = ["inc"]\nDEFINES = ["PLAIN_PRIVATE"]\n',
        files='{"top": ["src.sv"]}',
    )
    _pkg(
        tmp_path,
        "leaf",
        metadata='DEPENDS = ["shared"]\nINCDIRS = ["inc"]\nDEFINES = ["LEAF_PRIVATE"]\n',
    )
    _pkg(tmp_path, "shared", metadata='INCDIRS = ["inc"]\nDEFINES = ["SHARED_PRIVATE"]\n')
    _write(tmp_path / "lib_a/src.sv", '`include "plain.svh"\nmodule lib_a; endmodule\n')
    _write(tmp_path / "plain/inc/plain.svh", '`include "leaf.svh"\n')
    _write(tmp_path / "leaf/inc/leaf.svh", '`include "shared.svh"\n')
    _write(tmp_path / "shared/inc/shared.svh", "`define SHARED_HEADER 1\n")

    first = _run(tmp_path, capsys, "build", "-j2")
    library = _library_dir(tmp_path, first, "lib_a")
    assert set(first["lib_builds"]["default"]) == {"shared", "lib_a"}
    assert (library / ".ok").is_file()
    filelist = (library / "filelist.f").read_text()
    work = library / ".work"
    assert [
        (work / line.removeprefix("+incdir+")).resolve().relative_to(tmp_path.resolve()).as_posix()
        for line in filelist.splitlines()
        if line.startswith("+incdir+")
    ] == ["shared/inc", "leaf/inc", "plain/inc"]
    for package in ("plain", "leaf", "shared"):
        assert f"{package}/src.sv" not in filelist
        assert f"{package.upper()}_PRIVATE" not in filelist
    run_dir = tmp_path / ".solouvm/runs" / first["run_id"]
    makefile = (run_dir / "run.mk").read_text()
    assert "$(L_default_lib_a)/.ok: force-lib-check" in makefile
    assert "L_default_plain" not in makefile
    assert "L_default_leaf" not in makefile
    assert "consumed library" not in (library / "build.log").read_text()
    cached = _run(tmp_path, capsys, "build")
    assert cached["lib_builds"] == first["lib_builds"]

    _write(tmp_path / "plain/inc/plain.svh", '`include "leaf.svh"\n`define PLAIN_HEADER 1\n')
    changed_plain = _run(tmp_path, capsys, "build", "-j2")
    assert _library_dir(tmp_path, changed_plain, "lib_a") != library
    assert (_library_dir(tmp_path, changed_plain, "lib_a") / ".ok").is_file()
    assert changed_plain["builds"] != first["builds"]

    _write(tmp_path / "leaf/inc/leaf.svh", '`include "shared.svh"\n`define LEAF_HEADER 1\n')
    changed_leaf = _run(tmp_path, capsys, "build", "-j2")
    assert _library_dir(tmp_path, changed_leaf, "lib_a") != _library_dir(
        tmp_path, changed_plain, "lib_a"
    )
    assert _library_dir(tmp_path, changed_leaf, "shared") == _library_dir(tmp_path, first, "shared")


@pytest.mark.parametrize("backend", ["fake", "vcs", "questa"])
def test_library_alias_used_in_artifacts_dependencies_and_errors(
    tmp_path, capsys, monkeypatch, backend
) -> None:
    _project(
        tmp_path,
        '"pkgs": {"uvm-1.2": {"path": "uvm"}, "vip": {"path": "vip"}, '
        '"tb": {"path": "tb"}}, '
        '"use": [use("vip", lib=True), use("uvm-1.2", lib="uvm12"), use("tb")]',
    )
    config = tmp_path / "solouvm.conf.py"
    config.write_text(config.read_text().replace('"fake"', f'"{backend}"'))
    metadata = 'INCDIRS = ["inc"]\n'
    if backend == "questa":
        with config.open("a") as stream:
            stream.write('CFG["builds"] = {"default": {"compile_opts": ["-vlog.ext=+.pkg"]}}\n')
        metadata += 'OPTIONS = ["-ccflags", "-DQUESTA", "{pkg_root}/ffi.cc"]\n'
        _write(tmp_path / "uvm/ffi.cc", 'extern "C" int value() { return 1; }\n')
    _pkg(tmp_path, "uvm", metadata=metadata)
    _write(tmp_path / "uvm/inc/uvm_local.svh")
    _pkg(tmp_path, "vip", metadata='DEPENDS = ["uvm-1.2"]\n')
    _pkg(tmp_path, "tb", files='{"top": ["src.sv"]}')
    args = ("build", "-j2") if backend == "fake" else ("gen",)
    generated = _run(tmp_path, capsys, *args)
    keys = generated["lib_builds"]["default"]
    assert list(keys) == ["uvm12", "vip"]
    run_dir = tmp_path / ".solouvm/runs" / generated["run_id"]
    plan = read_plan(run_dir / "plan.json")
    assert plan.lib_builds["default"] == keys
    assert set(plan.packages) == {"uvm-1.2", "vip", "tb"}
    aliased = tmp_path / lib_build_path("uvm12", "default", backend, keys["uvm12"])
    vip = tmp_path / lib_build_path("vip", "default", backend, keys["vip"])
    assert "uvm/src.sv" in (aliased / "filelist.f").read_text()
    assert "uvm/inc" in (vip / "filelist.f").read_text()
    assert not (tmp_path / ".solouvm/build/libs/uvm-1.2").exists()
    makefile = (run_dir / "run.mk").read_text()
    assert "$(L_default_vip)/.ok: $(L_default_uvm12)/.ok force-lib-check" in makefile
    if backend == "vcs":
        assert "-work uvm12" in makefile
        assert "WORK > uvm12" in (aliased / "synopsys_sim.setup").read_text()
        assert "uvm12 : " in (vip / "synopsys_sim.setup").read_text()
        main_dir = tmp_path / build_path("default", backend, generated["builds"]["default"])
        assert "uvm12 : " in (main_dir / "synopsys_sim.setup").read_text()
    elif backend == "questa":
        ini = "solouvm-modelsim.ini"
        main_dir = tmp_path / build_path("default", backend, generated["builds"]["default"])
        assert "uvm12 = ./compiled\n" in (aliased / ini).read_text()
        assert f"uvm12 = {aliased}/.work/compiled\n" in (vip / ini).read_text()
        assert f"vip = {vip}/.work/compiled\n" in (main_dir / ini).read_text()
        assert "-makelib ./compiled:uvm12 -f ../filelist.f -ccflags -DQUESTA" in makefile
        assert "uvm/ffi.cc -endlib" in makefile
        assert "-reflib uvm12 -vlog.ext=+.pkg -makelib ./compiled:vip" in makefile
        assert "-reflib uvm12 -reflib vip" in makefile
        assert "-snapshot solouvm_opt" in makefile
        assert f"-modelsimini {main_dir / ini}" in makefile
        assert "--questa-session" in makefile
    else:
        assert (aliased / ".ok").is_file()
        status = _run(tmp_path, capsys, "status", "--run", plan.run_id)
        assert status["build_ready"] == {"default": True}
        monkeypatch.setenv("SOLOUVM_FAKE_LIB_FAIL", "uvm12")
        error = _run(tmp_path, capsys, "build", "--rebuild", code=2)
        assert error["code"] == "BUILD_FAILED"
        assert "library 'uvm12'" in error["message"]
        assert "/libs/uvm12/" in error["file"]


@pytest.mark.parametrize(
    ("name", "metadata", "files", "simulator", "message"),
    [
        ("work", "", '["src.sv"]', "fake", "reserved"),
        ("line-name", "", '["src.sv"]', "fake", "invalid"),
        ("alpha", "", '{"top": ["src.sv"]}', "fake", "top"),
        ("alpha", "", "[]", "fake", "empty library"),
        ("alpha", "", '["src.sv"]', "verilator", "no library support"),
        ("others", "", '["src.sv"]', "questa", "reserved"),
    ],
)
def test_library_config_rejects_invalid_units(
    tmp_path, capsys, name, metadata, files, simulator, message
):
    _project(
        tmp_path,
        f'"pkgs": {{{name!r}: {{"path": "libsrc"}}, "testbench": {{"path": "testbench"}}}}, '
        f'"use": [use({name!r}, lib=True), use("testbench")]',
    )
    stop = tmp_path / "solouvm.conf.py"
    stop.write_text(stop.read_text().replace('"fake"', f'"{simulator}"'))
    _pkg(tmp_path, "libsrc", metadata=metadata, files=files)
    _pkg(tmp_path, "testbench")
    result = _run(tmp_path, capsys, "gen", code=2)
    assert result["code"] == "CFG_INVALID"
    assert name in result["message"] and message in result["message"]
    if name in ("work", "line-name"):
        assert f'use({name!r}, lib="valid_library_name")' in result["hint"]


def test_library_opt_out_and_dotf_only_library(tmp_path, capsys) -> None:
    _project(
        tmp_path,
        '"pkgs": {"dotf": {"dotf": "legacy/sources.f", "lib": True}, '
        '"declared": {"path": "src"}}, "use": [use("dotf"), use("declared", lib=False)]',
    )
    _pkg(tmp_path, "src", metadata="LIB = True\n", files='{"top": ["src.sv"]}')
    _write(tmp_path / "legacy/sources.f", "-y cells\n")
    _write(tmp_path / "legacy/cells/gate.v")
    generated = _run(tmp_path, capsys, "gen")
    assert set(generated["lib_builds"]["default"]) == {"dotf"}
    assert "-y" in (_library_dir(tmp_path, generated, "dotf") / "filelist.f").read_text()


def test_library_legacy_and_duplicate_names(tmp_path, capsys) -> None:
    from solouvm.collect.files import load_filelist

    _project(tmp_path, "")
    _pkg(tmp_path, ".", metadata="LIB = True\n")
    with pytest.raises(ConfigError, match="named package") as error:
        load_filelist(tmp_path)
    assert error.value.code == "CFG_INVALID"
    assert "implicit project" in _run(tmp_path, capsys, "gen", code=2)["message"]
    _project(
        tmp_path,
        '"pkgs": {"Name": {"path": "first"}, "name": {"path": "second"}}, '
        '"use": [use("Name", lib=True), use("name", lib=True)]',
    )
    _pkg(tmp_path, "first")
    _pkg(tmp_path, "second")
    assert "duplicate library" in _run(tmp_path, capsys, "gen", code=2)["message"]


@pytest.mark.parametrize("other", ['use("uvm12", lib=True)', 'use("uvm12", lib="UVM12")'])
def test_library_alias_cannot_duplicate_library_names(tmp_path, capsys, other) -> None:
    _project(
        tmp_path,
        '"pkgs": {"uvm-1.2": {"path": "first"}, "uvm12": {"path": "second"}}, '
        f'"use": [use("uvm-1.2", lib="uvm12"), {other}]',
    )
    _pkg(tmp_path, "first")
    _pkg(tmp_path, "second")
    error = _run(tmp_path, capsys, "gen", code=2)
    assert error["code"] == "CFG_INVALID"
    assert "duplicate library name" in error["message"]


@pytest.mark.parametrize("dotf", [False, True])
def test_package_library_declaration_keeps_boolean_type(tmp_path, capsys, dotf) -> None:
    declaration = '{"dotf": "src/list.f", "lib": "alias"}' if dotf else '{"path": "src"}'
    _project(tmp_path, f'"pkgs": {{"pkg": {declaration}}}, "use": [use("pkg")]')
    _pkg(tmp_path, "src", metadata='LIB = "alias"\n')
    _write(tmp_path / "src/list.f", "src.sv\n")
    error = _run(tmp_path, capsys, "gen", code=2)
    assert error["code"] == "CFG_INVALID"
    assert "expected a boolean" in error["message"]


@pytest.mark.parametrize("backend", ["xrun"])
def test_library_vendor_templates_only(tmp_path, capsys, monkeypatch, backend) -> None:
    _library_project(tmp_path, dependent=True)
    config = tmp_path / "solouvm.conf.py"
    config.write_text(config.read_text().replace('"fake"', f'"{backend}"'))

    def unexpected_probe(*args):
        pytest.fail("template-only library generation must not probe the version")

    monkeypatch.setattr("solouvm.pipeline.detect_sim_version", unexpected_probe)
    generated = _run(tmp_path, capsys, "gen")
    unverified = _run(tmp_path, capsys, "gen")
    assert generated["builds"] != unverified["builds"]
    assert generated["lib_builds"] != unverified["lib_builds"]

    project_config = load_config(tmp_path)
    provider = get_provider(project_config)
    explicit = []
    for run_id in ("vendor-one", "vendor-two"):
        plan = Plan(
            run_id, datetime.now(timezone.utc), None, provider.name, {}, {"default": ""}, []
        )
        explicit.append(
            gen(config=project_config, plan=plan, provider=provider, sim_version="test")
        )
        env_path = tmp_path / ".solouvm/runs" / run_id / "env.json"
        assert json.loads(env_path.read_text())["simulator"]["version"] == "test"
    assert explicit[0]["builds"] == explicit[1]["builds"]
    assert explicit[0]["lib_builds"] == explicit[1]["lib_builds"]
    run = tmp_path / ".solouvm/runs" / generated["run_id"]
    makefile = (run / "run.mk").read_text()
    assert "待实机验证" in makefile
    assert not any(path.endswith("fake_lib.sh") for path in generated["manifest"])
    assert "-makelib" in makefile and "-reflib" in makefile


def test_vcs_library_uvm_mapping_and_three_step_artifacts(tmp_path, capsys, monkeypatch) -> None:
    _library_project(tmp_path, dependent=True)
    config = tmp_path / "solouvm.conf.py"
    config.write_text(config.read_text().replace('"fake"', '"vcs"'))
    monkeypatch.setattr("solouvm.pipeline.detect_sim_version", lambda *args: "VCS-TEST")

    first = _run(tmp_path, capsys, "gen")
    second = _run(tmp_path, capsys, "gen")
    assert first["builds"] == second["builds"]
    assert first["lib_builds"] == second["lib_builds"]
    assert ".solouvm/gen/bin/vcs_lib.sh" in first["manifest"]
    assert not any(path.endswith("fake_lib.sh") for path in first["manifest"])
    assert len([path for path in first["manifest"] if path.endswith("synopsys_sim.setup")]) == 3

    run = tmp_path / ".solouvm/runs" / first["run_id"]
    makefile = (run / "run.mk").read_text()
    assert "待实机验证" not in makefile
    assert "vcs_lib.sh library -work alpha" in makefile
    assert "vcs_lib.sh main -f filelist.f -top tb_top" in makefile

    keys = first["lib_builds"]["default"]
    alpha_dir = tmp_path / lib_build_path("alpha", "default", "vcs", keys["alpha"])
    beta_dir = tmp_path / lib_build_path("beta", "default", "vcs", keys["beta"])
    main_dir = tmp_path / build_path("default", "vcs", first["builds"]["default"])

    alpha_setup = (alpha_dir / "synopsys_sim.setup").read_text()
    beta_setup = (beta_dir / "synopsys_sim.setup").read_text()
    main_setup = (main_dir / "synopsys_sim.setup").read_text()

    assert "uvm : " in alpha_setup and '"' not in alpha_setup
    assert "WORK > alpha" in alpha_setup
    assert "uvm : " in beta_setup and "alpha : " in beta_setup and '"' not in beta_setup
    assert "uvm : " in main_setup and "alpha : " in main_setup and "beta : " in main_setup
    assert "WORK > DEFAULT" in main_setup and "DEFAULT : ./work" in main_setup

    # Disabling builtin ntb_opts must suppress the synthetic uvm mapping.
    config.write_text(
        config.read_text().replace(
            '{"name": "vcs", "builtin": "vcs"}',
            '{"name": "vcs", "builtin": "vcs", "overrides": {"ntb_opts": ""}}',
        )
    )
    no_uvm = _run(tmp_path, capsys, "gen")
    no_uvm_alpha = tmp_path / lib_build_path(
        "alpha", "default", "vcs", no_uvm["lib_builds"]["default"]["alpha"]
    )
    assert "uvm : " not in (no_uvm_alpha / "synopsys_sim.setup").read_text()


def test_vcs_builtin_uvm_key_uses_tool_context_and_macros(tmp_path, monkeypatch) -> None:
    from solouvm.gen.scripts import VCS_LIB_SH

    _library_project(tmp_path)
    config_path = tmp_path / "solouvm.conf.py"
    config_path.write_text(config_path.read_text().replace('"fake"', '"vcs"'))
    config = load_config(tmp_path)
    tool_context = {"sim_version": "VCS-1", "tool_abi": "Linux x86_64", "provider_setup": ""}

    def key(project=config, **changes) -> str:
        return compute_build_keys(
            config=project,
            files=package_files(project),
            backend=project.profile.backend,
            modes=["default"],
            run_id="test",
            save_cache=False,
            **(tool_context | changes),
        ).uvm_keys["default"]

    original = key()
    assert key(sim_version="VCS-2") != original
    assert key(tool_abi="Linux aarch64") != original
    assert key(provider_setup="export TOOL_HOME=/vendor/vcs") != original
    assert key(replace(config, defines=["UVM_NO_DPI"])) != original
    config_path.write_text(
        config_path.read_text()
        + 'CFG["builds"] = {"default": {"compile_opts": ["-ntb_define", "UVM_NO_DPI"]}}\n'
    )
    assert key(load_config(tmp_path)) != original
    monkeypatch.setattr("solouvm.buildkey.VCS_LIB_SH", VCS_LIB_SH + "\n")
    assert key() != original


def test_vcs_builtin_uvm_rebuild_uses_new_mapping(tmp_path) -> None:
    _library_project(tmp_path)
    config_path = tmp_path / "solouvm.conf.py"
    config_path.write_text(
        config_path.read_text().replace('"fake"', '"vcs"') + 'CFG["defines"] = ["UVM_NO_DPI"]\n'
    )
    config = load_config(tmp_path)
    provider = get_provider(config)
    mappings = []
    for run_id, rebuild in (("initial", False), ("again", False), ("forced", True)):
        plan = Plan(
            run_id, datetime.now(timezone.utc), None, provider.name, {}, {"default": ""}, []
        )
        gen(config=config, plan=plan, provider=provider, sim_version="VCS-TEST", rebuild=rebuild)
        main = tmp_path / build_path("default", "vcs", plan.builds["default"])
        mappings.append((main / "synopsys_sim.setup").read_text().splitlines()[0])
        makefile = (tmp_path / ".solouvm/runs" / run_id / "run.mk").read_text()
        assert "--uvm-arg +define+UVM_NO_DPI" in makefile
    assert mappings[0] == mappings[1]
    assert mappings[0] != mappings[2]


def test_vcs_builtin_uvm_recovers_stale_lock_and_missing_output(tmp_path, monkeypatch) -> None:
    from solouvm.gen.scripts import VCS_LIB_SH

    uvm = tmp_path / "builtin"
    compiled = uvm / ".work/compiled"
    work = tmp_path / "alpha/.work"
    work.mkdir(parents=True)
    _write(work.parent / "synopsys_sim.setup", f"uvm : {compiled}\n")
    stub = tmp_path / "vlogan"
    _write(stub, '#!/bin/sh\nmkdir -p compiled\nprintf "%s\\n" "$@" > vlogan.args\n')
    stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    lock = uvm.with_name("builtin.lock")
    host = subprocess.check_output(["hostname"], text=True).strip()
    with subprocess.Popen(["true"]) as owner:
        assert owner.wait() == 0
    _write(lock / "owner", f"{host} {owner.pid}\n")
    command = [
        "bash",
        "-c",
        VCS_LIB_SH,
        "vcs_lib.sh",
        "library",
        "-work",
        "alpha",
        "-f",
        "filelist.f",
        "--ntb",
        "-ntb_opts",
        "uvm-1.2",
        "--",
        "--uvm-arg",
        "+define+UVM_NO_DPI",
    ]
    for _ in range(2):
        subprocess.run(command, cwd=work, check=True, timeout=5)
        assert compiled.is_dir() and (uvm / ".ok").is_file()
        assert "+define+UVM_NO_DPI" in (compiled.parent / "vlogan.args").read_text().splitlines()
        assert "+define+UVM_NO_DPI" not in (work / "vlogan.args").read_text()
        assert not lock.exists()
        compiled.rmdir()


def test_vcs_external_uvm_dependency_and_dpi_options(tmp_path, capsys, monkeypatch) -> None:
    _project(
        tmp_path,
        '"pkgs": {"uvm-1.2": {"path": "uvm"}, "alpha": {"path": "alpha"}, '
        '"beta": {"path": "beta"}, "testbench": {"path": "testbench"}}, '
        '"use": [use("beta", lib=True, depends=["uvm-1.2"]), use("alpha", lib=True), '
        'use("uvm-1.2", lib="uvm12"), use("testbench")]',
    )
    config = tmp_path / "solouvm.conf.py"
    config.write_text(
        config.read_text().replace(
            '{"name": "fake", "builtin": "fake"}',
            '{"name": "vcs", "builtin": "vcs", "overrides": {"ntb_opts": "-ntb_opts use_sigprop"}}',
        )
    )
    _pkg(
        tmp_path,
        "uvm",
        metadata=(
            'INCDIRS = ["inc"]\nOPTIONS = ["-CFLAGS", "-DVCS", "{pkg_root}/dpi/uvm_dpi.cc", '
            '"-LDFLAGS=-lm", "+define+UVM_LIB_ONLY"]\n'
        ),
    )
    _write(tmp_path / "uvm/inc/uvm_macros.svh")
    _pkg(tmp_path, "alpha")
    _pkg(tmp_path, "beta", metadata='DEPENDS = ["alpha"]\n')
    _pkg(tmp_path, "testbench", files='{"top": ["src.sv"]}')
    monkeypatch.setattr("solouvm.pipeline.detect_sim_version", lambda *args: "VCS-TEST")

    generated = _run(tmp_path, capsys, "gen")
    keys = generated["lib_builds"]["default"]
    assert list(keys) == ["alpha", "uvm12", "beta"]
    beta = tmp_path / lib_build_path("beta", "default", "vcs", keys["beta"])
    main_dir = tmp_path / build_path("default", "vcs", generated["builds"]["default"])
    for directory in (beta, main_dir):
        setup = (directory / "synopsys_sim.setup").read_text()
        assert "uvm12 : " in setup and "uvm : " not in setup
    assert "uvm/inc" in (beta / "filelist.f").read_text()
    makefile = (tmp_path / ".solouvm/runs" / generated["run_id"] / "run.mk").read_text()
    assert "$(L_default_beta)/.ok: $(L_default_alpha)/.ok $(L_default_uvm12)/.ok" in makefile
    lines = makefile.splitlines()
    library_recipe = next(line for line in lines if "vcs_lib.sh library -work uvm12" in line)
    main_recipe = next(line for line in lines if "vcs_lib.sh main -f filelist.f" in line)
    assert "+define+UVM_LIB_ONLY" in library_recipe and "+define+UVM_LIB_ONLY" not in main_recipe
    assert all(flag not in library_recipe for flag in ("-CFLAGS", "-LDFLAGS", "uvm_dpi.cc"))
    assert "-CFLAGS -DVCS ../../../../../uvm/dpi/uvm_dpi.cc -LDFLAGS=-lm" in main_recipe


def test_vcs_library_dpi_source_and_recursive_header_invalidate_main(tmp_path, capsys, monkeypatch):
    _library_project(tmp_path, dependent=True)
    config = tmp_path / "solouvm.conf.py"
    config.write_text(config.read_text().replace('"fake"', '"vcs"'))
    _pkg(
        tmp_path,
        "alpha",
        metadata=(
            'INCDIRS = ["inc"]\n'
            'OPTIONS = ["-CFLAGS", "-I{pkg_root}/dpi/inc", "{pkg_root}/dpi/x.cc"]\n'
        ),
    )
    dpi = tmp_path / "alpha/dpi/x.cc"
    header = tmp_path / "alpha/dpi/inc/detail/value.h"
    _write(dpi, "#include <api.h>\nint dpi() { return VALUE; }\n")
    _write(tmp_path / "alpha/dpi/inc/api.h", '#include "detail/value.h"\n')
    _write(header, "#define VALUE 1\n")
    monkeypatch.setattr("solouvm.pipeline.detect_sim_version", lambda *args: "VCS-TEST")
    original = _run(tmp_path, capsys, "gen")
    assert not original["non_reusable"]["default"]
    assert _run(tmp_path, capsys, "gen")["builds"] == original["builds"]
    _write(dpi, "#include <api.h>\nint dpi() { return VALUE + 1; }\n")
    changed_source = _run(tmp_path, capsys, "gen")
    _write(header, "#define VALUE 2\n")
    changed_header = _run(tmp_path, capsys, "gen")
    keys = {entry["builds"]["default"] for entry in (original, changed_source, changed_header)}
    assert len(keys) == 3
    assert original["lib_builds"] == changed_source["lib_builds"] == changed_header["lib_builds"]


def test_library_public_defines_propagate_transitively(tmp_path, capsys) -> None:
    _library_project(tmp_path, dependent=True)
    config = tmp_path / "solouvm.conf.py"
    with config.open("a") as handle:
        handle.write(
            'CFG["pkgs"]["gamma"] = {"path": "gamma", "files": ["src.sv"], '
            '"public_defines": ["INLINE_MACRO"]}\n'
            'CFG["pkgs"]["isolated"] = {"path": "isolated"}\n'
            'CFG["use"] += [use("gamma", lib=True, depends=["beta"]), use("isolated", lib=True)]\n'
        )
    _write(tmp_path / "gamma/src.sv")
    _pkg(tmp_path, "isolated")
    alpha_manifest = tmp_path / "alpha/filelist.py"
    with alpha_manifest.open("a") as handle:
        handle.write('PUBLIC_DEFINES = ["UVM=1"]\n')

    first = _run(tmp_path, capsys, "gen")
    main = tmp_path / build_path("default", "fake", first["builds"]["default"])
    for directory in (main, *(_library_dir(tmp_path, first, name) for name in ("beta", "gamma"))):
        dotf = (directory / "filelist.f").read_text()
        assert dotf.count("+define+UVM=1\n") == 1
        assert "+define+PRIVATE_ALPHA" not in dotf
    assert "+define+INLINE_MACRO" in (main / "filelist.f").read_text()
    assert (
        "+define+UVM=1"
        not in (_library_dir(tmp_path, first, "isolated") / "filelist.f").read_text()
    )
    alpha_manifest.write_text(alpha_manifest.read_text().replace("UVM=1", "UVM=2"))
    second = _run(tmp_path, capsys, "gen")
    assert first["builds"] != second["builds"]
    for name in ("alpha", "beta", "gamma", "isolated"):
        assert (first["lib_builds"]["default"][name] == second["lib_builds"]["default"][name]) == (
            name == "isolated"
        )


@pytest.mark.parametrize("conflict", ["library", "main", "project", "mode"])
def test_library_public_define_conflicts_are_rejected(tmp_path, capsys, conflict) -> None:
    _library_project(tmp_path, dependent=True)
    _pkg(tmp_path, "alpha", metadata='INCDIRS = ["inc"]\nPUBLIC_DEFINES = ["UVM=1"]\n')
    if conflict == "library":
        _pkg(tmp_path, "beta", metadata='LIB = True\nDEPENDS = ["alpha"]\nDEFINES = ["UVM=2"]\n')
    elif conflict == "main":
        _pkg(tmp_path, "testbench", metadata='DEFINES = ["UVM=2"]\n', files='{"top": ["src.sv"]}')
    else:
        declaration = (
            'CFG["defines"] = ["UVM=2"]\n'
            if conflict == "project"
            else 'CFG["builds"] = {"default": {"defines": ["UVM=2"]}}\n'
        )
        with (tmp_path / "solouvm.conf.py").open("a") as handle:
            handle.write(declaration)
    error = _run(tmp_path, capsys, "gen", code=2)
    assert "PUBLIC_DEFINES: macro 'UVM' conflicts" in error["message"]


def test_vcs_library_script_routes_main_arguments(tmp_path, monkeypatch) -> None:
    from solouvm.gen.scripts import VCS_LIB_SH

    for tool in ("vlogan", "vcs"):
        stub = tmp_path / tool
        _write(stub, '#!/bin/sh\nprintf "%s\\n" "$@" > "$0.args"\n')
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    _write(tmp_path / "synopsys_sim.setup", "uvm : ./not-built-in/.work/compiled\n")
    compile_options = [
        "+define+FLAG",
        "-ntb_define",
        "NTB",
        "-ntb_incdir",
        "vip inc",
        "-ntb_vipext",
        ".ov",
    ]
    dpi_options = ["-CFLAGS", "-DVCS", "dpi/uvm_dpi.cc"]
    script_args = [
        "-f",
        "filelist.f",
        "-top",
        "tb_top",
        "-o",
        "simv",
        "--ntb",
        "-ntb_opts",
        "use_sigprop",
        "--",
    ]
    command = ["bash", "-c", VCS_LIB_SH, "vcs_lib.sh", "main", *script_args]
    subprocess.run(
        [*command, *compile_options, *dpi_options, "-cm", "line"],
        cwd=tmp_path,
        check=True,
    )
    analysis = (tmp_path / "vlogan.args").read_text().splitlines()
    link = (tmp_path / "vcs.args").read_text().splitlines()
    assert analysis[-11:] == [*compile_options, "-cm", "line", "-f", "filelist.f"]
    assert link[-5:] == [*dpi_options, "-cm", "line"]
    assert all(token not in link for token in compile_options)
    assert not (tmp_path / "not-built-in").exists()


def test_vcs_library_script_routes_extra_filelists_and_operands(tmp_path, monkeypatch) -> None:
    from solouvm.backends.vcs import split_link_options
    from solouvm.gen.scripts import VCS_LIB_SH

    for tool in ("vlogan", "vcs"):
        stub = tmp_path / tool
        _write(stub, '#!/bin/sh\nprintf "%s\\n" "$@" > "$0.args"\n')
        stub.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tmp_path}{os.pathsep}{os.environ['PATH']}")
    analysis_args = ["-f", "extra cfg.f", "-F=vendor.f", "-v", "library.v", "-y", "models.o"]
    link_args = ["-CFLAGS", "-DFLAG=some option", "DPI archive.a", "-LDFLAGS=-lm"]
    options = [*analysis_args[:2], *link_args[:2], *analysis_args[2:], *link_args[2:]]
    assert split_link_options(options) == (analysis_args, link_args)
    subprocess.run(
        [
            "bash",
            "-c",
            VCS_LIB_SH,
            "vcs_lib.sh",
            "main",
            "-f",
            "filelist.f",
            "-top",
            "tb_top",
            "-o",
            "simv",
            "--ntb",
            "--",
            *options,
        ],
        cwd=tmp_path,
        check=True,
    )
    analysis = (tmp_path / "vlogan.args").read_text().splitlines()
    link = (tmp_path / "vcs.args").read_text().splitlines()
    assert analysis[-(len(analysis_args) + 2) :] == [*analysis_args, "-f", "filelist.f"]
    assert link[-len(link_args) :] == link_args
    assert not set(link_args).intersection(analysis)
    assert not set(analysis_args).intersection(link)


def test_vcs_unified_build_key_changes_with_ntb_opts(tmp_path, capsys, monkeypatch) -> None:
    _project(tmp_path, '"pkgs": {"tb": {"path": "tb"}}, "use": [use("tb")]')
    _pkg(tmp_path, "tb", files='{"top": ["src.sv"]}')
    config = tmp_path / "solouvm.conf.py"
    vcs_config = config.read_text().replace('"fake"', '"vcs"')
    monkeypatch.setattr("solouvm.pipeline.detect_sim_version", lambda *args: "VCS-TEST")
    keys = []
    for ntb_opts in ("-ntb_opts uvm-1.2", "-ntb_opts uvm-1.1d", ""):
        config.write_text(
            vcs_config + f'CFG["simulators"][0]["overrides"] = {{"ntb_opts": {ntb_opts!r}}}\n'
        )
        keys.append(_run(tmp_path, capsys, "gen")["builds"]["default"])
    assert len(set(keys)) == 3


def test_library_history_pruning_and_plan_validation(tmp_path, capsys) -> None:
    from solouvm.history import prune_history

    _library_project(tmp_path)
    first = _run(tmp_path, capsys, "regress", "-j2")
    run_id = first["run_id"]
    plan_path = tmp_path / ".solouvm/runs" / run_id / "plan.json"
    plan_data = json.loads(plan_path.read_text())
    plan = read_plan(plan_path)
    old = {"lib_builds": plan.lib_builds}
    initial_alpha = _library_dir(tmp_path, old, "alpha")
    beta = _library_dir(tmp_path, old, "beta")
    invalid_path = tmp_path / "bad-plan.json"
    plan_data["lib_builds"]["default"]["alpha"] = "../escape"
    _write(invalid_path, json.dumps(plan_data))
    with pytest.raises(ConfigError, match="invalid library key"):
        read_plan(invalid_path)
    _run(tmp_path, capsys, "clean", "--run", run_id)
    assert (initial_alpha / ".ok").exists() and (beta / ".ok").exists()
    _write(tmp_path / "alpha/src.sv", "// changed after cleaning the run")
    second = _run(tmp_path, capsys, "build")
    guard = initial_alpha.with_name(initial_alpha.name + ".guard.lock")
    guard.mkdir()
    assert prune_history(tmp_path, keep=1)["removed_builds"] == []
    guard.rmdir()
    users = initial_alpha / ".users"
    users.mkdir(exist_ok=True)
    lease = users / "consumer"
    lease.touch()
    assert prune_history(tmp_path, keep=1)["removed_builds"] == []
    lease.unlink()
    assert (
        initial_alpha.relative_to(tmp_path / ".solouvm/build").as_posix()
        in (prune_history(tmp_path, keep=1)["removed_builds"])
    )
    assert (beta / ".ok").exists()
    assert (_library_dir(tmp_path, second, "alpha") / ".ok").exists()
    _run(tmp_path, capsys, "clean", "--all")
    assert not (tmp_path / ".solouvm").exists()


@pytest.mark.parametrize("reuse", [False, True])
def test_library_same_key_builds_share_publication(tmp_path, reuse) -> None:
    _library_project(tmp_path)
    conf = tmp_path / "solouvm.conf.py"
    conf.write_text(conf.read_text() + f'CFG["builds"] = {{"default": {{"reuse": {reuse!r}}}}}\n')
    repo = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-m", "solouvm", "-c", str(tmp_path), "--json", "build", "-j2"]
    env = {
        **os.environ,
        "PYTHONPATH": str(repo),
        "SOLOUVM_FAKE_LIB_BARRIER": str(tmp_path / "barrier"),
    }
    processes = [
        subprocess.Popen(
            command,
            cwd=tmp_path,
            env={**env, "SOLOUVM_RUN_ID": run_id},
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for run_id in ("parallel-one", "parallel-two")
    ]
    try:
        events = []
        for process in processes:
            stdout, stderr = process.communicate(timeout=20)
            assert process.returncode == 0, (stdout, stderr)
            events.extend(
                json.loads(line)
                for line in stdout.splitlines()
                if line.startswith("{") and line.endswith("}")
            )
        started_libraries = [
            event["mode"]
            for event in events
            if event.get("event") == "build_start" and event["mode"].startswith("lib/")
        ]
        assert sorted(started_libraries) == ["lib/default/alpha", "lib/default/beta"]
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait()


@pytest.mark.parametrize(
    ("variable", "value", "error"),
    [
        ("SOLOUVM_FAKE_LIB_NO_OUTPUT", "alpha", "BUILD_FAILED"),
        ("SOLOUVM_TIMEOUT_IMPL", "unknown-test-value", "PROVIDER_FAILED"),
    ],
)
def test_library_failure_codes_for_missing_output_and_environment(
    tmp_path,
    capsys,
    monkeypatch,
    variable,
    value,
    error,
) -> None:
    _library_project(tmp_path, dependent=True)
    generated = _run(tmp_path, capsys, "gen")
    monkeypatch.setenv(variable, value)
    failure = _run(tmp_path, capsys, "build", code=2)
    assert failure["code"] == error
    assert "alpha" in failure["message"] and failure["file"].endswith("build.log")
    main_dir = tmp_path / build_path("default", "fake", generated["builds"]["default"])
    assert not (main_dir / "job.facts").exists()


@pytest.mark.parametrize("origin", ["global", "mode", "pkg"])
def test_pkg_root_incdir_ignores_generated_files(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    origin: str,
) -> None:
    extra = {
        "global": ', "incdirs": ["."]',
        "mode": ', "builds": {"default": {"incdirs": ["."]}}',
        "pkg": "",
    }[origin]
    _project(tmp_path, f'"pkgs": {{"project": {{"path": "."}}}}, "use": [use("project")]{extra}')
    _write(
        tmp_path / "filelist.py",
        ('INCDIRS = ["."]\n' if origin == "pkg" else "") + 'FILES = ["src.sv"]\n',
    )
    _write(tmp_path / "src.sv")
    first = _run(tmp_path, capsys, "gen")["builds"]
    for directory in (".solouvm", ".git", ".svn", "__pycache__"):
        _write(tmp_path / directory / "generated", "changed")
    assert _run(tmp_path, capsys, "gen")["builds"] == first
    _write(tmp_path / "include/header.svh", "// real input")
    assert _run(tmp_path, capsys, "gen")["builds"] != first


@pytest.mark.parametrize(
    "explicit", ['"defines": ["FOO=2"]', '"builds": {"default": {"defines": ["FOO=2"]}}']
)
def test_pkg_explicit_define_wins(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    explicit: str,
) -> None:
    _project(tmp_path, f'"pkgs": {{"rtl": {{"path": "rtl"}}}}, "use": [use("rtl")], {explicit}')
    _pkg(tmp_path, "rtl", metadata='DEFINES = ["FOO=1", "KEEP=1"]\n')
    key = _run(tmp_path, capsys, "gen")["builds"]["default"]
    dotf = tmp_path / build_path("default", "fake", key) / "filelist.f"
    assert [line for line in dotf.read_text().splitlines() if line.startswith("+define+")] == [
        "+define+KEEP=1",
        "+define+FOO=2",
    ]
    _pkg(tmp_path, "rtl", metadata='DEFINES = ["FOO=3", "KEEP=1"]\n')
    assert _run(tmp_path, capsys, "gen")["builds"]["default"] == key


def test_pkg_git_list_sync_and_auto_fetch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _project(
        tmp_path,
        """"pkgs": {
        "vip": {"git": "example/vip", "ref": "stable", "subdir": "src"},
        "extra": {"git": "example/extra", "subdir": "src"},
    }, "use": [use("vip")], "default_simulator": "fake",
        "simulators": [{"name": "fake", "builtin": "fake"},
                       {"name": "other", "builtin": "fake", "use": [use("extra")]}]""",
    )
    fetched = []

    def clone(name: str, url: str, ref: str | None, checkout: Path) -> str:
        fetched.append((name, url, ref))
        _pkg(checkout, "src")
        return "test-commit"

    monkeypatch.setattr("solouvm.packages._clone_package_repo", clone)
    rows = _run(tmp_path, capsys, "pkg", "list")["packages"]
    assert [(row["name"], row["source_kind"], row["error"]) for row in rows] == [
        ("vip", "git", "not fetched"),
    ]
    assert [row["name"] for row in _run(tmp_path, capsys, "pkg", "list", "--all")["packages"]] == [
        "vip",
        "extra",
    ]
    assert "pkg sync vip" in _run(tmp_path, capsys, "build", "--dry-run", code=2)["hint"]
    assert fetched == []
    assert _run(tmp_path, capsys, "pkg", "sync", "vip")["resolved_order"] == ["vip"]
    assert fetched == [("vip", "example/vip", "stable")]
    assert _run(tmp_path, capsys, "pkg", "list")["packages"][0]["filelist_ok"]
    assert _run(tmp_path, capsys, "pkg", "sync", "vip")["packages"][0]["status"] == "cached"
    manifest = _run(tmp_path, capsys, "gen", "--sim", "other")["manifest"]
    assert fetched[-1] == ("extra", "example/extra", None)
    assert ".solouvm/packages/extra/src/src.sv" in manifest
    updated = _run(tmp_path, capsys, "pkg", "update", "--all")
    assert updated["simulator_orders"] == {"fake": ["vip"], "other": ["extra"]}
    assert [row["status"] for row in updated["packages"]] == ["updated", "updated"]


@pytest.mark.parametrize("workdir", ["~", "~/work's tree", "~/work's tree/new", "work's tree"])
def test_pkg_b_root_expands_remote_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    workdir: str,
) -> None:
    _project(tmp_path, '"use": []')
    home = tmp_path / "remote home"
    (home / "work's tree").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))

    class RemoteTransport:
        def exec_output(self, argv, *, cwd, check):
            proc = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=check)
            return proc.returncode, proc.stdout

    config = load_config(tmp_path)
    transport = RemoteTransport()
    transport.workdir = workdir
    provider = replace(get_provider(config), transport=transport)
    assert _b_root(config, provider) == str(home.resolve() / workdir.removeprefix("~").lstrip("/"))


def test_pkg_dotf_symlink_uses_target_parent(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _project(tmp_path, '"pkgs": {"rtl": {"dotf": "rtl/root.f"}}, "use": [use("rtl")]')
    _write(tmp_path / "rtl/root.f", "-F link.f\n")
    _write(tmp_path / "rtl/nested/real.f", "src.sv\n")
    _write(tmp_path / "rtl/nested/src.sv")
    (tmp_path / "rtl/link.f").symlink_to("nested/real.f")
    key = _run(tmp_path, capsys, "gen")["builds"]["default"]
    dotf = tmp_path / build_path("default", "fake", key) / "filelist.f"
    assert dotf.read_text() == "../../../../../rtl/nested/src.sv\n"


def test_pkg_compile_key_covers_tool_options_and_adjacent_headers(tmp_path: Path) -> None:
    _project(tmp_path, '"pkgs": {"rtl": {"path": "rtl"}}, "use": [use("rtl")]')
    _pkg(tmp_path, "rtl")
    _write(tmp_path / "rtl/src.sv", '`include "adjacent.svh"\n')
    _write(tmp_path / "rtl/adjacent.svh", "// baseline")
    config = load_config(tmp_path)
    backend = config.profile.backend

    def key(view=config, tool=backend, abi="test-abi") -> str:
        return compute_build_keys(
            config=view,
            files=package_files(view),
            backend=tool,
            modes=["default"],
            run_id="test",
            save_cache=False,
            sim_version="FAKE-SIM 1.0",
            tool_abi=abi,
        ).keys["default"]

    baseline = key()
    assert key(replace(config, top="another_top")) != baseline
    assert (
        key(replace(config, builds={"default": replace(config.builds["default"], coverage=True)}))
        != baseline
    )
    assert key(tool=replace(backend, build=backend.build + " +compile")) != baseline
    assert key(tool=replace(backend, cov_build="+coverage")) != baseline
    assert key(abi="other-abi") != baseline
    _write(tmp_path / "rtl/adjacent.svh", "// changed")
    assert key() != baseline
    _write(tmp_path / "rtl/adjacent.svh", "// baseline")
    _write(tmp_path / "rtl/filelist.py", 'FILES = ["src.sv"]\nOPTIONS = ["-timescale 1ns/1ps"]\n')
    assert key() != baseline


def test_inline_pkg_external_env_files_validate_gen_and_check(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "project"
    mirror = tmp_path / "ext_uvm"
    _write(mirror / "src/uvm_pkg.sv", "package uvm_pkg; endpackage\n")
    _write(mirror / "src/inc/macros.svh", "`define UVM_OK 1\n")
    _write(mirror / "cells.v", "module cell; endmodule\n")
    assert not (mirror / "filelist.py").exists()

    monkeypatch.setenv("EXT_UVM", str(mirror))
    _project(
        root,
        """"pkgs": {
        "uvm": {
            "path": "$EXT_UVM",
            "b_path": "/farm/uvm",
            "kind": "uvm",
            "files": ["-v cells.v", "src/uvm_pkg.sv"],
            "incdirs": ["src/inc"],
            "defines": ["UVM_NO_DPI"],
            "options": ["-timescale 1ns/1ps"],
        },
    }, "use": [use("uvm", priority=10)]""",
    )

    assert _run(root, capsys, "validate")["valid"]
    listed = _run(root, capsys, "files")
    assert listed["sources"][0]["files"] == 1
    assert listed["sources"][0]["incdirs"] == 1
    assert listed["sources"][0]["defines"] == 1
    assert listed["sources"][0]["libs"] == 1
    assert listed["entries"][0]["path"] == "/farm/uvm/src/uvm_pkg.sv"
    assert listed["entries"][0]["origin"].endswith("solouvm.conf.py")

    generated = _run(root, capsys, "gen", "--case", "smoke", "--seeds", "1")
    key = generated["builds"]["default"]
    dotf_lines = (root / build_path("default", "fake", key) / "filelist.f").read_text().splitlines()
    assert dotf_lines == [
        "+define+UVM_NO_DPI",
        "+incdir+/farm/uvm/src/inc",
        "-v /farm/uvm/cells.v",
        "/farm/uvm/src/uvm_pkg.sv",
    ]
    assert (
        "-timescale 1ns/1ps"
        in (root / ".solouvm/runs" / generated["run_id"] / "run.mk").read_text()
    )

    config = load_config(root)
    files = package_files(config)
    provider = get_provider(config)
    for local, prefix in ((True, str(mirror)), (False, "/farm/uvm")):
        dotf, count = generate_check_dotf(
            config=config, files=files, provider=provider, expand_local=local
        )
        text = dotf.read_text()
        assert count == 2
        assert f"-v {prefix}/cells.v" in text and f"{prefix}/src/uvm_pkg.sv" in text

    _write(root / "solouvm.local.py", 'LOCAL = {"pkgs": {"uvm": {"files": ["src/uvm_pkg.sv"]}}}\n')
    local_listed = _run(root, capsys, "files")
    assert local_listed["entries"][0]["origin"].endswith("solouvm.local.py")


def test_inline_pkg_compile_key_covers_name_relpath_content_and_metadata(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "checkout"
    mirror = tmp_path / "mirror"
    _write(mirror / "src.sv", "// v1\n")
    _write(mirror / "sub/src.sv", "// v1\n")
    _write(mirror / "inc/hdr.svh", "// h1\n")
    monkeypatch.setenv("LOCAL_EXT", str(mirror))

    def declare(target_root: Path, pkg_name: str = "rtl", **overrides: object) -> None:
        decl = {
            "path": "$LOCAL_EXT",
            "b_path": "/farm/a",
            "files": ["src.sv"],
            "incdirs": ["inc"],
            "defines": ["FLAG=1"],
            "options": ["-timescale 1ns/1ps"],
            **overrides,
        }
        _project(target_root, f'"pkgs": {{{pkg_name!r}: {decl!r}}}, "use": [use({pkg_name!r})]')

    declare(root)
    baseline = _compile_key(root)
    assert _compile_key(root) == baseline

    moved = tmp_path / "moved"
    shutil.copytree(root, moved, ignore=shutil.ignore_patterns(".solouvm"))
    assert _compile_key(moved) == baseline

    _write(mirror / "src.sv", "// v2\n")
    assert _compile_key(root) != baseline
    _write(mirror / "src.sv", "// v1\n")

    _write(mirror / "inc/hdr.svh", "// h2\n")
    assert _compile_key(root) != baseline
    _write(mirror / "inc/hdr.svh", "// h1\n")

    for change in (
        {"files": ["sub/src.sv"]},
        {"b_path": "/farm/b"},
        {"defines": ["FLAG=2"]},
        {"incdirs": ["."]},
        {"options": ["-timescale 10ns/1ns"]},
    ):
        declare(root, **change)
        assert _compile_key(root) != baseline

    declare(root, pkg_name="vip")
    assert _compile_key(root) != baseline


def test_inline_pkg_mutual_exclusion_and_validation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _project(tmp_path, '"pkgs": {"rtl": {"path": "rtl", "defines": ["X=1"]}}, "use": [use("rtl")]')
    _pkg(tmp_path, "rtl")
    with pytest.raises(ConfigError, match=r"conflicts with existing filelist\.py") as exc:
        load_config(tmp_path)
    assert exc.value.code == "CFG_INVALID"

    (tmp_path / "rtl/filelist.py").unlink()
    assert _run(tmp_path, capsys, "files")["sources"][0]["defines"] == 1
    row = _run(tmp_path, capsys, "pkg", "list")["packages"][0]
    assert row["exists"] and row["filelist_ok"] and row["error"] is None

    _project(tmp_path, '"pkgs": {"rtl": {"path": "rtl"}}, "use": [use("rtl")]')
    assert _run(tmp_path, capsys, "files", code=2)["code"] == "FILES_MISSING"

    _project(
        tmp_path,
        '"pkgs": {"vip": {"git": "example/vip", "files": ["src.sv"]}}, "use": [use("vip")]',
    )
    _write(tmp_path / ".solouvm/packages/vip/src.sv", "// git src\n")
    assert _run(tmp_path, capsys, "files")["entries"][0]["pkg_path"] == "src.sv"
    assert _run(tmp_path, capsys, "pkg", "list")["packages"][0]["filelist_ok"]
    _pkg(tmp_path, ".solouvm/packages/vip")
    git_conflict = _run(tmp_path, capsys, "files", code=2)
    assert (
        git_conflict["code"] == "CFG_INVALID"
        and "conflicts with existing filelist.py" in git_conflict["message"]
    )
    row = _run(tmp_path, capsys, "pkg", "list")["packages"][0]
    assert not row["filelist_ok"] and "conflicts with existing filelist.py" in row["error"]

    for decl, expected in (
        ({"path": "rtl", "files": "src.sv"}, "expected a list of strings"),
        ({"path": "rtl", "files": {"rtl": ["src.sv"]}}, "expected a list of strings"),
        ({"path": "rtl", "files": lambda: ["src.sv"]}, "expected a list of strings"),
        ({"path": "rtl", "incdirs": [1]}, "expected a list of strings"),
        ({"dotf": "rtl/a.f", "files": ["src.sv"]}, "unsupported field(s) for dotf: files"),
        ({"path": "/tmp/nonexistent_ext_dir", "b_path": "/$EXT", "files": ["src.sv"]}, "literal"),
    ):
        _write(
            tmp_path / "solouvm.conf.py",
            (
                'CFG = {"top": "tb_top", "simulators": [{"name": "fake", "builtin": "fake"}], '
                f'"pkgs": {{"bad": {decl!r}}}, "use": [use("bad")]}}\n'
            )
            if not callable(decl.get("files"))
            else (
                'CFG = {"top": "tb_top", "simulators": [{"name": "fake", "builtin": "fake"}], '
                '"pkgs": {"bad": {"path": "rtl", "files": lambda: ["src.sv"]}}, "use": [use("bad")]}\n'  # noqa: E501  # fixture config literal
            ),
        )
        with pytest.raises(
            ConfigError, match=expected.replace("(", r"\(").replace(")", r"\)")
        ) as err:
            load_config(tmp_path)
        assert err.value.code == "CFG_INVALID"


@pytest.mark.parametrize(
    "raw", ["/tmp/external.sv", "$IP_ROOT/x.sv", "~/x.sv", "../outside.sv", "link.sv", "-y vendor"]
)
def test_inline_pkg_rejects_invalid_paths_and_duplicates(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    raw: str,
) -> None:
    _write(tmp_path / "outside.sv")
    _write(tmp_path / "one/src.sv")
    (tmp_path / "one/link.sv").symlink_to("../outside.sv")
    _project(
        tmp_path, f'"pkgs": {{"one": {{"path": "one", "files": [{raw!r}]}}}}, "use": [use("one")]'
    )
    error = _run(tmp_path, capsys, "files", "--show-excluded", code=2)
    assert error["code"] == "CFG_INVALID"
    assert error["file"].endswith("solouvm.conf.py")

    (tmp_path / "one/link.sv").unlink()
    _pkg(tmp_path, "two")
    os.link(tmp_path / "two/src.sv", tmp_path / "one/dup.sv")
    _project(
        tmp_path,
        '"pkgs": {"one": {"path": "one", "files": ["dup.sv"]}, "two": {"path": "two"}}, '
        '"use": [use("one"), use("two")]',
    )
    dup = _run(tmp_path, capsys, "files", "--show-excluded", code=2)
    assert dup["code"] == "CFG_INVALID" and "excluded:duplicate" in dup["message"]

    (tmp_path / "one/dup.sv").unlink()
    _write(tmp_path / "one/sub/list.f", "sub/more.sv\n")
    _write(tmp_path / "one/sub/more.sv", "// from -f\n")
    _project(
        tmp_path,
        '"pkgs": {"one": {"path": "one", "files": ["*.sv", "-f sub/list.f"]}}, "use": [use("one")]',
    )
    assert [row["pkg_path"] for row in _run(tmp_path, capsys, "files")["entries"]] == [
        "src.sv",
        "sub/more.sv",
    ]


def test_questa_native_inputs_includes_modelsim_ini_and_custom_run_modelsimini(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import hashlib

    def make_project(root: Path, overrides: str = "") -> None:
        sim_entry = '{"name": "questa", "builtin": "questa"'
        if overrides:
            sim_entry += f', "overrides": {overrides}'
        sim_entry += "}"
        _write(
            root / "solouvm.conf.py",
            (
                f'CFG = {{"top": "tb_top", "simulators": [{sim_entry}], '
                '"builds": {"default": {"incremental": True}}, '
                '"pkgs": {"uvm": {"path": "uvm"}, "tb": {"path": "tb"}}, '
                '"use": [use("uvm", lib="uvm12"), use("tb")]}\n'
            ),
        )
        _write(root / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke")]\n')
        _pkg(root, "uvm")
        _pkg(root, "tb", files='{"top": ["src.sv"]}')

    # 1) native-inputs must include solouvm-modelsim.ini for both library and main units.
    proj_default = tmp_path / "default_questa"
    make_project(proj_default)
    generated = _run(proj_default, capsys, "gen")
    run_path = proj_default / ".solouvm/runs" / generated["run_id"]
    lib_key = generated["lib_builds"]["default"]["uvm12"]
    main_key = generated["builds"]["default"]
    lib_ini_rel = f"{lib_build_path('uvm12', 'default', 'questa', lib_key)}/solouvm-modelsim.ini"
    main_ini_rel = f"{build_path('default', 'questa', main_key)}/solouvm-modelsim.ini"
    lib_digest = hashlib.sha1((proj_default / lib_ini_rel).read_bytes()).hexdigest()
    main_digest = hashlib.sha1((proj_default / main_ini_rel).read_bytes()).hexdigest()
    assert f"{lib_digest}\t{lib_ini_rel}\n" in (
        run_path / "native-inputs/default/lib-uvm12"
    ).read_text(encoding="utf-8")
    assert f"{main_digest}\t{main_ini_rel}\n" in (
        run_path / "native-inputs/default/main"
    ).read_text(encoding="utf-8")

    # 2) Custom qrun/vsim overrides.run automatically gets -modelsimini appended.
    for name, override_run in [
        ("custom_qrun", "qrun -64 -c -simulate -outdir {build_dir}/qrun.out -o {simv_name}"),
        ("custom_vsim", "vsim -c {simv_name}"),
    ]:
        proj = tmp_path / name
        make_project(proj, overrides=f'{{"run": {override_run!r}}}')
        res = _run(proj, capsys, "gen")
        mk = (proj / ".solouvm/runs" / res["run_id"] / "run.mk").read_text(encoding="utf-8")
        main_dir = proj.resolve() / build_path("default", "questa", res["builds"]["default"])
        assert f"-modelsimini {main_dir / 'solouvm-modelsim.ini'}" in mk

    # 3) Non-qrun/vsim custom overrides.run without -modelsimini raises CFG_INVALID.
    proj_bad = tmp_path / "custom_bad"
    make_project(proj_bad, overrides='{"run": "bash custom_runner.sh {simv_name}"}')
    err = _run(proj_bad, capsys, "gen", code=2)
    assert err["code"] == "CFG_INVALID"
    assert "-modelsimini" in err["message"]

    # 4) Custom wrapper that explicitly passes -modelsimini is accepted.
    proj_explicit = tmp_path / "custom_explicit"
    make_project(
        proj_explicit,
        overrides='{"run": "bash custom_runner.sh -modelsimini {build_dir}/solouvm-modelsim.ini"}',
    )
    res_explicit = _run(proj_explicit, capsys, "gen")
    mk_explicit = (proj_explicit / ".solouvm/runs" / res_explicit["run_id"] / "run.mk").read_text(
        encoding="utf-8"
    )
    assert "-modelsimini" in mk_explicit
    assert "solouvm-modelsim.ini" in mk_explicit


def test_vcs_uvm_lib_rebuilds_once_on_native_rebuild(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solouvm.gen.scripts import LIB_JOB_SH, VCS_LIB_SH

    uvm_calls = tmp_path / "uvm_vlogan.log"
    vlogan = tmp_path / "bin" / "vlogan"
    _write(
        vlogan,
        f"""#!/usr/bin/env bash
set -eu
for arg in "$@"; do
    if [ "$arg" = uvm ]; then
        printf 'uvm\\n' >> {shlex.quote(str(uvm_calls))}
        mkdir -p compiled
        printf 'built\\n' > compiled/marker
        exit 0
    fi
done
""",
    )
    vlogan.chmod(0o755)
    vcs = tmp_path / "bin" / "vcs"
    _write(vcs, "#!/usr/bin/env bash\nexit 0\n")
    vcs.chmod(0o755)
    monkeypatch.setenv("PATH", f"{vlogan.parent}{os.pathsep}{os.environ['PATH']}")

    work = tmp_path / "main"
    uvm_root = tmp_path / "uvm_cache"
    _write(work / "synopsys_sim.setup", f"uvm : {uvm_root}/.work/compiled\n")
    _write(work / "filelist.f", "")
    cmd = [
        "bash",
        "-c",
        VCS_LIB_SH,
        "vcs_lib.sh",
        "main",
        "-f",
        "filelist.f",
        "-top",
        "tb_top",
        "-o",
        "simv",
        "--ntb",
        "-ntb_opts",
        "uvm-1.2",
        "--",
    ]

    # 1) Cold build compiles UVM once.
    subprocess.run(cmd, cwd=work, check=True)
    assert uvm_calls.read_text(encoding="utf-8").splitlines() == ["uvm"]
    assert (uvm_root / ".ok").is_file()

    # 2) Normal run hits UVM cache without recompiling.
    subprocess.run(cmd, cwd=work, check=True)
    assert uvm_calls.read_text(encoding="utf-8").splitlines() == ["uvm"]

    # 3) SOLOUVM_NATIVE_REBUILD=1 wipes stale UVM work and rebuilds it.
    stale = uvm_root / ".work" / "compiled" / "stale"
    stale.write_text("stale\n", encoding="utf-8")
    env_rebuild = {**os.environ, "SOLOUVM_NATIVE_REBUILD": "1"}
    env_rebuild.pop("SOLOUVM_UVM_REBUILD_MARKER", None)
    subprocess.run(cmd, cwd=work, env=env_rebuild, check=True)
    assert uvm_calls.read_text(encoding="utf-8").splitlines() == ["uvm", "uvm"]
    assert not stale.exists()

    # 4) Shared SOLOUVM_UVM_REBUILD_MARKER rebuilds UVM once across parallel/subsequent units.
    marker = tmp_path / "run_rebuilt" / ".uvm"
    env_marked = {
        **os.environ,
        "SOLOUVM_NATIVE_REBUILD": "1",
        "SOLOUVM_UVM_REBUILD_MARKER": str(marker),
    }
    subprocess.run(cmd, cwd=work, env=env_marked, check=True)
    assert marker.is_file()
    assert uvm_calls.read_text(encoding="utf-8").splitlines() == ["uvm", "uvm", "uvm"]
    subprocess.run(cmd, cwd=work, env=env_marked, check=True)
    assert uvm_calls.read_text(encoding="utf-8").splitlines() == ["uvm", "uvm", "uvm"]

    # 5) LIB_JOB_SH exports SOLOUVM_NATIVE_REBUILD=1 on --rebuild even for pure reuse (no revision).
    proj = tmp_path / "libjob_proj"
    mode_dir = proj / ".solouvm/build/default/vcs/key1"
    mode_dir.mkdir(parents=True)
    env_dump = tmp_path / "libjob_env.txt"
    wrapper = tmp_path / "lib_job.sh"
    _write(wrapper, LIB_JOB_SH)
    subprocess.run(
        [
            "bash",
            str(wrapper),
            "main",
            "--rebuild",
            "--reuse",
            "none",
            "",
            ".solouvm/runs/r1/build-reuse-default/main",
            "",
            str(proj.resolve()),
            "0",
            ".solouvm/build/default/vcs/key1",
            "30",
            "--",
            "bash",
            "-c",
            (
                'printf "%s|%s\\n" "$SOLOUVM_NATIVE_REBUILD" "$SOLOUVM_UVM_REBUILD_MARKER" '
                f"> {shlex.quote(str(env_dump))}"
            ),
        ],
        cwd=proj,
        check=True,
    )
    rebuilt_flag, exported_marker = env_dump.read_text(encoding="utf-8").strip().split("|", 1)
    assert rebuilt_flag == "1"
    assert exported_marker == f"{proj.resolve()}/.solouvm/runs/r1/build-reuse-default/.rebuilt/.uvm"
