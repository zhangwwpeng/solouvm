"""Unified package declarations, resolution, and diagnostic CLI coverage."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from solouvm import __version__
from solouvm.buildkey import compute_build_keys
from solouvm.check.faketop import run_faketop
from solouvm.check.incremental import (
    _write_incremental_dotf,
    plan_rtl_incremental,
    run_incremental_rtl,
)
from solouvm.check.slang import generate_check_dotf
from solouvm.cli import main
from solouvm.config import load_config
from solouvm.errors import ConfigError
from solouvm.gen.pkg import check_external_packages, package_files, package_options
from solouvm.model import Plan
from solouvm.paths import build_path, root_build_key
from solouvm.pipeline import _b_root, _build_ready, gen
from solouvm.providers import get_provider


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
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    right: str,
    message: str,
) -> None:
    deps = '"two"' if right else '"unknown"'
    _project(
        tmp_path,
        '"pkgs": {"one": {"path": "one"}, "two": {"path": "two"}}, "use": [use("one"), use("two")]',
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


@pytest.mark.parametrize(
    ("layer", "where", "b_root", "external"),
    [
        ("faketop", "local", "", "../../../../external mirror"),
        ("incremental", "local", "", "../../../../external mirror"),
        ("faketop", "remote", "/farm/project", "../../../../shared pkg"),
        ("incremental", "remote", "/farm/project", "../../../../shared pkg"),
        ("faketop", "remote", "", "/farm/shared pkg"),
        ("incremental", "remote", "", "/farm/shared pkg"),
    ],
)
def test_pkg_root_options_in_check(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    layer: str,
    where: str,
    b_root: str,
    external: str,
) -> None:
    root = _pkg_root_project(tmp_path)
    config = load_config(root)
    backend = config.profile.backend
    provider = get_provider(config)

    class RemoteTransport:
        host = "stub"

        def exec_output(self, argv, *, check, cwd=None):
            if argv == ["pwd", "-P"]:
                return (0, b_root) if b_root else (1, "")
            assert argv[-1] == "/farm/shared pkg"
            return 0, ""

    if where == "remote":
        provider = replace(provider, transport=RemoteTransport())

    commands = []

    def check_job(*, cmd_tokens, check_rel, **kwargs):
        assert check_rel == ".solouvm/check/fake"
        commands.append(cmd_tokens)
        return 0, "", 0.0

    if layer == "faketop":
        monkeypatch.setattr("solouvm.check.faketop.run_check_job", check_job)
        run_check = run_faketop
    else:
        backend = replace(backend, builtin="vcs")
        monkeypatch.setattr("solouvm.check.incremental.run_check_job", check_job)
        run_check = run_incremental_rtl
        if where == "remote" and not b_root:
            _write(root / ".solouvm/check/fake/fast_state.json", "{}")

    result = run_check(
        config=config,
        files=package_files(config),
        backend=backend,
        provider=provider,
        where=where,
    )
    assert result.ok and not result.skipped
    if layer == "incremental" and where == "remote" and not b_root:
        assert result.full_fallback
        assert not (root / ".solouvm/check/fake/fast_state.json").exists()
    (command,) = commands
    offset = command.index("-CFLAGS")
    assert command[offset : offset + 8] == [
        "-CFLAGS",
        "-I../../../local pkg/src",
        "../../../local pkg/dpi/x.cc",
        "+OTHER={other}",
        "+SHELL=${pkg_root}",
        "+BRACES={{pkg_root}}",
        "-ntb_incdir",
        f"{external}/include",
    ]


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
        rtl = _write_incremental_dotf(
            config=config,
            files=package_files(config, files, local=local),
            files_to_compile=[str(mirror / "src.sv")],
            expand_local=local,
        ).read_text()
        assert f"{external}/src.sv" in rtl and f"-v {external}/cells.v" in rtl
        assert "grouped/src.sv" not in rtl


@pytest.mark.parametrize("entry", ["src.sv", "-v src.sv"])
def test_pkg_flat_filelist_runs_faketop(tmp_path: Path, entry: str) -> None:
    _project(tmp_path, '"pkgs": {"first": {"path": "first"}}, "use": [use("first")]')
    _pkg(tmp_path, "first", files=repr([entry]))
    config = load_config(tmp_path)
    files = package_files(config)
    backend = config.profile.backend
    provider = get_provider(config)
    result = run_faketop(
        config=config,
        files=files,
        backend=backend,
        provider=provider,
        where="local",
    )
    assert result.ok and not result.skipped
    assert "first/src.sv" in (tmp_path / ".solouvm/check/fake/filelist.tb.f").read_text()
    assert plan_rtl_incremental(config, files, backend, provider).files_to_compile == [
        "first/src.sv"
    ]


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
    checked = _run(root, capsys, "check", "--where", "local", "--slang-only")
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
    error = _run(root, capsys, "doctor", code=2)
    assert error["code"] == "CFG_INVALID" and "unreadable on A" in error["message"]


def test_pkg_cli_rejects_library_request(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _project(tmp_path, '"pkgs": {"rtl": {"path": "rtl"}}, "use": [use("rtl", lib=True)]')
    _pkg(tmp_path, "rtl")
    error = _run(tmp_path, capsys, "gen", code=2)
    assert error["code"] == "CFG_INVALID" and "libraries are not enabled" in error["message"]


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


def test_pkg_incremental_expands_local_environment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _project(
        tmp_path,
        """"pkgs": {"rtl": {"path": "rtl"}}, "use": [use("rtl")],
        "defines": ["FOO=$PKG_DEFINE"], "incdirs": ["$PKG_INCLUDE"],
        "builds": {"default": {"defines": ["MODE=$PKG_DEFINE"], "incdirs": ["$PKG_MODE_INCLUDE"]}}""",  # noqa: E501  # fixture config literal
    )
    _pkg(tmp_path, "rtl")
    monkeypatch.setenv("PKG_DEFINE", "3")
    monkeypatch.setenv("PKG_INCLUDE", "global_include")
    monkeypatch.setenv("PKG_MODE_INCLUDE", "mode_include")
    config = load_config(tmp_path)
    for local in (True, False):
        dotf = _write_incremental_dotf(
            config=config,
            files=package_files(config, local=local),
            files_to_compile=["rtl/src.sv"],
            expand_local=local,
        ).read_text()
        if local:
            assert "+define+FOO=3\n+define+MODE=3\n" in dotf
            assert "+incdir+../../../global_include\n+incdir+../../../mode_include\n" in dotf
        else:
            assert "+define+FOO=$PKG_DEFINE\n+define+MODE=$PKG_DEFINE\n" in dotf
            assert "+incdir+$PKG_INCLUDE\n+incdir+$PKG_MODE_INCLUDE\n" in dotf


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
