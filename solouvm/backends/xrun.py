"""Built-in Cadence Xcelium (xrun) backend (S-02, S-10)."""

from __future__ import annotations

from solouvm.backends.base import Backend

# 不确定：各版本的确切选项需逐一核对（S-10）
XRUN = Backend(
    name="xrun",
    build="xrun -uvm -xmlibdirpath {build_dir} -f {filelist} -top {top} -elaborate",
    run="xrun -R -xmlibdirpath {build_dir}",
    simv="xrun.key",
    seed="-svseed {seed}",
    wave=(
        "-input '@database -open waves -into {job_dir}/waves.shm -default; "
        "probe -create -shm -all -depth all; run; exit'"
    ),
    cov_build="-coverage all",
    cov_run="-coverage all -covworkdir {job_dir}/cov_work",
    error_regex=(r"^xmsim: \*E,", r"^xmsim: \*F,", r"^ncsim: \*E,"),
    license_regex=("Failed to obtain license",),
    time_regex=r"Simulation complete via \$finish.* at time (\d+)",
    version="xrun -version",
    lib_build=(
        "xrun -64bit -sv -uvm -compile -xmlibdirpath ./xcelium.d"
        " -makelib ./compiled -f {filelist} -endlib {lib_refs}"
    ),
    lib_ref="-reflib {lib_dir}/.work/compiled",
    build_with_libs=(
        "xrun -uvm -xmlibdirpath {build_dir} -f {filelist} -top {top} -elaborate {lib_refs}"
    ),
    lib_outputs=(".work/compiled",),
    lib_unverified=True,
)
