"""Config schema: defaults, per-key validators and the ``Config`` dataclasses (config.md §2)."""

from __future__ import annotations

import re
from collections.abc import Callable
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath, PureWindowsPath

from solouvm.backends.base import SimulatorProfile
from solouvm.config.pkg import PackageUse, Pkg
from solouvm.errors import ConfigError
from solouvm.model import Checks, Waiver
from solouvm.seeds import parse_seeds
from solouvm.units import parse_duration

CHECK_LINTERS = ("verible", "svlint", "verilator")

SVFMT_DEFAULT_ARGS = (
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

# ------------------------------------------------ 默认值（与 config.md §2.2 ~ §2.10 逐项对应）

# None 表示"必填"或"无默认值"；必填键在合并后检查
DEFAULTS: dict[str, object] = {
    "project": None,  # None = 项目根目录名
    "gates": {},
    "simulators": [],
    "default_simulator": None,
    "top": None,  # 必填
    "uvm_test": None,
    "incdirs": [],
    "defines": [],
    "builds": {"default": {}},
    "regress": {
        "seeds": "random:1",
        "jobs": 4,
        "retry": 0,
        "retry_on": ["error"],
        "wave_on_fail": False,
        "max_fail": None,
        "budget": None,
    },
    "run": {"timeout": "20m", "hang": None, "opts": [], "env": {}, "mem_limit": None},
    "checks": {
        "max_uvm_error": 0,
        "max_uvm_fatal": 0,
        "max_uvm_warning": None,
        "fail_regex": [],
        "pass_regex": [],
        "env_fail_regex": None,  # None = 后端的 license_regex
        "sim_errors": True,
        "waivers": [],
    },
    "job": {"pre": "", "post": ""},
    "hooks": {"pre_build": {"trust_no_output": False}},
    "providers": {},
    "provider": "local",
    "check": {
        "enabled": True,
        "reason": "",
        "slang": "slang",
        "slang_args": [],
        "uvm_src": "${UVM_HOME}/src",
        "exclude": [],
        "where": "auto",
        "linters": [],
        "linter_args": {},
        "svlint_config": None,
        "ignore": [],
        "spyglass": {},
    },
    "fmt": {
        "exclude": [],
        "svfmt": {"command": None, "args": list(SVFMT_DEFAULT_ARGS)},
        "ruff": {"command": None, "args": []},
    },
    "case_dirs": [],
    "system_doc": [],
    "triage": {
        "pass_policy": "changed",
        "group_by": "signature",
        "packet_limit": 20000,
        "debug_dir": "docs/debug",
        "weak_signals": True,
    },
    "doc": {"lang": "zh", "out": "docs/cases"},
    "history": {"keep": 50},
    "limits": {"max_jobs": 2000},
    "plugins": [],
    "uvm": {"templates": None},
}

REQUIRED = ("simulators", "top")

BUILD_DEFAULTS: dict[str, object] = {
    "defines": [],
    "incdirs": [],
    "compile_opts": [],
    "run_opts": [],
    "coverage": False,
    "timeout": "2h",
    "reuse": False,
    "incremental": False,
}

# 结果状态（verdict.md §2），retry_on 只能取这些值
RESULT_STATUSES = (
    "pass",
    "xfail",
    "fail",
    "xpass",
    "timeout",
    "killed",
    "incomplete",
    "error",
    "skip",
    "false_pass",
)

# ------------------------------------------------ 校验器：(键路径, 值) -> 规范化后的值

Validator = Callable[[str, object], object]


def invalid(path: str, expected: str, value: object) -> ConfigError:
    return ConfigError(f"{path}: expected {expected}, got {value!r}", code="CFG_INVALID")


def _is_int(value: object) -> bool:
    # bool 是 int 的子类，必须排除
    return isinstance(value, int) and not isinstance(value, bool)


def v_any(path: str, value: object) -> object:
    return value


def v_str(path: str, value: object) -> object:
    if not isinstance(value, str):
        raise invalid(path, "str", value)
    return value


def v_nonempty_str(path: str, value: object) -> object:
    if not isinstance(value, str) or not value.strip():
        raise invalid(path, "non-empty str", value)
    return value


def v_bool(path: str, value: object) -> object:
    if type(value) is not bool:
        raise invalid(path, "bool", value)
    return value


def v_int(minimum: int) -> Validator:
    def check(path: str, value: object) -> object:
        if not _is_int(value) or value < minimum:  # type: ignore[operator]
            raise invalid(path, f"int >= {minimum}", value)
        return value

    return check


def v_optional(inner: Validator, expected: str) -> Validator:
    def check(path: str, value: object) -> object:
        if value is None:
            return None
        try:
            return inner(path, value)
        except ConfigError:
            raise invalid(path, f"{expected} or None", value) from None

    return check


def v_str_list(path: str, value: object) -> object:
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise invalid(path, "list[str]", value)
    return list(value)


def v_str_or_list(path: str, value: object) -> object:
    if isinstance(value, str):
        return value
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise invalid(path, "str or list[str]", value)
    return list(value)


def v_str_dict(path: str, value: object) -> object:
    if not isinstance(value, dict) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise invalid(path, "dict[str, str]", value)
    return dict(value)


def v_choice(*choices: object) -> Validator:
    def check(path: str, value: object) -> object:
        # 用 type 一起比较，避免 0 == False 之类的混淆
        if not any(type(value) is type(c) and value == c for c in choices):
            raise invalid(path, "one of " + ", ".join(repr(c) for c in choices), value)
        return value

    return check


def v_check_linters(path: str, value: object) -> object:
    items = v_str_list(path, value)
    check = v_choice(*CHECK_LINTERS)
    return [check(path, item) for item in items]  # type: ignore[union-attr]


def v_check_ignore_file(path: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise invalid(path, "non-empty project-relative glob", value)
    pattern = PurePosixPath(value.replace("\\", "/"))
    if not pattern.parts or pattern.is_absolute() or PureWindowsPath(value).drive:
        raise invalid(path, "project-relative file glob", value)
    if ".." in pattern.parts:
        raise invalid(path, "project-relative file glob without '..'", value)
    return pattern.as_posix()


def v_spyglass_host(path: str, value: object) -> object:
    if (
        not isinstance(value, str)
        or not value
        or value.startswith("-")
        or re.search(r"[\s\x00]", value)
    ):
        raise invalid(path, "SSH destination such as 'user@host' or an SSH alias", value)
    return value


def v_spyglass_home(path: str, value: object) -> object:
    if not isinstance(value, str) or not value.startswith("/") or re.search(r"[\r\n\x00]", value):
        raise invalid(path, "absolute remote installation directory", value)
    return value


def v_spyglass_goal(path: str, value: object) -> object:
    if not isinstance(value, str) or not re.fullmatch(
        r"[A-Za-z0-9_][A-Za-z0-9_-]*/[A-Za-z0-9_][A-Za-z0-9_-]*", value
    ):
        raise invalid(path, "a two-part goal such as 'lint/lint_rtl'", value)
    return value


def v_spyglass_scope(path: str, value: object) -> object:
    if not isinstance(value, (list, tuple)) or not value:
        raise invalid(path, "non-empty list of project-relative globs", value)
    return [v_check_ignore_file(f"{path}[{index}]", item) for index, item in enumerate(value)]


def v_spyglass_args(path: str, value: object) -> object:
    args = v_str_list(path, value)
    for arg in args:  # type: ignore[union-attr]
        if re.search(r"[\r\n\x00]", arg) or arg.split("=", 1)[0] in {"-project", "-goal", "-batch"}:
            raise invalid(
                path, "arguments without -project, -goal, -batch or control characters", value
            )
    return args


def v_spyglass_top(path: str, value: object) -> object:
    if value is not None and (
        not isinstance(value, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9$]*", value)
    ):
        raise invalid(path, "SystemVerilog identifier or None", value)
    return value


def v_check_ignore(path: str, value: object) -> object:
    if not isinstance(value, (list, tuple)):
        raise invalid(path, "list of check.ignore entries", value)
    required = {
        "linter": v_choice(*CHECK_LINTERS, "spyglass"),
        "reason": v_nonempty_str,
    }
    validators = {
        **required,
        "file": v_check_ignore_file,
        "rule": v_nonempty_str,
        "line": v_int(1),
        "message": v_nonempty_str,
    }
    entries = []
    for index, entry in enumerate(value):
        item_path = f"{path}[{index}]"
        if not isinstance(entry, dict):
            raise invalid(item_path, "dict", entry)
        for key in required.keys() - entry.keys():
            raise ConfigError(f"{item_path}.{key}: required", code="CFG_INVALID")
        for key in entry.keys() - validators.keys():
            raise ConfigError(f"{item_path}: unknown field {key!r}", code="CFG_UNKNOWN_KEY")
        if "file" not in entry and "message" not in entry:
            raise ConfigError(
                f"{item_path}: one of 'file' or 'message' is required", code="CFG_INVALID"
            )
        entries.append(
            {key: validators[key](f"{item_path}.{key}", item) for key, item in entry.items()}
        )
    return entries


def v_duration(path: str, value: object) -> object:
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise invalid(path, "duration such as '30m' or seconds", value)
    try:
        parse_duration(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{path}: {exc}", code="CFG_INVALID") from None
    return value


def v_seeds(path: str, value: object) -> object:
    if not isinstance(value, (str, list)):
        raise invalid(path, "list[int] or str like '1-5,42' / 'random:N'", value)
    try:
        parse_seeds(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{path}: {exc}", code="CFG_INVALID") from None
    return list(value) if isinstance(value, list) else value


def v_regex_list(path: str, value: object) -> object:
    # 正则能否编译交给 Checks 校验；这里只看形状
    return v_str_list(path, value)


def v_status_list(path: str, value: object) -> object:
    items = v_str_list(path, value)
    check = v_choice(*RESULT_STATUSES)
    return [check(path, item) for item in items]  # type: ignore[union-attr]


def v_waivers(path: str, value: object) -> object:
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, Waiver) for v in value):
        raise invalid(path, "list[Waiver]", value)
    return list(value)


# ---------------------------------------------------------------- 键规格树
# dict = 嵌套键（未知键报 CFG_UNKNOWN_KEY）；"*" = 任意名字（builds、providers）；函数 = 叶子

ANY_KEY = "*"

BUILD_SPEC: dict[str, object] = {
    "defines": v_str_list,
    "incdirs": v_str_list,
    "compile_opts": v_str_list,
    "run_opts": v_str_list,
    "coverage": v_bool,
    "timeout": v_duration,
    "reuse": v_bool,
    "incremental": v_bool,
}

PROVIDER_SPEC: dict[str, object] = {
    "transport": {
        "kind": v_choice("local", "ssh"),
        "host": v_str,
        "workdir": v_str,
        "ssh_opts": v_str_or_list,
    },
    "launcher": {
        "kind": v_choice("make", "lsf"),
        "queue": v_str,
        "resources": v_str,
        "extra": v_str_list,
    },
    "sync": {
        "kind": v_choice("none", "rsync", "git"),
        "exclude": v_str_list,
        "delete": v_bool,
        "remote": v_str,
        "branch": v_str,
    },
    "setup": v_str,
}

GATE_NAME = re.compile(r"[a-z][a-z0-9_-]{0,31}")
GATE_SPEC = {
    "compare_mode": v_choice("status", "judged"),
    "baseline": v_optional(v_str, "str"),
    "on_missing_baseline": v_choice("error", "fail", "warn"),
    "max_unverified_build_reuse": v_optional(v_int(0), "int >= 0"),
    "max_new_design_fail": v_int(0),
    "max_unbaselined_design_fail": v_int(0),
    **dict.fromkeys(
        (
            "max_incomplete",
            "max_env_fail",
            "max_new_incomplete",
            "max_new_env_fail",
            "max_missing_baseline_jobs",
            "max_xfail",
        ),
        v_optional(v_int(0), "int >= 0"),
    ),
}

SPEC: dict[str, object] = {
    "pkgs": v_any,
    "use": v_any,
    "project": v_optional(v_nonempty_str, "non-empty str"),
    "gates": {ANY_KEY: GATE_SPEC},
    "simulators": v_any,
    "default_simulator": v_optional(v_nonempty_str, "non-empty str"),
    "top": v_optional(v_nonempty_str, "non-empty str"),
    "uvm_test": v_optional(v_nonempty_str, "non-empty str"),
    "incdirs": v_str_list,
    "defines": v_str_list,
    "builds": {ANY_KEY: BUILD_SPEC},
    "regress": {
        "seeds": v_seeds,
        "jobs": v_int(1),
        "retry": v_int(0),
        "retry_on": v_status_list,
        "wave_on_fail": v_choice(False, "per_signature", "all"),
        "max_fail": v_optional(v_int(1), "int >= 1"),
        "budget": v_optional(v_duration, "duration"),
    },
    "run": {
        "timeout": v_duration,
        "hang": v_optional(v_duration, "duration"),
        "opts": v_str_list,
        "env": v_str_dict,
        "mem_limit": v_optional(v_nonempty_str, "non-empty str"),
    },
    "checks": {
        "max_uvm_error": v_int(0),
        "max_uvm_fatal": v_int(0),
        "max_uvm_warning": v_optional(v_int(0), "int >= 0"),
        "fail_regex": v_regex_list,
        "pass_regex": v_regex_list,
        "env_fail_regex": v_optional(v_regex_list, "list[str]"),
        "sim_errors": v_bool,
        "waivers": v_waivers,
    },
    "job": {"pre": v_str, "post": v_str},
    "hooks": {"pre_build": {"trust_no_output": v_bool}},
    "providers": {ANY_KEY: PROVIDER_SPEC},
    "provider": v_nonempty_str,
    "check": {
        "enabled": v_bool,
        "reason": v_str,
        "slang": v_nonempty_str,
        "slang_args": v_str_list,
        "uvm_src": v_str,
        "exclude": v_str_list,
        "where": v_choice("local", "remote", "auto"),
        "linters": v_check_linters,
        "linter_args": dict.fromkeys(CHECK_LINTERS, v_str_list),
        "svlint_config": v_optional(v_nonempty_str, "non-empty str"),
        "ignore": v_check_ignore,
        "spyglass": {
            "enabled": v_bool,
            "host": v_spyglass_host,
            "home": v_spyglass_home,
            "goal": v_spyglass_goal,
            "scope": v_spyglass_scope,
            "args": v_spyglass_args,
            "top": v_spyglass_top,
            "timeout_s": v_int(1),
        },
    },
    "fmt": {
        "exclude": v_str_list,
        "svfmt": {
            "command": v_optional(v_nonempty_str, "non-empty str"),
            "args": v_optional(v_str_list, "list[str]"),
        },
        "ruff": {"command": v_optional(v_nonempty_str, "non-empty str"), "args": v_str_list},
    },
    "case_dirs": v_str_list,
    "system_doc": v_str_list,
    "triage": {
        "pass_policy": v_choice("none", "changed", "all"),
        "group_by": v_choice("signature", "case", "job"),
        "packet_limit": v_int(1),
        "debug_dir": v_nonempty_str,
        "weak_signals": v_bool,
    },
    "doc": {"lang": v_nonempty_str, "out": v_nonempty_str},
    "history": {"keep": v_int(1)},
    "limits": {"max_jobs": v_int(1)},
    "plugins": v_str_list,
    "uvm": {"templates": v_optional(v_nonempty_str, "non-empty str")},
}

# ------------------------------------------------ 子结构（字段与 config.md §2.3 ~ §2.10 一一对应）


@dataclass
class BuildConfig:
    defines: list[str] = field(default_factory=list)
    incdirs: list[str] = field(default_factory=list)
    compile_opts: list[str] = field(default_factory=list)
    run_opts: list[str] = field(default_factory=list)
    coverage: bool = False
    timeout: str | int = "2h"
    reuse: bool = False
    incremental: bool = False

    @property
    def reuse_enabled(self) -> bool:
        return self.reuse or self.incremental


@dataclass
class RegressConfig:
    seeds: list[int] | str = "random:1"
    jobs: int = 4
    retry: int = 0
    retry_on: list[str] = field(default_factory=lambda: ["error"])
    wave_on_fail: bool | str = False
    max_fail: int | None = None
    budget: str | int | None = None


@dataclass
class RunConfig:
    timeout: str | int = "20m"
    hang: str | int | None = None
    opts: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    mem_limit: str | None = None


@dataclass
class JobHooks:
    pre: str = ""
    post: str = ""


@dataclass
class PreBuildHookConfig:
    trust_no_output: bool = False


@dataclass
class HooksConfig:
    pre_build: PreBuildHookConfig = field(default_factory=PreBuildHookConfig)


@dataclass
class TransportConfig:
    kind: str = "local"
    host: str | None = None
    workdir: str | None = None
    ssh_opts: list[str] | str = field(default_factory=list)
    options: dict[str, object] = field(default_factory=dict)


@dataclass
class LauncherConfig:
    kind: str = "make"
    queue: str | None = None
    resources: str | None = None
    extra: list[str] = field(default_factory=list)
    options: dict[str, object] = field(default_factory=dict)


@dataclass
class SyncConfig:
    kind: str = "none"
    exclude: list[str] = field(default_factory=list)
    delete: bool = False
    remote: str | None = None
    branch: str | None = None
    options: dict[str, object] = field(default_factory=dict)


@dataclass
class ProviderConfig:
    name: str
    transport: TransportConfig = field(default_factory=TransportConfig)
    launcher: LauncherConfig = field(default_factory=LauncherConfig)
    sync: SyncConfig = field(default_factory=SyncConfig)
    setup: str = ""


@dataclass
class SpyGlassConfig:
    enabled: bool = False
    host: str = "zhangwwpeng@192.168.3.25"
    home: str = "/data/eda_tools/synopsys/spyglass/X-2025.06-SP1/SPYGLASS_HOME"
    goal: str = "lint/lint_rtl"
    scope: list[str] = field(default_factory=lambda: ["rtl/**"])
    args: list[str] = field(default_factory=list)
    top: str | None = None
    timeout_s: int = 300


@dataclass
class CheckConfig:
    slang: str = "slang"
    slang_args: list[str] = field(default_factory=list)
    uvm_src: str = "${UVM_HOME}/src"
    exclude: list[str] = field(default_factory=list)
    where: str = "auto"
    enabled: bool = True
    reason: str = ""
    linters: list[str] = field(default_factory=list)
    linter_args: dict[str, list[str]] = field(default_factory=dict)
    svlint_config: str | None = None
    ignore: list[dict] = field(default_factory=list)
    spyglass: SpyGlassConfig = field(default_factory=SpyGlassConfig)


@dataclass
class FormatterConfig:
    command: str | None = None
    args: list[str] = field(default_factory=list)


@dataclass
class FmtConfig:
    exclude: list[str] = field(default_factory=list)
    svfmt: FormatterConfig = field(
        default_factory=lambda: FormatterConfig(args=list(SVFMT_DEFAULT_ARGS))
    )
    ruff: FormatterConfig = field(default_factory=FormatterConfig)

    def __post_init__(self) -> None:
        if isinstance(self.svfmt, dict):
            values = self.svfmt
            args = values.get("args")
            self.svfmt = FormatterConfig(
                command=values.get("command"),
                args=list(SVFMT_DEFAULT_ARGS) if args is None else args,
            )
        if isinstance(self.ruff, dict):
            self.ruff = FormatterConfig(**self.ruff)


@dataclass
class TriageConfig:
    pass_policy: str = "changed"
    group_by: str = "signature"
    packet_limit: int = 20000
    debug_dir: str = "docs/debug"
    weak_signals: bool = True


@dataclass
class DocConfig:
    lang: str = "zh"
    out: str = "docs/cases"


@dataclass
class GateConfig:
    compare_mode: str = "status"
    baseline: str | None = None
    on_missing_baseline: str = "error"
    max_new_design_fail: int = 0
    max_unbaselined_design_fail: int = 0
    max_incomplete: int | None = None
    max_env_fail: int | None = None
    max_new_incomplete: int | None = None
    max_new_env_fail: int | None = None
    max_missing_baseline_jobs: int | None = None
    max_xfail: int | None = None
    max_unverified_build_reuse: int | None = None


@dataclass
class HistoryConfig:
    keep: int = 50


@dataclass
class LimitsConfig:
    max_jobs: int = 2000


@dataclass
class UvmConfig:
    templates: str | None = None


@dataclass
class PackageConfig:
    name: str
    git: str | None = None
    ref: str | None = None
    path: str | None = None
    subdir: str | None = None
    priority: int | None = None


SIMULATOR_SETTINGS = ("top", "defines", "incdirs", "builds", "run", "checks", "check")
_PKG_COMMIT = re.compile(r"\{pkg_commit:([^{}]*)\}")
_OPTION_PKG_COMMIT = re.compile(r"\{\{|\}\}|" + _PKG_COMMIT.pattern)


@dataclass
class SimulatorSettings:
    packages: dict[str, PackageConfig]
    top: str
    defines: list[str]
    incdirs: list[str]
    builds: dict[str, BuildConfig]
    run: RunConfig
    checks: Checks
    check: CheckConfig = field(default_factory=CheckConfig)

    def resolve_commits(self, lookup: Callable[[str], str], *, path: str) -> dict[str, object]:
        commits: dict[str, str] = {}

        def expand(
            value: str | None,
            field_name: str,
            pattern: re.Pattern[str] = _PKG_COMMIT,
        ) -> str | None:
            if value is None:
                return None

            def substitute(match: re.Match[str]) -> str:
                name = match[1]
                if name is None:
                    return match[0]
                if name not in self.packages:
                    raise ConfigError(
                        f"{path}.{field_name}: unknown package {name!r} in pkg_commit"
                    )
                if name not in commits:
                    commits[name] = lookup(name)
                return commits[name]

            return pattern.sub(substitute, value)

        defines = list(dict.fromkeys(expand(item, "defines") for item in self.defines))
        opts = [expand(item, "run.opts", _OPTION_PKG_COMMIT) for item in self.run.opts]
        regexes = {
            name: tuple(expand(item, f"checks.{name}") for item in values)
            for name in ("fail_regex", "pass_regex", "env_fail_regex")
            if (values := getattr(self.checks, name)) is not None
        }
        waivers = [
            {
                name: expand(getattr(waiver, name), f"checks.waivers.{name}")
                for name in ("id", "regex", "reason")
            }
            for waiver in self.checks.waivers
        ]
        if not commits:
            return {}
        try:
            checks = replace(
                self.checks,
                **regexes,
                waivers=tuple(
                    replace(waiver, **values)
                    for waiver, values in zip(self.checks.waivers, waivers, strict=True)
                ),
            )
        except ConfigError as exc:
            raise ConfigError(f"{path}.checks: {exc.message}") from None
        return {"defines": defines, "run": replace(self.run, opts=opts), "checks": checks}


@dataclass
class Config:
    root: Path
    project: str
    simulators: dict[str, SimulatorProfile]
    default_simulator: str
    active_simulator: str
    top: str
    uvm_test: str | None
    incdirs: list[str]
    defines: list[str]
    builds: dict[str, BuildConfig]
    regress: RegressConfig
    run: RunConfig
    checks: Checks
    job: JobHooks
    providers: dict[str, ProviderConfig]
    provider: str
    check: CheckConfig
    case_dirs: list[str]
    system_doc: list[str]
    triage: TriageConfig
    doc: DocConfig
    history: HistoryConfig
    limits: LimitsConfig
    plugins: list[str]
    uvm: UvmConfig
    packages: dict[str, PackageConfig] = field(default_factory=dict)
    sources: dict[str, str] = field(default_factory=dict)  # 键路径 -> default|conf|local|cli
    provider_override: str | None = None
    _sim_settings: dict[str, SimulatorSettings] = field(
        default_factory=dict, repr=False, compare=False
    )
    pkgs: dict[str, Pkg] | None = None
    implicit_project: bool = False
    _pkg_uses: dict[str, tuple[PackageUse, ...]] = field(default_factory=dict, repr=False)
    gates: dict[str, GateConfig] = field(default_factory=dict)
    hooks: HooksConfig = field(default_factory=HooksConfig)
    fmt: FmtConfig = field(default_factory=FmtConfig)

    @property
    def pkg_use(self) -> tuple[PackageUse, ...]:
        return self._pkg_uses.get(self.active_simulator, ())

    @property
    def profile(self) -> SimulatorProfile:
        return self.simulators[self.active_simulator]

    @property
    def effective_provider(self) -> str:
        return self.provider_override or self.profile.provider or self.provider

    def _require_simulator(self, name: str) -> None:
        if name not in self.simulators:
            known = ", ".join(sorted(self.simulators))
            raise ConfigError(f"unknown simulator {name!r}; declared simulators: {known}")

    def for_simulator(self, name: str) -> Config:
        self._require_simulator(name)
        settings = self._sim_settings.get(name)
        if settings is None:
            return replace(self, active_simulator=name)
        view = replace(self, active_simulator=name, **vars(deepcopy(settings)))
        return view.refresh_package_commits()

    def refresh_package_commits(self) -> Config:
        from solouvm.packages import package_head

        settings = self._sim_settings.get(self.active_simulator)
        if settings is None:
            return self
        changes = settings.resolve_commits(
            lambda name: package_head(self.root, self.packages[name]) or "absent",
            path=f"simulator {self.active_simulator!r}",
        )
        return replace(self, **changes) if changes else self

    def select_simulator(self, name: str) -> SimulatorProfile:
        view = self.for_simulator(name)
        self.active_simulator = name
        self.packages = view.packages
        for field_name in SIMULATOR_SETTINGS:
            setattr(self, field_name, getattr(view, field_name))
        return self.profile
