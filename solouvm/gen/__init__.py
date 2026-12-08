"""Code/Makefile/filelist/script generation for B-side execution (architecture.md §4-§5)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from solouvm.backends import fake_sim_source
from solouvm.gen.filelist import write_filelists
from solouvm.gen.libraries import FAKE_LIB, LIB_JOB, library_artifacts
from solouvm.gen.makefile import (
    PLACEHOLDERS,
    expand_template,
    render_entry_makefile,
    render_root_makefile,
    render_run_mk,
)
from solouvm.gen.pkg import PkgFileList, package_files
from solouvm.gen.scripts import LAUNCH_SH, LIB_JOB_SH, RUN_JOB_SH, render_launch, render_run_job
from solouvm.gen.shell import make_escape, relpath, sh_quote
from solouvm.packages import package_sync_files
from solouvm.report.json import atomic_write_text

if TYPE_CHECKING:
    from solouvm.backends.base import Backend
    from solouvm.collect.files import FileList
    from solouvm.config.schema import Config
    from solouvm.model import Plan

__all__ = [
    "LAUNCH_SH",
    "PLACEHOLDERS",
    "RUN_JOB_SH",
    "expand_template",
    "make_escape",
    "relpath",
    "render_entry_makefile",
    "render_launch",
    "render_root_makefile",
    "render_run_job",
    "render_run_mk",
    "sh_quote",
    "write_filelists",
    "write_generated_project_files",
]


def _write_text(path: Path, text: str, *, mode: int | None = None) -> None:
    atomic_write_text(path, text)
    if mode is not None:
        path.chmod(mode)


def write_generated_project_files(
    *,
    config: Config,
    plan: Plan,
    files: FileList,
    backend: Backend,
    build_keys: dict[str, str] | None = None,
    provider_setup: str | None = None,
    transport_host: str | None = None,
    version: str = "0.1.0",
    b_root: str | None = None,
    uvm_keys: dict[str, str] | None = None,
    unverified: dict[str, dict[str, list[str]]] | None = None,
    rebuild: bool = False,
) -> list[str]:
    """Write all generated B-side files and return sorted root-relative push manifest paths."""
    root = Path(config.root)
    files = package_files(config, files)
    keys = dict(plan.builds if build_keys is None else build_keys)
    manifest: list[str] = []

    scripts = (
        (".solouvm/gen/bin/run_job.sh", render_run_job(version)),
        (".solouvm/gen/bin/launch.sh", render_launch(version, transport_host=transport_host)),
        (".solouvm/gen/bin/fake_sim.sh", fake_sim_source()),
    )
    for rel_path, content in scripts:
        _write_text(root / rel_path, content, mode=0o755)
        manifest.append(rel_path)

    if backend.family == "vcs":
        vcs_tcl_rel = ".solouvm/gen/bin/vcs_wave.tcl"
        _write_text(
            root / vcs_tcl_rel,
            "fsdbDumpfile wave.fsdb\nfsdbDumpvars 0\nrun\nquit\n",
        )
        manifest.append(vcs_tcl_rel)

    entry_mk_rel = ".solouvm/Makefile"
    _write_text(root / entry_mk_rel, render_entry_makefile(version))
    manifest.append(entry_mk_rel)

    root_makefile = root / "Makefile"
    if not root_makefile.exists():
        _write_text(root_makefile, render_root_makefile(version))

    from solouvm.paths import build_path

    build_dirs = {
        mode: build_path(mode, plan.simulator or backend.name, key)
        for mode, key in sorted(keys.items())
    }
    manifest.extend(write_filelists(root, plan, files, build_dirs, config=config))
    if plan.lib_builds:
        assert isinstance(files, PkgFileList) and b_root is not None
        for rel_path, content in library_artifacts(
            config, plan, files, backend, b_root, render=True, uvm_keys=uvm_keys or {}
        ).items():
            path = root / rel_path
            if (
                plan.build_contents
                and rel_path.startswith(".solouvm/build/")
                and path.is_file()
                and path.read_bytes() == content.encode("utf-8")
            ):
                manifest.append(rel_path)
                continue
            _write_text(path, content, mode=0o755 if rel_path in {LIB_JOB, FAKE_LIB} else None)
            manifest.append(rel_path)
    elif plan.build_reuse:
        _write_text(root / LIB_JOB, LIB_JOB_SH, mode=0o755)
        manifest.append(LIB_JOB)

    run_mk_rel = f".solouvm/runs/{plan.run_id}/run.mk"
    run_mk_text = render_run_mk(
        plan=plan,
        config=config,
        files=files,
        build_keys=keys,
        backend=backend,
        version=version,
        provider_setup=provider_setup,
        b_root=b_root,
        unverified=unverified,
        rebuild=rebuild,
    )
    _write_text(root / run_mk_rel, run_mk_text)
    manifest.append(run_mk_rel)
    manifest.extend(package_sync_files(root, config))

    return sorted(set(manifest))
