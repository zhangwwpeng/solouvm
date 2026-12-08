"""Validate and expand placeholders in simulator argument lists."""

from __future__ import annotations

import posixpath
import re
from collections.abc import Collection, Iterator, Mapping, Sequence
from typing import TYPE_CHECKING

from solouvm.backends import (
    _BUILD_FIELDS,
    _RUN_FIELDS,
    ABS_PATH_FIELDS,
    ABS_REFERENCE,
    invalid_absolute_field,
    with_absolute_fields,
)
from solouvm.errors import ConfigError, InfraError
from solouvm.gen.shell import relpath

if TYPE_CHECKING:
    from solouvm.backends.base import Backend
    from solouvm.config.schema import Config
    from solouvm.providers.base import Provider

BUILD_FIELDS = with_absolute_fields(_BUILD_FIELDS)
RUN_FIELDS = with_absolute_fields(_RUN_FIELDS)

_TOKEN_RE = re.compile(rf"\$\{{|(?<!\$)\{{\{{|\}}\}}|(?<!\$)\{{({ABS_REFERENCE}|[A-Za-z_]\w*)\}}")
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
    if name.startswith("abs:"):
        base = name.removeprefix("abs:")
        if base not in ABS_PATH_FIELDS or base not in fields:
            raise invalid_absolute_field(name, fields, where=f"{where}[{index}]")
        return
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


def has_absolute_options(options: Sequence[str]) -> bool:
    return any(
        (token[1] or "").startswith("abs:")
        for option in options
        for token in _option_tokens(option)
    )


def _missing_absolute_root(where: str) -> ConfigError:
    return ConfigError(
        f"{where}: could not determine the B project root for {{abs:NAME}}",
        hint="verify the B project root and run solouvm gen again",
    )


def require_absolute_root(b_root: str | None, *, where: str) -> str:
    if b_root is None or not posixpath.isabs(b_root):
        raise _missing_absolute_root(where)
    return b_root


def probe_absolute_root(
    config: Config, provider: Provider, *, where: str, timeout: float | None = None
) -> str:
    from solouvm.pipeline import _b_root

    try:
        return require_absolute_root(_b_root(config, provider, timeout=timeout), where=where)
    except (InfraError, OSError) as exc:
        raise _missing_absolute_root(where) from exc


def expand_absolute(
    name: str,
    values: Mapping[str, str],
    *,
    b_root: str | None,
    run_dir: str,
    where: str,
) -> str:
    base = name.removeprefix("abs:")
    if base not in ABS_PATH_FIELDS or base not in values:
        raise invalid_absolute_field(name, values, where=where)
    root = require_absolute_root(b_root, where=f"{where} {{{name}}}")
    return posixpath.normpath(posixpath.join(root, run_dir, values[base])) if values[base] else ""


def expand_options(
    options: Sequence[str],
    values: Mapping[str, str],
    *,
    where: str,
    b_root: str | None = None,
    run_dir: str = ".",
) -> list[str]:
    expanded = []
    for index, option in enumerate(options):
        parts: list[str] = []
        end = 0
        for token in _option_tokens(option):
            parts.append(option[end : token.start()])
            name = token[1]
            if name is None:
                parts.append(token[0][0])
            elif name.startswith("abs:"):
                parts.append(
                    expand_absolute(
                        name,
                        values,
                        b_root=b_root,
                        run_dir=run_dir,
                        where=f"{where}[{index}]",
                    )
                )
            else:
                _require_field(name, values, where=where, index=index)
                parts.append(values[name])
            end = token.end()
        parts.append(option[end:])
        expanded.append("".join(parts))
    return expanded


def build_placeholders(
    *,
    rel_build_dir: str,
    run_dir: str,
    config: Config,
    backend: Backend,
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
