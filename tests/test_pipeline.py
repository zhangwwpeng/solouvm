"""Tests for solouvm.pipeline (task 17 and M2/M4 execution controls)."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import pty
import re
import select
import shlex
import shutil
import stat
import struct
import subprocess
import sys
import termios
import textwrap
import time
from dataclasses import replace
from pathlib import Path

import pytest

from solouvm import ui
from solouvm.backends import BACKENDS
from solouvm.collect import collect_cases, collect_files, load_filelist
from solouvm.config import load_config
from solouvm.errors import BuildError, ConfigError, InfraError
from solouvm.gen.scripts import LIB_JOB_SH
from solouvm.history import resolve_run_id, run_dir
from solouvm.init import init_project
from solouvm.packages import collect_project_files
from solouvm.paths import build_path
from solouvm.pipeline import (
    _launch_pid_alive,
    _LogTailer,
    build,
    clean_project,
    gen,
    make_run_id,
    read_job_log,
    regress,
    rerun,
    run,
    run_regression,
    status_run,
    stop_run,
)
from solouvm.plan import build_plan
from solouvm.providers import LocalTransport, Provider, get_provider
from solouvm.report.json import read_results_json


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"), encoding="utf-8")
    return path


def _setup_project(root: Path, case_body: str | None = None, conf_extra: str = "") -> Path:
    init_project(root=root, simulator="fake", bare=False, agents=None)
    if case_body is not None:
        _write(root / "case.py", case_body)
    if conf_extra:
        _write(root / "solouvm.conf.py", conf_extra)
    return root


def _make_plan(root: Path, run_id: str, *, case_patterns: list[str] | None = None):
    cfg = load_config(root)
    cases = collect_cases(cfg)
    files = collect_files(root, load_filelist(root))
    plan = build_plan(
        cases=cases,
        config=cfg,
        selection={"case": list(case_patterns or ()), "seeds": "1"},
        run_id=run_id,
    )
    return cfg, files, plan, get_provider(cfg)


def test_gen_creates_full_artifact_tree_and_preserves_existing_root_makefile(
    tmp_path: Path,
) -> None:
    root = _setup_project(tmp_path / "proj")
    (root / "Makefile").write_text("# custom user makefile\n", encoding="utf-8")

    cfg, files, plan1, provider = _make_plan(root, "run-gen-1")
    out1 = gen(config=cfg, plan=plan1, files=files, provider=provider)
    r1 = run_dir(root, "run-gen-1")

    for expected in (
        root / ".solouvm" / "gen" / "bin" / "run_job.sh",
        root / ".solouvm" / "gen" / "bin" / "launch.sh",
        root / ".solouvm" / "gen" / "bin" / "fake_sim.sh",
        root / ".solouvm" / "gen" / "filelist.f",
        root / ".solouvm" / "Makefile",
        r1 / "run.mk",
        r1 / "plan.json",
        r1 / "env.json",
    ):
        assert expected.exists(), str(expected)

    mode_bits = stat.S_IMODE((root / ".solouvm" / "gen" / "bin" / "run_job.sh").stat().st_mode)
    assert mode_bits == 0o755
    assert (root / "Makefile").read_text(encoding="utf-8") == "# custom user makefile\n"

    # Regenerating the prepared plan preserves the build keys and run.mk.
    first_run_mk = (r1 / "run.mk").read_bytes()
    out2 = gen(config=cfg, plan=plan1, files=files, provider=provider)
    assert out1["builds"] == out2["builds"]
    assert (r1 / "run.mk").read_bytes() == first_run_mk

    _, _, new_plan, _ = _make_plan(root, "run-gen-1")
    with pytest.raises(ConfigError, match=r"run-gen-1.*plan\.json"):
        gen(config=cfg, plan=new_plan, files=files, provider=provider)

    # Without pre-existing root Makefile, one is created
    root2 = tmp_path / "proj2"
    _setup_project(root2)
    (root2 / "Makefile").unlink()
    cfg2, files2, plan3, prov2 = _make_plan(root2, "run-gen-2")
    gen(config=cfg2, plan=plan3, files=files2, provider=prov2)
    assert "include .solouvm/Makefile" in (root2 / "Makefile").read_text(encoding="utf-8")


@pytest.mark.parametrize("reuse", [False, True])
def test_build_reuses_ok_and_rebuild_respects_reuse_and_reports_failure(
    tmp_path: Path, reuse: bool
) -> None:
    root = _setup_project(tmp_path / "proj")
    marker = root / "compile_runs.log"
    comp_script = root / "custom_build.sh"
    _write(
        comp_script,
        f"""\
        #!/usr/bin/env bash
        echo "compile" >> {str(marker)!r}
        echo "fake compiler ok"
        touch simv
        """,
    )
    comp_script.chmod(0o755)
    _write(
        root / "solouvm.conf.py",
        f"""\
        CFG = {{
            "simulators": [{{"name": "fake", "builtin": "fake", "overrides": {{"build": "bash {comp_script}"}}}}],
            "top": "tb_top",
            "builds": {{"default": {{"reuse": {reuse!r}}}}},
        }}
        """,  # noqa: E501  # fixture config literal
    )

    cfg, files, plan1, prov = _make_plan(root, "r-b1")
    res1 = build(config=cfg, plan=plan1, provider=prov, files=files)
    assert res1["ok"] is True
    key1 = plan1.builds["default"]
    assert len(marker.read_text().splitlines()) == 1

    # Second build with identical build key skips compilation
    cfg2, files2, plan2, prov2 = _make_plan(root, "r-b2")
    build(config=cfg2, plan=plan2, provider=prov2, files=files2)
    assert plan2.builds["default"] == key1
    assert len(marker.read_text().splitlines()) == 1

    cfg3, files3, plan3, prov3 = _make_plan(root, "r-b3")
    build(config=cfg3, plan=plan3, provider=prov3, files=files3, rebuild=True)
    assert (plan3.builds["default"] == key1) is reuse
    assert len(marker.read_text().splitlines()) == 2

    # Failing build exits cleanly as BuildError(BUILD_FAILED) with first error context
    _write(
        comp_script,
        """\
        #!/usr/bin/env bash
        echo "line1 ok"
        echo "FAKE-ERROR: bad syntax in dut.sv"
        exit 2
        """,
    )
    comp_script.chmod(0o755)
    cfg4, files4, plan4, prov4 = _make_plan(root, "r-b4")
    with pytest.raises(BuildError) as exc:
        build(config=cfg4, plan=plan4, provider=prov4, files=files4, rebuild=True)
    assert exc.value.code == "BUILD_FAILED"
    assert exc.value.line == 2
    assert "FAKE-ERROR" in exc.value.message


@pytest.mark.parametrize(
    ("builtin", "create_output", "output"),
    [
        ("vcs", "printf 'compiled\\n' > simv; chmod +x simv", "simv"),
        ("questa", "mkdir qrun.out; printf 'compiled\\n' > qrun.out/work", "qrun.out/work"),
    ],
)
def test_reuse_repairs_artifact_and_rebuild_replaces_stable_output(
    tmp_path: Path, builtin: str, create_output: str, output: str
) -> None:
    root = _setup_project(tmp_path / "proj")
    compiler = _write(root / "compile.sh", f"test ! -f disable-output && {create_output}\n")
    _write(
        root / "solouvm.conf.py",
        f"""\
        CFG = {{
            "simulators": [{{
                "name": "{builtin}", "builtin": "{builtin}",
                "overrides": {{"build": "bash {compiler}", "version": "echo mock-version"}},
            }}],
            "top": "tb_top",
            "builds": {{"default": {{"reuse": True}}}},
        }}
        """,
    )
    cfg, files, first, provider = _make_plan(root, "first")
    build(config=cfg, plan=first, provider=provider, files=files)
    directory = root / build_path("default", builtin, first.builds["default"])
    original_facts = (directory / "job.facts").read_text()

    _, _, hit, _ = _make_plan(root, "hit")
    build(config=cfg, plan=hit, provider=provider, files=files)
    assert hit.builds == first.builds
    assert (directory / "job.facts").read_text() == original_facts

    (directory / output).unlink()
    _, _, repair, _ = _make_plan(root, "repair")
    build(config=cfg, plan=repair, provider=provider, files=files)
    assert repair.builds == first.builds
    assert (directory / output).is_file()
    assert "run_id=repair" in (directory / "job.facts").read_text()

    compiler.write_text(create_output.replace("compiled", "rebuilt") + "\n", encoding="utf-8")
    _, _, force, _ = _make_plan(root, "force")
    build(config=cfg, plan=force, provider=provider, files=files, rebuild=True)
    assert force.builds == first.builds
    rebuilt_facts = (directory / "job.facts").read_text()
    assert "run_id=force" in rebuilt_facts
    assert (directory / output).read_text().strip() == "rebuilt"
    _, _, following, _ = _make_plan(root, "following")
    build(config=cfg, plan=following, provider=provider, files=files)
    assert following.builds == first.builds
    assert (directory / "job.facts").read_text() == rebuilt_facts
    assert (directory / output).read_text().strip() == "rebuilt"

    compiler.write_text("true\n", encoding="utf-8")
    with pytest.raises(BuildError, match="missing or invalid build output"):
        build(config=cfg, plan=repair, provider=provider, files=files, rebuild=True)
    failed_dir = root / build_path("default", builtin, repair.builds["default"])
    assert not (failed_dir / ".ok").exists()


@pytest.mark.parametrize(
    ("builtin", "split_opts"),
    [
        ("vcs", []),
        ("questa", []),
        ("verilator", []),
        ("verilator", ["--output-split=10000"]),
        ("verilator", ["--output-split", "10000"]),
    ],
)
def test_incremental_preserves_native_state_and_clears_it_on_rebuild(
    tmp_path: Path, builtin: str, split_opts: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _setup_project(tmp_path / "proj")
    source = _write(root / "rtl" / "observed.v", "module observed; endmodule\n")
    removed = _write(root / "rtl" / "removed.v", "module removed; endmodule\n")
    _write(root / "filelist.py", 'FILES = {"rtl": ["rtl/*.v"]}\n')
    second = int(time.time())
    original_time = second * 1_000_000_000 + 100_000_000
    os.utime(source, ns=(original_time, original_time))
    os.utime(removed, ns=(original_time, original_time))
    clock = _write(tmp_path / "clock", f"{second}\n")
    date = _write(
        tmp_path / "bin" / "date",
        f"""#!/bin/sh
        if [ "$#" -eq 1 ] && [ "$1" = "+%s" ]; then
            cat {shlex.quote(str(clock))}
        else
            exec /bin/date "$@"
        fi
        """,
    )
    date.chmod(0o755)
    monkeypatch.setenv("PATH", f"{date.parent}:{os.environ['PATH']}")
    output = {"vcs": "simv", "questa": "qrun.out/work", "verilator": "Vsim"}[builtin]
    if builtin == "verilator":
        ccache = _write(tmp_path / "bin" / "ccache", "#!/bin/sh\nexit 1\n")
        ccache.chmod(0o755)
        monkeypatch.delenv("OBJCACHE", raising=False)
        monkeypatch.delenv("CCACHE_RECACHE", raising=False)
    compiler = _write(
        root / "compile.sh",
        f"""
        printf '%s\\n' "$*" >> argv
        if [ "{builtin}" = verilator ]; then
            printf '%s\\n' "$@" > argv.tokens
            test "$OBJCACHE" = ccache || exit 1
            printf '%s\\n' "${{CCACHE_RECACHE:-0}}" > recache
        fi
        if [ -f csrc/state ]; then echo warm >> argv; fi
        mkdir -p csrc "$(dirname {output})"
        touch csrc/state
        if [ -f {shlex.quote(str(removed))} ]; then touch csrc/removed.o; fi
        printf 'compiled\\n' > {output}
        chmod +x {output}
        """,
    )
    build_command = f"bash {compiler}"
    if builtin == "verilator":
        build_command += " --Mdir {build_dir}"
    compile_opts = ["--timescale", "1ns/1ps", *split_opts] if builtin == "verilator" else []
    _write(
        root / "solouvm.conf.py",
        f"""
        CFG = {{
            "simulators": [{{
                "name": "{builtin}", "builtin": "{builtin}",
                "overrides": {{"build": "{build_command}", "version": "echo mock-version"}},
            }}],
            "top": "tb_top",
            "builds": {{"default": {{"incremental": True, "compile_opts": {compile_opts!r}}}}},
        }}
        """,
    )
    cfg, files, first, provider = _make_plan(root, "native-cold")
    build(config=cfg, plan=first, provider=provider, files=files)
    directory = root / build_path("default", builtin, first.builds["default"])
    argv = directory / "argv"
    state = directory / ".native-state"
    split_value = "10000" if split_opts else "20000"
    verilator_argv = f"--Mdir . --timescale 1ns/1ps --output-split {split_value} --skip-identical"

    def facts(plan) -> str:
        return (
            run_dir(root, plan.run_id) / f"build-reuse-{plan.build_reuse['default']}/.native/main"
        ).read_text()

    cold = argv.read_text()
    assert "action=cold" in facts(first)
    assert f"watermark={second}\n" in state.read_text()
    digest = hashlib.sha256(source.read_bytes()).hexdigest()
    assert f"input\t{digest}\t{second}\trtl/observed.v\n" in state.read_text()
    if builtin == "vcs":
        assert f"-Mdir={directory}/csrc -Mupdate" in cold
    elif builtin == "questa":
        assert "-noincr" not in cold
    else:
        assert cold == f"{verilator_argv}\n"
        assert (directory / "argv.tokens").read_text().splitlines() == [
            "--Mdir",
            ".",
            "--timescale",
            "1ns/1ps",
            "--output-split",
            split_value,
            "--skip-identical",
        ]
        assert (directory / "recache").read_text().strip() == "0"

    _, _, hit, _ = _make_plan(root, "native-hit")
    build(config=cfg, plan=hit, provider=provider, files=files)
    assert hit.build_contents == first.build_contents
    assert argv.read_text() == cold
    assert "action=reuse" in facts(hit)

    with source.open("a") as handle:
        handle.write("// changed\n")
    os.utime(source, ns=(original_time, original_time + 500_000_000))
    _, _, changed, _ = _make_plan(root, "native-changed")
    build(config=cfg, plan=changed, provider=provider, files=files)
    assert changed.builds == first.builds
    assert changed.build_contents != first.build_contents
    assert argv.read_text().endswith("warm\n")
    if builtin == "verilator":
        assert (directory / "recache").read_text().strip() == "0"
    assert "action=incremental\ntouched\trtl/observed.v\n" in facts(changed)
    assert source.stat().st_mtime_ns == (second + 1) * 1_000_000_000
    assert removed.stat().st_mtime_ns == original_time

    clock.write_text(f"{second + 2}\n")
    source.write_text(source.read_text().replace("// changed", "// edited!"))
    os.utime(source, times=(second, second - 3600))
    _, _, stale_time, _ = _make_plan(root, "native-stale-mtime")
    build(config=cfg, plan=stale_time, provider=provider, files=files)
    assert stale_time.builds == first.builds
    assert stale_time.build_contents != changed.build_contents
    assert argv.read_text().endswith("warm\n")
    assert source.stat().st_mtime == second + 2

    clock.write_text(f"{second + 1}\n")
    _, _, rollback, _ = _make_plan(root, "native-rollback")
    build(config=cfg, plan=rollback, provider=provider, files=files)
    assert "reason=B clock moved backward" in facts(rollback)
    assert "warm" not in argv.read_text()
    assert source.stat().st_mtime == second + 2

    clock.write_text(f"{second + 3}\n")
    removed.unlink()
    _, reduced_files, deletion, _ = _make_plan(root, "native-deletion")
    build(config=cfg, plan=deletion, provider=provider, files=reduced_files)
    assert deletion.builds == first.builds
    assert "reason=source list changed" in facts(deletion)
    assert not (directory / "csrc" / "removed.o").exists()

    _, _, forced, _ = _make_plan(root, "native-forced")
    build(config=cfg, plan=forced, provider=provider, files=reduced_files, rebuild=True)
    assert forced.builds == first.builds
    expected = {
        "vcs": "-noIncrComp",
        "questa": "-noincr",
        "verilator": verilator_argv,
    }
    assert argv.read_text().strip() == expected[builtin]
    assert "reason=forced rebuild" in facts(forced)
    assert "touched\t" not in facts(forced)
    assert source.stat().st_mtime == second + 2
    if builtin == "verilator":
        assert (directory / "recache").read_text().strip() == "1"


@pytest.mark.parametrize("unverified", ["macro", "external", "hook"])
def test_incremental_colds_on_unverified_inputs(tmp_path: Path, unverified: str) -> None:
    root = _setup_project(tmp_path / "proj")
    source = _write(root / "top.sv", "module tb_top; endmodule\n")
    _write(root / "filelist.py", 'FILES = {"top": ["top.sv"]}\n')
    _write(
        root / "solouvm.conf.py",
        """
        CFG = {
            "simulators": [{
                "name": "vcs", "builtin": "vcs",
                "overrides": {
                    "build": "bash -c 'printf new > simv; chmod +x simv; touch build-marker'",
                    "version": "echo mock-version",
                },
            }],
            "top": "tb_top",
            "builds": {"default": {"incremental": True, "reuse": True}},
        }
        """,
    )
    if unverified == "macro":
        source.write_text("`include HEADER_MACRO\n" + source.read_text())
    if unverified == "external":
        include = _write(tmp_path / "external.svh", "\n")
        source.write_text(f'`include "{include}"\n' + source.read_text())
    if unverified == "hook":
        _write(root / "hooks" / "pre_build_hook.py", "def hook(ctx):\n    pass\n")
    cfg, files, first, provider = _make_plan(root, "native-unverified-first")
    build(config=cfg, plan=first, provider=provider, files=files)
    _, _, second, _ = _make_plan(root, "native-unverified-second")
    result = build(config=cfg, plan=second, provider=provider, files=files)
    assert first.build_contents == second.build_contents
    assert "build_reused_unverified" not in result
    state = root / build_path("default", "vcs", second.builds["default"]) / ".native-state"
    assert "action=cold\n" in state.read_text()
    assert "touched\t" not in state.read_text()


def test_vcs_compiler_environment_matches_across_ssh_sessions(tmp_path: Path) -> None:
    wrapper = _write(tmp_path / "lib_job.sh", LIB_JOB_SH)
    clean = {
        "PATH": os.environ["PATH"],
        "SNPSLMD_LICENSE_FILE": "12345@license",
        "VCS_HOME": "/opt/vcs",
        "SOLOUVM_VCS_ENV": "SITE_INCLUDE",
        "SITE_INCLUDE": "/opt/includes",
    }
    noisy = {
        **clean,
        "XDG_SESSION_ID": "different",
        "SSH_CLIENT": "a new connection",
        "SSH_AUTH_SOCK": "/tmp/session",
        "TERM": "xterm",
        "TERM_PROGRAM": "terminal",
        "OLDPWD": "/tmp",
        "UNRELATED_ENV": "discard",
    }
    command = ["bash", str(wrapper), "native-tool", "vcs", "bash", "-c", "env | sort", "_"]
    outputs = [
        subprocess.check_output(command, cwd=tmp_path, env=env, text=True) for env in (clean, noisy)
    ]
    assert outputs[0] == outputs[1]
    for name in ("SNPSLMD_LICENSE_FILE", "VCS_HOME", "SITE_INCLUDE"):
        assert f"{name}={clean[name]}" in outputs[0]


def test_native_snapshot_detects_shadowing_and_failed_retry(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "proj")
    _write(root / "rtl/top.sv", '`include "value.svh"\nmodule tb_top; endmodule\n')
    higher = _write(root / "higher/value.svh", "`define VALUE 1\n")
    lower = _write(root / "lower/value.svh", "`define VALUE 2\n")
    source = root / "rtl/top.sv"
    _write(root / "filelist.py", 'FILES = {"top": ["rtl/top.sv"]}\n')
    compiler = _write(
        root / "compile.sh",
        """
        if [ -f csrc/previous ]; then echo warm; fi
        mkdir -p csrc
        touch csrc/previous
        if [ -f "$SOLOUVM_ROOT/fail" ]; then exit 1; fi
        printf '#!/bin/sh\\necho SOLOUVM_DONE status=pass\\n' > simv
        chmod +x simv
        """,
    )
    config_path = _write(
        root / "solouvm.conf.py",
        f"""
        CFG = {{
            "simulators": [{{
                "name": "vcs", "builtin": "vcs",
                "overrides": {{"build": "bash {compiler}", "version": "echo mock-version"}},
            }}],
            "top": "tb_top",
            "incdirs": ["higher", "lower"],
            "gates": {{"strict": {{"max_unverified_build_reuse": 0}}}},
            "builds": {{"default": {{"incremental": True}}}},
        }}
        """,
    )
    native_config = config_path.read_text()

    def compile_run(run_id, *, rebuild=False, expected=0):
        cfg, files, plan, provider = _make_plan(root, run_id)
        gen(config=cfg, files=files, plan=plan, provider=provider, rebuild=rebuild)
        run_path = run_dir(root, run_id)
        result = subprocess.run(
            ["make", "-f", str(run_path / "run.mk"), "build"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        assert (result.returncode == 0) == (expected == 0), result.stdout + result.stderr
        return root / build_path("default", "vcs", plan.builds["default"])

    config_path.write_text(native_config.replace('"incremental": True', '"reuse": True'))
    stable = compile_run("stable")
    config_path.write_text(native_config)
    directory = compile_run("initial")
    assert stable != directory and (stable / ".ok").exists()
    stable_mtime = lower.stat().st_mtime_ns
    higher.unlink()
    assert compile_run("exposed") == directory
    state = directory / ".native-state"
    assert "reason=include, search or generated input changed" in state.read_text()
    assert "warm" not in (directory / "build.log").read_text()
    assert lower.stat().st_mtime_ns == stable_mtime

    previous = source.stat()
    source.write_text(source.read_text() + "// changed after a successful snapshot\n")
    os.utime(source, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    failure = _write(root / "fail", "")
    assert compile_run("failure", expected=2) == directory
    assert not (directory / ".ok").exists() and not state.exists()
    failure.unlink()
    os.utime(source, ns=(previous.st_atime_ns, previous.st_mtime_ns))
    assert compile_run("retry") == directory
    assert "reason=no successful native build" in state.read_text()
    assert "warm" not in (directory / "build.log").read_text()

    warning = "build_reused_unverified=true for default/main (earlier unchecked input)"
    _write(directory / ".reuse-unverified", warning + "\n")
    with source.open("a") as stream:
        stream.write("// verified edit\n")
    assert compile_run("warm-edit") == directory
    assert "action=incremental" in state.read_text()
    assert warning in next(run_dir(root, "warm-edit").glob("build-reuse-*/main")).read_text()
    assert compile_run("warm-hit") == directory
    assert warning in next(run_dir(root, "warm-hit").glob("build-reuse-*/main")).read_text()

    higher.write_text("`define VALUE 1\n")
    source.write_text(source.read_text().split("// changed after a successful snapshot")[0])
    assert compile_run("rebuild", rebuild=True) == directory
    assert not (stable / ".ok").exists()
    config_path.write_text(native_config.replace('"incremental": True', '"reuse": True'))
    assert compile_run("stable-rebuild", rebuild=True) == stable
    assert not (directory / ".ok").exists() and not state.exists()


@pytest.mark.parametrize("json_mode", [False, True])
def test_regress_mixed_build_failure_runs_healthy_mode_and_exits_2(
    tmp_path: Path,
    json_mode: bool,
) -> None:
    root = _setup_project(
        tmp_path / "proj",
        case_body="""\
        from solouvm import Case, Expect

        CASES = [
            Case(
                name="good_case",
                build="good",
                opts=["+SOLOUVM_FAKE_SCB=AXI_SCB:5"],
                expect=[Expect(scoreboard="AXI_SCB", min=1)],
            ),
            Case(
                name="bad_case",
                build="broken",
                expect=[Expect(sim_time_min="1us")],
            ),
        ]
        """,
        conf_extra="""\
        CFG = {
            "simulators": [{"name": "fake", "builtin": "fake"}],
            "top": "tb_top",
            "builds": {
                "good": {},
                "broken": {"compile_opts": ["+SOLOUVM_FAKE_MODE=unknown_fail"]},
            },
        }
        """,
    )
    cfg, files, plan, prov = _make_plan(root, "r-mix")
    try:
        ui.setup(json_mode=json_mode)
        results, payload, code = run_regression(
            config=cfg, plan=plan, provider=prov, files=files, jobs=2
        )
    finally:
        ui.reset()
    assert code == 2
    assert payload is not None
    by_case = {r.case: r for r in results}
    assert by_case["good_case"].status == "pass"
    assert by_case["bad_case"].status == "error"
    assert "build" in by_case["bad_case"].reason
    assert (run_dir(root, "r-mix") / "launch.pid").is_file()
    pid_parts = (run_dir(root, "r-mix") / "launch.pid").read_text().split()
    assert len(pid_parts) == 2 and pid_parts[1].isdigit()


def test_regress_pass_fail_dry_run_detach_and_stop(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "proj")
    cfg, files, plan, prov = _make_plan(root, "r-dry")
    results, dry_payload, code = run_regression(
        config=cfg, plan=plan, provider=prov, files=files, dry_run=True
    )
    assert code == 0 and results == []
    assert dry_payload is not None and dry_payload["dry_run"] is True
    assert not list((root / ".solouvm" / "build").rglob(".ok"))
    assert not (run_dir(root, "r-dry") / "results.json").exists()

    # Pass regress
    cfg, files, plan, prov = _make_plan(root, "r-ok")
    code = regress(config=cfg, plan=plan, provider=prov, files=files)
    assert code == 0
    assert (run_dir(root, "r-ok") / "results.json").is_file()

    # Detach hang case -> status shows active -> stop kills cleanly -> partial results
    _write(
        root / "case.py",
        """\
        from solouvm import Case

        CASES = [Case(name="sleeper", opts=["+SOLOUVM_FAKE_MODE=hang"])]
        """,
    )
    cfg_h, files_h, plan_h, prov_h = _make_plan(root, "r-det")
    code_det = regress(config=cfg_h, plan=plan_h, provider=prov_h, files=files_h, detach=True)
    assert code_det == 0

    time.sleep(0.6)
    snap = status_run(config=cfg_h, provider=prov_h, run_id="r-det")
    assert snap["active"] is True

    stopped = stop_run(config=cfg_h, provider=prov_h, run_id="r-det")
    assert stopped["stopped"] is True
    assert stopped["judged"] is True
    res = read_results_json(run_dir(root, "r-det") / "results.json")
    assert res["partial"] is True
    assert res["jobs"][0]["status"] == "incomplete"


def test_keyboard_interrupt_stops_b_and_returns_130(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _setup_project(
        tmp_path / "proj",
        case_body="""\
        from solouvm import Case

        CASES = [Case(name="hang_sig", opts=["+SOLOUVM_FAKE_MODE=hang"])]
        """,
    )
    cfg, files, plan, prov = _make_plan(root, "r-int")

    orig_sleep = time.sleep
    calls = {"n": 0}

    def interrupt_on_poll(secs: float) -> None:
        calls["n"] += 1
        orig_sleep(secs)
        if calls["n"] >= 3:
            raise KeyboardInterrupt

    monkeypatch.setattr("solouvm.pipeline.time.sleep", interrupt_on_poll)
    results, payload, code = run_regression(
        config=cfg, plan=plan, provider=prov, files=files, jobs=1
    )
    assert code == 130
    assert payload is not None and payload["partial"] is True
    assert results[0].status == "incomplete"


def test_retry_wave_on_fail_and_rerun_and_log_and_clean(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "proj")
    flaky_flag = root / "flaky_once.flag"
    # Script fails on first run (license -> error) and passes on try2!
    flaky_sim = root / "flaky_sim.sh"
    _write(
        flaky_sim,
        f"""\
        #!/usr/bin/env bash
        if [ ! -f {str(flaky_flag)!r} ]; then
            touch {str(flaky_flag)!r}
            echo "Failed to obtain license for fake_sim"
            exit 1
        fi
        echo 'SOLOUVM_DONE status=pass'
        """,
    )
    flaky_sim.chmod(0o755)
    _write(
        root / "solouvm.conf.py",
        f"""\
        CFG = {{
            "simulators": [{{"name": "fake", "builtin": "fake", "overrides": {{"run": "bash {flaky_sim}"}}}}],
            "top": "tb_top",
            "regress": {{"retry_on": ["error"], "wave_on_fail": "per_signature"}},
        }}
        """,  # noqa: E501  # fixture config literal
    )
    _write(
        root / "case.py",
        """\
        from solouvm import Case, Bug

        CASES = [
            Case(
                name="flaky_c",
                retry=1,
                notes=[
                    Bug(id=1, title="known seed bug", status="open", found="2026-11-18", seed=99)
                ],
            ),
        ]
        """,
    )
    cfg, files, plan, prov = _make_plan(root, "r-ret")
    results, _payload, code = run_regression(
        config=cfg, plan=plan, provider=prov, files=files, jobs=1
    )
    assert code == 0
    assert results[0].flaky is True
    assert len(results[0].attempts) == 2

    # Test wave_on_fail with standard uvm_error case
    _write(
        root / "solouvm.conf.py",
        """\
        CFG = {
            "simulators": [{"name": "fake", "builtin": "fake"}],
            "top": "tb_top",
            "regress": {"wave_on_fail": "per_signature"},
        }
        """,
    )
    _write(
        root / "case.py",
        """\
        from solouvm import Case, Bug

        CASES = [
            Case(
                name="bad_c",
                opts=["+SOLOUVM_FAKE_MODE=uvm_error"],
                notes=[Bug(id=1, title="bug", status="open", found="2026-11-18", seed=42)],
            ),
        ]
        """,
    )
    cfg_w, files_w, plan_w, prov_w = _make_plan(root, "r-wave")
    res_w, _, code_w = run_regression(config=cfg_w, plan=plan_w, provider=prov_w, files=files_w)
    assert code_w == 1
    assert len(res_w[0].attempts) == 2
    assert res_w[0].attempts[1]["wave"] is True
    assert res_w[0].status == "fail"

    # Log reading with grep & lines & build
    log_res = read_job_log(
        config=cfg_w, provider=prov_w, job_id="bad_c__1", run_id="r-wave", grep="UVM_ERROR"
    )
    assert log_res["total"] >= 1
    assert "UVM_ERROR" in log_res["lines"][0]["text"]
    build_log = read_job_log(config=cfg_w, provider=prov_w, run_id="r-wave", build_mode="default")
    assert "build" in build_log["path"]

    # Rerun --failed preserves seed=1
    re_plan, re_res, _, re_code = rerun(config=cfg_w, provider=prov_w, run_id="r-wave", failed=True)
    assert re_code == 1
    assert re_plan.parent_run == "r-wave"
    assert re_res[0].seed == 1

    # Rerun --note bad_c#1 uses seed=42
    note_plan, note_res, _, _ = rerun(config=cfg_w, provider=prov_w, note_ref="bad_c#1")
    assert note_res[0].seed == 42

    # Clean rejects --run latest
    with pytest.raises(ConfigError) as exc_clean:
        clean_project(config=cfg_w, provider=prov_w, run_id="latest")
    assert exc_clean.value.code == "CFG_INVALID"

    # Clean removes one run and resolves latest cleanly
    cleaned = clean_project(config=cfg_w, provider=prov_w, run_id="r-ret")
    assert ".solouvm/runs/r-ret" in cleaned["removed"]
    assert resolve_run_id(root, "latest") == note_plan.run_id


def test_make_run_id_honors_env_var(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SOLOUVM_RUN_ID", "ci-build-123")
    assert make_run_id(tmp_path) == "ci-build-123"
    monkeypatch.setenv("SOLOUVM_RUN_ID", "latest")
    with pytest.raises(ConfigError):
        make_run_id(tmp_path)


def test_reusing_solouvm_run_id_or_clobbering_artifacts_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _setup_project(tmp_path / "proj")
    monkeypatch.setenv("SOLOUVM_RUN_ID", "fixed-id")

    cfg, files, plan, prov = _make_plan(root, make_run_id(root))
    code = regress(config=cfg, plan=plan, provider=prov, files=files)
    assert code == 0
    target = run_dir(root, "fixed-id")
    previous = {name: (target / name).read_bytes() for name in ("plan.json", "results.json")}

    with pytest.raises(ConfigError) as exc_reuse:
        make_run_id(root)
    assert exc_reuse.value.code == "CFG_INVALID"

    with pytest.raises(ConfigError) as exc_rerun:
        rerun(config=cfg, provider=prov, run_id="fixed-id", failed=False)
    assert exc_rerun.value.code == "CFG_INVALID"

    # Direct gen() with an existing run_id that already has execution artifacts must fail
    _, _, plan_dup, _ = _make_plan(root, "fixed-id")
    with pytest.raises(ConfigError) as exc_gen:
        gen(config=cfg, plan=plan_dup, files=files, provider=prov)
    assert exc_gen.value.code == "CFG_INVALID"
    with pytest.raises(ConfigError, match=r"results\.json"):
        gen(config=cfg, plan=plan, files=files, provider=prov)
    for error in (exc_reuse.value, exc_rerun.value, exc_gen.value):
        assert all(fragment in error.message for fragment in ("fixed-id", *previous))
    assert all((target / name).read_bytes() == original for name, original in previous.items())

    # Explicit allow_overwrite=True succeeds
    out = gen(config=cfg, plan=plan_dup, files=files, provider=prov, allow_overwrite=True)
    assert out["run_id"] == "fixed-id"


@pytest.mark.parametrize("artifact", ["plan.json", "results.json"])
def test_run_id_conflict_identifies_single_artifact(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, artifact: str
) -> None:
    root = _setup_project(tmp_path / "proj")
    monkeypatch.setenv("SOLOUVM_RUN_ID", "fixed-id")
    existing = run_dir(root, "fixed-id") / artifact
    _write(existing, "previous contents")
    cfg, files, plan, provider = _make_plan(root, "fixed-id")
    message = f"run_id 'fixed-id' already contains: {re.escape(artifact)}"

    with pytest.raises(ConfigError, match=message):
        make_run_id(root, reserve=True)
    with pytest.raises(ConfigError, match=message):
        gen(config=cfg, plan=plan, files=files, provider=provider)
    assert existing.read_text() == "previous contents"


@pytest.mark.parametrize("has_unrelated_file", [False, True])
def test_gen_accepts_existing_run_dir_without_artifacts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_unrelated_file: bool
) -> None:
    root = _setup_project(tmp_path / "proj")
    monkeypatch.setenv("SOLOUVM_RUN_ID", "fixed-id")
    target = run_dir(root, "fixed-id")
    target.mkdir(parents=True)
    sentinel = target / "note.txt"
    if has_unrelated_file:
        sentinel.write_text("keep me", encoding="utf-8")

    run_id = make_run_id(root, reserve=True)
    cfg, files, plan, provider = _make_plan(root, run_id)
    assert gen(config=cfg, plan=plan, files=files, provider=provider)["run_id"] == "fixed-id"
    assert (target / "plan.json").is_file()
    if has_unrelated_file:
        assert sentinel.read_text(encoding="utf-8") == "keep me"


def test_gen_uses_passed_provider_setup_for_build_key(tmp_path: Path) -> None:
    root = _setup_project(
        tmp_path / "proj",
        conf_extra="""\
        CFG = {
            "simulators": [{"name": "fake", "builtin": "fake"}],
            "top": "tb_top",
            "provider": "local",
            "providers": {
                "local": {},
                "alt": {"setup": "export SOLOUVM_ALT_ENV=1"},
            },
        }
        """,
    )
    cfg = load_config(root)
    cases = collect_cases(cfg)
    files = collect_files(root, load_filelist(root))

    plan_local = build_plan(cases=cases, config=cfg, selection={"seeds": "1"}, run_id="r-local")
    res_local = gen(
        config=cfg,
        plan=plan_local,
        files=files,
        provider=get_provider(cfg, "local"),
    )

    plan_alt = build_plan(cases=cases, config=cfg, selection={"seeds": "1"}, run_id="r-alt")
    res_alt = gen(
        config=cfg,
        plan=plan_alt,
        files=files,
        provider=get_provider(cfg, "alt"),
    )

    assert res_local["builds"] != res_alt["builds"]
    assert plan_alt.provider == "alt"
    run_mk_alt = (run_dir(root, "r-alt") / "run.mk").read_text(encoding="utf-8")
    assert "--setup 'export SOLOUVM_ALT_ENV=1'" in run_mk_alt


def test_concurrent_generation_for_fixed_run_id_is_exclusive(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "proj")
    ready = tmp_path / "ready"
    release = tmp_path / "release"
    _write(
        root / "hooks" / "pre_hook_gen.py",
        """\
        import os
        import time
        from pathlib import Path

        def hook(ctx):
            Path(os.environ["GEN_READY"]).touch()
            release = Path(os.environ["GEN_RELEASE"])
            deadline = time.monotonic() + 10
            while not release.exists():
                if time.monotonic() >= deadline:
                    raise RuntimeError("generation was not released")
                time.sleep(0.01)
        """,
    )
    command = [sys.executable, "-m", "solouvm", "--json", "gen", "--seed"]
    env = {
        **os.environ,
        "SOLOUVM_RUN_ID": "race-id",
        "PYTHONPATH": str(Path(__file__).resolve().parents[1]),
        "GEN_READY": str(ready),
        "GEN_RELEASE": str(release),
    }
    with subprocess.Popen(
        [*command, "1"],
        cwd=root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as first:
        try:
            deadline = time.monotonic() + 10
            while not ready.exists() and first.poll() is None and time.monotonic() < deadline:
                time.sleep(0.01)
            assert ready.exists()
            plan_path = run_dir(root, "race-id") / "plan.json"
            assert not plan_path.exists()
            second = subprocess.run(
                [*command, "2"],
                cwd=root,
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            assert second.returncode == 2, second.stdout + second.stderr
            error = json.loads(second.stdout)["error"]
            assert error["code"] == "RUN_ACTIVE"
            assert "race-id" in error["message"]
        finally:
            release.touch()
            try:
                stdout, stderr = first.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                first.kill()
                first.communicate()
                raise

    assert first.returncode == 0, stdout + stderr
    assert {job["seed"] for job in json.loads(plan_path.read_text())["jobs"]} == {1}


def test_regress_budget_exceeded_during_slow_build_is_incomplete(tmp_path: Path) -> None:
    root = _setup_project(
        tmp_path / "proj",
        case_body='from solouvm import Case\nCASES = [Case(name="smoke", expect=[])]\n',
        conf_extra="""\
        CFG = {
            "simulators": [{"name": "fake", "builtin": "fake", "overrides": {"build": "sleep 5"}}],
            "top": "tb_top",
        }
        """,
    )
    cfg, files, plan, prov = _make_plan(root, "r-slow-build")
    results, payload, code = run_regression(
        config=cfg,
        plan=plan,
        provider=prov,
        files=files,
        budget_s=0.1,
    )
    assert code == 1
    assert payload is not None
    assert payload["partial"] is True
    assert results[0].status == "incomplete"


def test_regress_budget_expires_before_cached_build_launch(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "proj")
    cfg, files, plan, prov = _make_plan(root, "r-cached-budget")
    build(config=cfg, plan=plan, provider=prov, files=files)

    results, payload, code = run_regression(
        config=cfg,
        plan=plan,
        provider=prov,
        files=files,
        budget_s=0.0,
    )
    assert code == 1
    assert payload is not None and payload["partial"] is True
    assert results[0].status == "incomplete"


def test_regress_budget_overflow_is_config_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _setup_project(tmp_path / "proj")
    cfg, files, plan, prov = _make_plan(root, "r-budget-overflow")
    cfg.regress.budget = "1s"

    def _overflow(_value: object) -> float:
        raise OverflowError("too large")

    monkeypatch.setattr("solouvm.pipeline.parse_duration", _overflow)
    with pytest.raises(ConfigError) as exc:
        run_regression(config=cfg, plan=plan, provider=prov, files=files)
    assert exc.value.code == "CFG_INVALID"
    assert "regress.budget" in exc.value.message


def test_regress_budget_shared_across_retry_and_wave_on_fail(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "proj")
    sim_sh = root / "slow_fail.sh"
    _write(
        sim_sh,
        """\
        #!/usr/bin/env bash
        sleep 0.25
        echo "Failed to obtain license for fake_sim"
        exit 1
        """,
    )
    sim_sh.chmod(0o755)
    _write(
        root / "solouvm.conf.py",
        f"""\
        CFG = {{
            "simulators": [{{"name": "fake", "builtin": "fake", "overrides": {{"run": "bash {sim_sh}"}}}}],
            "top": "tb_top",
            "regress": {{"retry_on": ["error"], "wave_on_fail": "per_signature"}},
        }}
        """,  # noqa: E501  # fixture config literal
    )
    _write(
        root / "case.py",
        'from solouvm import Case\nCASES = [Case(name="c1", retry=1, expect=[])]\n',
    )
    cfg, files, plan, prov = _make_plan(root, "r-budget-retry")
    # Build first so budget tests retry + wave phases rather than build
    build(config=cfg, plan=plan, provider=prov, files=files)
    # Give enough budget for try1 (~0.25s) + retry launch (~0.1s), cut off retry/wave!
    results, payload, code = run_regression(
        config=cfg,
        plan=plan,
        provider=prov,
        files=files,
        budget_s=0.35,
    )
    assert code == 1
    assert payload is not None and payload["partial"] is True
    # Must NOT have run a third wave attempt on top of try1/try2 within 0.35s
    assert not any(att.get("wave") for att in results[0].attempts)


def test_regress_detach_respects_budget_s(tmp_path: Path) -> None:
    root = _setup_project(
        tmp_path / "proj",
        case_body="""\
        from solouvm import Case
        CASES = [Case(name="sleeper", opts=["+SOLOUVM_FAKE_MODE=hang"], expect=[])]
        """,
    )
    cfg, files, plan, prov = _make_plan(root, "r-det-budget")
    _, payload, code = run_regression(
        config=cfg,
        plan=plan,
        provider=prov,
        files=files,
        detach=True,
        budget_s=0.5,
    )
    assert code == 0 and payload == {"run_id": "r-det-budget", "detached": True}

    deadline = time.monotonic() + 8.0
    while time.monotonic() < deadline and _launch_pid_alive(prov, "r-det-budget"):
        time.sleep(0.1)
    assert not _launch_pid_alive(prov, "r-det-budget")


def test_max_fail_counts_zero_exit_uvm_error(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "proj")
    marker_dir = root / "started"
    marker_dir.mkdir()
    sim_sh = root / "uvm_sim.sh"
    _write(
        sim_sh,
        f"""\
        #!/usr/bin/env bash
        job_id=""
        for arg in "$@"; do
            case "$arg" in
                +SOLOUVM_JOB_ID=*) job_id="${{arg#+SOLOUVM_JOB_ID=}}" ;;
            esac
        done
        touch {str(marker_dir)!r}/"$job_id"
        if [ "$job_id" = "c1__1" ]; then
            echo 'UVM_ERROR verif/scb.sv(10) @ 10ns: uvm_test_top [AXI_SCB] mismatch'
            echo 'UVM_INFO verif/t.sv(20) @ 20ns: reporter [TEST_DONE] done'
            echo '--- UVM Report Summary ---'
            echo '** Report counts by severity'
            echo 'UVM_INFO : 1'
            echo 'UVM_WARNING : 0'
            echo 'UVM_ERROR : 1'
            echo 'UVM_FATAL : 0'
            exit 0
        fi
        sleep 0.6
        echo 'SOLOUVM_DONE status=pass'
        exit 0
        """,
    )
    sim_sh.chmod(0o755)
    _write(
        root / "solouvm.conf.py",
        f"""\
        CFG = {{
            "simulators": [{{"name": "fake", "builtin": "fake", "overrides": {{"run": "bash {sim_sh}"}}}}],
            "top": "tb_top",
        }}
        """,  # noqa: E501  # fixture config literal
    )
    _write(
        root / "case.py",
        """\
        from solouvm import Case
        CASES = [
            Case(name="c1", expect=[]),
            Case(name="c2", expect=[]),
            Case(name="c3", expect=[]),
        ]
        """,
    )
    cfg, files, plan, prov = _make_plan(root, "r-mf-uvm")
    build(config=cfg, plan=plan, provider=prov, files=files)
    results, payload, code = run_regression(
        config=cfg,
        plan=plan,
        provider=prov,
        files=files,
        jobs=1,
        max_fail=1,
    )
    assert code == 1
    assert payload is not None and payload["partial"] is True
    by_case = {r.case: r for r in results}
    assert by_case["c1"].status == "fail"
    assert not (marker_dir / "c3__1").exists()


def test_polling_read_many_caps_timeout_to_budget_and_handles_timeout(tmp_path: Path) -> None:
    root = _setup_project(
        tmp_path / "proj",
        case_body="""\
        from solouvm import Case
        CASES = [Case(name="sleeper", opts=["+SOLOUVM_FAKE_MODE=hang"], expect=[])]
        """,
    )
    recorded_timeouts: list[float | None] = []

    class SlowPollTransport(LocalTransport):
        op_timeout: float = 5.0

        def read_many(self, pattern: str, *, timeout: float | None = None) -> dict[str, str]:
            if timeout is not None:
                recorded_timeouts.append(timeout)
                if len(recorded_timeouts) >= 2:
                    time.sleep(0.35)
                    raise InfraError("poll timed out", code="PROVIDER_FAILED")
            return super().read_many(pattern)

    cfg, files, plan, prov = _make_plan(root, "r-poll-to")
    wrapped_prov = Provider(
        name=prov.name,
        transport=SlowPollTransport(root=root),
        launcher=prov.launcher,
        sync=prov.sync,
        setup=prov.setup,
    )
    build(config=cfg, plan=plan, provider=wrapped_prov, files=files)
    results, payload, code = run_regression(
        config=cfg,
        plan=plan,
        provider=wrapped_prov,
        files=files,
        budget_s=0.3,
    )
    assert code == 1
    assert payload is not None and payload["partial"] is True
    assert results[0].status == "incomplete"
    assert any(t is not None and t <= 0.3 for t in recorded_timeouts)


def test_build_live_log_streaming_cached_multimode_json_and_quiet(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _setup_project(tmp_path / "proj")
    comp_sh = root / "comp_multi.sh"
    _write(
        comp_sh,
        """\
        #!/usr/bin/env bash
        echo "COMPILE_LINE_1 [DUT]"
        sleep 0.12
        echo "COMPILE_LINE_2 ok"
        touch simv
        """,
    )
    comp_sh.chmod(0o755)
    _write(
        root / "solouvm.conf.py",
        f"""\
        CFG = {{
            "simulators": [{{"name": "fake", "builtin": "fake", "overrides": {{"build": "bash {comp_sh}"}}}}],
            "top": "tb_top",
            "builds": {{
                "default": {{}},
                "cov": {{"coverage": True}},
            }},
        }}
        """,  # noqa: E501  # fixture config literal
    )
    _write(
        root / "case.py",
        """\
        from solouvm import Case
        CASES = [
            Case(name="c1", build="default", expect=[]),
            Case(name="c2", build="cov", expect=[]),
        ]
        """,
    )

    try:
        # 1. Single-mode build with verbose=1: raw build.log lines, no [build/default] log prefix
        cfg, files, plan1, prov = _make_plan(root, "r-b-single")
        ui.setup(json_mode=False, quiet=False, verbose=1)
        build(config=cfg, plan=plan1, provider=prov, files=files, modes=["default"], verbose=1)
        out1 = capsys.readouterr().out
        assert "COMPILE_LINE_1 [DUT]" in out1
        assert "COMPILE_LINE_2 ok" in out1
        assert "[build/default] COMPILE_LINE_1" not in out1
        assert "[info]  Compile   [build/default] finished" in out1
        lines1 = out1.splitlines()
        start_ln = next(ln for ln in lines1 if "Compile   compiling mode=default" in ln)
        fin_ln = next(ln for ln in lines1 if "Compile   [build/default] finished" in ln)
        done_ln = next(ln for ln in lines1 if "Compile   compiled mode=default" in ln)
        assert start_ln.index("Compile") == fin_ln.index("Compile") == done_ln.index("Compile")
        assert (
            start_ln.index("compiling mode=default")
            == fin_ln.index("[build/default] finished")
            == done_ln.index("compiled mode=default")
        )

        # 2. Cached mode prints cached status and does NOT dump stale COMPILE_LINE_1
        cfg2, files2, plan2, prov2 = _make_plan(root, "r-b-cached")
        build(config=cfg2, plan=plan2, provider=prov2, files=files2, modes=["default"], verbose=1)
        out2 = capsys.readouterr().out
        assert f"[info]  Compile   [build/default] cached ({plan2.builds['default']})" in out2
        assert "COMPILE_LINE_1" not in out2

        # 3. Multi-mode build (default cached + cov building) prefixes live lines with [build/cov]
        cfg3, files3, plan3, prov3 = _make_plan(root, "r-b-multi")
        build(config=cfg3, plan=plan3, provider=prov3, files=files3, verbose=1)
        out3 = capsys.readouterr().out
        assert f"[info]  Compile   [build/default] cached ({plan3.builds['default']})" in out3
        assert "[build/cov] COMPILE_LINE_1 [DUT]" in out3
        assert "[info]  Compile   [build/cov] finished" in out3

        # 4. --json mode emits build_cached, build_start, and build_done JSONL events
        cfg4, files4, plan4, prov4 = _make_plan(root, "r-b-json")
        ui.setup(json_mode=True, quiet=False, verbose=0)
        build(config=cfg4, plan=plan4, provider=prov4, files=files4, rebuild=True)
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
        ev_names = {(e["event"], e.get("mode")) for e in events}
        assert ("build_start", "default") in ev_names
        assert ("build_done", "default") in ev_names
        assert ("build_start", "cov") in ev_names
        assert ("build_done", "cov") in ev_names
        stages_seen = [
            (e["event"], e.get("stage")) for e in events if str(e["event"]).startswith("stage_")
        ]
        assert stages_seen == [
            ("stage_start", "gen"),
            ("stage_done", "gen"),
            ("stage_start", "push"),
            ("stage_done", "push"),
            ("stage_start", "build"),
            ("stage_done", "build"),
        ]

        # Cache hit under --json emits build_cached
        cfg5, files5, plan5, prov5 = _make_plan(root, "r-b-json-cache")
        build(config=cfg5, plan=plan5, provider=prov5, files=files5, modes=["default"])
        cache_events = [
            json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()
        ]
        assert any(e["event"] == "build_cached" and e["mode"] == "default" for e in cache_events)

        # 5. --quiet suppresses build live output
        cfg6, files6, plan6, prov6 = _make_plan(root, "r-b-quiet")
        ui.setup(json_mode=False, quiet=True, verbose=1)
        build(
            config=cfg6,
            plan=plan6,
            provider=prov6,
            files=files6,
            rebuild=True,
            modes=["default"],
        )
        assert capsys.readouterr().out == ""
    finally:
        ui.reset()


def test_run_regression_streams_build_and_sim_logs_without_duplication(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _setup_project(tmp_path / "proj")
    comp_sh = root / "comp_stream.sh"
    sim_sh = root / "sim_stream.sh"
    _write(
        comp_sh,
        """\
        #!/usr/bin/env bash
        echo "STREAM_BUILD_ALPHA"
        sleep 0.15
        echo "STREAM_BUILD_BETA"
        touch simv
        """,
    )
    _write(
        sim_sh,
        """\
        #!/usr/bin/env bash
        echo "STREAM_SIM_ONE [UVM_INFO]"
        sleep 0.15
        echo "STREAM_SIM_TWO"
        echo "--- UVM Report Summary ---"
        echo "** Report counts by severity"
        echo "UVM_INFO :    4"
        echo "UVM_WARNING :    0"
        echo "UVM_ERROR :    0"
        echo "UVM_FATAL :    0"
        echo "sim time: 50000ns"
        """,
    )
    comp_sh.chmod(0o755)
    sim_sh.chmod(0o755)
    _write(
        root / "solouvm.conf.py",
        f"""\
        CFG = {{
            "simulators": [{{"name": "fake", "builtin": "fake", "overrides": {{"build": "bash {comp_sh}", "run": "bash {sim_sh}"}}}}],
            "top": "tb_top",
        }}
        """,  # noqa: E501  # fixture config literal
    )
    _write(
        root / "case.py",
        'from solouvm import Case\nCASES = [Case(name="s1", expect=[])]\n',
    )

    try:
        cfg, files, plan, prov = _make_plan(root, "r-stream-all")
        ui.setup(json_mode=False, quiet=False, verbose=1)
        _res, _payload, code = run_regression(
            config=cfg, plan=plan, provider=prov, files=files, verbose=1
        )
        assert code == 0
        out = capsys.readouterr().out
        assert out.count("[build/default] STREAM_BUILD_ALPHA") == 1
        assert out.count("[build/default] STREAM_BUILD_BETA") == 1
        assert out.count("STREAM_SIM_ONE [UVM_INFO]") == 1
        assert out.count("STREAM_SIM_TWO") == 1
    finally:
        ui.reset()


@pytest.mark.parametrize(
    ("cli_args", "fail_stage"),
    [
        (("run", "--case", "smoke"), ""),
        (("run", "--case", "smoke"), "COMPILE"),
        (("run", "--case", "smoke"), "SIM"),
        (("run", "--case", "smoke", "--retry", "1"), "RETRY"),
        (("run", "--case", "smoke"), "WAVE"),
        (("build",), "COMPILE"),
        (("regress",), ""),
        (("regress", "--detach"), ""),
        (("regress", "--detach"), "DETACH"),
    ],
)
def test_cli_json_captures_launcher_output(
    tmp_path: Path,
    cli_args: tuple[str, ...],
    fail_stage: str,
) -> None:
    root = _setup_project(tmp_path / "proj")
    if fail_stage in {"RETRY", "WAVE"}:
        _write(
            root / "case.py",
            "from solouvm import Case\n"
            'CASES = [Case(name="smoke", opts=["+SOLOUVM_FAKE_MODE=uvm_error"])]\n',
        )
        wave_on_fail = "all" if fail_stage == "WAVE" else False
        _write(
            root / "solouvm.conf.py",
            f"""\
            CFG = {{
                "simulators": [{{"name": "fake", "builtin": "fake"}}],
                "top": "tb_top",
                "regress": {{"retry_on": ["fail"], "wave_on_fail": {wave_on_fail!r}}},
            }}
            """,
        )
    bash = shutil.which("bash")
    assert bash is not None
    wrapper = _write(
        root / "test-bin" / "bash",
        f"""\
        #!/bin/sh
        case "$1" in
            */launch.sh)
                case " $* " in
                    *" --detach "*) stage=DETACH ;;
                    *" TRY=2 WAVE=1 "*) stage=WAVE ;;
                    *" TRY=2 WAVE=0 "*) stage=RETRY ;;
                    *" run/"*) stage=SIM ;;
                    *) stage=COMPILE ;;
                esac
                printf 'TEST_LAUNCH_%s_STDOUT\\n' "$stage"
                printf 'TEST_LAUNCH_%s_STDERR\\n' "$stage" >&2
                if [ "$TEST_FAIL_STAGE" = "$stage" ]; then
                    case "$stage" in
                        COMPILE|RETRY|WAVE) exit 2 ;;
                        *) exit 3 ;;
                    esac
                fi
                ;;
        esac
        exec {shlex.quote(bash)} "$@"
        """,
    )
    wrapper.chmod(0o755)
    proc = subprocess.run(
        [sys.executable, "-m", "solouvm", "-c", str(root), "--json", *cli_args],
        cwd=root,
        check=False,
        env={
            **os.environ,
            "PATH": f"{wrapper.parent}{os.pathsep}{os.environ['PATH']}",
            "PYTHONPATH": str(Path(__file__).resolve().parent.parent),
            "TEST_FAIL_STAGE": fail_stage,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    run_path = run_dir(root, resolve_run_id(root, None))
    if "--detach" in cli_args and not fail_stage:
        until = time.monotonic() + 10
        while not (run_path / "launch.done").exists() and time.monotonic() < until:
            time.sleep(0.05)
        assert (run_path / "launch.done").is_file()

    assert "TEST_LAUNCH_" not in proc.stdout, proc.stdout
    assert "TEST_LAUNCH_" not in proc.stderr, proc.stderr
    event_text, separator, envelope_text = proc.stdout.partition("\n{\n")
    assert separator, proc.stdout
    events = [json.loads(line) for line in event_text.splitlines()]
    envelope = json.loads("{\n" + envelope_text)
    assert events and all(event["schema"] == 1 and "event" in event for event in events)
    assert envelope["schema"] == 1
    assert envelope["command"] == cli_args[0]

    log_path = run_path / "launcher.log"
    if fail_stage:
        assert proc.returncode == 2, proc.stdout
        assert envelope["ok"] is False
        assert envelope["error"]["code"] == "PROVIDER_FAILED"
        assert str(log_path) in envelope["error"]["hint"]
    else:
        assert proc.returncode == 0, proc.stdout
        assert envelope["ok"] is True

    if "--detach" in cli_args:
        stages = ("DETACH",)
    elif fail_stage == "COMPILE":
        stages = ("COMPILE",)
    elif fail_stage in {"RETRY", "WAVE"}:
        stages = ("COMPILE", "SIM", fail_stage)
        assert not (run_path / "launch.done").exists()
        assert not (run_path / "launch.pid").exists()
    else:
        stages = ("COMPILE", "SIM")
    log_lines = log_path.read_text(encoding="utf-8").splitlines()
    assert [line for line in log_lines if line.startswith("TEST_LAUNCH_")] == [
        f"TEST_LAUNCH_{stage}_{stream}" for stage in stages for stream in ("STDOUT", "STDERR")
    ]


def _replay_live_terminal(output: str, *, rows: int, cols: int) -> list[str]:
    """Reconstruct the screen and scrollback from Rich's live cursor operations."""
    screen = [[] for _ in range(rows)]
    scrollback: list[list[str]] = []
    row = col = 0
    for match in re.finditer(r"\x1b\[[0-9;?]*[ -/]*[@-~]|.", output, re.DOTALL):
        token = match[0]
        if token == "\x1b[2K":
            screen[row].clear()
        elif token == "\x1b[1A":
            row = max(0, row - 1)
        elif token.startswith("\x1b"):
            assert token[-1] in "mhl", repr(token)
        elif token == "\r":
            col = 0
        else:
            if token == "\n" or col == cols:
                row += 1
                col = 0
            if row == rows:
                scrollback.append(screen.pop(0))
                screen.append([])
                row -= 1
            if token != "\n":
                line = screen[row]
                if col >= len(line):
                    line.extend(" " for _ in range(col - len(line) + 1))
                line[col] = token
                col += 1
    return ["".join(line).rstrip() for line in (*scrollback, *screen)]


@pytest.mark.parametrize("rows", [12, 24])
def test_pty_live_build_and_regress_with_rich(tmp_path: Path, rows: int) -> None:
    proj = _setup_project(tmp_path / "proj")
    comp_sh = proj / "pty_build.sh"
    sim_sh = proj / "pty_sim.sh"
    _write(
        comp_sh,
        """\
        #!/usr/bin/env bash
        echo "PTY_BUILD_LINE_1"
        sleep 0.1
        echo "PTY_BUILD_LINE_2"
        touch simv
        """,
    )
    _write(
        sim_sh,
        """\
        #!/usr/bin/env bash
        echo "PTY_SIM_LINE_1 [AXI_MON]"
        sleep 0.1
        echo "--- UVM Report Summary ---"
        echo "** Report counts by severity"
        echo "UVM_INFO :    4"
        echo "UVM_WARNING :    0"
        echo "UVM_ERROR :    0"
        echo "UVM_FATAL :    0"
        echo "sim time: 50000ns"
        echo "PTY_SIM_TAIL [AXI_MON]"
        """,
    )
    comp_sh.chmod(0o755)
    sim_sh.chmod(0o755)
    _write(
        proj / "solouvm.conf.py",
        f"""\
        CFG = {{
            "simulators": [{{"name": "fake", "builtin": "fake", "overrides": {{"build": "bash {comp_sh}", "run": "bash {sim_sh}"}}}}],
            "top": "tb_top",
        }}
        """,  # noqa: E501  # fixture config literal
    )
    _write(
        proj / "case.py",
        'from solouvm import Case\nCASES = [Case(name="p1", expect=[])]\n',
    )

    repo_root = Path(__file__).resolve().parent.parent
    bash = shutil.which("bash")
    assert bash is not None
    bash_wrapper = _write(
        proj / "test-bin" / "bash",
        f"""\
        #!/bin/sh
        case "$1" in
            */launch.sh)
                case " $* " in
                    *" run/"*) stage=SIM ;;
                    *) stage=COMPILE ;;
                esac
                printf 'PTY_%s_LAUNCH_STDOUT\\n' "$stage"
                printf 'PTY_%s_LAUNCH_STDERR\\n' "$stage" >&2
                if [ "${{PTY_FAIL_STAGE:-}}" = "$stage" ]; then
                    exit 3
                fi
                ;;
        esac
        exec {shlex.quote(bash)} "$@"
        """,
    )
    bash_wrapper.chmod(0o755)
    cols = 120
    env = {
        **os.environ,
        "PATH": f"{bash_wrapper.parent}{os.pathsep}{os.environ['PATH']}",
        "PYTHONPATH": str(repo_root),
        "TERM": "xterm-256color",
        "COLUMNS": str(cols),
        "LINES": str(rows),
    }

    def _run_in_pty(*cli_args: str, fail_stage: str = "") -> tuple[int, str]:
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, cols, 0, 0))
        proc = subprocess.Popen(
            [sys.executable, "-m", "solouvm", "-c", str(proj), *cli_args],
            cwd=proj,
            env={**env, "PTY_FAIL_STAGE": fail_stage},
            stdin=slave,
            stdout=slave,
            stderr=slave,
            close_fds=True,
        )
        os.close(slave)
        chunks: list[bytes] = []
        try:
            while True:
                r, _, _ = select.select([master], [], [], 0.2)
                if r:
                    try:
                        data = os.read(master, 8192)
                    except OSError:
                        break
                    if not data:
                        break
                    chunks.append(data)
                elif proc.poll() is not None:
                    while select.select([master], [], [], 0.05)[0]:
                        try:
                            data = os.read(master, 8192)
                        except OSError:
                            break
                        if not data:
                            break
                        chunks.append(data)
                    break
            rc = proc.wait(timeout=30)
        finally:
            with contextlib.suppress(OSError):
                os.close(master)
        return rc, b"".join(chunks).decode("utf-8", "replace")

    ansi_re = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")

    b_rc, b_out = _run_in_pty("build")
    assert b_rc == 0, b_out
    assert "PTY_BUILD_LINE_1" in b_out
    assert "PTY_BUILD_LINE_2" in b_out
    b_plain = ansi_re.sub("", b_out)
    assert "[info]  Generate" in b_plain
    assert "[info]  Sync" in b_plain
    assert "[info]  Compile" in b_plain
    assert "PTY_COMPILE_LAUNCH_STDOUT" in b_plain
    assert "PTY_COMPILE_LAUNCH_STDERR" in b_plain
    build_screen = _replay_live_terminal(b_out, rows=rows, cols=cols)
    assert not any("PTY_COMPILE_LAUNCH_" in line for line in build_screen)
    compile_lines = [line for line in build_screen if line.startswith("[info]  Compile")]
    assert len(compile_lines) == 1 and "compiled" in compile_lines[0], build_screen

    r_rc, r_out = _run_in_pty("regress")
    assert r_rc == 0, r_out
    r_plain = ansi_re.sub("", r_out)
    assert "PTY_SIM_TAIL [AXI_MON]" in r_plain
    assert "PTY_SIM_LAUNCH_STDOUT" in r_plain
    assert "PTY_SIM_LAUNCH_STDERR" in r_plain
    run_screen = _replay_live_terminal(r_out, rows=rows, cols=cols)
    assert not any("PTY_SIM_LAUNCH_" in line for line in run_screen)
    simulate_lines = [line for line in run_screen if line.startswith("[info]  Simulate")]
    assert len(simulate_lines) == 1 and "finished" in simulate_lines[0], run_screen
    compile_idx = next(idx for idx, line in enumerate(run_screen) if "Compile" in line)
    judge_idx = next(idx for idx, line in enumerate(run_screen) if "Judge" in line)
    assert all(
        left or right
        for left, right in zip(
            run_screen[compile_idx:judge_idx],
            run_screen[compile_idx + 1 : judge_idx],
            strict=False,  # intentional offset-by-one pairs; lengths differ by one
        )
    ), run_screen
    sim_logs = list(run_dir(proj, resolve_run_id(proj, None)).glob("*/try1/sim.log"))
    assert len(sim_logs) == 1
    assert "PTY_SIM_LINE_1 [AXI_MON]" in sim_logs[0].read_text(encoding="utf-8").splitlines()
    assert "[info]  Compile   [build/default] cached" in r_plain
    for st in ("Generate", "Sync", "Compile", "Simulate", "Judge"):
        assert f"[info]  {st}" in r_plain

    fail_rc, fail_out = _run_in_pty("regress", fail_stage="SIM")
    assert fail_rc == 2, fail_out
    fail_screen = _replay_live_terminal(fail_out, rows=rows, cols=cols)
    assert any("│ [launcher] PTY_SIM_LAUNCH_STDERR" in line for line in fail_screen), fail_screen

    verbose_rc, verbose_out = _run_in_pty("-v", "regress")
    assert verbose_rc == 0, verbose_out
    verbose_screen = _replay_live_terminal(verbose_out, rows=rows, cols=cols)
    for marker in ("PTY_SIM_LAUNCH_STDOUT", "PTY_SIM_LAUNCH_STDERR"):
        assert sum(marker in line for line in verbose_screen) == 1, verbose_screen


def test_incremental_same_second_watermark_tracks_touch_stamp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _setup_project(tmp_path / "proj")
    source = _write(root / "rtl" / "dut.v", "module dut; endmodule\n")
    _write(root / "filelist.py", 'FILES = {"rtl": ["rtl/dut.v"]}\n')
    second = int(time.time())
    os.utime(source, times=(second, second))
    clock = _write(tmp_path / "clock", f"{second}\n")
    date = _write(
        tmp_path / "bin" / "date",
        f"""#!/bin/sh
        if [ "$#" -eq 1 ] && [ "$1" = "+%s" ]; then
            cat {shlex.quote(str(clock))}
        else
            exec /bin/date "$@"
        fi
        """,
    )
    date.chmod(0o755)
    monkeypatch.setenv("PATH", f"{date.parent}:{os.environ['PATH']}")
    compiler = _write(
        root / "compile.sh",
        """
        mkdir -p csrc
        touch csrc/state
        printf '#!/bin/sh\\necho SOLOUVM_DONE status=pass\\n' > simv
        chmod +x simv
        """,
    )
    _write(
        root / "solouvm.conf.py",
        f"""
        CFG = {{
            "simulators": [{{
                "name": "vcs", "builtin": "vcs",
                "overrides": {{"build": "bash {compiler}", "version": "echo mock-version"}},
            }}],
            "top": "tb_top",
            "builds": {{"default": {{"incremental": True}}}},
        }}
        """,
    )

    def facts(plan) -> str:
        return (
            run_dir(root, plan.run_id) / f"build-reuse-{plan.build_reuse['default']}/.native/main"
        ).read_text(encoding="utf-8")

    cfg, files, first, provider = _make_plan(root, "wm-cold")
    build(config=cfg, plan=first, provider=provider, files=files)
    state = root / build_path("default", "vcs", first.builds["default"]) / ".native-state"
    assert f"watermark={second}\n" in state.read_text(encoding="utf-8")

    # Same-second incremental edit bumps touch stamp to second+1; watermark tracks max(now, stamp).
    source.write_text("module dut; wire a; endmodule\n", encoding="utf-8")
    os.utime(source, times=(second, second))
    _, _, edited1, _ = _make_plan(root, "wm-edit1")
    build(config=cfg, plan=edited1, provider=provider, files=files)
    assert "action=incremental\n" in facts(edited1)
    assert f"watermark={second + 1}\n" in state.read_text(encoding="utf-8")
    assert source.stat().st_mtime == second + 1

    # Immediate reuse hit in the same second must still hit cache (no false clock rollback).
    _, _, hit, _ = _make_plan(root, "wm-hit")
    build(config=cfg, plan=hit, provider=provider, files=files)
    assert "action=reuse\n" in facts(hit)

    # Next edit at clock=second+1 must increment to second+2 instead of falling back to cold.
    clock.write_text(f"{second + 1}\n", encoding="utf-8")
    source.write_text("module dut; wire b; endmodule\n", encoding="utf-8")
    os.utime(source, times=(second, second))
    _, _, edited2, _ = _make_plan(root, "wm-edit2")
    build(config=cfg, plan=edited2, provider=provider, files=files)
    assert "action=incremental\n" in facts(edited2)
    assert f"watermark={second + 2}\n" in state.read_text(encoding="utf-8")
    assert source.stat().st_mtime == second + 2


def test_incremental_rejects_detach_with_config_error(tmp_path: Path) -> None:
    root = _setup_project(tmp_path / "proj")
    _write(
        root / "solouvm.conf.py",
        """
        CFG = {
            "simulators": [{"name": "vcs", "builtin": "vcs",
                            "overrides": {"build": "true", "run": "true", "version": "echo v1"}}],
            "top": "tb_top",
            "builds": {"default": {"incremental": True}},
        }
        """,
    )
    cfg, files, plan, provider = _make_plan(root, "inc-detach")
    with pytest.raises(ConfigError, match="incremental") as exc:
        run_regression(config=cfg, plan=plan, provider=provider, files=files, detach=True)
    assert exc.value.code == "CFG_INVALID"
    assert exc.value.hint is not None


def test_regress_input_lock_scope_compiled_vs_xezim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 1) Compiled backend (VCS): input lock held during build, released before sim and judge.
    vcs_root = _setup_project(tmp_path / "vcs_proj")
    vcs_trace = vcs_root / "lock_trace.txt"
    guard_rel = ".solouvm/build/.pre-build-hook.guard.lock"
    vcs_build = _write(
        vcs_root / "vcs_build.sh",
        f"""
        if [ -d "$SOLOUVM_ROOT/{guard_rel}" ]; then
            echo build=locked >> "$SOLOUVM_ROOT/lock_trace.txt"
        else
            echo build=unlocked >> "$SOLOUVM_ROOT/lock_trace.txt"
        fi
        cat <<'EOF' > simv
        #!/bin/sh
        if [ -d "$SOLOUVM_ROOT/{guard_rel}" ]; then
            echo sim=locked >> "$SOLOUVM_ROOT/lock_trace.txt"
        else
            echo sim=unlocked >> "$SOLOUVM_ROOT/lock_trace.txt"
        fi
        echo SOLOUVM_DONE status=pass
        EOF
        chmod +x simv
        """,
    )
    _write(
        vcs_root / "hooks" / "pre_hook_judge.py",
        f"""
        from pathlib import Path
        def hook(ctx):
            state = "locked" if (ctx.root / "{guard_rel}").is_dir() else "unlocked"
            with Path({str(vcs_trace)!r}).open("a", encoding="utf-8") as fh:
                fh.write(f"judge={{state}}\\n")
        """,
    )
    _write(
        vcs_root / "case.py",
        'from solouvm import Case\nCASES = [Case(name="smoke", expect=[])]\n',
    )
    _write(
        vcs_root / "solouvm.conf.py",
        f"""
        CFG = {{
            "simulators": [{{
                "name": "vcs", "builtin": "vcs",
                "overrides": {{"build": "bash {vcs_build}", "version": "echo mock-vcs"}},
            }}],
            "top": "tb_top",
            "builds": {{"default": {{"incremental": True}}}},
        }}
        """,
    )
    cfg, files, plan, provider = _make_plan(vcs_root, "lock-scope-vcs")
    _, _, code = run_regression(config=cfg, plan=plan, provider=provider, files=files, jobs=1)
    assert code == 0
    assert vcs_trace.read_text(encoding="utf-8").splitlines() == [
        "build=locked",
        # The job-level build runs after the shared build lock is released.
        "build=unlocked",
        "sim=unlocked",
        "judge=unlocked",
    ]

    # 2) Source-running backend (xezim): input lock stays held during sim, released before judge.
    xezim_root = _setup_project(tmp_path / "xezim_proj")
    xezim_trace = xezim_root / "lock_trace.txt"
    bin_dir = tmp_path / "xezim_bin"
    bin_dir.mkdir()
    stub_xezim = bin_dir / "xezim"
    stub_xezim.write_text(
        f"""#!/usr/bin/env python3
import os, sys
from pathlib import Path

args = sys.argv[1:]
if "-V" in args:
    print("xezim version 0.11.7")
    sys.exit(0)
guard = Path(os.environ["SOLOUVM_ROOT"]) / "{guard_rel}"
state = "locked" if guard.is_dir() else "unlocked"
if "--compile" in args:
    with open({str(xezim_trace)!r}, "a", encoding="utf-8") as fh:
        fh.write(f"build={{state}}\\n")
    sys.exit(0)
with open({str(xezim_trace)!r}, "a", encoding="utf-8") as fh:
    fh.write(f"sim={{state}}\\n")
if "--cache-dir" in args:
    cache = Path(args[args.index("--cache-dir") + 1])
    (cache / "design.xezbc").write_text("ok", encoding="utf-8")
print("UVM_INFO tb_top.sv(10) @ 0ns: reporter [RNTST] Running test smoke_test...")
print("--- UVM Report Summary ---")
print("** Report counts by severity")
print("UVM_INFO :    1")
print("UVM_WARNING :    0")
print("UVM_ERROR :    0")
print("UVM_FATAL :    0")
""",
        encoding="utf-8",
    )
    stub_xezim.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    _write(
        xezim_root / "hooks" / "pre_hook_judge.py",
        f"""
        from pathlib import Path
        def hook(ctx):
            state = "locked" if (ctx.root / "{guard_rel}").is_dir() else "unlocked"
            with Path({str(xezim_trace)!r}).open("a", encoding="utf-8") as fh:
                fh.write(f"judge={{state}}\\n")
        """,
    )
    _write(
        xezim_root / "case.py",
        "from solouvm import Case\n"
        'CASES = [Case(name="smoke", uvm_test="smoke_test", expect=[])]\n',
    )
    _write(
        xezim_root / "solouvm.conf.py",
        """
        CFG = {
            "simulators": [{"name": "xezim", "builtin": "xezim"}],
            "top": "tb_top",
            "uvm_test": "smoke_test",
            "builds": {"default": {"incremental": True}},
        }
        """,
    )
    xcfg, xfiles, xplan, xprovider = _make_plan(xezim_root, "lock-scope-xezim")
    _, _, xcode = run_regression(config=xcfg, plan=xplan, provider=xprovider, files=xfiles, jobs=1)
    assert xcode == 0
    assert xezim_trace.read_text(encoding="utf-8").splitlines() == [
        # Shared build and the job-level --compile both run under the input lock.
        "build=locked",
        "build=locked",
        "sim=locked",
        "judge=unlocked",
    ]


def _setup_hook_reuse_project(
    root: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    trust_no_output: bool | None = None,
) -> tuple[Path, Path, Path]:
    _write(root / "rtl" / "rtl_leaf.sv", "module rtl_leaf; endmodule\n")
    _write(root / "rtl" / "filelist.py", 'FILES = ["rtl_leaf.sv"]\n')
    _write(root / "tb" / "tb_top.sv", "module tb_top; rtl_leaf u_leaf(); endmodule\n")
    _write(root / "tb" / "filelist.py", 'FILES = ["tb_top.sv"]\n')
    _write(root / "case.py", 'from solouvm import Case\nCASES = [Case(name="smoke", expect=[])]\n')
    compile_log = root / "compile_runs.log"
    compile_script = _write(
        root / "compile_main.sh",
        f"""\
        #!/usr/bin/env bash
        echo "compile" >> {str(compile_log)!r}
        touch simv
        """,
    )
    compile_script.chmod(0o755)
    fake_backend = BACKENDS["fake"]
    compile_command = f"bash {shlex.quote(str(compile_script))}"
    monkeypatch.setitem(
        BACKENDS,
        "fake",
        replace(
            fake_backend,
            build=compile_command,
            build_with_libs=fake_backend.build_with_libs.replace(
                fake_backend.build, compile_command
            ),
        ),
    )
    hook_calls = root / "hook_calls.log"
    hook_file = _write(
        root / "hooks" / "pre_hook_build.py",
        f"""\
        from pathlib import Path
        def hook(ctx):
            with Path({str(hook_calls)!r}).open("a", encoding="utf-8") as fh:
                fh.write("v1\\n")
        """,
    )
    hooks_entry = (
        f'\n            "hooks": {{"pre_build": {{"trust_no_output": {trust_no_output!r}}}}},'
        if trust_no_output is not None
        else ""
    )
    _write(
        root / "solouvm.conf.py",
        f"""\
        CFG = {{
            "simulators": [{{
                "name": "fake",
                "builtin": "fake",
            }}],
            "top": "tb_top",
            "pkgs": {{
                "rtl": {{"path": "rtl"}},
                "tb": {{"path": "tb"}},
            }},
            "use": [use("rtl", lib=True), use("tb")],
            "builds": {{"default": {{"reuse": True}}}},{hooks_entry}
        }}
        """,
    )
    return compile_log, hook_calls, hook_file


def _make_pkg_plan(root: Path, run_id: str):
    cfg = load_config(root)
    cases = collect_cases(cfg)
    files = collect_project_files(cfg, auto_fetch=False)
    plan = build_plan(
        cases=cases,
        config=cfg,
        selection={"case": [], "seeds": "1"},
        run_id=run_id,
    )
    return cfg, files, plan, get_provider(cfg)


def test_pre_build_hook_default_trust_no_output_false_rebuilds_without_warning(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from solouvm.gen.libraries import library_dirs

    root = tmp_path / "proj"
    compile_log, hook_calls, _ = _setup_hook_reuse_project(root, monkeypatch)

    cfg1, files1, plan1, prov1 = _make_pkg_plan(root, "def-1")
    build(config=cfg1, plan=plan1, provider=prov1, files=files1)
    cap1 = capsys.readouterr()
    assert "hooks.pre_build.trust_no_output" not in cap1.err
    assert "hooks.pre_build.trust_no_output" not in cap1.out

    cfg2, files2, plan2, prov2 = _make_pkg_plan(root, "def-2")
    build(config=cfg2, plan=plan2, provider=prov2, files=files2)
    cap2 = capsys.readouterr()
    assert "hooks.pre_build.trust_no_output" not in cap2.err
    assert "hooks.pre_build.trust_no_output" not in cap2.out

    assert plan2.builds == plan1.builds
    assert len(hook_calls.read_text(encoding="utf-8").splitlines()) == 2
    assert len(compile_log.read_text(encoding="utf-8").splitlines()) == 2

    lib_dir = root / library_dirs(plan2, "default")["rtl"]
    main_dir = root / build_path("default", "fake", plan2.builds["default"])
    assert "run_id=def-2" in (lib_dir / "job.facts").read_text(encoding="utf-8")
    assert not (lib_dir / ".build-hook-key").exists()
    assert not (main_dir / ".build-hook-key").exists()

    ui.setup(json_mode=True)
    try:
        cfg3, files3, plan3, prov3 = _make_pkg_plan(root, "def-3")
        build(config=cfg3, plan=plan3, provider=prov3, files=files3)
    finally:
        ui.reset()
    cap3 = capsys.readouterr()
    events = [json.loads(line) for line in cap3.out.splitlines() if line.strip().startswith("{")]
    assert not any(ev.get("event") == "hook_trust_no_output" for ev in events)
    assert len(compile_log.read_text(encoding="utf-8").splitlines()) == 3


def test_pre_build_hook_default_run_and_regress_compile_only_in_build_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solouvm import pipeline
    from solouvm.gen import libraries

    root = tmp_path / "proj"
    compile_log, hook_calls, _ = _setup_hook_reuse_project(root, monkeypatch)
    library_log = root / "library_compiles.log"
    library_start = "printf 'library %s started\\n' \"$lib\""
    library_count = f"printf '%s\\n' \"$lib\" >> {shlex.quote(str(library_log))}"
    monkeypatch.setattr(
        libraries,
        "FAKE_LIB_SH",
        libraries.FAKE_LIB_SH.replace(library_start, f"{library_start}\n{library_count}"),
    )
    original_launch = pipeline._launch_make
    launches = []

    def check_stage_builds(**kwargs):
        run_id = kwargs["plan"].run_id
        count = 1 if run_id == "fresh-run" else 2
        assert compile_log.read_text().splitlines() == ["compile"] * count
        assert library_log.read_text().splitlines() == ["rtl"] * count
        launches.append((run_id, kwargs["try_num"], kwargs["wave"]))
        return original_launch(**kwargs)

    monkeypatch.setattr(pipeline, "_launch_make", check_stage_builds)
    cfg, files, plan, provider = _make_pkg_plan(root, "fresh-run")
    assert run(config=cfg, plan=plan, provider=provider, files=files) == 0

    _write(
        root / "case.py",
        """
        from solouvm import Case
        CASES = [Case(name="smoke", opts=["+SOLOUVM_FAKE_MODE=uvm_error"], retry=1)]
        """,
    )
    cfg, files, plan, provider = _make_pkg_plan(root, "fresh-regress")
    cfg.regress.retry_on = ["fail"]
    cfg.regress.wave_on_fail = "all"
    assert regress(config=cfg, plan=plan, provider=provider, files=files) == 1
    assert launches == [
        ("fresh-run", 1, False),
        ("fresh-regress", 1, False),
        ("fresh-regress", 2, False),
        ("fresh-regress", 3, True),
    ]
    assert compile_log.read_text().splitlines() == ["compile", "compile"]
    assert library_log.read_text().splitlines() == ["rtl", "rtl"]
    assert hook_calls.read_text().splitlines() == ["v1", "v1"]


def test_pre_build_hook_trusted_run_reuses_matching_key_and_rebuilds_mismatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solouvm.gen.libraries import library_dirs

    root = tmp_path / "proj"
    compile_log, hook_calls, _ = _setup_hook_reuse_project(root, monkeypatch, trust_no_output=True)
    stale_keys = []
    for run_id in ("key-cold", "key-warm", "key-mismatch"):
        cfg, files, plan, provider = _make_pkg_plan(root, run_id)
        if run_id == "key-mismatch":
            for key in stale_keys:
                key.write_text("wrong\n")
        assert run(config=cfg, plan=plan, provider=provider, files=files) == 0
        main = root / build_path("default", "fake", plan.builds["default"])
        library = root / library_dirs(plan, "default")["rtl"]
        stale_keys = [directory / ".build-hook-key" for directory in (main, library)]
        compiled_run = "key-cold" if run_id == "key-warm" else run_id
        for directory in (main, library):
            assert f"run_id={compiled_run}\n" in (directory / "job.facts").read_text()
        count = 2 if run_id == "key-mismatch" else 1
        assert compile_log.read_text().splitlines() == ["compile"] * count
    assert hook_calls.read_text().splitlines() == ["v1", "v1", "v1"]


def test_pre_build_hook_consume_checks_library_receipt_and_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solouvm.gen.libraries import LIB_JOB, library_dirs, reuse_receipt_dir

    root = tmp_path / "proj"
    _setup_hook_reuse_project(root, monkeypatch)
    cfg, files, plan, provider = _make_pkg_plan(root, "fresh-consume")
    build(config=cfg, plan=plan, provider=provider, files=files)
    main = build_path("default", "fake", plan.builds["default"])
    library = library_dirs(plan, "default")["rtl"]
    receipt_dir = reuse_receipt_dir(plan, "default")
    main_receipt = f"{receipt_dir}/main"
    lib_receipt = f"{receipt_dir}/lib-rtl"
    marker = root / library / ".reuse-built"
    library_key = root / library / ".build-hook-key"
    outputs = BACKENDS["fake"].lib_outputs

    def consume(*flags: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                "bash",
                LIB_JOB,
                "consume",
                *flags,
                "--reuse",
                "none",
                "",
                main_receipt,
                "",
                str(root.resolve()),
                str(len(outputs)),
                *outputs,
                main,
                "5",
                library,
                "--",
                "echo",
                "simulated",
            ],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )

    for policy in ("--fresh-build", "--rebuild-now"):
        assert marker.read_text().strip() == lib_receipt
        accepted = consume(policy)
        assert accepted.returncode == 0, accepted.stderr
        assert accepted.stdout == "simulated\n"
        marker.write_text(f"{main_receipt}\n")
        stale = consume(policy)
        assert stale.returncode == 2
        assert "expected a fresh dependency build for this run" in stale.stderr
        assert stale.stdout == ""
        marker.write_text(f"{lib_receipt}\n")
        library_key.write_text("unexpected-key\n")
        keyed = consume(policy)
        assert keyed.returncode == 2
        assert "expected a fresh dependency build for this run" in keyed.stderr
        assert keyed.stdout == ""
        library_key.unlink()

    (root / main / ".build-hook-key").write_text("expected-key\n")
    library_key.write_text("wrong-key\n")
    mismatch = consume("--fresh-build", "--hook-key", "expected-key")
    assert mismatch.returncode == 2
    assert "dependency .build-hook-key missing or mismatched" in mismatch.stderr
    assert mismatch.stdout == ""
    library_key.write_text("expected-key\n")
    accepted = consume("--fresh-build", "--hook-key", "expected-key")
    assert accepted.returncode == 0, accepted.stderr
    assert accepted.stdout == "simulated\n"


def test_pre_build_hook_trust_no_output_caches_and_emits_warning_and_json_event(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from solouvm import hooks as solouvm_hooks
    from solouvm.gen.libraries import library_dirs

    root = tmp_path / "proj"
    compile_log, hook_calls, hook_file = _setup_hook_reuse_project(
        root, monkeypatch, trust_no_output=True
    )
    digest1 = hashlib.sha256(hook_file.read_bytes()).hexdigest()
    expected_key1 = f"{digest1}:trust-no-output"

    # Disabling hooks selects a separate build key. Warm that cache before counting compiles.
    solouvm_hooks.set_enabled(False)
    try:
        cfg_warm, files_warm, plan_warm, prov_warm = _make_pkg_plan(root, "no-hooks-warm")
        build(config=cfg_warm, plan=plan_warm, provider=prov_warm, files=files_warm)
    finally:
        solouvm_hooks.reset()
    no_hooks_lib_dir = root / library_dirs(plan_warm, "default")["rtl"]
    compile_log.unlink()
    capsys.readouterr()

    # Run 1: builds library + main, records .build-hook-key, emits 1 human warning.
    cfg1, files1, plan1, prov1 = _make_pkg_plan(root, "trust-1")
    cold = build(config=cfg1, plan=plan1, provider=prov1, files=files1)
    cap1 = capsys.readouterr()
    warn1 = [ln for ln in cap1.err.splitlines() if "hooks.pre_build.trust_no_output" in ln]
    assert len(warn1) == 1
    assert "build/dw" in warn1[0]
    assert len(compile_log.read_text(encoding="utf-8").splitlines()) == 1
    assert "build_reused_unverified" not in cold
    audit = {
        "trust_no_output": True,
        "hook_key": expected_key1,
        "trust_no_output_modes": ["default"],
    }
    assert cold["build_hook"] == audit
    assert json.loads((run_dir(root, "trust-1") / "build-hook.json").read_text()) == audit

    lib_dir = root / library_dirs(plan1, "default")["rtl"]
    main_dir = root / build_path("default", "fake", plan1.builds["default"])
    assert (lib_dir / ".build-hook-key").read_text(encoding="utf-8").strip() == expected_key1
    assert (main_dir / ".build-hook-key").read_text(encoding="utf-8").strip() == expected_key1
    assert "run_id=trust-1" in (lib_dir / "job.facts").read_text(encoding="utf-8")

    # Run 2: hits cache for both library and main, emits 1 human warning.
    cfg2, files2, plan2, prov2 = _make_pkg_plan(root, "trust-2")
    build(config=cfg2, plan=plan2, provider=prov2, files=files2)
    cap2 = capsys.readouterr()
    warn2 = [ln for ln in cap2.err.splitlines() if "hooks.pre_build.trust_no_output" in ln]
    assert len(warn2) == 1
    assert len(hook_calls.read_text(encoding="utf-8").splitlines()) == 2
    assert len(compile_log.read_text(encoding="utf-8").splitlines()) == 1
    assert "run_id=trust-1" in (lib_dir / "job.facts").read_text(encoding="utf-8")

    # Run 3 (--json): hits cache, emits structured JSON event and no human warning.
    ui.setup(json_mode=True)
    try:
        cfg3, files3, plan3, prov3 = _make_pkg_plan(root, "trust-3")
        warm = build(config=cfg3, plan=plan3, provider=prov3, files=files3)
    finally:
        ui.reset()
    cap3 = capsys.readouterr()
    assert "hooks.pre_build.trust_no_output" not in cap3.err
    trust_events = [
        ev
        for line in cap3.out.splitlines()
        if line.strip().startswith("{")
        and (ev := json.loads(line)).get("event") == "hook_trust_no_output"
    ]
    assert len(trust_events) == 1
    ev = trust_events[0]
    assert ev["run_id"] == "trust-3"
    assert ev["phase"] == "pre"
    assert ev["stage"] == "build"
    assert ev["path"] == "hooks/pre_hook_build.py"
    assert ev["setting"] == "hooks.pre_build.trust_no_output"
    assert "build/dw" in ev["reason"]
    assert ev["hook_key"] == expected_key1
    assert ev["modes"] == ["default"]
    assert warm["build_hook"] == audit
    assert warm["build_reused_unverified"] is True
    assert len(warm["build_reuse_warnings"]) == 2
    assert all(
        "hooks.pre_build.trust_no_output" in warning and expected_key1 in warning
        for warning in warm["build_reuse_warnings"]
    )
    assert len(compile_log.read_text(encoding="utf-8").splitlines()) == 1
    assert "run_id=trust-1" in (lib_dir / "job.facts").read_text(encoding="utf-8")

    # Run 4: hook content changes -> warning continues, hook key changes -> rebuilds lib & main.
    hook_file.write_text(
        hook_file.read_text(encoding="utf-8").replace("v1", "v2"), encoding="utf-8"
    )
    digest2 = hashlib.sha256(hook_file.read_bytes()).hexdigest()
    expected_key2 = f"{digest2}:trust-no-output"
    assert expected_key2 != expected_key1

    cfg4, files4, plan4, prov4 = _make_pkg_plan(root, "trust-4")
    build(config=cfg4, plan=plan4, provider=prov4, files=files4)
    lib_dir = root / library_dirs(plan4, "default")["rtl"]
    main_dir = root / build_path("default", "fake", plan4.builds["default"])
    cap4 = capsys.readouterr()
    warn4 = [ln for ln in cap4.err.splitlines() if "hooks.pre_build.trust_no_output" in ln]
    assert len(warn4) == 1
    assert len(compile_log.read_text(encoding="utf-8").splitlines()) == 2
    assert "run_id=trust-4" in (lib_dir / "job.facts").read_text(encoding="utf-8")
    assert (lib_dir / ".build-hook-key").read_text(encoding="utf-8").strip() == expected_key2
    assert (main_dir / ".build-hook-key").read_text(encoding="utf-8").strip() == expected_key2

    # Run 5: --rebuild still forces rebuild of both library and main.
    cfg5, files5, plan5, prov5 = _make_pkg_plan(root, "trust-5")
    forced = build(config=cfg5, plan=plan5, provider=prov5, files=files5, rebuild=True)
    cap5 = capsys.readouterr()
    assert len([ln for ln in cap5.err.splitlines() if "hooks.pre_build.trust_no_output" in ln]) == 1
    assert "--rebuild forces compilation" in cap5.err
    assert "trusting" not in cap5.err
    assert "build_reused_unverified" not in forced
    assert forced["build_hook"]["trust_no_output_modes"] == []
    assert len(compile_log.read_text(encoding="utf-8").splitlines()) == 3
    assert "run_id=trust-5" in (lib_dir / "job.facts").read_text(encoding="utf-8")

    # Run 6: --no-hooks skips the hook and reuses the warmed cache.
    calls_before = len(hook_calls.read_text(encoding="utf-8").splitlines())
    solouvm_hooks.set_enabled(False)
    try:
        cfg6, files6, plan6, prov6 = _make_pkg_plan(root, "trust-6")
        build(config=cfg6, plan=plan6, provider=prov6, files=files6)
    finally:
        solouvm_hooks.reset()
    cap6 = capsys.readouterr()
    assert "hooks.pre_build.trust_no_output" not in cap6.err
    assert len(hook_calls.read_text(encoding="utf-8").splitlines()) == calls_before
    assert len(compile_log.read_text(encoding="utf-8").splitlines()) == 3
    assert "run_id=trust-5" in (lib_dir / "job.facts").read_text(encoding="utf-8")
    assert "run_id=no-hooks-warm" in (no_hooks_lib_dir / "job.facts").read_text(encoding="utf-8")


@pytest.mark.parametrize("raises", [False, True])
def test_pre_build_hook_trust_no_output_rejects_tree_errors(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    raises: bool,
) -> None:
    from solouvm import pipeline
    from solouvm.gen.libraries import library_dirs

    root = tmp_path / "proj"
    compile_log, _, _ = _setup_hook_reuse_project(root, monkeypatch, trust_no_output=True)
    cfg, files, plan, provider = _make_pkg_plan(root, "tree-warm")
    build(config=cfg, plan=plan, provider=provider, files=files)
    capsys.readouterr()
    (root / "build" / "dw").mkdir(parents=True)
    original_b_tree = pipeline._b_tree

    def failed_fingerprint(transport, directory):
        if directory.endswith("/build/dw"):
            if raises:
                raise InfraError("tree probe timed out")
            return None
        return original_b_tree(transport, directory)

    monkeypatch.setattr(pipeline, "_b_tree", failed_fingerprint)
    cfg, files, plan, provider = _make_pkg_plan(root, "tree-failed")
    payload = build(config=cfg, plan=plan, provider=provider, files=files)
    captured = capsys.readouterr()
    assert "could not fingerprint pre:build hook output (build/dw)" in captured.err
    assert "trusting" not in captured.err
    assert payload["build_hook"] == {
        "trust_no_output": True,
        "hook_key": None,
        "trust_no_output_modes": [],
    }
    assert "build_reused_unverified" not in payload
    assert compile_log.read_text().splitlines() == ["compile", "compile"]
    library = root / library_dirs(plan, "default")["rtl"]
    assert "run_id=tree-failed" in (library / "job.facts").read_text()
    assert not (library / ".build-hook-key").exists()
    main = root / build_path("default", "fake", plan.builds["default"])
    assert not (main / ".build-hook-key").exists()

    cfg, files, plan, provider = _make_pkg_plan(root, "tree-error-run")
    assert run(config=cfg, plan=plan, provider=provider, files=files) == 0
    assert compile_log.read_text().splitlines() == ["compile"] * 3


def test_pre_build_hook_trust_no_output_reports_and_gates_actual_run_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solouvm.report.gates import gate_report
    from solouvm.report.html import render_html

    root = tmp_path / "proj"
    compile_log, hook_calls, hook_file = _setup_hook_reuse_project(
        root, monkeypatch, trust_no_output=True
    )
    config_path = root / "solouvm.conf.py"
    config_text = config_path.read_text().replace(
        '"top": "tb_top",',
        '"top": "tb_top", "gates": {"strict": {"max_unverified_build_reuse": 0}},',
    )
    for package in ("rtl", "tb"):
        config_text = config_text.replace(
            f'"path": "{package}"', f'"path": "{package}", "b_path": {str(root / package)!r}'
        )
    config_path.write_text(config_text)
    expected_key = f"{hashlib.sha256(hook_file.read_bytes()).hexdigest()}:trust-no-output"
    for run_id in ("gate-cold", "gate-warm"):
        cfg, files, plan, provider = _make_pkg_plan(root, run_id)
        results, _, code = run_regression(config=cfg, plan=plan, provider=provider, files=files)
        assert code == 0
        assert [result.status for result in results] == ["pass"]
        assert compile_log.read_text().splitlines() == ["compile"]

    cold = read_results_json(run_dir(root, "gate-cold") / "results.json")
    assert "build_reused_unverified" not in cold
    assert hook_calls.read_text().splitlines() == ["v1", "v1"]
    directory = run_dir(root, "gate-warm")
    warm = read_results_json(directory / "results.json")
    assert warm["build_reused_unverified"] is True
    assert len(warm["build_reuse_warnings"]) == 2
    assert all(
        reason.startswith("hooks.pre_build.trust_no_output ") and expected_key in reason
        for reason in warm["build_reuse_warnings"]
    )
    for report in (
        (directory / "results.txt").read_text(),
        render_html(warm),
        (directory / "junit.xml").read_text(),
    ):
        assert "hooks.pre_build.trust_no_output" in report
        assert expected_key in report

    verdict = gate_report(cfg, "gate-warm", plan, "strict", baseline="gate-cold")
    assert verdict["gate"]["status"] == "fail"
    assert [trigger["rule"] for trigger in verdict["gate"]["triggers"]] == [
        "max_unverified_build_reuse"
    ]


def test_pre_build_hook_trust_no_output_excludes_incremental_mode(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = _setup_project(tmp_path / "proj")
    compile_log = root / "compile.log"
    compiler = _write(
        root / "compile.sh",
        f"""
        echo compile >> {shlex.quote(str(compile_log))}
        printf '#!/bin/sh\\necho SOLOUVM_DONE status=pass\\n' > simv
        chmod +x simv
        """,
    )
    _write(root / "hooks" / "pre_hook_build.py", "def hook(ctx):\n    pass\n")
    _write(
        root / "case.py",
        """
        from solouvm import Case
        CASES = [Case(name="smoke", expect=[]), Case(name="native", build="native", expect=[])]
        """,
    )
    _write(
        root / "solouvm.conf.py",
        f"""
        CFG = {{
            "simulators": [{{
                "name": "vcs", "builtin": "vcs",
                "overrides": {{"build": "bash {compiler}", "version": "echo mock-version"}},
            }}],
            "top": "tb_top",
            "hooks": {{"pre_build": {{"trust_no_output": True}}}},
            "builds": {{"default": {{"reuse": True}}, "native": {{"incremental": True}}}},
        }}
        """,
    )
    ui.setup(json_mode=True)
    try:
        for run_id in ("mixed-cold", "mixed-warm"):
            cfg, files, plan, provider = _make_plan(root, run_id)
            payload = build(config=cfg, plan=plan, provider=provider, files=files)
    finally:
        ui.reset()
    captured = capsys.readouterr()
    events = [json.loads(line) for line in captured.out.splitlines() if line.startswith("{")]
    assert [event["modes"] for event in events if event.get("event") == "hook_trust_no_output"] == [
        ["default"],
        ["default"],
    ]
    assert "does not apply to incremental modes; forcing rebuild for native" in captured.err
    assert payload["build_hook"]["trust_no_output_modes"] == ["default"]
    assert len(payload["build_reuse_warnings"]) == 1
    assert compile_log.read_text().splitlines() == ["compile", "compile", "compile"]
    native = root / build_path("native", "vcs", plan.builds["native"])
    assert "run_id=mixed-warm" in (native / "job.facts").read_text()
    assert "action=cold\n" in (native / ".native-state").read_text()
    assert not (native / ".build-hook-key").exists()

    for count, run_id, selection in (
        (4, "mixed-run", None),
        (5, "native-only-run", ["native"]),
    ):
        cfg, files, plan, provider = _make_plan(root, run_id, case_patterns=selection)
        assert run(config=cfg, plan=plan, provider=provider, files=files) == 0
        assert compile_log.read_text().splitlines() == ["compile"] * count


def test_pre_build_hook_key_is_rechecked_for_run_retry_wave_and_standalone_make(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from solouvm import pipeline
    from solouvm.gen.libraries import library_dirs

    root = tmp_path / "proj"
    compile_log, _, hook_file = _setup_hook_reuse_project(root, monkeypatch, trust_no_output=True)
    _write(
        root / "case.py",
        """
        from solouvm import Case
        CASES = [Case(name="smoke", opts=["+SOLOUVM_FAKE_MODE=uvm_error"], retry=1)]
        """,
    )
    cfg, files, plan, provider = _make_pkg_plan(root, "recheck")
    cfg.regress.retry_on = ["fail"]
    cfg.regress.wave_on_fail = "all"
    original_launch = pipeline._launch_make
    expected_key = f"{hashlib.sha256(hook_file.read_bytes()).hexdigest()}:trust-no-output"
    launches = []

    def damage_before_make(**kwargs):
        main = root / build_path("default", "fake", plan.builds["default"])
        library = root / library_dirs(plan, "default")["rtl"]
        for directory in (main, library):
            assert (directory / ".build-hook-key").read_text().strip() == expected_key
        launches.append((kwargs["try_num"], kwargs["wave"]))
        if kwargs["try_num"] == 2:
            (main / ".build-hook-key").write_text("wrong\n")
        else:
            (main / ".build-hook-key").unlink()
        (library / ".build-hook-key").write_text("wrong\n")
        return original_launch(**kwargs)

    monkeypatch.setattr(pipeline, "_launch_make", damage_before_make)
    results, payload, code = run_regression(config=cfg, plan=plan, provider=provider, files=files)
    assert code == 1
    assert [result.status for result in results] == ["fail"]
    assert launches == [(1, False), (2, False), (3, True)]
    assert "build_reused_unverified" not in payload
    assert compile_log.read_text().splitlines() == ["compile"] * 4
    diagnostics = (run_dir(root, plan.run_id) / "launch.log").read_text()
    assert ".build-hook-key missing or unreadable; rebuilding" in diagnostics
    assert ".build-hook-key mismatched; rebuilding" in diagnostics

    main = root / build_path("default", "fake", plan.builds["default"])
    library = root / library_dirs(plan, "default")["rtl"]
    for directory in (main, library):
        assert (directory / ".build-hook-key").read_text().strip() == expected_key
    standalone = subprocess.run(
        ["make", "-f", str(run_dir(root, plan.run_id) / "run.mk"), "regress", "TRY=4"],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )
    assert standalone.returncode == 0, standalone.stdout + standalone.stderr
    assert compile_log.read_text().splitlines() == ["compile"] * 5
    assert not (main / ".build-hook-key").exists()
    assert not (library / ".build-hook-key").exists()


class _GrowingRemoteTransport:
    """Minimal remote transport exposing awk-style line reads and a flush probe."""

    kind = "ssh"

    def __init__(self, path: Path) -> None:
        self.path = path

    def read_lines(self, path, *, lines=None, keywords=None):
        items = self.path.read_text(encoding="utf-8").split("\n")
        if items and items[-1] == "":
            items.pop()
        for lineno, text in enumerate(items, 1):
            if lines is not None and not lines[0] <= lineno <= lines[1]:
                continue
            yield lineno, text

    def last_line_complete(self, path) -> bool:
        return self.path.read_bytes().endswith(b"\n")

    def line_count(self, path) -> int:
        return sum(1 for _ in self.read_lines(path))


def test_remote_log_tailer_waits_for_partially_written_line(tmp_path: Path) -> None:
    log = _write(tmp_path / "build.log", "ERR")
    tailer = _LogTailer(_GrowingRemoteTransport(log), tmp_path)

    assert tailer.drain("build.log") == []
    log.write_text("ERROR bad\nend\n", encoding="utf-8")
    assert tailer.drain("build.log") == ["ERROR bad", "end"]
    assert tailer.drain("build.log") == []

    log.write_text("ERROR bad\nend\npartial", encoding="utf-8")
    assert tailer.drain("build.log") == []
    assert tailer.drain("build.log", flush=True) == ["partial"]


@pytest.mark.parametrize("remote", [True, False])
def test_tailer_detects_larger_rewrite_with_same_line_count(tmp_path: Path, remote) -> None:
    log = _write(tmp_path / "sim.log", "a\nb\n")
    transport = _GrowingRemoteTransport(log) if remote else LocalTransport(tmp_path)
    tailer = _LogTailer(transport, tmp_path)
    assert tailer.drain("sim.log") == ["a", "b"]
    log.write_text("UVM_FATAL boom\nend\n")
    assert tailer.drain("sim.log") == ["UVM_FATAL boom", "end"]
    assert tailer.drain("sim.log", flush=True) == []


def test_remote_tailer_flushes_across_batches_after_rotation(tmp_path: Path) -> None:
    log = _write(tmp_path / "sim.log", "old\n" * 30)
    tailer = _LogTailer(_GrowingRemoteTransport(log), tmp_path)
    assert tailer.drain("sim.log") == ["old"] * 30
    lines = [str(index) for index in range(4010)]
    log.write_text("\n".join(lines))
    assert tailer.drain("sim.log", flush=True) == lines


def test_remote_log_tailer_restarts_after_log_rotation(tmp_path: Path) -> None:
    log = _write(tmp_path / "sim.log", "a\nb\nc\n")
    tailer = _LogTailer(_GrowingRemoteTransport(log), tmp_path)
    assert tailer.drain("sim.log") == ["a", "b", "c"]

    log.write_text("new1\nnew2\n", encoding="utf-8")
    assert tailer.drain("sim.log") == ["new1", "new2"]
    log.write_text("new1\nnew2\nnew3\n", encoding="utf-8")
    assert tailer.drain("sim.log") == ["new3"]


def test_remote_log_tailer_streams_split_lines_without_loss(tmp_path: Path) -> None:
    log = _write(tmp_path / "sim.log", "")
    tailer = _LogTailer(_GrowingRemoteTransport(log), tmp_path)
    expected = [f"line{index}" for index in range(40)]
    collected: list[str] = []
    text = ""
    for index, line in enumerate(expected):
        for piece in (line[:3], line[3:]):
            text += piece
            log.write_text(text, encoding="utf-8")
            collected.extend(tailer.drain("sim.log"))
        if index < len(expected) - 1:
            text += "\n"
            log.write_text(text, encoding="utf-8")
            collected.extend(tailer.drain("sim.log"))
    collected.extend(tailer.drain("sim.log", flush=True))
    assert collected == expected
