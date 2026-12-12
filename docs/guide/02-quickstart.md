# 02 五分钟快速上手

下面使用内置 `fake` 仿真器，在空目录完成从建工程到查看分诊任务的完整闭环（以下命令均经实际执行验证）。

已有 RTL/UVM 工程可直接使用 [02b 现有工程接入指南](02b-existing-project.md)。

## 1. 初始化项目

```bash
mkdir demo_uvm && cd demo_uvm
solouvm init
```

实测输出：

```text
[info]  initialized fake project (42 files)
[info]  next: solouvm validate
[info]  next: solouvm regress
```

`init` 会创建：
- `solouvm.conf.py`、`filelist.py`、`case.py`、`tbspec.py`、`Makefile`、`.gitignore`
- `rtl/axi_slv_dummy.sv`、`verif/...` 下整套 Style 1 AXI UVM 示例环境与 `docs/verif/system.md`

> 提示：若只想生成最小配置文件而不带示例 RTL/UVM，可加 `--bare`。默认 `--simulator fake`；实际工程可改为 `--simulator vcs` / `xrun` / `questa` 等。

## 2. 校验与预览执行计划

```bash
solouvm validate
solouvm list
solouvm plan --seed 1
```

实测输出：

```text
[info]  0 errors, 0 warnings
CASE   ALIAS  GROUP  FILE       STAGE  TAGS  OWNER  BUGS
smoke  -      -      case.py:4  wip    -     -         0
[info]  1 cases
JOB       CASE   ALIAS  SEED  BUILD    TAGS  STAGE
smoke__1  smoke  -         1  default  -     wip
[info]  1 jobs from 1 cases
```

## 3. 运行回归

```bash
solouvm regress --seed 1
```

实测输出节选：

```text
[info]  Simulate  smoke__1 try1 finished (rc=0)         0.01s
[info]  Simulate  finished 1 job (j=4)                  0.16s
[info]  Judge     evaluating 1 job
[info]  Judge     1/1 passed                            0.01s
Run: 20261203-204742-0ac5  (judged 2026-12-03T20:47:43+08:00)
Simulator: fake
Summary: 1/1 passed (100.0%)  duration=0.012s
Status: pass=1
Categories: -

Slowest jobs (top 1):
JOB       DURATION  STATUS
smoke__1    0.012s  pass
```

产物全部落在 `.solouvm/`（默认已加入 `.gitignore`）：
- `.solouvm/runs/<run_id>/`：`plan.json`、`env.json`、`run.mk`、`results.json`、`results.txt`、`junit.xml`
- `.solouvm/runs/latest`：指向最近一轮的符号链接
- `.solouvm/runs/<run_id>/<job_id>/try1/`：`sim.log`、`job.facts`

## 4. 失败排查与 AI/人工分诊

```bash
solouvm explain smoke__1
solouvm triage plan
solouvm triage status
solouvm progress
```

`explain` 一次性输出 8 节排错上下文（状态、首错日志、源码片段、Expect 检查、失败签名历史、关联 Bug、上次通过至今 Git 提交、复现命令）；`triage plan` 因示例 `smoke` 处于 `stage="wip"`，会自动生成一个 pass 检查任务供确认是否真实通过；`progress` 给出各阶段 case 数与最近一轮通过率。

## 5. 机器可读模式（`--json`）

任意命令加上 `--json` 即输出固定 6 键外壳（`schema`, `command`, `ok`, `data`, `truncated`, `next`）；`regress --json` 等长耗时命令会先逐行输出 `{"schema":1,"event":"progress"|"job_done",...}` 事件，最后输出完整 JSON 结果外壳：

```json
{
  "schema": 1,
  "command": "version",
  "ok": true,
  "data": { "version": "1.0.0" },
  "truncated": null,
  "next": []
}
```
