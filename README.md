# Local AI Control Center — Qwen3.8 + DFlash2 Agent Gateway for macOS

[![CI](https://github.com/SilenceCheung/local-ai-control-center/actions/workflows/ci.yml/badge.svg)](https://github.com/SilenceCheung/local-ai-control-center/actions/workflows/ci.yml)
![macOS 15+](https://img.shields.io/badge/macOS-15%2B-111111?logo=apple)
![Apple Silicon](https://img.shields.io/badge/Apple%20Silicon-native-111111?logo=apple)
![Python 3.11–3.13](https://img.shields.io/badge/Python-3.11%E2%80%933.13-3776AB?logo=python&logoColor=white)
![Swift 6](https://img.shields.io/badge/Swift-6-F05138?logo=swift&logoColor=white)

**Run Qwen3.8 27B locally on Apple Silicon with MLX, DFlash2 speculative decoding, and one observable gateway for OpenAI- and Anthropic-compatible coding agents.**

在 Apple Silicon Mac 上，把 **Qwen3.8-27B + DFlash2** 变成可观测、可回退、可持续接入 Agent 的本地推理服务。原生菜单栏 App 负责模型、缓存、基准、日志和运行配方；Claude Code、Codex CLI、OpenCode、Grok Build、Cursor、Cline、Roo Code 等工具统一连接同一个本地地址。

[5 分钟启动](#5-分钟启动) · [接入 Agent](#接入-agent) · [实机性能](#实机性能不只看峰值) · [架构](#架构) · [生产边界](#当前生产边界) · [完整文档](#文档导航)

> 当前以源码安装为主，尚未提供签名后的 GitHub Release。模型权重不会打包进 App，也不会上传到项目服务器。

## 为什么做这个项目

在 Mac 上跑通一个 MLX 模型并不难。难的是让代码 Agent 在长上下文、多轮工具调用、取消、重试和并发请求下仍能稳定工作。

Local AI Control Center 补齐的是模型服务器与生产力工具之间的这一层：

- **一个稳定端点**：Chat Completions、Responses、Anthropic Messages / Tool Use 共用 `127.0.0.1:8080`。
- **Fast / Safe 双模式**：Fast 使用 Qwen3.8 Target + DFlash Draft；Draft 不可用时可回退 Target-only，Agent 无需改地址。
- **长任务保护**：真实 chat template 计数、有界队列、输出预算、上下文压缩信号、协作取消、stall 检测与持久任务检查点。
- **看得见的运行状态**：明确展示实际 Target、Draft、配方、接受率、TTFT、prefill、缓存命中、请求阶段和回退次数。
- **本地优先**：API、控制面和推理 Runtime 只监听 `127.0.0.1`；默认不保存 prompt，不发送遥测。

## 先选你的使用路径

| 你是谁 | 最短路径 | 建议先看 |
|---|---|---|
| 第一次部署本地模型 | 安装 → 打开 App → Rescan → Start | [5 分钟启动](#5-分钟启动) |
| 想给 Agent 换成本地模型 | 复制 Base URL、Key、Model | [接入 Agent](#接入-agent) |
| 调优 Qwen3.8 / DFlash2 | 确认运行配方 → DFlash A/B → Auto Tune | [Fast Mode](#dflash2-fast-mode) |
| 长期做大型工程 | 64K 日用窗口 → 49K 压缩 → 任务检查点 | [上下文与长任务](#上下文与长任务) |
| 维护或审计网关 | 协议契约 → 生产门禁 → soak | [文档导航](#文档导航) |

## 实机界面

![Local AI Control Center running Qwen3.8 27B with DFlash2 on an M5 Max](docs/images/m5-max-overview.png)

*M5 Max 128GB 实机：Runtime、投机解码、API 和 Agent 连接状态集中在一个原生 macOS 控制台。*

![DFlash2 recipe, acceptance rate and generation speed](docs/images/m5-max-dflash2.png)

*DFlash 页面显示正在运行的配方和真实 Draft checkpoint，避免“界面选中了、后端没有激活”的假快状态。*

## 5 分钟启动

### 需要什么

- Apple Silicon Mac，macOS 15 或更高版本
- Python 3.11–3.13；推荐 Homebrew Python 3.12
- Xcode Command Line Tools（构建原生 App）
- Node.js + pnpm 或 npm（构建 Web Dashboard；没有时安装器会保留 API-only 模式）
- 一个兼容 MLX 的 Target 模型；Fast 模式还需要匹配的 DFlash Draft

### 1. 安装

```bash
git clone https://github.com/SilenceCheung/local-ai-control-center.git ~/AI/local-ai-control-center
cd ~/AI/local-ai-control-center
bash scripts/install.sh
```

项目建议放在 `~/AI/` 或其他非 TCC 保护目录。放在 `~/Desktop`、`~/Documents` 下时，macOS 可能阻止 launchd 读取项目文件并产生 `exit 78`。

安装器会：

- 创建 `.venv` 并安装固定版本的 `dflash-mlx`、`mlx-lm` 和网关依赖；
- 构建 Web Dashboard；
- 安装 `local-ai` CLI；
- 从 `config/config.example.yaml` 创建仅供本机使用的 `config/config.yaml`；
- 询问是否安装 launchd 服务。

它不会修改 LM Studio、Ollama、系统 Python、Agent 配置或已有模型文件。

### 2. 构建并打开原生 App

```bash
cd ~/AI/local-ai-control-center
bash scripts/build_app.sh
open "dist/Local AI.app"
```

开发构建为 ad-hoc 签名，首次打开可能需要右键选择“打开”。Developer ID、公证和发布门禁见 [`docs/DISTRIBUTION-STRATEGY.md`](docs/DISTRIBUTION-STRATEGY.md)。

### 3. 选择模型并启动

1. 在 **Models** 里选择模型目录并点击 **Rescan**；默认扫描 `~/.lmstudio/models` 和 Hugging Face cache。
2. 把已安装的 MLX 模型设为 **Target**；需要投机解码时再选择匹配的 **Draft**。
3. 在 **Runtime** 选择 Safe 或 Fast，点击 **Start**。
4. 等到 Overview 同时显示 Runtime、HTTP 和模型身份正常，再接入 Agent。

Web 控制台：<http://127.0.0.1:8787>

## 接入 Agent

所有 OpenAI-compatible 工具先使用这三项：

```text
Base URL : http://127.0.0.1:8080/v1
API Key  : local
Model    : Qwen3.8-27B-4bit
```

`Model` 是公开 alias，不是固定写死的模型名。切换 Target 后，默认会自动变成对应 alias（例如 `Qwen3.8-27B-8bit`）；以 App 的 **Overview / API** 页面显示为准。

### 兼容性矩阵

| Agent / 客户端 | 协议 | 配置入口 | 验证口径 |
|---|---|---|---|
| Claude Code / CodeG | Anthropic Messages + Tool Use | Base URL 不带 `/v1` | P0 真实仓库任务门禁 |
| Codex CLI | OpenAI Responses | `wire_api = "responses"` | P0 真实仓库任务门禁 |
| OpenCode | OpenAI Chat Completions | `@ai-sdk/openai-compatible` | P0 流式工具调用门禁 |
| Grok Build | Chat Completions / Responses | 自定义本地模型 | P0 主请求 + 辅助流调度门禁 |
| Cursor / Cline / Roo Code | OpenAI Chat Completions | OpenAI Compatible | P1，共用 OpenCode 协议契约 |

最新一次记录的 P0 生产力矩阵包含 Claude Code、Codex CLI、OpenCode 和 Grok Build 的“读文件 → 修改 → 测试 → referee 验收”，不是只发一个 `hi`。结果和限制见 [`docs/AGENT-PRODUCTIVITY-EVIDENCE.md`](docs/AGENT-PRODUCTIVITY-EVIDENCE.md)。客户端升级后应重新运行协议门禁，不把旧版本结果当永久兼容承诺。

### Claude Code / Claude CLI

```bash
export ANTHROPIC_BASE_URL=http://127.0.0.1:8080
export ANTHROPIC_API_KEY=local
export ANTHROPIC_MODEL=Qwen3.8-27B-4bit
export CLAUDE_CODE_AUTO_COMPACT_WINDOW=65536
export CLAUDE_AUTOCOMPACT_PCT_OVERRIDE=75
export CLAUDE_CODE_MAX_OUTPUT_TOKENS=8192
```

不要在 `ANTHROPIC_BASE_URL` 后加 `/v1` 或结尾 `/`。`CLAUDE_CODE_MAX_OUTPUT_TOKENS` 是单轮输出帽，不是模型上下文；本项目建议日用上下文为 65,536 tokens，物理上限由当前 Runtime、模型和 tokenizer 共同决定。

### Codex CLI

```toml
[model_providers.local]
name = "Local AI"
base_url = "http://127.0.0.1:8080/v1"
env_key = "LOCAL_AI_KEY"
wire_api = "responses"

[profiles.local]
model_provider = "local"
model = "Qwen3.8-27B-4bit"
model_context_window = 65536
model_auto_compact_token_limit = 49152
```

```bash
export LOCAL_AI_KEY=local
codex --profile local
```

### OpenCode、Grok Build、Cursor、Cline 和 Roo Code

App 的 **Agent** 页面会按当前 alias、上下文和输出预算生成可复制配置，并提供真实连接测试。不要从 README 复制过期的模型名；切换 4-bit / 8-bit Target 后重新复制一次即可。

## 实机性能：不只看峰值

DFlash2 不会替换 Target，也不会改变最终由 Target 验证输出的事实。Draft 一次提出一块候选 token；接受率足够高时，一个 Target 周期可以确认多个 token，从而提高解码吞吐。

在 **M5 Max 128GB**、官方 Qwen3.8-27B MLX 4-bit + `z-lab/Qwen3.8-27B-DFlash2` 配方上，2026-08-21 记录到：

| 场景 | 实测 | 应该如何理解 |
|---|---:|---|
| DFlash UI 快照 | 87.2 tok/s · 78.1% 接受率 · 0.40s TTFT | 高接受率、热状态下可接近 100 tok/s，但不是保底速度 |
| Grok Build 代码任务 | 52.9–66.5 tok/s · 约 69–80% 接受率 | 多轮工具调用通常低于短提示峰值 |
| 18,053-token 冷前缀 | 32.36s prefill | DFlash 加速 decode，不会消除第一次长前缀 prefill |
| 相同前缀热请求 | 0.198–0.205s prefill | 稳定 system prompt 和 tool schema 能显著受益于前缀缓存 |

这些是单机能力快照，**不是发布 SLO，也不是对所有 prompt 的“100 tok/s”承诺**。性能取决于量化、上下文、Draft 接受率、温度、内存压力和缓存冷热。切换 8-bit Target 后应重新做 Safe / Fast A/B，不能沿用 4-bit 的速度结论。

## DFlash2 Fast Mode

默认公开配方：

| 角色 | 模型 | 说明 |
|---|---|---|
| Target | `lmstudio-community/Qwen3.8-27B-MLX-4bit` | 默认 4-bit Target；可在 Models 页换成其他兼容 MLX Target |
| Draft | `z-lab/Qwen3.8-27B-DFlash2` | DFlash2 Draft，`w4:gs64`，checkpoint block size 8 |
| Safe fallback | 当前 Target | 不加载 Draft，Agent 地址和 alias 不变 |

项目也保留 Heretic 8-bit + DFlash 1 配方用于独立 A/B。8-bit Target 需要更多统一内存，且不应直接套用 4-bit 的吞吐、缓存和内存结论。

确认“真的启用了加速”时，同时检查：

- `mode_used=dflash`；
- 正确的 Target、Draft 与 `draft_quant`；
- 接受率、每周期 token、TTFT、physical/restored prefill；
- fallback、stall 和内存压力。

Benchmark 提供 **Quick**、**DFlash A/B**、**Auto Tune** 和 **Tool Calling Probe**。A/B 会用同一 prompt 比较 Safe 与 Fast，避免拿不同上下文和不同缓存状态硬拼加速比。

## 上下文与长任务

当前 Qwen3.8 配方的上下文不是一个单独数字：

| 层级 | 当前默认 | 用途 |
|---|---:|---|
| Agent 日用建议窗口 | 65,536 | 对客户端公开，让日常工具循环留出余量 |
| 建议压缩点 | 49,152 | 触发 compaction 信号，避免每轮都变成超长冷 prefill |
| Engine 物理上限 | 131,072 | 由运行引擎、Target 和 tokenizer 最小值决定 |
| 默认单轮输出 | 4,096 | 普通生产回合 |
| 文件生成预算 | 8,192 | 工具型 artifact 回合；一次可升级到 16,384 deep profile |

网关按渲染后的 chat template 计数；超过物理上限的请求在占用 Metal 槽位前被拒绝，不会静默删除工具历史。

大型工程可选用 `X-LocalAI-Task-ID`：任务检查点把模型自然停笔、预算耗尽、取消和真正完成分开记录；只有显式验收条件通过后才进入 `completed`。非流式重试还可使用 `X-LocalAI-Idempotency-Key`，避免不确定的副作用回合被悄悄重复执行。完整契约见 [`docs/TASK-SUPERVISOR.md`](docs/TASK-SUPERVISOR.md)。

## 架构

```text
Local AI.app ─┐
Browser ──────┼──► Control Backend · FastAPI · 127.0.0.1:8787
              │         │ Runtime / Models / Benchmark / Monitoring
              │         ▼
Agents ───────┴──► Inference Gateway · 127.0.0.1:8080/v1
                        │ Protocol translation / Queue / Context / Tasks
                        ▼
                 Inference Runtime · 127.0.0.1:18080
                 FAST = dflash serve · Target + Draft
                 SAFE = mlx_lm server · Target only
```

控制面、网关和 Runtime 三个进程隔离：控制面异常不直接终止正在运行的模型 API；Runtime 重载不改变 Agent 的公共端口；Safe / Fast 切换不要求每个 Agent 重新配置地址。

## 日常操作

| 操作 | App / Web | CLI |
|---|---|---|
| 启动 | Popover / Overview → Start | `local-ai start` |
| 停止模型 | Popover / Overview → Stop | `local-ai stop` |
| 只重启网关 | — | `local-ai restart-gateway` |
| 状态 | Overview | `local-ai status` |
| 基准 | Benchmark | `local-ai benchmark` |
| 日志 | Logs | `local-ai logs` |
| 打开控制台 | Popover → Console | `local-ai open` |
| 打开 App | — | `local-ai app` |

App 生命周期默认行为：打开 App 会拉起控制面和网关，但不会自动加载 27B；Stop 只卸载模型；关闭 Console 不退出菜单栏 App；默认 Quit 会停止控制面、网关和 Runtime。需要 Agent 在退出菜单栏后继续工作时，可在 Settings 打开“退出后保持 API”。

## 模型与下载安全

- 默认从 `~/.lmstudio/models/{org}/{name}` 原地引用模型，不移动、不改名。
- 额外扫描 Hugging Face cache，但新下载默认写入所选模型库。
- **Downloads** 只管理本 App 发起的任务；外部软件下载完成后使用 Rescan 识别。
- “从列表移除”只清理任务记录；“清理残片”只删除 `.part`；删除整个模型目录只能在 Installed 页面二次确认。
- Runtime 正在使用的 Target 或 Draft 不允许直接删除。

## 可观测性与故障处理

- 请求状态：queued、prefill、decode、streaming、cancelled、completed；支持按 request ID 取消。
- 调度状态：单 MLX 槽位、有界队列、429 原因、`Retry-After`、重复请求去重。
- 性能状态：TTFT、prefill、decode tok/s、DFlash 接受率、cache WARM/COLD、fallback。
- 系统状态：统一内存、RSS、Swap、内存压力、CPU；macOS 没有可靠公开 GPU 利用率接口，因此不伪造 GPU 百分比。
- 日志默认不记录 prompt 正文；可按 Runtime / API / Backend / Benchmark 搜索和过滤。

## 当前生产边界

这是面向单机开发者的本地 Agent Runtime，不是多租户推理集群。当前边界必须明确：

- 只有一个 MLX 推理槽位；并发通过有界排队和快速 429 保护，不靠无限堆请求。
- 取消是 cooperative cancel。排队请求可立即释放；长 prefill / Metal kernel 不是可硬中断的远程云 GPU 作业。
- P0 客户端的真实仓库任务门禁已记录；客户端升级后仍需重新验证协议。
- 当前 build 尚未签署完整 2 小时 / 8 小时生产 soak，README 不宣称长时间稳定性已经通过。
- Developer ID、公证和 staple 是发布包门禁；普通 `build_app.sh` 产物不能当正式发行包。

## 验证与测试

```bash
# Python 网关与控制面
.venv/bin/python -m pytest -q backend/tests

# Agent 协议漂移
.venv/bin/python scripts/check_agent_contracts.py

# 前端
cd frontend && pnpm exec vitest run

# 原生 App
bash scripts/test_swift.sh

# 用户自行执行的长时间 soak
.venv/bin/python scripts/soak_production.py --hours 2
.venv/bin/python scripts/soak_production.py --hours 8
```

Soak 只有在相同 commit、alias、模型、上下文和 Runtime 身份下持续达到目标时长并通过三协议轮次、语义、健康、队列收敛检查，才构成长时间运行证据。

## 常见问题

<details>
<summary><strong>它是 LM Studio 或 Ollama 的替代品吗？</strong></summary>

不是。项目可以直接扫描 LM Studio 模型目录，但自己的职责是 macOS 控制面、DFlash / MLX Runtime 和 Agent 协议网关。它不会修改 LM Studio 或 Ollama。
</details>

<details>
<summary><strong>为什么长上下文第一次响应仍然慢？</strong></summary>

DFlash2 主要加速 decode。第一次出现的 20K、50K 甚至更长前缀仍要 prefill；稳定的 system prompt 和 tool schema 在热缓存后才会明显变快。长期任务应在建议阈值压缩，而不是一直把完整历史原样带入。
</details>

<details>
<summary><strong>为什么会看到 429 Rate limit？</strong></summary>

本地只有一个 Metal 推理槽位。429 通常表示已有请求占用槽位且等待队列已满或超时，是防止 Agent 重试风暴和内存失控的保护，不是外部云额度。先看 API 页面里的活动请求、队列和 `Retry-After`。
</details>

<details>
<summary><strong>8-bit Qwen3.8 可以直接切换吗？</strong></summary>

可以把兼容 MLX 的 8-bit 模型设为 Target；公开 alias 会随 Target 更新。但内存、prefill、吞吐与 Draft 接受率都要重新基准。不要把 4-bit 的 87.2 tok/s 快照当成 8-bit 的结果。
</details>

<details>
<summary><strong>DFlash2 能保证 100 tok/s 吗？</strong></summary>

不能。接近 100 tok/s 是特定 M5 Max、4-bit 配方、高接受率和热状态下观察到的上沿。真实 Agent 回合还受冷 prefill、上下文、工具 schema、内存压力和采样参数影响。
</details>

## 排错速查

| 症状 | 优先处理 |
|---|---|
| API 503 | Runtime 未运行或正在重载；先看响应里的 `how_to_fix`，再 Start |
| launchd `exit 78` | 把项目移出 Desktop / Documents，重新安装服务 |
| Fast 反复回退 | 检查 Target / Draft / quant 身份，运行 DFlash A/B |
| 429 重试 | 检查活动请求与队列；不要盲目调大 `MAX_QUEUE` |
| Agent 长时间无输出 | 区分 queued、prefill、decode；冷长前缀不是 decode 卡死 |
| 设置未生效 | 查看 `Restart required`，在空闲后重载 Runtime |
| 菜单栏没有图标 | 用 `bash scripts/build_app.sh` 后运行 `local-ai app` |

## 文档导航

| 文档 | 适合解决什么问题 |
|---|---|
| [`docs/AGENT-COMPATIBILITY.md`](docs/AGENT-COMPATIBILITY.md) | 三种协议、上下文、预算和客户端兼容口径 |
| [`docs/AGENT-CONTRACTS.md`](docs/AGENT-CONTRACTS.md) | Claude / Codex / Grok / OpenCode 的具体 wire contract |
| [`docs/AGENT-PRODUCTIVITY-EVIDENCE.md`](docs/AGENT-PRODUCTIVITY-EVIDENCE.md) | 真实仓库任务门禁与当前证据 |
| [`docs/TASK-SUPERVISOR.md`](docs/TASK-SUPERVISOR.md) | 长任务、检查点、恢复、幂等与验收 |
| [`docs/LONG-HORIZON-AGENT-RUNTIME.md`](docs/LONG-HORIZON-AGENT-RUNTIME.md) | 大型工程持续运行设计 |
| [`docs/P0-P2-PRODUCTION-READINESS.md`](docs/P0-P2-PRODUCTION-READINESS.md) | 生产准备度、已完成项和未完成边界 |
| [`docs/DISTRIBUTION-STRATEGY.md`](docs/DISTRIBUTION-STRATEGY.md) | Developer ID 主线与 App Store 架构支线 |
| [`docs/HANDOVER-CODEX.md`](docs/HANDOVER-CODEX.md) | 最新交接、运行状态与后续开发入口 |

## 更新与卸载

```bash
# 更新
cd ~/AI/local-ai-control-center
git pull
bash scripts/install.sh
bash scripts/build_app.sh   # 需要新版原生 App 时执行

# 卸载服务；不会删除 LM Studio / Ollama / 模型文件
launchctl bootout gui/$(id -u)/com.localai.controlcenter.backend
launchctl bootout gui/$(id -u)/com.localai.controlcenter.gateway
rm -f ~/Library/LaunchAgents/com.localai.controlcenter.{backend,gateway}.plist
rm -f ~/.local/bin/local-ai
```

删除仓库目录前，先确认没有未提交的本地配置或测试证据。模型目录不在仓库内，不随项目卸载。

---

Local AI Control Center is an independent community project. Product and model names belong to their respective owners.
