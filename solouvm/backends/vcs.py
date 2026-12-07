"""Built-in Synopsys VCS backend (S-01, S-10)."""

from __future__ import annotations

from solouvm.backends.base import Backend


def _library_mappings(own: str | None, libraries: dict[str, str]) -> dict[str, str]:
    entries = [f"{name} : {directory}/.work/compiled" for name, directory in libraries.items()]
    if own is not None:
        entries.extend((f"WORK > {own}", f"{own} : ./compiled"))
    else:
        entries.extend(("WORK > DEFAULT", "DEFAULT : ./work"))
    return {"synopsys_sim.setup": "\n".join(entries) + "\n"}


# 不确定：各版本的确切选项需逐一核对（S-10）
VCS = Backend(
    name="vcs",
    build=(
        "vcs -full64 -sverilog {ntb_opts} -timescale=1ns/1ps"
        " -kdb -debug_access+all -f {filelist} -top {top} -o {simv}"
    ),
    run="{simv}",
    simv="simv",
    seed="+ntb_random_seed={seed}",
    wave="-ucli -do {root}/.solouvm/gen/bin/vcs_wave.tcl",
    cov_build="-cm line+cond+fsm+tgl+branch",
    cov_run="-cm line+cond+fsm+tgl+branch -cm_dir {job_dir}/cov.vdb",
    error_regex=(r"^Error-\[", r"^Fatal:", r"Offending '"),
    license_regex=("Failed to obtain license",),
    time_regex=r"\$finish.* at time (\d+)",
    version="vcs -full64 -ID",
    ntb_opts="-ntb_opts uvm-1.2",
    lib_build=(
        "bash {root}/.solouvm/gen/bin/vcs_lib.sh library"
        " -work {lib} -f {filelist} --ntb {ntb_opts} --"
    ),
    build_with_libs=(
        "bash {root}/.solouvm/gen/bin/vcs_lib.sh main"
        " -f {filelist} -top {top} -o {simv} --ntb {ntb_opts} --"
    ),
    lib_outputs=(".work/compiled",),
    lib_setup_files=_library_mappings,
    lib_unverified=False,
)
