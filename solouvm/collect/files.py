"""Collect the ordered, grouped compile file list from ``filelist.py`` (config.md §4)."""

from __future__ import annotations

import contextlib
import glob
import os
import posixpath
import re
import runpy
import shlex
import sys
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from solouvm.collect.dotf import MAX_DEPTH, _tokens, join_base, walk_dotf
from solouvm.config.schema import RootDirConfig, normalize_relative_dir, resolve_rootdir_path
from solouvm.errors import ConfigError

GROUPS = ("rtl", "tb", "top")  # 合并清单按此顺序拼接（F-04）
PACKAGE_GROUPS = ("rtl", "tb")
DEFAULT_FILELIST_PRIORITY = 100
FILELIST_NAME = "filelist.py"

_MAGIC_RE = re.compile(r"[*?[]")


@dataclass
class FileEntry:
    path: str
    group: str
    source: str  # 来自哪个条目或哪个 .f，供 solouvm files 显示（F-10）
    outside_root: bool = False  # 根外绝对路径：B 上必须存在相同路径（F-07）
    priority: int = DEFAULT_FILELIST_PRIORITY
    origin: str = FILELIST_NAME


@dataclass(frozen=True)
class LoadedFilelist:
    spec: dict | list
    priority: int
    depends: tuple[str, ...]
    path: Path
    pkg_metadata: dict[str, object] = field(default_factory=dict, repr=False, compare=False)


@dataclass(frozen=True)
class ProjectFilelist:
    rel_dir: str
    root_dir: Path
    meta: LoadedFilelist
    name: str | None = None


DIRECTIVE_KINDS = ("incdirs", "defines", "libs")


@dataclass
class FileListSource:
    source: str
    kind: str
    priority: int
    counts: dict[str, int] = field(default_factory=lambda: dict.fromkeys((*GROUPS, *DIRECTIVE_KINDS), 0))


@dataclass(frozen=True)
class FileDirective:
    group: str
    value: str
    source: str
    priority: int


@dataclass
class FileList:
    groups: dict[str, list[str]]
    incdirs: dict[str, list[str]]
    defines: dict[str, list[str]]
    entries: list[FileEntry]
    # -v / -y / +libext+：M1 只记录不展开，每项是一条完整的 .f 写法，如 "-v lib.v"
    libs: dict[str, list[str]] = field(default_factory=dict)
    sources: list[FileListSource] = field(default_factory=list)
    directives: dict[str, list[FileDirective]] = field(default_factory=dict)

    @property
    def files(self) -> list[str]:
        """All files in rtl -> tb -> top order (the merged ``filelist.f``)."""
        return [path for group in GROUPS for path in self.groups.get(group, [])]

    @property
    def outside_root(self) -> list[FileEntry]:
        return [entry for entry in self.entries if entry.outside_root]


def _parse_priority(raw: object, path: Path) -> int:
    if raw is None:
        return DEFAULT_FILELIST_PRIORITY
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ConfigError(
            f"{FILELIST_NAME}: PRIORITY must be an int, got {raw!r}",
            code="CFG_INVALID",
            file=path,
        )
    return raw


def _parse_depends(raw: object, path: Path) -> tuple[str, ...]:
    if raw is None:
        return ()
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise ConfigError(
            f"{FILELIST_NAME}: DEPENDS must be a sequence of package names, got {raw!r}",
            code="CFG_INVALID",
            file=path,
        )
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ConfigError(
                f"{FILELIST_NAME}: DEPENDS entries must be non-empty strings, got {item!r}",
                code="CFG_INVALID",
                file=path,
            )
        name = item.strip()
        if "\n" in name or "\r" in name:
            raise ConfigError(
                f"{FILELIST_NAME}: DEPENDS entry {item!r} cannot contain newlines",
                code="CFG_INVALID",
                file=path,
            )
        if name not in out:
            out.append(name)
    return tuple(out)


def load_filelist_meta(root: Path, *, pkg_model: bool = False) -> LoadedFilelist:
    """Execute ``<root>/filelist.py`` and return spec together with PRIORITY and DEPENDS."""
    path = Path(root) / FILELIST_NAME
    if not path.is_file():
        raise ConfigError(f"{FILELIST_NAME} not found in {root}", code="FILES_MISSING")
    sys.path.insert(0, str(path.parent))
    try:
        namespace = runpy.run_path(str(path), run_name="__solouvm_filelist__")
        func = namespace.get("files")
        spec = func() if callable(func) else None
    except BaseException as exc:
        if isinstance(exc, KeyboardInterrupt):
            raise
        last = traceback.format_exception_only(type(exc), exc)[-1].strip()
        raise ConfigError(
            f"{FILELIST_NAME} raised an exception: {last}", code="CFG_LOAD_FAILED", file=path
        ) from exc
    finally:
        with contextlib.suppress(ValueError):
            sys.path.remove(str(path.parent))

    if spec is None:
        if "FILES" not in namespace:
            raise ConfigError(
                f"{FILELIST_NAME} must define FILES or files()", code="CFG_LOAD_FAILED", file=path
            )
        spec = namespace["FILES"]

    priority = _parse_priority(namespace.get("PRIORITY"), path)
    depends = _parse_depends(namespace.get("DEPENDS"), path)
    metadata = {
        key: namespace[key] for key in ("PRIORITY", "INCDIRS", "DEFINES", "OPTIONS", "LIB")
        if pkg_model and key in namespace
    }
    return LoadedFilelist(spec=spec, priority=priority, depends=depends, path=path, pkg_metadata=metadata)


def load_filelist(root: Path) -> dict | list:
    """Execute ``<root>/filelist.py`` and return ``files()`` or ``FILES``."""
    return load_filelist_meta(root).spec


def load_project_filelists(
    root: Path,
    filelist_dirs: Sequence[str] = (),
) -> list[ProjectFilelist]:
    """Load default ``<root>/filelist.py`` (if present) and append ``filelist_dirs``."""
    norm_root = Path(os.path.normpath(Path(root).absolute()))
    seen_dirs: set[Path] = set()
    staged: list[tuple[int, int, ProjectFilelist]] = []

    root_fl = norm_root / FILELIST_NAME
    if root_fl.is_file():
        meta = load_filelist_meta(norm_root)
        seen_dirs.add(norm_root.resolve())
        staged.append(
            (meta.priority, 0, ProjectFilelist(rel_dir=".", root_dir=norm_root, meta=meta))
        )
    elif not filelist_dirs:
        raise ConfigError(f"{FILELIST_NAME} not found in {root}", code="FILES_MISSING")

    for idx, raw_dir in enumerate(filelist_dirs, start=1):
        clean = normalize_relative_dir("filelist_dirs", raw_dir)
        dir_path = Path(os.path.normpath(norm_root / clean))
        if not dir_path.is_dir():
            raise ConfigError(
                f"filelist_dirs entry {raw_dir!r} does not exist: {dir_path}",
                code="FILES_MISSING",
                hint="check CFG['filelist_dirs'] in solouvm.conf.py",
            )
        resolved = dir_path.resolve()
        if resolved in seen_dirs:
            continue
        try:
            meta = load_filelist_meta(dir_path)
        except ConfigError as exc:
            if exc.code == "FILES_MISSING":
                raise ConfigError(
                    f"{FILELIST_NAME} not found in filelist_dirs entry {clean!r} ({dir_path})",
                    code="FILES_MISSING",
                    file=dir_path / FILELIST_NAME,
                    hint=f"create {clean}/{FILELIST_NAME} or update CFG['filelist_dirs']",
                ) from None
            raise
        seen_dirs.add(resolved)
        staged.append(
            (meta.priority, idx, ProjectFilelist(rel_dir=clean, root_dir=dir_path, meta=meta))
        )

    if not staged:
        raise ConfigError(
            f"{FILELIST_NAME} not found in {root} or filelist_dirs",
            code="FILES_MISSING",
        )
    staged.sort(key=lambda item: (item[0], item[1]))
    return [item[2] for item in staged]


def collect_files(root: Path, spec: dict | list) -> FileList:
    """Expand ``spec`` (``FILES``) into a :class:`FileList`; paths are relative to ``root``."""
    collector = _Collector(Path(root))
    collector.add_spec(spec, base_dir=collector.root)
    return collector.finalize()


def load_rootdir_filelists(
    root: Path, rootdirs: Mapping[str, RootDirConfig]
) -> list[ProjectFilelist]:
    """Load named filelists by effective priority and append the optional project filelist."""
    project_root = root.resolve()
    filelists = []
    for name, config in rootdirs.items():
        directory = resolve_rootdir_path(root, config.path, f"rootdirs.{name}.path")
        filelist = directory / FILELIST_NAME
        if not directory.is_dir() or not filelist.is_file():
            raise ConfigError(
                f"rootdir {name!r} is missing its directory or {FILELIST_NAME}: {filelist}",
                code="FILES_MISSING",
                file=filelist,
            )
        if not filelist.resolve().is_relative_to(directory):
            raise ConfigError(f"rootdir {name!r}: {filelist} resolves outside {directory}")
        meta = load_filelist_meta(directory)
        if config.priority is not None:
            meta = LoadedFilelist(meta.spec, config.priority, meta.depends, meta.path)
        rel_dir = directory.relative_to(project_root).as_posix()
        filelists.append(ProjectFilelist(rel_dir, directory, meta, name))
    filelists.sort(key=lambda entry: entry.meta.priority)
    if (root / FILELIST_NAME).is_file() and all(entry.rel_dir != "." for entry in filelists):
        filelists.append(ProjectFilelist(".", root, load_filelist_meta(root)))
    return filelists


class _Collector:
    def __init__(self, root: Path) -> None:
        self.root = Path(os.path.normpath(root.absolute()))
        self.resolved_root = self.root.resolve()
        self.result = FileList(
            groups={g: [] for g in GROUPS},
            incdirs={g: [] for g in GROUPS},
            defines={g: [] for g in GROUPS},
            entries=[],
            libs={g: [] for g in GROUPS},
            directives={kind: [] for kind in DIRECTIVE_KINDS},
        )
        self.seen: set[str] = set()
        self.missing: list[str] = []
        self.root_file_owners: dict[Path, str] = {}
        self.seen_root_files: set[Path] = set()

    def add_spec(
        self,
        spec: dict | list,
        *,
        base_dir: Path,
        source_prefix: str = "",
        allowed_groups: tuple[str, ...] = GROUPS,
        use_base_for_dash_f: bool = False,
        prefer_relative: bool = True,
        origin: str = FILELIST_NAME,
        source_kind: str = "project",
        priority: int = DEFAULT_FILELIST_PRIORITY,
        rootdir_name: str | None = None,
    ) -> None:
        resolved_base = Path(os.path.normpath(base_dir.absolute()))
        self.source = FileListSource(origin, source_kind, priority)
        self.result.sources.append(self.source)
        self.rootdir_name = rootdir_name
        self.scope_root = base_dir.resolve() if rootdir_name is not None else None
        for group, entries in _groups(spec).items():
            if group not in allowed_groups:
                continue
            for entry in entries:
                self._entry(
                    group,
                    entry,
                    base_dir=resolved_base,
                    source_prefix=source_prefix,
                    use_base_for_dash_f=use_base_for_dash_f,
                    prefer_relative=prefer_relative,
                )

    def finalize(self) -> FileList:
        if self.missing:
            raise ConfigError(
                "file list entries matched nothing:\n" + "\n".join(self.missing),
                code="FILES_MISSING",
            )
        return self.result

    # ------------------------------------------------------------ filelist.py 里的一个条目

    def _entry(
        self,
        group: str,
        entry: object,
        *,
        base_dir: Path,
        source_prefix: str,
        use_base_for_dash_f: bool,
        prefer_relative: bool,
        dotf_stack: tuple[Path, ...] = (),
        tokens: list[str] | None = None,
        entry_source: str | None = None,
    ) -> None:
        if not isinstance(entry, str) or not entry.strip():
            raise ConfigError(
                f"FILES[{group!r}]: entries must be non-empty strings, got {entry!r}",
                code="CFG_INVALID",
            )
        try:
            if tokens is None:
                tokens = shlex.split(entry)
        except ValueError as exc:
            raise ConfigError(f"FILES[{group!r}]: cannot parse {entry!r}: {exc}") from None
        i = 0
        while i < len(tokens):
            token = tokens[i]
            if token in ("-f", "-F", "-v", "-y"):
                if i + 1 >= len(tokens):
                    raise ConfigError(
                        f"FILES[{group!r}]: option {token} in {entry!r} needs an argument"
                    )
                raw_arg = tokens[i + 1]
                arg = self._join(base_dir, raw_arg)
                i += 2
                arg_is_rel = prefer_relative and not os.path.isabs(raw_arg) and "$" not in raw_arg
                if token in ("-v", "-y"):
                    if token == "-v" and self.scope_root is not None:
                        key = self._checked_path(arg)
                        if key.is_file():
                            self._claim_root_file(key)
                    self._lib(group, f"{token} {self._norm(arg, prefer_relative=arg_is_rel)[0]}")
                elif self.scope_root is not None:
                    self._rootdir_dotf(
                        group, entry, Path(arg), token == "-F", source_prefix, dotf_stack
                    )
                else:
                    self._dotf(
                        group,
                        entry,
                        Path(arg),
                        relative_to_dotf=token == "-F",
                        base_dir=base_dir,
                        source_prefix=source_prefix,
                        use_base_for_dash_f=use_base_for_dash_f,
                        prefer_relative=arg_is_rel,
                    )
                continue
            i += 1
            if token.startswith(("+incdir+", "+define+", "+libext+")):
                self._plus(group, token, base_dir, prefer_relative=prefer_relative)
            elif token.startswith(("-", "+")):
                raise ConfigError(f"FILES[{group!r}]: unsupported option {token!r} in {entry!r}")
            else:
                src = entry_source or f"{source_prefix}{entry}"
                self._path(
                    group,
                    token,
                    source=src,
                    label=f"{group}: {token} (from {src})" if entry_source else f"{group}: {src}",
                    base=base_dir,
                    prefer_relative=prefer_relative,
                )

    def _rootdir_dotf(
        self,
        group: str,
        entry: str,
        path: Path,
        relative_to_dotf: bool,
        source_prefix: str,
        stack: tuple[Path, ...],
    ) -> None:
        key = self._checked_path(str(path))
        if key in stack:
            chain = " -> ".join(str(item) for item in (*stack, key))
            raise ConfigError(f"cyclic .f include: {chain}")
        if len(stack) >= MAX_DEPTH:
            raise ConfigError(f".f files nested deeper than {MAX_DEPTH} levels at {path}")
        if not key.is_file():
            self.missing.append(f"{group}: {source_prefix}{entry} (.f file not found: {path})")
            return
        assert self.scope_root is not None
        self._entry(
            group,
            entry,
            base_dir=path.parent if relative_to_dotf else self.scope_root,
            source_prefix=source_prefix,
            use_base_for_dash_f=True,
            prefer_relative=True,
            dotf_stack=(*stack, key),
            tokens=_tokens(key),
            entry_source=f"{source_prefix}{self._norm(str(path))[0]}",
        )

    def _dotf(
        self,
        group: str,
        entry: str,
        path: Path,
        *,
        relative_to_dotf: bool,
        base_dir: Path,
        source_prefix: str,
        use_base_for_dash_f: bool,
        prefer_relative: bool,
    ) -> None:
        try:
            items = walk_dotf(
                path,
                relative_to_dotf=relative_to_dotf,
                base_dir=base_dir if use_base_for_dash_f else None,
            )
        except ConfigError as exc:
            if exc.code != "FILES_MISSING":
                raise
            self.missing.append(f"{group}: {source_prefix}{entry} ({exc.message})")
            return
        i = 0
        while i < len(items):
            token, dotf, joined = items[i]
            source = f"{source_prefix}{self._norm(str(dotf), prefer_relative=prefer_relative)[0]}"
            if token in ("-v", "-y"):
                arg_path, _, arg_joined = items[i + 1]
                norm_arg = self._norm(
                    arg_path,
                    prefer_relative=(prefer_relative and arg_joined),
                )[0]
                self._lib(group, f"{token} {norm_arg}")
                i += 2
                continue
            i += 1
            if token.startswith("+"):
                # walk_dotf 已把 +incdir+ 的目录拼好了基准目录
                self._plus(group, token, None, prefer_relative=(prefer_relative and joined))
            else:
                self._path(
                    group,
                    token,
                    source=source,
                    label=f"{group}: {token} (from {source})",
                    written_absolute=not joined,
                    prefer_relative=(prefer_relative and joined),
                )

    # ------------------------------------------------------------ 分类

    def _plus(
        self,
        group: str,
        token: str,
        base: Path | None,
        *,
        prefer_relative: bool = False,
    ) -> None:
        if token.startswith("+incdir+"):
            for item in filter(None, token.removeprefix("+incdir+").split("+")):
                use_rel = prefer_relative and (
                    base is None or (not os.path.isabs(item) and "$" not in item)
                )
                path = self._join(base, item) if base is not None else item
                norm_inc = self._norm(path, prefer_relative=use_rel)[0]
                self._directive("incdirs", group, norm_inc)
        elif token.startswith("+define+"):
            for item in filter(None, token.removeprefix("+define+").split("+")):
                self._directive("defines", group, item)
        else:
            self._lib(group, token)

    def _lib(self, group: str, item: str) -> None:
        self._directive("libs", group, item)

    def _directive(self, kind: str, group: str, value: str) -> None:
        values = getattr(self.result, kind)[group]
        if value not in values:
            values.append(value)
            self.source.counts[kind] += 1
            self.result.directives[kind].append(
                FileDirective(group, value, self._source_label(), self.source.priority)
            )

    def _source_label(self) -> str:
        return self.source.kind if self.rootdir_name is not None else self.source.source

    def _join(self, base: Path, token: str) -> str:
        return str(base / token) if self.scope_root is not None else join_base(base, token)

    def _checked_path(self, raw: str) -> Path:
        assert self.scope_root is not None
        if "$" in raw or "\x00" in raw:
            raise ConfigError(f"rootdir {self.rootdir_name!r}: expected a literal path: {raw!r}")
        try:
            resolved = (self.scope_root / raw).resolve()
        except (OSError, RuntimeError) as exc:
            raise ConfigError(f"rootdir {self.rootdir_name!r}: cannot resolve {raw!r}: {exc}") from None
        if not resolved.is_relative_to(self.scope_root):
            raise ConfigError(
                f"rootdir {self.rootdir_name!r}: {raw!r} resolves outside {self.scope_root}: {resolved}"
            )
        return resolved

    def _claim_root_file(self, path: Path) -> None:
        assert self.rootdir_name is not None
        owner = self.root_file_owners.setdefault(path, self.rootdir_name)
        if owner != self.rootdir_name:
            raise ConfigError(f"rootdirs {owner!r} and {self.rootdir_name!r} both list {path}")

    def _path(
        self,
        group: str,
        token: str,
        *,
        source: str,
        label: str,
        base: Path | None = None,
        written_absolute: bool | None = None,
        prefer_relative: bool = False,
    ) -> None:
        if "$" in token:
            if self.scope_root is not None:
                self._checked_path(token)
            # 环境变量原样保留，由 B 上的仿真器展开；A 无法检查是否存在
            self._add(group, token, source, outside=False)
            return
        if _MAGIC_RE.search(token):
            if self.scope_root is not None:
                prefix = []
                for part in Path(token).parts:
                    if _MAGIC_RE.search(part):
                        break
                    prefix.append(part)
                self._checked_path(str((base or self.scope_root).joinpath(*prefix)))
            if base is not None and not os.path.isabs(token):
                pattern = os.path.join(glob.escape(str(base)), token)
            else:
                pattern = token
            hits = [h for h in glob.glob(pattern, recursive=True) if os.path.isfile(h)]
            if not hits:
                self.missing.append(label)
                return
            use_rel = prefer_relative and not os.path.isabs(token)
            # glob 顺序不保证：按完整相对路径排序（N-11）
            for path, outside in sorted(self._norm(h, prefer_relative=use_rel) for h in hits):
                self._add(group, path, source, outside=outside)
            return
        full = self._join(base, token) if base is not None else token
        if written_absolute is None:
            written_absolute = os.path.isabs(token)
        use_rel = prefer_relative and not written_absolute
        path, outside = self._norm(full, prefer_relative=use_rel)
        # 用户直接写的根外绝对路径要求 B 上存在，A 上不一定有，不检查（F-07）
        if not (outside and written_absolute) and not os.path.isfile(full):
            self.missing.append(label)
            return
        self._add(group, path, source, outside=outside)

    def _add(self, group: str, path: str, source: str, *, outside: bool) -> None:
        if self.scope_root is not None:
            key = self.resolved_root / path
            self._claim_root_file(key)
            if key in self.seen_root_files:
                return
            self.seen_root_files.add(key)
        if path in self.seen:
            return  # 同一文件只保留第一次（连同第一次的 source）
        self.seen.add(path)
        self.result.groups[group].append(path)
        self.source.counts[group] += 1
        self.result.entries.append(
            FileEntry(path, group, source, outside, self.source.priority, self._source_label())
        )

    def _relpath_from_root(self, path: Path) -> str:
        rel_raw = os.path.relpath(str(path), str(self.root))
        try:
            rel_res = os.path.relpath(str(path.resolve()), str(self.resolved_root))
        except OSError:
            rel_res = rel_raw
        best = min((rel_raw, rel_res), key=lambda r: (len(Path(r).parts), len(r)))
        best = best.replace(os.sep, "/")
        if os.altsep:
            best = best.replace(os.altsep, "/")
        return posixpath.normpath(best)

    def _norm(self, raw: str, *, prefer_relative: bool = False) -> tuple[str, bool]:
        """Return (path, outside_root): in-root and relative parent paths stay POSIX-relative."""
        if self.scope_root is not None:
            return self._checked_path(raw).relative_to(self.resolved_root).as_posix(), False
        if "$" in raw:
            return raw, False
        path = Path(os.path.normpath(raw if os.path.isabs(raw) else self.root / raw))
        try:
            return path.relative_to(self.root).as_posix(), False
        except ValueError:
            pass
        try:
            # 符号链接（如 macOS 的 /var -> /private/var）展开后再判断一次
            return path.resolve().relative_to(self.resolved_root).as_posix(), False
        except ValueError:
            if prefer_relative:
                return self._relpath_from_root(path), False
            return str(path), True


def _groups(spec: object) -> dict[str, list]:
    if isinstance(spec, (list, tuple)):
        return {"rtl": list(spec)}
    if not isinstance(spec, dict):
        raise ConfigError(
            f"FILES must be a dict of groups or a list, got {type(spec).__name__}",
            code="CFG_INVALID",
        )
    bad = [g for g in spec if g not in GROUPS]
    if bad:
        raise ConfigError(
            f"unknown FILES group(s): {', '.join(map(repr, bad))}; "
            f"valid groups: {', '.join(GROUPS)}",
            code="CFG_INVALID",
        )
    out: dict[str, list] = {}
    for group in GROUPS:
        entries = spec.get(group, [])
        if isinstance(entries, str) or not isinstance(entries, (list, tuple)):
            raise ConfigError(
                f"FILES[{group!r}] must be a list of strings, got {entries!r}", code="CFG_INVALID"
            )
        out[group] = list(entries)
    return out
