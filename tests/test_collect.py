"""Tests for solouvm.collect (task 11)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from solouvm.cli import main
from solouvm.collect import (
    FileEntry,
    collect_files,
    load_filelist,
    load_project_filelists,
    parse_dotf,
)
from solouvm.collect.files import ProjectFilelist, load_filelist_meta
from solouvm.config.load import load_config
from solouvm.errors import ConfigError
from solouvm.packages import collect_from_resolved, collect_project_files


def touch(root: Path, *names: str) -> None:
    for name in names:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("// x\n", encoding="utf-8")


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def raises(code: str, func, *args, **kwargs) -> ConfigError:
    with pytest.raises(ConfigError) as info:
        func(*args, **kwargs)
    assert info.value.code == code, str(info.value)
    return info.value


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "proj"
    root.mkdir()
    return root


def test_three_groups_in_order(root: Path) -> None:
    touch(root, "rtl/a.sv", "verif/pkg.sv", "verif/tb/tb_top.sv")
    fl = collect_files(
        root, {"top": ["verif/tb/tb_top.sv"], "tb": ["verif/pkg.sv"], "rtl": ["rtl/a.sv"]}
    )
    assert list(fl.groups) == ["rtl", "tb", "top"]
    assert fl.groups == {
        "rtl": ["rtl/a.sv"],
        "tb": ["verif/pkg.sv"],
        "top": ["verif/tb/tb_top.sv"],
    }
    assert fl.files == ["rtl/a.sv", "verif/pkg.sv", "verif/tb/tb_top.sv"]


def test_omitted_groups_are_empty(root: Path) -> None:
    touch(root, "verif/pkg.sv")
    fl = collect_files(root, {"tb": ["verif/pkg.sv"]})
    assert fl.groups == {"rtl": [], "tb": ["verif/pkg.sv"], "top": []}


def test_recursive_glob_sorted_by_full_path(root: Path) -> None:
    touch(root, "rtl/z/same.sv", "rtl/a/same.sv", "rtl/top.sv", "rtl/a/b.v")
    fl = collect_files(root, {"rtl": ["rtl/**/*.sv"]})
    assert fl.groups["rtl"] == ["rtl/a/same.sv", "rtl/top.sv", "rtl/z/same.sv"]


def test_entry_order_kept_and_duplicates_dropped(root: Path) -> None:
    touch(root, "rtl/pkg.sv", "rtl/a.sv", "rtl/b.sv")
    fl = collect_files(root, {"rtl": ["rtl/pkg.sv", "rtl/*.sv", "rtl/a.sv"]})
    assert fl.groups["rtl"] == ["rtl/pkg.sv", "rtl/a.sv", "rtl/b.sv"]
    assert [e.source for e in fl.entries] == ["rtl/pkg.sv", "rtl/*.sv", "rtl/*.sv"]


def test_same_file_twice(root: Path) -> None:
    touch(root, "rtl/a.sv")
    fl = collect_files(root, {"rtl": ["rtl/a.sv", "rtl/a.sv"], "tb": ["rtl/a.sv"]})
    assert fl.groups["rtl"] == ["rtl/a.sv"]
    assert fl.groups["tb"] == []
    assert len(fl.entries) == 1


def test_missing_entries_listed_together(root: Path) -> None:
    touch(root, "rtl/ok.sv")
    err = raises(
        "FILES_MISSING",
        collect_files,
        root,
        {"rtl": ["nope.sv", "rtl/ok.sv", "also_nope.sv"], "tb": ["verif/*.sv"]},
    )
    lines = err.message.splitlines()
    assert "nope.sv" in err.message
    assert "also_nope.sv" in err.message
    assert "tb: verif/*.sv" in err.message
    assert len(lines) == 4  # 标题 + 三条缺失


def test_nested_dotf(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(root)
    touch(root, "ip/x.sv", "ip/y.sv")
    write(root / "a.f", "ip/x.sv\n-f b.f\n")
    write(root / "b.f", "// comment\nip/y.sv  // trailing\n")
    fl = collect_files(root, {"rtl": ["-f a.f"]})
    assert fl.groups["rtl"] == ["ip/x.sv", "ip/y.sv"]
    assert [e.source for e in fl.entries] == ["a.f", "b.f"]


def test_dash_f_relative_to_cwd(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # .f 在子目录里，内容相对 cwd（= 项目根）
    touch(root, "rtl/a.sv")
    write(root / "ip/list.f", "rtl/a.sv\n")
    monkeypatch.chdir(root)
    fl = collect_files(root, {"rtl": ["-f ip/list.f"]})
    assert fl.groups["rtl"] == ["rtl/a.sv"]
    # 换一个 cwd，同一个 .f 就找不到了
    other = tmp_path / "elsewhere"
    other.mkdir()
    monkeypatch.chdir(other)
    raises("FILES_MISSING", collect_files, root, {"rtl": ["-f ip/list.f"]})


def test_dash_capital_f_relative_to_dotf(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    touch(root, "ip/vendor/src/core.sv")
    write(root / "ip/vendor/vendor.f", "src/core.sv\n+incdir+inc\n")
    monkeypatch.chdir(tmp_path)
    fl = collect_files(root, {"rtl": ["-F ip/vendor/vendor.f"]})
    assert fl.groups["rtl"] == ["ip/vendor/src/core.sv"]
    assert fl.incdirs["rtl"] == ["ip/vendor/inc"]
    assert fl.entries[0].source == "ip/vendor/vendor.f"


def test_incdir_and_define(root: Path) -> None:
    touch(root, "verif/pkg.sv")
    fl = collect_files(root, {"tb": ["+incdir+verif", "+define+SIM=1", "verif/pkg.sv"]})
    assert fl.incdirs["tb"] == ["verif"]
    assert fl.defines["tb"] == ["SIM=1"]
    assert fl.groups["tb"] == ["verif/pkg.sv"]
    assert fl.incdirs["rtl"] == []


def test_library_options(root: Path) -> None:
    touch(root, "lib.v", "rtl/a.sv")
    (root / "libdir").mkdir()
    fl = collect_files(root, {"rtl": ["-v lib.v", "-y libdir", "+libext+.v+.sv", "rtl/a.sv"]})
    assert fl.groups["rtl"] == ["rtl/a.sv"]
    assert fl.libs["rtl"] == ["-v lib.v", "-y libdir", "+libext+.v+.sv"]


def test_library_options_in_dotf(root: Path) -> None:
    touch(root, "ip/a.sv")
    write(root / "ip/ip.f", "-v cells.v -y lib\n+libext+.v\n+define+A+B=2\na.sv\n")
    fl = collect_files(root, {"rtl": ["-F ip/ip.f"]})
    assert fl.groups["rtl"] == ["ip/a.sv"]
    assert fl.libs["rtl"] == ["-v ip/cells.v", "-y ip/lib", "+libext+.v"]
    assert fl.defines["rtl"] == ["A", "B=2"]


def test_absolute_path_inside_root(root: Path) -> None:
    touch(root, "rtl/a.sv")
    fl = collect_files(root, {"rtl": [str(root / "rtl" / "a.sv")]})
    assert fl.groups["rtl"] == ["rtl/a.sv"]
    assert fl.entries[0].outside_root is False


def test_absolute_path_outside_root(root: Path) -> None:
    fl = collect_files(root, {"rtl": ["/opt/ip/x.sv"]})
    assert fl.groups["rtl"] == ["/opt/ip/x.sv"]
    assert fl.entries == [FileEntry("/opt/ip/x.sv", "rtl", "/opt/ip/x.sv", outside_root=True)]
    assert fl.outside_root == fl.entries


def test_absolute_paths_in_dotf(root: Path, tmp_path: Path) -> None:
    touch(root, "rtl/a.sv")
    write(root / "ip.f", f"{root / 'rtl' / 'a.sv'}\n/opt/vendor/v.sv\n")
    fl = collect_files(root, {"rtl": ["-F ip.f"]})
    assert fl.groups["rtl"] == ["rtl/a.sv", "/opt/vendor/v.sv"]
    assert [e.outside_root for e in fl.entries] == [False, True]


def test_env_vars_kept_verbatim(root: Path) -> None:
    write(root / "ip.f", "${IP_HOME}/x.sv\n+incdir+$IP_HOME/inc\n")
    fl = collect_files(root, {"rtl": ["$VENDOR/a.sv", "-F ip.f"], "tb": ["+incdir+${UVM}/src"]})
    assert fl.groups["rtl"] == ["$VENDOR/a.sv", "${IP_HOME}/x.sv"]
    assert fl.incdirs["rtl"] == ["$IP_HOME/inc"]
    assert fl.incdirs["tb"] == ["${UVM}/src"]


def test_list_form_goes_to_rtl(root: Path) -> None:
    touch(root, "rtl/a.sv")
    fl = collect_files(root, ["rtl/a.sv"])
    assert fl.groups == {"rtl": ["rtl/a.sv"], "tb": [], "top": []}


def test_bad_group_name(root: Path) -> None:
    err = raises("CFG_INVALID", collect_files, root, {"bogus": ["a.sv"]})
    assert "rtl" in err.message and "tb" in err.message and "top" in err.message


@pytest.mark.parametrize("spec", ["rtl/a.sv", 3, None])
def test_bad_spec_type(root: Path, spec: object) -> None:
    raises("CFG_INVALID", collect_files, root, spec)


def test_bad_entry_type(root: Path) -> None:
    raises("CFG_INVALID", collect_files, root, {"rtl": [3]})
    raises("CFG_INVALID", collect_files, root, {"rtl": "rtl/a.sv"})


def test_sources_point_back(root: Path) -> None:
    touch(root, "rtl/x/a.sv", "rtl/b.sv", "ip/v.sv")
    write(root / "ip/vendor_ip.f", "v.sv\n")
    fl = collect_files(root, {"rtl": ["rtl/**/*.sv", "-F ip/vendor_ip.f"]})
    by_path = {e.path: e.source for e in fl.entries}
    assert by_path == {
        "rtl/b.sv": "rtl/**/*.sv",
        "rtl/x/a.sv": "rtl/**/*.sv",
        "ip/v.sv": "ip/vendor_ip.f",
    }
    assert all(e.group == "rtl" for e in fl.entries)


def test_dotf_cycle_reports_error(root: Path) -> None:
    write(root / "a.f", "-F b.f\n")
    write(root / "b.f", "-F a.f\n")
    err = raises("CFG_INVALID", collect_files, root, {"rtl": ["-F a.f"]})
    assert "a.f" in err.message


def test_dotf_depth_limit(root: Path) -> None:
    for i in range(40):
        write(root / f"d{i}.f", f"-F d{i + 1}.f\n")
    write(root / "d40.f", "")
    err = raises("CFG_INVALID", collect_files, root, {"rtl": ["-F d0.f"]})
    assert "32" in err.message
    assert ".f" in err.message


def test_missing_dotf(root: Path) -> None:
    err = raises("FILES_MISSING", collect_files, root, {"rtl": ["-f nope.f", "x.sv"]})
    assert "nope.f" in err.message and "x.sv" in err.message
    raises("FILES_MISSING", parse_dotf, root / "nope.f", relative_to_dotf=True)


def test_parse_dotf_tokens(root: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(root)
    write(root / "sub/a.f", '"with space.sv" b.sv\n-F inner.f\n+incdir+inc\n-v lib.v\n')
    write(root / "sub/inner.f", "c.sv\n")
    assert parse_dotf(root / "sub/a.f", relative_to_dotf=True) == [
        str(root / "sub/with space.sv"),
        str(root / "sub/b.sv"),
        str(root / "sub/c.sv"),
        "+incdir+" + str(root / "sub/inc"),
        "-v",
        str(root / "sub/lib.v"),
    ]
    assert parse_dotf(root / "sub/inner.f", relative_to_dotf=False) == [str(root / "c.sv")]


def test_unsupported_dotf_option(root: Path) -> None:
    write(root / "a.f", "-sverilog\n")
    raises("CFG_INVALID", parse_dotf, root / "a.f", relative_to_dotf=True)


def test_load_filelist(root: Path) -> None:
    raises("FILES_MISSING", load_filelist, root)
    write(root / "filelist.py", 'FILES = {"rtl": ["a.sv"]}\n')
    assert load_filelist(root) == {"rtl": ["a.sv"]}
    write(root / "filelist.py", 'def files():\n    return ["b.sv"]\n')
    assert load_filelist(root) == ["b.sv"]
    write(root / "filelist.py", "X = 1\n")
    raises("CFG_LOAD_FAILED", load_filelist, root)
    write(root / "filelist.py", "raise ValueError('kaput')\n")
    err = raises("CFG_LOAD_FAILED", load_filelist, root)
    assert "kaput" in err.message


def test_relative_parent_paths_stay_relative(tmp_path: Path) -> None:
    rtl_dir = tmp_path / "rtl"
    dv_dir = tmp_path / "dv"
    dv_dir.mkdir(parents=True)
    touch(rtl_dir, "dut.sv", "inc/defs.svh", "cells.v", "sub/inner.sv")
    write(rtl_dir / "sub.f", "sub/inner.sv\n")

    fl = collect_files(
        dv_dir,
        {
            "rtl": [
                "+incdir+../rtl/inc",
                "-v ../rtl/cells.v",
                "-F ../rtl/sub.f",
                "../rtl/dut.sv",
                "/opt/ip/ext.sv",
            ]
        },
    )
    assert fl.groups["rtl"] == ["../rtl/sub/inner.sv", "../rtl/dut.sv", "/opt/ip/ext.sv"]
    assert fl.incdirs["rtl"] == ["../rtl/inc"]
    assert fl.libs["rtl"] == ["-v ../rtl/cells.v"]
    assert [e.outside_root for e in fl.entries] == [False, False, True]


def test_filelist_dirs_sibling_rtl_discovery_and_cli_e2e(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = tmp_path / "repo"
    rtl_dir = repo / "rtl"
    dv_dir = repo / "dv"
    touch(rtl_dir, "pkg/dut_pkg.sv", "dut.sv", "inc/rtl_defs.svh", "cells.v")
    write(rtl_dir / "rtl.f", "pkg/dut_pkg.sv\n")
    write(
        rtl_dir / "filelist.py",
        (
            'FILES = {"rtl": ["+incdir+inc", "-v cells.v", "-F rtl.f", "dut.sv"]}\n'
        ),
    )

    touch(dv_dir, "verif/env_pkg.sv", "verif/tb_top.sv")
    write(
        dv_dir / "solouvm.conf.py",
        (
            'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb_top", '
            '"filelist_dirs": [".", "../rtl/", "../rtl"]}\n'
        ),
    )
    write(
        dv_dir / "filelist.py",
        'FILES = {"tb": ["verif/env_pkg.sv"], "top": ["verif/tb_top.sv"]}\n',
    )
    write(
        dv_dir / "case.py",
        'from solouvm import Case\nCASES = [Case(name="smoke", uvm_test="smoke_test")]\n',
    )

    cfg = load_config(dv_dir)
    assert cfg.filelist_dirs == [".", "../rtl", "../rtl"]
    pfls = load_project_filelists(dv_dir, cfg.filelist_dirs)
    assert [p.rel_dir for p in pfls] == [".", "../rtl"]

    fl = collect_project_files(cfg)
    assert fl.groups == {
        "rtl": ["../rtl/pkg/dut_pkg.sv", "../rtl/dut.sv"],
        "tb": ["verif/env_pkg.sv"],
        "top": ["verif/tb_top.sv"],
    }
    assert fl.incdirs["rtl"] == ["../rtl/inc"]
    assert fl.libs["rtl"] == ["-v ../rtl/cells.v"]
    assert all(not e.outside_root for e in fl.entries)
    by_path = {e.path: e.source for e in fl.entries}
    assert by_path["../rtl/pkg/dut_pkg.sv"] == "../rtl/filelist.py:../rtl/rtl.f"
    assert by_path["../rtl/dut.sv"] == "../rtl/filelist.py:dut.sv"

    # CLI end-to-end: validate -> files -> gen -> regress -> cached regress
    assert main(["-c", str(dv_dir), "validate"]) == 0
    _ = capsys.readouterr()

    assert main(["-c", str(dv_dir), "files"]) == 0
    files_out = capsys.readouterr().out
    assert "../rtl/dut.sv" in files_out
    assert "[OUTSIDE ROOT]" not in files_out

    assert main(["-c", str(dv_dir), "gen"]) == 0
    _ = capsys.readouterr()
    gen_fl = (dv_dir / ".solouvm" / "gen" / "filelist.f").read_text(encoding="utf-8").splitlines()
    assert "../rtl/dut.sv" in gen_fl
    assert "+incdir+../rtl/inc" in gen_fl

    assert main(["-c", str(dv_dir), "regress"]) == 0
    _ = capsys.readouterr()
    build_dirs = list((dv_dir / ".solouvm" / "build" / "default" / "fake").glob("*/filelist.f"))
    assert len(build_dirs) == 1
    build_fl = build_dirs[0].read_text(encoding="utf-8").splitlines()
    assert "../../../../../../rtl/dut.sv" in build_fl
    assert "+incdir+../../../../../../rtl/inc" in build_fl
    assert "-v ../../../../../../rtl/cells.v" in build_fl
    assert "../../../../../verif/tb_top.sv" in build_fl
    assert not any(line.startswith("/") for line in build_fl)

    # Second regress reuses the build key (cache hit)
    assert main(["-c", str(dv_dir), "--json", "regress"]) == 0
    events_out = capsys.readouterr().out
    assert '"event":"build_cached"' in events_out
    assert len(list((dv_dir / ".solouvm" / "build" / "default" / "fake").glob("*/filelist.f"))) == 1

    # Omitted dv/filelist.py works when filelist_dirs provides filelist.py
    (dv_dir / "filelist.py").unlink()
    write(
        dv_dir / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb_top", "filelist_dirs": ["../rtl"]}\n',
    )
    write(
        rtl_dir / "filelist.py",
        (
            'FILES = {"rtl": ["dut.sv"], "tb": ["../dv/verif/env_pkg.sv"], '
            '"top": ["../dv/verif/tb_top.sv"]}\n'
        ),
    )
    cfg_no_dv_fl = load_config(dv_dir)
    fl_no_dv = collect_project_files(cfg_no_dv_fl)
    assert fl_no_dv.groups == {
        "rtl": ["../rtl/dut.sv"],
        "tb": ["verif/env_pkg.sv"],
        "top": ["verif/tb_top.sv"],
    }

    # PRIORITY controls ordering across dv/filelist.py and filelist_dirs
    write(
        dv_dir / "filelist.py",
        'PRIORITY = 200\nFILES = {"rtl": ["verif/env_pkg.sv"], "top": ["verif/tb_top.sv"]}\n',
    )
    write(rtl_dir / "filelist.py", 'PRIORITY = 50\nFILES = {"rtl": ["dut.sv"]}\n')
    pfls_prio = load_project_filelists(dv_dir, ["../rtl"])
    assert [p.rel_dir for p in pfls_prio] == ["../rtl", "."]

    # Missing directory or missing filelist.py raises FILES_MISSING
    err_dir = raises("FILES_MISSING", load_project_filelists, dv_dir, ["../missing_rtl"])
    assert "missing_rtl" in err_dir.message
    (repo / "empty_rtl").mkdir()
    err_fl = raises("FILES_MISSING", load_project_filelists, dv_dir, ["../empty_rtl"])
    assert "filelist.py" in err_fl.message


def test_rootdirs_collect_generate_and_display(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(
        root / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb_top", '
        '"packages": {"vip": {"path": "vip"}}, '
        '"rootdirs": {"fast": {"path": "fast", "priority": 10}, "slow": "slow"}}\n',
    )
    write(root / "vip/filelist.py", 'PRIORITY = 500\nFILES = ["vip.sv"]\n')
    write(
        root / "fast/filelist.py",
        'PRIORITY = 200\nDEPENDS = ["vip"]\n'
        'FILES = {"rtl": ["-F lists/start.f", "fast.sv", "alias.sv"], "tb": ["agent.sv"]}\n',
    )
    write(root / "fast/lists/start.f", "local.sv\n-F empty.f\n-f nested.f\n")
    write(root / "fast/lists/empty.f", "")
    write(root / "fast/lists/nested.f", "fast.sv\n+incdir+inc\n+define+FAST=1\n-v cells.v\n")
    write(root / "slow/filelist.py", 'DEPENDS = ["fast"]\nFILES = ["slow.sv"]\n')
    write(root / "filelist.py", 'PRIORITY = 1\nFILES = {"rtl": ["host.sv"], "top": ["top.sv"]}\n')
    write(root / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke")]\n')
    touch(
        root, "vip/vip.sv", "fast/fast.sv", "fast/lists/local.sv", "fast/inc/header.svh",
        "fast/cells.v", "fast/agent.sv", "slow/slow.sv", "host.sv", "top.sv",
    )
    (root / "fast/alias.sv").symlink_to("fast.sv")
    expected = [
        "vip/vip.sv", "fast/lists/local.sv", "fast/fast.sv", "slow/slow.sv", "host.sv",
        "fast/agent.sv", "top.sv",
    ]
    flist = collect_project_files(load_config(root))
    assert flist.files == expected
    assert flist.incdirs["rtl"] == ["fast/inc"]
    assert flist.defines["rtl"] == ["FAST=1"]
    assert flist.libs["rtl"] == ["-v fast/cells.v"]

    assert main(["-c", str(root), "gen"]) == 0
    capsys.readouterr()
    generated = (root / ".solouvm/gen/filelist.f").read_text().splitlines()
    assert [line for line in generated if line in expected] == expected
    builds = list((root / ".solouvm/build/default/fake").glob("*/filelist.f"))
    assert len(builds) == 1
    assert [line for line in builds[0].read_text().splitlines() if line.endswith(".sv")] == [
        f"../../../../../{path}" for path in expected
    ]

    assert main(["-c", str(root), "files"]) == 0
    text = capsys.readouterr().out
    assert any("PRIORITY" in line and "KIND" in line for line in text.splitlines())
    assert any("GROUP" in line and "PATH" in line and "SOURCE" in line for line in text.splitlines())
    assert "FAST=1" not in text
    assert main(["-c", str(root), "files", "--incdirs", "--defines", "--libs"]) == 0
    expanded = capsys.readouterr().out
    assert all(value in expanded for value in ("fast/inc", "FAST=1", "-v fast/cells.v"))
    assert main(["-c", str(root), "files", "--json", "--limit", "2"]) == 0
    payload = json.loads(capsys.readouterr().out)
    data = payload["data"]
    assert [(row["kind"], row["priority"], row["rtl"]) for row in data["sources"]] == [
        ("package", 500, 1), ("rootdir:fast", 10, 2), ("rootdir:slow", 100, 1), ("project", 1, 1)
    ]
    assert data["entries"][1] == {
        "group": "rtl", "path": "fast/lists/local.sv", "source": "rootdir:fast",
        "priority": 10, "outside_root": False,
    }
    assert payload["truncated"]["omitted"] == 5
    assert data["totals"] == {"files": 7, "rtl": 5, "tb": 1, "top": 1, "incdirs": 1, "defines": 1, "libs": 1}
    assert all(data[kind][0]["source"] == "rootdir:fast" for kind in ("incdirs", "defines", "libs"))


@pytest.mark.parametrize("entry", [
    "../outside.sv", "linked.sv", "linked_dir/*.sv", "+incdir+../inc", "-v ../outside.sv",
    "-y ../inc", "-F ../outside.f", "-f nested.f", "../*.sv", "$SHARED/rtl.sv",
    "linked_dir/../outside.sv",
])
def test_rootdir_entries_cannot_escape(root: Path, entry: str) -> None:
    write(root / "solouvm.conf.py",
          'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb", "rootdirs": {"rtl": "rtl"}}\n')
    write(root / "rtl/filelist.py", f"FILES = {[entry]!r}\n")
    write(root / "rtl/nested.f", "-F nested/first.f\n")
    write(root / "rtl/nested/first.f", "-F ../../outside.f\n")
    write(root / "outside.f", "")
    touch(root, "outside.sv", "inc/shared.sv")
    (root / "rtl/linked.sv").symlink_to("../outside.sv")
    (root / "rtl/linked_dir").symlink_to("../inc", target_is_directory=True)
    error = raises("CFG_INVALID", collect_project_files, load_config(root))
    assert "rootdir 'rtl'" in error.message


def test_rootdirs_missing_overlap_and_dependency_order(root: Path) -> None:
    config_path = write(
        root / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb", '
        '"rootdirs": {"outer": "outer", "inner": {"path": "outer/inner", "priority": 5}}}\n',
    )
    cfg = load_config(config_path)
    missing_dir = raises("FILES_MISSING", collect_project_files, cfg)
    assert "outer" in missing_dir.message and str(root.resolve() / "outer") in missing_dir.message
    write(root / "outer/filelist.py", "FILES = ['inner/dut.sv']\n")
    touch(root, "outer/inner/dut.sv")
    missing_filelist = raises("FILES_MISSING", collect_project_files, cfg)
    assert "'inner'" in missing_filelist.message and "outer/inner/filelist.py" in missing_filelist.message
    write(root / "outer/inner/filelist.py", "FILES = ['dut.sv']\n")
    overlap = raises("CFG_INVALID", collect_project_files, cfg)
    assert all(token in overlap.message for token in ("'outer'", "'inner'", str(root.resolve() / "outer/inner/dut.sv")))

    write(root / "outer/inner/filelist.py", "DEPENDS = ['outer']\nFILES = []\n")
    bad_priority = raises("CFG_INVALID", collect_project_files, cfg)
    assert "sorts before" in bad_priority.message
    write(root / "outer/filelist.py", "DEPENDS = ['inner']\nFILES = []\n")
    write(root / "outer/inner/filelist.py", "FILES = []\n")
    forward = raises("CFG_INVALID", collect_project_files, cfg)
    assert "earlier declared" in forward.message


def test_single_root_files_summary(root: Path, capsys: pytest.CaptureFixture[str]) -> None:
    write(
        root / "solouvm.conf.py",
        'CFG = {"simulators": [{"name": "fake", "builtin": "fake"}], "top": "tb"}\n',
    )
    write(root / "filelist.py", 'PRIORITY = 25\nFILES = ["+incdir+headers", "dut.sv"]\n')
    touch(root, "dut.sv", "headers/dut.svh")
    assert main(["-c", str(root), "files"]) == 0
    lines = [line.split() for line in capsys.readouterr().out.splitlines()]
    assert ["PRIORITY", "SOURCE", "KIND", "RTL", "TB", "TOP", "INCDIR", "DEFINE", "LIB"] in lines
    assert ["25", "filelist.py", "project", "1", "0", "0", "1", "0", "0"] in lines
    assert ["rtl", "dut.sv", "filelist.py", "25", "—"] in lines
    assert ["INCDIRS", "1"] in lines


@pytest.mark.parametrize("shell", ["bash", "zsh"])
def test_files_options_in_completion(shell: str, capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["completion", shell]) == 0
    completion = capsys.readouterr().out
    assert all(flag in completion for flag in ("--incdirs", "--defines", "--libs"))


def test_rootdir_collect_with_symlink_base(root: Path) -> None:
    write(root / "rtl/filelist.py", 'FILES = ["dut.sv"]\n')
    touch(root, "rtl/dut.sv")
    alias = root / "alias"
    alias.symlink_to("rtl", target_is_directory=True)
    filelist = ProjectFilelist("alias", alias, load_filelist_meta(alias), name="rtl")
    assert collect_from_resolved(root, [], [filelist]).files == ["rtl/dut.sv"]


def test_rootdir_reports_missing_nested_dotf_entry(root: Path) -> None:
    write(root / "rtl/filelist.py", 'FILES = ["-F top.f"]\n')
    write(root / "rtl/top.f", "-F nested/inner.f\n")
    write(root / "rtl/nested/inner.f", "missing.sv\n")
    filelist = ProjectFilelist("rtl", root / "rtl", load_filelist_meta(root / "rtl"), name="rtl")
    err = raises("FILES_MISSING", collect_from_resolved, root, [], [filelist])
    assert "rtl: missing.sv (from rtl/filelist.py:rtl/nested/inner.f)" in err.message
