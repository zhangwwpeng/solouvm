"""Project initialization: ``solouvm init`` (Z-01, U-03, AI-03, AI-12)."""

from __future__ import annotations

import os
import shlex
import textwrap
from collections.abc import Iterable
from pathlib import Path
from tempfile import TemporaryDirectory

from solouvm.backends import get_backend
from solouvm.collect.cases import collect_cases
from solouvm.collect.pkg import preflight_onboard_filelist
from solouvm.config.load import load_config
from solouvm.errors import ConfigError
from solouvm.gen.makefile import render_root_makefile
from solouvm.init_dvlib import render_dvlib_targets, validate_dvlib_name
from solouvm.model import validate_records
from solouvm.seeds import parse_seeds
from solouvm.uvmgen.pkgfiles import find_svh_inconsistencies, update_pkg_files
from solouvm.uvmgen.render import render_component
from solouvm.uvmgen.sample import inject_sample
from solouvm.uvmgen.spec import Agent, Env, Field, Interface, Signal, Tbspec, load_tbspec

SUPPORTED_AGENTS_FRAMEWORKS = ("claude", "codex", "cursor", "gemini", "generic")
SUPPORTED_TEMPLATES = ("dvlib",)

GITIGNORE_ENTRIES = (
    ".solouvm/",
    "solouvm.local.py",
    "results.json",
    "results.txt",
    "junit.xml",
    "*.orphan",
)

__all__ = [
    "GITIGNORE_ENTRIES",
    "SUPPORTED_AGENTS_FRAMEWORKS",
    "SUPPORTED_TEMPLATES",
    "init_dvlib_project",
    "init_project",
    "validate_dvlib_name",
]


def _sample_spec() -> Tbspec:
    axi = Interface(
        name="axi",
        clock="aclk",
        reset=("aresetn", "low"),
        signals=(
            Signal("awaddr", 32, "m2s"),
            Signal("awlen", 8, "m2s"),
            Signal("awvalid", 1, "m2s"),
            Signal("awready", 1, "s2m"),
        ),
    )
    mst = Agent(
        name="axi_mst",
        interface=axi,
        role="master",
        fields=(
            Field("addr", 32),
            Field("len", 8, constraint="len inside {[0:255]}"),
            Field("burst", "bit [1:0]"),
        ),
        coverage=True,
    )
    mon = Agent(
        name="axi_slv_mon",
        interface=axi,
        role="monitor",
        like="axi_mst",
    )
    env = Env(
        name="axi",
        agents=(mst, mon),
        scoreboard=True,
        ref_model=False,
    )
    return Tbspec(envs=(env,), interfaces=(axi,), agents=(mst, mon))


def _render_conf(*, simulator: str, bare: bool) -> str:
    sys_doc = "[]" if bare else '["docs/verif/system.md"]'
    return textwrap.dedent(
        f"""\
        CFG = {{
            "simulators": [{{"name": {simulator!r}, "builtin": {simulator!r}}}],
            "top": "tb_top",
            "builds": {{
                "default": {{}},
            }},
            "regress": {{
                "seeds": "random:1",
                "jobs": 4,
                "retry": 0,
            }},
            "checks": {{
                "max_uvm_error": 0,
                "max_uvm_fatal": 0,
            }},
            "check": {{
                "slang_args": ["--timescale", "1ns/1ps"],
            }},
            "case_dirs": [],
            "doc": {{"out": "docs/cases"}},
            "triage": {{"debug_dir": "docs/debug"}},
            "pkgs": {{"project": {{"path": "."}}}},
            "use": [use("project")],
            "system_doc": {sys_doc},
        }}
        """
    )


def _render_filelist(*, bare: bool) -> str:
    if bare:
        return "FILES = []\n"
    return textwrap.dedent(
        """\
        FILES = {
            "rtl": [
                "rtl/**/*.sv",
            ],
            "tb": [
                "+incdir+verif",
                "verif/agents/*/*_if.sv",
                "verif/agents/*/*_pkg.sv",
                "verif/envs/*/*_env_pkg.sv",
                "verif/tests/*/*_test_pkg.sv",
            ],
            "top": [
                "verif/tb/tb_top.sv",
                "verif/tb/binds.sv",
            ],
        }
        """
    )


def _render_tbspec() -> str:
    return textwrap.dedent(
        """\
        from solouvm.uvm import Agent, Env, Field, Interface, Signal

        AXI = Interface(
            name="axi",
            clock="aclk",
            reset=("aresetn", "low"),
            signals=[
                Signal("awaddr", 32, "m2s"),
                Signal("awlen", 8, "m2s"),
                Signal("awvalid", 1, "m2s"),
                Signal("awready", 1, "s2m"),
            ],
        )

        ENVS = [
            Env(
                name="axi",
                agents=[
                    Agent(
                        name="axi_mst",
                        interface=AXI,
                        role="master",
                        fields=[
                            Field("addr", 32),
                            Field("len", 8, constraint="len inside {[0:255]}"),
                            Field("burst", "bit [1:0]"),
                        ],
                        coverage=True,
                    ),
                    Agent(
                        name="axi_slv_mon",
                        interface=AXI,
                        role="monitor",
                        like="axi_mst",
                    ),
                ],
                scoreboard=True,
                ref_model=False,
            ),
        ]
        """
    )


def _render_case(simulator: str) -> str:
    opts_line = '        opts=["+SOLOUVM_FAKE_SCB=AXI_SCB:10"],\n' if simulator == "fake" else ""
    return (
        "from solouvm import Case, Expect\n\n"
        "CASES = [\n"
        "    Case(\n"
        '        name="smoke",\n'
        '        uvm_test="axi_smoke_test",\n'
        f"{opts_line}"
        '        stage="wip",\n'
        '        intent="Verify basic AXI master-to-slave transfer and scoreboard comparison.",\n'
        "        method=(\n"
        '            "Run axi_smoke_test via axi_base_vseq; "\n'
        '            "AXI_SCB checks observed transactions."\n'
        "        ),\n"
        '        spec_refs=["AXI4 A3.1"],\n'
        "        expect=[\n"
        '            Expect(scoreboard="AXI_SCB", min=1),\n'
        '            Expect(sim_time_min="1us"),\n'
        "        ],\n"
        '        doc="""\n'
        "        Basic AXI smoke test generated by solouvm init.\n"
        '        """,\n'
        "    ),\n"
        "]\n"
    )


def _render_system_doc() -> str:
    return textwrap.dedent(
        """\
        # System Verification Guide

        ## 1. DUT 功能概述与接口

        - Sample DUT: `axi_slv_dummy` (`rtl/axi_slv_dummy.sv`)
        - Interface: `axi_if` (`aclk`, `aresetn`, `awaddr`, `awlen`, `awvalid`, `awready`)

        ## 2. 验证环境结构

        - Agents: `axi_mst` (master, coverage enabled) and `axi_slv_mon` (passive monitor)
        - Environment: `axi_env` with `axi_scb` scoreboard and `axi_vsqr` virtual sequencer
        - Tests: `verif/tests/axi/axi_base_test.sv`, `verif/tests/axi/axi_smoke_test.sv`

        ## 3. 日志约定

        - Component UVM message IDs use uppercase class names (`AXI_MST_DRV`, `AXI_SCB`, etc.).
        - Scoreboard summary format in `report_phase`:
          `[AXI_SCB] compared=<N> matched=<M> mismatched=<K> pending=<P>`
        - Virtual sequence start/end format:
          `[AXI_BASE_VSEQ] start` / `[AXI_BASE_VSEQ] done items=<N>`

        ## 4. 已知限制与不验证的部分

        - `axi_slv_dummy` is a minimal starter stub; replace it with the real RTL DUT.

        ## 5. 调试指引

        - Top-level testbench: `verif/tb/tb_top.sv` (`u_axi_if`, DUT `u_dut`).
        - Key signals: `tb_top.aclk`, `tb_top.aresetn`, `awvalid`, `awready`.
        """
    )


def _render_dummy_rtl() -> str:
    return textwrap.dedent(
        """\
        module axi_slv_dummy (
          input  logic        aclk,
          input  logic        aresetn,
          input  logic [31:0] awaddr,
          input  logic [7:0]  awlen,
          input  logic        awvalid,
          output logic        awready
        );
          always_ff @(posedge aclk or negedge aresetn) begin
            if (!aresetn) begin
              awready <= 1'b0;
            end else begin
              awready <= awvalid;
            end
          end
        endmodule : axi_slv_dummy
        """
    )


def _render_claude_triage_agent() -> str:
    return textwrap.dedent(
        """\
        ---
        name: solouvm-triage
        description: Independent triage reviewer for solouvm regression tasks.
        tools: Read, Grep, Glob, Bash(solouvm --role triage :*)
        ---

        You are an independent reviewer of verification results. Start by running:
          solouvm --role triage triage packet <task>

        Follow the instructions in the context packet strictly. Do NOT edit source files directly.
        All outputs must be written through:
        - `solouvm --role triage bug add ...`
        - `solouvm --role triage note add ...`
        - `solouvm --role triage triage write ... --doc -`

        When finished, summarize your verdict, confidence, and key evidence in one short paragraph.
        """
    )


def _render_generic_triage_agent(framework: str) -> str:
    """Render a framework-agnostic triage reviewer prompt template."""
    return textwrap.dedent(
        f"""\
        # solouvm-triage ({framework})

        Copy or adapt this template into your {framework} agent configuration.

        ## Role

        You are an independent triage reviewer for `solouvm` verification results.

        ## Recommended Tool Allowlist

        - Read-only source/log inspection and search tools (read, grep, glob)
        - `solouvm --role triage ...` CLI commands
        - Do NOT edit source files directly.

        ## Standard Workflow

        1. Fetch the task context packet:
           `solouvm --role triage triage packet <task>`
        2. Read the context packet carefully and follow its instructions strictly.
        3. Record all findings and triage output via `solouvm --role triage`:
           - `solouvm --role triage bug add ...`
           - `solouvm --role triage note add ...`
           - `solouvm --role triage triage write <task> ... --doc -`

        ## Final Response Requirement

        When finished, summarize your verdict, confidence, and key evidence in one short paragraph.
        """
    )


def _parse_agents_frameworks(agents: str | None) -> tuple[str, ...]:
    """Parse and validate a comma-separated ``--agents`` framework list."""
    if agents is None:
        return ()
    supported = ", ".join(SUPPORTED_AGENTS_FRAMEWORKS)
    raw_items = [part.strip() for part in agents.split(",")]
    if not raw_items or any(not item for item in raw_items):
        raise ConfigError(
            f"unsupported agents framework {agents!r}; supported: {supported}",
            code="CFG_INVALID",
        )
    for item in raw_items:
        if item not in SUPPORTED_AGENTS_FRAMEWORKS:
            raise ConfigError(
                f"unsupported agents framework {item!r}; supported: {supported}",
                code="CFG_INVALID",
            )
    return tuple(dict.fromkeys(raw_items))


def _update_gitignore(root: Path) -> bool:
    path = root / ".gitignore"
    if path.exists():
        existing = path.read_text(encoding="utf-8")
        existing_lines = {line.rstrip("\r") for line in existing.splitlines()}
        missing = [entry for entry in GITIGNORE_ENTRIES if entry not in existing_lines]
        if not missing:
            return False
        prefix = existing if (not existing or existing.endswith("\n")) else f"{existing}\n"
        path.write_text(prefix + "\n".join(missing) + "\n", encoding="utf-8")
        return True
    path.write_text("\n".join(GITIGNORE_ENTRIES) + "\n", encoding="utf-8")
    return True


def _find_target_conflicts(root_path: Path, targets: Iterable[Path]) -> list[str]:
    """Return sorted relative paths of existing targets, dangling symlinks, or non-directory ancestors."""  # noqa: E501  # docstring text; rewrapping would change it
    conflicts: set[str] = set()
    for rel in targets:
        cur = Path()
        ancestor_blocked = False
        for part in rel.parts[:-1]:
            cur = cur / part
            cand = root_path / cur
            if (cand.is_symlink() or cand.exists()) and not cand.is_dir():
                conflicts.add(cur.as_posix())
                ancestor_blocked = True
                break
        if ancestor_blocked:
            continue
        dest = root_path / rel
        if dest.is_symlink() or dest.exists():
            conflicts.add(rel.as_posix())
    return sorted(conflicts)


def _check_svh(root_path: Path) -> None:
    svh_issues = find_svh_inconsistencies(root_path)
    if svh_issues:
        raise ConfigError("; ".join(svh_issues), code="CFG_INVALID")


def _self_validate(root_path: Path, *, bare: bool, materialize: bool = True) -> None:
    try:
        cfg = load_config(root_path / "solouvm.conf.py", materialize=materialize)
        if not materialize:
            cfg = cfg.for_simulator(cfg.default_simulator)
        load_tbspec(root_path)
        if not bare:
            _check_svh(root_path)
        cases = collect_cases(cfg)
        for case in cases:
            validate_records(case)
    except Exception as exc:
        raise ConfigError(
            f"init generated an invalid project: {exc}",
            code="CFG_INVALID",
        ) from exc


def _self_validate_dvlib(root_path: Path) -> None:
    try:
        cfg = load_config(root_path / "solouvm.conf.py", materialize=False)
        cfg = cfg.for_simulator(cfg.default_simulator)
        cases = collect_cases(cfg)
        for case in cases:
            validate_records(case)
    except Exception as exc:
        raise ConfigError(
            f"init generated an invalid project: {exc}",
            code="CFG_INVALID",
        ) from exc


def init_dvlib_project(
    *,
    root: Path,
    name: str | None = None,
    simulator: str = "vcs",
    agents: str | None = None,
) -> list[str]:
    """Initialize a ``dvlib_core``-based solouvm project under ``root``."""
    frameworks = _parse_agents_frameworks(agents)
    get_backend(simulator)

    root_path = Path(root)
    project_name = validate_dvlib_name(root_path.name if name is None else name)
    targets = render_dvlib_targets(project_name, simulator=simulator)

    for framework in frameworks:
        if framework == "claude":
            targets[Path(".claude") / "agents" / "solouvm-triage.md"] = (
                _render_claude_triage_agent()
            )
        else:
            targets[Path("docs") / "ai" / framework / "solouvm-triage.md"] = (
                _render_generic_triage_agent(framework)
            )

    conflicts = _find_target_conflicts(root_path, targets)
    if conflicts:
        raise ConfigError(
            "refusing to overwrite existing file(s): " + ", ".join(conflicts),
            code="CFG_INVALID",
        )

    created: list[str] = []
    for rel, content in sorted(targets.items(), key=lambda kv: kv[0].as_posix()):
        dest = root_path / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("x", encoding="utf-8") as fh:
                fh.write(content)
        except OSError as exc:
            raise ConfigError(
                f"refusing to overwrite existing file(s): {rel.as_posix()} ({exc})",
                code="CFG_INVALID",
            ) from exc
        created.append(rel.as_posix())

    if _update_gitignore(root_path):
        created.append(".gitignore")

    _self_validate_dvlib(root_path)
    return sorted(set(created))


def init_from_existing(
    *,
    root: Path,
    simulator: str,
    dotf: list[str],
    top_dotf: list[str],
    dotf_mode: str,
    top: str,
    uvm_test: str,
    compile_opts: str,
    sim_opts: str,
    seed: int,
) -> tuple[list[str], list[str]]:
    """Validate and install the four files needed to onboard an existing project."""
    if not root.is_dir():
        raise ConfigError(f"existing project directory does not exist: {root}")
    root = root.resolve()
    if (root / "solouvm.py").exists():
        raise ConfigError("solouvm.py would shadow the solouvm library", file=root / "solouvm.py")
    get_backend(simulator)
    if (
        dotf_mode not in {"f", "F"}
        or not (dotf or top_dotf)
        or not top.strip()
        or not uvm_test.strip()
    ):
        raise ConfigError("from-existing requires a .f file, --top and --uvm-test")
    try:
        build_options = shlex.split(compile_opts)
        run_options = shlex.split(sim_opts)
    except ValueError as exc:
        raise ConfigError(f"invalid --compile-opts or --sim-opts: {exc}") from exc
    try:
        seeds = parse_seeds([seed])
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"invalid --seed: {exc}") from exc

    groups = {}
    for group, paths in (("rtl", dotf), ("top", top_dotf)):
        entries = []
        for raw in paths:
            if not raw.strip() or any(char in raw for char in "\r\n\0"):
                raise ConfigError(f"invalid .f path: {raw!r}")
            path = Path(raw)
            if path.is_absolute():
                try:
                    candidate = path if path.is_relative_to(root) else path.resolve()
                except (OSError, RuntimeError) as exc:
                    raise ConfigError(f"cannot resolve .f path {raw!r}: {exc}") from exc
                if candidate.is_relative_to(root):
                    path = candidate.relative_to(root)
            entries.append(shlex.join((f"-{dotf_mode}", path.as_posix())))
        if entries:
            groups[group] = entries
    targets = {
        Path("solouvm.conf.py"): textwrap.dedent(
            f"""\
            CFG = {{
                "simulators": [{{"name": {simulator!r}, "builtin": {simulator!r}}}],
                "top": {top!r},
                "builds": {{"default": {{"compile_opts": {build_options!r}}}}},
                "run": {{"opts": {run_options!r}}},
                "pkgs": {{"project": {{"path": "."}}}},
                "use": [use("project")],
            }}
            """
        ),
        Path("filelist.py"): f"FILES = {groups!r}\n",
        Path("case.py"): (
            "from solouvm import Case\n\n"
            f"CASES = [Case(name='smoke', uvm_test={uvm_test!r}, seeds={seeds!r}, stage='wip')]\n"
        ),
        Path("tbspec.py"): "ENVS = []\n",
    }
    conflicts = _find_target_conflicts(root, targets)
    if conflicts:
        raise ConfigError("refusing to overwrite existing file(s): " + ", ".join(conflicts))

    with TemporaryDirectory(prefix="solouvm-onboard-") as staging:
        stage = Path(staging)
        for path, content in targets.items():
            (stage / path).write_text(content, encoding="utf-8")
        config = load_config(stage / "solouvm.conf.py", materialize=False)
        normalized, messages = preflight_onboard_filelist(config, root)
        if messages:
            targets[Path("filelist.py")] = f"FILES = {normalized!r}\n"
            (stage / "filelist.py").write_text(targets[Path("filelist.py")], encoding="utf-8")
            preflight_onboard_filelist(config, root, expand_paths=False)
        _self_validate(stage, bare=True, materialize=False)

    created: list[tuple[Path, Path]] = []
    try:
        with TemporaryDirectory(prefix=".solouvm-onboard-", dir=root) as staging:
            stage = Path(staging)
            try:
                for path, content in targets.items():
                    (stage / path).write_text(content, encoding="utf-8")
                for path in targets:
                    prepared = stage / path
                    dest = root / path
                    os.link(prepared, dest)
                    created.append((dest, prepared))
            except BaseException:
                for dest, prepared in reversed(created):
                    try:
                        current = dest.lstat()
                        original = prepared.stat()
                        if (current.st_dev, current.st_ino) == (original.st_dev, original.st_ino):
                            dest.unlink()
                    except FileNotFoundError:
                        continue
                raise
    except OSError as exc:
        raise ConfigError(f"could not install onboarding files: {exc}") from exc
    return sorted(path.name for path, _ in created), messages


def init_project(
    *,
    root: Path,
    simulator: str = "fake",
    bare: bool = False,
    agents: str | None = None,
    template: str | None = None,
    name: str | None = None,
) -> list[str]:
    """Initialize a starter solouvm project under ``root`` and self-validate it."""
    if template is not None:
        if template not in SUPPORTED_TEMPLATES:
            supported = ", ".join(SUPPORTED_TEMPLATES)
            raise ConfigError(
                f"unsupported template {template!r}; supported: {supported}",
                code="CFG_INVALID",
            )
        if bare:
            raise ConfigError("--template cannot be combined with --bare", code="CFG_INVALID")
        return init_dvlib_project(root=root, name=name, simulator=simulator, agents=agents)

    frameworks = _parse_agents_frameworks(agents)
    get_backend(simulator)

    root_path = Path(root)
    targets: dict[Path, str] = {
        Path("solouvm.conf.py"): _render_conf(simulator=simulator, bare=bare),
        Path("filelist.py"): _render_filelist(bare=bare),
        Path("tbspec.py"): _render_tbspec(),
        Path("case.py"): _render_case(simulator),
    }

    for framework in frameworks:
        if framework == "claude":
            targets[Path(".claude") / "agents" / "solouvm-triage.md"] = (
                _render_claude_triage_agent()
            )
        else:
            targets[Path("docs") / "ai" / framework / "solouvm-triage.md"] = (
                _render_generic_triage_agent(framework)
            )

    if not bare:
        spec = _sample_spec()
        targets[Path("docs") / "verif" / "system.md"] = _render_system_doc()
        targets[Path("rtl") / "axi_slv_dummy.sv"] = _render_dummy_rtl()
        for ag in spec.agents:
            targets.update(render_component("agent", ag.name, spec))
        targets.update(render_component("env", "axi", spec))
        targets.update(render_component("test", "smoke", spec, env_name="axi"))
        targets = {rel: inject_sample(rel, content) for rel, content in targets.items()}
        if not (root_path / "Makefile").exists():
            targets[Path("Makefile")] = render_root_makefile()

    conflicts = _find_target_conflicts(root_path, targets)
    if conflicts:
        raise ConfigError(
            "refusing to overwrite existing file(s): " + ", ".join(conflicts),
            code="CFG_INVALID",
        )

    created: list[str] = []
    for rel, content in sorted(targets.items(), key=lambda kv: kv[0].as_posix()):
        dest = root_path / rel
        try:
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("x", encoding="utf-8") as fh:
                fh.write(content)
        except OSError as exc:
            raise ConfigError(
                f"refusing to overwrite existing file(s): {rel.as_posix()} ({exc})",
                code="CFG_INVALID",
            ) from exc
        created.append(rel.as_posix())

    if not bare:
        for pkg in ("axi_mst", "axi_slv_mon", "axi_env", "axi_test"):
            update_pkg_files(root_path, pkg)

    if _update_gitignore(root_path):
        created.append(".gitignore")

    _self_validate(root_path, bare=bare)
    return sorted(set(created))
