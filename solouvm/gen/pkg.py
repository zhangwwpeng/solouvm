"""Compile and check inputs derived from the unified package resolution."""

from __future__ import annotations

import posixpath
import re
from dataclasses import dataclass, field
from pathlib import Path

from solouvm.collect.files import GROUPS, FileEntry, FileList
from solouvm.collect.pkg import PkgInput, PkgResolution, resolve_pkgs
from solouvm.config.schema import Config
from solouvm.errors import ConfigError
from solouvm.gen.shell import relpath
from solouvm.providers.base import Provider

_PKG_ROOT_OPTION = re.compile(r"(?<![${])\{pkg_root\}(?!})")


@dataclass
class PkgFileList(FileList):
    resolution: PkgResolution | None = None
    local: bool = False
    root: Path | None = field(default=None, kw_only=True, repr=False, compare=False)

    def compile_unit(self, name: str | None) -> PkgFileList:
        assert self.resolution is not None and self.root is not None
        return _project_files(self.resolution.compile_unit(name), self.root, local=self.local)


def input_path(item: PkgInput, root: Path, *, local: bool = False) -> str:
    if item.pkg.external:
        return str(item.path if local else item.pkg.b_path / item.pkg_path)
    return item.path.relative_to(root.resolve()).as_posix()


def package_files(
    config: Config,
    files: FileList | None = None,
    *,
    local: bool = False,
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
    return _project_files(resolution, config.root, local=local)


def _project_files(resolution: PkgResolution, root: Path, *, local: bool) -> PkgFileList:
    groups: dict[str, list[str]] = {group: [] for group in GROUPS}
    entries = []
    for item in resolution.entries:
        path = input_path(item, root, local=local)
        groups[item.group].append(path)
        entries.append(
            FileEntry(
                path, item.group, item.pkg_path, item.pkg.external, item.priority, str(item.origin)
            )
        )
    directives: dict[str, dict[str, list[str]]] = {}
    for kind in ("incdirs", "defines", "libs"):
        values = {group: [] for group in GROUPS}
        for directive in resolution.directives[kind]:
            if directive.pkg is None:
                continue
            path = directive.path
            value = input_path(path, root, local=local) if path else directive.value
            if kind == "libs" and path:
                value = f"{directive.value.split(maxsplit=1)[0]} {value}"
            groups_for_directive = GROUPS if directive.group == "-" else (directive.group,)
            for group in groups_for_directive:
                values[group].append(value)
        directives[kind] = values
    return PkgFileList(
        groups,
        directives["incdirs"],
        directives["defines"],
        entries,
        directives["libs"],
        resolution=resolution,
        local=local,
        root=root,
    )


def package_options(
    files: FileList,
    *,
    build_dir: Path | None = None,
    b_build_dir: str | None = None,
) -> list[str]:
    """Return raw option tokens, or expand package paths for an execution directory."""
    if not isinstance(files, PkgFileList) or files.resolution is None:
        return []
    packages = (
        {source.pkg.name: source.pkg for source in files.resolution.sources}
        if build_dir is not None
        else {}
    )
    options = []
    for item in files.resolution.directives["options"]:
        value = item.value
        if build_dir is not None and _PKG_ROOT_OPTION.search(value):
            assert item.pkg is not None
            pkg = packages[item.pkg]
            if not pkg.external or files.local:
                pkg_root = relpath(pkg.root, build_dir)
            else:
                assert pkg.b_path is not None
                pkg_root = pkg.b_path.as_posix()
                if b_build_dir is not None:
                    pkg_root = posixpath.relpath(pkg_root, b_build_dir)
            value = _PKG_ROOT_OPTION.sub(lambda _, pkg_root=pkg_root: pkg_root, value)
        options.extend(
            value.split(" ", 1) if item.value.startswith(("-timescale ", "-ntb_opts ")) else [value]
        )
    return options


def external_packages(files: FileList) -> list[tuple[str, str]]:
    if not isinstance(files, PkgFileList) or files.resolution is None:
        return []
    packages = {
        source.pkg.name: str(source.pkg.b_path)
        for source in files.resolution.sources
        if source.pkg.external
    }
    for directive in files.resolution.directives["incdirs"]:
        if directive.path is not None and directive.path.pkg.external:
            pkg = directive.path.pkg
            packages.setdefault(pkg.name, str(pkg.b_path))
    return list(packages.items())


def check_external_packages(
    files: FileList, provider: Provider, *, timeout: float | None = None
) -> None:
    from solouvm.providers.transport_ssh import SshTransport

    for name, path in external_packages(files):
        rc, _ = provider.transport.exec_output(
            ["sh", "-c", 'test -d "$1" && test -r "$1" && test -x "$1"', "solouvm", path],
            cwd="/",
            check=False,
            **(
                {"timeout": timeout}
                if timeout is not None and type(provider.transport) is SshTransport
                else {}
            ),
        )
        if rc:
            raise ConfigError(f"pkg {name!r}: B path is unreadable: {path}")
