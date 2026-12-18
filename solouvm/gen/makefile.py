"""Generate ``.solouvm/Makefile``, root ``Makefile`` and ``run.mk`` (G-01..G-05, N-11, N-12)."""

from __future__ import annotations

import posixpath
import re
import shlex
from collections.abc import Iterable, Sequence
from dataclasses import replace
from typing import TYPE_CHECKING

from solouvm import hooks
from solouvm._version import __version__
from solouvm.backends import TEMPLATE_PLACEHOLDER_RE, with_absolute_fields
from solouvm.backends.questa import QUESTA, QUESTA_LIBRARY_INI
from solouvm.backends.vcs import split_link_options, uses_builtin_uvm
from solouvm.backends.xezim import XEZIM
from solouvm.errors import ConfigError
from solouvm.gen.libraries import (
    LIB_JOB,
    build_output,
    library_dirs,
    library_requirements,
    reuse_receipt_dir,
    vcs_uvm_args,
)
from solouvm.gen.pkg import PkgFileList, external_packages, package_files, package_options
from solouvm.gen.placeholders import (
    RUN_FIELDS,
    build_placeholders,
    expand_absolute,
    expand_options,
    has_absolute_options,
    probe_absolute_root,
    require_absolute_root,
)
from solouvm.gen.shell import check_no_newlines, make_escape, relpath, sh_quote
from solouvm.units import parse_duration

if TYPE_CHECKING:
    from solouvm.backends.base import Backend
    from solouvm.collect.files import FileList
    from solouvm.config.schema import Config
    from solouvm.model import Job, Plan
    from solouvm.providers.base import Provider

__all__ = [
    "PLACEHOLDERS",
    "expand_template",
    "render_entry_makefile",
    "render_root_makefile",
    "render_run_mk",
]

PLACEHOLDERS = with_absolute_fields(RUN_FIELDS)

_BAD_TARGET_RE = re.compile(r"[\s:#=$]")
_SHELL_OPS = frozenset({"&&", "||", ";", "|"})
_VERILATOR_SPACE_ONLY_OPTS = frozenset({"--output-split", "-output-split"})
_ATTEMPT_MARKER = "\0"
_VERSION_TOKEN_RE = re.compile(r"""\\.|'[^']*'|"(?:\\.|[^"\\])*"|(?<!\$)\{abs:root\}""")
_ABS_ROOT_RE = re.compile(r"(?<!\$)\{abs:root\}")


class _ShellOperator(str):
    pass


def _normalize_verilator_options(tokens: Sequence[str]) -> list[str]:
    normalized: list[str] = []
    for token in tokens:
        if not isinstance(token, _ShellOperator):
            option, sep, value = token.partition("=")
            if sep and value and option in _VERILATOR_SPACE_ONLY_OPTS:
                normalized.extend((option, value))
                continue
        normalized.append(token)
    return normalized


def _wrap_shell_tokens(
    tokens: list[str],
    *,
    field: str,
    append_args: bool = False,
) -> list[str]:
    if not any(isinstance(tok, _ShellOperator) for tok in tokens):
        return tokens
    shell_parts = [
        tok if isinstance(tok, _ShellOperator) else sh_quote(tok, field=field) for tok in tokens
    ]
    script = " ".join(shell_parts)
    if append_args:
        return ["bash", "-c", f'{script} "$@"', "_"]
    return ["bash", "-c", script]


def _check_target_token(value: str, *, field: str) -> str:
    check_no_newlines(value, field=field)
    if not value or _BAD_TARGET_RE.search(value):
        raise ConfigError(
            f"{field} contains invalid Makefile target characters: {value!r}",
            code="CFG_INVALID",
        )
    return value


def _fmt_seconds(seconds: float) -> str:
    if float(seconds).is_integer():
        return str(int(seconds))
    return f"{seconds:g}"


def expand_template(
    template: str,
    values: dict[str, str],
    *,
    where: str,
    b_root: str | None = None,
    run_dir: str = ".",
) -> str:
    """Expand ``{name}`` placeholders in ``template`` against ``values``."""

    def repl(match: re.Match[str]) -> str:
        name = match.group(1)
        if name.startswith("abs:"):
            return expand_absolute(name, values, b_root=b_root, run_dir=run_dir, where=where)
        if name not in values:
            raise ConfigError(
                f"unknown placeholder '{{{name}}}' in {where}",
                code="CFG_INVALID",
            )
        return values[name]

    return TEMPLATE_PLACEHOLDER_RE.sub(repl, template)


def _expand_tokens(
    template: str,
    values: dict[str, str],
    *,
    where: str,
    b_root: str | None = None,
    run_dir: str = ".",
) -> list[str]:
    expanded = []
    try:
        for token in shlex.split(template):
            if token in _SHELL_OPS:
                expanded.append(_ShellOperator(token))
                continue
            value = expand_template(token, values, where=where, b_root=b_root, run_dir=run_dir)
            if token in {"{ntb_opts}", "{lib_refs}"}:
                expanded.extend(shlex.split(value))
            elif value or not TEMPLATE_PLACEHOLDER_RE.fullmatch(token):
                expanded.append(value)
    except ValueError as exc:
        raise ConfigError(
            f"{where}: invalid command syntax {template!r}: {exc}",
            code="CFG_INVALID",
        ) from None
    return expanded


def has_absolute_template(template: str | None) -> bool:
    return bool(
        template
        and any(name.startswith("abs:") for name in TEMPLATE_PLACEHOLDER_RE.findall(template))
    )


def run_uses_absolute_paths(
    config: Config,
    backend: Backend,
    plan: Plan,
    modes: Iterable[str],
) -> bool:
    for mode in modes:
        build = config.builds[mode]
        if (
            has_absolute_template(backend.build)
            or (build.coverage and has_absolute_template(backend.cov_build))
            or has_absolute_options(build.compile_opts)
        ):
            return True
    for job in plan.jobs:
        build = config.builds[job.build]
        if (
            has_absolute_template(backend.run)
            or ("{seed}" not in backend.run and has_absolute_template(backend.seed))
            or has_absolute_template(backend.wave)
            or (build.coverage and has_absolute_template(backend.cov_run))
            or any(
                has_absolute_options(opts)
                for opts in (
                    config.run.opts,
                    build.run_opts,
                    job.opts,
                )
            )
        ):
            return True
    return False


def generation_absolute_root(
    config: Config,
    backend: Backend,
    plan: Plan,
    modes: Iterable[str],
    provider: Provider,
) -> str | None:
    modes = tuple(modes)
    reuse = any(config.builds[mode].reuse_enabled for mode in modes)
    if (
        reuse
        or has_absolute_template(backend.version)
        or run_uses_absolute_paths(config, backend, plan, modes)
    ):
        return probe_absolute_root(
            config, provider, where="generation", timeout=30 if reuse else None
        )
    return None


def backend_for_version_probe(backend: Backend, b_root: str | None) -> Backend:
    version = backend.version
    if not version or not has_absolute_template(version):
        return backend
    root = require_absolute_root(b_root, where=f"backend {backend.name!r} version")
    check_no_newlines(root, field="B project root")

    def substitute(match: re.Match[str]) -> str:
        token = match[0]
        if token[0] == "'":
            value = root.replace("'", "'\\''")
        elif token[0] == '"':
            value = re.sub(r'([\\$`"])', r"\\\1", root)
        else:
            value = sh_quote(root)
        return _ABS_ROOT_RE.sub(lambda _: value, token)

    return replace(backend, version=_VERSION_TOKEN_RE.sub(substitute, version))


def _is_subslice(needle: list[str], haystack: list[str]) -> bool:
    if not needle or len(needle) > len(haystack):
        return False
    span = len(needle)
    return any(haystack[i : i + span] == needle for i in range(len(haystack) - span + 1))


def _merge_run_opts(
    *,
    build_opts: list[str],
    global_opts: list[str],
    job_opts: list[str],
) -> list[str]:
    """Combine global, build and job run options without duplicating already-merged slices."""
    merged: list[str] = []
    for source in (global_opts, build_opts):
        if source and not _is_subslice(source, job_opts) and not _is_subslice(source, merged):
            merged.extend(source)
    merged.extend(job_opts)
    return merged


def _lsf_quote_cmd(inner: str) -> str:
    """Quote a full ``run_job.sh`` invocation as a single shell word for ``bsub``."""
    return "'" + inner.replace("'", "'\\''") + "'"


def _library_refs(backend: Backend, directories: dict[str, str], cwd: str) -> str:
    return shlex.join(
        [
            token
            for name, directory in directories.items()
            for token in _expand_tokens(
                backend.lib_ref,
                {"lib": name, "lib_dir": relpath(directory, cwd)},
                where=f"backend {backend.name!r} lib_ref",
            )
        ]
    )


def _library_wrapper(
    kind: str,
    backend: Backend,
    b_root: str,
    directory: str,
    *args: str,
    reuse: tuple[str, ...] = (),
    check_build_hook: bool = False,
) -> list[str]:
    values = [
        LIB_JOB,
        kind,
        *reuse,
        b_root,
        str(len(backend.lib_outputs)),
        *backend.lib_outputs,
        directory,
        *args,
    ]
    args = ["bash", *(make_escape(value, field="library build") for value in values)]
    if reuse and (kind in {"library", "main"} or check_build_hook):
        args[3:3] = ["$(REBUILD_REUSE)", "$(REUSE_HOOK)"]
    return args


def _reuse_args(
    plan: Plan,
    mode: str,
    backend: Backend,
    unit: str,
    reasons: list[str],
    *,
    rebuild: bool = False,
    invalidate_dir: str = "",
) -> tuple[str, ...]:
    if mode not in plan.build_reuse:
        return ()
    receipt = f"{reuse_receipt_dir(plan, mode)}/{unit}"
    warning = ""
    if reasons:
        detail = " // ".join(" ".join(reason.splitlines()) for reason in reasons)
        warning = f"build_reused_unverified=true for {mode}/{unit} ({detail})"
    prefix = ("--rebuild",) if rebuild else ()
    if rebuild and invalidate_dir:
        prefix = (*prefix, "--invalidate-build", invalidate_dir)
    if mode in plan.build_contents:
        revision = plan.build_contents[mode][unit]
        prefix = (
            *prefix,
            "--content-key",
            revision,
            "--native-inputs",
            f".solouvm/runs/{plan.run_id}/native-inputs/{mode}/{unit}",
        )
    return (
        *prefix,
        "--reuse",
        *build_output(backend, incremental=mode in plan.build_contents),
        receipt,
        warning,
    )


def _render_library_rules(
    *,
    mode: str,
    plan: Plan,
    config: Config,
    files: PkgFileList,
    backend: Backend,
    b_root: str,
    provider_setup: str,
    lsf_mode: bool,
    variables: dict[str, str],
    unverified: dict[str, list[str]],
    rebuild: bool,
    invalidated_builds: dict[str, str],
) -> list[str]:
    assert files.resolution is not None
    directories = library_dirs(plan, mode)
    graph = files.resolution.library_deps
    build = config.builds[mode]
    contents = plan.build_contents.get(mode, {})
    timeout = parse_duration(build.timeout)
    timeout_s = _fmt_seconds(timeout)
    lines = []
    for name, directory in directories.items():
        unit = files.compile_unit(name)
        work = f"{directory}/.work"
        visible = {dep: directories[dep] for dep in files.resolution.visible_libraries(name)}
        ctx = build_placeholders(
            rel_build_dir=directory, run_dir=work, config=config, backend=backend
        )
        ctx.update(lib=name, lib_dir=".", lib_refs=_library_refs(backend, visible, work))
        command = _expand_tokens(
            backend.lib_build, ctx, where="lib_build", b_root=b_root, run_dir=work
        )
        if contents and backend.family == "vcs":
            command.insert(command.index("--ntb"), "--native-incremental")
        if backend.family == "vcs" and uses_builtin_uvm(backend.ntb_opts):
            for argument in vcs_uvm_args(config, mode):
                command.extend(("--uvm-arg", argument))
        if build.coverage and backend.cov_build:
            command.extend(
                _expand_tokens(
                    backend.cov_build,
                    ctx,
                    where="library coverage",
                    b_root=b_root,
                    run_dir=work,
                )
            )
        options = package_options(
            unit,
            build_dir=config.root / work,
            b_build_dir=posixpath.join(b_root, work),
        )
        compile_options = expand_options(
            build.compile_opts,
            ctx,
            where=f"builds.{mode}.compile_opts",
            b_root=b_root,
            run_dir=work,
        )
        if backend.family == "questa":
            endlib = command.index("-endlib")
            command[endlib:endlib] = options
            makelib = command.index("-makelib")
            command[makelib:makelib] = compile_options
        else:
            options.extend(compile_options)
            command.extend(split_link_options(options)[0] if backend.family == "vcs" else options)
        command = _wrap_shell_tokens(
            command, field=f"library {name} command", append_args=backend.family == "questa"
        )
        if backend.family == "questa":
            command = ["bash", relpath(LIB_JOB, work), "native-tool", "questa", *command]
        args = _library_wrapper(
            "library",
            backend,
            b_root,
            directory,
            str(int(timeout + 1)),
            *library_requirements(visible, contents),
            "--",
            reuse=_reuse_args(
                plan,
                mode,
                backend,
                f"lib-{name}",
                unverified.get(f"lib-{name}", []),
                rebuild=rebuild,
                invalidate_dir=invalidated_builds.get(f"lib-{name}", ""),
            ),
        )
        runner = [
            "$(RUN_JOB)",
            "--kind",
            "build",
            "--lock",
            "--dir",
            directory,
            "--log",
            "build.log",
            "--run-id",
            "$(RUN_ID)",
            "--job-id",
            f"lib__{mode}__{name}__{plan.lib_builds[mode][name]}",
            "--timeout",
            timeout_s,
            "--b-root",
            make_escape(b_root, field="B project root"),
        ]
        if provider_setup:
            setup = (
                f"eval {sh_quote(provider_setup, field='setup')} || "
                "{ echo 'SOLOUVM-LIB-INFRA: setup failed'; false; }"
            )
            runner.extend(["--setup", make_escape(setup, field="provider.setup")])
        for _, path in external_packages(unit):
            runner.extend(["--external-pkg", make_escape(path, field="b_path")])
        worker = [
            "bash",
            make_escape(relpath(LIB_JOB, directory), field="library worker"),
            "work",
            make_escape(b_root, field="B project root"),
            str(len(backend.lib_outputs)),
            *backend.lib_outputs,
            ".",
            *(make_escape(token, field="library command") for token in command),
        ]
        prereqs = [f"$({variables[dep]})/.ok" for dep in graph[name]]
        lines.append(f"$({variables[name]})/.ok: {' '.join([*prereqs, 'force-lib-check'])}")
        recipe = " ".join([*args, *runner, "--", *worker])
        lines.extend([f"\t$(SUBMIT) {_lsf_quote_cmd(recipe) if lsf_mode else recipe}", ""])

    from solouvm.paths import build_path

    marker = f"$(B_{mode})/.libs-ready"
    marker_path = f"{build_path(mode, plan.simulator, plan.builds[mode])}/.libs-ready"
    prereqs = " ".join(f"$({var})/.ok" for var in variables.values())
    marker_args = _library_wrapper(
        "ready-marker",
        backend,
        b_root,
        marker_path,
        *library_requirements(directories, contents),
    )
    lines.extend([f"{marker}: {prereqs} force-lib-check", f"\t{' '.join(marker_args)}", ""])
    return lines


def _job_placeholders(
    *,
    job: Job,
    rel_build_dir: str,
    try_dir: str,
    config: Config,
    backend: Backend,
) -> dict[str, str]:
    values = build_placeholders(
        rel_build_dir=rel_build_dir,
        run_dir=try_dir,
        config=config,
        backend=backend,
    )
    values.update(
        {
            "seed": str(job.seed),
            "job_dir": ".",
            "job_id": job.job_id,
            "case": job.case,
            "uvm_test": job.uvm_test or "",
        }
    )
    return values


def _render_build_recipe(
    *,
    mode: str,
    key: str,
    rel_build_dir: str,
    config: Config,
    backend: Backend,
    provider_setup: str,
    run_id: str,
    lsf_mode: bool = False,
    pkg_options: tuple[str, ...] = (),
    b_root: str | None = None,
    external_paths: tuple[str, ...] = (),
    libraries: dict[str, str] | None = None,
    library_prereqs: tuple[str, ...] = (),
    reuse: tuple[str, ...] = (),
    contents: dict[str, str] | None = None,
) -> list[str]:
    build_cfg = config.builds[mode]
    ctx = build_placeholders(
        rel_build_dir=rel_build_dir,
        run_dir=rel_build_dir,
        config=config,
        backend=backend,
    )
    if libraries:
        ctx["lib_refs"] = _library_refs(backend, libraries, rel_build_dir)
    cmd_tokens = _expand_tokens(
        backend.build_with_libs if libraries else backend.build,
        ctx,
        where=f"backend {backend.name!r} build",
        b_root=b_root,
        run_dir=rel_build_dir,
    )
    options = []
    if libraries and backend.family == "vcs" and uses_builtin_uvm(backend.ntb_opts):
        for argument in vcs_uvm_args(config, mode):
            options.extend(("--uvm-arg", argument))
    if build_cfg.coverage and backend.cov_build:
        options.extend(
            _expand_tokens(
                backend.cov_build,
                ctx,
                where=f"backend {backend.name!r} cov_build",
                b_root=b_root,
                run_dir=rel_build_dir,
            )
        )
    options.extend(pkg_options)
    options.extend(
        expand_options(
            build_cfg.compile_opts,
            ctx,
            where=f"simulator {backend.name!r}.builds.{mode}.compile_opts",
            b_root=b_root,
            run_dir=rel_build_dir,
        )
    )
    if backend.family == "verilator":
        cmd_tokens = _normalize_verilator_options(cmd_tokens)
        options = _normalize_verilator_options(options)
    if contents and backend.family == "verilator":
        if not any(
            token.partition("=")[0] in _VERILATOR_SPACE_ONLY_OPTS
            for token in (*cmd_tokens, *options)
        ):
            options.extend(("--output-split", "20000"))
        options.append("--skip-identical")
        tool = next(
            (
                index
                for index, token in enumerate(cmd_tokens)
                if posixpath.basename(token) == "verilator"
            ),
            len(cmd_tokens),
        )
        end = next(
            (
                index
                for index in range(tool, len(cmd_tokens))
                if isinstance(cmd_tokens[index], _ShellOperator)
            ),
            len(cmd_tokens),
        )
        cmd_tokens[end:end] = options
    else:
        cmd_tokens.extend(options)
    if not cmd_tokens:
        raise ConfigError(f"build command for mode {mode!r} is empty", code="CFG_INVALID")
    cmd_tokens = _wrap_shell_tokens(
        cmd_tokens,
        field=f"build[{mode!r}] cmd",
        append_args=bool(contents or (libraries and backend.family == "questa")),
    )
    if contents or (libraries and backend.family == "questa"):
        if libraries and backend.family == "vcs":
            cmd_tokens.insert(cmd_tokens.index("--ntb"), "--native-incremental")
        else:
            assert b_root is not None
            cmd_tokens = [
                "bash",
                posixpath.join(b_root, LIB_JOB),
                "native-tool",
                backend.family,
                *cmd_tokens,
            ]

    timeout_s = _fmt_seconds(parse_duration(build_cfg.timeout))
    build_job_id = f"build__{mode}__{key}"

    job_args = [
        "$(RUN_JOB)",
        "--kind",
        "build",
        "--dir",
        f"$(B_{mode})",
        "--log",
        "build.log",
        "--lock",
        "--run-id",
        "$(RUN_ID)",
        "--job-id",
        make_escape(build_job_id, field="build job_id"),
        "--timeout",
        timeout_s,
    ]
    if backend.family == "vcs" and not libraries and not contents:
        job_args.append("--vcs-env")
    if provider_setup:
        job_args.extend(["--setup", make_escape(provider_setup, field="provider.setup")])
    target = f"$(B_{mode})/.ok:"
    if b_root is not None:
        job_args.extend(["--b-root", make_escape(b_root, field="B project root")])
        target += f" $(REBUILD_{mode})"
    if libraries:
        assert b_root is not None
        target += f" {' '.join(library_prereqs)} $(B_{mode})/.libs-ready force-lib-check"
    if reuse:
        output_kind, output = build_output(backend, incremental=bool(contents))
        job_args.extend(["--build-output", output_kind, make_escape(output, field="build output")])
        target += " force-build-check"
    if libraries or reuse:
        assert b_root is not None
        job_args = [
            *_library_wrapper(
                "main",
                backend,
                b_root,
                rel_build_dir,
                str(int(parse_duration(build_cfg.timeout) + 1)),
                *library_requirements(libraries or {}, contents or {}),
                "--",
                reuse=reuse,
            ),
            *job_args,
        ]
    for path in external_paths:
        job_args.extend(["--external-pkg", make_escape(path, field="b_path")])
    escaped_cmd = [make_escape(tok, field=f"build[{mode!r}] cmd") for tok in cmd_tokens]
    _ = run_id  # already passed via $(RUN_ID)
    if lsf_mode:
        full_inner = f"{' '.join(job_args)} -- {' '.join(escaped_cmd)}"
        return [
            target,
            f"\t$(SUBMIT) {_lsf_quote_cmd(full_inner)}",
        ]
    runner_args = ["$(SUBMIT)", *job_args]
    return [
        target,
        f"\t{' '.join(runner_args)} \\",
        f"\t    -- {' '.join(escaped_cmd)}",
    ]


def compile_probe_argv(config: Config, backend: Backend, workdir: str) -> list[str]:
    """Expand the backend build command for the isolated doctor inputs."""
    values = build_placeholders(rel_build_dir=".", run_dir=".", config=config, backend=backend)
    values["top"] = "solouvm_probe"
    command = _expand_tokens(
        backend.build,
        values,
        where=f"backend {backend.name!r} probe",
        b_root=workdir,
        run_dir=".",
    )
    if backend.family == "verilator":
        command = _normalize_verilator_options(command)
    if not command:
        raise ConfigError(f"build command for {backend.name!r} is empty")
    return _wrap_shell_tokens(command, field="doctor compile probe")


def _extract_mutually_exclusive_script_flag(
    cmd_tokens: list[str],
    wave_tokens: list[str],
) -> tuple[list[str], list[str]]:
    """Strip ``-do`` or ``-input`` pair from ``cmd_tokens`` when ``wave_tokens`` overrides it."""
    for flag in ("-do", "-input"):
        if flag in wave_tokens and flag in cmd_tokens:
            idx = cmd_tokens.index(flag)
            if idx + 1 < len(cmd_tokens):
                default_pair = cmd_tokens[idx : idx + 2]
                remaining = [*cmd_tokens[:idx], *cmd_tokens[idx + 2 :]]
                return remaining, default_pair
    return cmd_tokens, []


def _last_command_executable(tokens: Sequence[str]) -> str:
    start = 0
    for idx, tok in enumerate(tokens):
        if isinstance(tok, _ShellOperator):
            start = idx + 1
    for tok in tokens[start:]:
        if isinstance(tok, _ShellOperator):
            break
        if "=" in tok and not tok.startswith(("-", "+")) and tok.partition("=")[0].isidentifier():
            continue
        return posixpath.basename(tok)
    return ""


def _has_modelsimini(tokens: Sequence[str]) -> bool:
    return any(
        not isinstance(tok, _ShellOperator)
        and (tok == "-modelsimini" or tok.startswith("-modelsimini="))
        for tok in tokens
    )


def _render_job_recipe(
    *,
    job: Job,
    rel_build_dir: str,
    config: Config,
    backend: Backend,
    provider_setup: str,
    lsf_mode: bool = False,
    b_root: str | None = None,
    libraries: dict[str, str] | None = None,
    reuse: tuple[str, ...] = (),
    contents: dict[str, str] | None = None,
    pkg_options: tuple[str, ...] = (),
    files: FileList | None = None,
    check_build_hook: bool = False,
) -> list[str]:
    build_cfg = config.builds[job.build]
    try_dir = f"{job.dir}/try1"
    absolute_run_dir = f"{job.dir}/try{_ATTEMPT_MARKER}" if b_root is not None else try_dir
    ctx = _job_placeholders(
        job=job,
        rel_build_dir=rel_build_dir,
        try_dir=try_dir,
        config=config,
        backend=backend,
    )

    xezim_cache = bool(contents) and backend.family == "xezim"
    isolated_xezim = xezim_cache and backend.run == XEZIM.run
    cmd_tokens = _expand_tokens(
        "xezim -uvm -s {top} -F {abs:filelist}" if isolated_xezim else backend.run,
        ctx,
        where=f"backend {backend.name!r} run",
        b_root=b_root,
        run_dir=absolute_run_dir,
    )
    isolated_questa = backend.family == "questa" and backend.run == QUESTA.run
    if isolated_questa:
        cmd_tokens[cmd_tokens.index("-outdir") + 1] = "qrun.out"
        if libraries:
            assert b_root is not None
            cmd_tokens.extend(
                ("-modelsimini", posixpath.join(b_root, rel_build_dir, QUESTA_LIBRARY_INI))
            )
    elif backend.family == "questa" and libraries:
        assert b_root is not None
        if not _has_modelsimini(cmd_tokens):
            if _last_command_executable(cmd_tokens) in {"qrun", "vsim"}:
                cmd_tokens.extend(
                    ("-modelsimini", posixpath.join(b_root, rel_build_dir, QUESTA_LIBRARY_INI))
                )
            else:
                raise ConfigError(
                    f"custom Questa overrides.run for backend {backend.name!r} requires "
                    f"-modelsimini when precompiled libraries are enabled",
                    code="CFG_INVALID",
                    hint=(
                        f"invoke qrun/vsim directly in overrides.run or pass -modelsimini "
                        f"pointing to {{build_dir}}/{QUESTA_LIBRARY_INI}"
                    ),
                )
    if xezim_cache:
        option_dir = absolute_run_dir if isolated_xezim else rel_build_dir
        if isolated_xezim:
            assert files is not None and b_root is not None
            pkg_options = tuple(
                package_options(
                    files,
                    build_dir=config.root / option_dir,
                    b_build_dir=posixpath.join(b_root, option_dir),
                )
            )
        cmd_tokens.extend(pkg_options)
        cmd_tokens.extend(
            expand_options(
                build_cfg.compile_opts,
                build_placeholders(
                    rel_build_dir=rel_build_dir, run_dir=option_dir, config=config, backend=backend
                ),
                where=f"builds.{job.build}.compile_opts",
                b_root=b_root,
                run_dir=option_dir,
            )
        )
    if "{seed}" not in backend.run and backend.seed:
        cmd_tokens.extend(
            _expand_tokens(
                backend.seed,
                ctx,
                where=f"backend {backend.name!r} seed",
                b_root=b_root,
                run_dir=absolute_run_dir,
            )
        )
    if job.uvm_test and "{uvm_test}" not in backend.run:
        cmd_tokens.append(f"+UVM_TESTNAME={job.uvm_test}")
    cmd_tokens.append(f"+SOLOUVM_SEED={job.seed}")
    cmd_tokens.append(f"+SOLOUVM_JOB_ID={job.job_id}")

    for param_key, param_val in sorted(job.params.items()):
        if isinstance(param_val, bool):
            if param_val:
                cmd_tokens.append(f"+{param_key}")
            continue
        cmd_tokens.append(f"+{param_key}={param_val}")

    run_opts = _merge_run_opts(
        build_opts=build_cfg.run_opts,
        global_opts=config.run.opts,
        job_opts=job.opts,
    )
    cmd_tokens.extend(
        expand_options(
            run_opts,
            ctx,
            where=f"job {job.job_id!r}.opts (case {job.case!r})",
            b_root=b_root,
            run_dir=absolute_run_dir,
        )
    )
    if build_cfg.coverage and backend.cov_run:
        cmd_tokens.extend(
            _expand_tokens(
                backend.cov_run,
                ctx,
                where=f"backend {backend.name!r} cov_run",
                b_root=b_root,
                run_dir=absolute_run_dir,
            )
        )

    wave_tokens = (
        _expand_tokens(
            backend.wave,
            ctx,
            where=f"backend {backend.name!r} wave",
            b_root=b_root,
            run_dir=absolute_run_dir,
        )
        if backend.wave
        else []
    )
    default_script_tokens: list[str] = []
    if (
        backend.family == "xezim"
        and backend.run == XEZIM.run
        and not isolated_xezim
        and backend.wave == XEZIM.wave
    ):
        wave_tokens[-1] = posixpath.relpath(
            f"{job.dir}/try{_ATTEMPT_MARKER}/wave.fst", rel_build_dir
        )
    if wave_tokens:
        cmd_tokens, default_script_tokens = _extract_mutually_exclusive_script_flag(
            cmd_tokens, wave_tokens
        )
    cmd_tokens = _wrap_shell_tokens(
        cmd_tokens,
        field=f"job {job.job_id!r} cmd",
        append_args=bool(wave_tokens or default_script_tokens or xezim_cache),
    )

    def escape_attempt_token(token: str, *, field: str) -> str:
        return make_escape(token, field=field).replace(_ATTEMPT_MARKER, "$(TRY)")

    escaped_cmd = [escape_attempt_token(tok, field=f"job {job.job_id!r} cmd") for tok in cmd_tokens]
    if wave_tokens:
        escaped_wave = " ".join(
            escape_attempt_token(tok, field=f"backend {backend.name!r} wave") for tok in wave_tokens
        ).replace(",", "$(COMMA)")
        escaped_default = " ".join(
            escape_attempt_token(tok, field=f"backend {backend.name!r} run")
            for tok in default_script_tokens
        ).replace(",", "$(COMMA)")
        escaped_cmd.append(f"$(if $(filter 1,$(WAVE)),{escaped_wave},{escaped_default})")

    dir_arg = f"{make_escape(job.dir, field=f'job {job.job_id!r} dir')}/try$(TRY)"
    job_args = [
        "$(RUN_JOB)",
        "--kind",
        "job",
        "--dir",
        dir_arg,
        "--log",
        "sim.log",
        "--run-id",
        "$(RUN_ID)",
        "--job-id",
        make_escape(job.job_id, field="job_id"),
        "--try",
        "$(TRY)",
        "--timeout",
        _fmt_seconds(job.timeout_s),
    ]
    if job.hang_s is not None:
        job_args.extend(["--hang", _fmt_seconds(job.hang_s)])
    if isolated_questa:
        job_args.extend(
            ["--questa-session", make_escape(f"{rel_build_dir}/qrun.out", field="Questa session")]
        )
    if xezim_cache:
        job_args.extend(
            ["--xezim-cache", make_escape(f"{rel_build_dir}/xezim.cache", field="xezim cache")]
        )
    if provider_setup:
        job_args.extend(["--setup", make_escape(provider_setup, field="provider.setup")])
    if config.job.pre:
        job_args.extend(["--pre", make_escape(config.job.pre, field="job.pre")])
    if config.job.post:
        job_args.extend(["--post", make_escape(config.job.post, field="job.post")])
    if config.run.mem_limit:
        job_args.extend(["--mem-limit", make_escape(config.run.mem_limit, field="run.mem_limit")])

    merged_env = {**config.run.env, **job.env}
    if backend.family == "xezim" and build_cfg.coverage and backend.cov_run == XEZIM.cov_run:
        merged_env.setdefault("XEZIM_COV_DB", "$SOLOUVM_OUTDIR/xezim_cov.json")
    for env_key, env_val in sorted(merged_env.items()):
        check_no_newlines(env_key, field=f"env key {env_key!r}")
        if not env_key or "=" in env_key:
            raise ConfigError(f"invalid env key {env_key!r}", code="CFG_INVALID")
        job_args.extend(
            [
                "--env",
                make_escape(f"{env_key}={env_val}", field=f"env[{env_key!r}]"),
            ]
        )

    if libraries or reuse:
        assert b_root is not None
        job_args = [
            *_library_wrapper(
                "consume",
                backend,
                b_root,
                rel_build_dir,
                str(int(job.timeout_s + 1)),
                *library_requirements(libraries or {}, contents or {}),
                "--",
                reuse=reuse,
                check_build_hook=check_build_hook,
            ),
            *job_args,
        ]

    if lsf_mode:
        full_inner = f"{' '.join(job_args)} -- {' '.join(escaped_cmd)}"
        return [
            f"run/{job.job_id}: $(B_{job.build})/.ok",
            f"\t$(SUBMIT) {_lsf_quote_cmd(full_inner)}",
        ]
    runner_args = ["$(SUBMIT)", *job_args]
    return [
        f"run/{job.job_id}: $(B_{job.build})/.ok",
        f"\t{' '.join(runner_args)} \\",
        f"\t    -- {' '.join(escaped_cmd)}",
    ]


def render_entry_makefile(version: str = __version__) -> str:
    """Render ``.solouvm/Makefile`` pointing to the latest run's ``run.mk``."""
    check_no_newlines(version, field="version")
    return (
        f"# generated by solouvm {version} -- do not edit\n-include .solouvm/runs/latest/run.mk\n"
    )


def render_root_makefile(version: str = __version__) -> str:
    """Render the project-root ``Makefile`` created only when absent."""
    check_no_newlines(version, field="version")
    return f"# generated by solouvm {version} -- do not edit\ninclude .solouvm/Makefile\n"


def render_run_mk(
    *,
    plan: Plan,
    config: Config,
    files: FileList,
    build_keys: dict[str, str],
    backend: Backend,
    version: str = __version__,
    provider_setup: str | None = None,
    b_root: str | None = None,
    unverified: dict[str, dict[str, list[str]]] | None = None,
    rebuild: bool = False,
    invalidated_builds: dict[str, dict[str, str]] | None = None,
) -> str:
    """Render the self-contained per-run ``run.mk`` deterministically (N-11)."""
    files = package_files(config, files)
    external_paths = tuple(path for _, path in external_packages(files))
    check_no_newlines(version, field="version")
    check_no_newlines(plan.run_id, field="plan.run_id")
    check_no_newlines(config.top, field="top")

    modes = sorted(build_keys)
    for mode in modes:
        _check_target_token(mode, field="build mode")
        _check_target_token(build_keys[mode], field=f"build key for {mode!r}")
        if mode not in config.builds:
            raise ConfigError(f"unknown build mode {mode!r}", code="CFG_INVALID")

    for job in plan.jobs:
        _check_target_token(job.job_id, field="job_id")
        if job.build not in build_keys:
            raise ConfigError(
                f"job {job.job_id!r} uses build mode {job.build!r} missing from build_keys",
                code="CFG_INVALID",
            )

    plan_provider_cfg = config.providers.get(plan.provider)
    provider_cfg = plan_provider_cfg or config.providers.get(config.effective_provider)
    if b_root is None and (
        plan.build_reuse or run_uses_absolute_paths(config, backend, plan, modes)
    ):
        if (plan_provider_cfg and plan_provider_cfg.transport.kind == "local") or (
            plan_provider_cfg is None and plan.provider == "local"
        ):
            b_root = str(config.root.resolve())
        else:
            b_root = require_absolute_root(b_root, where="run.mk")
    if config.pkgs is not None and b_root is None:
        raise ConfigError("unified package generation requires the canonical B project root")
    from solouvm.backends import combine_setup
    from solouvm.paths import build_path

    if provider_setup is None:
        provider_setup = provider_cfg.setup if provider_cfg is not None else ""
    provider_setup = combine_setup(provider_setup, backend.setup)
    lsf_mode = provider_cfg is not None and provider_cfg.launcher.kind == "lsf"

    run_id_make = plan.run_id.replace("$", "$$")
    lines: list[str] = [
        f"# generated by solouvm {version} -- do not edit",
        f"RUN_ID  := {run_id_make}",
        "RUN_JOB := bash .solouvm/gen/bin/run_job.sh",
        "SUBMIT  ?=",
        "TRY     ?= 1",
        "WAVE    ?= 0",
        "COMMA   := ,",
        "",
    ]
    if plan.lib_builds and backend.lib_unverified:
        lines.insert(1, f"# {backend.family} library templates — 待实机验证")
    check_build_hook = (
        bool(plan.build_reuse)
        and hooks.is_enabled()
        and hooks.find_hook(config.root, "pre", "build") is not None
    )
    if check_build_hook:
        lines.extend(
            ["REUSE_HOOK =", "REBUILD_REUSE = $(if $(strip $(REUSE_HOOK)),,--rebuild-now)", ""]
        )

    build_dirs: dict[str, str] = {}
    for mode in modes:
        rel_dir = build_path(mode, plan.simulator or backend.name, build_keys[mode])
        build_dirs[mode] = rel_dir
        lines.append(f"B_{mode} := {rel_dir}")
    if modes:
        lines.append("")

    phony_targets = ["build", *(f"build/{m}" for m in modes), "regress", "clean"]
    if plan.build_reuse:
        phony_targets.append("force-build-check")
    mode_reasons = unverified or {}
    invalidated_builds = invalidated_builds or {}
    library_vars: dict[str, dict[str, str]] = {}
    if plan.lib_builds:
        phony_targets.append("force-lib-check")
        assigned = set()
        for mode in modes:
            library_vars[mode] = {}
            for name, directory in library_dirs(plan, mode).items():
                for value in (name, plan.lib_builds[mode][name]):
                    _check_target_token(value, field="library")
                variable = f"L_{mode}_{name}"
                while variable in assigned:
                    variable += "_"
                assigned.add(variable)
                library_vars[mode][name] = variable
                lines.append(f"{variable} := {directory}")
    if b_root is not None:
        lines.extend(["define B_ROOT_ARG", make_escape(b_root, field="B project root"), "endef"])
        for mode in modes:
            force = f"verify-b-root/{mode}"
            phony_targets.append(force)
            directory = f"$(B_{mode})"
            lines.append(
                f"REBUILD_{mode} := $(shell "
                f'if test -f "{directory}/.ok" && test -r "{directory}/.b-root" '
                f'&& test "$$(pwd -P)" = $(B_ROOT_ARG) '
                f'&& test "$$(cat "{directory}/.b-root")" = $(B_ROOT_ARG); '
                f"then :; else printf '%s' {force}; fi)"
            )
    phony_targets.extend(f"run/{job.job_id}" for job in plan.jobs)
    lines.append(f".PHONY: {' '.join(phony_targets)}")
    lines.append("")

    build_prereqs = " ".join(f"$(B_{m})/.ok" for m in modes)
    lines.append(f"build: {build_prereqs}" if build_prereqs else "build:")
    lines.append("")

    project_root = config.root.resolve()
    main_files = files
    if plan.lib_builds:
        assert isinstance(files, PkgFileList) and b_root is not None
        main_files = files.compile_unit(None)
        for mode in modes:
            lines.extend(
                _render_library_rules(
                    mode=mode,
                    plan=plan,
                    config=config,
                    files=files,
                    backend=backend,
                    b_root=b_root,
                    provider_setup=provider_setup,
                    lsf_mode=lsf_mode,
                    variables=library_vars[mode],
                    unverified=mode_reasons.get(mode, {}),
                    rebuild=rebuild,
                    invalidated_builds=invalidated_builds.get(mode, {}),
                )
            )
    mode_pkg_options = {}
    for mode in modes:
        lines.append(f"build/{mode}: $(B_{mode})/.ok")
        lines.append("")
        rel_build_dir = build_dirs[mode]
        pkg_options = package_options(
            main_files,
            build_dir=project_root / rel_build_dir,
            b_build_dir=posixpath.join(b_root, rel_build_dir) if b_root is not None else None,
        )
        if plan.lib_builds and backend.family == "vcs":
            assert isinstance(files, PkgFileList) and b_root is not None
            for name in library_vars[mode]:
                options = package_options(
                    files.compile_unit(name),
                    build_dir=project_root / rel_build_dir,
                    b_build_dir=posixpath.join(b_root, rel_build_dir),
                )
                pkg_options.extend(split_link_options(options)[1])
        mode_pkg_options[mode] = tuple(pkg_options)
        lines.extend(
            _render_build_recipe(
                mode=mode,
                key=build_keys[mode],
                rel_build_dir=rel_build_dir,
                config=config,
                backend=backend,
                provider_setup=provider_setup,
                run_id=plan.run_id,
                lsf_mode=lsf_mode,
                pkg_options=tuple(pkg_options),
                b_root=b_root,
                external_paths=external_paths,
                libraries=library_dirs(plan, mode) if plan.lib_builds else None,
                library_prereqs=tuple(
                    f"$({var})/.ok" for var in library_vars.get(mode, {}).values()
                ),
                reuse=_reuse_args(
                    plan,
                    mode,
                    backend,
                    "main",
                    mode_reasons.get(mode, {}).get("main", []),
                    rebuild=rebuild,
                    invalidate_dir=invalidated_builds.get(mode, {}).get("main", ""),
                ),
                contents=plan.build_contents.get(mode),
            )
        )
        lines.append("")

    regress_prereqs = " ".join(f"run/{job.job_id}" for job in plan.jobs)
    lines.append(f"regress: {regress_prereqs}" if regress_prereqs else "regress:")
    lines.append("")

    for job in plan.jobs:
        lines.extend(
            _render_job_recipe(
                job=job,
                rel_build_dir=build_dirs[job.build],
                config=config,
                backend=backend,
                provider_setup=provider_setup,
                lsf_mode=lsf_mode,
                b_root=b_root,
                libraries=library_dirs(plan, job.build) if plan.lib_builds else None,
                reuse=_reuse_args(plan, job.build, backend, "main", []),
                contents=plan.build_contents.get(job.build),
                pkg_options=mode_pkg_options[job.build],
                files=main_files,
                check_build_hook=check_build_hook,
            )
        )
        lines.append("")

    if modes:
        clean_targets = " ".join(
            f"$(B_{m}) $(B_{m}).lock" for m in modes if m not in plan.build_reuse
        )
        lines.append("clean:")
        if clean_targets:
            lines.append(f"\trm -rf {clean_targets}")
        for mode in plan.build_reuse:
            assert b_root is not None
            directory = build_dirs[mode]
            args = _library_wrapper("clean", backend, b_root, directory, "1", "--")
            lines.append(f"\t{' '.join(args)}")
    else:
        lines.append("clean:")
    lines.append("")

    return "\n".join(lines)
