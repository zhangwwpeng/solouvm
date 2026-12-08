"""Git sync: require a clean working tree, sync code via git, push artifacts via transport."""

from __future__ import annotations

import os
import subprocess
import time
from collections.abc import Iterable
from pathlib import Path

from solouvm.errors import InfraError
from solouvm.gen.shell import check_no_newlines
from solouvm.providers.base import Transport, log_command
from solouvm.providers.transport_local import LocalTransport
from solouvm.providers.transport_ssh import SshTransport

__all__ = ["GitSync"]


def _run_git(tree: str, args: list[str], *, timeout: float | None = None) -> str:
    cmd = ["git", "-C", tree, *args]
    log_command(cmd)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise InfraError(f"git {args[0]} timed out during sync", code="PROVIDER_FAILED") from exc
    except OSError as exc:
        raise InfraError(f"git failed: {exc}", code="PROVIDER_FAILED") from exc
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip()
        msg = f"git {' '.join(args)} failed with exit code {proc.returncode}"
        if detail:
            msg += f": {detail}"
        raise InfraError(msg, code="PROVIDER_FAILED")
    return proc.stdout


def _rel_to_tree(tree: Path, raw: str) -> str:
    text = check_no_newlines(os.fspath(raw), field="sync file")
    candidate = Path(text)
    if candidate.is_absolute():
        resolved_tree = tree.resolve()
        if candidate.is_relative_to(tree):
            return candidate.relative_to(tree).as_posix()
        if candidate.resolve().is_relative_to(resolved_tree):
            return candidate.resolve().relative_to(resolved_tree).as_posix()
        raise InfraError(
            f"generated file {text!r} is outside project root {str(tree)!r}",
            code="PROVIDER_FAILED",
        )
    rel = text.replace(os.sep, "/") if os.sep != "/" else text
    while rel.startswith("./"):
        rel = rel[2:]
    if rel in ("", ".") or rel.startswith("../") or "/../" in rel or rel == "..":
        raise InfraError(
            f"generated file {text!r} escapes project root {str(tree)!r}",
            code="PROVIDER_FAILED",
        )
    return rel


class GitSync:
    """Sync source tree through git (clean tree required) and generated files via ``put``."""

    kind: str = "git"

    def __init__(self, remote: str = "origin", branch: str | None = None) -> None:
        self.remote: str = check_no_newlines(remote or "origin", field="sync.remote")
        self.branch: str | None = (
            check_no_newlines(branch, field="sync.branch") if branch is not None else None
        )

    def push(
        self, transport: Transport, tree: str, files: Iterable[str], *, timeout: float | None = None
    ) -> None:
        """Check clean tree, sync git commit on B, then transfer ``files`` via ``transport.put``."""
        tree_str = os.fspath(tree)
        deadline = time.monotonic() + timeout if timeout is not None else None

        def remaining() -> float | None:
            if deadline is None:
                return None
            left = deadline - time.monotonic()
            if left <= 0:
                raise InfraError("git sync timed out", code="PROVIDER_FAILED")
            return left

        def git(args: list[str]) -> str:
            return _run_git(tree_str, args, timeout=remaining())

        def remote(argv: list[str], *, check: bool = True) -> int:
            wait = remaining()
            if wait is not None and type(transport) is SshTransport:
                return transport.exec(argv, cwd=".", check=check, timeout=wait)
            if wait is not None and type(transport) is LocalTransport:
                rc, _, _ = transport.exec_capture(argv, cwd=".", check=check, timeout=wait)
                return rc
            return transport.exec(argv, cwd=".", check=check)

        status_out = git(["status", "--porcelain"])
        if status_out.strip():
            raise InfraError(
                "working tree has uncommitted changes; commit or use rsync sync",
                code="GIT_DIRTY",
                hint="set sync.kind = 'rsync' in solouvm.local.py",
            )

        commit = git(["rev-parse", "HEAD"]).strip()

        if self.branch:
            branch_commit = git(
                ["rev-parse", "--verify", f"refs/heads/{self.branch}^{{commit}}"]
            ).strip()
            if branch_commit != commit:
                raise InfraError(
                    f"HEAD ({commit[:12]}) does not match configured sync.branch "
                    f"{self.branch!r} ({branch_commit[:12]})",
                    code="PROVIDER_FAILED",
                    hint=(
                        f"checkout {self.branch!r}, unset sync.branch, or use sync.kind = 'rsync'"
                    ),
                )
            git(["push", self.remote, self.branch])
            remote(["git", "fetch", self.remote, self.branch])
            remote(["git", "checkout", "-B", self.branch, commit])
        else:
            try:
                remote_probe = subprocess.run(
                    ["git", "-C", tree_str, "remote", "get-url", self.remote],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=remaining(),
                )
                if remote_probe.returncode == 0:
                    branch_probe = subprocess.run(
                        ["git", "-C", tree_str, "symbolic-ref", "--short", "-q", "HEAD"],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=remaining(),
                    )
                    if branch_probe.returncode == 0 and branch_probe.stdout.strip():
                        git(["push", self.remote, branch_probe.stdout.strip()])
            except subprocess.TimeoutExpired as exc:
                raise InfraError("git probe timed out during sync", code="PROVIDER_FAILED") from exc
            remote(["git", "fetch", self.remote])
            remote(["git", "checkout", commit])

        verify_rc = remote(
            ["sh", "-c", 'test "$(git rev-parse HEAD)" = "$1"', "_", commit],
            check=False,
        )
        if verify_rc != 0:
            raise InfraError(
                f"remote checkout HEAD does not match planned A commit {commit[:12]}",
                code="PROVIDER_FAILED",
            )

        self.push_files(transport, tree_str, files, timeout=remaining())

    def push_files(
        self, transport: Transport, tree: str, files: Iterable[str], *, timeout: float | None = None
    ) -> None:
        """Transfer explicit files without changing the B Git checkout."""
        deadline = time.monotonic() + timeout if timeout is not None else None
        tree_path = Path(tree)
        seen: set[str] = set()
        for raw_file in files:
            rel = _rel_to_tree(tree_path, raw_file)
            if rel in seen:
                continue
            seen.add(rel)
            local_file = tree_path / rel
            try:
                data = local_file.read_bytes()
            except OSError as exc:
                raise InfraError(
                    f"cannot read generated file {local_file}: {exc}",
                    code="PROVIDER_FAILED",
                ) from exc
            wait = deadline - time.monotonic() if deadline is not None else None
            if wait is not None and wait <= 0:
                raise InfraError("git sync timed out", code="PROVIDER_FAILED")
            if wait is not None and type(transport) is SshTransport:
                transport.put(rel, data, timeout=wait, atomic=True)
            elif wait is not None and type(transport) is LocalTransport:
                transport.put(rel, data, atomic=True)
            else:
                transport.put(rel, data)
