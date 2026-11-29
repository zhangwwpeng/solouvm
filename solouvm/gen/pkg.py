"""Compile and check inputs derived from the unified package resolution."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from solouvm.collect.files import GROUPS, FileEntry, FileList
from solouvm.collect.pkg import PkgInput, PkgResolution, resolve_pkgs
from solouvm.config.schema import Config
from solouvm.errors import ConfigError
from solouvm.providers.base import Provider

IGNORED_DIRS = {".git", ".svn", "__pycache__"}


@dataclass
class PkgFileList(FileList):
    resolution: PkgResolution | None = None
    local: bool = False


def input_path(item: PkgInput, root: Path, *, local: bool = False) -> str:
    if item.pkg.external:
        return str(item.path if local else item.pkg.b_path / item.pkg_path)
    return item.path.relative_to(root.resolve()).as_posix()


def package_files(
    config: Config, files: FileList | None = None, *, local: bool = False,
) -> FileList:
    if config.pkgs is None:
        assert files is not None
        return files
    if isinstance(files, PkgFileList):
        if files.local == local:
            return files
        resolution = files.resolution
    else:
        resolution = resolve_pkgs(config)
    assert resolution is not None
    groups: dict[str, list[str]] = {group: [] for group in GROUPS}
    entries = []
    for item in resolution.entries:
        path = input_path(item, config.root, local=local)
        groups[item.group].append(path)
        entries.append(FileEntry(path, item.group, item.pkg_path, item.pkg.external,
                                 item.priority, str(item.origin)))
    directives: dict[str, dict[str, list[str]]] = {}
    for kind in ("incdirs", "defines", "libs"):
        values = {group: [] for group in GROUPS}
        for directive in resolution.directives[kind]:
            if directive.pkg is None:
                continue
            path = directive.path
            value = input_path(path, config.root, local=local) if path else directive.value
            if kind == "libs" and path:
                value = f"-v {value}"
            groups_for_directive = GROUPS if directive.group == "-" else (directive.group,)
            for group in groups_for_directive:
                values[group].append(value)
        directives[kind] = values
    return PkgFileList(groups, directives["incdirs"], directives["defines"], entries,
                       directives["libs"], resolution=resolution, local=local)


def package_options(files: FileList) -> list[str]:
    if not isinstance(files, PkgFileList) or files.resolution is None:
        return []
    return [
        token
        for item in files.resolution.directives["options"]
        for token in (item.value.split(" ", 1)
                      if item.value.startswith(("-timescale ", "-ntb_opts ")) else [item.value])
    ]


def managed_sync_files(files: FileList | None, root: Path) -> list[str]:
    if not isinstance(files, PkgFileList) or files.resolution is None:
        return []
    paths = []
    for source in files.resolution.sources:
        if source.pkg.git is None:
            continue
        checkout = root / ".solouvm/packages" / source.pkg.name
        for directory, dirs, names in os.walk(checkout):
            dirs[:] = sorted(set(dirs) - IGNORED_DIRS)
            paths.extend(
                (Path(directory) / name).relative_to(root).as_posix()
                for name in sorted(names)
                if name not in IGNORED_DIRS and (Path(directory) / name).is_file()
            )
    return sorted(set(paths))


def external_packages(files: FileList) -> list[tuple[str, str]]:
    if not isinstance(files, PkgFileList) or files.resolution is None:
        return []
    return [(source.pkg.name, str(source.pkg.b_path))
            for source in files.resolution.sources if source.pkg.external]


def check_external_packages(files: FileList, provider: Provider) -> None:
    for name, path in external_packages(files):
        rc, _ = provider.transport.exec_output(
            ["sh", "-c", 'test -d "$1" && test -r "$1" && test -x "$1"',
             "solouvm", path], cwd="/", check=False,
        )
        if rc:
            raise ConfigError(f"pkg {name!r}: B path is unreadable: {path}")
