"""Find, run, validate and merge project and local configuration (config.md §1-§3)."""

from __future__ import annotations

import contextlib
import getpass
import os
import re
import runpy
import shlex
import sys
import traceback
from collections.abc import Callable
from dataclasses import replace
from difflib import get_close_matches
from pathlib import Path

from solouvm import runtime
from solouvm.backends import SIMULATOR_NAME, resolve_sim_profile
from solouvm.config.pkg import build_pkgs, use, validate_uses
from solouvm.config.schema import (
    ANY_KEY,
    BUILD_DEFAULTS,
    DEFAULTS,
    GATE_NAME,
    PROVIDER_SPEC,
    REQUIRED,
    SIMULATOR_SETTINGS,
    SPEC,
    BuildConfig,
    CheckConfig,
    Config,
    DocConfig,
    FmtConfig,
    GateConfig,
    HistoryConfig,
    HooksConfig,
    JobHooks,
    LauncherConfig,
    LimitsConfig,
    PackageConfig,
    PreBuildHookConfig,
    ProviderConfig,
    RegressConfig,
    RunConfig,
    SimulatorSettings,
    SpyGlassConfig,
    SyncConfig,
    TransportConfig,
    TriageConfig,
    UvmConfig,
    invalid,
    v_choice,
    v_nonempty_str,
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

_PKG_MIGRATION = (
    "旧写法 → 新写法\n"
    '{"packages": {"vip": "https://example.org/vip.git"}} → '
    '{"pkgs": {"vip": {"git": "https://example.org/vip.git"}}, "use": [use("vip")]}\n'
    '{"rootdirs": {"rtl": "rtl"}} → '
    '{"pkgs": {"rtl": {"path": "rtl"}}, "use": [use("rtl")]}\n'
    '{"filelist_dirs": ["rtl"]} → '
    '{"pkgs": {"project": {"path": "."}, "rtl": {"path": "rtl"}}, '
    '"use": [use("rtl"), use("project")]}\n'
    '{"simulators": [{"name": "vcs", "builtin": "vcs", "packages": ["vip"]}]} → '
    '{"pkgs": {"vip": {"path": "vip"}}, "simulators": '
    '[{"name": "vcs", "builtin": "vcs", "use": [use("vip")]}]}'
)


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


def _resolve_local_user() -> str | None:
    user = os.environ.get("SOLOUVM_USER")
    if user is None:
        try:
            user = getpass.getuser()
        except (OSError, KeyError):
            return None
    if ".." in user or not re.fullmatch(r"[A-Za-z0-9_.-]+", user):
        return None
    return user


def load_config(
    path: Path, *, cli: dict[str, object] | None = None, materialize: bool = True
) -> Config:
    """Load ``path`` (file or directory), local layers and ``cli`` into a validated Config."""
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
    if user := _resolve_local_user():
        user_path = root / f"solouvm.local.{user}.py"
        if user_path.is_file():
            layers.append((f"local.{user}", _execute(user_path, "LOCAL"), user_path))
    local_path = root / LOCAL_NAME
    if local_path.is_file():
        layers.append(("local", _execute(local_path, "LOCAL"), local_path))
    if cli:
        layers.append(("cli", cli, None))

    for _, data, file in layers:
        removed = sorted({"packages", "rootdirs", "filelist_dirs"} & data.keys())
        if isinstance(entries := data.get("simulators"), list):
            removed.extend(
                f"simulators[{index}].packages"
                for index, entry in enumerate(entries)
                if isinstance(entry, dict) and "packages" in entry
            )
        if removed:
            raise ConfigError(
                f"removed configuration keys: {', '.join(removed)}", file=file, hint=_PKG_MIGRATION
            )
        if legacy := ({"simulator", "sim"} & data.keys()):
            raise ConfigError(
                f"legacy configuration keys: {', '.join(sorted(legacy))}",
                file=file,
                hint="use default_simulator and simulators (e.g. "
                '[{"name": "vcs", "builtin": "vcs", '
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
        if "gates" in checked:
            gates = checked.pop("gates")
            for name, values in gates.items():
                merged["gates"][name] = values
                prefix = f"gates.{name}."
                for field in vars(GateConfig()):
                    sources[f"{prefix}{field}"] = label if field in values else "default"
        sources.update(dict.fromkeys(_leaves(checked), label))
        if isinstance(checked.get("pkgs"), dict):
            checked["pkgs"] = _merge_pkg_declarations(merged.pop("pkgs", {}), checked["pkgs"])
        if "simulators" in checked:
            entries = checked["simulators"]
            checked["simulators"] = _with_file(
                file, _merge_simulators, merged["simulators"], entries
            )
            for entry in entries:
                if "use" in entry:
                    sources[f"simulators.{entry['name']}.use"] = label
        merged = deep_merge(merged, checked)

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
    if not config.implicit_project or (root / "filelist.py").exists():
        from solouvm.collect.pkg import resolve_pkgs

        resolve_pkgs(config)
    return config


def _merge_pkg_declarations(base: object, overrides: dict) -> dict:
    def normalize(entry: object) -> object:
        if isinstance(entry, str):
            return {"git": entry}
        if isinstance(entry, dict) and "dir" in entry and "path" not in entry:
            return {("path" if key == "dir" else key): value for key, value in entry.items()}
        return entry

    merged = dict(base) if isinstance(base, dict) else {}
    for name, entry in overrides.items():
        original = normalize(merged.get(name))
        override = normalize(entry)
        if not isinstance(original, dict) or not isinstance(override, dict):
            merged[name] = entry
            continue
        keys = {"git", "path", "dotf"}
        new_source = override.keys() & keys
        if new_source and original.keys() & keys != new_source:
            original = {key: original[key] for key in ("kind",) if key in original}
        merged[name] = deep_merge(original, override)
    return merged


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
            raise ConfigError(
                f"{path}.name: duplicate {name!r} also at simulators[{seen[name]}].name"
            )
        seen[name] = index
        previous = entries.get(name, {})
        entries[name] = deep_merge(previous, entry)
    return list(entries.values())


def _execute(path: Path, name: str) -> dict:
    """Run a config file with runpy and return its ``name`` dict."""
    root = str(path.parent)
    # 配置文件可以 import 项目里的其他模块
    sys.path.insert(0, root)
    try:
        with runtime.loading_config(str(path)):
            namespace = runpy.run_path(
                str(path), run_name="__solouvm_config__", init_globals={"use": use}
            )
    except ConfigError as exc:
        if exc.file is not None:
            if exc.line is None:
                exc.line = _user_line(exc, path)
            raise
        raise ConfigError(
            f"{path.name} raised an exception: {exc}",
            code="CFG_LOAD_FAILED",
            file=path,
            line=_user_line(exc, path),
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
        if key in spec:
            sub = spec[key]
        elif ANY_KEY in spec:
            if prefix == "gates.":
                if not GATE_NAME.fullmatch(key):
                    raise invalid(path, "a gate name matching ^[a-z][a-z0-9_-]{0,31}$", key)
            elif not _NAME_RE.match(key):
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
        code="CFG_INVALID" if prefix.startswith("gates.") else "CFG_UNKNOWN_KEY",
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


def _build_check(data: dict) -> CheckConfig:
    check = CheckConfig(**{**data, "spyglass": SpyGlassConfig(**data.get("spyglass", {}))})
    if check.where == "local":
        # check 的各项只在 check.where=local 时属于"只在 A 上使用"（config.md §2.11）
        check.slang = _expand("check.slang", check.slang)
        check.uvm_src = _expand("check.uvm_src", check.uvm_src)
        check.slang_args = [_expand("check.slang_args", v) for v in check.slang_args]
        check.exclude = [_expand("check.exclude", v) for v in check.exclude]
    return check


def _build(root: Path, merged: dict, sources: dict[str, str]) -> Config:
    providers = _build_providers(merged["providers"])
    if merged["provider"] not in providers:
        raise ConfigError(
            f"provider {merged['provider']!r} is not defined",
            code="CFG_INVALID",
            hint=f"defined providers: {', '.join(sorted(providers))}",
        )
    implicit_project = not (
        "pkgs" in merged or "use" in merged or any("use" in entry for entry in merged["simulators"])
    )
    pkgs = build_pkgs(root, merged.get("pkgs", {"project": {"path": "."}}), expand=_expand)
    global_use = (
        validate_uses(merged.get("use", [use("project")]), pkgs, "use")
        if "use" in merged or "pkgs" not in merged
        else None
    )
    pkg_uses = {}
    baseline = SimulatorSettings(
        packages={},
        top=merged["top"],
        incdirs=merged["incdirs"],
        defines=merged["defines"],
        builds=_build_modes(merged["builds"]),
        run=RunConfig(**merged["run"]),
        checks=_build_checks(merged["checks"]),
        check=_build_check(merged["check"]),
    )
    simulators = {}
    settings = {}
    for index, entry in enumerate(merged["simulators"]):
        entry_path = f"simulators[{index}]"
        profile = resolve_sim_profile(
            {key: val for key, val in entry.items() if key not in (*SIMULATOR_SETTINGS, "use")},
            path=entry_path,
        )
        if profile.provider is not None and profile.provider not in providers:
            raise ConfigError(
                f"simulators[{index}] ({profile.name}).provider: "
                f"unknown provider {profile.provider!r}"
            )
        simulators[profile.name] = profile
        path = f"{entry_path} ({profile.name})"
        if "use" in entry:
            pkg_uses[profile.name] = validate_uses(entry["use"], pkgs, f"{path}.use")
        elif global_use is None:
            raise ConfigError(f"{path}.use: pkgs requires an explicit use list")
        else:
            pkg_uses[profile.name] = global_use
        view_settings = _build_simulator_settings(entry, path, merged, baseline)
        spyglass = view_settings.check.spyglass
        if spyglass.enabled and not (spyglass.host and spyglass.home):
            raise ConfigError(
                f"{path}.check.spyglass: enabling SpyGlass requires both host and home",
                hint="set check.spyglass.host and check.spyglass.home in solouvm.local.py",
            )
        for mode, build in view_settings.builds.items():
            if build.incremental and profile.backend.family not in {
                "vcs",
                "questa",
                "xezim",
                "verilator",
            }:
                raise ConfigError(
                    f"{path}.builds.{mode}.incremental is unsupported for "
                    f"{profile.backend.family!r}"
                )
        if not implicit_project:
            for selection in pkg_uses[profile.name]:
                pkg = pkgs[selection.name]
                checkout = root.resolve() / ".solouvm/packages" / pkg.name
                subdir = (
                    pkg.root.relative_to(checkout).as_posix()
                    if pkg.git and pkg.root != checkout
                    else None
                )
                view_settings.packages[pkg.name] = PackageConfig(
                    name=pkg.name,
                    git=pkg.git,
                    ref=pkg.ref,
                    path=None if pkg.git else str(pkg.root),
                    subdir=subdir,
                )
        changes = view_settings.resolve_commits(lambda _: "absent", path=path)
        _validate_option_placeholders(replace(view_settings, **changes), path=path)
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
        hooks=HooksConfig(pre_build=PreBuildHookConfig(**merged["hooks"]["pre_build"])),
        providers=providers,
        provider=merged["provider"],
        case_dirs=merged["case_dirs"],
        system_doc=[_expand("system_doc", v) for v in merged["system_doc"]],
        triage=triage,
        doc=doc,
        history=HistoryConfig(**merged["history"]),
        gates={name: GateConfig(**values) for name, values in merged["gates"].items()},
        limits=LimitsConfig(**merged["limits"]),
        fmt=FmtConfig(**merged["fmt"]),
        plugins=merged["plugins"],
        pkgs=pkgs,
        implicit_project=implicit_project,
        _pkg_uses=pkg_uses,
        uvm=UvmConfig(**merged["uvm"]),
        sources=sources,
        _sim_settings=settings,
        **vars(baseline),
    )


def _build_modes(raw: dict) -> dict[str, BuildConfig]:
    return {name: BuildConfig(**deep_merge(BUILD_DEFAULTS, value)) for name, value in raw.items()}


def _validate_option_placeholders(settings: SimulatorSettings, *, path: str) -> None:
    from solouvm.gen.placeholders import BUILD_FIELDS, RUN_FIELDS, validate_options

    for mode, build in settings.builds.items():
        build_path = f"{path}.builds.{mode}"
        validate_options(build.compile_opts, BUILD_FIELDS, where=f"{build_path}.compile_opts")
        validate_options(build.run_opts, RUN_FIELDS, where=f"{build_path}.run_opts")
    validate_options(settings.run.opts, RUN_FIELDS, where=f"{path}.run.opts")


def _build_simulator_settings(
    entry: dict, path: str, merged: dict, baseline: SimulatorSettings
) -> SimulatorSettings:
    fields = {key: entry[key] for key in SIMULATOR_SETTINGS if key in entry}
    field_spec = {key: SPEC[key] for key in fields}
    if "top" in fields:
        field_spec["top"] = v_nonempty_str
    try:
        overrides = _validate(fields, field_spec, f"{path}.")
        checks = Checks.from_dict(overrides.get("checks", {}), baseline.checks)
    except ConfigError as exc:
        message = exc.message if path in exc.message else f"{path}.checks: {exc.message}"
        raise ConfigError(message, hint=exc.hint) from None
    return SimulatorSettings(
        packages={},
        top=overrides.get("top", baseline.top),
        defines=list(dict.fromkeys([*baseline.defines, *overrides["defines"]]))
        if "defines" in overrides
        else baseline.defines,
        incdirs=list(dict.fromkeys([*baseline.incdirs, *overrides["incdirs"]]))
        if "incdirs" in overrides
        else baseline.incdirs,
        builds=_build_modes(deep_merge(merged["builds"], overrides["builds"]))
        if "builds" in overrides
        else baseline.builds,
        run=RunConfig(**deep_merge(merged["run"], overrides["run"]))
        if "run" in overrides
        else baseline.run,
        checks=checks,
        check=_build_check(deep_merge(merged["check"], overrides["check"]))
        if "check" in overrides
        else baseline.check,
    )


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
