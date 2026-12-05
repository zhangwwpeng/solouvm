"""CLI diagnostic view and filelist export for resolved packages."""

from __future__ import annotations

import argparse
import os
from collections import Counter
from pathlib import Path

from solouvm import output, ui
from solouvm.collect.pkg import PkgDirective, PkgInput, PkgInputError, resolve_pkgs
from solouvm.config.schema import Config
from solouvm.errors import ConfigError
from solouvm.gen.filelist import _quote_token
from solouvm.gen.pkg import input_path
from solouvm.packages import _git_metadata


def _display_path(item: PkgInput, root: Path) -> str:
    if item.note == "excluded:unsupported":
        return item.pkg_path
    path = input_path(item, root)
    if item.pkg.external:
        return path
    return Path(os.path.relpath(root / path, root / ".solouvm/build/mode/sim/key")).as_posix()


def _human_path(item: PkgInput, root: Path) -> str:
    if item.note == "excluded:unsupported":
        return item.pkg_path
    if item.pkg.external:
        return input_path(item, root)
    if item.pkg.git is not None:
        return item.pkg.name if item.pkg_path in ("", ".") else f"{item.pkg.name}/{item.pkg_path}"
    return input_path(item, root)


def _directive_display(item: PkgDirective, root: Path) -> str:
    return _human_path(item.path, root) if item.path is not None else item.value


def _entry(item: PkgInput, root: Path) -> dict[str, object]:
    reason = item.note.removeprefix("excluded:") if item.note.startswith("excluded:") else None
    if item.note.startswith("dup-of:"):
        reason = "duplicate"
    return {
        "group": item.group,
        "path": _display_path(item, root),
        "pkg_path": item.pkg_path,
        "pkg": item.pkg.name,
        "priority": item.priority,
        "note": item.note,
        "reason": reason,
        "origin": str(item.origin),
        "outside_root": item.pkg.external,
    }


def _export(
    path: Path,
    root: Path,
    style: str,
    entries: list[PkgInput],
    directives: dict[str, list[PkgDirective]],
    protected: set[Path],
) -> None:
    def render(value: Path) -> str:
        if style == "abs" or not value.is_relative_to(root):
            return _quote_token(value.as_posix())
        relative = value.relative_to(root).as_posix()
        return _quote_token(f"./{relative}" if style == "dotslash" else relative)

    def render_incdir(item: PkgDirective) -> str:
        if item.path is not None:
            return render(item.path.path)
        if any(char in item.value for char in "$~"):
            return _quote_token(item.value)
        value = Path(item.value)
        return render(Path(os.path.normpath(root / value)))

    lines = [f"+incdir+{render_incdir(item)}" for item in directives["incdirs"]]
    lines.extend(_quote_token(f"+define+{item.value}") for item in directives["defines"])
    lines.extend(
        f"-v {render(item.path.path)}" if item.path else item.value for item in directives["libs"]
    )
    lines.extend(render(item.path) for item in entries)
    try:
        dest = path.resolve()
        if dest in protected or dest.is_relative_to(root / ".solouvm"):
            raise ConfigError(f"--export-f would overwrite a project input or managed file: {path}")
        dest.write_text("".join(f"{line}\n" for line in lines), encoding="utf-8")
    except (OSError, RuntimeError) as exc:
        raise ConfigError(f"--export-f could not write {path}: {exc}") from exc


def _source_label(row: dict[str, object]) -> str:
    label = f"{row['source_kind']}:{row['source']}"
    if row["source_kind"] == "git":
        if row.get("ref"):
            return f"{label} @ {row['ref']}"
        commit = str(row["commit"])[:7] if row.get("commit") else "-"
        return f"{label} @ {commit}"
    return label


def _emit_line(line: str = "") -> None:
    if not ui.is_json_mode() and not ui.is_quiet():
        print(line)


class _DiagnosticError(ConfigError):
    def __init__(self, exc: PkgInputError, root: Path) -> None:
        super().__init__(exc.message, file=exc.file, hint=exc.hint)
        self.row = _entry(exc.item, root)

    def to_dict(self) -> dict[str, object]:
        return {**super().to_dict(), "excluded": [self.row]}


def show_pkg_files(config: Config, args: argparse.Namespace, *, limit: int) -> int:
    assert config.pkgs is not None
    if args.style is not None and args.export_f is None:
        raise ConfigError("--style requires --export-f")
    names = set(args.pkg or ())
    if unknown := names - config.pkgs.keys():
        raise ConfigError(f"--pkg: unknown pkg(s): {', '.join(sorted(unknown))}")
    kinds = {kind.strip() for value in (args.kind or ()) for kind in value.split(",")}
    if "" in kinds:
        raise ConfigError("--kind expects non-empty comma-separated labels")
    root = config.root.resolve()
    try:
        resolved = resolve_pkgs(config)
    except PkgInputError as exc:
        if args.show_excluded:
            raise _DiagnosticError(exc, root) from exc
        raise
    sources = [
        source
        for source in resolved.sources
        if (not names or source.pkg.name in names) and (not kinds or source.pkg.kind in kinds)
    ]
    found = {source.pkg.name for source in sources}
    entries = [item for item in resolved.entries if item.pkg.name in found]
    excluded = (
        [item for item in resolved.excluded if item.pkg.name in found] if args.show_excluded else []
    )
    directives = {
        key: [item for item in values if item.pkg is None or item.pkg in found]
        for key, values in resolved.directives.items()
    }
    counts = Counter(item.pkg.name for item in entries)
    directive_counts = {
        key: Counter(item.pkg for item in values) for key, values in directives.items()
    }
    summary = []
    for source in sources:
        pkg = source.pkg
        checkout = root / ".solouvm/packages" / pkg.name
        commit = (_git_metadata(checkout, "rev-parse", "HEAD") or None) if pkg.git else None
        summary.append(
            {
                "pkg": pkg.name,
                "kind": pkg.kind,
                "source": pkg.source,
                "source_kind": "git" if pkg.git else "dotf" if pkg.dotf else "dir",
                "ref": pkg.ref,
                "commit": commit,
                "priority": source.priority,
                "priority_source": source.priority_source,
                "use_index": source.use_index,
                "files": counts[pkg.name],
                "status": "ready",
                **{key: totals[pkg.name] for key, totals in directive_counts.items()},
            }
        )
    serialized_directives = {
        key: [
            {
                "pkg": item.pkg,
                "group": item.group,
                "value": item.value,
                "origin": str(item.origin),
                **({"path": _display_path(item.path, root)} if item.path else {}),
            }
            for item in values
        ]
        for key, values in directives.items()
    }
    if args.export_f is not None:
        protected = set(resolved.filelists)
        protected.update(item.path for item in resolved.entries)
        protected.update(item.path.path for item in resolved.directives["libs"] if item.path)
        protected.update(root / name for name in ("solouvm.conf.py", "solouvm.local.py", "case.py"))
        _export(Path(args.export_f), root, args.style or "root", entries, directives, protected)
    all_items = [*entries, *excluded]
    shown_items, truncated = output.truncate_items(all_items, limit, more="solouvm files --limit 0")
    if ui.is_json_mode():
        shown = [_entry(item, root) for item in shown_items]
        output.emit_json(
            "files",
            {
                "sources": summary,
                "entries": shown[: len(entries)],
                "total": len(entries),
                "excluded": shown[len(entries) :],
                "directives": serialized_directives,
            },
            truncated=truncated,
        )
        return 0
    enabled_directives = [
        key
        for key, flag in (("incdirs", args.incdirs), ("defines", args.defines), ("libs", args.libs))
        if flag or (args.verbose and key != "libs")
    ]
    explicit_directives = {
        key
        for key, flag in (("incdirs", args.incdirs), ("defines", args.defines), ("libs", args.libs))
        if flag
    }
    directives_by_pkg: dict[str, dict[str | None, list[PkgDirective]]] = {
        key: {} for key in enabled_directives
    }
    for key in enabled_directives:
        for item in directives[key]:
            directives_by_pkg[key].setdefault(item.pkg, []).append(item)

    if not summary:
        _emit_line("(no packages)")
    else:
        ui.compact_table(
            ["PKG", "SOURCE", "PRIORITY", "FILES", "INCDIR", "STATUS"],
            [
                [
                    str(row["pkg"]),
                    _source_label(row),
                    f"{row['priority']} ({row['priority_source']})",
                    str(row["files"]),
                    str(row["incdirs"]),
                    str(row["status"]),
                ]
                for row in summary
            ],
            max_width=0,
        )
    if shown_items:
        has_note = any(item.note not in ("", "-") for item in shown_items)
        file_headers = ["PKG", "GROUP", "PATH", "NOTE"] if has_note else ["PKG", "GROUP", "PATH"]
        ui.compact_table(
            file_headers,
            [
                [
                    item.pkg.name,
                    item.group,
                    _human_path(item, root),
                    *([item.note] if has_note else []),
                ]
                for item in shown_items
            ],
            max_width=0,
        )
    for key in enabled_directives:
        pkg_directive_rows = [
            [pkg_name, _directive_display(item, root), item.group]
            for row in summary
            for pkg_name in (str(row["pkg"]),)
            for item in directives_by_pkg[key].get(pkg_name, [])
        ]
        if pkg_directive_rows:
            ui.compact_table(
                ["PKG", key.upper(), "GROUP"],
                pkg_directive_rows,
                max_width=0,
            )

    config_directives = {
        key: directives_by_pkg[key].get(None, [])
        for key in enabled_directives
        if directives_by_pkg[key].get(None)
    }
    if config_directives:
        _emit_line(
            "  ".join(
                [
                    "PKG  config",
                    "kind=config",
                    f"incdir={directive_counts['incdirs'][None]}",
                    f"define={directive_counts['defines'][None]}",
                    f"lib={directive_counts['libs'][None]}",
                ]
            )
        )
        for key, items in config_directives.items():
            ui.compact_table(
                ["PKG", key.upper(), "GROUP"],
                [["config", _directive_display(item, root), item.group] for item in items],
                max_width=0,
            )
    for key in enabled_directives:
        if key in explicit_directives and not directives[key]:
            _emit_line(f"(no {key})")
            _emit_line()
    if truncated:
        ui.info(f"{truncated['omitted']} more files (solouvm files --limit 0)")
    return 0
