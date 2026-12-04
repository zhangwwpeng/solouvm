"""Validate and expand placeholders in simulator argument lists."""

from __future__ import annotations

import re
from collections.abc import Collection, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING

from solouvm.errors import ConfigError
from solouvm.gen.shell import relpath

if TYPE_CHECKING:
    from solouvm.backends.base import Backend
    from solouvm.config.schema import Config

BUILD_FIELDS = frozenset(
    {"root", "filelist", "filelist_rtl", "filelist_tb", "filelist_top",
     "top", "build_dir", "simv", "simv_name", "ntb_opts"}
)
RUN_FIELDS = BUILD_FIELDS | {"seed", "job_dir", "job_id", "case", "uvm_test"}

_TOKEN_RE = re.compile(r"\$\{|(?<!\$)\{\{|\}\}|(?<!\$)\{([A-Za-z_]\w*)\}")
_BRACE_RE = re.compile(r"[{}]")


def _option_tokens(option: str) -> Iterator[re.Match[str]]:
    end = 0
    while match := _TOKEN_RE.search(option, end):
        end = match.end()
        if match[0] != "${":
            yield match
            continue
        depth = 1
        for brace in _BRACE_RE.finditer(option, end):
            depth += 1 if brace[0] == "{" else -1
            if depth == 0:
                end = brace.end()
                break
        else:
            return


def _require_field(name: str, fields: Collection[str], *, where: str, index: int) -> None:
    if name not in fields:
        raise ConfigError(
            f"{where}[{index}]: unknown or out-of-scope placeholder {{{name}}}",
            code="CFG_INVALID",
            hint=f"use '{{{{{name}}}}}' for a literal brace",
        )


def validate_options(options: Sequence[str], fields: Collection[str], *, where: str) -> None:
    for index, option in enumerate(options):
        for token in _option_tokens(option):
            if (name := token[1]) is not None:
                _require_field(name, fields, where=where, index=index)


def expand_options(
    options: Sequence[str], values: Mapping[str, str], *, where: str,
) -> list[str]:
    expanded = []
    for index, option in enumerate(options):
        parts: list[str] = []
        end = 0
        for token in _option_tokens(option):
            parts.append(option[end:token.start()])
            name = token[1]
            if name is None:
                parts.append(token[0][0])
            else:
                _require_field(name, values, where=where, index=index)
                parts.append(values[name])
            end = token.end()
        parts.append(option[end:])
        expanded.append("".join(parts))
    return expanded


def build_placeholders(
    *, rel_build_dir: str, run_dir: str, config: Config, backend: Backend,
) -> dict[str, str]:
    return {
        "root": relpath(".", run_dir),
        "filelist": relpath(f"{rel_build_dir}/filelist.f", run_dir),
        "filelist_rtl": relpath(f"{rel_build_dir}/filelist.rtl.f", run_dir),
        "filelist_tb": relpath(f"{rel_build_dir}/filelist.tb.f", run_dir),
        "filelist_top": relpath(f"{rel_build_dir}/filelist.top.f", run_dir),
        "top": config.top,
        "build_dir": relpath(rel_build_dir, run_dir),
        "simv": relpath(f"{rel_build_dir}/{backend.simv}", run_dir),
        "simv_name": backend.simv,
        "ntb_opts": backend.ntb_opts,
    }
