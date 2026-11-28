# codex-dispatch

**Antigravity (Plan Mode / Verifier) + Codex CLI (Terminal Executor)**

让 **Antigravity（例如 Gemini 4 Neon）担任 Plan Mode（规划、拆解、审查、验收）**，把实际的代码修改、调试与测试执行交给终端里的 **Codex CLI**（`codex exec` / `codex exec resume`）完成，默认使用 **`xhigh`** 推理深度（`--effort xhigh`）。

---

## 一键安装 / One-Click Install

### 全局安装（推荐，所有 Antigravity 项目自动发现）

```bash
curl -fsSL https://raw.githubusercontent.com/sys111111/codex-dispatch/main/install.sh | bash
```

### 安装并配置 Codex CLI 默认模型为 `gpt-6.2-astra` + `xhigh`（自动备份原配置）

```bash
curl -fsSL https://raw.githubusercontent.com/sys111111/codex-dispatch/main/install.sh | bash -s -- --configure-codex
```

### 仅安装到当前项目工作区（`.agents/skills/codex-dispatch`）

```bash
curl -fsSL https://raw.githubusercontent.com/sys111111/codex-dispatch/main/install.sh | bash -s -- --workspace .
```

### 通过 `git clone` 安装（便于后续 `git pull` 更新）

```bash
git clone https://github.com/sys111111/codex-dispatch.git ~/.gemini/config/skills/codex-dispatch
```

### 卸载

```bash
curl -fsSL https://raw.githubusercontent.com/sys111111/codex-dispatch/main/install.sh | bash -s -- --uninstall
```

---

## 前置依赖

- **Antigravity**：支持 `~/.gemini/config/skills/` 全局技能发现与 `.agents/skills/` 项目级发现。
- **Python 3.9+**：运行 `scripts/cx.py`（纯标准库，零第三方 Python 依赖）。
- **Git**：用于仓库状态检查、diff 验收与 `--worktree` 隔离。
- **Codex CLI**：已安装 `codex` 并完成登录（`codex login`）。

---

## 架构与工作流（Plan → Execute → Verify）

| 阶段 | 负责方 | 职责与严格边界 |
|---|---|---|
| **1. Plan（规划与拆解）** | Antigravity / Neon | 只读调研代码库、确定技术方案、按互不重叠的文件归属拆分任务，编写自包含任务卡（`references/task-card.md`）。 |
| **2. Execute（沙箱执行）** | Codex CLI（`scripts/cx.py`） | 在 `workspace-write`（默认断网）沙箱内改代码、写测试并运行构建/测试循环；支持 `--worktree` 创建独立分支 `codex/<task>`，或 `resume` 在同线程继续修 Bug。 |
| **3. Verify（独立验收）** | Antigravity / Neon | 派发后 Leader 不直接改目标源码；完成后校验 `CX_RESULT` JSON、审查 `cx.py diff <task> --full` 并独立重跑验收命令。 |

- **核心脚本 `scripts/cx.py`**：封装 `codex exec` 与 `codex exec resume`，流式输出单行进度、输出结构化 `CX_RESULT {json}`，并在 `<repo>/.codex-dispatch/`（自动 gitignore）下记录每个 turn 的 prompt、事件流、日志、耗时与 token 统计。
- **默认推理强度**：`start` 与 `resume` 均默认 `--effort xhigh`（可通过 `--effort low|medium|high|xhigh|max|ultra` 按需覆盖）。

---

## 目录结构

```text
codex-dispatch/
├── SKILL.md                   # Antigravity 技能主指令（触发词、工作流与沙箱规范）
├── README.md                  # 项目说明与一键安装指南
├── install.sh                 # 一键安装 / 更新 / 卸载脚本
├── LICENSE                    # MIT License
├── references/
│   ├── task-card.md           # 自包含任务卡模板
│   └── result.schema.json     # Codex 结构化汇报 JSON Schema
└── scripts/
    ├── cx.py                  # Codex CLI 调度、台账与 worktree 管理脚本
    └── selftest.py            # 端到端自测套件（针对真实 Codex CLI）
```

---

## 用法示例

安装后，在 Antigravity 中（尤其使用 Gemini 4 Neon 时）直接对话即可触发：

- 「用 `codex-dispatch`，你先做 Plan 和文件调研，出好方案给我确认后，派 Codex CLI 在终端修改代码并跑测试。」
- 「用 Neon 当 Plan 模式，把 `src/auth` 重构和单测拆成两个并行 `--worktree` 任务交给 Codex 执行，完成后你来 diff 和复核。」
- 「看看 `cx.py status`，如果上次派给 Codex 的任务有阻塞，用 `resume` 把修复意见发回同一个 thread。」

---

## 环境自检与常用 `cx.py` 命令

```bash
CX=~/.gemini/config/skills/codex-dispatch/scripts/cx.py

# 检查 Python、Codex CLI、参数、登录态、Git、台账目录（加 --live 可做端到端微测试）
python3 "$CX" --root /tmp/cx-check doctor [--live]

# 端到端功能回归自测（会调用真实 Codex CLI）
python3 ~/.gemini/config/skills/codex-dispatch/scripts/selftest.py --only basic tail resume diff worktree
```

| 命令 | 作用 |
|---|---|
| `python3 "$CX" doctor [--live]` | 检查 Python、Codex CLI、参数、登录态、Git、ledger 可写性 |
| `python3 "$CX" start <task> --cwd <dir> --prompt-file <card.md> --effort xhigh [--worktree]` | 在独立 worktree（分支 `codex/<task>`）或指定目录派发任务（默认 `xhigh`） |
| `python3 "$CX" resume <task> --effort xhigh --prompt "..."` | 在同一 Codex thread 内追加指示或修复反馈（保留上下文，默认 `xhigh`） |
| `python3 "$CX" status [task] [--json]` | 查看所有任务状态、耗时、token 消耗与 thread ID |
| `python3 "$CX" tail <task> [-n 20]` | 查看任务最新进度日志 |
| `python3 "$CX" diff <task> [--full]` | 查看 Codex 的改动（git diff 或 mtime 文件变动） |
| `python3 "$CX" clean <task>` | 改动已提交后清理 worktree（保留 `codex/<task>` 分支） |
| `python3 "$CX" stop <task>` | 终止正在运行的任务及 Codex 拉起的所有子进程树 |
| `python3 "$CX" wait <task>` | 在会话重启或断连后重新挂接运行中的任务 |

---

## License

[MIT](./LICENSE)
