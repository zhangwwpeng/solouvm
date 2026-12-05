"""Filelist ordering, build reuse and retired syntax in the unified model."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from solouvm.cli import main

BUILD_PREFIX = "../../../../../"


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _project(root: Path, **overrides: object) -> None:
    config = {
        "simulators": [{"name": "fake", "builtin": "fake"}],
        "top": "tb_top",
        **overrides,
    }
    _write(root / "solouvm.conf.py", f"CFG = {config!r}\n")
    _write(root / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke", seeds=[1])]\n')


def _command(
    root: Path,
    capsys: pytest.CaptureFixture[str],
    *args: str,
) -> tuple[int, dict, list[dict]]:
    code = main(["-c", str(root), "--json", *args])
    stdout = capsys.readouterr().out.lstrip()
    decoder = json.JSONDecoder()
    records = []
    while stdout:
        record, end = decoder.raw_decode(stdout)
        records.append(record)
        stdout = stdout[end:].lstrip()
    assert records
    assert all("event" in event for event in records[:-1])
    return code, records[-1], records[:-1]


def _success(root: Path, capsys: pytest.CaptureFixture[str], *args: str) -> dict:
    code, envelope, _ = _command(root, capsys, *args)
    assert code == 0, envelope
    assert envelope["ok"] is True
    return envelope["data"]


def _build_dir(root: Path, key: str) -> Path:
    return root / ".solouvm" / "build" / "default" / "fake" / key


@pytest.mark.parametrize(
    ("spec", "entries", "golden"),
    [
        pytest.param(
            ["rtl/z.sv", "rtl/a.sv", "tb/tb_top.sv"],
            [("rtl", "rtl/z.sv"), ("rtl", "rtl/a.sv"), ("rtl", "tb/tb_top.sv")],
            {
                "filelist.f": "+define+COMMON\n{base}rtl/z.sv\n{base}rtl/a.sv\n{base}tb/tb_top.sv\n",  # noqa: E501  # fixture filelist literal
                "filelist.rtl.f": "+define+COMMON\n{base}rtl/z.sv\n{base}rtl/a.sv\n{base}tb/tb_top.sv\n",  # noqa: E501  # fixture filelist literal
                "filelist.tb.f": "+define+COMMON\n",
                "filelist.top.f": "+define+COMMON\n",
            },
            id="flat-preserves-list-order",
        ),
        pytest.param(
            {
                "top": ["tb/tb_top.sv"],
                "tb": ["+define+TB_ONLY", "tb/env.sv"],
                "rtl": ["rtl/z.sv", "+incdir+rtl/inc", "rtl/a.sv"],
            },
            [
                ("rtl", "rtl/z.sv"),
                ("rtl", "rtl/a.sv"),
                ("tb", "tb/env.sv"),
                ("top", "tb/tb_top.sv"),
            ],
            {
                "filelist.f": (
                    "+define+TB_ONLY\n+define+COMMON\n+incdir+{base}rtl/inc\n"
                    "{base}rtl/z.sv\n{base}rtl/a.sv\n{base}tb/env.sv\n{base}tb/tb_top.sv\n"
                ),
                "filelist.rtl.f": (
                    "+define+TB_ONLY\n+define+COMMON\n+incdir+{base}rtl/inc\n{base}rtl/z.sv\n{base}rtl/a.sv\n"
                ),
                "filelist.tb.f": "+define+TB_ONLY\n+define+COMMON\n+incdir+{base}rtl/inc\n{base}tb/env.sv\n",  # noqa: E501  # fixture filelist literal
                "filelist.top.f": "+define+TB_ONLY\n+define+COMMON\n+incdir+{base}rtl/inc\n{base}tb/tb_top.sv\n",  # noqa: E501  # fixture filelist literal
            },
            id="grouped-rtl-tb-top",
        ),
        pytest.param(
            {"top": ["tb/tb_top.sv"], "rtl": ["rtl/**/*.sv"]},
            [
                ("rtl", "rtl/a.sv"),
                ("rtl", "rtl/a/alpha.sv"),
                ("rtl", "rtl/z.sv"),
                ("rtl", "rtl/z/alpha.sv"),
                ("top", "tb/tb_top.sv"),
            ],
            {
                "filelist.f": (
                    "+define+COMMON\n{base}rtl/a.sv\n{base}rtl/a/alpha.sv\n"
                    "{base}rtl/z.sv\n{base}rtl/z/alpha.sv\n{base}tb/tb_top.sv\n"
                ),
                "filelist.rtl.f": (
                    "+define+COMMON\n{base}rtl/a.sv\n{base}rtl/a/alpha.sv\n"
                    "{base}rtl/z.sv\n{base}rtl/z/alpha.sv\n"
                ),
                "filelist.tb.f": "+define+COMMON\n",
                "filelist.top.f": "+define+COMMON\n{base}tb/tb_top.sv\n",
            },
            id="recursive-glob-sorts-full-paths",
        ),
    ],
)
def test_single_root_compile_filelist_golden(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    spec: list[str] | dict[str, list[str]],
    entries: list[tuple[str, str]],
    golden: dict[str, str],
) -> None:
    _project(tmp_path, defines=["COMMON"])
    _write(tmp_path / "filelist.py", f"FILES = {spec!r}\n")
    for source in (
        "rtl/z/alpha.sv",
        "rtl/z.sv",
        "rtl/a/alpha.sv",
        "rtl/a.sv",
        "tb/env.sv",
        "tb/tb_top.sv",
    ):
        _write(tmp_path / source, "// test source\n")
    _write(tmp_path / "rtl/inc/defs.svh", "// test header\n")
    listed = _success(tmp_path, capsys, "files")
    assert [
        (row["group"], row["pkg"], row["pkg_path"], row["path"]) for row in listed["entries"]
    ] == [(group, "project", path, f"{BUILD_PREFIX}{path}") for group, path in entries]

    gen = _success(tmp_path, capsys, "gen")
    build = _build_dir(tmp_path, gen["builds"]["default"])
    shared = tmp_path / ".solouvm/gen"
    for directory, prefix in ((shared, ""), (build, BUILD_PREFIX)):
        assert [
            entry
            for entry in gen["manifest"]
            if Path(entry).parent == directory.relative_to(tmp_path) and entry.endswith(".f")
        ] == [f"{directory.relative_to(tmp_path).as_posix()}/{name}" for name in sorted(golden)]
        assert {path.name: path.read_bytes() for path in directory.glob("*.f")} == {
            name: text.format(base=prefix).encode("utf-8") for name, text in golden.items()
        }


@pytest.mark.parametrize(
    ("declaration", "priorities", "expected"),
    [
        pytest.param(
            ["zeta", "alpha"],
            {"zeta": 80, "alpha": 20},
            [("alpha", 20), ("zeta", 80)],
            id="different-priorities",
        ),
        pytest.param(
            ["zeta", "alpha"],
            {"zeta": 30, "alpha": 30},
            [("zeta", 30), ("alpha", 30)],
            id="tie-declared-zeta-first",
        ),
        pytest.param(
            ["alpha", "zeta"],
            {"zeta": 30, "alpha": 30},
            [("alpha", 30), ("zeta", 30)],
            id="tie-reversed-declaration",
        ),
        pytest.param(
            ["zeta", "defaulted", "alpha"],
            {"zeta": 120, "alpha": 80},
            [("alpha", 80), ("defaulted", 100), ("zeta", 120)],
            id="omitted-priority",
        ),
    ],
)
def test_multiple_pkg_priority_order(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    declaration: list[str],
    priorities: dict[str, int],
    expected: list[tuple[str, int]],
) -> None:
    _project(tmp_path, pkgs={name: {"path": name} for name in declaration})
    uses = ", ".join(f"use({name!r})" for name in declaration)
    with (tmp_path / "solouvm.conf.py").open("a", encoding="utf-8") as config:
        config.write(f'CFG["use"] = [{uses}]\n')
    for name in declaration:
        priority = f"PRIORITY = {priorities[name]}\n" if name in priorities else ""
        _write(tmp_path / name / "filelist.py", f'{priority}FILES = ["src.sv"]\n')
        _write(tmp_path / name / "src.sv", "// test source\n")

    listed = _success(tmp_path, capsys, "files")
    assert [(source["source"], source["priority"]) for source in listed["sources"]] == [
        (name, priority) for name, priority in expected
    ]
    assert [(entry["path"], entry["priority"]) for entry in listed["entries"]] == [
        (f"{BUILD_PREFIX}{name}/src.sv", priority) for name, priority in expected
    ]
    gen = _success(tmp_path, capsys, "gen")
    build = _build_dir(tmp_path, gen["builds"]["default"])
    assert (build / "filelist.f").read_bytes() == "".join(
        f"{BUILD_PREFIX}{name}/src.sv\n" for name, _ in expected
    ).encode("utf-8")


def test_checkout_copy_preserves_semantic_key_and_rebuilds_at_new_root(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    original = tmp_path / "original"
    _project(original)
    _write(original / "filelist.py", 'FILES = ["rtl/dut.sv"]\n')
    _write(original / "rtl/dut.sv", "module dut; endmodule\n")
    first = _success(original, capsys, "gen")
    key = first["builds"]["default"]
    code, envelope, events = _command(original, capsys, "regress")
    assert code == 0, envelope
    assert not any(event["event"] == "build_cached" for event in events)
    assert (_build_dir(original, key) / ".ok").is_file()

    moved = tmp_path / "another" / "checkout"
    shutil.copytree(original, moved, symlinks=True)
    moved_key = _success(moved, capsys, "gen")["builds"]["default"]
    assert moved_key.split("-b", 1)[0] == key.split("-b", 1)[0]
    assert moved_key != key
    assert (
        _build_dir(moved, moved_key) / "filelist.f"
    ).read_bytes() == b"../../../../../rtl/dut.sv\n"
    code, envelope, events = _command(moved, capsys, "regress")
    assert code == 0, envelope
    assert not any(event["event"] == "build_cached" for event in events)
    assert (_build_dir(moved, key) / ".ok").is_file()
    assert (_build_dir(moved, moved_key) / ".ok").is_file()
    code, envelope, events = _command(moved, capsys, "regress")
    assert code == 0, envelope
    assert [event["build_key"] for event in events if event["event"] == "build_cached"] == [
        moved_key
    ]


@pytest.mark.parametrize("kind", ["absolute", "env-var", "library-directory", "escape"])
def test_implicit_project_rejects_legacy_entry(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    kind: str,
) -> None:
    root = tmp_path / "checkout"
    _project(root)
    _write(root / "rtl/dut.sv", "// test source\n")
    _write(root / "vendor/cell.v", "// test library\n")
    entries = {
        "absolute": str(tmp_path / "external.sv"),
        "env-var": "$IP_ROOT/extra.sv",
        "library-directory": "-y vendor",
        "escape": "../external.sv",
    }
    _write(root / "filelist.py", f'FILES = ["rtl/dut.sv", {entries[kind]!r}]\n')
    code, envelope, _ = _command(root, capsys, "files")
    assert code == 2, envelope
    assert envelope["error"]["code"] == "CFG_INVALID"
    assert "pkg" in envelope["error"]["hint"]
