"""Thin CLI entrypoint dispatching all ``solouvm`` subcommands (cli.md)."""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import math
import os
import shlex
import sys
import time
from collections import Counter
from dataclasses import asdict, replace
from pathlib import Path

from solouvm import __version__, hooks, output, pipeline, runtime, ui
from solouvm.check import CheckResult, format_check_result, run_check
from solouvm.check.linters import run_linters, select_linters
from solouvm.check.slang import REMOTE_FALLBACK_WARNING
from solouvm.cli_parser import Handler, build_parser
from solouvm.collect import collect_cases, collect_cases_with_sources
from solouvm.collect.cases import (
    other_simulator_case_names,
    other_simulator_selection_hint,
    resolve_case_name,
)
from solouvm.completion import generate_completion
from solouvm.config import Config, find_config, load_config
from solouvm.cov import cov_merge, cov_report
from solouvm.errors import ConfigError, RecordError, RunActiveError, SolouvmError
from solouvm.explain import explain, explain_data
from solouvm.fmt import format_project
from solouvm.gen.pkg import package_files
from solouvm.history import (
    case_durations,
    case_history,
    list_history,
    protect_configured_baselines,
    resolve_run_id,
    run_dir,
    run_identity,
    run_is_active,
)
from solouvm.init import (
    init_dvlib_project,
    init_from_existing,
    init_project,
    validate_dvlib_name,
)
from solouvm.judge import judge_exit_code, judge_run, write_results
from solouvm.lsp import FULL_FILELIST_REL, generate_lsp_artifacts
from solouvm.model import Bug, Case, Stage
from solouvm.notes import (
    bug_add,
    bug_update,
    compute_progress,
    export_docs,
    format_notes_table,
    format_progress,
    next_bug_id,
    note_add,
    query_notes,
    todo_add,
    todo_done,
)
from solouvm.ops import (
    DoctorCheck,
    ValidationIssue,
    ValidationReport,
    doctor_config_failure,
    format_doctor_check,
    format_doctor_summary,
    format_placeholders,
    format_show_config,
    get_placeholders,
    get_schema,
    run_doctor,
    show_config,
    show_help,
    validate_project,
)
from solouvm.packages import (
    collect_project_files,
    list_packages,
    sync_packages,
    update_packages,
)
from solouvm.pkg_view import show_pkg_files
from solouvm.plan import Plan, build_plan, check_plan_packages, read_plan
from solouvm.providers import Provider, get_provider
from solouvm.report import DEFAULT_FILENAMES, render_report, write_reports
from solouvm.report.gates import gate_report
from solouvm.report.inspect import HtmlContext
from solouvm.report.json import atomic_write_text, compare_results, read_results_json, render_json
from solouvm.report.text import render_text
from solouvm.roles import check_role
from solouvm.testplan import (
    SNAPSHOT_FILE_NAME,
    load_testplan,
    load_testplan_snapshot,
    plan_testplan_data,
    render_plan_testplan,
    render_report_testplan,
    report_testplan_data,
)
from solouvm.triage import (
    plan_tasks,
    render_packet,
    review_task,
    triage_status,
    write_result,
)
from solouvm.units import parse_duration
from solouvm.update import run_update
from solouvm.uvmgen import create_component, lint_style, uvm_diff, uvm_sync
from solouvm.wave import format_wave_table, query_wave

__all__ = ["VERSION", "main"]

VERSION = __version__
_DEFAULT_LIMIT = 50
_HISTORICAL = {
    "judge",
    "wave",
    "explain",
    "status",
    "log",
    "stop",
    "cov merge",
    "cov report",
    "report",
    "rerun",
}
_LEGACY_READS = {"status", "log", "explain", "report"}
_PACKAGE_CHECK_COMMANDS = {"judge", "rerun", "cov merge", "cov report"}


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    word = singular if count == 1 else (plural or f"{singular}s")
    return f"{count} {word}"


def _load_project(args: argparse.Namespace) -> Config:
    start = Path(args.config) if args.config else Path.cwd()
    conf_path = find_config(start, search_parents=(args.config is None))
    cli_overrides: dict[str, object] = {}
    if getattr(args, "provider", None):
        cli_overrides["provider"] = args.provider
    config = load_config(conf_path, cli=cli_overrides or None, materialize=False)
    if args.verbose >= 2 and args.canon_cmd != "fmt":
        ui.set_log_file(Path(config.root) / ".solouvm" / "solouvm.log")
    return config


def _load_ctx(args: argparse.Namespace) -> tuple[Config, Provider]:
    config = args.project_config
    plan = getattr(args, "historical_plan", None)
    requested = getattr(args, "sim", None)
    if plan is not None and not (
        args.canon_cmd == "rerun" and requested and requested != plan.simulator
    ):
        return config, get_provider(config, config.provider_override or plan.provider)
    return config, get_provider(config)


def _select_command(args: argparse.Namespace, config: Config) -> None:
    command = args.canon_cmd
    requested = args.sim
    if requested is not None and requested not in config.simulators:
        config.select_simulator(requested)
    if command in {"status", "log"} and args.run_id is None:
        return
    if command in _HISTORICAL and not (command == "rerun" and args.note_ref is not None):
        actual = resolve_run_id(config.root, args.run_id)
        plan = read_plan(run_dir(config.root, actual) / "plan.json")
        args.run_id = actual
        args.historical_plan = plan
        if plan.legacy:
            if command not in _LEGACY_READS:
                raise ConfigError(
                    f"run {actual} is a legacy record; regenerate it with the current configuration"
                )
            if requested:
                raise ConfigError(
                    f"run {actual} is a legacy record with no recorded simulator instance"
                )
            return
        if command == "rerun" and requested and requested != plan.simulator:
            runtime.bind(config.select_simulator(requested))
            return
        if requested and requested != plan.simulator:
            raise ConfigError(
                f"run {actual} was planned for simulator {plan.simulator}, got --sim {requested}"
            )
        if plan.simulator not in config.simulators:
            raise ConfigError(
                f"run {actual} used simulator {plan.simulator}, "
                "which is no longer declared in CFG['simulators']",
                hint="restore the entry or regenerate the run",
            )
        profile = config.select_simulator(plan.simulator)
        if profile.builtin != plan.sim_builtin:
            raise ConfigError(
                f"run {actual}: simulator {plan.simulator} has been rebound "
                "to a different built-in family"
            )
        if command in _PACKAGE_CHECK_COMMANDS:
            check_plan_packages(config, plan)
        runtime.bind(profile)
        return
    runtime.bind(config.select_simulator(requested or config.default_simulator))


def _latest_sim_run(config: Config, simulator: str) -> str:
    for entry in list_history(config.root):
        if not entry["legacy"] and entry["simulator"] == simulator:
            return str(entry["run_id"])
    raise ConfigError(f"no runs for simulator {simulator!r}", code="RUN_NOT_FOUND")


def _report_payload(config: Config, run_id: str, plan: Plan | None = None) -> dict:
    directory = run_dir(config.root, run_id)
    plan = plan or read_plan(directory / "plan.json")
    payload = read_results_json(directory / "results.json")
    if not plan.legacy and payload.get("simulator") != plan.simulator:
        raise RecordError(f"run {run_id}: plan and results disagree on simulator")
    return {**payload, **run_identity(config.root, plan), "sim_builtin": plan.sim_builtin}


def _selection(args: argparse.Namespace) -> dict[str, object]:
    stage = [s.strip() for s in args.stage.split(",") if s.strip()] if args.stage else None
    seeds = (
        args.seeds if args.seeds is not None else ([args.seed] if args.seed is not None else None)
    )
    return {
        "case": list(args.case),
        "tag": list(args.tag),
        "exclude_tag": list(args.exclude_tag),
        "group": getattr(args, "group", []),
        "exclude_group": getattr(args, "exclude_group", []),
        "stage": stage,
        "build": getattr(args, "build", None),
        "seeds": seeds,
    }


def _limit(args: argparse.Namespace, default: int = _DEFAULT_LIMIT) -> int:
    return default if args.limit is None else args.limit


def _record_case_name(config: Config, selector: str) -> str:
    return resolve_case_name(collect_cases(config), selector) or selector


def _record_ref(config: Config, ref: str) -> str:
    selector, sep, ident = ref.partition("#")
    if not (sep and selector and ident.isdigit()):
        return ref
    return f"{_record_case_name(config, selector)}#{ident}"


def _lines_range(raw: str | None) -> tuple[int, int] | None:
    if raw is None:
        return None
    a, sep, b = raw.partition("-")
    if not sep or not a.isdecimal() or not b.isdecimal():
        raise ConfigError(f"invalid --lines {raw!r} (expected START-END)", code="CFG_INVALID")
    try:
        return int(a), int(b)
    except ValueError:
        raise ConfigError("invalid --lines range") from None


def _parse_budget_arg(raw: str | None) -> float | None:
    if raw is None:
        return None
    try:
        return parse_duration(raw)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ConfigError(f"invalid --budget {raw!r}: {exc}", code="CFG_INVALID") from None


def _validate_max_fail(value: int | None) -> int | None:
    if value is not None and value <= 0:
        raise ConfigError(
            f"invalid --max-fail {value!r}: must be >= 1",
            code="CFG_INVALID",
        )
    return value


def _resolve_run_provider(
    config: Config,
    default_provider: Provider,
    args: argparse.Namespace,
    actual_run: str,
) -> tuple[Provider, Plan]:
    plan = getattr(args, "historical_plan", None)
    if plan is None:
        plan = read_plan(run_dir(config.root, actual_run) / "plan.json")
        if (
            args.canon_cmd in _PACKAGE_CHECK_COMMANDS
            and plan.packages is not None
            and plan.simulator in config.simulators
        ):
            check_plan_packages(config.for_simulator(plan.simulator), plan)
    if getattr(args, "provider", None):
        return default_provider, plan
    if plan.provider and plan.provider != default_provider.name:
        return get_provider(config, plan.provider), plan
    return default_provider, plan


def _cmd_init(args: argparse.Namespace) -> int:
    raw_dir = getattr(args, "dir", None)
    if raw_dir:
        init_root = Path(raw_dir).expanduser().resolve()
    elif getattr(args, "config", None):
        cfg_p = Path(args.config).expanduser()
        init_root = (cfg_p.parent if cfg_p.suffix == ".py" else cfg_p).resolve()
    else:
        init_root = Path.cwd()
    template = getattr(args, "template", None)
    if args.from_existing:
        if template is not None:
            raise ConfigError(
                "--template cannot be combined with --from-existing", code="CFG_INVALID"
            )
        if args.bare or args.agents is not None:
            raise ConfigError("--from-existing cannot be combined with --bare or --agents")
        simulator = args.simulator or "fake"
        dotf = args.dotf or []
        top_dotf = args.top_dotf or []
        top = args.top
        uvm_test = args.uvm_test
        if sys.stdin.isatty() and not ui.is_json_mode():
            if not (dotf or top_dotf):
                dotf = [input("Existing .f path: ").strip()]
            if top is None:
                top = input("Top module: ")
            if uvm_test is None:
                uvm_test = input("UVM test: ")
        if not (dotf or top_dotf) or not top or not uvm_test:
            raise ConfigError("--from-existing requires --dotf or --top-dotf, --top and --uvm-test")
        seed = 1 if args.seed is None else args.seed
        created, messages = init_from_existing(
            root=init_root,
            simulator=simulator,
            dotf=dotf,
            top_dotf=top_dotf,
            dotf_mode=args.dotf_mode or "f",
            top=top,
            uvm_test=uvm_test,
            compile_opts=args.compile_opts or "",
            sim_opts=args.sim_opts or "",
            seed=seed,
        )
        prefix = "solouvm"
        if init_root != Path.cwd():
            prefix += f" -c {shlex.quote(str(init_root))}"
        steps = [
            f"{prefix} doctor --probe-compile",
            f"{prefix} validate && {prefix} plan --seed {seed}",
            f"{prefix} regress --case smoke --seed {seed}",
        ]
        if ui.is_json_mode():
            output.emit_json(
                "init",
                {
                    "simulator": simulator,
                    "bare": False,
                    "from_existing": True,
                    "created": created,
                    "preflight": messages,
                },
                next_=steps,
            )
        else:
            for message in messages:
                if message.startswith("warning: "):
                    ui.warning(message)
                else:
                    ui.info(message)
            ui.summary(f"initialized existing {simulator} project ({len(created)} files)")
            output.emit_next(steps)
        return 0
    if any(
        getattr(args, name) is not None
        for name in (
            "dotf",
            "top_dotf",
            "dotf_mode",
            "top",
            "uvm_test",
            "compile_opts",
            "sim_opts",
            "seed",
        )
    ):
        raise ConfigError("existing project options require --from-existing")
    if template is not None:
        if args.bare:
            raise ConfigError("--template cannot be combined with --bare", code="CFG_INVALID")
        if raw_dir is None and not getattr(args, "config", None):
            raise ConfigError(f"--template {template} requires a project name", code="CFG_INVALID")
        project_name = Path(raw_dir).name if raw_dir else init_root.name
        validate_dvlib_name(project_name)
        simulator = args.simulator or "vcs"
        init_root.mkdir(parents=True, exist_ok=True)
        created = init_dvlib_project(
            root=init_root,
            name=project_name,
            simulator=simulator,
            agents=args.agents,
        )
        prefix = "solouvm"
        if init_root != Path.cwd():
            prefix += f" -c {shlex.quote(str(init_root))}"
        steps = [
            f"{prefix} pkg sync",
            f"{prefix} validate",
            f"{prefix} run --sim {simulator} --tag smoke",
        ]
        if ui.is_json_mode():
            output.emit_json(
                "init",
                {
                    "template": template,
                    "name": project_name,
                    "simulator": simulator,
                    "bare": False,
                    "created": created,
                },
                next_=steps,
            )
            return 0
        ui.summary(
            f"initialized {template} {simulator} project {project_name!r} "
            f"({_plural(len(created), 'file')})"
        )
        output.emit_next(steps)
        return 0
    simulator = args.simulator or "fake"
    init_root.mkdir(parents=True, exist_ok=True)
    created = init_project(
        root=init_root,
        simulator=simulator,
        bare=args.bare,
        agents=args.agents,
    )
    if ui.is_json_mode():
        output.emit_json(
            "init",
            {"simulator": simulator, "bare": args.bare, "created": created},
            next_=["solouvm validate", "solouvm list", "solouvm regress"],
        )
        return 0
    ui.summary(f"initialized {simulator} project ({_plural(len(created), 'file')})")
    output.emit_next(["solouvm validate", "solouvm regress"])
    return 0


def _cmd_config(args: argparse.Namespace) -> int:
    if args.placeholders:
        if args.key is not None:
            raise ConfigError("KEY and --placeholders cannot be used together", code="CFG_INVALID")
        placeholders = get_placeholders()
        if ui.is_json_mode():
            output.emit_json("config", {"placeholders": placeholders})
        else:
            ui.raw(format_placeholders(placeholders))
        return 0
    config, _ = _load_ctx(args)
    entries = show_config(config, key=args.key)
    shown, trunc = output.truncate_items(entries, _limit(args), more="solouvm config --limit 0")
    if ui.is_json_mode():
        output.emit_json("config", {"entries": shown, "total": len(entries)}, truncated=trunc)
        return 0
    ui.raw(format_show_config(shown))
    return 0


def _cmd_files(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    return show_pkg_files(config, args, limit=_limit(args))


def _cmd_validate(args: argparse.Namespace) -> int:
    if exc := getattr(args, "validation_error", None):
        report = ValidationReport(
            issues=[
                ValidationIssue(
                    file=exc.file,
                    line=exc.line,
                    severity="error",
                    message=exc.message,
                    code=exc.code,
                    hint=exc.hint,
                )
            ]
        )
    else:
        config = args.project_config
        report = ValidationReport(issues=[])
        for name in [args.sim] if args.sim else config.simulators:
            variant = config if name == config.active_simulator else config.for_simulator(name)
            with runtime.use_simulator(variant.profile):
                checked = validate_project(
                    config.root,
                    config=variant,
                    warn_missing_packages=args.sim is None and name != config.default_simulator,
                )
            report.issues.extend(
                replace(issue, message=f"[sim={name}] {issue.message}") for issue in checked.issues
            )
    exit_code = 0 if report.ok else 2
    if ui.is_json_mode():
        data = {
            "valid": report.ok,
            "error_count": len(report.errors),
            "warning_count": len(report.warnings),
            "issues": [issue.to_dict() for issue in report.issues],
        }
        output.emit_json("validate", data, next_=["solouvm list"] if report.ok else [])
        return exit_code
    if report.issues:
        ui.raw(report.format_text())
    else:
        ui.summary(report.format_text())
    return exit_code


def _cmd_schema(args: argparse.Namespace) -> int:
    data = get_schema(args.name)
    if ui.is_json_mode():
        output.emit_json("schema", data)
    else:
        print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def _cmd_list(args: argparse.Namespace) -> int:
    config = args.project_config
    stages = [stage.strip() for stage in (args.stage or "").split(",") if stage.strip()]
    allowed_stages = {stage.value for stage in Stage}
    for stage in stages:
        if stage not in allowed_stages:
            raise ConfigError(
                f"invalid stage {stage!r}; allowed: {', '.join(s.value for s in Stage)}",
                code="CFG_INVALID",
            )
    tags, excluded_tags = set(args.tag), set(args.exclude_tag)
    groups, excluded_groups = set(args.group), set(args.exclude_group)

    def matches(case: Case) -> bool:
        return bool(
            (not stages or case.stage in stages)
            and (not args.case or any(case.matches(pattern) for pattern in args.case))
            and (not tags or tags.intersection(case.tags))
            and not excluded_tags.intersection(case.tags)
            and (not groups or groups.intersection(case.groups))
            and not excluded_groups.intersection(case.groups)
            and (args.build is None or case.build == args.build)
            and (args.owner is None or case.owner == args.owner)
        )

    sources = [source for source in collect_cases_with_sources(config) if matches(source.case)]
    sources.sort(key=lambda source: source.case.name)
    if not sources and not args.allow_empty:
        hint = other_simulator_selection_hint(config, lambda cases: any(map(matches, cases)))
        raise ConfigError(
            "no cases matched selection",
            code="SELECT_EMPTY",
            hint=hint or "use --allow-empty if intentional",
        )

    shown, trunc = output.truncate_items(sources, _limit(args), more="solouvm list --limit 0")
    records = []
    rows = []
    for source in shown:
        case = source.case
        filename = os.path.relpath(source.file, config.root)
        counts = Counter(note.status for note in case.notes if isinstance(note, Bug))
        bugs = {"open": counts["open"], "fixed": counts["fixed"]}
        bugs["total"] = bugs["open"] + bugs["fixed"]
        if ui.is_json_mode():
            records.append(
                {
                    "name": case.name,
                    "alias": case.alias,
                    "group": list(case.groups),
                    "file": filename,
                    "line": source.line,
                    "stage": case.stage,
                    "tags": list(case.tags),
                    "owner": case.owner or None,
                    "bugs": bugs,
                }
            )
        else:
            location = f"{filename}:{source.line}" if source.line is not None else filename
            rows.append(
                [
                    case.name,
                    case.alias or "-",
                    ",".join(case.groups) or "-",
                    location,
                    case.stage,
                    ",".join(case.tags) or "-",
                    case.owner or "-",
                    str(bugs["total"]),
                ]
            )
    if ui.is_json_mode():
        output.emit_json(
            "list",
            {"total_cases": len(sources), "cases": records},
            truncated=trunc,
            next_=["solouvm plan", "solouvm gen"],
        )
        return 0
    ui.table(
        ["CASE", "ALIAS", "GROUP", "FILE", "STAGE", "TAGS", "OWNER", "BUGS"],
        rows,
        limit=0,
        right_align=[False, False, False, False, False, False, False, True],
    )
    if trunc:
        ui.info(f"... omitted {trunc['omitted']}; use {trunc['more']}")
    ui.summary(_plural(len(sources), "case"))
    return 0


def _check_testplan_cases(testplan, cases: list, config: Config) -> None:
    """Validate a project-level testplan against the cases of every instance.

    The current instance supplies the case objects; names that only another
    simulator instance exports are accepted for ``Testpoint.tests``.
    """
    try:
        testplan.check_cases(cases)
    except ConfigError:
        others, _complete = other_simulator_case_names(config)
        if not others:
            raise
        known = [case.name for case in cases]
        known.extend(sorted(others - set(known)))
        testplan.check_cases(cases, known_cases=known)


def _report_testplan_data(config: Config, payload: dict, run_id: str) -> dict[str, object] | None:
    """Feature summary for a stored run: snapshot first, current mapping as fallback.

    The current project mapping is advisory for historical runs: when it cannot
    be loaded or no longer matches, the base report still succeeds.
    """
    snapshot = load_testplan_snapshot(run_dir(config.root, run_id))
    if snapshot is not None:
        return report_testplan_data(snapshot, payload)
    try:
        testplan = load_testplan(config.root)
        if testplan is None:
            return None
        cases = collect_cases(config)
        _check_testplan_cases(testplan, cases, config)
    except SolouvmError as exc:
        ui.warning(f"testplan unavailable for run {run_id}: {exc.message}")
        return None
    return report_testplan_data(testplan, payload, cases)


def _cmd_plan(args: argparse.Namespace) -> int:
    config, _provider = _load_ctx(args)
    cases = collect_cases(config)
    warns: list[str] = []
    preview_id = (
        "preview"
        if (getattr(args, "shard_seed", None) or os.environ.get("SOLOUVM_SHARD_SEED", "").strip())
        else f"preview-{os.urandom(4).hex()}"
    )
    plan = build_plan(
        cases=cases,
        config=config,
        selection=_selection(args),
        run_id=preview_id,
        allow_empty=args.allow_empty,
        force=True,
        order=args.order,
        durations=case_durations(config.root, simulator=config.active_simulator)
        if args.order == "duration"
        else None,
        shard=args.shard,
        on_warning=warns.append,
        rng_seed=getattr(args, "shard_seed", None),
    )
    for w in warns:
        ui.warning(w)
    testplan = load_testplan(config.root)
    testplan_data = None
    if testplan is not None:
        _check_testplan_cases(testplan, cases, config)
        testplan_data = plan_testplan_data(testplan, plan.jobs, cases)
    cmap = {c.name: c for c in cases}
    shown, trunc = output.truncate_items(plan.jobs, _limit(args), more="solouvm plan --limit 0")
    if ui.is_json_mode():
        data: dict[str, object] = {
            "total_jobs": len(plan.jobs),
            "total_cases": len({j.case for j in plan.jobs}),
            "jobs": [
                {
                    "job_id": j.job_id,
                    "case": j.case,
                    "alias": cmap[j.case].alias,
                    "seed": j.seed,
                    "build": j.build,
                    "tags": list(j.tags),
                    "stage": cmap[j.case].stage,
                }
                for j in shown
            ],
        }
        if testplan_data is not None:
            data["testplan"] = testplan_data
        if "group" in plan.selection:
            data["selection"] = plan.selection
        output.emit_json("plan", data, truncated=trunc, next_=["solouvm gen", "solouvm regress"])
        return 0
    rows = [
        [
            j.job_id,
            j.case,
            cmap[j.case].alias or "-",
            str(j.seed),
            j.build,
            ",".join(j.tags) or "-",
            cmap[j.case].stage,
        ]
        for j in shown
    ]
    ui.table(["JOB", "CASE", "ALIAS", "SEED", "BUILD", "TAGS", "STAGE"], rows, limit=0)
    if trunc:
        ui.info(f"... omitted {trunc['omitted']}; use {trunc['more']}")
    ui.summary(
        f"{_plural(len(plan.jobs), 'job')} from {_plural(len({j.case for j in plan.jobs}), 'case')}"
    )
    if testplan_data is not None:
        ui.raw("")
        ui.raw(render_plan_testplan(testplan_data))
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    if not math.isfinite(args.probe_timeout) or args.probe_timeout <= 0:
        raise ConfigError("--probe-timeout must be a finite number greater than zero")
    config = getattr(args, "project_config", None)
    config_error = getattr(args, "doctor_error", None)
    json_mode = ui.is_json_mode()
    checks: list[DoctorCheck] = []
    summary: dict[str, str | None] = {"workdir": None, "tool_version": None}
    names = [args.sim] if args.sim else list(config.simulators) if config else []

    def _record(check: DoctorCheck) -> None:
        checks.append(check)
        if not json_mode:
            ui.summary("\n".join(format_doctor_check(check)))
            sys.stdout.flush()

    if config_error is not None:
        for check in doctor_config_failure(config_error, check_make=True):
            _record(check)
    elif config is not None:
        for name in names:
            primary = name == (args.sim or config.default_simulator)

            def _on_check(check: DoctorCheck, *, sim: str = name, required: bool = primary) -> None:
                if required and check.name in {"workdir", "simulator_version"}:
                    key = "workdir" if check.name == "workdir" else "tool_version"
                    summary[key] = check.summary_value
                _record(
                    replace(
                        check,
                        name=f"[sim={sim}] {check.name}",
                        required=required and check.required,
                    )
                )

            variant = config
            try:
                if name != config.active_simulator:
                    variant = config.for_simulator(name)
                with runtime.use_simulator(variant.profile):
                    provider = get_provider(variant)
            except Exception as exc:
                pcfg = variant.providers.get(variant.effective_provider)
                check_make = pcfg is None or pcfg.launcher.kind in {"make", "local"}
                for check in doctor_config_failure(exc, check_make=check_make):
                    _on_check(check)
                continue
            options = {}
            if json_mode or args.probe_compile:
                options["detailed"] = True
            if args.probe_compile:
                options["probe_timeout"] = args.probe_timeout
            with runtime.use_simulator(variant.profile):
                run_doctor(variant, provider, on_check=_on_check, **options)
    ok = all(check.ok for check in checks if check.required)
    code = 0 if ok else 2
    if json_mode:
        payload = [check.to_dict(with_layer=True) for check in checks]
        output.emit_json(
            "doctor",
            {
                "ok": ok,
                "checks": payload,
                "failed_layer": next(
                    (check["layer"] for check in payload if check["required"] and not check["ok"]),
                    None,
                ),
                "summary": summary,
            },
        )
        return code
    ui.summary(f"\n{format_doctor_summary(checks)}")
    return code


def _cmd_new(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    agents = [a.strip() for a in args.agents.split(",") if a.strip()] if args.agents else None
    tdir = Path(config.uvm.templates) if config.uvm.templates else None
    if tdir and not tdir.is_absolute():
        tdir = Path(config.root) / tdir
    created = create_component(
        config.root,
        args.kind,
        args.name,
        env_name=args.env_name,
        agent_name=args.agent_name,
        agents=agents,
        templates_dir=tdir,
        config=config,
    )
    rels = [p.relative_to(config.root).as_posix() for p in created]
    if ui.is_json_mode():
        output.emit_json("new", {"kind": args.kind, "name": args.name, "files": rels})
        return 0
    for r in rels:
        ui.info(f"created {r}")
    ui.summary(f"generated {args.kind} {args.name!r} ({_plural(len(rels), 'file')})")
    return 0


def _cmd_uvm_sync(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    rep = uvm_sync(
        config.root, env=args.env_name, agent=args.agent_name, dry_run=args.dry_run, config=config
    )
    data = {
        "dry_run": rep.dry_run,
        "updated": [p.as_posix() for p in rep.updated],
        "created": [p.as_posix() for p in rep.created],
        "orphans": [p.as_posix() for p in rep.orphans],
        "modified_outside": [p.as_posix() for p in rep.modified_outside],
        "extra_files": [p.as_posix() for p in rep.extra_files],
        "review_connections": [p.as_posix() for p in rep.review_connections],
        "diff": rep.diff,
    }
    if ui.is_json_mode():
        output.emit_json("uvm sync", data)
        return 0
    if args.dry_run and rep.diff:
        ui.raw(rep.diff, respect_quiet=True)
    for path in rep.review_connections:
        ui.warning(f"review DUT connections in {path}")
    ui.summary(
        f"uvm sync: {len(rep.updated)} updated, {len(rep.created)} created, "
        f"{_plural(len(rep.orphans), 'orphan')}, "
        f"{_plural(len(rep.modified_outside), 'outside edit')}"
    )
    return 0


def _cmd_uvm_diff(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    diff_text = uvm_diff(config.root, env=args.env_name, agent=args.agent_name, config=config)
    if ui.is_json_mode():
        output.emit_json("uvm diff", {"diff": diff_text})
        return 0
    if diff_text:
        ui.raw(diff_text)
    else:
        ui.summary("(no changes)")
    return 0


def _cmd_lint_style(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    flist = package_files(config, local=True)
    issues = lint_style(config.root, files=flist)
    has_err = any(i.severity == "error" for i in issues)
    code = 1 if issues else 0
    if ui.is_json_mode():
        output.emit_json(
            "lint-style",
            {
                "ok": not issues,
                "issues": [
                    {"file": i.file, "line": i.line, "severity": i.severity, "message": i.message}
                    for i in issues
                ],
            },
        )
        return code
    for issue in issues:
        ui.raw(issue.format(), respect_quiet=True)
    ui.summary(f"lint-style: {_plural(len(issues), 'issue')}" + (" (errors)" if has_err else ""))
    return code


def _cmd_fmt(args: argparse.Namespace) -> int:
    return format_project(args.project_config, args.paths, check=args.check, show_diff=args.diff)


def _plan_for_exec(config: Config, provider: Provider, args: argparse.Namespace) -> Plan:
    cases = collect_cases(config)
    warns: list[str] = []
    is_dry = bool(getattr(args, "dry_run", False))
    run_id = pipeline.make_run_id(config.root, reserve=not is_dry)
    try:
        plan = build_plan(
            cases=cases,
            config=config,
            selection=_selection(args),
            run_id=run_id,
            allow_empty=getattr(args, "allow_empty", False),
            force=getattr(args, "force", False),
            order=getattr(args, "order", "name"),
            durations=(
                case_durations(config.root, simulator=config.active_simulator)
                if getattr(args, "order", None) == "duration"
                else None
            ),
            shard=getattr(args, "shard", None),
            on_warning=warns.append,
            rng_seed=getattr(args, "shard_seed", None),
        )
    except BaseException:
        if not is_dry:
            with contextlib.suppress(OSError):
                run_dir(config.root, run_id).rmdir()
        raise
    plan.provider = provider.name
    for w in warns:
        ui.warning(w)
    return plan


def _collect_execution_files(args: argparse.Namespace, *, auto_fetch: bool = True):
    config, provider = _load_ctx(args)
    files = collect_project_files(config, auto_fetch=auto_fetch)
    config = config.refresh_package_commits()
    args.project_config = config
    return config, provider, files


def _cmd_gen(args: argparse.Namespace) -> int:
    config, provider, flist = _collect_execution_files(args)
    plan = _plan_for_exec(config, provider, args)
    res = pipeline.gen(
        config=config,
        plan=plan,
        files=flist,
        provider=provider,
        _stage=(1, 1),
        _emit_json_events=False,
    )
    if ui.is_json_mode():
        output.emit_json("gen", res, next_=["solouvm build", "solouvm regress"])
        return 0
    ui.summary(f"generated run {plan.run_id} ({_plural(len(plan.jobs), 'job')})")
    output.emit_next(["make build", "make regress"])
    return 0


def _cmd_build(args: argparse.Namespace) -> int:
    config, provider, flist = _collect_execution_files(args, auto_fetch=not args.dry_run)
    plan = _plan_for_exec(config, provider, args)
    res = pipeline.build(
        config=config,
        plan=plan,
        provider=provider,
        files=flist,
        rebuild=args.rebuild,
        modes=args.build_modes or None,
        dry_run=args.dry_run,
        jobs=args.jobs,
        verbose=args.verbose,
    )
    if ui.is_json_mode():
        output.emit_json("build", res)
        return 0
    if args.dry_run:
        ui.raw("\n".join(str(c) for c in res.get("commands", [])))
    else:
        ui.summary(f"built {_plural(len(res['modes']), 'mode')} for run {plan.run_id}")
    return 0


def _run_or_regress(args: argparse.Namespace, *, require_selector: bool) -> int:
    if require_selector and not (args.case or args.tag or args.group or args.stage):
        raise ConfigError(
            "solouvm run requires --case, --tag, --group, or --stage "
            "(use 'solouvm regress' for all)",
            code="CFG_INVALID",
            hint="pass --case NAME or --group GROUP, or use 'solouvm regress'",
        )
    budget_s = _parse_budget_arg(getattr(args, "budget", None))
    max_fail = _validate_max_fail(getattr(args, "max_fail", None))
    config, provider, flist = _collect_execution_files(args, auto_fetch=not args.dry_run)
    source = pipeline.resolve_build_source(config, args.use_build_from)
    plan = _plan_for_exec(config, provider, args)
    _results, payload, code = pipeline.run_regression(
        config=config,
        plan=plan,
        provider=provider,
        files=flist,
        jobs=args.jobs,
        detach=args.detach,
        wave=args.wave,
        retry=args.retry,
        max_fail=max_fail,
        budget_s=budget_s,
        dry_run=args.dry_run,
        rebuild=args.rebuild,
        build_source=source,
        verbose=args.verbose,
    )
    cmd_label = "run" if require_selector else "regress"
    if ui.is_json_mode():
        if payload is not None and "group" in plan.selection:
            payload = {**payload, "selection": plan.selection}
        if args.dry_run or args.detach:
            output.emit_json(cmd_label, payload)
        else:
            output.emit_json(
                cmd_label,
                payload,
                next_=[f"solouvm triage plan --run {plan.run_id}"] if code == 1 else [],
            )
    elif args.dry_run and payload is not None:
        ui.raw("\n".join(str(c) for c in payload.get("commands", [])))
    elif args.detach and code == 0:
        ui.summary(f"started detached run {plan.run_id}")
        output.emit_next([f"solouvm status --run {plan.run_id}"])
    return code


def _cmd_rerun(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    budget_s = _parse_budget_arg(getattr(args, "budget", None))
    max_fail = _validate_max_fail(getattr(args, "max_fail", None))
    failed = bool(args.failed or (not args.status and args.note_ref is None))
    new_plan, _results, payload, code = pipeline.rerun(
        config=config,
        provider=provider,
        run_id=args.run_id,
        failed=failed,
        statuses=args.status,
        note_ref=_record_ref(config, args.note_ref) if args.note_ref is not None else None,
        wave=args.wave,
        retry=args.retry,
        max_fail=max_fail,
        budget_s=budget_s,
        jobs=args.jobs,
        detach=args.detach,
        dry_run=args.dry_run,
        rebuild=args.rebuild,
        use_build_from=args.use_build_from,
        verbose=args.verbose,
        force=args.force,
    )
    if ui.is_json_mode():
        output.emit_json("rerun", payload)
    elif args.dry_run and payload is not None:
        ui.raw("\n".join(str(c) for c in payload.get("commands", [])))
    elif args.detach and code == 0:
        ui.summary(f"started rerun {new_plan.run_id}")
    return code


def _cmd_check(args: argparse.Namespace) -> int:
    config = args.project_config
    linters = select_linters(config.check, args.linters)
    if config.check.enabled:
        config, provider, flist = _collect_execution_files(args)
        res, code = run_check(
            config=config,
            files=flist,
            provider=provider,
            where=args.where,
            fmt=args.fmt,
        )
        if linters:
            res.linters = run_linters(config, flist, linters)
        if config.check.spyglass.enabled:
            from solouvm.check.spyglass import run_spyglass

            res.linters["spyglass"] = run_spyglass(config)
        for name, linter in res.linters.items():
            if linter.skip_reason:
                continue
            res.layers.append(name)
            res.diagnostics.extend(linter.diagnostics)
            res.error_count += linter.errors
            res.warning_count += linter.warnings
            if linter.errors:
                res.ok, code = False, 2
    else:
        res, code = (
            CheckResult(
                skipped=True,
                skip_reason=config.check.reason or "disabled",
                sim=config.active_simulator,
            ),
            0,
        )

    if ui.is_json_mode():
        output.emit_json("check", res.to_dict())
    elif args.fmt == "json":
        print(format_check_result(res, fmt="json"))
    else:
        if REMOTE_FALLBACK_WARNING in res.warnings:
            ui.warning(REMOTE_FALLBACK_WARNING)
            res = replace(
                res, warnings=[item for item in res.warnings if item != REMOTE_FALLBACK_WARNING]
            )
        if res.skipped and args.fmt == "gcc":
            ui.warning(format_check_result(res))
        else:
            result = format_check_result(res, fmt=args.fmt)
            if result:
                ui.raw(result)
        if res.skipped and args.fmt == "text":
            next_command = f"solouvm build --sim {config.active_simulator}"
            for name in config.simulators:
                settings = config._sim_settings.get(name)
                check = config.check if settings is None else settings.check
                if name != config.active_simulator and check.enabled:
                    next_command = f"solouvm check --sim {name}"
                    break
            output.emit_next([next_command])
    return code


def _cmd_lsp(args: argparse.Namespace) -> int:
    if args.check and args.stdout:
        raise ConfigError("--check and --stdout cannot be used together", code="CFG_INVALID")
    config, _provider, flist = _collect_execution_files(args, auto_fetch=False)
    res = generate_lsp_artifacts(config, flist, check=args.check, stdout=args.stdout)
    if ui.is_json_mode():
        output.emit_json("lsp", res.to_dict())
        return 0 if res.ok else 1
    for warning in res.warnings:
        ui.warning(warning)
    if args.stdout:
        blocks = [f"=== {rel} ===\n{content}".rstrip("\n") for rel, content in res.files.items()]
        ui.raw("\n\n".join(blocks))
        return 0
    if args.check:
        if res.ok:
            ui.summary(f"lsp artifacts up-to-date ({len(res.files)} files)")
            return 0
        for stale in res.stale:
            ui.info(f"stale: {stale}")
        ui.summary(f"lsp artifacts out of date ({_plural(len(res.stale), 'file')})")
        return 1
    ui.summary(
        f"generated lsp artifacts ({len(res.written)} written, {len(res.unchanged)} unchanged; "
        f"default build: {FULL_FILELIST_REL})"
    )
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    if args.run_id is None and not args.watch:
        entries = [
            entry
            for entry in list_history(config.root)
            if not args.sim or (not entry["legacy"] and entry["simulator"] == args.sim)
        ]
        shown, truncated = output.truncate_items(
            entries, _limit(args), more="solouvm status --limit 0"
        )
        if ui.is_json_mode():
            output.emit_json("status", {"runs": shown}, truncated=truncated)
        else:
            ui.table(
                ["RUN", "SIMULATOR", "STATUS"],
                [
                    [
                        str(entry["run_id"]),
                        f"{entry['simulator'] or '-'} (legacy)"
                        if entry["legacy"]
                        else str(entry["simulator"] or "-"),
                        str(entry["status"]),
                    ]
                    for entry in shown
                ],
                limit=0,
            )
            if truncated:
                ui.info(f"... omitted {truncated['omitted']}; use {truncated['more']}")
        return 0
    if args.run_id is None and args.sim:
        args.run_id = _latest_sim_run(config, args.sim)
    actual_run = resolve_run_id(config.root, args.run_id)
    provider, _ = _resolve_run_provider(config, provider, args, actual_run)
    snap = pipeline.status_run(
        config=config,
        provider=provider,
        run_id=actual_run,
        watch=args.watch,
    )
    if ui.is_json_mode():
        output.emit_json("status", snap)
        return 0
    s = snap["summary"]
    sim_val = f"{snap['simulator'] or '-'}{' (legacy)' if snap['legacy'] else ''}"
    ui.raw(
        ui.format_kv(
            [
                ("RUN", snap["run_id"]),
                ("SIMULATOR", sim_val),
                ("DONE", f"{s['done']}/{s['total']}"),
                ("RUNNING", s["running"]),
                ("QUEUED", s["queued"]),
                ("ACTIVE", snap["active"]),
            ]
        )
    )
    return 0


def _cmd_log(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    actual_run = (
        _latest_sim_run(config, args.sim)
        if args.run_id is None and args.sim
        else resolve_run_id(config.root, args.run_id)
    )
    provider, plan = _resolve_run_provider(config, provider, args, actual_run)
    data = pipeline.read_job_log(
        config=config,
        provider=provider,
        job_id=args.job_id,
        run_id=actual_run,
        try_num=args.try_num,
        tail=args.tail,
        lines_range=_lines_range(args.lines),
        around=args.around,
        context=args.context,
        grep=args.grep,
        follow=args.follow,
        build_mode=args.build_mode,
        limit=_limit(args, 200),
    )
    if ui.is_json_mode():
        output.emit_json(
            "log", {**data, **run_identity(config.root, plan)}, truncated=data["truncated"]
        )
        return 0
    if not args.follow:
        if plan.legacy:
            ui.info(f"simulator={run_identity(config.root, plan)['simulator'] or '-'} (legacy)")
        for row in data["lines"]:
            ui.raw(f"{row['line']}: {row['text']}", respect_quiet=True)
        if data["truncated"]:
            t = data["truncated"]
            ui.info(f"... omitted {t['omitted']}; use {t['more']}")
    return 0


def _cmd_explain(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    provider, plan = _resolve_run_provider(config, provider, args, actual_run)
    if ui.is_json_mode():
        data = explain_data(
            config=config,
            plan=plan,
            run_id=actual_run,
            job_id=args.job_id,
            try_num=args.try_num,
            provider=provider,
        )
        output.emit_json("explain", {**data, **run_identity(config.root, plan)})
        return 0
    md = explain(
        config=config,
        plan=plan,
        run_id=actual_run,
        job_id=args.job_id,
        try_num=args.try_num,
        provider=provider,
    )
    if plan.legacy:
        print(f"Simulator: {run_identity(config.root, plan)['simulator'] or '-'} (legacy)")
    print(md)
    return 0


def _cmd_wave(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    provider, _ = _resolve_run_provider(config, provider, args, actual_run)
    signals = [s.strip() for s in args.signals.split(",") if s.strip()]
    data = query_wave(
        config=config,
        run_id=actual_run,
        job_id=args.job_id,
        provider=provider,
        signals=signals,
        time_from=args.time_from,
        time_to=args.time_to,
        changes_only=args.changes,
        limit=_limit(args, 200),
        try_num=args.try_num,
    )
    if ui.is_json_mode():
        output.emit_json("wave", data)
        return 0
    print(format_wave_table(data))
    return 0


def _cmd_stop(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    use_plan_provider = not bool(getattr(args, "provider", None))
    target_run = args.run_id
    if target_run is not None:
        actual_run = resolve_run_id(config.root, target_run)
        provider, _ = _resolve_run_provider(config, provider, args, actual_run)
        target_run = actual_run
        use_plan_provider = False
    res = pipeline.stop_run(
        config=config,
        provider=provider,
        run_id=target_run,
        use_plan_provider=use_plan_provider,
    )
    if ui.is_json_mode():
        output.emit_json("stop", res)
    else:
        ui.summary(f"stopped run {res['run_id']}")
    return 0


def _cmd_judge(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    rdir = run_dir(config.root, actual_run)
    provider, plan = _resolve_run_provider(config, provider, args, actual_run)
    root = Path(config.root)
    if not args.partial and (
        run_is_active(rdir)
        or pipeline.status_run(config=config, provider=provider, run_id=actual_run)["active"]
    ):
        raise RunActiveError(
            f"run {actual_run!r} is still active",
            hint="wait for completion or pass --partial",
        )
    started = time.monotonic()
    jobs_desc = _plural(len(plan.jobs), "job")
    with ui.live_runner(f"judge {actual_run}"):
        ui.stage_start("judge", f"evaluating {jobs_desc}", index=1, total=1)
        try:
            hooks.run_hook(
                phase="pre",
                stage="judge",
                root=root,
                command="judge",
                config=config,
                plan=plan,
                provider=provider,
                run_id=actual_run,
                emit_json_events=False,
            )
            results = judge_run(
                config=config,
                plan=plan,
                provider=provider,
                allow_missing=args.allow_missing,
                partial=args.partial,
            )
            payload = write_results(
                rdir,
                results,
                run_id=actual_run,
                partial=args.partial,
                judged_at=__import__("datetime").datetime.now().astimezone(),
                config=config,
            )
            code = judge_exit_code(results)
            hooks.run_hook(
                phase="post",
                stage="judge",
                root=root,
                command="judge",
                config=config,
                plan=plan,
                provider=provider,
                run_id=actual_run,
                results=results,
                payload=payload,
                exit_code=code,
                emit_json_events=False,
            )
        except BaseException:
            ui.stage_done(
                "judge",
                "failed",
                index=1,
                total=1,
                ok=False,
                duration_s=round(time.monotonic() - started, 4),
            )
            raise
        summary_map = payload["summary"]
        assert isinstance(summary_map, dict)
        passed = int(summary_map.get("passed", 0) or 0)
        total = int(summary_map.get("total", 0) or 0)
        not_passed = max(0, total - passed)
        judge_detail = (
            f"{passed}/{total} passed"
            if not_passed == 0
            else f"{passed}/{total} passed, {not_passed} failed"
        )
        ui.stage_done(
            "judge",
            judge_detail,
            index=1,
            total=1,
            ok=(code == 0),
            duration_s=round(time.monotonic() - started, 4),
        )
    if ui.is_json_mode():
        output.emit_json("judge", payload)
    else:
        ui.print_run_summary(payload, fallback_text=render_text(payload))
    return code


def _gate_output_paths(args: argparse.Namespace, formats: list[str]) -> dict[str, Path]:
    if args.output_path is None:
        return {}
    path = Path(args.output_path)
    if len(formats) == 1 and not path.is_dir():
        targets = {formats[0]: path}
    else:
        if path.exists() and not path.is_dir():
            raise ConfigError(f"cannot write multiple report formats to file {path}")
        targets = {fmt: path / DEFAULT_FILENAMES[fmt] for fmt in formats}
    reserved = {
        "plan.json",
        "env.json",
        "git.diff",
        SNAPSHOT_FILE_NAME,
        *DEFAULT_FILENAMES.values(),
    }
    for target in targets.values():
        try:
            resolved = target.resolve()
        except (OSError, RuntimeError) as exc:
            raise ConfigError(f"cannot resolve gate output path {target}: {exc}") from exc
        for candidate in (target.absolute(), resolved):
            parts = candidate.parts
            for index in range(len(parts) - 3):
                if parts[index : index + 2] != (".solouvm", "runs"):
                    continue
                relative = parts[index + 3 :]
                if relative[0] == "gates" or (len(relative) == 1 and relative[0] in reserved):
                    raise ConfigError(f"gate output would overwrite a run artifact: {target}")
    return targets


def _cmd_gate_report(args: argparse.Namespace) -> int:
    config = args.project_config
    payload = gate_report(
        config,
        args.run_id,
        args.historical_plan,
        args.gate[0],
        baseline=args.baseline,
        compare=args.compare,
    )
    formats = dict.fromkeys([*args.gate_formats, *args.gate_targets])
    html_context = HtmlContext(args.run_id, args.historical_plan) if "html" in formats else None
    # JUnit/HTML never consume the feature summary; keep them free of the
    # current testplan.py and case catalogue.
    testplan_data = (
        _report_testplan_data(config, payload, args.run_id)
        if any(fmt in ("text", "json") for fmt in formats)
        else None
    )
    rendered = {
        fmt: render_report(
            payload,
            fmt=fmt,
            project=config.project,
            include_gate=True,
            html_context=html_context,
            testplan=testplan_data,
        )
        for fmt in formats
    }
    for fmt, target in args.gate_targets.items():
        atomic_write_text(target, rendered[fmt])
    args.gate_stdout = "".join(rendered[fmt] for fmt in args.gate_formats)
    return int(payload["gate"]["status"] == "fail")


def _cmd_report(args: argparse.Namespace) -> int:
    if args.gate:
        return _cmd_gate_report(args)
    config, _ = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    payload = _report_payload(config, actual_run, args.historical_plan)
    compare_payload = (
        _report_payload(config, resolve_run_id(config.root, args.compare)) if args.compare else None
    )
    compare_data = (
        compare_results(payload, compare_payload, mode=getattr(args, "compare_mode", "status"))
        if compare_payload is not None
        else None
    )
    formats = args.formats or ["text"]
    # JUnit and HTML render stored results only; the feature summary is for
    # text/JSON output and must never gate those formats on the current project.
    testplan_data = None
    # JSON stdout merges the summary; a JSON write receipt does not.
    if any(fmt in ("text", "json") for fmt in formats) or (
        ui.is_json_mode() and args.output_path is None
    ):
        testplan_data = _report_testplan_data(config, payload, actual_run)
    html_context = HtmlContext(actual_run, args.historical_plan) if "html" in formats else None
    if args.output_path:
        out_p = Path(args.output_path)
        write_reports(
            out_p if out_p.is_dir() else out_p.parent,
            payload,
            formats=formats,
            project=config.project,
            compare=compare_data,
            output_path=None if out_p.is_dir() else out_p,
            html_context=html_context,
            testplan=testplan_data,
        )
        if ui.is_json_mode():
            output.emit_json(
                "report", {"run_id": actual_run, "formats": formats, "output": str(out_p)}
            )
        else:
            report_word = "report" if len(formats) == 1 else "reports"
            ui.summary(f"wrote {report_word} for {actual_run} to {out_p}")
        return 0
    if ui.is_json_mode():
        json_data = dict(payload)
        if testplan_data is not None:
            json_data["testplan"] = testplan_data
        if compare_data is not None:
            json_data["compare"] = compare_data
        output.emit_json("report", json_data)
        return 0
    for fmt in formats:
        if fmt == "text" and ui.use_rich():
            ui.print_run_summary(
                payload,
                compare=compare_data,
                fallback_text=render_text(payload, compare=compare_data, testplan=testplan_data),
            )
            if testplan_data is not None:
                ui.raw("")
                ui.raw(render_report_testplan(testplan_data))
        else:
            print(
                render_report(
                    payload,
                    fmt=fmt,
                    project=config.project,
                    compare=compare_data,
                    html_context=html_context,
                    testplan=testplan_data,
                )
            )
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    if args.case is not None and args.case_filter is not None:
        raise ConfigError("specify the case either positionally or with --case")
    selector = args.case_filter if args.case_filter is not None else args.case
    if selector is not None:
        try:
            cases = collect_cases(config)
        except ConfigError as exc:
            if exc.code != "CFG_NOT_FOUND":
                raise
            cases = []
        name = resolve_case_name(cases, selector)
        entries = case_history(config.root, name or selector)
        if name is None and not entries:
            raise ConfigError(f"case {selector!r} not found", code="CASE_INVALID")
        shown, trunc = output.truncate_items(
            entries, _limit(args), more=f"solouvm history {name or selector} --limit 0"
        )
        if ui.is_json_mode():
            output.emit_json(
                "history", {"case": name or selector, "entries": shown}, truncated=trunc
            )
            return 0
        rows = [
            [
                str(e["run_id"]),
                str(e["status"]),
                f"{float(e['duration_s']):.3f}s" if e.get("duration_s") is not None else "-",
            ]
            for e in shown
        ]
        ui.table(["RUN_ID", "STATUS", "DURATION"], rows, limit=0)
        if trunc:
            ui.info(f"... omitted {trunc['omitted']}; use {trunc['more']}")
        return 0
    entries = list_history(config.root)
    shown, trunc = output.truncate_items(entries, _limit(args), more="solouvm history --limit 0")
    if ui.is_json_mode():
        output.emit_json("history", {"runs": shown}, truncated=trunc)
        return 0
    rows = [
        [
            str(e["run_id"]),
            str(e["created_at"]),
            f"{e['passed']}/{e['total']}",
            str(e["commit"] or "-"),
        ]
        for e in shown
    ]
    ui.table(["RUN_ID", "CREATED", "PASSED", "COMMIT"], rows, limit=0)
    if trunc:
        ui.info(f"... omitted {trunc['omitted']}; use {trunc['more']}")
    return 0


def _cmd_notes(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    if args.next_id:
        cases = collect_cases(config)
        name = resolve_case_name(cases, args.next_id) or args.next_id
        nid = next_bug_id(cases, name)
        if ui.is_json_mode():
            output.emit_json("notes", {"case": name, "next_id": nid})
        else:
            print(nid)
        return 0
    filters: dict[str, object] = {
        "types": args.types,
        "statuses": args.statuses,
        "owner": args.owner,
        "since": args.since,
        "until": args.until,
        "overdue": args.overdue,
        "case": args.case,
        "tag": args.tag,
        "exclude_tag": args.exclude_tag,
    }
    res = query_notes(config=config, filters=filters)
    rows = res["rows"]
    assert isinstance(rows, list)
    shown_rows, trunc = output.truncate_items(rows, _limit(args), more="solouvm notes --limit 0")
    shown_res = {**res, "rows": shown_rows}
    if ui.is_json_mode():
        output.emit_json("notes", shown_res, truncated=trunc)
        return 0
    print(format_notes_table(shown_res))
    if trunc:
        ui.info(f"... omitted {trunc['omitted']}; use {trunc['more']}")
    return 0


def _cmd_bug_add(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    name = _record_case_name(config, args.case)
    bug = bug_add(
        config=config,
        case_name=name,
        title=args.title,
        seed=args.seed,
        run_id=args.run_id,
        job_id=args.job_id,
        owner=args.owner,
        link=args.link,
        body=args.body,
        author=args.author,
        bug_id=args.bug_id,
        role=args.role,
    )
    ref = f"{name}#{bug.id}"
    if ui.is_json_mode():
        output.emit_json("bug add", {"case": name, "ref": ref, "bug": asdict(bug)})
        return 0
    ui.summary(f"added bug {ref}: {bug.title}")
    return 0


def _cmd_bug_update(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    ref = _record_ref(config, args.ref)
    bug = bug_update(
        config=config,
        ref=ref,
        status=args.status,
        owner=args.owner,
        link=args.link,
        append_body=args.append_body,
        author=args.author,
        role=args.role,
    )
    if ui.is_json_mode():
        output.emit_json("bug update", {"ref": ref, "bug": asdict(bug)})
        return 0
    ui.summary(f"updated bug {ref} (status={bug.status})")
    return 0


def _cmd_note_add(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    name = _record_case_name(config, args.case)
    rec = note_add(
        config=config,
        case_name=name,
        text=args.text,
        kind=args.kind,
        date_str=args.date_str,
        author=args.author,
        role=args.role,
    )
    if ui.is_json_mode():
        output.emit_json(
            "note add",
            {"case": name, "kind": args.kind, "record": asdict(rec)},
        )
        return 0
    ui.summary(f"added {args.kind} to {name}")
    return 0


def _cmd_todo_add(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    name = _record_case_name(config, args.case)
    todo = todo_add(
        config=config,
        case_name=name,
        title=args.title,
        owner=args.owner,
        due=args.due,
        author=args.author,
        role=args.role,
    )
    ref = f"{name}#{todo.id}"
    if ui.is_json_mode():
        output.emit_json("todo add", {"case": name, "ref": ref, "todo": asdict(todo)})
        return 0
    ui.summary(f"added todo {ref}: {todo.title}")
    return 0


def _cmd_todo_done(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    ref = _record_ref(config, args.ref)
    todo = todo_done(config=config, ref=ref, role=args.role)
    if ui.is_json_mode():
        output.emit_json("todo done", {"ref": ref, "todo": asdict(todo)})
        return 0
    ui.summary(f"completed todo {ref}")
    return 0


def _cmd_triage_plan(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    tasks = plan_tasks(
        config=config,
        run_id=actual_run,
        pass_policy=args.pass_policy,
        group_by=args.group_by,
    )
    shown, trunc = output.truncate_items(
        tasks, _limit(args), more=f"solouvm triage plan --run {actual_run} --limit 0"
    )
    next_cmds = [f"solouvm triage packet {tasks[0]['id']} --run {actual_run}"] if tasks else []
    if ui.is_json_mode():
        output.emit_json(
            "triage plan",
            {"run_id": actual_run, "total": len(tasks), "tasks": shown},
            truncated=trunc,
            next_=next_cmds,
        )
        return 0
    if shown:
        rows = [
            [
                str(t["id"]),
                str(t["kind"]),
                ",".join(str(c) for c in (t.get("cases") or [])) or "-",
                str(t.get("reason") or "-"),
            ]
            for t in shown
        ]
        ui.table(["TASK", "KIND", "CASES", "REASON"], rows, limit=0)
        if trunc:
            ui.info(f"... omitted {trunc['omitted']}; use {trunc['more']}")
    ui.summary(f"{_plural(len(tasks), 'triage task')} for run {actual_run}")
    output.emit_next(next_cmds)
    return 0


def _cmd_triage_packet(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    provider, _ = _resolve_run_provider(config, provider, args, actual_run)
    text = render_packet(
        config=config,
        run_id=actual_run,
        task_id=args.task,
        limit=args.limit,
        provider=provider,
    )
    if ui.is_json_mode():
        output.emit_json("triage packet", {"run_id": actual_run, "task": args.task, "packet": text})
        return 0
    print(text, end="")
    return 0


def _read_triage_doc_arg(raw_doc: str) -> str:
    if raw_doc == "-" or "\n" in raw_doc or raw_doc.lstrip().startswith("#"):
        return raw_doc
    doc_path = Path(raw_doc)
    if not doc_path.is_file():
        raise ConfigError(f"debug doc file not found: {raw_doc}", code="TRIAGE_INVALID")
    return doc_path.read_text(encoding="utf-8")


def _cmd_triage_write(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    doc_val = _read_triage_doc_arg(args.doc)
    task = write_result(
        config=config,
        run_id=actual_run,
        task_id=args.task,
        verdict=args.verdict,
        confidence=args.confidence,
        summary=args.summary,
        evidence=args.evidence,
        bugs=args.bugs,
        doc_text=doc_val,
        author=args.author,
        role=args.role,
    )
    if ui.is_json_mode():
        output.emit_json(
            "triage write",
            {"run_id": actual_run, "task": task},
            next_=[f"solouvm triage status --run {actual_run}"],
        )
        return 0
    ui.summary(f"wrote triage verdict {args.verdict} for {args.task}")
    return 0


def _cmd_triage_review(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    task = review_task(
        config=config,
        run_id=actual_run,
        task_id=args.task,
        accept=args.accept,
        reason=args.reject,
        author=args.author,
        role=args.role,
    )
    decision = "accepted" if args.accept else "rejected"
    if ui.is_json_mode():
        output.emit_json(
            "triage review",
            {"run_id": actual_run, "decision": decision, "task": task},
        )
        return 0
    ui.summary(f"{decision} triage task {args.task}")
    return 0


def _cmd_triage_status(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    tasks, code = triage_status(config=config, run_id=actual_run)
    pending = sum(1 for t in tasks if t.get("review") is None)
    stale = sum(1 for t in tasks if t.get("stale"))
    shown, trunc = output.truncate_items(
        tasks, _limit(args), more=f"solouvm triage status --run {actual_run} --limit 0"
    )
    if ui.is_json_mode():
        output.emit_json(
            "triage status",
            {
                "run_id": actual_run,
                "total": len(tasks),
                "pending": pending,
                "stale": stale,
                "tasks": shown,
            },
            truncated=trunc,
        )
        return code
    if shown:
        rows = []
        for t in shown:
            res = t.get("result")
            rev = t.get("review")
            verdict = res.get("verdict") if isinstance(res, dict) else "-"
            status_lbl = (
                rev.get("decision")
                if isinstance(rev, dict)
                else ("stale" if t.get("stale") else "pending")
            )
            rows.append([str(t["id"]), str(t["kind"]), str(verdict or "-"), str(status_lbl)])
        ui.table(["TASK", "KIND", "VERDICT", "STATUS"], rows, limit=0)
        if trunc:
            ui.info(f"... omitted {trunc['omitted']}; use {trunc['more']}")
    ui.summary(f"{_plural(len(tasks), 'task')}: {pending} pending, {stale} stale")
    return code


def _cmd_doc(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    res = export_docs(
        config=config,
        out_dir=args.out_dir,
        lang=args.lang,
        with_results=args.with_results,
    )
    if ui.is_json_mode():
        output.emit_json("doc", res)
        return 0
    ui.summary(f"exported {_plural(res['case_count'], 'case doc')} to {res['out_dir']}")
    return 0


def _cmd_progress(args: argparse.Namespace) -> int:
    config, _ = _load_ctx(args)
    data = compute_progress(config=config)
    if ui.is_json_mode():
        output.emit_json("progress", data)
        return 0
    print(format_progress(data))
    return 0


def _cmd_cov_merge(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    provider, plan = _resolve_run_provider(config, provider, args, actual_run)
    res = cov_merge(config=config, plan=plan, provider=provider, out_dir=args.out_dir)
    if ui.is_json_mode():
        output.emit_json("cov merge", res)
        return 0
    msg = f"merged {res['simulator']} coverage from {_plural(res['job_count'], 'job')}"
    if len(msg) + len(" to ") + len(str(res["merged_dir"])) + ui._TAG_WIDTH <= 100:
        ui.summary(f"{msg} to {res['merged_dir']}")
    else:
        ui.summary(msg)
        ui.info(f"merged_dir: {res['merged_dir']}")
    return 0


def _cmd_cov_report(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    actual_run = resolve_run_id(config.root, args.run_id)
    provider, plan = _resolve_run_provider(config, provider, args, actual_run)
    res = cov_report(config=config, plan=plan, provider=provider, merged_dir=args.merged_dir)
    if ui.is_json_mode():
        output.emit_json("cov report", res)
        return 0
    metrics = res.get("metrics")
    if isinstance(metrics, dict) and metrics:
        ordered_keys = [
            k for k in ("total", "line", "branch", "cond", "toggle", "fsm") if k in metrics
        ]
        extra_keys = sorted(k for k in metrics if k not in ordered_keys)
        cov_rows = [[k, f"{float(metrics[k]):.2f}%"] for k in (*ordered_keys, *extra_keys)]
        ui.compact_table(["METRIC", "COVERAGE"], cov_rows, right_align=[False, True])
    summary_msg = f"{res['simulator']} coverage report in {res['report_dir']}"
    if len(summary_msg) + ui._TAG_WIDTH <= 100:
        ui.summary(summary_msg)
    else:
        ui.summary(f"{res['simulator']} coverage report generated")
        ui.info(f"report_dir: {res['report_dir']}")
    if res.get("output") and (not (isinstance(metrics, dict) and metrics) or ui.verbosity() >= 1):
        ui.raw(str(res["output"]))
    return 0


def _cmd_clean(args: argparse.Namespace) -> int:
    config, provider = _load_ctx(args)
    if (
        args.run_id is not None
        and args.run_id.strip() != "latest"
        and not getattr(args, "provider", None)
    ):
        with contextlib.suppress(ConfigError):
            actual_run = resolve_run_id(config.root, args.run_id)
            provider, _ = _resolve_run_provider(config, provider, args, actual_run)
    with protect_configured_baselines(config):
        res = pipeline.clean_project(
            config=config,
            provider=provider,
            run_id=args.run_id,
            all_files=args.all_files,
            locks=args.locks,
            local_only=args.local_only,
            passed_jobs=args.passed_jobs,
            dry_run=args.dry_run,
        )
    if ui.is_json_mode():
        output.emit_json("clean", res)
        return 0
    if args.dry_run:
        targets = res["would_remove"]
        assert isinstance(targets, list)
        for target in targets:
            ui.raw(str(target))
        ui.summary(f"would remove {_plural(len(targets), 'item')} ({res['mode']})")
        return 0
    removed = res.get("removed") or []
    assert isinstance(removed, list)
    ui.summary(f"cleaned {_plural(len(removed), 'item')} ({res['mode']})")
    return 0


def _cmd_help(args: argparse.Namespace) -> int:
    root = Path(args.config) if args.config else Path.cwd()
    with contextlib.suppress(ConfigError):
        root = find_config(root, search_parents=(args.config is None)).parent
    data = show_help(args.topic, root=root)
    if ui.is_json_mode():
        output.emit_json("help", data)
        return 0
    if "content" in data:
        print(data["content"])
        return 0
    topics = data.get("topics") or []
    assert isinstance(topics, list)
    ui.compact_table(["TOPIC"], [[str(t)] for t in topics])
    ui.info(str(data.get("usage", "solouvm help <topic>")))
    return 0


def _cmd_update(args: argparse.Namespace) -> int:
    res = run_update(
        repo=args.repo,
        ref=args.ref,
        mode=args.install_mode,
        prefix=args.prefix,
        python_bin=args.python_bin,
        dry_run=args.dry_run,
    )
    if ui.is_json_mode():
        output.emit_json("update", res)
        return 0
    if args.dry_run:
        cmds = res.get("commands") or []
        assert isinstance(cmds, list)
        ui.raw("\n".join(str(c) for c in cmds))
        return 0
    out_text = str(res.get("output") or "").strip()
    if out_text and not ui.is_quiet():
        print(out_text)
    summary_msg = f"updated solouvm to {res['version']} ({res['commit']}) at {res['bin_path']}"
    if len(summary_msg) + ui._TAG_WIDTH <= 100:
        ui.summary(summary_msg)
    else:
        ui.summary(f"updated solouvm to {res['version']} ({res['commit']})")
        ui.info(f"bin_path: {res['bin_path']}")
    return 0


def _cmd_completion(args: argparse.Namespace) -> int:
    script = generate_completion(args.shell)
    if ui.is_json_mode():
        output.emit_json("completion", {"shell": args.shell, "script": script})
        return 0
    if not script.endswith("\n"):
        script += "\n"
    sys.stdout.write(script)
    return 0


def _cmd_pkg_list(args: argparse.Namespace) -> int:
    config = args.project_config
    items = list_packages(config, all_simulators=args.all)
    shown, trunc = output.truncate_items(items, _limit(args), more="solouvm pkg list --limit 0")
    if ui.is_json_mode():
        output.emit_json(
            "pkg list",
            {"packages": shown, "total": len(items)},
            truncated=trunc,
        )
        return 0
    if not items:
        ui.summary("no packages configured")
        return 0
    rows = [
        [
            str(item["name"]),
            str(item["source_kind"]),
            (
                "ready"
                if (item["exists"] and item["filelist_ok"])
                else str(item["error"] or "missing")
            ),
            str(item["priority"]),
            str(item["commit"] or item["ref"] or "-"),
            ",".join(item["depends"]) or "-",
            ",".join(item["simulators"]) or "-",
        ]
        for item in shown
    ]
    ui.compact_table(
        ["NAME", "KIND", "STATUS", "PRIORITY", "REF/COMMIT", "DEPENDS", "SIMULATORS"],
        rows,
    )
    if trunc:
        ui.info(f"... omitted {trunc['omitted']}; use {trunc['more']}")
    ui.summary(_plural(len(items), "package"))
    return 0


def _run_pkg_action(args: argparse.Namespace, *, command: str, fn) -> int:
    config = args.project_config
    names = list(getattr(args, "names", None) or []) or None
    data = fn(config, names=names, all_simulators=args.all)
    if ui.is_json_mode():
        output.emit_json(command, data)
        return 0
    pkgs = data.get("packages") or []
    assert isinstance(pkgs, list)
    if not pkgs:
        ui.summary(f"{command}: {_plural(0, 'package')}")
        return 0
    rows = [
        [
            str(idx),
            str(item["name"]),
            str(item.get("status", "")),
            str(item.get("commit") or "-"),
        ]
        for idx, item in enumerate(pkgs, start=1)
    ]
    ui.compact_table(["ORDER", "NAME", "STATUS", "COMMIT"], rows)
    ui.summary(f"{command}: {_plural(len(pkgs), 'package')}")
    return 0


def _handlers() -> dict[str, Handler]:
    return {
        "init": _cmd_init,
        "config": _cmd_config,
        "files": _cmd_files,
        "validate": _cmd_validate,
        "schema": _cmd_schema,
        "list": _cmd_list,
        "plan": _cmd_plan,
        "doctor": _cmd_doctor,
        "new": _cmd_new,
        "uvm sync": _cmd_uvm_sync,
        "uvm diff": _cmd_uvm_diff,
        "lint-style": _cmd_lint_style,
        "fmt": _cmd_fmt,
        "gen": _cmd_gen,
        "build": _cmd_build,
        "run": lambda a: _run_or_regress(a, require_selector=True),
        "regress": lambda a: _run_or_regress(a, require_selector=False),
        "rerun": _cmd_rerun,
        "check": _cmd_check,
        "lsp": _cmd_lsp,
        "status": _cmd_status,
        "log": _cmd_log,
        "explain": _cmd_explain,
        "wave": _cmd_wave,
        "stop": _cmd_stop,
        "judge": _cmd_judge,
        "report": _cmd_report,
        "history": _cmd_history,
        "notes": _cmd_notes,
        "bug add": _cmd_bug_add,
        "bug update": _cmd_bug_update,
        "note add": _cmd_note_add,
        "todo add": _cmd_todo_add,
        "todo done": _cmd_todo_done,
        "triage plan": _cmd_triage_plan,
        "triage packet": _cmd_triage_packet,
        "triage write": _cmd_triage_write,
        "triage review": _cmd_triage_review,
        "triage status": _cmd_triage_status,
        "doc": _cmd_doc,
        "progress": _cmd_progress,
        "cov merge": _cmd_cov_merge,
        "cov report": _cmd_cov_report,
        "clean": _cmd_clean,
        "help": _cmd_help,
        "update": _cmd_update,
        "completion": _cmd_completion,
        "pkg list": _cmd_pkg_list,
        "pkg sync": lambda a: _run_pkg_action(a, command="pkg sync", fn=sync_packages),
        "pkg update": lambda a: _run_pkg_action(a, command="pkg update", fn=update_packages),
    }


def main(argv: list[str] | None = None) -> int:
    try:
        with runtime.command_scope():
            try:
                return _main(argv)
            finally:
                ui.reset()
                hooks.reset()
    except ConfigError as exc:
        if "--json" in (sys.argv[1:] if argv is None else argv):
            payload = output.make_error_envelope("solouvm", exc)
            print(json.dumps(payload, indent=2, ensure_ascii=False), flush=True)
        else:
            print(exc.message, file=sys.stderr)
        return exc.exit_code


def _main(argv: list[str] | None = None) -> int:
    """Parse CLI arguments and dispatch the requested subcommand."""
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    wants_json = "--json" in raw_argv
    parser = build_parser(_handlers())
    if wants_json:
        err_buf = io.StringIO()
        try:
            with contextlib.redirect_stderr(err_buf):
                args = parser.parse_args(raw_argv)
        except SystemExit as exc:
            if exc.code in (0, None):
                raise
            ui.reset()
            ui.setup(json_mode=True, quiet=False, verbose=0, limit=_DEFAULT_LIMIT)
            lines = [ln.strip() for ln in err_buf.getvalue().splitlines() if ln.strip()]
            msg = lines[-1] if lines else "invalid command-line arguments"
            return output.fail(ConfigError(msg, code="CFG_INVALID"), command="solouvm")
    else:
        args = parser.parse_args(argv)
    simulators = (getattr(args, "group_sim", None) or []) + (getattr(args, "sim", None) or [])
    args.sim = simulators[0] if simulators else None
    eff_limit = _DEFAULT_LIMIT if args.limit is None else args.limit
    ui.reset()
    ui.setup(
        json_mode=bool(args.json),
        quiet=bool(args.quiet),
        verbose=int(args.verbose),
        limit=max(eff_limit, 0),
    )
    hooks.reset()
    hooks.set_enabled(not bool(getattr(args, "no_hooks", False)))
    canon = getattr(args, "canon_cmd", "")
    try:
        if len(simulators) > 1:
            raise ConfigError("--sim may only be specified once")
        if canon.startswith("pkg ") and args.sim is not None and args.all:
            raise ConfigError("--sim and --all cannot be used together for pkg commands")
        if eff_limit < 0:
            raise ConfigError(f"invalid --limit {eff_limit}: must be >= 0", code="CFG_INVALID")
        if args.version:
            check_role(args.role, "version")
            if ui.is_json_mode():
                output.emit_json("version", {"version": VERSION})
            else:
                print(f"solouvm {VERSION}")
            return 0
        func = getattr(args, "func", None)
        if func is None:
            if ui.is_json_mode():
                raise ConfigError("missing subcommand", code="CFG_INVALID")
            parser.print_usage(sys.stderr)
            return 2
        check_role(args.role, "list" if canon == "plan" else canon)
        if getattr(args, "use_build_from", None) is not None and args.rebuild:
            raise ConfigError("--use-build-from and --rebuild cannot be used together")
        if canon == "report":
            if args.baseline is not None and not args.gate:
                raise ConfigError("--baseline requires --gate")
            if args.gate:
                default_formats = ["json"] if ui.is_json_mode() else ["text"]
                formats = list(dict.fromkeys(args.formats or default_formats))
                args.gate_formats = ["json"] if ui.is_json_mode() else formats
                args.gate_targets = _gate_output_paths(args, formats)
                if len(args.gate) != 1:
                    raise ConfigError("--gate may only be specified once")
        if canon == "list":
            rejected = [
                f"--{name.replace('_', '-')}"
                for name in ("seed", "seeds", "shard", "shard_seed", "order")
                if getattr(args, name) is not None and (name != "order" or args.order != "name")
            ]
            if rejected:
                raise ConfigError(
                    f"case catalog does not support {', '.join(rejected)}",
                    code="CFG_INVALID",
                    hint="use solouvm plan to preview jobs",
                )

        hook_root: Path | None = None
        show_placeholder_reference = canon == "config" and args.placeholders
        if (
            canon
            and canon not in {"init", "help", "update", "completion", "schema"}
            and not show_placeholder_reference
        ):
            try:
                args.project_config = _load_project(args)
                _select_command(args, args.project_config)
            except ConfigError as exc:
                if canon == "doctor":
                    args.doctor_error = exc
                elif canon == "validate" and not hasattr(args, "project_config"):
                    args.validation_error = exc
                else:
                    raise
            else:
                if canon != "fmt" and not (canon == "clean" and args.dry_run):
                    hook_root = args.project_config.root
        emit_main_pre_json = (canon in {"build", "run", "regress", "rerun"}) and not bool(
            getattr(args, "dry_run", False)
        )
        if hook_root is not None:
            hooks.run_hook(
                phase="pre",
                stage="main",
                root=hook_root,
                command=canon,
                config=args.project_config,
                plan=getattr(args, "historical_plan", None),
                emit_json_events=emit_main_pre_json,
            )
        with output.defer_json_envelope():
            rc = int(func(args))
            if hook_root is not None:
                hooks.run_hook(
                    phase="post",
                    stage="main",
                    root=hook_root,
                    command=canon,
                    config=args.project_config,
                    plan=getattr(args, "historical_plan", None),
                    exit_code=rc,
                    emit_json_events=False,
                )
    except SolouvmError as exc:
        if canon == "report" and args.gate:
            error_text = render_json(output.make_error_envelope(canon, exc))
            for target in getattr(args, "gate_targets", {}).values():
                with contextlib.suppress(SolouvmError):
                    atomic_write_text(target, error_text)
            print(error_text, end="", flush=True)
            return exc.exit_code
        return output.fail(exc, command=canon or "solouvm")
    except KeyboardInterrupt:
        return 130
    else:
        if canon == "report" and args.gate:
            print(args.gate_stdout, end="", flush=True)
        return rc
