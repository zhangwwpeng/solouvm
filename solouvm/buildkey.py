"""Build-key calculation and mtime/size/sha1 file cache (architecture.md §4.2, D-05, D-06)."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import posixpath
import re
import shlex
import tempfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from solouvm import __version__, hooks
from solouvm.backends.vcs import (
    LINK_VALUE_FLAGS,
    LINKER_FLAGS,
    is_link_input,
    option_groups,
    split_link_options,
    uses_builtin_uvm,
)
from solouvm.collect.files import GROUPS
from solouvm.collect.pkg import PkgInput
from solouvm.errors import ConfigError
from solouvm.gen.libraries import vcs_uvm_key
from solouvm.gen.pkg import PkgFileList, package_files, package_options
from solouvm.gen.placeholders import build_placeholders, expand_options
from solouvm.gen.scripts import VCS_LIB_SH
from solouvm.packages import IGNORED_DIRS, PACKAGES_DIR, _git_metadata, package_snapshot
from solouvm.paths import build_path, lib_build_path

if TYPE_CHECKING:
    from solouvm.backends.base import Backend
    from solouvm.collect.files import FileList
    from solouvm.config.pkg import Pkg
    from solouvm.config.schema import BuildConfig, Config

__all__ = [
    "BUILDKEY_LEN",
    "BuildKeyResult",
    "compute_build_key",
    "compute_build_keys",
    "strip_sv_comments",
]

BUILDKEY_LEN = 12
_CACHE_SCHEMA = 1
_CACHE_REL = Path(".solouvm") / "cache" / "hash.json"
_CHUNK_SIZE = 65536
_SHA1_HEX_LEN = 40
_SV_TOKEN_RE = re.compile(r"\x22(?:\x5c.|[^\x22\x5c\n])*\x22|//[^\n]*|/\*[\s\S]*?\*/")
_SV_INCLUDE_RE = re.compile(r"\x60\s*include\s*\x22([^\x22\r\n]+)\x22")
_SV_INCLUDE_DIRECTIVE = re.compile(r"`\s*include\b")
_C_SOURCE_SUFFIXES = {".c", ".cc", ".cpp", ".cxx", ".c++"}
_C_INCLUDE_RE = re.compile(r"^[ \t]*#[ \t]*include\b[ \t]*(.*)$", re.MULTILINE)
_C_HEADER_RE = re.compile(r'(?:"([^"]+)"|<([^>]+)>)')
_C_INCLUDE_FLAGS = ("-iquote", "-I", "-isystem")
_IGNORED_TREE_ENTRIES = IGNORED_DIRS | {".solouvm"}
_SEARCH_DIR_FLAGS = {"-y", "-ntb_incdir", "-I", "-L", "-sv_libpath"}
_INPUT_FILE_FLAGS = {"-f", "-F", "-v", "-P", "-libmap", "-sv_lib"}


def strip_sv_comments(text: str, *, blank_strings: bool = False) -> str:
    """Strip ``//`` and ``/* ... */`` comments while respecting SV string literals."""

    def _repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith('"'):
            return '""' if blank_strings else tok
        nl_count = tok.count("\n")
        return "\n" * nl_count if nl_count else " "

    return _SV_TOKEN_RE.sub(_repl, text)


def _scan_sv_includes(path: Path, reasons: list[str] | None = None) -> list[str]:
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        if reasons is not None:
            reasons.append(f"unreadable include source on A ({path}: {exc})")
        return []
    stripped = strip_sv_comments(raw, blank_strings=False)
    matches = list(_SV_INCLUDE_RE.finditer(stripped))
    if reasons is not None and len(_SV_INCLUDE_DIRECTIVE.findall(stripped)) > len(matches):
        reasons.append(f"nonliteral include in {path.name}")
    return [match[1].strip() for match in matches if match[1].strip()]


@dataclass
class BuildKeyResult:
    """Computed 12-char build keys per mode and any non-reusable reasons."""

    keys: dict[str, str]
    non_reusable: dict[str, list[str]]
    lib_keys: dict[str, dict[str, str]] = field(default_factory=dict)
    uvm_keys: dict[str, str] = field(default_factory=dict)
    unverified: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    native_keys: dict[str, str] = field(default_factory=dict)
    native_lib_keys: dict[str, dict[str, str]] = field(default_factory=dict)
    sync_fingerprints: dict[str, str] = field(default_factory=dict)
    native_checks: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)


class _HashCache:
    """Persistent stat-keyed sha1 cache under ``.solouvm/cache/hash.json``."""

    def __init__(self, root: Path) -> None:
        self.root = Path(os.path.normpath(root.absolute()))
        self.resolved_root = self.root.resolve()
        self.path = self.root / _CACHE_REL
        self.entries: dict[str, dict[str, object]] = {}
        self.fingerprints: dict[str, str] = {}
        self.package_trees: dict[tuple[Path, frozenset[Path]], tuple[str, str, list[str]]] = {}
        self.dirty = False
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError, UnicodeDecodeError):
            self.dirty = True
            return
        if not isinstance(data, dict) or data.get("schema") != _CACHE_SCHEMA:
            self.dirty = True
            return
        raw_entries = data.get("entries")
        if not isinstance(raw_entries, dict):
            self.dirty = True
            return
        for key, entry in raw_entries.items():
            if isinstance(key, str) and _is_valid_entry(entry):
                self.entries[key] = entry
            else:
                self.dirty = True

    def _cache_key(self, target: Path) -> str:
        norm = Path(os.path.normpath(target.absolute()))
        try:
            return norm.relative_to(self.root).as_posix()
        except ValueError:
            pass
        try:
            return norm.resolve().relative_to(self.resolved_root).as_posix()
        except ValueError:
            return str(norm)

    def file_sha1(self, target: Path) -> str:
        st = target.stat()
        key = self._cache_key(target)
        cached = self.entries.get(key)
        if (
            cached is not None
            and cached["mtime_ns"] == st.st_mtime_ns
            and cached["ctime_ns"] == st.st_ctime_ns
            and cached["size"] == st.st_size
            and cached["ino"] == st.st_ino
        ):
            digest = str(cached["sha1"])
        else:
            digest = _sha1_file(target)
            self.entries[key] = {
                "mtime_ns": st.st_mtime_ns,
                "ctime_ns": st.st_ctime_ns,
                "size": st.st_size,
                "ino": st.st_ino,
                "sha1": digest,
            }
            self.dirty = True
        if not Path(key).is_absolute() and not target.is_symlink():
            self.fingerprints[key] = digest
        return digest

    def save(self) -> None:
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(
            {"schema": _CACHE_SCHEMA, "entries": self.entries},
            ensure_ascii=False,
            indent=2,
            sort_keys=True,
        )
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent),
            prefix=".hash.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(payload + "\n")
            os.replace(tmp_name, self.path)
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        self.dirty = False


def _is_valid_entry(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    mtime = entry.get("mtime_ns")
    ctime = entry.get("ctime_ns")
    size = entry.get("size")
    ino = entry.get("ino")
    sha1 = entry.get("sha1")
    return (
        isinstance(mtime, int)
        and not isinstance(mtime, bool)
        and isinstance(ctime, int)
        and not isinstance(ctime, bool)
        and isinstance(size, int)
        and not isinstance(size, bool)
        and isinstance(ino, int)
        and not isinstance(ino, bool)
        and isinstance(sha1, str)
        and len(sha1) == _SHA1_HEX_LEN
    )


def _sha1_file(path: Path) -> str:
    hasher = hashlib.sha1()
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_SIZE):
            hasher.update(chunk)
    return hasher.hexdigest()


def _feed(hasher: hashlib._Hash | _InputHash, *parts: object) -> None:
    line = json.dumps(parts, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    hasher.update(line.encode("utf-8") + b"\n")


class _InputHash:
    def __init__(self, root: Path, sources: Iterable[Path], *, incremental: bool) -> None:
        self.content = hashlib.sha1()
        self.native = hashlib.sha1(b"native-incremental-v3\n") if incremental else None
        self.sources = frozenset(
            path
            for path in sources
            if incremental and path.is_relative_to(root) and path.suffix.lower() in {".sv", ".v"}
        )
        self.root = root
        self.checks: dict[str, str] = {}

    def update(self, data: bytes) -> None:
        self.content.update(data)
        if self.native is not None:
            self.native.update(data)

    def feed_split(self, *parts: object, digest: object, native_digest: object) -> None:
        _feed(self.content, *parts, digest)
        if self.native is not None:
            _feed(self.native, *parts, native_digest)

    def feed_file(self, path: Path, *parts: object, digest: str) -> None:
        _feed(self.content, *parts, digest)
        if self.native is not None and path not in self.sources:
            _feed(self.native, *parts, digest)

    def verify_file(self, path: Path, digest: str) -> bool:
        if self.native is None or not path.is_relative_to(self.root):
            return False
        if path.resolve() != path:
            return False
        self.checks[path.relative_to(self.root).as_posix()] = digest
        return True


def _resolve_path(root: Path, resolved_root: Path, raw: str) -> tuple[Path, bool]:
    norm_root = Path(os.path.normpath(root.absolute()))
    path = Path(os.path.normpath(raw if os.path.isabs(raw) else norm_root / raw))
    try:
        path.relative_to(norm_root)
    except ValueError:
        pass
    else:
        return path, False
    try:
        path.resolve().relative_to(resolved_root)
    except ValueError:
        return path, True
    else:
        return path, False


def _raise_walk_error(error: OSError) -> None:
    raise error


def _generated_makefile(path: Path) -> bool:
    if path.name != "Makefile":
        return False
    with path.open("rb") as stream:
        return stream.read(len(b"# generated by solouvm ")) == b"# generated by solouvm "


def _iter_dir_files(
    directory: Path, *, unverified_links: list[Path] | None = None
) -> list[tuple[str, Path]]:
    if not directory.is_dir():
        raise FileNotFoundError(directory)
    hits: list[tuple[str, Path]] = []
    for dirpath, dirnames, filenames in os.walk(directory, onerror=_raise_walk_error):
        dirnames[:] = sorted(set(dirnames) - _IGNORED_TREE_ENTRIES)
        base = Path(dirpath)
        if unverified_links is not None:
            unverified_links.extend(base / name for name in dirnames if (base / name).is_symlink())
        for name in sorted(set(filenames) - _IGNORED_TREE_ENTRIES):
            full = base / name
            if full.is_file() and not _generated_makefile(full):
                rel = full.relative_to(directory).as_posix()
                hits.append((rel, full))
    hits.sort(key=lambda item: item[0])
    return hits


def _hash_directory(
    hasher: hashlib._Hash | _InputHash,
    cache: _HashCache,
    reasons: list[str],
    *,
    tag: str,
    label: str,
    directory: Path,
) -> None:
    unverified_links: list[Path] = []
    try:
        entries = _iter_dir_files(directory, unverified_links=unverified_links)
    except OSError as exc:
        reasons.append(f"unreadable {label} on A ({exc})")
        return
    _feed(hasher, tag, label, "directory")
    reasons.extend(f"unverified directory symlink in {label}: {link}" for link in unverified_links)
    for rel, full in entries:
        try:
            digest = cache.file_sha1(full)
        except OSError as exc:
            reasons.append(f"unreadable file in {label} on A ({rel}: {exc})")
            continue
        if isinstance(hasher, _InputHash):
            if hasher.verify_file(full, digest):
                _feed(hasher.content, tag, label, rel, digest)
            else:
                hasher.feed_file(full, tag, label, rel, digest=digest)
        else:
            _feed(hasher, tag, label, rel, digest)


def _package_tree(
    cache: _HashCache, root: Path, sources: frozenset[Path]
) -> tuple[str, str, list[str]]:
    key = root, sources
    if key in cache.package_trees:
        return cache.package_trees[key]

    digest = _InputHash(root, sources, incremental=bool(sources))
    reasons: list[str] = []
    visited: set[Path] = set()
    try:
        for directory, dirs, names in os.walk(root, onerror=_raise_walk_error, followlinks=True):
            resolved = Path(directory).resolve()
            if resolved in visited:
                dirs.clear()
                continue
            visited.add(resolved)
            dirs[:] = sorted(set(dirs) - _IGNORED_TREE_ENTRIES)
            for name in sorted((set(dirs) | set(names)) - _IGNORED_TREE_ENTRIES):
                entry = Path(directory) / name
                relative = entry.relative_to(root).as_posix()
                if entry.is_symlink():
                    _feed(digest, "symlink", relative, os.readlink(entry))
                    if not entry.exists() or not entry.resolve().is_relative_to(root):
                        reasons.append(f"unverified package symlink: {entry}")
                if entry.is_file():
                    if _generated_makefile(entry):
                        continue
                    digest.feed_file(entry, "file", relative, digest=cache.file_sha1(entry))
                elif entry.is_dir():
                    _feed(digest, "directory", relative)
    except (OSError, RuntimeError) as exc:
        reasons.append(f"unreadable package tree {root}: {exc}")
    full = digest.content.hexdigest()
    result = full, digest.native.hexdigest() if digest.native is not None else full, reasons
    cache.package_trees[key] = result
    return result


def _reuse_identity(sim_version: str | None, *, reuse: bool) -> tuple[str | None, list[str]]:
    if reuse and (not sim_version or sim_version.startswith("unverified:")):
        return None, ["simulator version could not be verified on B"]
    return sim_version, []


def _mode_tool_identity(
    backend: Backend, build: BuildConfig, sim_version: str | None
) -> tuple[str | None, list[str]]:
    if build.reuse_enabled and backend.family == "questa" and sim_version:
        sim_version = "\n".join(
            line for line in sim_version.splitlines() if not line.startswith("Start time:")
        )
    return _reuse_identity(sim_version, reuse=build.reuse_enabled)


def _dedupe_preserve(items: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _include_candidates(
    inc_name: str,
    including_file: Path,
    incdir_paths: list[Path],
    root: Path,
) -> Iterable[Path]:
    if os.path.isabs(inc_name):
        yield Path(os.path.normpath(inc_name))
    else:
        for base in (including_file.parent, *incdir_paths, root):
            yield Path(os.path.normpath(base / inc_name))


def _resolve_include(
    inc_name: str,
    including_file: Path,
    incdir_paths: list[Path],
    root: Path,
    *,
    hasher: _InputHash | None = None,
) -> Path | None:
    absent = []
    for candidate in _include_candidates(inc_name, including_file, incdir_paths, root):
        if candidate.is_file():
            if hasher is not None:
                for path in absent:
                    hasher.verify_file(path, "-")
            return candidate
        if hasher is not None and not candidate.exists() and not candidate.is_symlink():
            absent.append(candidate)
    return None


def _hash_option_inputs(
    config: Config,
    backend: Backend,
    files: FileList,
    mode: str,
    cache: _HashCache,
    hasher: hashlib._Hash | _InputHash,
    reasons: list[str],
    *,
    b_root: str,
    libraries: Iterable[PkgFileList] = (),
    library: str | None = None,
) -> None:
    reuse = config.builds[mode].reuse_enabled
    relative_build = (
        lib_build_path(library, mode, config.active_simulator, "_option_inputs")
        if library is not None
        else build_path(mode, config.active_simulator, "_option_inputs")
    )
    work = f"{relative_build}/.work" if library is not None else relative_build
    b_build = Path(b_root) / work
    option_paths = {"build_dir": config.root / work, "b_build_dir": str(b_build)}
    options = package_options(files, **option_paths)
    for linked_unit in libraries:
        options.extend(split_link_options(package_options(linked_unit, **option_paths))[1])
    options.extend(
        expand_options(
            config.builds[mode].compile_opts,
            build_placeholders(
                rel_build_dir=relative_build, run_dir=work, config=config, backend=backend
            ),
            where=f"simulator {backend.name!r}.builds.{mode}.compile_opts",
            b_root=b_root,
            run_dir=work,
        )
    )
    if library is not None and backend.family == "vcs":
        options = split_link_options(options)[0]
    inputs: list[str] = []
    include_dirs: list[tuple[str, str]] = []
    invalid_cflags = False
    for group in option_groups(options):
        token = group[0]
        flag, _, attached = token.partition("=")
        if is_link_input(token):
            inputs.append(token)
        elif flag in LINK_VALUE_FLAGS:
            try:
                operands = shlex.split(group[1] if len(group) == 2 else attached)
            except ValueError:
                if flag in LINKER_FLAGS:
                    reasons.append(f"unverified link options: {token}")
                else:
                    invalid_cflags = True
                continue
            if flag in LINKER_FLAGS:
                inputs.extend(operand for operand in operands if is_link_input(operand))
                if reuse:
                    include_dirs.extend(
                        (operand[:2], operand[2:])
                        for operand in operands
                        if operand.startswith(("-L", "-l"))
                    )
                continue
            remaining = iter(operands)
            for operand in remaining:
                for prefix in _C_INCLUDE_FLAGS:
                    if operand.startswith(prefix):
                        directory = operand[len(prefix) :] or next(remaining, "")
                        include_dirs.append((prefix, directory))
                        break
    if not inputs and not reuse:
        return

    mounts = {Path(b_root): config.root.resolve()}
    if config.pkgs is not None:
        mounts.update({pkg.b_path: pkg.root for pkg in config.pkgs.values() if pkg.b_path})
    ordered_mounts = sorted(mounts.items(), key=lambda item: -len(item[0].parts))

    def on_a(raw: str, cwd: Path = b_build) -> Path | None:
        if not raw or any(char in raw for char in "$~{}*?"):
            return None
        candidate = Path(posixpath.normpath(cwd / raw))
        for remote, local in ordered_mounts:
            if candidate.is_relative_to(remote):
                try:
                    resolved = (local / candidate.relative_to(remote)).resolve()
                except (OSError, RuntimeError):
                    return None
                return resolved if resolved.is_relative_to(local) else None
        return None

    pending: list[Path] = []
    seen: set[Path] = set()

    def fingerprint(path: Path, *, tag: str = "link input") -> bool:
        try:
            if not path.is_file():
                return False
            digest = cache.file_sha1(path)
            _feed(
                hasher.content
                if isinstance(hasher, _InputHash) and hasher.verify_file(path, digest)
                else hasher,
                tag,
                cache._cache_key(path),
                digest,
            )
        except OSError:
            return False
        return True

    if reuse:
        seen_lists: set[tuple[Path, Path]] = set()

        def audit(tokens: list[str], cwd: Path, *, filelist: bool = False) -> None:
            remaining = iter(tokens)
            for token in remaining:
                flag, equal, operand = token.partition("=")
                operands = []
                is_dir = flag in _SEARCH_DIR_FLAGS or token.startswith("+incdir+")
                if token.startswith("+incdir+"):
                    operands = token[len("+incdir+") :].split("+")
                elif flag == "-ntb_incdir":
                    operands = (operand if equal else next(remaining, "")).split("+")
                elif flag in _SEARCH_DIR_FLAGS | _INPUT_FILE_FLAGS:
                    operands = [operand if equal else next(remaining, "")]
                elif token.startswith(("-I", "-L")):
                    flag, operands, is_dir = token[:2], [token[2:]], True
                elif token.startswith(("-l", "-sv_lib", "-dpi", "@")):
                    reasons.append(f"unverified file or search option: {token}")
                elif flag in LINK_VALUE_FLAGS or flag in {
                    "-ntb_define",
                    "-ntb_vipext",
                    "-timescale",
                    "--timescale",
                    "--timescale-override",
                    "-cm",
                    "-ntb_opts",
                }:
                    if not equal:
                        next(remaining, "")
                elif not token.startswith(("-", "+")) and (
                    filelist or "/" in token or Path(token).suffix
                ):
                    operands = [token]
                elif token.startswith("-") and ("/" in token or "$" in token):
                    reasons.append(f"unverified file or search option: {token}")

                for raw in operands:
                    path = on_a(raw, cwd)
                    if path is not None and path.is_dir() and is_dir:
                        _hash_directory(
                            hasher,
                            cache,
                            reasons,
                            tag="option directory",
                            label=raw,
                            directory=path,
                        )
                    elif path is None or is_dir or not fingerprint(path, tag="option input"):
                        reasons.append(f"unverified file or search option: {flag} {raw}".rstrip())
                    elif flag in {"-f", "-F"}:
                        nested_cwd = (
                            Path(posixpath.normpath(cwd / raw)).parent if flag == "-F" else cwd
                        )
                        identity = path, nested_cwd
                        if identity not in seen_lists:
                            seen_lists.add(identity)
                            try:
                                text = strip_sv_comments(path.read_text(encoding="utf-8"))
                                audit(shlex.split(text, comments=True), nested_cwd, filelist=True)
                            except (OSError, UnicodeError, ValueError, RecursionError):
                                reasons.append(f"unverified file list contents: {raw}")

        audit(options, b_build)
        for flag, directory in include_dirs:
            if flag == "-l":
                reasons.append(f"unverified link library: {directory}")
                continue
            resolved = on_a(directory)
            if resolved is None or not resolved.is_dir():
                reasons.append(f"unverified {flag} search directory: {directory}")
            else:
                _hash_directory(
                    hasher,
                    cache,
                    reasons,
                    tag="compiler search directory",
                    label=directory,
                    directory=resolved,
                )
        include_dirs = [item for item in include_dirs if item[0] in _C_INCLUDE_FLAGS]

    for raw in inputs:
        path = on_a(raw)
        if path is None or not fingerprint(path):
            reasons.append(f"unverified link input: {raw}")
        elif path.suffix.lower() in _C_SOURCE_SUFFIXES and path not in seen:
            seen.add(path)
            pending.append(path)

    if not pending:
        return
    if invalid_cflags:
        reasons.append("unverified C compiler options")
    resolved_dirs: list[tuple[str, Path]] = []
    unverified_dirs: list[str] = []
    for flag, directory in sorted(include_dirs, key=lambda item: _C_INCLUDE_FLAGS.index(item[0])):
        resolved = on_a(directory)
        if resolved is None or not resolved.is_dir():
            unverified_dirs.append(directory)
        else:
            resolved_dirs.append((flag, resolved))
    for source in pending:
        try:
            text = source.read_text(encoding="utf-8", errors="replace").replace("\\\n", "")
        except OSError:
            reasons.append(f"unreadable C/C++ source or header: {source}")
            continue
        for match in _C_INCLUDE_RE.finditer(strip_sv_comments(text)):
            if unverified_dirs:
                reasons.extend(
                    f"unverified C include directory: {item}" for item in unverified_dirs
                )
                unverified_dirs.clear()
            header = _C_HEADER_RE.fullmatch(match[1].strip())
            if header is None:
                reasons.append(f"nonliteral C/C++ include in {source.name}: {match[1].strip()}")
                continue
            quoted = header[1] is not None
            name = header[1] or header[2]
            bases = [source.parent] if quoted else []
            bases.extend(path for flag, path in resolved_dirs if quoted or flag != "-iquote")
            if Path(name).is_absolute():
                candidate = on_a(name)
            else:
                candidate = next((base / name for base in bases if (base / name).is_file()), None)
            if candidate is None or not candidate.is_file():
                if quoted or Path(name).is_absolute():
                    reasons.append(f"unverified C/C++ include in {source.name}: {name}")
                continue
            try:
                path = candidate.resolve()
            except (OSError, RuntimeError):
                reasons.append(f"unverified C/C++ include in {source.name}: {name}")
                continue
            if path in seen:
                continue
            if not any(path.is_relative_to(local) for local in mounts.values()) or not fingerprint(
                path
            ):
                reasons.append(f"unverified C/C++ include in {source.name}: {name}")
                continue
            seen.add(path)
            pending.append(path)


def _library_unit_key(
    config: Config,
    backend: Backend,
    files: PkgFileList,
    mode: str,
    cache: _HashCache,
    metadata: object,
    run_id: str,
    *,
    b_root: str,
    library: str | None,
    link_reasons: Iterable[str] = (),
    native_metadata: object = None,
    package_commits: dict[str, object] | None = None,
    b_library_trees: dict[str, str] | None = None,
) -> tuple[str, str | None, list[str], dict[str, str]]:
    resolution = files.resolution
    assert resolution is not None
    root = config.root.resolve()
    build = config.builds[mode]
    hasher = _InputHash(
        root,
        (item.path for item in resolution.entries if not (item.pkg.git or item.pkg.b_path)),
        incremental=build.incremental,
    )
    project_incdirs = [*config.incdirs, *build.incdirs]
    defines = [*config.defines, *build.defines]
    build_metadata = (
        metadata,
        mode,
        build.coverage,
        defines,
        project_incdirs,
        build.compile_opts,
        package_options(files),
    )
    _feed(hasher.content, "unified-lib-v1", *build_metadata)
    if hasher.native is not None:
        _feed(hasher.native, "unified-lib-v1", native_metadata or metadata, *build_metadata[1:])
    for source in resolution.sources:
        _feed(hasher, "package", source.pkg.name, str(source.pkg.b_path or ""))
    reasons = list(link_reasons)
    if build.reuse_enabled:
        _feed(hasher, "reuse-v1")
        if library is not None:
            _hash_option_inputs(
                config,
                backend,
                files,
                mode,
                cache,
                hasher,
                reasons,
                b_root=b_root,
                library=library,
            )
        for source in resolution.sources:
            pkg = source.pkg
            if source.lib_name is not None and (
                pkg.git or pkg.b_path or (pkg.root != root and not build.incremental)
            ):
                tree, native_tree, tree_reasons = _package_tree(
                    cache,
                    pkg.root,
                    frozenset(path for path in hasher.sources if path.is_relative_to(pkg.root)),
                )
                commit = (package_commits or {}).get(pkg.name)
                if pkg.git and commit is None:
                    reasons.append(f"unverified commit for library package {pkg.name}")
                hasher.feed_split(
                    "library package tree", pkg.name, commit, digest=tree, native_digest=native_tree
                )
                reasons.extend(tree_reasons)
            _hash_b_package_tree(config, hasher, reasons, pkg, b_library_trees, b_root=b_root)
    incdirs: list[Path] = []
    for raw in project_incdirs:
        incdir = (root / raw).resolve()
        if "$" in raw or "~" in raw or not incdir.is_relative_to(root) or not incdir.is_dir():
            reasons.append(f"unverified project include directory {raw}")
        elif build.reuse_enabled:
            _hash_directory(hasher, cache, reasons, tag="incdir_file", label=raw, directory=incdir)
        incdirs.append(incdir)
    for item in resolution.directives["incdirs"]:
        assert item.path is not None
        _feed(hasher, "incdir", item.pkg, item.path.pkg_path, str(item.path.pkg.b_path or ""))
        incdirs.append(item.path.path)
        if build.reuse_enabled:
            _hash_directory(
                hasher,
                cache,
                reasons,
                tag="package_incdir_file",
                label=f"{item.pkg}/{item.path.pkg_path}",
                directory=item.path.path,
            )
    for item in resolution.directives["defines"]:
        _feed(hasher, "define", item.value)
    include_roots = {root, *(source.pkg.root for source in resolution.sources)}
    include_roots.update(
        item.path.pkg.root for item in resolution.directives["incdirs"] if item.path is not None
    )
    inputs = []
    group_rank = {group: index for index, group in enumerate(GROUPS)}
    for source in resolution.sources:
        entries = sorted(
            (item for item in resolution.entries if item.pkg == source.pkg),
            key=lambda item: group_rank[item.group],
        )
        for item in entries:
            hasher.feed_file(
                item.path,
                "source",
                item.pkg.name,
                item.group,
                item.pkg_path,
                digest=cache.file_sha1(item.path),
            )
            inputs.append(item.path)
        for item in resolution.directives["libs"]:
            if item.pkg != source.pkg.name:
                continue
            _feed(hasher, "source directive", item.pkg, item.group, item.value)
            if item.path is None:
                continue
            if item.value.startswith("-y "):
                for relative, path in _iter_dir_files(item.path.path):
                    _feed(hasher, "library directory entry", relative, cache.file_sha1(path))
                    if path.suffix.lower() in {".v", ".sv", ".vh", ".svh"}:
                        inputs.append(path)
            else:
                _feed(hasher, "library source", cache.file_sha1(item.path.path))
                inputs.append(item.path.path)

    seen = set(inputs)
    for path in inputs:
        try:
            text = strip_sv_comments(path.read_text(encoding="utf-8", errors="replace"))
        except OSError as exc:
            if not build.reuse_enabled:
                raise
            reasons.append(f"unreadable include source on A ({path}: {exc})")
            continue
        includes = list(_SV_INCLUDE_RE.finditer(text))
        if len(_SV_INCLUDE_DIRECTIVE.findall(text)) > len(includes):
            reasons.append(f"nonliteral include in {path.name}")
        for match in includes:
            name = match.group(1).strip()
            if "$" in name:
                reasons.append(f"include path uses B-side env var: {name}")
                continue
            header = _resolve_include(name, path, incdirs, path.parent, hasher=hasher)
            if header is None:
                if build.reuse_enabled:
                    reasons.append(f"include not found on A in {path.name}: {name}")
                continue
            try:
                physical = header.resolve()
                if not any(physical.is_relative_to(allowed) for allowed in include_roots):
                    reasons.append(f"included file is outside project and package roots: {name}")
                digest = cache.file_sha1(header)
            except OSError as exc:
                reasons.append(f"unreadable included file on A ({name}: {exc})")
                continue
            _feed(
                hasher.content if hasher.verify_file(header, digest) else hasher,
                "resolved include",
                name,
                cache._cache_key(header),
                digest,
            )
            if header not in seen:
                seen.add(header)
                inputs.append(header)
    if reasons and not build.reuse_enabled:
        _feed(hasher, "non_reusable_run_id", run_id)
    return (
        hasher.content.hexdigest()[:BUILDKEY_LEN],
        hasher.native.hexdigest()[:BUILDKEY_LEN] if hasher.native is not None else None,
        _dedupe_preserve(reasons),
        hasher.checks,
    )


def _hash_b_package_tree(
    config: Config,
    hasher: hashlib._Hash | _InputHash,
    reasons: list[str],
    pkg: Pkg,
    trees: dict[str, str] | None,
    *,
    b_root: str,
) -> None:
    if trees is not None and pkg.name in trees:
        _feed(hasher, "B package tree", pkg.name, trees[pkg.name])
        return
    provider = config.providers.get(config.effective_provider)
    shared_local = (
        isinstance(hasher, _InputHash)
        and hasher.native is not None
        and provider is not None
        and provider.transport.kind == "local"
        and Path(b_root) == config.root.resolve()
    )
    if (
        pkg.b_path
        or pkg.git
        or (
            provider is not None
            and not shared_local
            and (provider.sync.kind == "none" or not provider.sync.delete)
        )
    ):
        reasons.append(f"unverified B tree for package {pkg.name}")


def _compute_library_keys(
    config: Config,
    files: PkgFileList,
    backend: Backend,
    modes: list[str],
    cache: _HashCache,
    metadata: dict[str, tuple],
    run_id: str,
    b_root: str,
    sim_version: str | None,
    packages_snapshot: list[dict[str, object]] | None,
    b_library_trees: dict[str, str] | None,
) -> BuildKeyResult:
    assert files.resolution is not None
    graph = files.resolution.library_deps
    units = {name: files.compile_unit(name) for name in (*graph, None)}
    result = BuildKeyResult({}, {})
    package_commits = {str(item["name"]): item.get("commit") for item in packages_snapshot or []}
    if any(config.builds[mode].reuse_enabled for mode in modes):
        for source in files.resolution.sources:
            if source.lib_name is not None and source.pkg.name not in package_commits:
                checkout = config.root / PACKAGES_DIR / source.pkg.name
                package_commits[source.pkg.name] = _git_metadata(
                    checkout if source.pkg.git else source.pkg.root, "rev-parse", "HEAD"
                )
    for mode in modes:
        reuse = config.builds[mode].reuse_enabled
        _, tool_reasons = _mode_tool_identity(backend, config.builds[mode], sim_version)
        unit_metadata = metadata[mode]
        keys: dict[str, str] = {}
        native_libraries: dict[str, str] = {}
        mode_reasons: list[str] = []
        unit_reasons: dict[str, list[str]] = {}
        for name, deps in graph.items():
            keys[name], native, reasons, checks = _library_unit_key(
                config,
                backend,
                units[name],
                mode,
                cache,
                (unit_metadata, name, backend.lib_build, [(dep, keys[dep]) for dep in deps]),
                run_id,
                b_root=b_root,
                library=name,
                link_reasons=tool_reasons,
                package_commits=package_commits,
                b_library_trees=b_library_trees,
            )
            if native is not None:
                native_libraries[name] = native
                result.native_checks.setdefault(mode, {})[f"lib-{name}"] = checks
            unit_reasons[f"lib-{name}"] = reasons
            mode_reasons.extend(f"library {name}: {item}" for item in reasons)
        result.lib_keys[mode] = keys
        if native_libraries:
            result.native_lib_keys[mode] = native_libraries
        build = config.builds[mode]
        link_hasher = _InputHash(
            config.root.resolve(),
            (
                item.path
                for item in units[None].resolution.entries
                if not (item.pkg.git or item.pkg.b_path)
            ),
            incremental=build.incremental,
        )
        link_reasons: list[str] = []
        _hash_option_inputs(
            config,
            backend,
            units[None],
            mode,
            cache,
            link_hasher,
            link_reasons,
            b_root=b_root,
            libraries=(units[name] for name in graph) if backend.family == "vcs" else (),
        )
        main_metadata = (
            unit_metadata,
            config.top,
            backend.simv,
            backend.build_with_libs,
        )
        result.keys[mode], native, reasons, checks = _library_unit_key(
            config,
            backend,
            units[None],
            mode,
            cache,
            (*main_metadata, list(keys.items()), link_hasher.content.hexdigest()),
            run_id,
            b_root=b_root,
            library=None,
            link_reasons=[*tool_reasons, *link_reasons],
            native_metadata=(
                (*main_metadata, list(native_libraries.items()), link_hasher.native.hexdigest())
                if link_hasher.native is not None
                else None
            ),
            b_library_trees=b_library_trees,
        )
        if native is not None:
            result.native_keys[mode] = native
            result.native_checks.setdefault(mode, {})["main"] = {**link_hasher.checks, **checks}
        if reuse:
            unit_reasons["main"] = _dedupe_preserve([*reasons, *mode_reasons])
            incomplete = {unit: why for unit, why in unit_reasons.items() if why}
            if incomplete:
                result.unverified[mode] = incomplete
        else:
            result.non_reusable[mode] = [*mode_reasons, *reasons]
    return result


def compute_build_keys(
    *,
    config: Config,
    files: FileList,
    backend: Backend,
    modes: Iterable[str],
    run_id: str,
    sim_version: str | None = None,
    solouvm_version: str = __version__,
    provider: str | None = None,
    provider_setup: str | None = None,
    save_cache: bool = True,
    packages_snapshot: list[dict[str, object]] | None = None,
    tool_abi: str | None = None,
    b_root: str | None = None,
    b_library_trees: dict[str, str] | None = None,
) -> BuildKeyResult:
    """Compute 12-char sha1 build keys for ``modes`` and cache file hashes on A."""
    mode_list = sorted(set(modes))
    for mode in mode_list:
        if mode not in config.builds:
            raise ConfigError(f"unknown build mode {mode!r}", code="CFG_INVALID")

    root = Path(os.path.normpath(Path(config.root).absolute()))
    resolved_root = root.resolve()
    b_root = b_root or str(resolved_root)
    cache = _HashCache(root)
    hook = (
        hooks.find_hook(root, "pre", "build")
        if hooks.is_enabled() and any(config.builds[mode].reuse_enabled for mode in mode_list)
        else None
    )
    hook_identity = (str(hook.relative_to(root)), cache.file_sha1(hook)) if hook else ()
    try:
        ntb_opts = shlex.split(backend.ntb_opts)
    except ValueError as exc:
        raise ConfigError(f"sim.ntb_opts: {exc}") from None

    if provider_setup is None:
        active_provider = provider or config.effective_provider
        provider_cfg = config.providers.get(active_provider)
        eff_provider_setup = provider_cfg.setup if provider_cfg is not None else ""
    else:
        eff_provider_setup = provider_setup

    if config.pkgs is not None:
        pkg_files = package_files(config, files)
        assert isinstance(pkg_files, PkgFileList) and pkg_files.resolution is not None
        resolution = pkg_files.resolution
        if resolution.library_deps:
            builtin_uvm = backend.family == "vcs" and uses_builtin_uvm(backend.ntb_opts)
            if builtin_uvm and not sim_version:
                sim_version = f"unverified:{run_id}"
            extra = ()
            if backend.family == "vcs":
                extra = (hashlib.sha1(VCS_LIB_SH.encode()).hexdigest(),)
            if builtin_uvm:
                extra = (*extra, provider or config.effective_provider)
            metadata = {
                mode: (
                    backend.family,
                    backend.name,
                    backend.setup,
                    ntb_opts,
                    backend.lib_ref,
                    backend.lib_outputs,
                    backend.cov_build,
                    eff_provider_setup,
                    _mode_tool_identity(backend, config.builds[mode], sim_version)[0],
                    tool_abi or f"{platform.system()} {platform.machine()}",
                    solouvm_version,
                    *extra,
                    *(
                        ("reuse-v1", b_root, hook_identity)
                        if config.builds[mode].reuse_enabled
                        else ()
                    ),
                )
                for mode in mode_list
            }
            try:
                result = _compute_library_keys(
                    config,
                    pkg_files,
                    backend,
                    mode_list,
                    cache,
                    metadata,
                    run_id,
                    b_root,
                    sim_version,
                    packages_snapshot,
                    b_library_trees,
                )
            except OSError as exc:
                raise ConfigError(f"cannot fingerprint library input: {exc}") from exc
            if builtin_uvm:
                result.uvm_keys = {
                    mode: vcs_uvm_key(config, mode, metadata[mode]) for mode in mode_list
                }
            if save_cache:
                cache.save()
            if result.native_keys:
                result.sync_fingerprints = cache.fingerprints
            return result
        pkg_order = {source.pkg.name: index for index, source in enumerate(resolution.sources)}
        inputs = sorted(
            resolution.entries,
            key=lambda item: (pkg_order[item.pkg.name], GROUPS.index(item.group)),
        )
        keys = {}
        native_keys = {}
        native_checks = {}
        non_reusable = {}
        unverified = {}
        abi = tool_abi or f"{platform.system()} {platform.machine()}"

        def fingerprint(path: Path) -> str:
            return cache.file_sha1(path)

        def feed_directory(hasher: _InputHash, path: Path, *parts: object) -> None:
            entries = [
                (relative, file, fingerprint(file)) for relative, file in _iter_dir_files(path)
            ]
            full = [(relative, digest) for relative, _, digest in entries]
            hasher.feed_split(
                *parts,
                digest=full,
                native_digest=[
                    (relative, digest)
                    for relative, file, digest in entries
                    if file not in hasher.sources and not hasher.verify_file(file, digest)
                ],
            )

        def identity(item: PkgInput) -> tuple[str, str]:
            return item.pkg.name, item.pkg_path

        for mode in mode_list:
            build_cfg = config.builds[mode]
            explicit_defines = {
                value.split("=", 1)[0]: value for value in [*config.defines, *build_cfg.defines]
            }
            hasher = _InputHash(
                resolved_root,
                (item.path for item in inputs if not (item.pkg.git or item.pkg.b_path)),
                incremental=build_cfg.incremental,
            )
            version, reasons = _mode_tool_identity(backend, build_cfg, sim_version)
            if build_cfg.reuse_enabled:
                _feed(hasher, "reuse-v1", b_root, hook_identity)
            _feed(
                hasher,
                "unified-pkg-v1",
                mode,
                config.top,
                backend.family,
                backend.name,
                backend.simv,
                backend.build,
                ntb_opts,
                backend.cov_build,
                build_cfg.coverage,
                backend.setup,
                eff_provider_setup,
                version or "",
                abi,
                solouvm_version,
                list(explicit_defines.values()),
                package_options(pkg_files),
                list(build_cfg.compile_opts),
                "all-source",
            )
            _hash_option_inputs(
                config, backend, pkg_files, mode, cache, hasher, reasons, b_root=b_root
            )
            for source in resolution.sources:
                if source.pkg.external:
                    _feed(hasher, "b_path", source.pkg.name, str(source.pkg.b_path))
                if build_cfg.reuse_enabled:
                    _hash_b_package_tree(
                        config, hasher, reasons, source.pkg, b_library_trees, b_root=b_root
                    )
            try:
                for raw in dict.fromkeys([*config.incdirs, *build_cfg.incdirs]):
                    path = (root / raw).resolve()
                    if "$" in raw or "~" in raw or not path.is_relative_to(resolved_root):
                        reasons.append("unresolved or external project include directory")
                        continue
                    feed_directory(
                        hasher,
                        path,
                        "project_incdir",
                        path.relative_to(resolved_root).as_posix(),
                    )
                for kind in ("defines", "incdirs", "libs"):
                    for item in resolution.directives[kind]:
                        if item.pkg is None:
                            continue
                        if kind == "defines" and item.value.split("=", 1)[0] in explicit_defines:
                            continue
                        if item.path is None:
                            _feed(hasher, kind, item.pkg, item.group, item.value)
                        else:
                            parts = (kind, item.group, identity(item.path))
                            if kind == "incdirs" or (
                                build_cfg.reuse_enabled and item.value.startswith("-y ")
                            ):
                                feed_directory(hasher, item.path.path, *parts)
                            else:
                                _feed(hasher, *parts, fingerprint(item.path.path))
                for item in inputs:
                    hasher.feed_file(
                        item.path,
                        "source",
                        item.group,
                        identity(item),
                        digest=fingerprint(item.path),
                    )
                pending = [(item.pkg, item.path) for item in inputs]
                pending.extend(
                    (item.path.pkg, item.path.path)
                    for item in resolution.directives["libs"]
                    if item.path and (not build_cfg.reuse_enabled or item.path.path.is_file())
                )
                seen = set(pending)
                include_dirs = [
                    (root / name).resolve() for name in (*config.incdirs, *build_cfg.incdirs)
                ]
                include_dirs.extend(
                    item.path.path for item in resolution.directives["incdirs"] if item.path
                )
                for pkg, path in pending:
                    for name in _scan_sv_includes(
                        path, reasons if build_cfg.reuse_enabled else None
                    ):
                        if build_cfg.reuse_enabled:
                            included = (
                                None
                                if "$" in name
                                else _resolve_include(
                                    name, path, include_dirs, path.parent, hasher=hasher
                                )
                            )
                            if included is None:
                                reasons.append(f"unverified include in {path.name}: {name}")
                                continue
                        else:
                            included = (path.parent / name).resolve()
                        pair = (pkg, included)
                        inside_pkg = included.is_relative_to(pkg.root)
                        if pair in seen or not included.is_file():
                            continue
                        if not inside_pkg and not build_cfg.reuse_enabled:
                            continue
                        if not inside_pkg and not any(
                            included.is_relative_to(item) for item in include_dirs
                        ):
                            reasons.append(f"include escapes known roots: {name}")
                        seen.add(pair)
                        pending.append(pair)
                        digest = fingerprint(included)
                        _feed(
                            hasher.content if hasher.verify_file(included, digest) else hasher,
                            "adjacent_header",
                            pkg.name,
                            cache._cache_key(included)
                            if build_cfg.reuse_enabled
                            else included.relative_to(pkg.root).as_posix(),
                            digest,
                        )
            except OSError as exc:
                raise ConfigError(f"cannot fingerprint unified package input: {exc}") from exc
            if reasons:
                unique_reasons = _dedupe_preserve(reasons)
                if build_cfg.reuse_enabled:
                    unverified[mode] = {"main": unique_reasons}
                else:
                    non_reusable[mode] = unique_reasons
                    _feed(hasher, "non_reusable_run_id", run_id)
            keys[mode] = hasher.content.hexdigest()[:BUILDKEY_LEN]
            if hasher.native is not None:
                native_keys[mode] = hasher.native.hexdigest()[:BUILDKEY_LEN]
                native_checks[mode] = {"main": hasher.checks}
        if save_cache:
            cache.save()
        return BuildKeyResult(
            keys=keys,
            non_reusable=non_reusable,
            unverified=unverified,
            native_keys=native_keys,
            sync_fingerprints=cache.fingerprints if native_keys else {},
            native_checks=native_checks,
        )

    all_groups = list(GROUPS) + sorted(set(files.groups) - set(GROUPS))
    outside_map = {entry.path: entry.outside_root for entry in files.entries}
    packages = package_snapshot(config) if packages_snapshot is None else packages_snapshot

    keys: dict[str, str] = {}
    native_keys: dict[str, str] = {}
    native_checks = {}
    non_reusable: dict[str, list[str]] = {}
    unverified: dict[str, dict[str, list[str]]] = {}
    includes_cache: dict[Path, list[str]] = {}

    def _includes_of(path: Path) -> list[str]:
        if path not in includes_cache:
            includes_cache[path] = _scan_sv_includes(path)
        return includes_cache[path]

    for mode in mode_list:
        build_cfg = config.builds[mode]
        hasher = _InputHash(
            root,
            (
                root / raw
                for raw in files.files
                if "$" not in raw and not outside_map.get(raw, False)
            ),
            incremental=build_cfg.incremental,
        )
        version, reasons = _mode_tool_identity(backend, build_cfg, sim_version)
        source_paths: list[Path] = []
        if build_cfg.reuse_enabled:
            _feed(hasher, "reuse-v1", b_root, tool_abi, hook_identity)

        _feed(
            hasher,
            "meta",
            {
                "mode": mode,
                "backend_name": backend.family,
                "sim_name": backend.name,
                "sim_setup": backend.setup,
                "simv": backend.simv,
                "backend_build": backend.build,
                "backend_ntb_opts": ntb_opts,
                "backend_cov_build": backend.cov_build if build_cfg.coverage else "",
                "top": config.top,
                "global_defines": list(config.defines),
                "global_incdirs": list(config.incdirs),
                "mode_defines": list(build_cfg.defines),
                "mode_incdirs": list(build_cfg.incdirs),
                "compile_opts": list(build_cfg.compile_opts),
                "coverage": build_cfg.coverage,
                "provider_setup": eff_provider_setup,
                "sim_version": version or "",
                "solouvm_version": solouvm_version,
                **({"packages": packages} if packages else {}),
            },
        )
        _hash_option_inputs(config, backend, files, mode, cache, hasher, reasons, b_root=b_root)

        for group in all_groups:
            group_files = files.groups.get(group, [])
            group_args = (
                "filelist_group",
                group,
                group_files,
                files.incdirs.get(group, []),
                files.defines.get(group, []),
                files.libs.get(group, []),
            )
            _feed(hasher.content, *group_args)
            if hasher.native is not None:
                remaining = [raw for raw in group_files if root / raw not in hasher.sources]
                _feed(hasher.native, *group_args[:2], remaining, *group_args[3:])

        for raw_file in files.files:
            if "$" in raw_file:
                reasons.append(f"file path uses B-side env var: {raw_file}")
                continue
            full, is_outside = _resolve_path(root, resolved_root, raw_file)
            if outside_map.get(raw_file, False) or (is_outside and os.path.isabs(raw_file)):
                reasons.append(f"file is outside project root: {raw_file}")
                if full.is_file():
                    source_paths.append(full)
                    with contextlib.suppress(OSError):
                        _feed(hasher, "file", raw_file, cache.file_sha1(full))
                continue
            if not full.is_file():
                reasons.append(f"file not found on A: {raw_file}")
                continue
            source_paths.append(full)
            try:
                hasher.feed_file(full, "file", raw_file, digest=cache.file_sha1(full))
            except OSError as exc:
                reasons.append(f"unreadable file on A ({raw_file}: {exc})")

        incdirs = _dedupe_preserve(
            [
                *config.incdirs,
                *build_cfg.incdirs,
                *(d for g in all_groups for d in files.incdirs.get(g, [])),
            ]
        )
        incdir_paths: list[Path] = []
        for incdir in incdirs:
            if "$" in incdir:
                reasons.append(f"incdir uses B-side env var: {incdir}")
                continue
            full, is_outside = _resolve_path(root, resolved_root, incdir)
            if is_outside and os.path.isabs(incdir):
                reasons.append(f"incdir is outside project root: {incdir}")
                if full.is_dir():
                    incdir_paths.append(full)
                continue
            if not full.is_dir():
                reasons.append(f"incdir not found on A: {incdir}")
                continue
            incdir_paths.append(full)
            _hash_directory(hasher, cache, reasons, tag="incdir_file", label=incdir, directory=full)

        for group in all_groups:
            for item in files.libs.get(group, []):
                if item.startswith("-v "):
                    target = item[3:]
                    if "$" in target:
                        reasons.append(f"-v library uses B-side env var: {target}")
                        continue
                    full, is_outside = _resolve_path(root, resolved_root, target)
                    if is_outside and os.path.isabs(target):
                        reasons.append(f"-v library is outside project root: {target}")
                        continue
                    if not full.is_file():
                        reasons.append(f"-v library not found on A: {target}")
                        continue
                    source_paths.append(full)
                    try:
                        _feed(hasher, "lib_v", target, cache.file_sha1(full))
                    except OSError as exc:
                        reasons.append(f"unreadable -v library on A ({target}: {exc})")
                elif item.startswith("-y "):
                    target = item[3:]
                    if "$" in target:
                        reasons.append(f"-y directory uses B-side env var: {target}")
                        continue
                    full, is_outside = _resolve_path(root, resolved_root, target)
                    if is_outside and os.path.isabs(target):
                        reasons.append(f"-y directory is outside project root: {target}")
                        continue
                    if not full.is_dir():
                        reasons.append(f"-y directory not found on A: {target}")
                        continue
                    _hash_directory(
                        hasher, cache, reasons, tag="lib_y_file", label=target, directory=full
                    )

        # Recursively hash SV `include "..." headers referenced by source files
        seen_includes: set[Path] = set()
        queue: list[Path] = list(source_paths)
        resolved_inc_digests: list[tuple[str, Path, str]] = []
        while queue:
            src_file = queue.pop(0)
            names = (
                _scan_sv_includes(src_file, reasons)
                if build_cfg.reuse_enabled
                else _includes_of(src_file)
            )
            for inc_name in names:
                if "$" in inc_name:
                    reasons.append(f"include path uses B-side env var: {inc_name}")
                    continue
                inc_full = _resolve_include(inc_name, src_file, incdir_paths, root, hasher=hasher)
                if inc_full is None:
                    if build_cfg.reuse_enabled:
                        reasons.append(f"include not found on A in {src_file.name}: {inc_name}")
                    continue
                if inc_full in seen_includes:
                    continue
                seen_includes.add(inc_full)
                queue.append(inc_full)
                _, inc_outside = _resolve_path(root, resolved_root, str(inc_full))
                if inc_outside and os.path.isabs(inc_name):
                    reasons.append(f"included file is outside project root: {inc_name}")
                try:
                    digest = cache.file_sha1(inc_full)
                except OSError as exc:
                    reasons.append(f"unreadable included file on A ({inc_name}: {exc})")
                    continue
                resolved_inc_digests.append((cache._cache_key(inc_full), inc_full, digest))
        for inc_key, inc_path, digest in sorted(resolved_inc_digests):
            _feed(
                hasher.content if hasher.verify_file(inc_path, digest) else hasher,
                "include_file",
                inc_key,
                digest,
            )

        if reasons:
            unique_reasons = _dedupe_preserve(reasons)
            if build_cfg.reuse_enabled:
                unverified[mode] = {"main": unique_reasons}
            else:
                non_reusable[mode] = unique_reasons
                _feed(hasher, "non_reusable_run_id", run_id)

        keys[mode] = hasher.content.hexdigest()[:BUILDKEY_LEN]
        if hasher.native is not None:
            native_keys[mode] = hasher.native.hexdigest()[:BUILDKEY_LEN]
            native_checks[mode] = {"main": hasher.checks}

    if save_cache:
        cache.save()
    return BuildKeyResult(
        keys=keys,
        non_reusable=non_reusable,
        unverified=unverified,
        native_keys=native_keys,
        sync_fingerprints=cache.fingerprints if native_keys else {},
        native_checks=native_checks,
    )


def compute_build_key(
    *,
    config: Config,
    files: FileList,
    backend: Backend,
    mode: str,
    run_id: str,
    sim_version: str | None = None,
    solouvm_version: str = __version__,
    provider: str | None = None,
    provider_setup: str | None = None,
) -> str:
    """Convenience wrapper returning the single build key for ``mode``."""
    return compute_build_keys(
        config=config,
        files=files,
        backend=backend,
        modes=[mode],
        run_id=run_id,
        sim_version=sim_version,
        solouvm_version=solouvm_version,
        provider=provider,
        provider_setup=provider_setup,
    ).keys[mode]
