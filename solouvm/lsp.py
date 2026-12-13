"""Generate workspace LSP artifacts for hudson-trading/slang-server."""

from __future__ import annotations

import json
import os
import posixpath
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from solouvm.check.slang import _has_uvm_pkg_line, collect_slang_lines
from solouvm.errors import ConfigError
from solouvm.gen.pkg import PkgFileList, package_files
from solouvm.report.json import atomic_write_text

if TYPE_CHECKING:
    from solouvm.collect.files import FileList
    from solouvm.config.schema import Config

__all__ = [
    "FULL_FILELIST_REL",
    "LSP_REL_DIR",
    "RTL_FILELIST_REL",
    "SERVER_CONFIG_REL",
    "LspResult",
    "generate_lsp_artifacts",
]

LSP_REL_DIR = ".solouvm/lsp"
FULL_FILELIST_REL = ".solouvm/lsp/filelist.f"
RTL_FILELIST_REL = ".solouvm/lsp/filelist.rtl.f"
SERVER_CONFIG_REL = ".slang/server.json"

_FLAG_QUOTE_RE = re.compile(r'[\s"\'\\]')
_WIN_ABS_RE = re.compile(r"^[A-Za-z]:[/\\]")


@dataclass
class LspResult:
    """Outcome of ``solouvm lsp`` artifact generation or staleness check."""

    ok: bool = True
    sim: str = ""
    check: bool = False
    stdout: bool = False
    files: dict[str, str] = field(default_factory=dict)
    written: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    stale: list[str] = field(default_factory=list)
    full_count: int = 0
    rtl_count: int = 0
    warnings: list[str] = field(default_factory=list)
    server_config: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        """Serialize result to a deterministic JSON-compatible dict."""
        data: dict[str, object] = {
            "schema": 1,
            "ok": self.ok,
            "sim": self.sim,
            "mode": "check" if self.check else ("stdout" if self.stdout else "write"),
            "files": list(self.files),
            "written": list(self.written),
            "unchanged": list(self.unchanged),
            "stale": list(self.stale),
            "full_count": self.full_count,
            "rtl_count": self.rtl_count,
            "warnings": list(self.warnings),
            "server_config": self.server_config,
        }
        if self.stdout:
            data["contents"] = dict(self.files)
        return data


def _unquote_token(token: str) -> str:
    text = token.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        return text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return text


# slang-server 明确不支持 --single-unit：它会把每个源文件单独解析并打印
# "does not support --single-unit" 警告。这里剔除它，避免误导用户。
_LSP_UNSUPPORTED_FLAGS = frozenset({"--single-unit"})


def _format_slang_flags(args: Sequence[str]) -> str:
    parts: list[str] = []
    for arg in args:
        if arg in _LSP_UNSUPPORTED_FLAGS:
            continue
        if arg and not _FLAG_QUOTE_RE.search(arg):
            parts.append(arg)
        else:
            escaped = arg.replace("\\", "\\\\").replace('"', '\\"')
            parts.append(f'"{escaped}"')
    return " ".join(parts)


def _extract_incdirs(lines: Sequence[str]) -> list[str]:
    seen: set[str] = set()
    incdirs: list[str] = []
    for line in lines:
        stripped = line.strip()
        if not stripped.startswith("+incdir+"):
            continue
        value = _unquote_token(stripped[len("+incdir+") :])
        if value and value not in seen:
            seen.add(value)
            incdirs.append(value)
    return incdirs


def _line_path_token(line: str) -> tuple[str, bool] | None:
    stripped = line.strip()
    if not stripped:
        return None
    if stripped.startswith("+incdir+"):
        return _unquote_token(stripped[len("+incdir+") :]), True
    if stripped.startswith("+"):
        return None
    if stripped.startswith(("-v ", "-y ")):
        return _unquote_token(stripped[3:]), stripped.startswith("-y ")
    return _unquote_token(stripped), False


def _is_abs_token(value: str) -> bool:
    return value.startswith("/") or bool(_WIN_ABS_RE.match(value))


def _extract_index(lines: Sequence[str]) -> list[dict[str, object]]:
    dirs: set[str] = set()
    for line in lines:
        parsed = _line_path_token(line)
        if parsed is None:
            continue
        raw_path, _is_dir = parsed
        if not raw_path or "$" in raw_path or _is_abs_token(raw_path):
            continue
        norm = posixpath.normpath(raw_path.replace("\\", "/"))
        if norm == ".." or norm.startswith("../"):
            continue
        if norm == ".":
            dirs.add(".")
            continue
        head = norm.split("/", 1)[0]
        if head in {".solouvm", ".git"}:
            continue
        if "/" in norm or _is_dir:
            dirs.add(head)
        else:
            dirs.add(".")

    if not dirs:
        return [{"dirs": []}]
    sorted_dirs = sorted(dirs)
    entry: dict[str, object] = {"dirs": sorted_dirs}
    if "." in dirs:
        entry["excludeDirs"] = [".solouvm", ".git"]
    return [entry]


def _has_abs_paths(lines: Sequence[str]) -> bool:
    for line in lines:
        parsed = _line_path_token(line)
        if parsed is None:
            continue
        raw_path, _ = parsed
        if _is_abs_token(raw_path):
            return True
    return False


def _has_tb_or_top(files: FileList) -> bool:
    if isinstance(files, PkgFileList) and files.resolution is not None:
        return any(item.group in ("tb", "top") for item in files.resolution.entries)
    return bool(files.groups.get("tb") or files.groups.get("top"))


def _render_lines(lines: Sequence[str]) -> str:
    return "".join(f"{line}\n" for line in lines)


def generate_lsp_artifacts(
    config: Config,
    files: FileList,
    *,
    check: bool = False,
    stdout: bool = False,
) -> LspResult:
    """Generate (or check/preview) ``.solouvm/lsp/*`` and ``.slang/server.json``."""
    if check and stdout:
        raise ConfigError("--check and --stdout cannot be used together", code="CFG_INVALID")

    root = Path(os.path.normpath(Path(config.root).absolute()))
    local_files = package_files(config, files, local=True)

    full_lines, full_count = collect_slang_lines(
        config,
        local_files,
        expand_local=True,
        base_rel=".",
        group=None,
        include_uvm=True,
        exclude_lib_units=False,
        skip_default_uvm_if_present=True,
        preserve_outside_env=True,
    )
    rtl_lines, rtl_count = collect_slang_lines(
        config,
        local_files,
        expand_local=True,
        base_rel=".",
        group="rtl",
        include_uvm=False,
        exclude_lib_units=True,
        preserve_outside_env=True,
    )

    server_config: dict[str, object] = {
        "build": FULL_FILELIST_REL,
        "buildPattern": f"{LSP_REL_DIR}/*.f",
        "builds": [
            {"name": "full", "glob": FULL_FILELIST_REL},
            {"name": "rtl", "glob": RTL_FILELIST_REL},
        ],
        "flags": _format_slang_flags(config.check.slang_args),
        "index": _extract_index(full_lines),
        "incdirs": _extract_incdirs(full_lines),
    }

    artifacts: dict[str, str] = {
        FULL_FILELIST_REL: _render_lines(full_lines),
        RTL_FILELIST_REL: _render_lines(rtl_lines),
        SERVER_CONFIG_REL: json.dumps(server_config, indent=2, ensure_ascii=False) + "\n",
    }

    warnings: list[str] = []
    if _has_tb_or_top(local_files) and not _has_uvm_pkg_line(full_lines):
        warnings.append(
            "uvm_pkg.sv not found in generated full filelist; "
            "set UVM_HOME, configure check.uvm_src, or include a UVM package in CFG['use']"
        )
    if _has_abs_paths(full_lines) or _has_abs_paths(rtl_lines):
        warnings.append("generated filelist contains absolute path(s) from outside-root inputs")

    written: list[str] = []
    unchanged: list[str] = []
    stale: list[str] = []
    ok = True

    if stdout:
        pass
    elif check:
        for rel_path, content in artifacts.items():
            target = root / rel_path
            if target.is_file() and target.read_bytes() == content.encode("utf-8"):
                unchanged.append(rel_path)
            else:
                stale.append(rel_path)
        ok = not stale
    else:
        for rel_path, content in artifacts.items():
            target = root / rel_path
            if target.is_file() and target.read_bytes() == content.encode("utf-8"):
                unchanged.append(rel_path)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_text(target, content)
            written.append(rel_path)

    return LspResult(
        ok=ok,
        sim=config.active_simulator,
        check=check,
        stdout=stdout,
        files=artifacts,
        written=written,
        unchanged=unchanged,
        stale=stale,
        full_count=full_count,
        rtl_count=rtl_count,
        warnings=warnings,
        server_config=server_config,
    )
