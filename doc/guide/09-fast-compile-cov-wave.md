# 09 Fast Compile、覆盖率与波形查询

## 1. Slang 静态检查（`solouvm check`）

`solouvm check` 旨在几秒内暴露大多数语法、类型与端口连接错误，减少排队等待商业仿真器全编的耗时（[fast-compile.md](../fast-compile.md)）：

```bash
solouvm check                       # 执行 slang 静态检查
solouvm check --where local         # 在本机执行，远端使用 --where remote
solouvm check --format gcc          # 支持 text / gcc / json（GCC 诊断格式便于 IDE 跳转）
```

`check` 只运行 `slang`。默认 `check.where = "auto"`，优先使用本机的 `slang`，本机缺少时尝试远端。通过 `check.exclude` 排除不兼容的源文件。

## 2. 覆盖率合并与汇总（`cov`）

前提：在 `solouvm.conf.py` 对应 `build` 中开启 `"coverage": True`（由构建键与运行命令开启工具覆盖率插桩）。

```bash
solouvm cov merge [--run RUN_ID] [-o DIR]
solouvm cov report [--run RUN_ID] [--merged-dir DIR]
```

- **大库留在 B 侧**：覆盖率数据库永远留在执行机 B 的工作目录，只在 B 上执行工具合库与生成报告摘要，再由 A 读回文本与数值指标。
- 内置支持的合并/报告工具映射：
  - `vcs` -> `urg`
  - `xrun` -> `imc`
  - `questa` -> `vcover`
  - `verilator` -> `verilator_coverage`。可在对应仿真器条目的 `overrides` 配置 `cov_merge` 和 `cov_report` 命令。

> 注意：真实商业库上的 `urg` / `imc` / `vcover` 文本输出解析细节需按具体版本核对（`§26` 第 5 项）；覆盖率阈值门禁（`V-05`）属 **待定**。

## 3. 文本波形查询（`solouvm wave`）

`solouvm wave` 允许 AI 或用户在终端直接检索任意时间窗口内的信号跳变，而不把几百 MB 的波形库传回控制机：

```bash
solouvm wave smoke__1 --signals "tb_top.dut.aw*" --from 0ns --to 1000ns
solouvm wave smoke__1 --signals tb_top.aclk,tb_top.aresetn --all
```

- **VCD 原生流式解析**：对 `.vcd` 文件直接在 Python 中流式切片、匹配通配信号并按 `--changes`（默认仅输出变化时刻）或 `--all` 渲染 ASCII 表格。
- **专有格式（`.fsdb` / `.wlf` / `.shm`）**由所选仿真器条目的 `overrides.wave_export` 或内置探针在执行机上导出局部时间窗，再回传结果。具体厂商导出工具需按站点环境核验，见 `requirements.md §26` 第 13 项。
