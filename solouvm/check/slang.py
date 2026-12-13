"""Slang lint check and diagnostic formatting (E-01..E-03, E-09)."""

from __future__ import annotations

import json
import os
import posixpath
import re
import shlex
import shutil
import subprocess
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from fnmatch import fnmatch
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import uuid4

from solouvm import ui
from solouvm.collect.files import GROUPS
from solouvm.config.load import expand_env
from solouvm.errors import ConfigError, InfraError
from solouvm.gen.filelist import _build_lines
from solouvm.gen.pkg import (
    PkgFileList,
    check_external_packages,
    input_path,
    package_files,
)
from solouvm.gen.shell import check_no_newlines, relpath, sh_quote
from solouvm.packages import package_sync_files
from solouvm.paths import check_path
from solouvm.providers.base import log_command
from solouvm.providers.transport_local import LocalTransport

if TYPE_CHECKING:
    from solouvm.check.linters import LinterResult
    from solouvm.collect.files import FileEntry, FileList
    from solouvm.config.schema import Config
    from solouvm.providers.base import Provider, Transport

__all__ = [
    "CHECK_REL_DIR",
    "VALID_FORMATS",
    "VALID_WHERE",
    "CheckDiagnostic",
    "CheckResult",
    "collect_slang_lines",
    "format_check_path",
    "format_check_result",
    "generate_check_dotf",
    "is_missing_binary_output",
    "is_remote_provider",
    "normalize_diag_path",
    "parse_slang_diagnostics",
    "parse_text_diagnostics",
    "resolve_check_where",
    "resolve_in_root",
    "run_slang",
]

CHECK_REL_DIR = ".solouvm/check"
VALID_WHERE = frozenset({"local", "remote", "auto"})
VALID_FORMATS = frozenset({"text", "gcc", "json"})
REMOTE_FALLBACK_WARNING = "slang not found locally; falling back to remote host B"

_TEXT_DIAG_RE = re.compile(
    r"^(?P<file>.+?):(?P<line>\d+):(?:(?P<col>\d+):)?\s*"
    r"(?P<severity>fatal\s+error|fatal|error|warning):\s*(?P<message>.+?)\s*$",
    re.IGNORECASE,
)

_MISSING_BIN_PATTERNS: tuple[str, ...] = (
    "command not found",
    "not found",
    "no such file or directory",
    "permission denied",
    "cannot execute",
)


@dataclass(frozen=True)
class CheckDiagnostic:
    """Single diagnostic from a check tool."""

    file: str
    line: int
    col: int
    severity: str
    message: str
    hint: str | None = None
    linter: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize diagnostic to a JSON-compatible dict."""
        data: dict[str, object] = {
            "file": self.file,
            "line": self.line,
            "col": self.col,
            "severity": self.severity,
            "message": self.message,
            "hint": self.hint,
        }
        if self.linter is not None:
            data["linter"] = self.linter
        return data


@dataclass
class CheckResult:
    """Outcome of the slang check."""

    ok: bool = True
    unavailable: bool = False
    where: str = "local"
    files_checked: int = 0
    duration_s: float = 0.0
    diagnostics: list[CheckDiagnostic] = field(default_factory=list)
    error_count: int = 0
    warning_count: int = 0
    dependency_warnings: list[CheckDiagnostic] = field(default_factory=list)
    layers: list[str] = field(default_factory=lambda: ["slang"])
    warnings: list[str] = field(default_factory=list)
    skipped: bool = False
    skip_reason: str = ""
    sim: str = ""
    linters: dict[str, LinterResult] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """Serialize result to a deterministic JSON-compatible dict."""
        data: dict[str, object] = {
            "schema": 1,
            "ok": self.ok,
            "status": "skipped" if self.skipped else ("passed" if self.ok else "failed"),
            "skipped": self.skipped,
            "skip_reason": self.skip_reason,
            "sim": self.sim,
            "unavailable": self.unavailable,
            "where": self.where,
            "files_checked": self.files_checked,
            "duration_s": round(self.duration_s, 3),
            "error_count": self.error_count,
            "warning_count": self.warning_count,
            "dependency_warning_count": len(self.dependency_warnings),
            "dependency_warnings": [diag.to_dict() for diag in self.dependency_warnings],
            "layers": list(self.layers),
            "warnings": list(self.warnings),
            "diagnostics": [diag.to_dict() for diag in self.diagnostics],
        }
        if self.linters:
            data["linters"] = {name: linter.to_dict() for name, linter in self.linters.items()}
        return data


def resolve_in_root(root: Path, resolved_root: Path, raw: str) -> tuple[str, bool]:
    """Return ``(root_rel_or_raw, is_outside_root)`` for a local path string."""
    norm_root = Path(os.path.normpath(root.absolute()))
    candidate = Path(os.path.normpath(raw if os.path.isabs(raw) else norm_root / raw))
    try:
        return candidate.relative_to(norm_root).as_posix(), False
    except ValueError:
        pass
    try:
        return candidate.resolve().relative_to(resolved_root).as_posix(), False
    except ValueError:
        return raw, True


def format_check_path(
    root: Path,
    resolved_root: Path,
    raw: str,
    *,
    expand_local: bool,
    outside: bool | None = None,
    base_rel: str = CHECK_REL_DIR,
    preserve_outside_env: bool = False,
) -> str:
    """Format a file or incdir path relative to ``base_rel`` (preserving outside_root/$VAR)."""
    check_no_newlines(raw, field="filelist path")
    value = raw
    if "$" in value:
        if not expand_local:
            return value
        value = expand_env(value)
        root_rel, is_outside = resolve_in_root(root, resolved_root, value)
        if is_outside:
            if preserve_outside_env:
                return raw
            return Path(os.path.normpath(value)).as_posix()
        return relpath(root_rel, base_rel)
    if outside is True:
        return value
    if os.path.isabs(value):
        root_rel, is_outside = resolve_in_root(root, resolved_root, value)
        if is_outside:
            return value
        return relpath(root_rel, base_rel)
    norm_rel = posixpath.normpath(value.replace("\\", "/"))
    return relpath(norm_rel, base_rel)


def normalize_diag_path(raw_file: str, root: Path, *, check_rel: str = CHECK_REL_DIR) -> str:
    """Convert diagnostic file paths (e.g. relative to ``.solouvm/check``) back to root-relative."""
    text = raw_file.strip().replace("\\", "/")
    if not text:
        return ""
    norm_root = Path(os.path.normpath(root.absolute()))
    resolved_root = norm_root.resolve()
    check_dir = norm_root / check_rel

    p = Path(text)
    if p.is_absolute():
        norm_p = Path(os.path.normpath(str(p)))
        try:
            return norm_p.relative_to(norm_root).as_posix()
        except ValueError:
            pass
        try:
            return norm_p.resolve().relative_to(resolved_root).as_posix()
        except ValueError:
            return norm_p.as_posix()

    if text.startswith("../") or text == "..":
        from_check = Path(os.path.normpath(check_dir / text))
        try:
            return from_check.relative_to(norm_root).as_posix()
        except ValueError:
            pass
        try:
            return from_check.resolve().relative_to(resolved_root).as_posix()
        except ValueError:
            rel_raw = os.path.relpath(str(from_check), str(norm_root))
            try:
                rel_res = os.path.relpath(str(from_check.resolve()), str(resolved_root))
            except OSError:
                rel_res = rel_raw
            best = min((rel_raw, rel_res), key=lambda r: (len(Path(r).parts), len(r)))
            return posixpath.normpath(best.replace("\\", "/"))

    if (check_dir / text).is_file() and not (norm_root / text).is_file():
        return posixpath.normpath(f"{check_rel}/{text}")
    return posixpath.normpath(text)


DEPENDENCY_DIR = ".solouvm"


def _is_dependency_path(file: str) -> bool:
    """Return whether ``file`` lies under the dependency/generated ``.solouvm`` tree."""
    return DEPENDENCY_DIR in posixpath.normpath(file.replace("\\", "/")).split("/")


def _is_local_transport(transport: Transport) -> bool:
    return isinstance(transport, LocalTransport) or getattr(transport, "kind", None) == "local"


def is_remote_provider(provider: Provider) -> bool:
    """Return True when ``provider`` targets a remote execution host B."""
    if not _is_local_transport(provider.transport):
        return True
    return getattr(provider.sync, "kind", "none") != "none"


def _find_local_binary(binary: str, root: Path) -> str | None:
    if not binary.strip():
        return None
    hit = shutil.which(binary)
    if hit is not None:
        return os.path.abspath(hit)
    if not os.path.isabs(binary) and ("/" in binary or os.sep in binary):
        candidate = root / binary
        hit = shutil.which(str(candidate))
        if hit is not None:
            return os.path.abspath(hit)
    return None


def _resolve_outside_candidate(raw: str, root: Path) -> Path:
    if os.path.isabs(raw):
        return Path(raw)
    return Path(os.path.normpath(root / raw))


def _outside_exists_locally(entry: FileEntry, root: Path) -> bool:
    if "$" in entry.path:
        try:
            expanded = expand_env(entry.path)
        except ConfigError:
            return False
        return _resolve_outside_candidate(expanded, root).is_file()
    return _resolve_outside_candidate(entry.path, root).is_file()


def _expand_if_needed(value: str) -> str:
    return expand_env(value) if "$" in value else value


def resolve_check_where(
    *,
    config: Config,
    files: FileList,
    provider: Provider,
    where: str | None = None,
) -> tuple[str, str | None, list[str]]:
    """Select execution side (``local`` or ``remote``), local binary path, and warnings."""
    requested = where if where is not None else config.check.where
    if requested not in VALID_WHERE:
        raise ConfigError(
            f"invalid check.where {requested!r}; expected one of: local, remote, auto",
            code="CFG_INVALID",
        )

    root = Path(os.path.normpath(Path(config.root).absolute()))
    remote_capable = is_remote_provider(provider)
    warnings: list[str] = []

    if requested == "local":
        slang_cmd = _expand_if_needed(config.check.slang)
        local_bin = _find_local_binary(slang_cmd, root)
        if local_bin is None:
            raise InfraError(
                f"slang executable {slang_cmd!r} not found on local host",
                code="CHECK_UNAVAILABLE",
                hint="install slang on PATH, set check.slang, or use --where remote",
            )
        return "local", local_bin, warnings

    if requested == "remote":
        if not remote_capable:
            raise InfraError(
                f"remote check requested, but provider {provider.name!r} has no remote transport",
                code="CHECK_UNAVAILABLE",
                hint="select a remote provider with --provider <name> or use --where local",
            )
        return "remote", None, warnings

    # auto mode: prefer local when slang is available and all files are accessible on A
    local_bin: str | None = None
    try:
        slang_cmd = _expand_if_needed(config.check.slang)
    except ConfigError:
        slang_cmd = ""
    if slang_cmd:
        local_bin = _find_local_binary(slang_cmd, root)

    if local_bin is None and remote_capable:
        warnings.append(REMOTE_FALLBACK_WARNING)
        return "remote", None, warnings

    outside_entries = files.outside_root
    if outside_entries:
        if remote_capable:
            warnings.append("file list contains outside-root paths; running check on remote host B")
            return "remote", None, warnings
        if local_bin is None:
            raise InfraError(
                f"slang executable {config.check.slang!r} not found locally and "
                f"provider {provider.name!r} is local",
                code="CHECK_UNAVAILABLE",
                hint="install slang on PATH, set check.slang, or configure a remote provider",
            )
        missing_outside = [e.path for e in outside_entries if not _outside_exists_locally(e, root)]
        if missing_outside:
            raise InfraError(
                f"outside-root files missing on local host ({missing_outside[0]}) and "
                f"provider {provider.name!r} is local",
                code="CHECK_UNAVAILABLE",
                hint="configure a remote provider where outside-root paths exist",
            )
        return "local", local_bin, warnings

    if local_bin is None:
        raise InfraError(
            f"slang executable {config.check.slang!r} not found on local host",
            code="CHECK_UNAVAILABLE",
            hint="install slang on PATH, set check.slang, or configure a remote provider",
        )
    return "local", local_bin, warnings


def _is_excluded(path: str, patterns: Sequence[str]) -> bool:
    norm_path = path.replace("\\", "/")
    for pat in patterns:
        norm_pat = pat.replace("\\", "/")
        if fnmatch(norm_path, norm_pat):
            return True
        if norm_pat.startswith("**/") and fnmatch(norm_path, norm_pat[3:]):
            return True
        if norm_pat.endswith("/**"):
            prefix = norm_pat[:-2]
            if norm_path == norm_pat[:-3] or norm_path.startswith(prefix):
                return True
    return False


def _dedupe_directives(lines: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for line in lines:
        if line.startswith(("+define+", "+incdir+")):
            if line in seen:
                continue
            seen.add(line)
        out.append(line)
    return out


def _has_uvm_pkg_line(lines: Sequence[str]) -> bool:
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("+"):
            continue
        if stripped.startswith(("-v ", "-y ")):
            stripped = stripped[3:].strip()
        token = stripped.strip('"')
        if token == "uvm_pkg.sv" or token.endswith("/uvm_pkg.sv"):
            return True
    return False


def _resolve_uvm_lines(
    *,
    config: Config,
    root: Path,
    resolved_root: Path,
    provider: Provider | None,
    expand_local: bool,
    base_rel: str,
    preserve_outside_env: bool = False,
) -> list[str]:
    raw_uvm = config.check.uvm_src.strip()
    if not raw_uvm:
        return []
    check_no_newlines(raw_uvm, field="check.uvm_src")

    if expand_local:
        if "$" in raw_uvm:
            try:
                uvm_dir_str = expand_env(raw_uvm)
            except ConfigError:
                is_default = raw_uvm == "${UVM_HOME}/src" or config.sources.get(
                    "check.uvm_src"
                ) in (None, "default")
                if is_default:
                    return []
                raise
        else:
            uvm_dir_str = raw_uvm

        uvm_dir = Path(uvm_dir_str) if os.path.isabs(uvm_dir_str) else root / uvm_dir_str
        if not (uvm_dir / "uvm_pkg.sv").is_file():
            return []
        root_rel, is_outside = resolve_in_root(root, resolved_root, str(uvm_dir))
        if is_outside:
            if preserve_outside_env and "$" in raw_uvm:
                formatted = raw_uvm.rstrip("/")
            else:
                formatted = Path(os.path.normpath(str(uvm_dir))).as_posix()
        else:
            formatted = relpath(root_rel, base_rel)
        pkg_path = posixpath.join(formatted, "uvm_pkg.sv")
        return [f"+incdir+{formatted}", pkg_path]

    # Remote execution: preserve ${VAR}; verify literal paths via transport.
    if "$" in raw_uvm:
        explicit = config.sources.get("check.uvm_src") in ("conf", "local", "cli") or (
            raw_uvm != "${UVM_HOME}/src"
        )
        if not explicit:
            return []
        formatted = raw_uvm.rstrip("/")
        return [f"+incdir+{formatted}", f"{formatted}/uvm_pkg.sv"]

    uvm_pkg_probe = posixpath.join(raw_uvm.rstrip("/"), "uvm_pkg.sv")
    assert provider is not None
    if not provider.transport.exists(uvm_pkg_probe):
        return []
    formatted = format_check_path(
        root,
        resolved_root,
        raw_uvm,
        expand_local=False,
        base_rel=base_rel,
    )
    return [f"+incdir+{formatted}", posixpath.join(formatted, "uvm_pkg.sv")]


def generate_check_dotf(
    *,
    config: Config,
    files: FileList,
    provider: Provider,
    expand_local: bool,
) -> tuple[Path, int]:
    """Generate ``.solouvm/check/check.f`` and return ``(path, files_checked)``."""
    root = Path(os.path.normpath(Path(config.root).absolute()))
    check_rel = check_path(config.active_simulator)
    check_dir = root / check_rel
    check_dir.mkdir(parents=True, exist_ok=True)

    lines, count = _check_file_lines(
        config, files, provider=provider, expand_local=expand_local, base_rel=check_rel
    )
    dotf_path = check_dir / "check.f"
    dotf_path.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    return dotf_path, count


def _expand_incdir_for_build(
    value: str,
    *,
    root: Path,
    resolved_root: Path,
    expand_local: bool,
    preserve_outside_env: bool,
) -> str:
    if not expand_local:
        return value
    if "$" in value:
        expanded = expand_env(value)
        if preserve_outside_env:
            _, is_outside = resolve_in_root(root, resolved_root, expanded)
            if is_outside:
                return value
        return expanded
    return value


def collect_slang_lines(
    config: Config,
    files: FileList,
    *,
    provider: Provider | None = None,
    expand_local: bool = True,
    base_rel: str = ".",
    group: str | None = None,
    include_uvm: bool = True,
    exclude_lib_units: bool = False,
    skip_default_uvm_if_present: bool = False,
    preserve_outside_env: bool = False,
) -> tuple[list[str], int]:
    """Render compile inputs (full or single group) relative to ``base_rel``."""
    if group is not None and group not in GROUPS:
        raise ConfigError(
            f"invalid file group {group!r}; expected one of: {', '.join(GROUPS)}",
            code="CFG_INVALID",
        )
    root = Path(os.path.normpath(Path(config.root).absolute()))
    resolved_root = root.resolve()
    exclude_pats = [_expand_if_needed(pat) if expand_local else pat for pat in config.check.exclude]
    files = package_files(config, files, local=expand_local)
    if isinstance(files, PkgFileList):
        if exclude_lib_units and files.resolution is not None and files.resolution.library_deps:
            files = files.compile_unit(None)
        resolution = files.resolution
        assert resolution is not None
        entries = [
            item
            for item in resolution.entries
            if not _is_excluded(input_path(item, root, local=expand_local), exclude_pats)
        ]
        libs = [
            item
            for item in resolution.directives["libs"]
            if item.path is None
            or not _is_excluded(input_path(item.path, root, local=expand_local), exclude_pats)
        ]
        view = replace(
            files,
            resolution=replace(
                resolution,
                entries=entries,
                directives={**resolution.directives, "libs": libs},
            ),
        )
        build = config.builds.get("default")
        defines = [*config.defines, *(build.defines if build else [])]
        incdirs = [*config.incdirs, *(build.incdirs if build else [])]
        merged, per_group = _build_lines(
            root=root,
            resolved_root=resolved_root,
            files=view,
            base_rel=base_rel,
            extra_defines=[_expand_if_needed(value) for value in defines]
            if expand_local
            else defines,
            extra_incdirs=[
                _expand_incdir_for_build(
                    value,
                    root=root,
                    resolved_root=resolved_root,
                    expand_local=expand_local,
                    preserve_outside_env=preserve_outside_env,
                )
                for value in incdirs
            ],
        )
        selected = per_group[group] if group is not None else merged
        if group is None:
            file_count = len(entries) + sum(item.path is not None for item in libs)
        else:
            file_count = sum(1 for item in entries if item.group == group) + sum(
                1 for item in libs if item.path is not None and item.group in (group, "-")
            )
        uvm_lines: list[str] = []
        if include_uvm:
            skip_uvm = (
                skip_default_uvm_if_present
                and config.sources.get("check.uvm_src") in (None, "default")
                and _has_uvm_pkg_line(selected)
            )
            if not skip_uvm:
                uvm_lines = _resolve_uvm_lines(
                    config=config,
                    root=root,
                    resolved_root=resolved_root,
                    provider=provider,
                    expand_local=expand_local,
                    base_rel=base_rel,
                    preserve_outside_env=preserve_outside_env,
                )
        return _dedupe_directives([*uvm_lines, *selected]), file_count

    outside_map = {entry.path: entry.outside_root for entry in files.entries}

    global_lines: list[str] = []
    for define in config.defines:
        val = _expand_if_needed(define) if expand_local else define
        check_no_newlines(val, field="defines")
        global_lines.append(f"+define+{val}")
    for incdir in config.incdirs:
        formatted = format_check_path(
            root,
            resolved_root,
            incdir,
            expand_local=expand_local,
            base_rel=base_rel,
            preserve_outside_env=preserve_outside_env,
        )
        global_lines.append(f"+incdir+{formatted}")

    group_lines: list[str] = []
    files_checked = 0
    target_groups = (group,) if group is not None else GROUPS
    for grp in target_groups:
        for define in files.defines.get(grp, []):
            val = _expand_if_needed(define) if expand_local else define
            check_no_newlines(val, field=f"files.defines[{grp!r}]")
            group_lines.append(f"+define+{val}")
        for incdir in files.incdirs.get(grp, []):
            formatted = format_check_path(
                root,
                resolved_root,
                incdir,
                expand_local=expand_local,
                base_rel=base_rel,
                preserve_outside_env=preserve_outside_env,
            )
            group_lines.append(f"+incdir+{formatted}")
        for lib in files.libs.get(grp, []):
            check_no_newlines(lib, field=f"files.libs[{grp!r}]")
            if lib.startswith("-v "):
                target = lib[3:]
                if _is_excluded(target, exclude_pats):
                    continue
                formatted = format_check_path(
                    root,
                    resolved_root,
                    target,
                    expand_local=expand_local,
                    base_rel=base_rel,
                    preserve_outside_env=preserve_outside_env,
                )
                group_lines.append(f"-v {formatted}")
            elif lib.startswith("-y "):
                formatted = format_check_path(
                    root,
                    resolved_root,
                    lib[3:],
                    expand_local=expand_local,
                    base_rel=base_rel,
                    preserve_outside_env=preserve_outside_env,
                )
                group_lines.append(f"-y {formatted}")
            else:
                group_lines.append(lib)
        for file_path in files.groups.get(grp, []):
            if _is_excluded(file_path, exclude_pats):
                continue
            formatted = format_check_path(
                root,
                resolved_root,
                file_path,
                expand_local=expand_local,
                outside=outside_map.get(file_path),
                base_rel=base_rel,
                preserve_outside_env=preserve_outside_env,
            )
            group_lines.append(formatted)
            files_checked += 1

    if group is not None and not group_lines:
        return [], 0

    uvm_lines = []
    if include_uvm:
        skip_uvm = (
            skip_default_uvm_if_present
            and config.sources.get("check.uvm_src") in (None, "default")
            and _has_uvm_pkg_line(group_lines)
        )
        if not skip_uvm:
            uvm_lines = _resolve_uvm_lines(
                config=config,
                root=root,
                resolved_root=resolved_root,
                provider=provider,
                expand_local=expand_local,
                base_rel=base_rel,
                preserve_outside_env=preserve_outside_env,
            )

    if group is None:
        return _dedupe_directives([*global_lines, *uvm_lines, *group_lines]), files_checked
    return _dedupe_directives([*uvm_lines, *global_lines, *group_lines]), files_checked


def _check_file_lines(
    config: Config,
    files: FileList,
    *,
    provider: Provider | None = None,
    expand_local: bool = True,
    base_rel: str = ".",
) -> tuple[list[str], int]:
    """Render the selected compile inputs relative to the tool's working directory."""
    return collect_slang_lines(
        config,
        files,
        provider=provider,
        expand_local=expand_local,
        base_rel=base_rel,
    )


def _normalize_severity(raw: object) -> str | None:
    text = str(raw or "error").strip().lower()
    if text in ("ignored", "none", ""):
        return None
    if text in ("fatal", "fatal error", "err", "error"):
        return "error"
    if text in ("warn", "warning"):
        return "warning"
    if text in ("note", "info"):
        return "note"
    return "error"


def _parse_json_diag_item(item: object, root: Path, check_rel: str) -> CheckDiagnostic | None:
    if not isinstance(item, dict):
        return None
    severity = _normalize_severity(item.get("severity") or item.get("level") or item.get("kind"))
    if severity is None or severity == "note":
        return None

    loc = item.get("location")
    raw_file = ""
    raw_line: object = 0
    raw_col: object = 0
    if isinstance(loc, dict):
        raw_file = str(
            loc.get("file") or loc.get("fileName") or loc.get("filename") or loc.get("path") or ""
        )
        raw_line = loc.get("line") or loc.get("lineno") or 0
        raw_col = loc.get("column") or loc.get("col") or 0
    elif isinstance(loc, str) and ":" in loc:
        parts = loc.rsplit(":", 2)
        raw_file = parts[0]
        if len(parts) >= 2 and parts[1].isdigit():
            raw_line = int(parts[1])
        if len(parts) == 3 and parts[2].isdigit():
            raw_col = int(parts[2])

    if not raw_file:
        raw_file = str(
            item.get("file")
            or item.get("fileName")
            or item.get("filename")
            or item.get("path")
            or ""
        )
    if not raw_line:
        raw_line = item.get("line") or item.get("lineno") or 0
    if not raw_col:
        raw_col = item.get("col") or item.get("column") or 0

    try:
        line = int(raw_line)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        line = 0
    try:
        col = int(raw_col)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        col = 0

    message = str(item.get("message") or item.get("msg") or item.get("text") or "").strip()
    hint_val = item.get("hint")
    hint = str(hint_val) if isinstance(hint_val, str) and hint_val.strip() else None
    if hint is None and severity == "error" and _needs_uvm_hint(message):
        hint = _UVM_SRC_HINT
    return CheckDiagnostic(
        file=normalize_diag_path(raw_file, root, check_rel=check_rel),
        line=line,
        col=col,
        severity=severity,
        message=message,
        hint=hint,
    )


_UVM_SRC_HINT = "set UVM_HOME or configure check.uvm_src to point to your UVM source directory"


def _needs_uvm_hint(message: str) -> bool:
    low = message.lower()
    return "unknown package 'uvm_pkg'" in low or (
        "uvm_macros.svh" in low and ("not found" in low or "no such file" in low)
    )


def _try_parse_json_diagnostics(
    text: str, root: Path, check_rel: str
) -> list[CheckDiagnostic] | None:
    stripped = text.strip()
    if not stripped:
        return None
    parsed: object = None
    try:
        parsed = json.loads(stripped)
    except json.JSONDecodeError:
        # Support JSON-lines diagnostic streams if emitted line by line.
        lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
        if len(lines) >= 2 and all(ln.startswith("{") and ln.endswith("}") for ln in lines):
            items: list[object] = []
            all_ok = True
            for ln in lines:
                try:
                    items.append(json.loads(ln))
                except json.JSONDecodeError:
                    all_ok = False
                    break
            if all_ok:
                parsed = items
        if parsed is None and stripped.startswith(("[", "{")):
            # Slang >= 12 appends "Build succeeded/failed: ..." summary after the JSON array.
            try:
                parsed, _ = json.JSONDecoder().raw_decode(stripped)
            except json.JSONDecodeError:
                return None
        if parsed is None:
            return None

    if isinstance(parsed, dict):
        if isinstance(parsed.get("diagnostics"), list):
            raw_items = parsed["diagnostics"]
        elif "severity" in parsed or "message" in parsed:
            raw_items = [parsed]
        else:
            return None
    elif isinstance(parsed, list):
        raw_items = parsed
    else:
        return None

    diags: list[CheckDiagnostic] = []
    for item in raw_items:
        diag = _parse_json_diag_item(item, root, check_rel)
        if diag is not None:
            diags.append(diag)
    return diags


def parse_text_diagnostics(
    text: str, root: Path, *, check_rel: str = CHECK_REL_DIR
) -> list[CheckDiagnostic]:
    """Parse ``file:line[:col]: error|warning: message`` diagnostic lines."""
    diags: list[CheckDiagnostic] = []
    for raw_line in text.splitlines():
        line_str = raw_line.strip()
        if not line_str:
            continue
        match = _TEXT_DIAG_RE.match(line_str)
        if match is None:
            continue
        severity = _normalize_severity(match.group("severity"))
        if severity is None or severity == "note":
            continue
        col_str = match.group("col")
        msg_str = match.group("message").strip()
        diags.append(
            CheckDiagnostic(
                file=normalize_diag_path(match.group("file"), root, check_rel=check_rel),
                line=int(match.group("line")),
                col=int(col_str) if col_str is not None else 0,
                severity=severity,
                message=msg_str,
                hint=_UVM_SRC_HINT if severity == "error" and _needs_uvm_hint(msg_str) else None,
            )
        )
    return diags


def parse_slang_diagnostics(
    stdout: str, stderr: str, root: Path, *, check_rel: str = CHECK_REL_DIR
) -> list[CheckDiagnostic]:
    """Parse ``slang --diag-json -`` output, falling back to text diagnostics cleanly."""
    json_diags = _try_parse_json_diagnostics(stdout, root, check_rel)
    if json_diags is not None:
        if stderr.strip():
            extra = parse_text_diagnostics(stderr, root, check_rel=check_rel)
            seen = {(d.file, d.line, d.col, d.severity, d.message) for d in json_diags}
            for diag in extra:
                key = (diag.file, diag.line, diag.col, diag.severity, diag.message)
                if key not in seen:
                    seen.add(key)
                    json_diags.append(diag)
        return json_diags

    combined = "\n".join(part for part in (stdout, stderr) if part.strip())
    return parse_text_diagnostics(combined, root, check_rel=check_rel)


def is_missing_binary_output(rc: int, text: str, binary: str = "") -> bool:
    """Return True when ``rc`` and tool output indicate a missing/non-executable binary."""
    if rc == 127:
        return True
    if rc == 0:
        return False
    lower = text.lower()
    if any(pat in lower for pat in _MISSING_BIN_PATTERNS):
        if not binary:
            return True
        bin_name = Path(binary).name.lower()
        return bin_name in lower or "command not found" in lower
    return False


def _read_transport_text(transport: Transport, path: str) -> str:
    if not transport.exists(path):
        return ""
    return "\n".join(line for _, line in transport.read_lines(path))


def _with_setup(setup: str, command: str, marker: str) -> list[str]:
    ready = f"{marker}ready"
    script = (
        f"{setup} && {{ builtin printf %s {ready}; builtin printf %s {ready} >&2; {command}; }}"
    )
    return [
        "bash",
        "-c",
        f"builtin printf %s {marker} >&2; builtin eval {shlex.quote(script)}",
    ]


def _slang_output(setup: str, marker: str, rc: int, stdout: str, stderr: str) -> tuple[str, str]:
    if not setup:
        return stdout, stderr

    ready = f"{marker}ready"
    _, stdout_ready, slang_stdout = stdout.rpartition(ready)
    _, stderr_ready, slang_stderr = stderr.rpartition(ready)
    if stdout_ready or stderr_ready:
        return slang_stdout if stdout_ready else "", slang_stderr if stderr_ready else ""

    if marker in stdout or marker in stderr:
        setup_stderr = stderr.rpartition(marker)[2]
        detail = setup_stderr if setup_stderr.strip() else stdout.rpartition(marker)[2]
        tail = "\n".join(detail.splitlines()[-25:])
        raise InfraError(
            f"provider.setup {setup!r} stopped before slang (exit code {rc})"
            + (f"\n{tail}" if tail else ""),
            code="CHECK_SETUP_FAILED",
        )
    return stdout, stderr


def _exec_slang_remote(
    *,
    provider: Provider,
    argv: list[str],
    check_rel: str,
    marker: str,
) -> tuple[int, str, str]:
    transport = provider.transport
    quoted = " ".join(sh_quote(part, field="slang") for part in argv)
    exec_argv = _with_setup(provider.setup, quoted, marker) if provider.setup else argv

    exec_capture = getattr(transport, "exec_capture", None)
    if callable(exec_capture):
        return exec_capture(exec_argv, cwd=check_rel, check=False)

    exec_output = getattr(transport, "exec_output", None)
    if callable(exec_output):
        rc, out = exec_output(exec_argv, cwd=check_rel, check=False)
        return rc, str(out), ""

    cmd_str = shlex.join(exec_argv) if provider.setup else quoted
    wrapped = f"{cmd_str} > slang.stdout 2> slang.stderr"
    rc = transport.exec(["bash", "-c", wrapped], cwd=check_rel, check=False)
    stdout = _read_transport_text(transport, f"{check_rel}/slang.stdout")
    stderr = _read_transport_text(transport, f"{check_rel}/slang.stderr")
    return rc, stdout, stderr


def run_slang(
    *,
    config: Config,
    files: FileList,
    provider: Provider,
    where: str | None = None,
    log_to_stderr: bool = False,
) -> CheckResult:
    """Run the ``slang`` syntax and semantic check locally or remotely."""
    effective_where, local_bin, warnings = resolve_check_where(
        config=config,
        files=package_files(config, files, local=True),
        provider=provider,
        where=where,
    )
    expand_local = effective_where == "local"
    root = Path(os.path.normpath(Path(config.root).absolute()))

    dotf_path, files_checked = generate_check_dotf(
        config=config,
        files=files,
        provider=provider,
        expand_local=expand_local,
    )
    _ = dotf_path

    ui.info(f"check: slang on {effective_where} ({files_checked} files)", stderr=log_to_stderr)
    if files_checked == 0:
        warnings.append("no source files left to check after exclusions")
        return CheckResult(
            ok=True,
            unavailable=False,
            where=effective_where,
            files_checked=0,
            duration_s=0.0,
            diagnostics=[],
            error_count=0,
            warning_count=0,
            warnings=warnings,
            sim=config.active_simulator,
        )

    slang_bin = local_bin if local_bin is not None else config.check.slang
    slang_args = [
        _expand_if_needed(arg) if expand_local else arg for arg in config.check.slang_args
    ]
    for arg in slang_args:
        check_no_newlines(arg, field="check.slang_args")

    argv = [slang_bin, "-f", "check.f", "--lint-only", "--diag-json", "-", *slang_args]

    start = time.monotonic()
    check_rel = check_path(config.active_simulator)
    use_setup = bool(provider.setup) and (
        effective_where == "remote" or _is_local_transport(provider.transport)
    )
    effective_setup = provider.setup if use_setup else ""
    marker = f"__solouvm_slang_{uuid4().hex}__" if effective_setup else ""
    if effective_where == "local":
        check_dir = root / check_rel
        if effective_setup:
            argv = _with_setup(effective_setup, shlex.join(argv), marker)
        log_command(argv)
        try:
            proc = subprocess.run(
                argv,
                cwd=str(check_dir),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
            )
        except OSError as exc:
            raise InfraError(
                f"failed to execute slang {slang_bin!r}: {exc}",
                code="CHECK_UNAVAILABLE",
                hint="verify check.slang path and executable permissions",
            ) from exc
        rc, stdout, stderr = proc.returncode, proc.stdout, proc.stderr
    else:
        files = package_files(config, files)
        check_external_packages(files, provider)
        push_list = sorted({f"{check_rel}/check.f", *package_sync_files(root, config)})
        provider.sync.push(provider.transport, str(root), push_list)
        rc, stdout, stderr = _exec_slang_remote(
            provider=provider, argv=argv, check_rel=check_rel, marker=marker
        )
    duration_s = time.monotonic() - start

    stdout, stderr = _slang_output(effective_setup, marker, rc, stdout, stderr)
    parsed = parse_slang_diagnostics(stdout, stderr, root, check_rel=check_rel)
    dependency_warnings: list[CheckDiagnostic] = []
    diagnostics: list[CheckDiagnostic] = []
    for diag in parsed:
        if diag.severity == "warning" and _is_dependency_path(diag.file):
            dependency_warnings.append(diag)
        else:
            diagnostics.append(diag)
    error_count = sum(1 for d in diagnostics if d.severity == "error")
    warning_count = sum(1 for d in diagnostics if d.severity == "warning")

    if ui.verbosity() or (rc != 0 and error_count == 0):
        tail = (stdout.splitlines() + stderr.splitlines())[-25:]
        if tail:
            ui.info("slang output", stderr=log_to_stderr)
            ui.raw("\n".join(tail), respect_quiet=True, stderr=log_to_stderr)

    if rc != 0 and error_count == 0:
        combined = "\n".join(part for part in (stderr, stdout) if part.strip())
        if is_missing_binary_output(rc, combined, slang_bin):
            raise InfraError(
                f"slang executable {config.check.slang!r} is unavailable on {effective_where} host",
                code="CHECK_UNAVAILABLE",
                hint="install slang on PATH, set check.slang, or configure provider.setup",
            )
        if rc == 255 and "ssh" in combined.lower():
            raise InfraError(
                f"ssh transport failed while running slang: {combined.strip()}",
                code="PROVIDER_FAILED",
            )
        fallback_msg = (
            combined.splitlines()[0].strip() if combined.strip() else f"slang failed with exit {rc}"
        )
        diagnostics.append(
            CheckDiagnostic(file="", line=0, col=0, severity="error", message=fallback_msg)
        )
        error_count = 1

    ok = rc == 0 and error_count == 0
    return CheckResult(
        ok=ok,
        unavailable=False,
        where=effective_where,
        files_checked=files_checked,
        duration_s=duration_s,
        diagnostics=diagnostics,
        error_count=error_count,
        warning_count=warning_count,
        dependency_warnings=dependency_warnings,
        warnings=warnings,
        sim=config.active_simulator,
    )


def _format_diag_line(diag: CheckDiagnostic, *, gcc_mode: bool) -> str:
    if diag.linter is not None:
        location = f"{diag.file}:{diag.line}:{diag.col}: "
        message = diag.message
        if diag.linter == "spyglass":
            if not diag.file:
                location = ""
            if rule := getattr(diag, "rule", None):
                message = f"[{rule}] {message}"
        return f"{location}[{diag.linter}] {diag.severity}: {message}"
    if diag.file and diag.line > 0:
        loc = f"{diag.file}:{diag.line}:{diag.col}" if diag.col > 0 else f"{diag.file}:{diag.line}"
    elif diag.file:
        loc = diag.file
    else:
        loc = "<check>" if gcc_mode else ""
    prefix = f"{loc}: " if loc else ""
    return f"{prefix}{diag.severity}: {diag.message}"


def format_check_result(result: CheckResult, fmt: str = "text") -> str:
    """Format a :class:`CheckResult` in ``text``, ``gcc``, or ``json`` format."""
    if fmt not in VALID_FORMATS:
        raise ConfigError(
            f"unsupported check format {fmt!r}; expected one of: text, gcc, json",
            code="CFG_INVALID",
        )

    if fmt == "json":
        return json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n"

    if result.skipped:
        if fmt == "gcc":
            return ""
        return f"check: skipped (sim={result.sim}, reason={result.skip_reason})"

    diagnostics = [
        diag
        for diag in result.diagnostics
        if not (diag.linter == "spyglass" and diag.severity == "info")
    ]
    if fmt == "gcc":
        return "\n".join(_format_diag_line(diag, gcc_mode=True) for diag in diagnostics)

    lines: list[str] = []
    for diag in diagnostics:
        lines.append(_format_diag_line(diag, gcc_mode=False))
        if diag.hint:
            lines.append(f"hint: {diag.hint}")

    for warn in result.warnings:
        text = warn if warn.startswith("warning:") else f"warning: {warn}"
        lines.append(text)

    if lines:
        lines.append("")

    if result.unavailable:
        lines.append("check: unavailable")
        return "\n".join(lines)

    errors = result.error_count - sum(linter.errors for linter in result.linters.values())
    warnings = result.warning_count - sum(linter.warnings for linter in result.linters.values())
    err_word = "1 error" if errors == 1 else f"{errors} errors"
    warn_word = "1 warning" if warnings == 1 else f"{warnings} warnings"
    lines.append(
        f"slang: {err_word}, {warn_word} in {result.duration_s:.1f}s ({result.files_checked} files)"
    )
    if result.dependency_warnings:
        count = len(result.dependency_warnings)
        noun = "dependency warning" if count == 1 else "dependency warnings"
        lines.append(f"slang: {count} {noun} under .solouvm not counted")
    for name, linter in result.linters.items():
        if linter.skip_reason:
            lines.append(f"{name}: skipped ({linter.skip_reason})")
        else:
            err_word = "1 error" if linter.errors == 1 else f"{linter.errors} errors"
            warn_word = "1 warning" if linter.warnings == 1 else f"{linter.warnings} warnings"
            lines.append(f"{name}: {err_word}, {warn_word}")
    return "\n".join(lines)
