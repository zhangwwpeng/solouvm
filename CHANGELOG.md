# 更新日志

## 1.0.0 — 2026-12-09

- 支持按包预编译和复用共享库。VCS 支持独立预编译内置 UVM、
  外部 UVM 库及 DPI 输入。Questa qrun 支持逐包库和私有仿真会话，
  主设计变更时可复用未变更的库。
- `builds.<模式>.reuse` 支持跨轮次复用构建。指纹不完整时输出原因，
  运行结果、报告与 gate 保留未核验标记。`--rebuild` 可刷新缓存。
- `builds.<模式>.incremental` 为 VCS、Questa qrun、xezim 和 Verilator
  提供各自的原生增量路径。复用和增量均需显式开启。
  xezim 合并并发发布的缓存条目并按时间裁剪。
  Verilator 强制重建时刷新 ccache，并保留两种形式的自定义 `--output-split` 参数。
- 构建和消费者使用会话锁保护共享输入与产物。本机锁按进程身份判断，
  跨主机锁和消费者记录在心跳超过 60 秒后可回收。
  `solouvm clean --locks` 使用同一规则。
- `solouvm init --template dvlib <项目名>`
  可生成基于 `dvlib_core` 的验证工程和 smoke 示例。
