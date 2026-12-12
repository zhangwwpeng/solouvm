"""Tests for solouvm.init (task 24, Z-01, U-03, AI-03, AI-12)."""

from __future__ import annotations

import json
import os
import runpy
import subprocess
from collections import defaultdict
from pathlib import Path

import pytest

from solouvm.backends import fake_sim_source, get_backend
from solouvm.cli import main
from solouvm.cli_parser import build_parser
from solouvm.collect.cases import collect_cases
from solouvm.collect.files import collect_files, load_filelist
from solouvm.collect.pkg import resolve_pkgs
from solouvm.config.load import load_config
from solouvm.errors import ConfigError
from solouvm.gen.filelist import write_filelists
from solouvm.gen.makefile import render_entry_makefile, render_run_mk
from solouvm.gen.scripts import render_run_job
from solouvm.init import (
    GITIGNORE_ENTRIES,
    SUPPORTED_AGENTS_FRAMEWORKS,
    init_dvlib_project,
    init_from_existing,
    init_project,
    validate_dvlib_name,
)
from solouvm.judge.facts import read_facts
from solouvm.judge.rules import decide
from solouvm.judge.scan import scan
from solouvm.model import validate_records
from solouvm.plan import build_plan
from solouvm.uvmgen import find_svh_inconsistencies, lint_style, load_tbspec, uvm_sync


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


def _existing_args(root: Path) -> list[str]:
    return [
        "-c",
        str(root),
        "--no-hooks",
        "--json",
        "init",
        "--from-existing",
        "--dotf",
        "sim/rtl.f",
        "--top-dotf",
        "sim/top.f",
        "--dotf-mode",
        "F",
        "--top",
        "tb_top",
        "--uvm-test",
        "existing_smoke",
        "--compile-opts=-DTEST='hello world'",
        "--sim-opts=+UVM_VERBOSITY=UVM_HIGH",
    ]


def _existing_project(root: Path) -> None:
    (root / "rtl").mkdir()
    (root / "sim").mkdir()
    (root / "rtl" / "design_pkg.sv").write_text("package design_pkg; endpackage\n")
    (root / "sim" / "rtl.f").write_text("-F nested.f\n")
    (root / "sim" / "nested.f").write_text("../rtl/design_pkg.sv\n")
    (root / "sim" / "top.f").write_text("-F nested-top.f\n")
    (root / "sim" / "nested-top.f").write_text("tb_top.sv\nbinds.sv\n")
    (root / "sim" / "tb_top.sv").write_text("module tb_top; import design_pkg::*; endmodule\n")
    (root / "sim" / "binds.sv").write_text("module monitor; endmodule\nbind tb_top monitor m();\n")
    (root / "Makefile").write_bytes(b"existing:\r\n\t@true\r\n")


def test_init_from_existing_cli_preserves_makefile_and_group_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _existing_project(tmp_path)
    (tmp_path / ".gitignore").symlink_to("missing-ignore")
    nested = tmp_path / "sim" / "nested.f"
    nested.write_text("# variable in a nested .f\n$ONBOARD_RTL/design_pkg.sv\n")
    monkeypatch.setenv("ONBOARD_RTL", str(tmp_path / "rtl"))
    original = _snapshot_tree(tmp_path)

    assert main(_existing_args(tmp_path)) == 0
    monkeypatch.delenv("ONBOARD_RTL")
    current = _snapshot_tree(tmp_path)
    assert {name: current[name] for name in original} == original
    assert set(current) - set(original) == {
        "solouvm.conf.py",
        "filelist.py",
        "case.py",
        "tbspec.py",
    }
    assert (tmp_path / ".gitignore").is_symlink()
    cfg = load_config(tmp_path)
    assert cfg.builds["default"].compile_opts == ["-DTEST=hello world"]
    assert cfg.run.opts == ["+UVM_VERBOSITY=UVM_HIGH"]
    (smoke,) = collect_cases(cfg)
    assert smoke.uvm_test == "existing_smoke"
    assert smoke.seeds == [1]
    assert load_tbspec(tmp_path).envs == ()
    assert [(entry.group, entry.pkg_path) for entry in resolve_pkgs(cfg).entries] == [
        ("rtl", "rtl/design_pkg.sv"),
        ("top", "sim/tb_top.sv"),
        ("top", "sim/binds.sv"),
    ]
    cli = ["--no-hooks", "-c", str(tmp_path), "--json"]
    capsys.readouterr()
    assert main([*cli, "validate"]) == 0
    assert json.loads(capsys.readouterr().out)["data"]["error_count"] == 0
    assert main([*cli, "plan", "--seed", "1"]) == 0
    assert [job["job_id"] for job in json.loads(capsys.readouterr().out)["data"]["jobs"]] == [
        "smoke__1"
    ]
    assert main([*cli, "regress", "--case", "smoke", "--seed", "1"]) == 0
    assert main(_existing_args(tmp_path)) == 2


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ("-F rtl.f", "cyclic"),
        ("../../outside.sv", "escapes pkg root"),
        ("$MISSING_ONBOARD_RTL/design.sv", "undefined environment variable"),
        ("-y vendor", "unsupported -y"),
        ("-sverilog", "unsupported option"),
    ],
)
def test_init_from_existing_preflight_error_reports_file_and_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    entry: str,
    message: str,
) -> None:
    _existing_project(tmp_path)
    monkeypatch.delenv("MISSING_ONBOARD_RTL", raising=False)
    (tmp_path / "sim" / "nested.f").write_text(f"# preflight\n{entry}\n")
    original = _snapshot_tree(tmp_path)
    assert main(_existing_args(tmp_path)) == 2
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["file"].endswith("/sim/nested.f")
    assert error["line"] == 2
    assert message in error["message"]
    assert _snapshot_tree(tmp_path) == original


@pytest.mark.parametrize("in_dotf", [False, True])
def test_existing_pkg_splits_compound_defines(tmp_path: Path, in_dotf: bool) -> None:
    init_project(root=tmp_path, bare=True)
    (tmp_path / "design.sv").write_text("module design; endmodule\n")
    entries = ["+define+FOO+BAR=1", "design.sv"]
    if in_dotf:
        (tmp_path / "design.f").write_text("\n".join(entries) + "\n")
        entries = ["-f design.f"]
    (tmp_path / "filelist.py").write_text(f"FILES = {entries!r}\n")
    resolution = resolve_pkgs(load_config(tmp_path))
    assert [directive.value for directive in resolution.directives["defines"]] == ["FOO", "BAR=1"]


def test_init_from_existing_normalizes_paths_from_symlink_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    _existing_project(root)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    (root / "rtl" / "inc").mkdir()
    (root / "rtl" / "cells.v").write_text("module cells; endmodule\n")
    (root / "rtl" / "logic.sv").write_text("module logic_dut; endmodule\n")
    (root / "rtl" / "sub").mkdir()
    (root / "sim" / "rtl-link").symlink_to("../rtl/sub", target_is_directory=True)
    (root / "sim" / "nested.f").write_text(
        "+define+FOO+BAR=1\n+incdir+$ONBOARD_INC\n-v ../rtl/cells.v\n"
        "rtl-link/../design_*.sv\n../rtl/logic.sv\n"
    )
    monkeypatch.setenv("ONBOARD_INC", str(alias / "sim" / "rtl-link" / ".." / "inc"))
    init_from_existing(
        root=alias,
        simulator="fake",
        dotf=[str(root.resolve() / "sim" / "rtl.f")],
        top_dotf=["sim/top.f"],
        dotf_mode="F",
        top="tb_top",
        uvm_test="existing_smoke",
        compile_opts="",
        sim_opts="",
        seed=1,
    )
    monkeypatch.delenv("ONBOARD_INC")
    groups = runpy.run_path(str(root / "filelist.py"))["FILES"]
    assert groups["rtl"] == [
        "+define+FOO+BAR=1",
        "+incdir+rtl/inc",
        "-v rtl/cells.v",
        "'rtl/design_*.sv'",
        "rtl/logic.sv",
    ]
    resolution = resolve_pkgs(load_config(root))
    assert [entry.pkg_path for entry in resolution.entries if entry.group == "rtl"] == [
        "rtl/design_pkg.sv",
        "rtl/logic.sv",
    ]
    assert [directive.value for directive in resolution.directives["defines"]] == ["FOO", "BAR=1"]


@pytest.mark.parametrize("json_mode", [False, True])
def test_init_from_existing_warns_and_skips_empty_expanded_group(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    json_mode: bool,
) -> None:
    _existing_project(tmp_path)
    (tmp_path / "sim" / "rtl.f").write_text("-F $EMPTY_SUB_F\n")
    (tmp_path / "sim" / "empty.f").write_text("# no entries\n")
    monkeypatch.setenv("EMPTY_SUB_F", "empty.f")
    args = _existing_args(tmp_path)
    if not json_mode:
        args.remove("--json")
    assert main(args) == 0
    captured = capsys.readouterr()
    if json_mode:
        assert any(
            msg.startswith("warning: skipping empty group 'rtl'")
            for msg in json.loads(captured.out)["data"]["preflight"]
        )
    else:
        assert "[warn]" in captured.err
        assert "skipping empty group 'rtl'" in captured.err
    groups = runpy.run_path(str(tmp_path / "filelist.py"))["FILES"]
    assert "rtl" not in groups
    assert groups["top"] == ["-F sim/top.f"]


def test_init_from_existing_rolls_back_exclusive_install(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _existing_project(tmp_path)
    original = _snapshot_tree(tmp_path)
    real_link = os.link

    def link(source: Path, destination: Path) -> None:
        if destination.name == "filelist.py":
            destination.symlink_to("concurrent-file")
            raise FileExistsError(str(destination))
        real_link(source, destination)

    monkeypatch.setattr("solouvm.init.os.link", link)
    assert main(_existing_args(tmp_path)) == 2
    assert _snapshot_tree(tmp_path) == original
    assert (tmp_path / "filelist.py").readlink() == Path("concurrent-file")
    assert not list(tmp_path.glob(".solouvm-onboard-*"))
    assert main(_existing_args(tmp_path)) == 2


def test_init_full_project_validates_and_lints_clean(tmp_path: Path) -> None:
    created = init_project(root=tmp_path)
    assert "solouvm.conf.py" in created
    assert "filelist.py" in created
    assert "tbspec.py" in created
    assert "case.py" in created
    assert "docs/verif/system.md" in created
    assert "rtl/axi_slv_dummy.sv" in created
    assert "Makefile" in created
    assert ".gitignore" in created
    assert "verif/tb/tb_top.sv" in created
    assert "verif/tb/binds.sv" in created
    assert "verif/tests/axi/axi_smoke_test.sv" in created

    cfg = load_config(tmp_path)
    assert cfg.active_simulator == "fake"
    assert cfg.top == "tb_top"

    fl = collect_files(tmp_path, load_filelist(tmp_path))
    assert "rtl/axi_slv_dummy.sv" in fl.groups["rtl"]
    assert "verif/tb/tb_top.sv" in fl.groups["top"]
    assert "verif/agents/axi/axi_if.sv" in fl.groups["tb"]
    assert "verif/tests/axi/axi_test_pkg.sv" in fl.groups["tb"]

    spec = load_tbspec(tmp_path)
    assert len(spec.envs) == 1 and spec.envs[0].name == "axi"
    assert find_svh_inconsistencies(tmp_path) == []
    assert lint_style(tmp_path) == []

    sync_report = uvm_sync(tmp_path, dry_run=True)
    assert sync_report.created == []
    assert sync_report.updated == []
    assert sync_report.modified_outside == []
    assert sync_report.extra_files == []

    cases = collect_cases(cfg)
    assert len(cases) == 1
    case = cases[0]
    assert case.stage == "wip"
    assert case.intent
    assert case.method
    assert case.spec_refs
    assert len(case.expect) == 2
    assert "+SOLOUVM_FAKE_SCB=AXI_SCB:10" in case.opts
    validate_records(case)

    plan = build_plan(cases=cases, config=cfg, run_id="20261118-000001-init")
    assert len(plan.jobs) >= 1


def test_init_fake_project_runs_and_judges_pass(tmp_path: Path) -> None:
    init_project(root=tmp_path)
    cfg = load_config(tmp_path)
    fl = collect_files(tmp_path, load_filelist(tmp_path))
    cases = collect_cases(cfg)
    backend = get_backend(cfg.active_simulator)
    run_id = "20261118-000002-init"
    plan = build_plan(cases=cases, config=cfg, run_id=run_id)
    build_keys = {"default": "init00000001"}
    build_dirs = {"default": ".solouvm/build/default/fake/init00000001"}

    bin_dir = tmp_path / ".solouvm" / "gen" / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    run_job_sh = bin_dir / "run_job.sh"
    run_job_sh.write_text(render_run_job(), encoding="utf-8")
    run_job_sh.chmod(0o755)
    fake_sh = bin_dir / "fake_sim.sh"
    fake_sh.write_text(fake_sim_source(), encoding="utf-8")
    fake_sh.chmod(0o755)

    write_filelists(tmp_path, plan, fl, build_dirs, config=cfg)
    sol_dir = tmp_path / ".solouvm"
    (sol_dir / "Makefile").write_text(render_entry_makefile(), encoding="utf-8")
    run_mk = sol_dir / "runs" / run_id / "run.mk"
    run_mk.parent.mkdir(parents=True, exist_ok=True)
    run_mk.write_text(
        render_run_mk(
            plan=plan,
            config=cfg,
            files=fl,
            build_keys=build_keys,
            backend=backend,
            b_root=str(tmp_path.resolve()),
        ),
        encoding="utf-8",
    )

    proc = subprocess.run(
        ["make", "-C", str(tmp_path), "-f", str(run_mk), "regress"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr

    job = plan.jobs[0]
    try_dir = tmp_path / job.dir / "try1"
    facts = read_facts(try_dir / "job.facts")
    build_facts = read_facts(tmp_path / build_dirs["default"] / "job.facts")
    log_lines = (try_dir / "sim.log").read_text(encoding="utf-8").splitlines()
    scan_res = scan(log_lines, checks=cfg.checks, backend=backend, expects=cases[0].expect)
    verdict = decide(
        facts=facts,
        scan=scan_res,
        build_ok=True,
        build_facts=build_facts,
        build_key=build_keys["default"],
        checks=cfg.checks,
        case=cases[0],
        allow_missing=False,
        run_id=run_id,
    )
    assert verdict.status == "pass", verdict.reason


def test_init_refuses_overwrite_without_modifying_files(tmp_path: Path) -> None:
    init_project(root=tmp_path)
    before = _snapshot_tree(tmp_path)

    with pytest.raises(ConfigError) as exc_info:
        init_project(root=tmp_path)
    assert exc_info.value.code == "CFG_INVALID"
    msg = str(exc_info.value)
    assert "solouvm.conf.py" in msg
    assert "case.py" in msg
    assert "filelist.py" in msg
    assert "tbspec.py" in msg
    assert _snapshot_tree(tmp_path) == before


def test_init_bare_mode(tmp_path: Path) -> None:
    created = init_project(root=tmp_path, bare=True)
    assert set(created) == {"solouvm.conf.py", "filelist.py", "tbspec.py", "case.py", ".gitignore"}
    assert not (tmp_path / "verif").exists()
    assert not (tmp_path / "rtl").exists()
    assert not (tmp_path / "docs").exists()
    assert not (tmp_path / "Makefile").exists()

    cfg = load_config(tmp_path)
    assert cfg.system_doc == []


def test_init_simulator_option_and_agents(tmp_path: Path) -> None:
    proj = tmp_path / "vcs_proj"
    created = init_project(root=proj, simulator="vcs", agents="claude")
    assert ".claude/agents/solouvm-triage.md" in created

    cfg = load_config(proj)
    assert cfg.active_simulator == "vcs"
    cases = collect_cases(cfg)
    assert cases[0].opts == []

    agent_md = (proj / ".claude/agents/solouvm-triage.md").read_text(encoding="utf-8")
    assert "--role triage" in agent_md

    with pytest.raises(ConfigError) as exc_info:
        init_project(root=tmp_path / "bad_agents", agents="bogus")
    assert exc_info.value.code == "CFG_INVALID"
    assert not (tmp_path / "bad_agents").exists()


@pytest.mark.parametrize("framework", ["codex", "cursor", "gemini", "generic"])
def test_init_agents_non_claude_frameworks(tmp_path: Path, framework: str) -> None:
    created = init_project(root=tmp_path, agents=framework)
    expected_rel = f"docs/ai/{framework}/solouvm-triage.md"
    assert expected_rel in created
    assert ".claude/agents/solouvm-triage.md" not in created
    assert not (tmp_path / ".claude/agents/solouvm-triage.md").exists()

    doc_text = (tmp_path / expected_rel).read_text(encoding="utf-8")
    for required in (
        "independent triage reviewer",
        "Read-only",
        "Do NOT edit source files directly",
        "solouvm --role triage",
        "triage packet",
        "bug add",
        "note add",
        "triage write",
        "--doc -",
        "verdict",
        "confidence",
        "evidence",
    ):
        assert required in doc_text


def test_init_agents_comma_separated_preserves_claude(tmp_path: Path) -> None:
    single_claude = tmp_path / "single_claude"
    init_project(root=single_claude, agents="claude")
    expected_claude_bytes = (single_claude / ".claude/agents/solouvm-triage.md").read_bytes()

    multi_proj = tmp_path / "multi_proj"
    created = init_project(root=multi_proj, agents="claude, codex, generic")
    assert ".claude/agents/solouvm-triage.md" in created
    assert "docs/ai/codex/solouvm-triage.md" in created
    assert "docs/ai/generic/solouvm-triage.md" in created
    claude_text = (multi_proj / ".claude/agents/solouvm-triage.md").read_text(encoding="utf-8")
    assert (multi_proj / ".claude/agents/solouvm-triage.md").read_bytes() == expected_claude_bytes
    for required in (
        "tools: Read, Grep, Glob, Bash(solouvm --role triage :*)",
        "triage packet",
        "bug add",
        "note add",
        "triage write",
        "--doc -",
        "Do NOT edit source files directly",
    ):
        assert required in claude_text
    assert (multi_proj / "docs/ai/codex/solouvm-triage.md").is_file()
    assert (multi_proj / "docs/ai/generic/solouvm-triage.md").is_file()


def test_init_ancestor_file_conflict_writes_nothing(tmp_path: Path) -> None:
    blocker = tmp_path / "docs" / "ai" / "codex"
    blocker.parent.mkdir(parents=True)
    blocker.write_text("existing file blocking directory creation\n", encoding="utf-8")
    before = _snapshot_tree(tmp_path)
    before_entries = sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*"))

    with pytest.raises(ConfigError) as exc_info:
        init_project(root=tmp_path, agents="claude,codex")
    assert exc_info.value.code == "CFG_INVALID"
    assert "docs/ai/codex" in str(exc_info.value)
    assert _snapshot_tree(tmp_path) == before
    assert sorted(p.relative_to(tmp_path).as_posix() for p in tmp_path.rglob("*")) == before_entries


def test_init_dangling_symlink_target_refused(tmp_path: Path) -> None:
    proj = tmp_path / "proj"
    outside = tmp_path / "outside_target.md"
    link = proj / "docs" / "ai" / "codex" / "solouvm-triage.md"
    link.parent.mkdir(parents=True)
    link.symlink_to(outside)

    with pytest.raises(ConfigError) as exc_info:
        init_project(root=proj, agents="codex")
    assert exc_info.value.code == "CFG_INVALID"
    assert "docs/ai/codex/solouvm-triage.md" in str(exc_info.value)
    assert link.is_symlink()
    assert not outside.exists()
    assert not (proj / "solouvm.conf.py").exists()
    assert not (proj / ".gitignore").exists()


@pytest.mark.parametrize("bad_agents", ["bogus", "claude,bogus", "", "claude,"])
def test_init_agents_invalid_lists_all_supported(tmp_path: Path, bad_agents: str) -> None:
    target = tmp_path / "bad"
    with pytest.raises(ConfigError) as exc_info:
        init_project(root=target, agents=bad_agents)
    assert exc_info.value.code == "CFG_INVALID"
    msg = str(exc_info.value)
    for fw in SUPPORTED_AGENTS_FRAMEWORKS:
        assert fw in msg
    assert not target.exists()


def test_init_help_lists_supported_agents() -> None:
    parser = build_parser(defaultdict(lambda: lambda _args: 0))
    subparsers_action = next(
        action
        for action in parser._actions
        if getattr(action, "choices", None) and "init" in action.choices
    )
    init_help = subparsers_action.choices["init"].format_help()
    for fw in SUPPORTED_AGENTS_FRAMEWORKS:
        assert fw in init_help


def test_init_gitignore_append_and_existing_makefile(tmp_path: Path) -> None:
    gi = tmp_path / ".gitignore"
    gi.write_text("*.log\n.solouvm/\n", encoding="utf-8")
    mk = tmp_path / "Makefile"
    mk.write_text("# custom user Makefile\nall:\n\t@echo custom\n", encoding="utf-8")

    created = init_project(root=tmp_path)
    assert "Makefile" not in created
    assert mk.read_text(encoding="utf-8") == "# custom user Makefile\nall:\n\t@echo custom\n"

    gi_lines = gi.read_text(encoding="utf-8").splitlines()
    assert gi_lines[0] == "*.log"
    assert gi_lines.count(".solouvm/") == 1
    for entry in GITIGNORE_ENTRIES:
        assert entry in gi_lines


def test_init_determinism_and_system_doc_sections(tmp_path: Path) -> None:
    dir_a = tmp_path / "proj_a"
    dir_b = tmp_path / "proj_b"
    init_project(root=dir_a, agents="claude")
    init_project(root=dir_b, agents="claude")

    assert _snapshot_tree(dir_a) == _snapshot_tree(dir_b)

    sys_doc = (dir_a / "docs/verif/system.md").read_text(encoding="utf-8")
    for heading in (
        "DUT 功能概述与接口",
        "验证环境结构",
        "日志约定",
        "已知限制与不验证的部分",
        "调试指引",
    ):
        assert heading in sys_doc


def test_init_partial_conflict_writes_nothing(tmp_path: Path) -> None:
    binds = tmp_path / "verif" / "tb" / "binds.sv"
    binds.parent.mkdir(parents=True)
    binds.write_text("// existing binds\n", encoding="utf-8")
    before = _snapshot_tree(tmp_path)

    with pytest.raises(ConfigError) as exc_info:
        init_project(root=tmp_path)
    assert exc_info.value.code == "CFG_INVALID"
    assert "verif/tb/binds.sv" in str(exc_info.value)
    assert _snapshot_tree(tmp_path) == before
    assert not (tmp_path / "solouvm.conf.py").exists()
    assert not (tmp_path / ".gitignore").exists()


def _expected_dvlib_files(name: str) -> set[str]:
    return {
        ".gitignore",
        "README.md",
        "case.py",
        "filelist.py",
        "solouvm.conf.py",
        "dv/tb.sv",
        f"dv/env/{name}_env.sv",
        f"dv/env/{name}_env_cfg.sv",
        f"dv/env/{name}_env_pkg.sv",
        f"dv/env/{name}_vseqr.sv",
        f"dv/env/seq_lib/{name}_base_vseq.sv",
        f"dv/env/seq_lib/{name}_smoke_vseq.sv",
        f"dv/env/seq_lib/{name}_vseq_list.sv",
        f"dv/tests/{name}_base_test.sv",
        f"dv/tests/{name}_smoke_test.sv",
        f"dv/tests/{name}_test_list.sv",
        f"dv/tests/{name}_test_pkg.sv",
    }


def test_init_dvlib_manifest_and_contents(tmp_path: Path) -> None:
    target = tmp_path / "demo_x"
    created = init_dvlib_project(root=target)
    assert set(created) == _expected_dvlib_files("demo_x")
    assert set(_snapshot_tree(target)) == _expected_dvlib_files("demo_x")
    assert not (target / "vip").exists()
    assert not (target / "dut").exists()
    assert not (target / "rtl").exists()

    cfg = load_config(target, materialize=False).for_simulator("vcs")
    assert cfg.default_simulator == "vcs"
    assert cfg.top == "demo_x_tb"
    assert cfg.checks.max_uvm_error == 0
    assert cfg.checks.max_uvm_fatal == 0
    assert cfg.checks.max_uvm_warning == 0
    assert "dvlib_core" in cfg.pkgs
    assert cfg.pkgs["dvlib_core"].git == "gitea:zhangwwpeng/dvlib-core.git"
    assert cfg.pkgs["dvlib_core"].ref == "v0.2.1"
    assert "project" in cfg.pkgs
    assert [u.name for u in cfg.pkg_use] == ["dvlib_core", "project"]

    fl_ns = runpy.run_path(str(target / "filelist.py"))
    assert fl_ns["INCDIRS"] == ["dv", "dv/env", "dv/env/seq_lib", "dv/tests"]
    assert fl_ns["FILES"] == {
        "tb": [
            "dv/env/demo_x_env_pkg.sv",
            "dv/tests/demo_x_test_pkg.sv",
        ],
        "top": [
            "dv/tb.sv",
        ],
    }

    cases = collect_cases(cfg.for_simulator(cfg.default_simulator))
    assert len(cases) == 1
    smoke = cases[0]
    assert smoke.name == "smoke"
    assert smoke.uvm_test == "demo_x_smoke_test"
    assert "smoke" in smoke.tags
    assert smoke.checks["max_uvm_error"] == 0
    assert smoke.checks["max_uvm_fatal"] == 0
    assert smoke.checks["max_uvm_warning"] == 0
    assert any(exp.sim_time_min is not None for exp in smoke.expect)
    validate_records(smoke)

    guard_checks = {
        "dv/tb.sv": "DEMO_X_TB_SV",
        "dv/env/demo_x_env_cfg.sv": "DEMO_X_ENV_CFG_SV",
        "dv/env/demo_x_vseqr.sv": "DEMO_X_VSEQR_SV",
        "dv/env/demo_x_env.sv": "DEMO_X_ENV_SV",
        "dv/env/demo_x_env_pkg.sv": "DEMO_X_ENV_PKG_SV",
        "dv/env/seq_lib/demo_x_base_vseq.sv": "DEMO_X_BASE_VSEQ_SV",
        "dv/env/seq_lib/demo_x_smoke_vseq.sv": "DEMO_X_SMOKE_VSEQ_SV",
        "dv/env/seq_lib/demo_x_vseq_list.sv": "DEMO_X_VSEQ_LIST_SV",
        "dv/tests/demo_x_base_test.sv": "DEMO_X_BASE_TEST_SV",
        "dv/tests/demo_x_smoke_test.sv": "DEMO_X_SMOKE_TEST_SV",
        "dv/tests/demo_x_test_list.sv": "DEMO_X_TEST_LIST_SV",
        "dv/tests/demo_x_test_pkg.sv": "DEMO_X_TEST_PKG_SV",
    }
    for rel, guard in guard_checks.items():
        text = (target / rel).read_text(encoding="utf-8")
        assert f"`ifndef {guard}" in text
        assert f"`define {guard}" in text
        assert f"`endif // {guard}" in text

    env_pkg = (target / "dv/env/demo_x_env_pkg.sv").read_text(encoding="utf-8")
    assert "import uvm_pkg::*;" in env_pkg
    assert "import dv_lib_pkg::*;" in env_pkg
    assert "demo_x_test_pkg" not in env_pkg

    test_pkg = (target / "dv/tests/demo_x_test_pkg.sv").read_text(encoding="utf-8")
    assert "import demo_x_env_pkg::*;" in test_pkg

    tb_sv = (target / "dv/tb.sv").read_text(encoding="utf-8")
    assert "module demo_x_tb;" in tb_sv
    assert "clk_rst_if clk_rst_vif" in tb_sv
    assert "clk_rst_vif.set_active();" in tb_sv
    assert "run_test();" in tb_sv


@pytest.mark.parametrize(
    "bad_name",
    ["", "Demo", "1abc", "demo-x", "_demo", "demo.x", "demo x", "UPPER"],
)
def test_init_dvlib_rejects_invalid_names(tmp_path: Path, bad_name: str) -> None:
    with pytest.raises(ConfigError) as exc_info:
        validate_dvlib_name(bad_name)
    assert exc_info.value.code == "CFG_INVALID"

    with pytest.raises(ConfigError) as exc_info2:
        init_dvlib_project(root=tmp_path / "valid_dir", name=bad_name)
    assert exc_info2.value.code == "CFG_INVALID"


def test_init_dvlib_cli_flow_and_error_cases(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    assert main(["--no-hooks", "--json", "init", "--template", "dvlib", "demo_x"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["data"]["template"] == "dvlib"
    assert payload["data"]["name"] == "demo_x"
    assert payload["data"]["simulator"] == "vcs"
    assert set(payload["data"]["created"]) == _expected_dvlib_files("demo_x")

    # Re-running refuses to overwrite
    assert main(["--no-hooks", "--json", "init", "--template", "dvlib", "demo_x"]) == 2
    capsys.readouterr()

    # Invalid name via CLI does not create directory
    assert main(["--no-hooks", "--json", "init", "--template", "dvlib", "Bad-Name"]) == 2
    capsys.readouterr()
    assert not (tmp_path / "Bad-Name").exists()

    # Missing name via CLI fails
    assert main(["--no-hooks", "--json", "init", "--template", "dvlib"]) == 2
    capsys.readouterr()

    # Incompatible with --bare
    assert main(["--no-hooks", "--json", "init", "--template", "dvlib", "--bare", "demo_y"]) == 2
    capsys.readouterr()
    assert not (tmp_path / "demo_y").exists()
