"""Inputs and readiness checks for package compilation libraries."""

from __future__ import annotations

import hashlib
import json
import posixpath
from collections.abc import Sequence
from typing import TYPE_CHECKING

from solouvm.backends import BACKENDS
from solouvm.backends.vcs import option_groups
from solouvm.gen.filelist import NATIVE_INPUTS, render_library_filelist, render_native_inputs
from solouvm.gen.pkg import PkgFileList
from solouvm.gen.scripts import FAKE_LIB_SH, LIB_JOB_SH, LIB_READY_SH, VCS_LIB_SH
from solouvm.paths import build_path, lib_build_path
from solouvm.providers.transport_ssh import SshTransport

if TYPE_CHECKING:
    from solouvm.backends.base import Backend
    from solouvm.config.schema import Config
    from solouvm.model import Plan
    from solouvm.providers.base import Transport

LIB_JOB = ".solouvm/gen/bin/lib_job.sh"
FAKE_LIB = ".solouvm/gen/bin/fake_lib.sh"
VCS_LIB = ".solouvm/gen/bin/vcs_lib.sh"
LIB_SUMMARY = ".solouvm/gen/libraries.json"


def build_output(backend: Backend, *, incremental: bool = False) -> tuple[str, str]:
    if backend.family == "questa":
        return "directory", "qrun.out"
    if backend.family == "fake" or (incremental and backend.family == "xezim"):
        return "none", ""
    if backend.family == "xrun":
        return "file", backend.simv
    return "executable", backend.simv


def reuse_receipt_dir(plan: Plan, mode: str) -> str:
    return f".solouvm/runs/{plan.run_id}/build-reuse-{plan.build_reuse[mode]}"


def build_reuse_warnings(
    plan: Plan, transport: Transport, modes: Sequence[str] | None = None
) -> list[str]:
    return [warning for warning in build_reuse_receipts(plan, transport, modes).values() if warning]


def build_reuse_receipts(
    plan: Plan, transport: Transport, modes: Sequence[str] | None = None
) -> dict[tuple[str, str], str]:
    receipt_dirs = {
        posixpath.basename(reuse_receipt_dir(plan, mode)): mode
        for mode in (modes if modes is not None else plan.build_reuse)
        if mode in plan.build_reuse
    }
    if not receipt_dirs:
        return {}
    receipts = transport.read_many(
        f".solouvm/runs/{plan.run_id}/build-reuse-*/*",
        **({"timeout": 30} if type(transport) is SshTransport else {}),
    )
    return {
        (
            receipt_dirs[posixpath.basename(posixpath.dirname(path))],
            posixpath.basename(path),
        ): warning.strip()
        for path, warning in sorted(receipts.items())
        if posixpath.basename(posixpath.dirname(path)) in receipt_dirs
    }


def vcs_uvm_args(config: Config, mode: str) -> list[str]:
    build = config.builds[mode]
    defines = {value.partition("=")[0]: value for value in [*config.defines, *build.defines]}
    args = [f"+define+{value}" for value in defines.values()]
    for group in option_groups(build.compile_opts):
        if group[0].startswith("+define+") or group[0].partition("=")[0] == "-ntb_define":
            args.extend(group)
    return args


def vcs_uvm_key(config: Config, mode: str, tool_identity: object) -> str:
    payload = json.dumps(
        [tool_identity, config.builds[mode].coverage, vcs_uvm_args(config, mode)],
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha1(payload).hexdigest()[:12]


def _vcs_uvm_entry(
    plan: Plan,
    backend: Backend,
    mode: str,
    b_root: str,
    directories: dict[str, str],
    uvm_key: str | None,
) -> tuple[str, str] | None:
    if uvm_key is None:
        return None
    taken = {name.lower() for name in directories}
    uvm_name = "uvm" if "uvm" not in taken else "_solouvm_uvm"
    rel = lib_build_path(uvm_name, mode, plan.simulator or backend.name, uvm_key)
    return uvm_name, posixpath.join(b_root, rel)


def library_dirs(plan: Plan, mode: str) -> dict[str, str]:
    return {
        name: lib_build_path(name, mode, plan.simulator or "legacy", key)
        for name, key in plan.lib_builds.get(mode, {}).items()
    }


def library_requirements(directories: dict[str, str], contents: dict[str, str]) -> list[str]:
    return [
        f"{path}={contents[f'lib-{name}']}" if f"lib-{name}" in contents else path
        for name, path in directories.items()
    ]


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
    uvm_keys: dict[str, str],
) -> dict[str, str]:
    assert files.resolution is not None
    artifacts = {LIB_JOB: LIB_JOB_SH}
    if backend.family == "fake":
        artifacts[FAKE_LIB] = FAKE_LIB_SH
    elif backend.family == "vcs":
        artifacts[VCS_LIB] = VCS_LIB_SH
    summary = {}
    for mode, key in plan.builds.items():
        directories = library_dirs(plan, mode)
        summary[mode] = directories
        absolute = {name: posixpath.join(b_root, path) for name, path in directories.items()}
        uvm_entry = _vcs_uvm_entry(plan, backend, mode, b_root, directories, uvm_keys.get(mode))
        uvm_prefix = {uvm_entry[0]: uvm_entry[1]} if uvm_entry is not None else {}
        for name, directory in directories.items():
            if mode in plan.build_contents and backend.family == "vcs":
                artifacts[f"{directory}/{NATIVE_INPUTS}"] = (
                    render_native_inputs(config.root, files.compile_unit(name)) if render else ""
                )
            artifacts[f"{directory}/filelist.f"] = (
                render_library_filelist(
                    config.root, directory, files.compile_unit(name), config, mode
                )
                if render
                else ""
            )
            if backend.lib_setup_files:
                visible = {
                    **uvm_prefix,
                    **{dep: absolute[dep] for dep in files.resolution.visible_libraries(name)},
                }
                for filename, text in backend.lib_setup_files(name, visible).items():
                    artifacts[f"{directory}/{filename}"] = text
        if backend.lib_setup_files:
            main = build_path(mode, plan.simulator or backend.name, key)
            for filename, text in backend.lib_setup_files(None, {**uvm_prefix, **absolute}).items():
                artifacts[f"{main}/{filename}"] = text
    artifacts[LIB_SUMMARY] = json.dumps(summary, indent=2) + "\n"
    return artifacts


def recorded_library_artifacts(plan: Plan, backend: Backend) -> list[str]:
    if not plan.lib_builds:
        return [LIB_JOB] if plan.build_reuse else []
    backend = recorded_library_backend(plan, backend)
    paths = [LIB_JOB, LIB_SUMMARY]
    if backend.family == "fake":
        paths.append(FAKE_LIB)
    elif backend.family == "vcs":
        paths.append(VCS_LIB)
    for mode, key in plan.builds.items():
        dirs = library_dirs(plan, mode)
        for name, directory in dirs.items():
            paths.append(f"{directory}/filelist.f")
            if mode in plan.build_contents and backend.family == "vcs":
                paths.append(f"{directory}/{NATIVE_INPUTS}")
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
    reuse: bool = False,
    contents: dict[str, str] | None = None,
) -> tuple[list[str], bool]:
    """Check the same B-side predicate used by Make and the library worker."""
    command = (
        r"""
reuse=$1
output_kind=$2
build_output=$3
revision=$4
shift 4
"""
        + LIB_READY_SH
        + r"""
main=$1
shift
for directory in "$@"; do
    if ! lib_ready "$directory"; then printf '%s\n' "${directory%%=*}"; fi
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
            str(int(reuse)),
            *build_output(backend, incremental=bool(contents)),
            (contents or {}).get("main", ""),
            b_root,
            str(len(backend.lib_outputs)),
            *backend.lib_outputs,
            main or "",
            *library_requirements(library_paths, contents or {}),
        ],
        cwd=".",
        check=False,
        **({"timeout": 30} if reuse and type(transport) is SshTransport else {}),
    )
    if rc:
        return list(library_paths), False
    failed_paths = set(text.splitlines())
    return [
        name for name, path in library_paths.items() if path in failed_paths
    ], "" in failed_paths
