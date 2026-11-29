"""Find, run, validate and merge ``solouvm.conf.py`` / ``solouvm.local.py`` (config.md §1-§3)."""

from __future__ import annotations

import contextlib
import os
import re
import runpy
import shlex
import sys
import traceback
from collections.abc import Callable
from difflib import get_close_matches
from pathlib import Path

from solouvm import runtime
from solouvm.backends import SIMULATOR_NAME, resolve_sim_profile
from solouvm.config.pkg import build_pkgs, use, validate_uses
from solouvm.config.schema import (
    ANY_KEY,
    BUILD_DEFAULTS,
    DEFAULTS,
    PROVIDER_SPEC,
    REQUIRED,
    SIMULATOR_SETTINGS,
    SPEC,
    BuildConfig,
    CheckConfig,
    Config,
    DocConfig,
    HistoryConfig,
    JobHooks,
    LauncherConfig,
    LimitsConfig,
    PackageConfig,
    ProviderConfig,
    RegressConfig,
    RootDirConfig,
    RunConfig,
    SimulatorSettings,
    SyncConfig,
    TransportConfig,
    TriageConfig,
    UvmConfig,
    invalid,
    resolve_rootdir_path,
    v_any_int,
    v_choice,
    v_nonempty_str,
    v_optional,
    v_str_list,
)
from solouvm.errors import ConfigError
from solouvm.model import Checks
from solouvm.providers.base import (
    BUILTIN_LAUNCHER_KINDS,
    BUILTIN_SYNC_KINDS,
    BUILTIN_TRANSPORT_KINDS,
    ProviderRegistry,
    build_scoped_registry,
)

CONF_NAME = "solouvm.conf.py"
LOCAL_NAME = "solouvm.local.py"
SHADOW_NAME = "solouvm.py"

_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")

# ${VAR:-默认值}、${VAR}、$VAR
_ENV_RE = re.compile(r"\$\{(?P<braced>\w+)(?::-(?P<default>[^}]*))?\}|\$(?P<bare>[A-Za-z_]\w*)")


# ---------------------------------------------------------------- 公共函数


def find_config(start: Path, *, search_parents: bool = True) -> Path:
    """Return the config file for ``start``.

    ``start`` may be the config file itself or a directory; for a directory the search
    walks up to ``/`` unless ``search_parents`` is False (``-c DIR``).
    """
    start = Path(start).expanduser().absolute()
    if start.is_file():
        return start
    if not start.is_dir():
        raise ConfigError(f"config path {str(start)!r} does not exist", code="CFG_NOT_FOUND")
    candidates = [start, *start.parents] if search_parents else [start]
    for directory in candidates:
        candidate = directory / CONF_NAME
        if candidate.is_file():
            return candidate
    where = f"{start} or any parent directory" if search_parents else str(start)
    raise ConfigError(
        f"{CONF_NAME} not found in {where}",
        code="CFG_NOT_FOUND",
        hint="run 'solouvm init' to create one, or pass -c PATH",
    )


def deep_merge(base: dict, override: dict) -> dict:
    """Merge ``override`` onto ``base``: dicts recurse, lists and scalars replace.

    Returns a new dict; neither input is modified and no list/dict is shared with them.
    """
    out = {key: _copy(value) for key, value in base.items()}
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = deep_merge(out[key], value)
        else:
            out[key] = _copy(value)
    return out


def expand_env(value: str) -> str:
    """Expand ``${VAR}`` / ``${VAR:-default}`` / ``$VAR`` with the A-side environment.

    Only for values used on A (config.md §2.11). ``:-`` uses the default when VAR is unset
    or empty; an unset VAR without default raises ``CFG_INVALID``.
    """

    def repl(match: re.Match[str]) -> str:
        name = match.group("braced") or match.group("bare")
        current = os.environ.get(name)
        default = match.group("default")
        if default is not None:
            return current or default
        if current is None:
            raise ConfigError(
                f"environment variable {name!r} is not set (in {value!r})",
                code="CFG_INVALID",
                hint=f"set {name} or write ${{{name}:-default}}",
            )
        return current

    return _ENV_RE.sub(repl, value)


_DEFAULT_SECTION_KINDS: dict[str, str] = {
    "transport": "local",
    "launcher": "make",
    "sync": "none",
}
_BUILTIN_SECTION_KINDS: dict[str, frozenset[str]] = {
    "transport": BUILTIN_TRANSPORT_KINDS,
    "launcher": BUILTIN_LAUNCHER_KINDS,
    "sync": BUILTIN_SYNC_KINDS,
}


def _collect_plugins_and_kinds(
    layers: list[tuple[str, dict, Path | None]],
    root: Path,
) -> tuple[ProviderRegistry, dict[tuple[str, str], object]]:
    """Load effective plugins and collect final provider section kinds across raw layers."""
    raw_plugins: list[str] = list(DEFAULTS["plugins"])  # type: ignore[arg-type]
    plugins_file: Path | None = layers[0][2] if layers else None
    effective_kinds: dict[tuple[str, str], object] = {}

    for _label, data, file in layers:
        if "plugins" in data:
            raw_plugins = _with_file(file, v_str_list, "plugins", data["plugins"])
            plugins_file = file
        raw_providers = data.get("providers")
        if isinstance(raw_providers, dict):
            for pname, pval in raw_providers.items():
                if not isinstance(pname, str) or not isinstance(pval, dict):
                    continue
                for sec in _DEFAULT_SECTION_KINDS:
                    sec_val = pval.get(sec)
                    if isinstance(sec_val, dict) and "kind" in sec_val:
                        effective_kinds[(pname, sec)] = sec_val["kind"]

    registry = _with_file(plugins_file, build_scoped_registry, raw_plugins, root)
    return registry, effective_kinds


def _validate_provider_section(
    section: str,
    value: object,
    path: str,
    valid_kinds: tuple[str, ...],
    effective_kind: object,
) -> dict:
    if not isinstance(value, dict):
        raise invalid(path, "dict", value)
    if "kind" in value:
        v_choice(*valid_kinds)(f"{path}.kind", value["kind"])
    layer_kind = value.get("kind", effective_kind)
    if isinstance(layer_kind, str) and layer_kind in _BUILTIN_SECTION_KINDS[section]:
        base_spec = dict(PROVIDER_SPEC[section])  # type: ignore[arg-type]
        base_spec["kind"] = v_choice(*valid_kinds)
        return _validate(value, base_spec, f"{path}.")
    out: dict = {}
    for k, v in value.items():
        if not isinstance(k, str):
            raise invalid(f"{path}.{k}", "str key", k)
        out[k] = _copy(v)
    return out


def _validate_packages_layer(data: object, prefix: str = "packages") -> dict[str, dict[str, object]]:
    if not isinstance(data, dict):
        raise invalid(prefix, "dict", data)
    opt_str = v_optional(v_nonempty_str, "non-empty str")
    opt_int = v_optional(v_any_int, "int")
    pkg_spec: dict[str, object] = {
        "git": opt_str,
        "ref": opt_str,
        "path": opt_str,
        "subdir": opt_str,
        "priority": opt_int,
    }
    out: dict[str, dict[str, object]] = {}
    for pname, pval in data.items():
        path = f"{prefix}.{pname}"
        if not isinstance(pname, str):
            raise invalid(path, "str key", pname)
        if pname in (".", "..") or not _NAME_RE.match(pname):
            raise invalid(path, "a package name of letters, digits, '_', '.', '-'", pname)
        if isinstance(pval, str):
            git_val = v_nonempty_str(path, pval)
            out[pname] = {"git": git_val}
            continue
        if not isinstance(pval, dict):
            raise invalid(path, "str or dict", pval)
        entry = _validate(pval, pkg_spec, f"{path}.")
        if entry.get("git") is not None and entry.get("path") is not None:
            raise ConfigError(
                f"{path}: cannot specify both 'git' and 'path'",
                code="CFG_INVALID",
            )
        out[pname] = entry
    return out


def _prepare_packages_merge(merged_pkgs: dict, layer_pkgs: dict) -> None:
    """Clear mutually exclusive source keys when an override switches git <-> path."""
    for pname, lval in layer_pkgs.items():
        base_entry = merged_pkgs.get(pname)
        if not isinstance(base_entry, dict) or not isinstance(lval, dict):
            continue
        has_path = lval.get("path") is not None
        has_git = lval.get("git") is not None
        if has_path and not has_git:
            base_entry.pop("git", None)
            base_entry.pop("ref", None)
        elif has_git and not has_path:
            base_entry.pop("path", None)


def _validate_providers_layer(
    data: object,
    registry: ProviderRegistry,
    effective_kinds: dict[tuple[str, str], object],
) -> dict:
    if not isinstance(data, dict):
        raise invalid("providers", "dict", data)
    known = registry.known_kinds()
    out: dict = {}
    for pname, pval in data.items():
        path = f"providers.{pname}"
        if not isinstance(pname, str):
            raise invalid(path, "str key", pname)
        if not _NAME_RE.match(pname):
            raise invalid(path, "a name of letters, digits, '_', '.', '-'", pname)
        if not isinstance(pval, dict):
            raise invalid(path, "dict", pval)
        p_out: dict = {}
        for key, value in pval.items():
            sub_path = f"{path}.{key}"
            if not isinstance(key, str):
                raise invalid(sub_path, "str key", key)
            if key in _DEFAULT_SECTION_KINDS:
                eff = effective_kinds.get((pname, key), _DEFAULT_SECTION_KINDS[key])
                p_out[key] = _validate_provider_section(key, value, sub_path, known[key], eff)
            elif key == "setup":
                setup_validator = PROVIDER_SPEC["setup"]
                p_out[key] = _copy(setup_validator(sub_path, value))  # type: ignore[operator]
            else:
                raise _unknown_key(sub_path, key, PROVIDER_SPEC, f"{path}.")
        out[pname] = p_out
    return out


def load_config(
    path: Path, *, cli: dict[str, object] | None = None, materialize: bool = True
) -> Config:
    """Load ``path`` (file or directory), merge LOCAL and ``cli``, return a validated Config."""
    path = Path(path).expanduser().absolute()
    if path.is_dir():
        path = find_config(path, search_parents=False)
    elif not path.is_file():
        raise ConfigError(f"config file {str(path)!r} does not exist", code="CFG_NOT_FOUND")
    root = path.parent

    shadow = root / SHADOW_NAME
    if shadow.exists():
        raise ConfigError(
            f"{SHADOW_NAME} in the project root would shadow the solouvm library",
            code="CFG_INVALID",
            file=shadow,
            hint=f"rename {SHADOW_NAME}; configuration lives in {CONF_NAME}",
        )

    layers: list[tuple[str, dict, Path | None]] = [
        ("conf", _execute(path, "CFG"), path),
    ]
    local_path = root / LOCAL_NAME
    if local_path.is_file():
        layers.append(("local", _execute(local_path, "LOCAL"), local_path))
    if cli:
        layers.append(("cli", cli, None))

    for _, data, file in layers:
        if legacy := ({"simulator", "sim"} & data.keys()):
            raise ConfigError(
                f"legacy configuration keys: {', '.join(sorted(legacy))}",
                file=file,
                hint='use default_simulator and simulators (e.g. [{"name": "vcs", "builtin": "vcs", '
                '"overrides": {...}, "setup": "module load vcs/..."}]); move sim into overrides '
                "and tool-specific provider setup into the simulator entry",
            )
    registry, effective_kinds = _collect_plugins_and_kinds(layers, root)

    merged = _copy(DEFAULTS)
    sources = dict.fromkeys(_leaves(DEFAULTS), "default")
    for label, data, file in layers:
        checked = _with_file(
            file,
            _validate,
            data,
            SPEC,
            "",
            registry=registry,
            effective_kinds=effective_kinds,
        )
        if isinstance(checked.get("packages"), dict) and isinstance(merged.get("packages"), dict):
            _prepare_packages_merge(merged["packages"], checked["packages"])
        if isinstance(checked.get("pkgs"), dict) and isinstance(merged.get("pkgs"), dict):
            for name, override in checked["pkgs"].items():
                previous = merged["pkgs"].get(name)
                if isinstance(previous, dict) and isinstance(override, dict):
                    old_sources = previous.keys() & {"git", "path", "dir", "dotf"}
                    new_sources = override.keys() & {"git", "path", "dir", "dotf"}
                    if new_sources and old_sources != new_sources:
                        merged["pkgs"][name] = {key: previous[key] for key in ("kind",) if key in previous}
        if "simulators" in checked:
            checked["simulators"] = _with_file(
                file, _merge_simulators, merged["simulators"], checked["simulators"]
            )
        merged = deep_merge(merged, checked)
        sources.update(dict.fromkeys(_leaves(checked), label))

    # Re-validate merged built-in provider sections in case a layer switched kind from plugin
    # back to a built-in kind leaving plugin-only keys behind.
    if merged["providers"]:
        _with_file(
            path,
            _validate_providers_layer,
            merged["providers"],
            registry,
            effective_kinds,
        )

    for key in REQUIRED:
        if merged[key] is None:
            raise ConfigError(f"missing required key '{key}'", code="CFG_INVALID", file=path)
    config = _with_file(path, _build, root, merged, sources)
    config.provider_override = cli.get("provider") if cli else None
    if not materialize:
        return config
    config = config.for_simulator(config.default_simulator)
    if config.pkgs is not None:
        from solouvm.collect.pkg import resolve_pkgs

        resolve_pkgs(config)
    return config


def _merge_simulators(base: list, layer: object) -> list:
    if not isinstance(layer, list):
        raise invalid("simulators", "list of simulator entries", layer)
    entries = {entry["name"]: entry for entry in base}
    seen: dict[str, int] = {}
    for index, entry in enumerate(layer):
        path = f"simulators[{index}]"
        if not isinstance(entry, dict):
            raise invalid(path, "dict", entry)
        name = entry.get("name")
        if not isinstance(name, str) or not SIMULATOR_NAME.fullmatch(name):
            raise invalid(f"{path}.name", f"name matching {SIMULATOR_NAME.pattern}", name)
        if name in seen:
            raise ConfigError(f"{path}.name: duplicate {name!r} also at simulators[{seen[name]}].name")
        seen[name] = index
        previous = entries.get(name, {})
        if "packages" in entry:
            entry = {**entry, "packages": _validate_sim_packages(
                entry["packages"], f"{path} ({name}).packages"
            )}
            if isinstance(entry["packages"], dict):
                prior_packages = previous.get("packages", {})
                if isinstance(prior_packages, list):
                    prior_packages = {pkg_name: {} for pkg_name in prior_packages}
                prior_packages = _copy(prior_packages)
                for pkg_name, override in entry["packages"].items():
                    if override.get("git") and prior_packages.get(pkg_name, {}).get("path"):
                        override.setdefault("ref", None)
                _prepare_packages_merge(prior_packages, entry["packages"])
                previous = {**previous, "packages": prior_packages}
        entries[name] = deep_merge(previous, entry)
    return list(entries.values())


def _validate_sim_packages(raw: object, path: str) -> list[str] | dict[str, dict[str, object]]:
    if not isinstance(raw, (list, dict)) or not raw:
        raise invalid(path, "a non-empty package name list or package mapping", raw)
    if isinstance(raw, list):
        return list(dict.fromkeys(v_str_list(path, raw)))
    return _validate_packages_layer(raw, path)


# ---------------------------------------------------------------- 执行配置文件


def _execute(path: Path, name: str) -> dict:
    """Run a config file with runpy and return its ``name`` dict."""
    root = str(path.parent)
    # 配置文件可以 import 项目里的其他模块
    sys.path.insert(0, root)
    try:
        with runtime.loading_config(str(path)):
            namespace = runpy.run_path(str(path), run_name="__solouvm_config__", init_globals={"use": use})
    except ConfigError as exc:
        if exc.file is not None:
            if exc.line is None:
                exc.line = _user_line(exc, path)
            raise
        raise ConfigError(
            f"{path.name} raised an exception: {exc}", code="CFG_LOAD_FAILED",
            file=path, line=_user_line(exc, path),
        ) from exc
    except BaseException as exc:
        if isinstance(exc, KeyboardInterrupt):
            raise
        last = traceback.format_exception_only(type(exc), exc)[-1].strip()
        raise ConfigError(
            f"{path.name} raised an exception: {last}",
            code="CFG_LOAD_FAILED",
            file=path,
            line=_user_line(exc, path),
        ) from exc
    finally:
        with contextlib.suppress(ValueError):
            sys.path.remove(root)
    if name not in namespace:
        raise ConfigError(f"{path.name} must define {name}", code="CFG_LOAD_FAILED", file=path)
    data = namespace[name]
    if not isinstance(data, dict):
        raise ConfigError(
            f"{name} must be a dict, got {type(data).__name__}", code="CFG_INVALID", file=path
        )
    return data


def _user_line(exc: BaseException, path: Path) -> int | None:
    if isinstance(exc, SyntaxError) and exc.lineno and exc.filename == str(path):
        return exc.lineno
    line = None
    for frame in traceback.extract_tb(exc.__traceback__):
        if frame.filename == str(path):
            line = frame.lineno
    return line


# ---------------------------------------------------------------- 校验与合并


def _validate(
    data: dict,
    spec: dict,
    prefix: str,
    *,
    registry: ProviderRegistry | None = None,
    effective_kinds: dict[tuple[str, str], object] | None = None,
) -> dict:
    """Check one layer against ``spec``: unknown keys and value types; returns a copy."""
    out: dict = {}
    for key, value in data.items():
        path = f"{prefix}{key}"
        if not isinstance(key, str):
            raise invalid(path, "str key", key)
        if key == "providers" and prefix == "" and registry is not None:
            out[key] = _validate_providers_layer(value, registry, effective_kinds or {})
            continue
        if key == "packages" and prefix == "":
            out[key] = _validate_packages_layer(value)
            continue
        if key == "rootdirs" and prefix == "":
            out[key] = _validate_rootdirs_layer(value)
            continue
        if key in spec:
            sub = spec[key]
        elif ANY_KEY in spec:
            if not _NAME_RE.match(key):
                raise invalid(path, "a name of letters, digits, '_', '.', '-'", key)
            sub = spec[ANY_KEY]
        else:
            raise _unknown_key(path, key, spec, prefix)
        if isinstance(sub, dict):
            if not isinstance(value, dict):
                raise invalid(path, "dict", value)
            out[key] = _validate(value, sub, f"{path}.")
        else:
            out[key] = _copy(sub(path, value))  # type: ignore[operator]
    return out


def _unknown_key(path: str, key: str, spec: dict, prefix: str) -> ConfigError:
    valid = [k for k in spec if k != ANY_KEY]
    matches = get_close_matches(key, valid, n=1)
    message = f"unknown key '{path}'"
    if matches:
        message += f"; did you mean '{prefix}{matches[0]}'?"
    return ConfigError(
        message,
        code="CFG_UNKNOWN_KEY",
        hint=f"valid keys{' under ' + prefix.rstrip('.') if prefix else ''}: {', '.join(valid)}",
    )


def _with_file(file: Path | None, func, *args, **kwargs):
    """Call ``func``; attach ``file`` to ConfigErrors that do not name a file yet."""
    try:
        return func(*args, **kwargs)
    except ConfigError as exc:
        if exc.file is None and file is not None:
            exc.file = str(file)
        raise


def _copy(value: object) -> object:
    # 只复制 dict / list；Waiver 等对象原样共享（它们是 frozen 的）
    if isinstance(value, dict):
        return {k: _copy(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_copy(v) for v in value]
    return value


def _leaves(data: dict, prefix: str = "") -> list[str]:
    out: list[str] = []
    for key, value in data.items():
        if isinstance(value, dict) and value:
            out.extend(_leaves(value, f"{prefix}{key}."))
        else:
            out.append(f"{prefix}{key}")
    return out


# ---------------------------------------------------------------- 构造 Config


def _build(root: Path, merged: dict, sources: dict[str, str]) -> Config:
    check = CheckConfig(**merged["check"])
    if check.where == "local":
        # check 的各项只在 check.where=local 时属于"只在 A 上使用"（config.md §2.11）
        check.slang = _expand("check.slang", check.slang)
        check.uvm_src = _expand("check.uvm_src", check.uvm_src)
        check.slang_args = [_expand("check.slang_args", v) for v in check.slang_args]
        check.exclude = [_expand("check.exclude", v) for v in check.exclude]
    providers = _build_providers(merged["providers"])
    if merged["provider"] not in providers:
        raise ConfigError(
            f"provider {merged['provider']!r} is not defined",
            code="CFG_INVALID",
            hint=f"defined providers: {', '.join(sorted(providers))}",
        )
    packages = _build_packages(merged["packages"])
    rootdirs = _build_rootdirs(root, merged["rootdirs"], packages)
    if rootdirs and merged["filelist_dirs"]:
        raise ConfigError("rootdirs and filelist_dirs are mutually exclusive")
    pkg_model = (
        "pkgs" in merged or "use" in merged
        or any("use" in entry for entry in merged["simulators"])
    )
    pkgs = None
    global_use = None
    pkg_uses = {}
    if pkg_model:
        if packages or rootdirs or merged["filelist_dirs"] or any(
            "packages" in entry for entry in merged["simulators"]
        ):
            raise ConfigError("pkgs/use cannot be combined with packages, rootdirs, or filelist_dirs")
        pkgs = build_pkgs(root, merged.get("pkgs", {"project": {"path": "."}}), expand=_expand)
        if "use" in merged or "pkgs" not in merged:
            global_use = validate_uses(merged.get("use", [use("project")]), pkgs, "use")
    baseline = SimulatorSettings(
        packages=packages,
        top=merged["top"],
        incdirs=merged["incdirs"],
        defines=merged["defines"],
        builds=_build_modes(merged["builds"]),
        run=RunConfig(**merged["run"]),
        checks=_build_checks(merged["checks"]),
    )
    simulators = {}
    settings = {}
    git_bindings: dict[str, tuple[str, tuple[str, str | None, str | None]]] = {}
    for index, entry in enumerate(merged["simulators"]):
        entry_path = f"simulators[{index}]"
        profile = resolve_sim_profile(
            {key: val for key, val in entry.items() if key not in (*SIMULATOR_SETTINGS, "use")},
            path=entry_path,
        )
        if profile.provider is not None and profile.provider not in providers:
            raise ConfigError(
                f"simulators[{index}] ({profile.name}).provider: unknown provider {profile.provider!r}"
            )
        simulators[profile.name] = profile
        path = f"{entry_path} ({profile.name})"
        if pkgs is not None:
            if "use" in entry:
                pkg_uses[profile.name] = validate_uses(entry["use"], pkgs, f"{path}.use")
            elif global_use is None:
                raise ConfigError(f"{path}.use: pkgs requires an explicit use list")
            else:
                pkg_uses[profile.name] = global_use
        view_settings = _build_simulator_settings(entry, path, merged, baseline)
        for name, package in view_settings.packages.items():
            if name in rootdirs:
                raise ConfigError(f"{path}.packages.{name}: name conflicts with rootdir {name!r}")
            if package.git is None:
                continue
            binding = (package.git, package.ref, package.subdir)
            other, expected = git_bindings.setdefault(name, (profile.name, binding))
            if binding != expected:
                raise ConfigError(
                    f"{path}.packages.{name}: git url/ref/subdir conflicts with simulator {other!r}",
                    hint="use distinct logical package names for different git bindings",
                )
        view_settings.resolve_commits(lambda _: "absent", path=path)
        settings[profile.name] = view_settings
    if not simulators:
        raise ConfigError("simulators: at least one simulator entry is required")
    default = merged["default_simulator"]
    if default is None and len(simulators) == 1:
        default = next(iter(simulators))
    if default not in simulators:
        raise ConfigError(f"default_simulator {default!r}: expected one of {', '.join(simulators)}")
    triage = TriageConfig(**merged["triage"])
    triage.debug_dir = _expand("triage.debug_dir", triage.debug_dir)
    doc = DocConfig(**merged["doc"])
    doc.out = _expand("doc.out", doc.out)
    return Config(
        root=root,
        project=merged["project"] or root.name,
        simulators=simulators,
        default_simulator=default,
        active_simulator=default,
        uvm_test=merged["uvm_test"],
        regress=RegressConfig(**merged["regress"]),
        job=JobHooks(**merged["job"]),
        providers=providers,
        provider=merged["provider"],
        check=check,
        case_dirs=merged["case_dirs"],
        system_doc=[_expand("system_doc", v) for v in merged["system_doc"]],
        triage=triage,
        doc=doc,
        history=HistoryConfig(**merged["history"]),
        limits=LimitsConfig(**merged["limits"]),
        plugins=merged["plugins"],
        filelist_dirs=merged["filelist_dirs"],
        pkgs=pkgs,
        _pkg_uses=pkg_uses,
        rootdirs=rootdirs,
        uvm=UvmConfig(**merged["uvm"]),
        sources=sources,
        _sim_settings=settings,
        **vars(baseline),
    )


def _build_modes(raw: dict) -> dict[str, BuildConfig]:
    return {name: BuildConfig(**deep_merge(BUILD_DEFAULTS, value)) for name, value in raw.items()}


def _build_simulator_settings(
    entry: dict, path: str, merged: dict, baseline: SimulatorSettings
) -> SimulatorSettings:
    fields = {key: entry[key] for key in SIMULATOR_SETTINGS if key in entry and key != "packages"}
    field_spec = {key: SPEC[key] for key in fields}
    if "top" in fields:
        field_spec["top"] = v_nonempty_str
    try:
        overrides = _validate(fields, field_spec, f"{path}.")
        checks = Checks.from_dict(overrides.get("checks", {}), baseline.checks)
    except ConfigError as exc:
        message = exc.message if path in exc.message else f"{path}.checks: {exc.message}"
        raise ConfigError(message, hint=exc.hint) from None
    packages = baseline.packages
    if isinstance(selected := entry.get("packages"), list):
        packages = {}
        for name in selected:
            if name not in baseline.packages:
                raise ConfigError(f"{path}.packages: unknown global package {name!r}")
            packages[name] = baseline.packages[name]
    elif isinstance(selected, dict):
        raw = {name: _copy(merged["packages"].get(name, {})) for name in selected}
        _prepare_packages_merge(raw, selected)
        packages = _build_packages(deep_merge(raw, selected), path=f"{path}.packages")
    return SimulatorSettings(
        packages=packages,
        top=overrides.get("top", baseline.top),
        defines=list(dict.fromkeys([*baseline.defines, *overrides["defines"]]))
        if "defines" in overrides else baseline.defines,
        incdirs=list(dict.fromkeys([*baseline.incdirs, *overrides["incdirs"]]))
        if "incdirs" in overrides else baseline.incdirs,
        builds=_build_modes(deep_merge(merged["builds"], overrides["builds"]))
        if "builds" in overrides else baseline.builds,
        run=RunConfig(**deep_merge(merged["run"], overrides["run"]))
        if "run" in overrides else baseline.run,
        checks=checks,
    )


def _validate_rootdirs_layer(data: object) -> dict[str, dict]:
    if not isinstance(data, dict):
        raise invalid("rootdirs", "a dict of named rootdirs", data)
    rootdirs = {}
    for name, raw in data.items():
        if not isinstance(name, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", name):
            raise invalid("rootdirs name", "a name matching ^[a-z][a-z0-9_]*$", name)
        prefix = f"rootdirs.{name}"
        if isinstance(raw, str):
            raw = {"path": raw}
        if not isinstance(raw, dict) or raw.keys() - {"path", "priority"}:
            raise invalid(prefix, "a path string or a dict with path and optional priority", raw)
        rootdirs[name] = _validate(raw, {"path": v_nonempty_str, "priority": v_any_int}, f"{prefix}.")
    return rootdirs


def _build_rootdirs(
    root: Path, data: dict[str, dict], packages: dict[str, PackageConfig]
) -> dict[str, RootDirConfig]:
    rootdirs = {}
    for name, raw in data.items():
        prefix = f"rootdirs.{name}"
        if name in packages:
            raise ConfigError(f"{prefix}: name conflicts with package {name!r}")
        path = v_nonempty_str(f"{prefix}.path", raw.get("path"))
        resolve_rootdir_path(root, path, f"{prefix}.path")
        rootdirs[name] = RootDirConfig(path, raw.get("priority"))
    return rootdirs


def _clean_pkg_str(path: str, raw: object) -> str | None:
    if raw is None:
        return None
    text = _expand(path, str(raw)).strip()
    if "\n" in text or "\r" in text:
        raise ConfigError(f"{path}: newlines are not allowed", code="CFG_INVALID")
    if not text:
        raise ConfigError(f"{path}: expected non-empty str", code="CFG_INVALID")
    return text


def _build_packages(raw_packages: dict, path: str = "packages") -> dict[str, PackageConfig]:
    out: dict[str, PackageConfig] = {}
    for pname, raw in raw_packages.items():
        prefix = f"{path}.{pname}"
        git_url = _clean_pkg_str(f"{prefix}.git", raw.get("git"))
        ref = _clean_pkg_str(f"{prefix}.ref", raw.get("ref"))
        local_path = _clean_pkg_str(f"{prefix}.path", raw.get("path"))
        subdir = _clean_pkg_str(f"{prefix}.subdir", raw.get("subdir"))
        priority = raw.get("priority")

        if git_url is not None and git_url.startswith("-"):
            raise ConfigError(
                f"{prefix}.git: repository URL cannot start with '-'",
                code="CFG_INVALID",
            )
        if ref is not None and ref.startswith("-"):
            raise ConfigError(
                f"{prefix}.ref: git ref cannot start with '-'",
                code="CFG_INVALID",
            )
        if git_url is not None and local_path is not None:
            raise ConfigError(
                f"{prefix}: cannot specify both 'git' and 'path'",
                code="CFG_INVALID",
            )
        if git_url is None and local_path is None:
            raise ConfigError(
                f"{prefix}: must specify either 'git' or 'path'",
                code="CFG_INVALID",
            )
        if local_path is not None and ref is not None:
            raise ConfigError(
                f"{prefix}: 'ref' is only supported with 'git' packages",
                code="CFG_INVALID",
            )
        if subdir is not None:
            norm_sub = subdir.replace("\\", "/")
            if (
                os.path.isabs(subdir)
                or norm_sub.startswith("/")
                or ".." in Path(norm_sub).parts
                or (len(norm_sub) >= 2 and norm_sub[1] == ":")
            ):
                raise ConfigError(
                    f"{prefix}.subdir: must be a relative path inside the package ({subdir!r})",
                    code="CFG_INVALID",
                )
            subdir = norm_sub.rstrip("/") or None

        out[pname] = PackageConfig(
            name=pname,
            git=git_url,
            ref=ref,
            path=local_path,
            subdir=subdir,
            priority=priority,
        )
    return out


def _expand(path: str, value: str) -> str:
    try:
        return expand_env(value)
    except ConfigError as exc:
        raise ConfigError(f"{path}: {exc.message}", code="CFG_INVALID", hint=exc.hint) from None


def _build_checks(data: dict) -> Checks:
    try:
        return Checks(**data)
    except ConfigError as exc:
        # model 层报 CASE_INVALID；在 CFG 里出现时归为配置错误
        raise ConfigError(exc.message, code="CFG_INVALID", hint=exc.hint) from None


def _is_str_list(val: object) -> bool:
    return isinstance(val, list) and all(isinstance(item, str) for item in val)


def _split_plugin_fields(
    raw: dict,
    field_checks: dict[str, Callable[[object], bool]],
) -> tuple[dict[str, object], dict[str, object]]:
    known: dict[str, object] = {"kind": raw.get("kind")}
    options: dict[str, object] = {}
    for k, v in raw.items():
        if k == "kind":
            continue
        check = field_checks.get(k)
        if check is not None and check(v):
            known[k] = v
        else:
            options[k] = v
    return known, options


def _build_transport_cfg(name: str, raw: dict) -> TransportConfig:
    kind = raw.get("kind", "local")
    prefix = f"providers.{name}.transport"
    if kind in BUILTIN_TRANSPORT_KINDS:
        transport = TransportConfig(**raw)
    else:
        known, options = _split_plugin_fields(
            raw,
            {
                "host": lambda v: isinstance(v, str),
                "workdir": lambda v: isinstance(v, str),
                "ssh_opts": lambda v: isinstance(v, str) or _is_str_list(v),
            },
        )
        transport = TransportConfig(**known, options=options)  # type: ignore[arg-type]

    if transport.host is not None:
        transport.host = _expand(f"{prefix}.host", transport.host)
    if transport.workdir is not None:
        transport.workdir = _expand(f"{prefix}.workdir", transport.workdir)
    if isinstance(transport.ssh_opts, str):
        expanded = _expand(f"{prefix}.ssh_opts", transport.ssh_opts)
        try:
            transport.ssh_opts = shlex.split(expanded)
        except ValueError as exc:
            raise ConfigError(f"{prefix}.ssh_opts: {exc}", code="CFG_INVALID") from None
    else:
        transport.ssh_opts = [_expand(f"{prefix}.ssh_opts", v) for v in transport.ssh_opts]
    return transport


def _build_launcher_cfg(raw: dict) -> LauncherConfig:
    kind = raw.get("kind", "make")
    if kind in BUILTIN_LAUNCHER_KINDS:
        return LauncherConfig(**raw)
    known, options = _split_plugin_fields(
        raw,
        {
            "queue": lambda v: isinstance(v, str),
            "resources": lambda v: isinstance(v, str),
            "extra": _is_str_list,
        },
    )
    return LauncherConfig(**known, options=options)  # type: ignore[arg-type]


def _build_sync_cfg(raw: dict) -> SyncConfig:
    kind = raw.get("kind", "none")
    if kind in BUILTIN_SYNC_KINDS:
        return SyncConfig(**raw)
    known, options = _split_plugin_fields(
        raw,
        {
            "remote": lambda v: isinstance(v, str),
            "branch": lambda v: isinstance(v, str),
            "delete": lambda v: isinstance(v, bool),
            "exclude": _is_str_list,
        },
    )
    return SyncConfig(**known, options=options)  # type: ignore[arg-type]


def _build_providers(data: dict) -> dict[str, ProviderConfig]:
    providers: dict[str, ProviderConfig] = {}
    for name, value in data.items():
        providers[name] = ProviderConfig(
            name=name,
            transport=_build_transport_cfg(name, value.get("transport", {})),
            launcher=_build_launcher_cfg(value.get("launcher", {})),
            sync=_build_sync_cfg(value.get("sync", {})),
            setup=value.get("setup", ""),
        )
    # 内置的 local provider 永远存在（config.md §2.8）
    providers.setdefault("local", ProviderConfig(name="local"))
    return providers
