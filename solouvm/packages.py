"""Git/local package fetching, priority ordering, dependency checking, and file collection."""

from __future__ import annotations

import os
import shutil
import subprocess
from collections.abc import Iterable, Sequence
from dataclasses import replace
from pathlib import Path

from solouvm import runtime
from solouvm.collect.files import (
    DEFAULT_FILELIST_PRIORITY,
    FILELIST_NAME,
    FileList,
    load_filelist_meta,
)
from solouvm.config.pkg import Pkg, check_inline_filelist
from solouvm.config.schema import Config, PackageConfig
from solouvm.errors import ConfigError, InfraError, SolouvmError
from solouvm.providers.base import log_command

PACKAGES_DIR = ".solouvm/packages"
IGNORED_DIRS = {".git", ".svn", "__pycache__"}


def _run_git(args: Sequence[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    cmd = ["git", *args] if cwd is None else ["git", "-C", str(cwd), *args]
    log_command(cmd)
    try:
        return subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError as exc:
        raise InfraError(
            f"failed to run git: {exc}",
            code="PROVIDER_FAILED",
            hint="ensure 'git' is installed and reachable on A",
        ) from exc


def _clone_package_repo(pkg_name: str, repo: str, ref: str | None, clone_dir: Path) -> str:
    if ref is None:
        proc = _run_git(["clone", "--depth", "1", "--", repo, str(clone_dir)])
        if proc.returncode != 0:
            detail = proc.stderr.strip() or proc.stdout.strip()
            raise InfraError(
                f"package {pkg_name!r}: git clone {repo!r} failed: "
                f"{detail or f'exit code {proc.returncode}'}",
                code="PROVIDER_FAILED",
                hint=f"check pkgs.{pkg_name}.git URL and git access",
            )
    else:
        proc = _run_git(["clone", "--depth", "1", "--branch", ref, "--", repo, str(clone_dir)])
        if proc.returncode != 0:
            if clone_dir.exists():
                shutil.rmtree(clone_dir)
            clone_dir.mkdir(parents=True, exist_ok=True)
            failed: subprocess.CompletedProcess[str] | None = None
            for args in (
                ["init"],
                ["fetch", "--depth", "1", "--", repo, ref],
                ["checkout", "--detach", "FETCH_HEAD"],
            ):
                step = _run_git(args, cwd=clone_dir)
                if step.returncode != 0:
                    failed = step
                    break
            if failed is not None:
                if clone_dir.exists():
                    shutil.rmtree(clone_dir)
                full_proc = _run_git(["clone", "--no-checkout", "--", repo, str(clone_dir)])
                co_proc = (
                    _run_git(["checkout", "--detach", ref], cwd=clone_dir)
                    if full_proc.returncode == 0
                    else None
                )
                if co_proc is None or co_proc.returncode != 0:
                    err_proc = co_proc if co_proc is not None else full_proc
                    detail = (
                        err_proc.stderr.strip()
                        or err_proc.stdout.strip()
                        or failed.stderr.strip()
                        or proc.stderr.strip()
                    )
                    raise InfraError(
                        f"package {pkg_name!r}: git fetch {repo!r} at {ref!r} failed: "
                        f"{detail or f'exit code {err_proc.returncode}'}",
                        code="PROVIDER_FAILED",
                        hint=f"check pkgs.{pkg_name}.git URL and pkgs.{pkg_name}.ref",
                    )

    rev_proc = _run_git(["rev-parse", "--short", "HEAD"], cwd=clone_dir)
    if rev_proc.returncode != 0:
        return ""
    return rev_proc.stdout.strip()


def _git_metadata(repo_dir: Path, *args: str) -> str | None:
    if not (repo_dir / ".git").exists():
        return None
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "-C", str(repo_dir), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _best_effort_commit(repo_dir: Path) -> str | None:
    return _git_metadata(repo_dir, "rev-parse", "--short", "HEAD") or None


def _pkg_repo_dir(root: Path, pkg_cfg: PackageConfig) -> Path:
    if pkg_cfg.path is not None:
        raw = Path(pkg_cfg.path).expanduser()
        target = raw if raw.is_absolute() else (root / raw)
        return Path(os.path.normpath(target.absolute()))
    return root / PACKAGES_DIR / pkg_cfg.name


def package_head(root: Path, package: PackageConfig) -> str | None:
    """Read a fetched package HEAD for A-side configuration placeholders."""
    if package.git is None:
        return None
    head = _git_metadata(_pkg_repo_dir(root, package), "rev-parse", "HEAD")
    return head[:12] if head else None


def package_snapshot(config: Config) -> list[dict[str, object]]:
    """Snapshot the identity of each package in the selected view without fetching."""
    result = []
    for package in config.packages.values():
        repo = _pkg_repo_dir(config.root, package)
        commit = _git_metadata(repo, "rev-parse", "HEAD") or None
        status = _git_metadata(repo, "status", "--porcelain") if commit is not None else None
        result.append(
            {
                "name": package.name,
                "source_kind": "git" if package.git is not None else "path",
                "source": package.git if package.git is not None else package.path,
                "ref": package.ref,
                "subdir": package.subdir,
                "commit": commit,
                "dirty": bool(status) if status is not None else None,
            }
        )
    return result


def _select_package_names(config: Config, names: Sequence[str] | None) -> list[str]:
    if names is None or len(names) == 0:
        return list(config.packages.keys())
    unknown = [n for n in names if n not in config.packages]
    if unknown:
        avail = ", ".join(config.packages.keys()) or "(none)"
        raise ConfigError(
            f"unknown package(s): {', '.join(repr(n) for n in unknown)} (configured: {avail})",
            code="CFG_INVALID",
        )
    deduped: list[str] = []
    for n in names:
        if n not in deduped:
            deduped.append(n)
    return deduped


def ensure_packages(
    config: Config,
    *,
    force_update: bool = False,
    names: Sequence[str] | None = None,
) -> list[dict[str, object]]:
    """Ensure configured packages exist on disk; clone git repos only when missing (or forced)."""
    root = Path(config.root)
    selected = _select_package_names(config, names)
    packages_base = root / PACKAGES_DIR
    results: list[dict[str, object]] = []

    for pkg_name in selected:
        pkg_cfg = config.packages[pkg_name]
        repo_dir = _pkg_repo_dir(root, pkg_cfg)

        if pkg_cfg.path is not None:
            if not repo_dir.is_dir():
                raise ConfigError(
                    f"local package {pkg_name!r} directory does not exist: {repo_dir}",
                    code="FILES_MISSING",
                    hint=f"check pkgs.{pkg_name}.path in config",
                )
            results.append(
                {
                    "name": pkg_name,
                    "source_kind": "path",
                    "path": str(repo_dir),
                    "fetched": False,
                    "status": "local",
                }
            )
            continue

        assert pkg_cfg.git is not None
        if repo_dir.exists() and not repo_dir.is_dir():
            raise ConfigError(
                f"package path {repo_dir} exists but is not a directory",
                code="CFG_INVALID",
                hint=f"remove {repo_dir} and retry",
            )

        if not force_update and repo_dir.is_dir():
            results.append(
                {
                    "name": pkg_name,
                    "source_kind": "git",
                    "path": str(repo_dir),
                    "fetched": False,
                    "status": "cached",
                }
            )
            continue

        packages_base.mkdir(parents=True, exist_ok=True)
        tmp_dir = packages_base / f".{pkg_name}.tmp.{os.getpid()}"
        backup_dir = packages_base / f".{pkg_name}.bak.{os.getpid()}"
        for candidate in (tmp_dir, backup_dir):
            if candidate.exists():
                shutil.rmtree(candidate)

        try:
            commit = _clone_package_repo(pkg_name, pkg_cfg.git, pkg_cfg.ref, tmp_dir)
            if repo_dir.is_dir():
                repo_dir.replace(backup_dir)
                try:
                    tmp_dir.replace(repo_dir)
                except OSError as exc:
                    if not repo_dir.exists() and backup_dir.exists():
                        backup_dir.replace(repo_dir)
                    raise InfraError(
                        f"failed to swap updated package {pkg_name!r}: {exc}",
                        code="PROVIDER_FAILED",
                    ) from exc
                shutil.rmtree(backup_dir, ignore_errors=True)
                status = "updated"
            else:
                tmp_dir.replace(repo_dir)
                status = "cloned"
        finally:
            if tmp_dir.exists():
                shutil.rmtree(tmp_dir, ignore_errors=True)

        results.append(
            {
                "name": pkg_name,
                "source_kind": "git",
                "path": str(repo_dir),
                "commit": commit,
                "fetched": True,
                "status": status,
            }
        )

    return results


def collect_project_files(config: Config, *, auto_fetch: bool = True) -> FileList:
    """Collect compile inputs from selected packages, fetching managed checkouts as needed."""
    from solouvm.gen.pkg import package_files

    if auto_fetch:
        ensure_packages(_unified_git_config(config, _unified_pkg_variants(config).values()))
        config = config.refresh_package_commits()
    return package_files(config)


def package_sync_files(root: Path, config: Config) -> list[str]:
    """Return root-relative POSIX file paths for cloned git packages to include in B sync."""
    files: set[str] = set()
    for pkg_cfg in config.packages.values():
        if pkg_cfg.git is None:
            continue
        pkg_dir = root / PACKAGES_DIR / pkg_cfg.name
        for dirpath, dirs, filenames in os.walk(pkg_dir, followlinks=False):
            dirs[:] = sorted(set(dirs) - IGNORED_DIRS)
            files.update(
                (Path(dirpath) / filename).relative_to(root).as_posix()
                for filename in set(filenames) - IGNORED_DIRS
                if (Path(dirpath) / filename).is_file()
            )
    return sorted(files)


def _unified_pkg_variants(
    config: Config,
    *,
    all_simulators: bool = False,
) -> dict[str, tuple[Pkg, list[str]]]:
    assert config.pkgs is not None
    variants: dict[str, tuple[Pkg, list[str]]] = {}
    names = config.simulators if all_simulators else (config.active_simulator,)
    for name in names:
        view = config if name == config.active_simulator else config.for_simulator(name)
        for selection in view.pkg_use:
            pkg = config.pkgs[selection.name]
            variants.setdefault(pkg.name, (pkg, []))[1].append(name)
    return variants


def _unified_git_config(config: Config, variants: Iterable[tuple[Pkg, list[str]]]) -> Config:
    return replace(
        config,
        packages={
            pkg.name: PackageConfig(name=pkg.name, git=pkg.git, ref=pkg.ref)
            for pkg, _ in variants
            if pkg.git is not None
        },
    )


def list_packages(config: Config, *, all_simulators: bool = False) -> list[dict[str, object]]:
    """Inspect selected packages without fetching checkouts."""
    rows = []
    for pkg, simulators in _unified_pkg_variants(config, all_simulators=all_simulators).values():
        checkout = config.root.resolve() / PACKAGES_DIR / pkg.name if pkg.git else pkg.root
        filelist = pkg.dotf or pkg.root / FILELIST_NAME
        priority = pkg.priority
        depends = list(pkg.depends)
        error = None
        if not checkout.is_dir():
            error = "not fetched" if pkg.git else "directory missing"
        elif pkg.inline:
            try:
                check_inline_filelist(filelist, f"pkg {pkg.name!r} FILES")
            except ConfigError as exc:
                error = exc.message
            if error is None and (
                not pkg.root.is_dir() or not os.access(pkg.root, os.R_OK | os.X_OK)
            ):
                error = f"source directory missing or unreadable: {pkg.root}"
        elif not filelist.is_file() or not os.access(filelist, os.R_OK):
            error = f"filelist missing or unreadable: {filelist}"
        elif not pkg.dotf:
            try:
                with runtime.simulator_context(config.simulators[simulators[0]]):
                    meta = load_filelist_meta(pkg.root, pkg_model=True)
                priority = meta.priority
                depends = list(meta.depends)
            except SolouvmError as exc:
                error = exc.message
        rows.append(
            {
                "name": pkg.name,
                "source_kind": "git" if pkg.git else "dotf" if pkg.dotf else "path",
                "source": pkg.source,
                "ref": pkg.ref,
                "subdir": str(pkg.root.relative_to(checkout)) if pkg.root != checkout else None,
                "path": str(checkout),
                "root_dir": str(pkg.root),
                "exists": pkg.root.is_dir(),
                "commit": _best_effort_commit(checkout) if pkg.git and checkout.is_dir() else None,
                "priority": DEFAULT_FILELIST_PRIORITY if priority is None else priority,
                "depends": depends,
                "filelist_ok": error is None,
                "error": error,
                "simulators": simulators,
            }
        )
    return rows


def _sync_packages(
    config: Config, *, names: Sequence[str] | None, all_simulators: bool, force_update: bool
) -> dict[str, object]:
    from solouvm.collect.pkg import resolve_pkgs

    variants = _unified_pkg_variants(config, all_simulators=all_simulators)
    git_config = _unified_git_config(config, variants.values())
    results = ensure_packages(git_config, names=names, force_update=force_update)
    orders = {}
    simulators = config.simulators if all_simulators else (config.active_simulator,)
    for name in simulators:
        view = config if name == config.active_simulator else config.for_simulator(name)
        git_packages = _unified_git_config(view, _unified_pkg_variants(view).values()).packages
        if all(_pkg_repo_dir(config.root, pkg).is_dir() for pkg in git_packages.values()):
            orders[name] = [source.pkg.name for source in resolve_pkgs(view).sources]
    if all_simulators:
        results = [{**item, "simulators": variants[str(item["name"])][1]} for item in results]
    data: dict[str, object] = {
        "packages": results,
        "resolved_order": list(dict.fromkeys(pkg for order in orders.values() for pkg in order)),
    }
    if all_simulators:
        data["simulator_orders"] = orders
    return data


def sync_packages(
    config: Config, *, names: Sequence[str] | None = None, all_simulators: bool = False
) -> dict[str, object]:
    """Clone missing Git packages and validate dependency order."""
    return _sync_packages(config, names=names, all_simulators=all_simulators, force_update=False)


def update_packages(
    config: Config, *, names: Sequence[str] | None = None, all_simulators: bool = False
) -> dict[str, object]:
    """Refresh selected Git checkouts and validate dependency order."""
    return _sync_packages(config, names=names, all_simulators=all_simulators, force_update=True)
