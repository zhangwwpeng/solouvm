"""Simulator backends: built-in registry and lookup (config.md §2.7)."""

from __future__ import annotations

import re
import shlex
from collections.abc import Collection, Mapping
from dataclasses import replace
from types import MappingProxyType

from solouvm.backends.base import (
    REQUIRED_FIELDS,
    Backend,
    SimulatorProfile,
    override_keys,
    resolve_backend,
)
from solouvm.backends.fake import FAKE, fake_sim_source
from solouvm.backends.questa import QUESTA
from solouvm.backends.vcs import VCS
from solouvm.backends.verilator import VERILATOR
from solouvm.backends.xezim import XEZIM
from solouvm.backends.xrun import XRUN
from solouvm.errors import ConfigError

__all__ = [
    "BACKENDS",
    "EXTRA_SIM_KEYS",
    "REQUIRED_FIELDS",
    "Backend",
    "fake_sim_source",
    "get_backend",
    "resolve_sim_backend",
]

# 加后端就是加一项，不用改任何 if/elif
BACKENDS: dict[str, Backend] = {
    backend.name: replace(backend, builtin=backend.name)
    for backend in (VCS, XRUN, QUESTA, XEZIM, VERILATOR, FAKE)
}

EXTRA_SIM_KEYS: frozenset[str] = frozenset({"cov_merge", "cov_report", "wave_export"})
SIMULATOR_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")
_REGEX_LIST_FIELDS = ("error_regex", "license_regex")
_BUILD_FIELDS = frozenset(
    {
        "root",
        "filelist",
        "filelist_rtl",
        "filelist_tb",
        "filelist_top",
        "top",
        "build_dir",
        "simv",
        "simv_name",
        "ntb_opts",
    }
)
_RUN_FIELDS = _BUILD_FIELDS | {"seed", "job_dir", "job_id", "case", "uvm_test"}
ABS_PATH_FIELDS = frozenset(
    {
        "root",
        "filelist",
        "filelist_rtl",
        "filelist_tb",
        "filelist_top",
        "build_dir",
        "simv",
        "job_dir",
        "check_dir",
        "fake_top",
    }
)
ABS_REFERENCE = r"abs:[^{}]*"
TEMPLATE_PLACEHOLDER_RE = re.compile(rf"(?<!\$)\{{({ABS_REFERENCE}|\w+)\}}")


def with_absolute_fields(fields: frozenset[str]) -> frozenset[str]:
    return fields | {f"abs:{name}" for name in fields & ABS_PATH_FIELDS}


def invalid_absolute_field(name: str, fields: Collection[str], *, where: str) -> ConfigError:
    available = sorted(ABS_PATH_FIELDS.intersection(fields))
    choices = ", ".join(f"{{abs:{field}}}" for field in available)
    hint = (
        f"available absolute placeholders: {choices}"
        if available
        else "this field does not support absolute placeholders"
    )
    return ConfigError(
        f"{where}: unknown, non-path or out-of-scope placeholder {{{name}}}",
        hint=hint,
    )


_TEMPLATE_FIELDS = {
    key: with_absolute_fields(frozenset(fields))
    for key, fields in {
        "build": _BUILD_FIELDS,
        "cov_build": _BUILD_FIELDS,
        "run": _RUN_FIELDS,
        "seed": _RUN_FIELDS,
        "wave": _RUN_FIELDS,
        "cov_run": _RUN_FIELDS,
        "compile_only": _BUILD_FIELDS | {"check_dir", "fake_top"},
        "version": {"root"},
        "cov_merge": {"out_dir", "merged_dir", "run_id", "top", "dbs"},
        "cov_report": {"merged_dir", "merged_db", "report_dir", "out_dir", "run_id", "top"},
        "wave_export": {"wave", "wave_file", "out", "vcd", "signals", "from", "to"},
    }.items()
}


def get_backend(name: str, overrides: Mapping[str, object] | None = None) -> Backend:
    """Return backend ``name`` with ``sim`` overrides applied (built-in table never changes).

    Raises ``ConfigError(CFG_INVALID)`` for unknown keys, bad value types, or an unknown
    simulator whose overrides lack a required field.
    """
    return resolve_backend(name, BACKENDS, overrides)


def resolve_sim_backend(name: str, sim: Mapping[str, object] | None = None) -> Backend:
    """Resolve a simulator template and validate its overrides and extra commands."""
    if not sim:
        return get_backend(name)
    overrides: dict[str, object] = {}
    for key, value in sim.items():
        if key in EXTRA_SIM_KEYS:
            if value is None:
                continue
            if isinstance(value, str):
                if not value.strip():
                    raise ConfigError(f"sim.{key} cannot be empty", code="CFG_INVALID")
                continue
            if (
                isinstance(value, (list, tuple))
                and value
                and all(isinstance(v, str) for v in value)
            ):
                continue
            raise ConfigError(
                f"sim.{key} must be a non-empty string or list of strings, got {value!r}",
                code="CFG_INVALID",
            )
        if (
            isinstance(value, list)
            and key not in _REGEX_LIST_FIELDS
            and key != "ntb_opts"
            and all(isinstance(v, str) for v in value)
        ):
            overrides[key] = shlex.join(value)
        else:
            overrides[key] = value
    return get_backend(name, overrides)


def combine_setup(provider_setup: str, sim_setup: str) -> str:
    return " && ".join(part for part in (provider_setup.strip(), sim_setup.strip()) if part)


def resolve_sim_profile(
    entry: Mapping[str, object], *, path: str = "simulators"
) -> SimulatorProfile:
    name = entry.get("name")
    if not isinstance(name, str) or not SIMULATOR_NAME.fullmatch(name):
        raise ConfigError(f"{path}.name: expected a name matching {SIMULATOR_NAME.pattern}")
    path = f"{path} ({name})"
    unknown = set(entry) - {"name", "builtin", "overrides", "setup", "provider"}
    if unknown:
        raise ConfigError(f"{path}: unknown field(s) {', '.join(sorted(map(str, unknown)))}")
    builtin = entry.get("builtin")
    if "builtin" in entry and (not isinstance(builtin, str) or builtin not in BACKENDS):
        raise ConfigError(f"{path}.builtin: unknown built-in simulator {builtin!r}")
    if builtin is None and name in BACKENDS:
        raise ConfigError(f"{path}.builtin: required when name matches a built-in simulator")
    setup = entry.get("setup", "")
    if not isinstance(setup, str):
        raise ConfigError(f"{path}.setup: expected a string")
    provider = entry.get("provider")
    if "provider" in entry and (not isinstance(provider, str) or not provider):
        raise ConfigError(f"{path}.provider: expected a non-empty string")
    overrides = entry.get("overrides", {})
    if not isinstance(overrides, dict):
        raise ConfigError(f"{path}.overrides: expected a dict")
    allowed = override_keys() | EXTRA_SIM_KEYS
    for key in overrides:
        if key not in allowed:
            choices = sorted(allowed)
            raise ConfigError(
                f"{path}.overrides.{key}: unknown key; valid keys: {', '.join(choices)}"
            )
    try:
        backend = resolve_sim_backend(builtin or name, overrides)
    except ConfigError as exc:
        raise ConfigError(f"{path}.overrides: {exc.message}", hint=exc.hint) from None
    extras = {
        key: tuple(value) if isinstance(value, list) else value
        for key, value in overrides.items()
        if key in EXTRA_SIM_KEYS
    }
    for key, fields in _TEMPLATE_FIELDS.items():
        template = extras.get(key) if key in EXTRA_SIM_KEYS else getattr(backend, key)
        if not template:
            continue
        try:
            tokens = shlex.split(template) if isinstance(template, str) else template
        except ValueError as exc:
            raise ConfigError(f"{path}.overrides.{key}: {exc}") from None
        for token in tokens:
            for placeholder in TEMPLATE_PLACEHOLDER_RE.findall(token):
                if placeholder not in fields:
                    where = f"{path}.overrides.{key}"
                    if placeholder.startswith("abs:"):
                        raise invalid_absolute_field(placeholder, fields, where=where)
                    raise ConfigError(f"{where}: unknown placeholder {{{placeholder}}}")
    return SimulatorProfile(
        name,
        builtin,
        replace(backend, name=name, setup=setup),
        setup,
        provider,
        MappingProxyType(extras),
    )
