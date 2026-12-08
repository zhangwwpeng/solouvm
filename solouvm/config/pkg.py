"""Declarations for the unified package model."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

from solouvm.errors import ConfigError

_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\Z")
_LIB_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_RESERVED_LIBS = {"work", "std", "ieee"}
_MIRROR_HINT = "mount the shared filesystem or configure a local mirror path in solouvm.local.py"
_INLINE_KEYS = frozenset({"files", "incdirs", "defines", "public_defines", "options"})


@dataclass(frozen=True)
class PackageUse:
    name: str
    lib: bool | str | None = None
    priority: int | None = None
    opts: tuple[str, ...] = ()
    depends: tuple[str, ...] = ()


def use(
    name: str,
    *,
    lib: bool | str | None = None,
    priority: int | None = None,
    opts: list[str] | None = None,
    depends: list[str] | None = None,
) -> PackageUse:
    """Select a declared package and configure it for the current simulator."""
    values = () if opts is None else tuple(opts) if isinstance(opts, (list, tuple)) else opts
    dependencies = tuple(depends) if isinstance(depends, (list, tuple)) else depends
    return PackageUse(name, lib, priority, values, () if dependencies is None else dependencies)


def valid_lib_name(name: str) -> bool:
    return bool(_LIB_NAME.fullmatch(name)) and name.casefold() not in _RESERVED_LIBS


@dataclass(frozen=True)
class Pkg:
    name: str
    root: Path
    source: str
    kind: str | None = None
    git: str | None = None
    ref: str | None = None
    dotf: Path | None = None
    b_path: Path | None = None
    external: bool = False
    priority: int | None = None
    depends: tuple[str, ...] = ()
    lib: bool = False
    inline: bool = False
    files: tuple[str, ...] = ()
    incdirs: tuple[str, ...] = ()
    defines: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    public_defines: tuple[str, ...] = ()


def _text(value: object, field: str) -> str:
    if not isinstance(value, str) or not value.strip() or any(char in value for char in "\r\n\0"):
        raise ConfigError(f"{field}: expected a non-empty single-line string")
    return value


def _name(value: object, field: str) -> str:
    name = _text(value, field)
    if not _NAME.fullmatch(name):
        raise ConfigError(f"{field}: invalid pkg name {name!r}")
    return name


def _path(value: Path, field: str) -> Path:
    try:
        return value.resolve()
    except (OSError, RuntimeError) as exc:
        raise ConfigError(f"{field}: cannot resolve {value}: {exc}") from exc


def _metadata(raw: dict, prefix: str) -> tuple[int | None, tuple[str, ...], bool]:
    priority = raw.get("priority")
    if "priority" in raw and type(priority) is not int:
        raise ConfigError(f"{prefix}.priority: expected an integer")
    depends = raw.get("depends", [])
    if not isinstance(depends, (list, tuple)):
        raise ConfigError(f"{prefix}.depends: expected a list of pkg names")
    names = tuple(dict.fromkeys(_name(name, f"{prefix}.depends") for name in depends))
    lib = raw.get("lib", False)
    if type(lib) is not bool:
        raise ConfigError(f"{prefix}.lib: expected a boolean")
    return priority, names, lib


def _inline_list(raw: dict, key: str, prefix: str) -> tuple[str, ...]:
    if key not in raw:
        return ()
    value = raw[key]
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{prefix}.{key}: expected a list of strings")
    return tuple(value)


def check_inline_filelist(filelist: Path, field: str, *, origin: Path | None = None) -> None:
    if filelist.exists() or filelist.is_symlink():
        raise ConfigError(
            f"{field}: inline manifest conflicts with existing filelist.py",
            file=origin,
            hint="remove inline files/incdirs/defines/public_defines/options or remove filelist.py",
        )


def build_pkgs(
    root: Path, raw_pkgs: object, *, expand: Callable[[str, str], str]
) -> dict[str, Pkg]:
    if not isinstance(raw_pkgs, dict):
        raise ConfigError("pkgs: expected a mapping")
    project = _path(root, "pkgs")
    storage = project / ".solouvm" / "packages"
    packages = {}
    roots: dict[Path, str] = {}
    for raw_name, raw_pkg in raw_pkgs.items():
        name = _name(raw_name, "pkgs")
        prefix = f"pkgs.{name}"
        raw = {"git": raw_pkg} if isinstance(raw_pkg, str) else raw_pkg
        if not isinstance(raw, dict):
            raise ConfigError(f"{prefix}: expected a Git URL or mapping")
        choices = raw.keys() & {"git", "path", "dir", "dotf"}
        if len(choices) != 1:
            raise ConfigError(f"{prefix}: declare exactly one of git, path, dir, or dotf")
        source_key = choices.pop()
        extra = {
            "git": {"ref", "subdir", *_INLINE_KEYS},
            "path": {"b_path", *_INLINE_KEYS},
            "dir": {"b_path", *_INLINE_KEYS},
            "dotf": {"b_path", "priority", "depends", "lib"},
        }[source_key]
        if unknown := raw.keys() - {"kind", source_key} - extra:
            raise ConfigError(
                f"{prefix}: unsupported field(s) for {source_key}: "
                f"{', '.join(sorted(map(str, unknown)))}"
            )
        inline = bool(raw.keys() & _INLINE_KEYS)
        inline_files = _inline_list(raw, "files", prefix)
        inline_incdirs = _inline_list(raw, "incdirs", prefix)
        inline_defines = _inline_list(raw, "defines", prefix)
        inline_options = _inline_list(raw, "options", prefix)
        inline_public_defines = _inline_list(raw, "public_defines", prefix)
        field = f"{prefix}.{source_key}"
        source = _text(expand(field, _text(raw[source_key], field)), field)
        kind = _text(raw["kind"], f"{prefix}.kind") if "kind" in raw else None
        ref = None
        dotf = b_path = None
        external = False
        if source_key == "git":
            ref = (
                _text(expand(f"{prefix}.ref", _text(raw["ref"], f"{prefix}.ref")), f"{prefix}.ref")
                if "ref" in raw
                else None
            )
            if source.startswith("-") or (ref and ref.startswith("-")):
                raise ConfigError(f"{prefix}: Git URL and ref cannot start with '-'")
            subdir = Path(_text(raw.get("subdir", "."), f"{prefix}.subdir"))
            if subdir.is_absolute() or ".." in subdir.parts or PureWindowsPath(str(subdir)).drive:
                raise ConfigError(f"{prefix}.subdir: expected a path inside the checkout")
            checkout = storage / name
            pkg_root = _path(checkout / subdir, field)
            if _path(checkout, field) != checkout or not pkg_root.is_relative_to(checkout):
                raise ConfigError(f"{prefix}: Git checkout or subdir escapes {checkout}")
        else:
            try:
                declared = project / Path(source).expanduser()
            except RuntimeError as exc:
                raise ConfigError(f"{field}: {exc}") from exc
            dotf = _path(declared.parent, field) / declared.name if source_key == "dotf" else None
            local = dotf if dotf is not None else _path(declared, field)
            pkg_root = local.parent if dotf is not None else local
            external = not pkg_root.is_relative_to(project)
            if "b_path" in raw:
                value = _text(raw["b_path"], f"{prefix}.b_path")
                if not Path(value).is_absolute() or "$" in value or "~" in value:
                    raise ConfigError(
                        f"{prefix}.b_path: expected a literal absolute path without '$' or '~'"
                    )
                b_path = Path(os.path.normpath(value))
            if external and b_path is None:
                raise ConfigError(f"{prefix}.b_path: required with an external {source_key}")
            external = external or b_path is not None
            if pkg_root.is_relative_to(project / ".solouvm"):
                raise ConfigError(
                    f"{field}: .solouvm is reserved for managed artifacts and Git checkouts"
                )
            if external and not (
                (local.is_file() if dotf else local.is_dir())
                and os.access(local, os.R_OK | (0 if dotf else os.X_OK))
            ):
                raise ConfigError(
                    f"{field}: external pkg is unreadable on A: {local}", hint=_MIRROR_HINT
                )
            if inline:
                check_inline_filelist(pkg_root / "filelist.py", prefix)
        if other := roots.get(pkg_root):
            raise ConfigError(
                f"{prefix}: pkg {name!r} and {other!r} share root {pkg_root}",
                hint="merge the packages or give them separate directories",
            )
        roots[pkg_root] = name
        priority, depends, lib = _metadata(raw, prefix)
        packages[name] = Pkg(
            name,
            pkg_root,
            source,
            kind,
            source if source_key == "git" else None,
            ref,
            dotf,
            b_path,
            external,
            priority,
            depends,
            lib,
            inline,
            inline_files,
            inline_incdirs,
            inline_defines,
            inline_options,
            inline_public_defines,
        )
    return packages


def validate_uses(raw: object, pkgs: dict[str, Pkg], field: str) -> tuple[PackageUse, ...]:
    if not isinstance(raw, list):
        raise ConfigError(f"{field}: expected a list of use(...) entries")
    selected = {}
    for index, item in enumerate(raw):
        key = f"{field}[{index}]"
        if not isinstance(item, PackageUse):
            raise ConfigError(f"{key}: expected use(...)")
        name = _name(item.name, key)
        if name not in pkgs:
            raise ConfigError(f"{key}: unknown pkg {name!r}")
        if name in selected:
            raise ConfigError(f"{key}: duplicate use of pkg {name!r}")
        if item.lib is not None and not isinstance(item.lib, (bool, str)):
            raise ConfigError(f"{key} ({name}).lib: expected a boolean, None, or a library name")
        if isinstance(item.lib, str) and not valid_lib_name(item.lib):
            raise ConfigError(f"{key} ({name}).lib: invalid or reserved library name {item.lib!r}")
        if item.priority is not None and type(item.priority) is not int:
            raise ConfigError(f"{key} ({name}).priority: expected an integer")
        if not isinstance(item.opts, tuple) or not all(isinstance(opt, str) for opt in item.opts):
            raise ConfigError(f"{key} ({name}).opts: expected a list of strings")
        if not isinstance(item.depends, tuple):
            raise ConfigError(f"{key} ({name}).depends: expected a list of pkg names")
        for dep in item.depends:
            _name(dep, f"{key} ({name}).depends")
        selected[name] = item
    return tuple(selected.values())
