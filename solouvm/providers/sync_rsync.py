"""Two-step ``rsync`` sync for source tree plus explicit generated file manifest (H-08, H-09)."""

from __future__ import annotations

import os
import re
import shlex
import subprocess
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path

from solouvm.errors import InfraError
from solouvm.gen.shell import check_no_newlines
from solouvm.providers.base import Transport, log_command

__all__ = ["RsyncChanges", "RsyncSync"]


@dataclass(frozen=True)
class RsyncChanges:
    transferred: frozenset[str] = frozenset()
    deleted: frozenset[str] = frozenset()

    def __or__(self, other: RsyncChanges) -> RsyncChanges:
        return RsyncChanges(self.transferred | other.transferred, self.deleted | other.deleted)


def _itemized_changes(output: str) -> RsyncChanges:
    transferred: set[str] = set()
    deleted: set[str] = set()
    for line in output.split("\n"):
        item, separator, name = line.partition("|")
        if separator and item.rstrip() == "*deleting":
            deleted.add(_decode_name(name.rstrip("/")))
        elif line.startswith("*deleting "):
            deleted.add(_decode_name(line.removeprefix("*deleting ").rstrip("/")))
        elif separator and len(item) in (9, 11) and item[0] in "<>ch" and item[1] in "fLDS":
            transferred.add(_decode_name(name))
    return RsyncChanges(frozenset(transferred), frozenset(deleted))


def _decode_name(name: str) -> str:
    raw = re.sub(rb"\\#([0-3][0-7]{2})", lambda match: bytes([int(match[1], 8)]), os.fsencode(name))
    return os.fsdecode(raw).removeprefix("./")


def _normalize_manifest(tree: Path, files: Iterable[str]) -> list[str]:
    """Convert generated file paths to deduplicated POSIX paths relative to ``tree``."""
    resolved_tree = tree.resolve()
    rel_files: list[str] = []
    seen: set[str] = set()
    for raw in files:
        text = check_no_newlines(os.fspath(raw), field="sync file")
        candidate = Path(text)
        if candidate.is_absolute():
            if candidate.is_relative_to(tree):
                rel = candidate.relative_to(tree).as_posix()
            elif candidate.resolve().is_relative_to(resolved_tree):
                rel = candidate.resolve().relative_to(resolved_tree).as_posix()
            else:
                raise InfraError(
                    f"generated file {text!r} is outside project root {str(tree)!r}",
                    code="PROVIDER_FAILED",
                )
        else:
            rel = text.replace(os.sep, "/") if os.sep != "/" else text
            while rel.startswith("./"):
                rel = rel[2:]
            if rel in ("", ".") or rel.startswith("../") or "/../" in rel or rel == "..":
                raise InfraError(
                    f"generated file {text!r} escapes project root {str(tree)!r}",
                    code="PROVIDER_FAILED",
                )
        if rel not in seen:
            seen.add(rel)
            rel_files.append(rel)
    return rel_files


class RsyncSync:
    """Sync source tree (excluding ``.git/`` and ``.solouvm/``) then explicit generated files."""

    kind: str = "rsync"

    def __init__(
        self,
        exclude: Sequence[str] = (),
        delete: bool = False,
        remote_workdir: str | None = None,
        host: str | None = None,
        ssh_opts: Sequence[str] | str = (),
    ) -> None:
        self.exclude: tuple[str, ...] = tuple(
            check_no_newlines(str(pat), field="sync.exclude") for pat in exclude
        )
        self.delete: bool = bool(delete)
        self.remote_workdir: str | None = (
            check_no_newlines(remote_workdir, field="sync.remote_workdir")
            if remote_workdir is not None
            else None
        )
        self.host: str | None = (
            check_no_newlines(host, field="sync.host") if host is not None else None
        )
        raw_opts = shlex.split(ssh_opts) if isinstance(ssh_opts, str) else list(ssh_opts)
        self.ssh_opts: tuple[str, ...] = tuple(
            check_no_newlines(str(opt), field="ssh_opts") for opt in raw_opts
        )

    def _dest_and_rsh(self, transport: Transport) -> tuple[str, list[str]]:
        host = self.host if self.host is not None else getattr(transport, "host", None)
        workdir = (
            self.remote_workdir
            if self.remote_workdir is not None
            else getattr(transport, "workdir", None)
        )
        if not workdir:
            raise InfraError(
                "rsync sync requires remote workdir on transport or sync configuration",
                code="PROVIDER_FAILED",
            )
        workdir_clean = workdir.rstrip("/") or "/"
        dest_dir = f"{workdir_clean}/" if workdir_clean != "/" else "/"
        if host:
            ssh_opts = self.ssh_opts or tuple(getattr(transport, "ssh_opts", ()))
            rsh_cmd = shlex.join(["ssh", *ssh_opts]) if ssh_opts else "ssh"
            return f"{host}:{dest_dir}", ["-e", rsh_cmd]
        return dest_dir, []

    def _run_rsync(
        self, cmd: list[str], *, input_text: str | None = None, timeout: float | None = None
    ) -> RsyncChanges:
        log_command(cmd)
        try:
            proc = subprocess.run(
                cmd,
                input=input_text,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="surrogateescape",
                check=False,
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise InfraError("rsync timed out during sync", code="PROVIDER_FAILED") from exc
        except OSError as exc:
            raise InfraError(f"rsync failed: {exc}", code="PROVIDER_FAILED") from exc
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            msg = f"rsync failed with exit code {proc.returncode}"
            if detail:
                msg += f": {detail}"
            raise InfraError(msg, code="PROVIDER_FAILED")
        return _itemized_changes(proc.stdout)

    def push(
        self,
        transport: Transport,
        tree: str,
        files: Iterable[str],
        *,
        timeout: float | None = None,
        sources: bool = True,
        changed_fingerprints: Iterable[str] = (),
        previous: RsyncChanges | None = None,
    ) -> RsyncChanges:
        """Push sources and generated files, forcing fingerprint changes missed by quick checks."""
        tree_path = Path(tree)
        manifest = _normalize_manifest(tree_path, files)
        changed = _normalize_manifest(tree_path, changed_fingerprints)
        src = f"{str(tree_path).rstrip('/')}/"
        dest, rsh_args = self._dest_and_rsh(transport)

        base = ["rsync", "-a", "--no-times", "--itemize-changes", "--out-format=%i|%n", *rsh_args]
        tree_cmd = [*base, "--checksum"]
        if self.delete:
            tree_cmd.append("--delete")
        tree_cmd.extend(["--exclude=.git/", "--exclude=.solouvm/"])
        for pat in self.exclude:
            tree_cmd.append(f"--exclude={pat}")
        tree_cmd.extend([src, dest])
        deadline = time.monotonic() + timeout if timeout is not None else None
        changes = previous or RsyncChanges()
        if sources:
            changes |= self._run_rsync(tree_cmd, timeout=timeout)

        def push_files(paths: list[str], check_mode: str) -> RsyncChanges:
            remaining = deadline - time.monotonic() if deadline is not None else None
            if remaining is not None and remaining <= 0:
                raise InfraError("rsync timed out during sync", code="PROVIDER_FAILED")
            files_cmd = [*base, check_mode, "--files-from=-", src, dest]
            return self._run_rsync(files_cmd, input_text="\n".join(paths) + "\n", timeout=remaining)

        if manifest:
            changes |= push_files(manifest, "--checksum")
        missed = [path for path in changed if path not in changes.transferred]
        if missed:
            changes |= push_files(missed, "--ignore-times")
        return changes
