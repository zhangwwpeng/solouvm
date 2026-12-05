"""Built-in Verilator backend (S-05, S-10)."""

from __future__ import annotations

from solouvm.backends.base import Backend

# 不确定：各版本的确切选项需逐一核对（S-10）
VERILATOR = Backend(
    name="verilator",
    build=(
        "verilator --binary --sv --trace -f {filelist}"
        " --top-module {top} --Mdir {build_dir} -o {simv}"
    ),
    run="{simv}",
    simv="Vsim",
    seed="+verilator+seed+{seed}",
    wave="+SOLOUVM_WAVE=1",
    cov_build="--coverage",
    cov_run="+verilator+coverage+file+{job_dir}/coverage.dat",
    error_regex=(r"^%Error", r"Assertion failed"),
    license_regex=(),
    time_regex=r"(?:-\$ .*:\$finish|- Verilator: \$finish) at (\d+\s*[a-zA-Z]*)",
    version="verilator --version",
)
