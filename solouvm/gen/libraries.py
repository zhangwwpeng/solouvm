"""Inputs and readiness checks for package compilation libraries."""

from __future__ import annotations

import json
import posixpath
from typing import TYPE_CHECKING

from solouvm.backends import BACKENDS
from solouvm.gen.filelist import render_library_filelist
from solouvm.gen.pkg import PkgFileList
from solouvm.gen.scripts import FAKE_LIB_SH, LIB_JOB_SH, LIB_READY_SH
from solouvm.paths import build_path, lib_build_path

if TYPE_CHECKING:
    from solouvm.backends.base import Backend
    from solouvm.config.schema import Config
    from solouvm.model import Plan
    from solouvm.providers.base import Transport

LIB_JOB = ".solouvm/gen/bin/lib_job.sh"
FAKE_LIB = ".solouvm/gen/bin/fake_lib.sh"
LIB_SUMMARY = ".solouvm/gen/libraries.json"


def library_dirs(plan: Plan, mode: str) -> dict[str, str]:
    return {
        name: lib_build_path(name, mode, plan.simulator or "legacy", key)
        for name, key in plan.lib_builds.get(mode, {}).items()
    }


def recorded_library_backend(plan: Plan, backend: Backend) -> Backend:
    return BACKENDS.get(plan.sim_builtin, backend) if plan.sim_builtin else backend


def library_artifacts(
    config: Config,
    plan: Plan,
    files: PkgFileList,
    backend: Backend,
    b_root: str,
    *,
    render: bool,
) -> dict[str, str]:
    assert files.resolution is not None
    artifacts = {LIB_JOB: LIB_JOB_SH}
    if backend.family == "fake":
        artifacts[FAKE_LIB] = FAKE_LIB_SH
    summary = {}
    for mode, key in plan.builds.items():
        directories = library_dirs(plan, mode)
        summary[mode] = directories
        absolute = {name: posixpath.join(b_root, path) for name, path in directories.items()}
        for name, directory in directories.items():
            artifacts[f"{directory}/filelist.f"] = (
                render_library_filelist(
                    config.root, directory, files.compile_unit(name), config, mode
                )
                if render
                else ""
            )
            if backend.lib_setup_files:
                visible = {dep: absolute[dep] for dep in files.resolution.visible_libraries(name)}
                for filename, text in backend.lib_setup_files(name, visible).items():
                    artifacts[f"{directory}/{filename}"] = text
        if backend.lib_setup_files:
            main = build_path(mode, plan.simulator or backend.name, key)
            for filename, text in backend.lib_setup_files(None, absolute).items():
                artifacts[f"{main}/{filename}"] = text
    artifacts[LIB_SUMMARY] = json.dumps(summary, indent=2) + "\n"
    return artifacts


def recorded_library_artifacts(plan: Plan, backend: Backend) -> list[str]:
    if not plan.lib_builds:
        return []
    backend = recorded_library_backend(plan, backend)
    paths = [LIB_JOB, LIB_SUMMARY]
    if backend.family == "fake":
        paths.append(FAKE_LIB)
    for mode, key in plan.builds.items():
        dirs = library_dirs(plan, mode)
        for name, directory in dirs.items():
            paths.append(f"{directory}/filelist.f")
            if backend.lib_setup_files:
                paths.extend(
                    f"{directory}/{filename}" for filename in backend.lib_setup_files(name, {})
                )
        if backend.lib_setup_files:
            main = build_path(mode, plan.simulator or backend.name, key)
            paths.extend(f"{main}/{filename}" for filename in backend.lib_setup_files(None, {}))
    return paths


def library_readiness(
    transport: Transport,
    *,
    backend: Backend,
    b_root: str,
    library_paths: dict[str, str],
    main: str | None = None,
) -> tuple[list[str], bool]:
    """Check the same B-side predicate used by Make and the library worker."""
    command = (
        LIB_READY_SH
        + r"""
main=$1
shift
for directory in "$@"; do
    if ! lib_ready "$directory"; then printf '%s\n' "$directory"; fi
done
if [ -n "$main" ] && main_ready "$main" "$@"; then printf '\n'; fi
"""
    )
    rc, text = transport.exec_output(
        [
            "bash",
            "-c",
            command,
            "solouvm",
            b_root,
            str(len(backend.lib_outputs)),
            *backend.lib_outputs,
            main or "",
            *library_paths.values(),
        ],
        cwd=".",
        check=False,
    )
    if rc:
        return list(library_paths), False
    failed_paths = set(text.splitlines())
    return [
        name for name, path in library_paths.items() if path in failed_paths
    ], "" in failed_paths
