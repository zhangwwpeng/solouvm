"""Resolve unified packages into ordered sources, files, and directives on A."""

from __future__ import annotations

import heapq
import os
import shlex
from dataclasses import dataclass, field, replace
from pathlib import Path, PureWindowsPath
from typing import NoReturn

from solouvm import runtime
from solouvm.collect.dotf import MAX_DEPTH, located_tokens
from solouvm.collect.files import DEFAULT_FILELIST_PRIORITY, _groups, load_filelist_meta
from solouvm.config.pkg import _MIRROR_HINT, Pkg, check_inline_filelist
from solouvm.config.schema import Config
from solouvm.errors import ConfigError


@dataclass(frozen=True)
class PkgInput:
    path: Path
    pkg_path: str
    pkg: Pkg
    group: str
    priority: int
    origin: Path
    note: str = "-"


@dataclass(frozen=True)
class PkgDirective:
    value: str
    pkg: str | None
    origin: Path
    group: str
    path: PkgInput | None = None
    public: bool = False


@dataclass(frozen=True)
class PkgSource:
    pkg: Pkg
    file: Path
    priority: int
    priority_source: str
    use_index: int
    depends: tuple[str, ...]
    groups: dict[str, list]
    metadata: dict[str, object]
    lib_name: str | None = None


@dataclass
class PkgResolution:
    sources: list[PkgSource]
    entries: list[PkgInput] = field(default_factory=list)
    excluded: list[PkgInput] = field(default_factory=list)
    filelists: set[Path] = field(default_factory=set)
    directives: dict[str, list[PkgDirective]] = field(
        default_factory=lambda: {kind: [] for kind in ("incdirs", "defines", "libs", "options")}
    )

    @property
    def library_deps(self) -> dict[str, tuple[str, ...]]:
        names = {source.pkg.name: source.lib_name for source in self.sources if source.lib_name}
        return {
            source.lib_name: tuple(names[dep] for dep in source.depends if dep in names)
            for source in self.sources
            if source.lib_name is not None
        }

    def visible_libraries(self, name: str | None) -> tuple[str, ...]:
        graph = self.library_deps
        if name is None:
            return tuple(graph)
        closure: set[str] = set()
        pending = list(graph[name])
        while pending:
            dep = pending.pop()
            if dep not in closure:
                closure.add(dep)
                pending.extend(graph[dep])
        return tuple(dep for dep in graph if dep in closure)

    def compile_unit(self, name: str | None) -> PkgResolution:
        sources = [source for source in self.sources if source.lib_name == name]
        own = {source.pkg.name for source in sources}
        if name is None:
            include_pkgs = {source.pkg.name for source in self.sources}
        else:
            dependencies = {source.pkg.name: source.depends for source in self.sources}
            include_pkgs = set(own)
            pending = list(own)
            while pending:
                for dep in dependencies[pending.pop()]:
                    if dep not in include_pkgs:
                        include_pkgs.add(dep)
                        pending.append(dep)
        return PkgResolution(
            sources=sources,
            entries=[item for item in self.entries if item.pkg.name in own],
            directives={
                kind: [
                    item
                    for item in items
                    if item.pkg in (include_pkgs if kind == "incdirs" or item.public else own)
                ]
                for kind, items in self.directives.items()
            },
        )


class PkgInputError(ConfigError):
    def __init__(self, error: ConfigError, item: PkgInput) -> None:
        super().__init__(error.message, file=error.file, line=error.line, hint=error.hint)
        self.item = item


def _source_error(
    pkg: Pkg,
    file: Path,
    field_name: str,
    message: str,
    *,
    hint: str | None = None,
) -> ConfigError:
    return ConfigError(f"pkg {pkg.name!r} {field_name}: {message}", file=file, hint=hint)


def _raise_escaped_filelist() -> NoReturn:
    raise ConfigError("source filelist escapes the pkg root")


def _raise_unreadable_path() -> NoReturn:
    raise OSError("missing or unreadable")


_PATH_MIGRATION = (
    'FILES = ["$IP_ROOT/dut.sv"] → '
    'CFG["pkgs"] = {"ip": {"path": "$IP_ROOT", "b_path": "/farm/ip"}}; '
    'CFG["use"] = [use("ip")]; put FILES = ["dut.sv"] in the ip pkg filelist.py'
)


def _strings(source: PkgSource, name: str) -> list[str]:
    values = source.metadata.get(name, ())
    if not isinstance(values, (list, tuple)) or not all(isinstance(item, str) for item in values):
        raise _source_error(source.pkg, source.file, name, "expected a sequence of strings")
    return list(values)


def _load_sources(config: Config) -> dict[str, PkgSource]:
    from solouvm.config.pkg import valid_lib_name

    assert config.pkgs is not None
    sources = {}
    library_names = set()
    for index, selected in enumerate(config.pkg_use):
        pkg = config.pkgs[selected.name]
        if pkg.inline:
            filelist = pkg.root / "filelist.py"
            check_inline_filelist(filelist, f"pkg {pkg.name!r} FILES", origin=filelist)
            if not pkg.root.is_dir() or not os.access(pkg.root, os.R_OK | os.X_OK):
                error = _source_error(
                    pkg,
                    pkg.root,
                    "FILES",
                    "source directory is unreadable on A",
                    hint=(
                        _MIRROR_HINT
                        if pkg.external
                        else f"run 'solouvm pkg sync {pkg.name} --sim {config.active_simulator}'"
                        if pkg.git
                        else None
                    ),
                )
                if pkg.git or config.implicit_project or not pkg.external:
                    raise ConfigError(
                        error.message, code="FILES_MISSING", file=pkg.root, hint=error.hint
                    )
                raise error
            local_source = any(
                config.sources.get(f"pkgs.{pkg.name}.{key}") == "local"
                for key in ("files", "incdirs", "defines", "public_defines", "options")
            )
            file = config.root / ("solouvm.local.py" if local_source else "solouvm.conf.py")
            groups = {"rtl": list(pkg.files)}
            metadata = {
                "INCDIRS": list(pkg.incdirs),
                "DEFINES": list(pkg.defines),
                "PUBLIC_DEFINES": list(pkg.public_defines),
                "OPTIONS": list(pkg.options),
            }
            declared_priority = None
            depends = ()
        else:
            file = pkg.dotf or pkg.root / "filelist.py"
            if not file.is_file() or not os.access(file, os.R_OK):
                error = _source_error(
                    pkg,
                    file,
                    "dotf" if pkg.dotf else "FILES",
                    "source filelist is unreadable on A",
                    hint=(
                        _MIRROR_HINT
                        if pkg.external
                        else f"run 'solouvm pkg sync {pkg.name} --sim {config.active_simulator}'"
                        if pkg.git
                        else None
                    ),
                )
                if pkg.git or config.implicit_project or not pkg.external:
                    raise ConfigError(
                        error.message, code="FILES_MISSING", file=file, hint=error.hint
                    )
                raise error
            try:
                if not file.resolve().is_relative_to(pkg.root):
                    _raise_escaped_filelist()
                if pkg.dotf is not None:
                    groups = {"rtl": []}
                    metadata = {}
                    declared_priority = pkg.priority
                    depends = pkg.depends
                else:
                    loaded = load_filelist_meta(pkg.root, pkg_model=True)
                    groups = _groups(loaded.spec)
                    metadata = loaded.pkg_metadata
                    declared_priority = loaded.priority if "PRIORITY" in metadata else None
                    depends = loaded.depends
            except (ConfigError, OSError, RuntimeError) as exc:
                raise _source_error(pkg, file, "dotf" if pkg.dotf else "FILES", str(exc)) from exc
        if "LIB" in metadata and type(metadata["LIB"]) is not bool:
            raise _source_error(pkg, file, "LIB", "expected a boolean")
        if "PRIORITY" in metadata and metadata["PRIORITY"] is None:
            raise _source_error(pkg, file, "PRIORITY", "expected an integer")
        if selected.priority is not None:
            priority, origin = selected.priority, "use"
        elif declared_priority is not None:
            priority, origin = declared_priority, "pkg"
        else:
            priority, origin = DEFAULT_FILELIST_PRIORITY, "default"
        library = selected.lib if selected.lib is not None else metadata.get("LIB", pkg.lib)
        lib_name = library if isinstance(library, str) else pkg.name if library else None
        if lib_name is not None:
            if pkg.name == "project" and (
                config.implicit_project
                or not any(key == "pkgs" or key.startswith("pkgs.") for key in config.sources)
            ):
                raise _source_error(pkg, file, "LIB", "the implicit project package owns the top")
            if not valid_lib_name(lib_name) or (
                config.profile.backend.family == "questa" and lib_name.casefold() == "others"
            ):
                raise _source_error(
                    pkg,
                    file,
                    "LIB",
                    f"invalid or reserved library name {lib_name!r}",
                    hint=f'set use({pkg.name!r}, lib="valid_library_name") to provide an alias',
                )
            if lib_name.casefold() in library_names:
                raise _source_error(pkg, file, "LIB", f"duplicate library name {lib_name!r}")
            if not config.profile.backend.lib_build:
                raise _source_error(
                    pkg, file, "LIB", f"backend {config.active_simulator!r} has no library support"
                )
            library_names.add(lib_name.casefold())
        depends = tuple(dict.fromkeys((*depends, *selected.depends)))
        sources[pkg.name] = PkgSource(
            pkg, file, priority, origin, index, depends, groups, metadata, lib_name
        )
    return sources


def _ordered(sources: dict[str, PkgSource]) -> list[PkgSource]:
    dependents: dict[str, list[str]] = {name: [] for name in sources}
    indegree = {name: len(source.depends) for name, source in sources.items()}
    ready = [
        (source.priority, source.use_index, name)
        for name, source in sources.items()
        if not indegree[name]
    ]
    heapq.heapify(ready)
    for name, source in sources.items():
        for dep in source.depends:
            if dep not in sources:
                raise _source_error(
                    source.pkg,
                    source.file,
                    "DEPENDS",
                    f"pkg {dep!r} is not in the effective use list",
                    hint=f"declare {dep!r} in pkgs and add use({dep!r}) to this simulator",
                )
            dependents[dep].append(name)
    ordered = []
    while ready:
        _, _, name = heapq.heappop(ready)
        ordered.append(sources[name])
        for child in dependents[name]:
            indegree[child] -= 1
            if not indegree[child]:
                source = sources[child]
                heapq.heappush(ready, (source.priority, source.use_index, child))
    if len(ordered) != len(sources):
        name = next(name for name in sources if indegree[name])
        chain: dict[str, int] = {}
        while name not in chain:
            chain[name] = len(chain)
            name = next(dep for dep in sources[name].depends if indegree[dep])
        cycle = [*list(chain)[chain[name] :], name]
        source = sources[name]
        raise _source_error(source.pkg, source.file, "DEPENDS", f"cycle: {' -> '.join(cycle)}")
    return ordered


class _PkgCollector:
    def __init__(
        self, config: Config, sources: list[PkgSource], *, onboard_root: Path | None = None
    ) -> None:
        self.project = (onboard_root or config.root).resolve()
        self.managed = self.project / ".solouvm"
        pkgs = (source.pkg for source in sources) if onboard_root else (config.pkgs or {}).values()
        self.roots = sorted(pkgs, key=lambda pkg: -len(pkg.root.parts))
        self.onboard = onboard_root is not None
        self.literal_entries: dict[str, list[str]] = {}
        self.expansions: dict[str, list[str]] = {}
        self.result = PkgResolution(sources)
        self.identities: dict[tuple[int, int], PkgInput] = {}
        self.case_paths: dict[str, Path] = {}
        self.explicit_defines = {item.split("=", 1)[0] for item in config.defines}
        self.defines: dict[tuple[str | None, str], dict[str, PkgDirective]] = {}
        self.includes: set[tuple[str | None, Path]] = set()
        self.option_values: dict[tuple[str | None, str], PkgDirective] = {}

    def _relative(self, raw: str, base: Path, origin: Path, field_name: str) -> Path:
        path = Path(raw)
        if (
            not raw
            or path.is_absolute()
            or PureWindowsPath(raw).anchor
            or any(char in raw for char in "$~\r\n\0")
        ):
            raise _source_error(
                self.source.pkg,
                origin,
                field_name,
                f"expected a pkg-relative path, got {raw!r}",
                hint=_PATH_MIGRATION,
            )
        return base / path

    def _input(
        self,
        candidate: Path,
        group: str,
        origin: Path,
        field_name: str,
        *,
        globbed: bool = False,
    ) -> PkgInput | None:
        pkg = self.source.pkg
        lexical = Path(os.path.normpath(candidate))
        if not lexical.is_relative_to(pkg.root):
            raise _source_error(
                pkg, origin, field_name, f"path escapes pkg root: {candidate}", hint=_PATH_MIGRATION
            )
        reason = self._exclusion(lexical, origin, field_name, globbed)
        if reason:
            self.result.excluded.append(
                PkgInput(
                    lexical,
                    lexical.relative_to(pkg.root).as_posix(),
                    pkg,
                    group,
                    self.source.priority,
                    origin,
                    f"excluded:{reason}",
                )
            )
            return None
        try:
            resolved = candidate.resolve()
        except (OSError, RuntimeError) as exc:
            raise _source_error(
                pkg, origin, field_name, f"cannot resolve {candidate}: {exc}"
            ) from exc
        if not resolved.is_relative_to(pkg.root):
            raise _source_error(
                pkg, origin, field_name, f"path escapes pkg root: {candidate}", hint=_PATH_MIGRATION
            )
        item = PkgInput(
            resolved,
            resolved.relative_to(pkg.root).as_posix(),
            pkg,
            group,
            self.source.priority,
            origin,
            "outside-root" if pkg.external else "-",
        )
        if resolved != lexical and (
            reason := self._exclusion(resolved, origin, field_name, globbed)
        ):
            self.result.excluded.append(replace(item, note=f"excluded:{reason}"))
            return None
        return item

    def _exclusion(self, path: Path, origin: Path, field_name: str, globbed: bool) -> str | None:
        pkg = self.source.pkg
        owner = next(other for other in self.roots if path.is_relative_to(other.root))
        if ".solouvm" in path.relative_to(pkg.root).parts or (
            path.is_relative_to(self.managed) and pkg.git is None
        ):
            if not globbed:
                raise _source_error(pkg, origin, field_name, f"{path} is inside reserved .solouvm")
            return "ignored-dir"
        if owner != pkg and not globbed:
            raise _source_error(
                pkg,
                origin,
                field_name,
                f"{path} belongs to child pkg {owner.name!r}",
                hint=f"reference pkg {owner.name!r} with use(...)",
            )
        return "child-pkg" if owner != pkg else None

    def _check_path(
        self, item: PkgInput, field_name: str, *, directory: bool = False
    ) -> os.stat_result:
        path = item.path
        try:
            valid = path.is_dir() if directory else path.is_file()
            if not valid or not os.access(path, os.R_OK | (os.X_OK if directory else 0)):
                _raise_unreadable_path()
            stat = path.stat()
        except OSError as exc:
            raise _source_error(
                item.pkg,
                item.origin,
                field_name,
                f"{path}: {exc}",
                hint=_MIRROR_HINT if item.pkg.external else None,
            ) from exc
        for part in (path, *path.parents):
            folded = str(part).casefold()
            previous = self.case_paths.setdefault(folded, part)
            if previous != part:
                raise _source_error(
                    item.pkg,
                    item.origin,
                    field_name,
                    f"case-insensitive path collision: {previous} and {part}",
                )
        return stat

    def _claim(self, item: PkgInput, field_name: str) -> bool:
        stat = self._check_path(item, field_name)
        previous = self.identities.setdefault((stat.st_dev, stat.st_ino), item)
        if previous is item:
            return True
        if previous.pkg.name != item.pkg.name:
            error = _source_error(
                item.pkg,
                item.origin,
                field_name,
                f"excluded:duplicate {item.path} is the same physical file "
                f"as {previous.path} in pkg {previous.pkg.name!r}",
            )
            raise PkgInputError(error, replace(item, note="excluded:duplicate"))
        self.result.excluded.append(replace(item, note=f"dup-of:{previous.pkg_path}"))
        return False

    def _files(self, raw: str, base: Path, origin: Path, group: str) -> None:
        candidate = self._relative(raw, base, origin, "FILES")
        if not any(char in raw for char in "*?["):
            hits = [candidate]
            globbed = False
        else:
            parts = Path(raw).parts
            index = next(
                index for index, part in enumerate(parts) if any(char in part for char in "*?[")
            )
            prefix = base.joinpath(*parts[:index])
            if ".." in parts[index:]:
                raise _source_error(
                    self.source.pkg,
                    origin,
                    "FILES",
                    f"'..' after a wildcard: {raw!r}",
                    hint=_PATH_MIGRATION,
                )
            prefix_item = self._input(prefix, group, origin, "FILES", globbed=True)
            if prefix_item is None:
                return
            try:
                hits = sorted(
                    (hit for hit in prefix.glob(str(Path(*parts[index:]))) if hit.is_file()),
                    key=Path.as_posix,
                )
            except (OSError, ValueError) as exc:
                raise _source_error(
                    self.source.pkg, origin, "FILES", f"invalid glob {raw!r}: {exc}"
                ) from exc
            if not hits:
                raise _source_error(
                    self.source.pkg, origin, "FILES", f"glob matched no files: {raw!r}"
                )
            globbed = True
            if self.onboard:
                literal = self._literal_path(prefix, prefix_item.path, *parts[index:])
                self._literal(group, literal)
        for hit in hits:
            item = self._input(hit, group, origin, "FILES", globbed=globbed)
            if item is None:
                continue
            if self.onboard and not globbed:
                self._literal(group, self._literal_path(hit, item.path))
            if self._claim(item, "FILES"):
                self.result.entries.append(item)

    def _define(self, value: str, origin: Path, group: str, *, public: bool = False) -> None:
        name = value.split("=", 1)[0]
        if not name or any(char in value for char in "\r\n\0"):
            raise _source_error(self.source.pkg, origin, "DEFINES", f"invalid macro {value!r}")
        if name in self.explicit_defines and not public:
            return
        directive = PkgDirective(value, self.source.pkg.name, origin, group, public=public)
        declarations = self.defines.setdefault((self.source.lib_name, name), {})
        for previous in declarations.values():
            if previous.value != value and previous.pkg != directive.pkg:
                raise _source_error(
                    self.source.pkg,
                    origin,
                    "DEFINES",
                    f"macro {name!r} conflicts with pkg {previous.pkg!r}: "
                    f"{previous.value!r} vs {value!r}",
                )
        if public or value not in declarations:
            declarations[value] = directive
            self.result.directives["defines"].append(directive)

    def _incdir(
        self, raw: str, base: Path, origin: Path, group: str, field_name: str
    ) -> PkgInput | None:
        candidate = self._relative(raw, base, origin, field_name)
        item = self._input(candidate, group, origin, field_name)
        if item is not None and (self.source.lib_name, item.path) not in self.includes:
            self._check_path(item, field_name, directory=True)
            self.includes.add((self.source.lib_name, item.path))
            self.result.directives["incdirs"].append(
                PkgDirective(item.pkg_path, item.pkg.name, origin, group, item)
            )
        return item

    def _options(self) -> None:
        source = self.source
        try:
            tokens = [token for raw in _strings(source, "OPTIONS") for token in shlex.split(raw)]
        except ValueError as exc:
            raise _source_error(source.pkg, source.file, "OPTIONS", str(exc)) from exc
        index = 0
        while index < len(tokens):
            token = tokens[index]
            index += 1
            key, _, attached = token.partition("=")
            value = None
            if key in {"-timescale", "-ntb_opts"}:
                if attached:
                    value = attached
                elif index < len(tokens) and not tokens[index].startswith("-"):
                    value = tokens[index]
                    index += 1
                else:
                    raise _source_error(
                        source.pkg, source.file, "OPTIONS", f"{key} needs an argument"
                    )
            directive = PkgDirective(
                token if value is None else f"{key} {value}", source.pkg.name, source.file, "-"
            )
            if value is not None and (key == "-timescale" or value.startswith("uvm-")):
                previous = self.option_values.setdefault((source.lib_name, key), directive)
                if previous is not directive:
                    if previous.value != directive.value:
                        raise _source_error(
                            source.pkg,
                            source.file,
                            "OPTIONS",
                            f"{key} conflicts with pkg {previous.pkg!r}: "
                            f"{previous.value!r} vs {directive.value!r}",
                        )
                    continue
            self.result.directives["options"].append(directive)

    def _dotf(self, item: PkgInput, base: Path, stack: tuple[Path, ...]) -> None:
        if item.path in stack or len(stack) >= MAX_DEPTH:
            raise _source_error(
                item.pkg, item.origin, "FILES", f"cyclic or too deeply nested .f: {item.path}"
            )
        self._check_path(item, "FILES")
        try:
            located = located_tokens(item.path)
        except (OSError, UnicodeError) as exc:
            raise _source_error(item.pkg, item.path, "FILES", str(exc)) from exc
        except ConfigError as exc:
            raise ConfigError(
                f"pkg {item.pkg.name!r} FILES: {exc.message}", file=item.path, line=exc.line
            ) from exc
        self.result.filelists.add(item.path)
        self._walk(
            [token for token, _ in located],
            base,
            item.path,
            item.group,
            (*stack, item.path),
            lines=[line for _, line in located],
        )

    def _onboard_path(
        self, raw: str, base: Path, origin: Path, group: str, line: int | None
    ) -> str:
        if not self.onboard or line is None or "$" not in raw:
            return raw
        from solouvm.config.load import expand_env

        try:
            expanded = expand_env(raw)
        except ConfigError as exc:
            raise ConfigError(
                f"undefined environment variable: {exc.message}",
                hint="set the variable in the A-side shell before running init",
            ) from exc
        self.expansions.setdefault(group, []).append(
            f"{origin}:{line}: expandable environment path {raw!r} -> {expanded!r}"
        )
        path = Path(expanded)
        if path.is_absolute():
            if not path.is_relative_to(self.project):
                try:
                    path = path.resolve()
                except (OSError, RuntimeError) as exc:
                    raise ConfigError(f"cannot resolve {expanded!r}: {exc}") from exc
            if path.is_relative_to(self.project):
                up = Path(*(".." for _ in base.relative_to(self.project).parts))
                return (up / path.relative_to(self.project)).as_posix()
        return expanded

    def _literal_path(self, candidate: Path, resolved: Path, *pattern: str) -> str:
        path = resolved if ".." in candidate.parts else candidate
        relative = path.relative_to(self.source.pkg.root).joinpath(*pattern).as_posix()
        return f"./{relative}" if relative.startswith(("-", "+")) else relative

    def _literal(self, group: str, *tokens: str) -> None:
        if self.onboard:
            self.literal_entries.setdefault(group, []).append(shlex.join(tokens))

    def _walk(
        self,
        tokens: list[str],
        base: Path,
        origin: Path,
        group: str,
        stack: tuple[Path, ...] = (),
        *,
        lines: list[int] | None = None,
    ) -> None:
        index = 0
        while index < len(tokens):
            token = tokens[index]
            line = lines[index] if lines is not None else None
            index += 1
            arg = None
            if token in {"-f", "-F", "-v"} and index < len(tokens):
                if not tokens[index].startswith(("-", "+")):
                    arg = tokens[index]
                    index += 1
            elif token == "-y" and index < len(tokens):
                arg = tokens[index]
                if self.source.lib_name and not arg.startswith(("-", "+")):
                    index += 1
            try:
                self._walk_token(token, arg, base, origin, group, stack, line)
            except ConfigError as exc:
                if exc.line is None and line is not None:
                    exc.file = str(origin)
                    exc.line = line
                elif exc.line is None and self.onboard:
                    exc.line = 1
                raise

    def _walk_token(
        self,
        token: str,
        arg: str | None,
        base: Path,
        origin: Path,
        group: str,
        stack: tuple[Path, ...],
        line: int | None,
    ) -> None:
        pkg = self.source.pkg
        if token == "-y" or token.startswith("-y="):
            argument = token.partition("=")[2] or arg or ""
            if self.source.lib_name:
                if not argument or argument.startswith(("-", "+")):
                    raise _source_error(pkg, origin, "FILES", "-y needs a directory")
                item = self._input(
                    self._relative(argument, base, origin, "FILES"), group, origin, "FILES"
                )
                if item is not None:
                    self._check_path(item, "FILES", directory=True)
                    self.result.directives["libs"].append(
                        PkgDirective(f"-y {item.pkg_path}", pkg.name, origin, group, item)
                    )
                return
            item = PkgInput(
                pkg.root / argument,
                argument,
                pkg,
                group,
                self.source.priority,
                origin,
                "excluded:unsupported",
            )
            error = _source_error(
                pkg,
                origin,
                "FILES",
                f"excluded:unsupported -y directory {argument!r}",
                hint='FILES = ["-y vendor"] → put FILES = ["*.v"] in vendor/filelist.py '
                'and select use("vendor") from pkgs={"vendor": {"path": "vendor"}}',
            )
            raise PkgInputError(error, item)
        if token in {"-f", "-F", "-v"}:
            if arg is None:
                raise _source_error(pkg, origin, "FILES", f"{token} needs a path")
            arg = self._onboard_path(arg, base, origin, group, line)
            candidate = self._relative(arg, base, origin, "FILES")
            item = self._input(candidate, group, origin, "FILES")
            if item is None:
                return
            if token in {"-f", "-F"}:
                self._dotf(item, item.path.parent if token == "-F" else item.pkg.root, stack)
            else:
                if self.onboard:
                    self._literal(group, "-v", self._literal_path(candidate, item.path))
                if self._claim(item, "FILES"):
                    self.result.directives["libs"].append(
                        PkgDirective(f"-v {item.pkg_path}", item.pkg.name, origin, group, item)
                    )
        elif token.startswith("+incdir+"):
            for raw in token.removeprefix("+incdir+").split("+"):
                value = self._onboard_path(raw, base, origin, group, line)
                item = self._incdir(value, base, origin, group, "FILES")
                if self.onboard and item is not None:
                    relative = self._literal_path(base / value, item.path)
                    self._literal(group, f"+incdir+{relative}")
        elif token.startswith("+define+"):
            for value in token.removeprefix("+define+").split("+"):
                self._define(value, origin, group)
            self._literal(group, token)
        elif token.startswith("+libext+"):
            self.result.directives["libs"].append(PkgDirective(token, pkg.name, origin, group))
            self._literal(group, token)
        elif token.startswith(("-", "+")):
            raise _source_error(
                pkg,
                origin,
                "FILES",
                f"unsupported option {token!r}",
                hint="move simulator flags out of the .f and into --compile-opts",
            )
        else:
            value = self._onboard_path(token, base, origin, group, line)
            self._files(value, base, origin, group)

    def collect(self, config: Config) -> PkgResolution:
        for source in self.result.sources:
            self.source = source
            pkg = source.pkg
            self.result.filelists.add(source.file.resolve())
            for raw in _strings(source, "INCDIRS"):
                self._incdir(raw, pkg.root, source.file, "-", "INCDIRS")
            for value in _strings(source, "DEFINES"):
                self._define(value, source.file, "-")
            for value in _strings(source, "PUBLIC_DEFINES"):
                self._define(value, source.file, "-", public=True)
            self._options()
            if pkg.dotf is not None:
                item = self._input(pkg.dotf, "rtl", source.file, "dotf")
                if item is not None:
                    self._dotf(item, pkg.root, ())
            for group, entries in source.groups.items():
                for raw in entries:
                    if not isinstance(raw, str) or not raw.strip():
                        raise _source_error(
                            pkg, source.file, "FILES", f"expected a non-empty string, got {raw!r}"
                        )
                    try:
                        tokens = shlex.split(raw)
                    except ValueError as exc:
                        raise _source_error(pkg, source.file, "FILES", str(exc)) from exc
                    self._walk(tokens, pkg.root, source.file, group)
        config_file = self.project / "solouvm.conf.py"
        for key in ("incdirs", "defines"):
            for value in dict.fromkeys(getattr(config, key)):
                if key == "incdirs" and not any(char in value for char in "$~"):
                    try:
                        path = (self.project / value).resolve()
                    except (OSError, RuntimeError) as exc:
                        raise ConfigError(
                            f"incdirs: cannot resolve {value!r}: {exc}", file=config_file
                        ) from exc
                    if (None, path) in self.includes:
                        continue
                    self.includes.add((None, path))
                self.result.directives[key].append(PkgDirective(value, None, config_file, "-"))
        return self.result


def resolve_pkgs(config: Config) -> PkgResolution:
    """Resolve the selected package view without fetching repos or writing build state."""
    with runtime.simulator_context(config.profile):
        resolution = _PkgCollector(config, _ordered(_load_sources(config))).collect(config)
    if any(item.public for item in resolution.directives["defines"]):
        units = [resolution.compile_unit(name) for name in (*resolution.library_deps, None)]
        for unit in units:
            declared: dict[str, list[PkgDirective]] = {}
            for item in unit.directives["defines"]:
                declared.setdefault(item.value.partition("=")[0], []).append(item)
            for name, items in declared.items():
                exported = next((item for item in items if item.public), None)
                if exported is None:
                    continue
                explicit = [
                    PkgDirective(value, None, config.root / "solouvm.conf.py", "-")
                    for build in config.builds.values()
                    for value in [*config.defines, *build.defines]
                    if value.partition("=")[0] == name
                ]
                for item in [*items, *explicit]:
                    if exported.value != item.value:
                        owner = f"pkg {item.pkg!r}" if item.pkg else "project/build defines"
                        raise ConfigError(
                            f"pkg {exported.pkg!r} PUBLIC_DEFINES: macro {name!r} conflicts "
                            f"with {owner}: {exported.value!r} vs {item.value!r}",
                            file=item.origin,
                        )
    for source in resolution.sources:
        if source.lib_name is None:
            continue
        inputs = [
            *resolution.entries,
            *(item.path for item in resolution.directives["libs"] if item.path is not None),
        ]
        owned = [item for item in inputs if item.pkg.name == source.pkg.name]
        if any(item.group == "top" for item in owned):
            raise _source_error(
                source.pkg,
                source.file,
                "LIB",
                f"library {source.lib_name!r} contains top group inputs",
            )
        if not owned:
            raise _source_error(
                source.pkg,
                source.file,
                "LIB",
                f"empty library {source.lib_name!r}: no source, -v or -y input",
            )
    return resolution


def preflight_onboard_filelist(
    config: Config, root: Path, *, expand_paths: bool = True
) -> tuple[dict[str, list[str]], list[str]]:
    """Validate staged groups against the existing project's files without writing there."""
    root = root.resolve()
    with runtime.simulator_context(config.profile):
        sources = list(_load_sources(config).values())
        sources = [
            replace(source, pkg=replace(source.pkg, root=root), file=root / source.file.name)
            for source in sources
        ]
        collector = _PkgCollector(config, sources, onboard_root=root)
        collector.onboard = expand_paths
        collector.collect(config)
    groups = {}
    messages = []
    for source in sources:
        for group, entries in source.groups.items():
            if group not in collector.expansions:
                groups[group] = entries
                continue
            messages.extend(collector.expansions[group])
            if literals := collector.literal_entries.get(group):
                groups[group] = literals
            else:
                messages.append(f"warning: skipping empty group {group!r} after .f expansion")
    return groups, messages
