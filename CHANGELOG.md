# 更新日志

## 1.0.0 — 2026-12-09

`1.0.0` 为首个正式发布版本，确立已文档化 CLI 参数、退出码（`0`/`1`/`2`/`130`）、Python 配置模型与机器可读输出的兼容性基线：`job.facts`、`results.json` 与 `--json` 信封为 `schema=1`；`plan.json` 新写入 `schema=2`，`schema=1` 仅作为旧格式读取。

### 1.0 能力基线

- **A/B 分离回归核心**：控制机（A）负责收集、生成、判定、分诊与报告，执行机（B）仅依赖 `bash`、`make` 与 POSIX 工具运行仿真并输出事实文件；提供 48 个子命令、UVM 脚手架与风格检查、记录写回、AI 分诊及覆盖率/文本波形查询。
- **按包预编译与共享库复用（F-09）**：支持通过 `pkgs` / `use` 将自包含包编译为独立库（支持自定义库别名、`PUBLIC_DEFINES` 与可见性依赖）。VCS 支持独立预编译内置 UVM、外部 UVM 库及 DPI 链接分离；Questa `qrun` 支持逐包 `-makelib` 与私有仿真会话，主构建变更时可复用未变更的库。
- **构建复用与未核验警告**：`builds.<模式>.reuse` 支持跨轮次复用构建产物。指纹不完整时输出具体原因，并在 `results.json`、报告与 gate 中保留 `build_reused_unverified` 标记；`--rebuild` 可刷新缓存。
- **四后端原生增量编译**：`builds.<模式>.incremental` 为 VCS、Questa `qrun`、xezim 和 Verilator 提供各自的原生增量路径（按 SHA-256 与水位校验输入变更，异常或源文件清单变化时自动回退冷编）。xezim 合并并发发布的缓存条目并按更新时间保留最近 32 个顶层条目；Verilator 启用 `--output-split`（`--output-split=N` 会在调用工具前规范化为 `--output-split N`）与 `--skip-identical`，并在使用可写 `ccache` 时于 `--rebuild` 导出 `CCACHE_RECACHE=1` 刷新缓存。
- **构建锁、会话锁与消费者租约**：共享构建输入与产物使用 `mkdir` 锁与 `.users` 租约保护，并持续刷新 5 秒心跳。本机残留锁与租约按启动标识（boot）、PID 与进程启动时间自动回收；跨主机锁默认不做自动接管，跨主机心跳超过 60 秒未刷新的残留需通过显式 `solouvm clean --locks` 清理。
- **项目初始化模板与既有工程接入**：新增 `solouvm init --template dvlib <项目名>`（生成基于 `dvlib_core` 的验证工程和 smoke 示例）与 `solouvm init --from-existing`（接入已有 `.f` / RTL / UVM 工程）。
- **测试计划映射与 CI 门禁**：新增 `testplan.py` 与 `Case.features` 需求/特性覆盖映射（K-10），接入 `plan`、`report` 与门禁输出；新增 `CFG["gates"]` CI 门禁配置与固定基线轮次比对（`report --gate` / `--baseline`）。
- **诊断、报告与体验增强**：`solouvm doctor` 支持 `control_host` / `exec_host` / `queue` / `compile_probe` 分层诊断并流式输出；离线 HTML 报告支持按失败签名分组与过滤；`solouvm check` 收敛为纯 `slang` 静态检查；新增 `solouvm.local.<user>.py` 团队分层覆盖、`{abs:NAME}` 与 `{pkg_root}` 占位符、`solouvm config --placeholders`、`files` 按包汇总、`list` case 目录及 `-i`/`-s` 短选项。

### 已知限制与验证边界

- **复用与增量默认关闭**：`builds.<模式>.reuse` 与 `builds.<模式>.incremental` 默认均为 `False`，需在项目配置中显式开启。
- **跨主机锁与多主机 NFS**：默认不做跨主机自动接管，远端节点宕机后须在确认旧进程已结束后显式执行 `solouvm clean --locks`。多主机 NFS 共享文件系统场景尚未实测，且 `clean --locks` 对跨主机超时的判断依赖共享文件系统及时呈现 mtime 与各主机时钟同步。
- **pre-build hook 与增量冷编**：存在未声明输出文件的 `pre_hook_build.py` 时，完整 demo 场景下的增量构建会保守回退为冷编。
- **实机验证范围**：内置 `fake` 后端已完成全链路闭环与自动化测试；VCS 已完成主构建与库编译实机验证；Questa 完整 demo 仅在隔离副本完成复验（远端主环境复验曾受 SSH 中断）；xezim 与 Verilator 实机验证目前仅覆盖 UVM smoke；Xcelium、LSF 集群、`slang` `check` 与厂商波形导出工具尚未在真实环境实测。
- **`dvlib` 模板前提**：`solouvm init --template dvlib` 生成的工程需要运行环境能访问项目声明的 `dvlib_core`。

### 升级与安装说明

- **运行环境**：控制机（A）需 Python >= 3.10，零外部运行时依赖（`rich` 已内置于 `solouvm/_vendor/`）；执行机（B）仅需 `bash`、`make` 与常用 POSIX 工具。
- **安装与升级**：离线环境直接获取新版目录并执行 `./install.sh`（默认 `--user`，系统级 `--system`）；联网环境可执行 `solouvm update`。
- **升级后缓存重建预期**：内部缓存格式与生成的执行脚本（`run_job.sh`、`lib_job.sh`、`run.mk` 等）随版本重新生成，升级到 `1.0.0` 后首次运行预期触发一次冷编。
