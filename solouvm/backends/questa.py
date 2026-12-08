"""Built-in Siemens Questa / ModelSim backend (S-03, S-10)."""

from __future__ import annotations

from solouvm.backends.base import Backend

QUESTA_LIBRARY_INI = "solouvm-modelsim.ini"


def _library_mappings(name: str | None, visible: dict[str, str]) -> dict[str, str]:
    lines = ["[Library]", "others = $MODEL_TECH/../modelsim.ini"]
    lines.extend(f"{lib} = {directory}/.work/compiled" for lib, directory in visible.items())
    if name is not None:
        lines.append(f"{name} = ./compiled")
    return {QUESTA_LIBRARY_INI: "\n".join(lines) + "\n"}


# 不确定：各版本的确切选项需逐一核对（S-10）
QUESTA = Backend(
    name="questa",
    build=("qrun -64 -sv -optimize +acc -outdir qrun.out -f {filelist} -top {top} -o {simv_name}"),
    run=(
        "qrun -64 -c -simulate -outdir {build_dir}/qrun.out -o {simv_name} -do 'run -all; quit -f'"
    ),
    simv="solouvm_opt",
    seed="-sv_seed {seed}",
    wave="-wlf {job_dir}/wave.wlf -do 'log -r /*; run -all; quit -f'",
    cov_build="-coverage +cover=bcesft",
    cov_run="-coverage -do 'coverage save -onexit {job_dir}/cov.ucdb'",
    error_regex=(r"^(?:#\s*)?\*\* Error", r"^(?:#\s*)?\*\* Fatal"),
    license_regex=("Failed to obtain license", "Unable to checkout a license"),
    time_regex=r"(?:#\s*)?(?:\*\* Note: \$finish\s*:\s*.*)?Time:\s*(\d+(?:\.\d+)?\s*[a-zA-Z]+)",
    version="qrun -version",
    lib_build=(
        f"qrun -64 -sv -compile -outdir qrun.out -modelsimini ../{QUESTA_LIBRARY_INI}"
        " {lib_refs} -makelib ./compiled:{lib} -f {filelist} -endlib"
    ),
    lib_ref="-reflib {lib}",
    build_with_libs=(
        f"qrun -64 -sv -optimize +acc -outdir qrun.out -modelsimini {QUESTA_LIBRARY_INI}"
        " {lib_refs} -f {filelist} -top {top} -snapshot {simv_name}"
    ),
    lib_outputs=(".work/compiled/_info", ".work/qrun.out"),
    lib_setup_files=_library_mappings,
)
