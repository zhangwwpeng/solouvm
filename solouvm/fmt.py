"""Format project sources through the Ruff and svfmt stdin interfaces."""

from __future__ import annotations

import difflib
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING

from solouvm import output, ui
from solouvm.buildkey import strip_sv_comments
from solouvm.collect.files import GROUPS
from solouvm.config.load import expand_env
from solouvm.errors import ConfigError, SolouvmError
from solouvm.gen.pkg import package_files
from solouvm.packages import collect_project_files

if TYPE_CHECKING:
    from collections.abc import Iterator

    from solouvm.config.schema import Config

if sys.version_info >= (3, 11):
    import tomllib

SVFMT_ARGS = (
    "--failsafe_success=false",
    "--verify_convergence=false",
    "--column_limit",
    "120",
    "-indentation_spaces",
    "4",
    "--alignment_group_boundary",
    "blank-lines-and-separator-comments",
    "--assignment_statement_alignment=align",
    "--case_items_alignment=align",
    "--class_member_variable_alignment=align",
    "--distribution_items_alignment=align",
    "--enum_assignment_statement_alignment=align",
    "--formal_parameters_alignment=align",
    "--module_parameter_align_commas",
    "--module_net_variable_alignment=align",
    "--named_parameter_alignment=align",
    "--named_parameter_align_closing_parentheses",
    "--named_port_alignment=align",
    "--named_port_align_closing_parentheses",
    "--named_connection_min_spacing=4",
    "--port_declarations_alignment=align",
    "--module_port_align_commas",
    "--struct_union_members_alignment=align",
    "--formal_parameters_indentation=indent",
    "--named_parameter_indentation=indent",
    "--named_port_indentation=indent",
    "--port_declarations_indentation=indent",
    "--port_declarations_right_align_packed_dimensions=true",
    "--max_dimension_padding=3",
    "--port_declarations_right_align_unpacked_dimensions=true",
)
_TOOLS = {".py": "ruff", **dict.fromkeys((".sv", ".svh", ".v", ".vh"), "svfmt")}
_EXCLUDED = {
    ".git",
    ".venv",
    "venv",
    "env",
    "__pycache__",
    ".solouvm",
    "build",
    "dist",
    "node_modules",
}
_RUFF_TABLE = re.compile(r"""(?m)^[ \t]*\[\[?[ \t]*['"]?tool['"]?\s*\.\s*['"]?ruff['"]?\s*[.\]]""")
_SV_DIRECTIVE = re.compile(
    r'^[ \t]*`[ \t]*(?:include[ \t]+"([^"]+)"|define[ \t]+([A-Za-z_][A-Za-z0-9_$]*)(.*))'
)
_SV_INCLUDE_SUFFIXES = {".sv", ".svh"}
_SV_INCLUDE_DEPTH = 3


class ToolMissingError(SolouvmError):
    code = "TOOL_MISSING"

    @property
    def exit_code(self) -> int:
        return 2


def _tool(root: Path, name: str) -> str:
    env_var = f"SOLOUVM_{name.upper()}"
    candidates = [os.environ.get(env_var)]
    if name == "ruff":
        candidates.append(str(root / ".venv" / "bin" / "ruff"))
    for candidate in (*candidates, name):
        if candidate and (executable := shutil.which(os.path.expanduser(candidate))):
            return os.path.abspath(executable)
    hint = "run 'pip install ruff' or set SOLOUVM_RUFF"
    if name == "svfmt":
        hint = "use the team formatter from ~/workspace/svfmt or set SOLOUVM_SVFMT"
    raise ToolMissingError(f"{name} executable not found", hint=hint)


def _tracked_files(root: Path) -> list[Path] | None:
    if shutil.which("git") is None:
        return None
    probe = subprocess.run(
        ["git", "rev-parse", "--is-inside-work-tree"], cwd=root, capture_output=True, check=False
    )
    if probe.stdout.strip() != b"true":
        return None
    result = subprocess.run(
        ["git", "ls-files", "-z", "--", *(f"*{suffix}" for suffix in _TOOLS)],
        cwd=root,
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ConfigError(f"git ls-files failed: {result.stderr.decode(errors='replace').strip()}")
    return [Path(os.fsdecode(name)) for name in result.stdout.split(b"\0") if name]


def _walk_error(exc: OSError) -> None:
    raise exc


def _walk_files(root: Path, directories: list[Path]) -> set[Path]:
    files: set[Path] = set()
    for directory in directories:
        for parent, dirs, names in os.walk(root / directory, onerror=_walk_error):
            dirs[:] = [name for name in dirs if name not in _EXCLUDED]
            files.update((Path(parent) / name).relative_to(root) for name in names)
    return files


def _files(root: Path, paths: list[str]) -> list[Path]:
    explicit: set[Path] = set()
    directories: list[Path] = []
    for value in paths or ["."]:
        path = root / value
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            raise ConfigError("format path must be inside the project root", file=path)
        relative = resolved.relative_to(root)
        if _EXCLUDED.intersection(relative.parts) or _EXCLUDED.intersection(
            os.path.relpath(path, root).split(os.sep)
        ):
            continue
        if resolved.is_dir():
            directories.append(relative)
        elif resolved.is_file():
            explicit.add(relative)
        else:
            raise ConfigError("format path does not exist or is not a regular file", file=path)

    if directories:
        tracked = _tracked_files(root)
        if tracked is None:
            explicit.update(_walk_files(root, directories))
        else:
            explicit.update(
                path
                for path in tracked
                if any(path.is_relative_to(folder) for folder in directories)
            )
    return sorted(
        path
        for path in explicit
        if path.suffix in _TOOLS
        and not _EXCLUDED.intersection(path.parts)
        and (root / path).resolve() == root / path
        and (root / path).is_file()
    )


def _has_ruff_config(directory: Path) -> bool:
    if any((directory / name).is_file() for name in ("ruff.toml", ".ruff.toml")):
        return True
    project_file = directory / "pyproject.toml"
    if not project_file.is_file():
        return False
    text = project_file.read_text(encoding="utf-8")
    if sys.version_info >= (3, 11):
        try:
            tools = tomllib.loads(text).get("tool", {})
            return not isinstance(tools, dict) or "ruff" in tools
        except tomllib.TOMLDecodeError:
            return True
    return bool(_RUFF_TABLE.search(text))


def _ruff_command(executable: str, file: Path, has_config: bool) -> list[str]:
    width_args = [] if has_config else ["--line-length", "100"]
    return [
        executable,
        "format",
        "--force-exclude",
        "--no-cache",
        *width_args,
        "--stdin-filename",
        file.as_posix(),
        "-",
    ]


def _sv_project_inputs(config: Config) -> tuple[list[Path], list[str]]:
    incdirs = []
    defines = list(config.defines)
    if not config.implicit_project or (config.root / "filelist.py").is_file():
        files = package_files(config, collect_project_files(config, auto_fetch=False), local=True)
        for group in GROUPS:
            incdirs.extend(files.incdirs.get(group, ()))
            defines.extend(files.defines.get(group, ()))
    incdirs.extend(config.incdirs)
    return [
        config.root / Path(os.path.expanduser(expand_env(path))) for path in dict.fromkeys(incdirs)
    ], defines


def _sv_directives(source: bytes) -> Iterator[tuple[str | None, str | None, str, bool]]:
    continued = False
    for line in strip_sv_comments(source.decode(errors="replace")).splitlines():
        extends = line.rstrip().endswith("\\")
        if continued:
            continued = extends
            continue
        match = _SV_DIRECTIVE.match(line)
        if match is not None:
            include, name, body = match.groups()
            continued = name is not None and extends
            yield include, name, body or "", continued


def _sv_include(parent: Path, include: str, incdirs: list[Path]) -> Path | None:
    if Path(include).suffix.lower() not in _SV_INCLUDE_SUFFIXES:
        return None
    for directory in (parent, *incdirs):
        candidate = directory / include
        if candidate.is_file():
            return candidate.resolve()
    return None


def _sv_macros(
    path: Path, source: bytes, incdirs: list[Path], defines: list[str]
) -> tuple[list[str], int]:
    macros: dict[str, str] = {}
    for define in defines:
        macros.setdefault(define.partition("=")[0], define)

    seen_depths: dict[Path, int] = {}
    skipped_functions = 0

    def scan(current: Path, content: bytes, depth: int) -> None:
        nonlocal skipped_functions
        first_visit = current not in seen_depths
        seen_depths[current] = depth
        for include, name, body, continued in _sv_directives(content):
            if include is not None and depth < _SV_INCLUDE_DEPTH:
                child = _sv_include(current.parent, include, incdirs)
                if child is not None and seen_depths.get(child, _SV_INCLUDE_DEPTH + 1) > depth + 1:
                    scan(child, child.read_bytes(), depth + 1)
            elif name is not None and depth and first_visit:
                if body.startswith("("):
                    skipped_functions += 1
                elif not continued:
                    value = body.strip()
                    macros.setdefault(name, f"{name}={value}" if value else name)

    scan(path, source, 0)
    return list(macros.values()), skipped_functions


def _sv_extra_args() -> list[str]:
    try:
        args = shlex.split(os.environ.get("SOLOUVM_SVFMT_ARGS", ""))
    except ValueError as exc:
        raise ConfigError(f"invalid SOLOUVM_SVFMT_ARGS: {exc}") from exc
    if "--" in args:
        raise ConfigError("SOLOUVM_SVFMT_ARGS must contain options without the -- separator")
    return args


def _write(path: Path, original: bytes, formatted: bytes) -> None:
    if path.resolve() != path or path.read_bytes() != original:
        raise OSError("file changed while formatting")
    mode = stat.S_IMODE(path.stat().st_mode)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        temp = Path(handle.name)
        try:
            handle.write(formatted)
            handle.close()
            temp.chmod(mode)
            temp.replace(path)
        finally:
            temp.unlink(missing_ok=True)


def _diff(file: Path, original: bytes, formatted: bytes) -> str:
    lines = difflib.unified_diff(
        original.decode(errors="replace").splitlines(keepends=True),
        formatted.decode(errors="replace").splitlines(keepends=True),
        fromfile=f"a/{file.as_posix()}",
        tofile=f"b/{file.as_posix()}",
    )
    return "".join(
        line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n" for line in lines
    )


def format_project(config: Config, paths: list[str], *, check: bool, show_diff: bool) -> int:
    try:
        root = config.root.resolve()
        files = _files(root, paths)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"cannot enumerate format files: {exc}") from exc

    tools = {name: _tool(root, name) for name in sorted({_TOOLS[file.suffix] for file in files})}
    incdirs, defines = _sv_project_inputs(config) if "svfmt" in tools else ([], [])
    sv_extra_args = _sv_extra_args() if "svfmt" in tools else []
    has_ruff_config = lru_cache(maxsize=None)(_has_ruff_config)
    preview = check or show_diff
    changed = 0
    would_change = 0
    skipped_functions = 0
    skipped_commas = 0
    diffs: list[str] = []
    failed: list[dict[str, str]] = []
    for file in files:
        path = root / file
        name = _TOOLS[file.suffix]
        try:
            original = path.read_bytes()
            if name == "ruff":
                configured = any(has_ruff_config(root / parent) for parent in file.parents)
                command = _ruff_command(tools[name], file, configured)
            else:
                macros, skipped = _sv_macros(path, original, incdirs, defines)
                skipped_functions += skipped
                values = [macro for macro in macros if "," not in macro]
                skipped_commas += len(macros) - len(values)
                define_args = ["--define", ",".join(values)] if values else []
                command = [
                    tools[name],
                    *SVFMT_ARGS,
                    *define_args,
                    *sv_extra_args,
                    "--inplace=false",
                    "--stdin_name",
                    file.as_posix(),
                    "-",
                ]
            result = subprocess.run(
                command, cwd=root, input=original, capture_output=True, check=False
            )
            if result.returncode:
                stderr = result.stderr.decode(errors="replace").strip()
                failed.append(
                    {
                        "file": file.as_posix(),
                        "stderr": stderr or f"{name} exited with code {result.returncode}",
                    }
                )
                continue
            if result.stdout == original:
                continue
            if preview:
                would_change += 1
                if show_diff:
                    diffs.append(_diff(file, original, result.stdout))
            else:
                _write(path, original, result.stdout)
                changed += 1
        except (OSError, UnicodeError, ValueError) as exc:
            failed.append({"file": file.as_posix(), "stderr": str(exc)})

    data: dict[str, object] = {
        "files": [file.as_posix() for file in files],
        "changed": changed,
        "would_change": would_change,
    }
    if failed:
        data["failed"] = failed
    if skipped_functions:
        data["skipped_function_macros"] = skipped_functions
    if skipped_commas:
        data["skipped_comma_macros"] = skipped_commas
    if show_diff:
        data["diff"] = "".join(diffs)
    if ui.is_json_mode():
        output.emit_json("fmt", data)
    else:
        for failure in failed:
            ui.error(f"{failure['file']}: {failure['stderr']}")
        if skipped_functions:
            ui.info(f"skipped {skipped_functions} function-like macro definition(s)", stderr=True)
        if skipped_commas:
            ui.info(f"skipped {skipped_commas} macro definition(s) with commas", stderr=True)
        if show_diff:
            print("".join(diffs), end="", flush=True)
        elif preview:
            ui.summary(f"{would_change} file(s) would be formatted")
        else:
            ui.summary(f"{changed} file(s) formatted")
    if failed:
        return 2
    return int(would_change > 0)
