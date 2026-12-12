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
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

from solouvm import output, ui
from solouvm.errors import ConfigError, SolouvmError

if TYPE_CHECKING:
    from solouvm.config.schema import Config

if sys.version_info >= (3, 11):
    import tomllib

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


class ToolMissingError(SolouvmError):
    code = "TOOL_MISSING"

    @property
    def exit_code(self) -> int:
        return 2


def _tool(root: Path, name: str, command: str | None) -> str:
    if command is not None:
        path = root / os.path.expanduser(command)
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
        raise ToolMissingError(
            f"{name} executable not found or not executable: {path}",
            hint=f"set fmt.{name}.command to an executable path or None for automatic lookup",
        )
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


def _matches_glob(parts: tuple[str, ...], pattern: tuple[str, ...]) -> bool:
    """Match the full path, with ** consuming zero or more path components."""
    offsets = {0}
    for segment in pattern:
        if segment == "**":
            offsets = set(range(min(offsets), len(parts) + 1))
        else:
            offsets = {
                offset + 1
                for offset in offsets
                if offset < len(parts) and fnmatchcase(parts[offset], segment)
            }
        if not offsets:
            return False
    return len(parts) in offsets


def _walk_files(
    root: Path, directories: list[Path], excluded_subtrees: list[tuple[str, ...]]
) -> set[Path]:
    files: set[Path] = set()
    for directory in directories:
        for parent, dirs, names in os.walk(root / directory, onerror=_walk_error):
            relative = Path(parent).relative_to(root)
            dirs[:] = [
                name
                for name in dirs
                if name not in _EXCLUDED
                and not any(
                    _matches_glob((*relative.parts, name), pattern) for pattern in excluded_subtrees
                )
            ]
            files.update(relative / name for name in names)
    return files


def _files(root: Path, paths: list[str], exclude: list[str]) -> tuple[list[Path], list[Path]]:
    """Collect the files to format and the requested paths excluded by config."""
    patterns = [parts for glob in exclude if (parts := PurePosixPath(glob).parts)]
    excluded_subtrees = [pattern for pattern in patterns if pattern[-1] == "**"]
    explicit: set[Path] = set()
    directories: list[Path] = []
    skipped: set[Path] = set()
    for value in paths or ["."]:
        path = root / value
        resolved = path.resolve()
        if not resolved.is_relative_to(root):
            raise ConfigError("format path must be inside the project root", file=path)
        relative = resolved.relative_to(root)
        requested = Path(os.path.relpath(path, root))
        if _EXCLUDED.intersection(relative.parts) or _EXCLUDED.intersection(requested.parts):
            continue
        is_dir = resolved.is_dir()
        if not is_dir and not resolved.is_file():
            raise ConfigError("format path does not exist or is not a regular file", file=path)
        if any(
            _matches_glob(relative.parts, pattern) or _matches_glob(requested.parts, pattern)
            for pattern in (excluded_subtrees if is_dir else patterns)
        ):
            if paths:
                skipped.add(requested)
        elif is_dir:
            directories.append(relative)
        else:
            explicit.add(relative)

    if directories:
        tracked = _tracked_files(root)
        if tracked is None:
            explicit.update(_walk_files(root, directories, excluded_subtrees))
        else:
            explicit.update(
                path
                for path in tracked
                if any(path.is_relative_to(folder) for folder in directories)
            )
    files = sorted(
        path
        for path in explicit
        if path.suffix in _TOOLS
        and not _EXCLUDED.intersection(path.parts)
        and not any(_matches_glob(path.parts, pattern) for pattern in patterns)
        and (root / path).resolve() == root / path
        and (root / path).is_file()
    )
    return files, sorted(skipped)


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


def _ruff_command(executable: str, file: Path, has_config: bool, args: list[str]) -> list[str]:
    has_width = any(arg == "--line-length" or arg.startswith("--line-length=") for arg in args)
    width_args = [] if has_config or has_width else ["--line-length", "100"]
    return [
        executable,
        "format",
        "--force-exclude",
        "--no-cache",
        *width_args,
        "--stdin-filename",
        file.as_posix(),
        *args,
        "-",
    ]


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
        files, skipped = _files(root, paths, config.fmt.exclude)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ConfigError(f"cannot enumerate format files: {exc}") from exc

    formatters = {"ruff": config.fmt.ruff, "svfmt": config.fmt.svfmt}
    tools = {
        name: _tool(root, name, formatters[name].command)
        for name in sorted({_TOOLS[file.suffix] for file in files})
    }
    sv_extra_args = _sv_extra_args() if "svfmt" in tools else []
    has_ruff_config = lru_cache(maxsize=None)(_has_ruff_config)
    preview = check or show_diff
    changed = 0
    would_change = 0
    diffs: list[str] = []
    failed: list[dict[str, str]] = []
    for file in files:
        path = root / file
        name = _TOOLS[file.suffix]
        try:
            original = path.read_bytes()
            if name == "ruff":
                configured = any(has_ruff_config(root / parent) for parent in file.parents)
                command = _ruff_command(tools[name], file, configured, config.fmt.ruff.args)
            else:
                command = [
                    tools[name],
                    *config.fmt.svfmt.args,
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
    if skipped:
        data["skipped"] = [path.as_posix() for path in skipped]
    if failed:
        data["failed"] = failed
    if show_diff:
        data["diff"] = "".join(diffs)
    if ui.is_json_mode():
        output.emit_json("fmt", data)
    else:
        for failure in failed:
            ui.error(f"{failure['file']}: {failure['stderr']}")
        for path in skipped:
            ui.warning(f"skipping {path.as_posix()} (fmt.exclude)")
        if show_diff:
            print("".join(diffs), end="", flush=True)
        elif preview:
            ui.summary(f"{would_change} file(s) would be formatted")
        else:
            ui.summary(f"{changed} file(s) formatted")
    if failed:
        return 2
    return int(would_change > 0)
