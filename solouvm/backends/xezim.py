"""Built-in Xezim open-source SystemVerilog/UVM simulator backend (S-04, S-10)."""

from __future__ import annotations

from solouvm.backends.base import Backend

# build/run/seed 已按 xezim 0.11.7 实测回填（S-10）；参见 https://github.com/aionhw/xezim
XEZIM = Backend(
    name="xezim",
    build="xezim --compile -uvm -s {top} -f {filelist}",
    run="cd {build_dir} && xezim -uvm -s {top} -f filelist.f",
    simv="xezim.cache",
    seed="",
    wave="--fst wave.fst",
    cov_build="--code-coverage",
    cov_run="--code-coverage",
    compile_only="xezim --compile -uvm -f {filelist_tb} {fake_top} -s solouvm_fake_top",
    error_regex=(r"(?i)^error:", r"(?i)^fatal:", r": error:", r"Assertion failed"),
    license_regex=(),
    time_regex=r"(?:Simulation finished|\$finish).* at (?:time )?(\d+(?:\.\d+)?\s*\w*)",
    version="xezim -V",
)
