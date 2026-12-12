# solouvm 中文使用手册

`solouvm` 是面向 SystemVerilog / UVM 仿真回归的 Python Runner 与脚手架工具：在控制机（A）用 Python 编写配置、文件清单与 case，生成仅依赖 `make` 与 `bash` 的构建/运行脚本推送到执行机（B）执行，再回收事实文件（`job.facts`）与日志在 A 上完成确定性判定、分诊与报告。

> **版本与验证边界（1.0.0）**：核心架构、48 个子命令与 `schema=1` 契约已就绪，内置 `fake` 后端已通过全套单元与端到端测试；以下两类边界需特别留意：
> - [需求与里程碑](../requirements.md#25-里程碑归属)列出已实现与待定项。`W-01` 至 `W-03` 对应已实现的 A 侧 hooks，包括 `--no-hooks`。
> - **实机验证边界与已知限制**（见 [CHANGELOG.md](../../CHANGELOG.md) 与 [requirements.md §26](../requirements.md#26-不确定事项)）：VCS、Questa（隔离副本）与 xezim/Verilator（UVM smoke）已完成阶段性实机验证；Xcelium、LSF、`slang`、Verdi、多主机 NFS 锁与部分覆盖率/波形导出工具尚待在目标站点实测。

## 核心架构（A / B 分离）

| 侧 | 职责 | 环境要求 |
|----|------|----------|
| A（控制机） | 配置加载、`gen` 生成、`push`、流式读取日志、`judge` 判定、报告、`triage` 分诊 | Python >= 3.10 + `solouvm`（无第三方运行时依赖） |
| B（执行机） | `make build` 编译、`run_job.sh` / `launch.sh` 执行仿真、生成 `job.facts` | `make`、`bash`、POSIX 工具、仿真器（不装 Python） |

## 章节导航

1. [01 安装与环境准备](01-install.md)
2. [02 五分钟快速上手](02-quickstart.md)
   - [02b 接入已有 RTL/UVM 工程](02b-existing-project.md)
3. [03 配置与文件清单](03-configuration.md)
4. [04 编写 Case、Expect 与 Waiver](04-writing-cases.md)
5. [05 执行、重跑与远端调度](05-running-and-remote.md)
6. [06 判定规则、Interpret 与报告](06-verdict-and-reports.md)
7. [07 记录系统（Notes）与 AI 分诊](07-records-and-triage.md)
8. [08 UVM 脚手架与风格规范](08-uvm-scaffolding.md)
9. [09 Fast Compile、覆盖率与波形查询](09-fast-compile-cov-wave.md)
10. [10 命令行参考](10-cli-reference.md)
11. [11 常见问题与排错](11-troubleshooting.md)

## 相关设计文档与 Agent 技能

- 设计定稿：[docs/cli.md](../cli.md)、[docs/config.md](../config.md)、[docs/verdict.md](../verdict.md)、[docs/formats.md](../formats.md)、[docs/ai-workflow.md](../ai-workflow.md)、[docs/uvm-style.md](../uvm-style.md)
- AI Agent 技能包：[skills/solouvm/SKILL.md](../../skills/solouvm/SKILL.md)
