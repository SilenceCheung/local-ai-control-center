# P0–P2 Production Readiness

更新：2026-08-24。已落地 production-runtime-hardening、长周期 Agent 运行时与持久任务控制面：上下文真值/精确准入、建议 64K 生产窗口、协议 incomplete 真值、会话摘要、task ledger/checkpoint/referee、非流式幂等重放、协作取消、drain restart、progress watchdog、Prometheus、客户端版本矩阵。完整设计见 `docs/LONG-HORIZON-AGENT-RUNTIME.md`。本轮没有执行 2h/8h soak，不能借短 smoke 或历史 L4 扩大长期签字。

## 1. 生产目标

网关服务 Grok Build、Claude Code/CodeG、Codex、OpenCode 等 Agent。完成标准不是聊天返回 200，而是：长上下文、工具循环、取消、重试、缓存、单槽调度和长时间运行都可解释、可恢复、可验收。

默认 `production` 配方：

- 单次输出最多 4096 tokens；请求更大时在网关收敛，并返回 `X-LocalAI-Max-Tokens`。**新建文件**类大产出（HTML/Python/markdown 都算同一类）可自动升到 `artifact`（8192 / 450s）。普通「修 foo.py」不升档。Settings「Agent 单轮输出预算」是推荐的 `CLAUDE_CODE_MAX_OUTPUT_TOKENS`（默认配置 4096 时仍推荐 **8192**），不要设 64000。Claude「超过 64000 输出 token」是客户端输出帽，不是 App 最大上下文。
- 工具任务关闭隐藏 thinking，优先快速产出工具调用。
- 裁预算时向 system 注入作业约束。`finish_reason=length` 记为 `budget_exhausted`：Anthropic 返回 `stop_reason=max_tokens`，Responses 返回 `status=incomplete` / `response.incomplete`，不会伪装成自然结束。同一会话工具回合 30 分钟内重试会从 4K 自动升到 8K artifact 档。空目录 glob nomatch 不是网关故障。
- 131K 是物理硬上限，不再作为日用目标直接提供给 Agent；默认建议 64K、49K 触发压缩，保留工具和输出余量。网关只发出压力信号，不静默裁剪工具历史。
- 单 MLX 槽、最多 2 个等待、等待默认 300 秒（与 production deadline 对齐，并可继承占槽剩余截止）；过载返回可区分的 `local_queue_full` / `local_queue_timeout`。
- 完全相同的活动请求返回 HTTP 409 `duplicate_inflight`，不会因客户端 retry 再排一份。
- 显式 task ID 把一个项目任务与单次模型 turn 分离；`stop` 仅进入 verifying，文件/外部 referee 全部通过后才能 completed。非流式幂等 key 可短期重放原结果，重启后拒绝盲目重复执行。
- 300 秒 deadline；活动请求可从 App 或 API 取消。

深度分析必须显式发送 `X-LocalAI-Profile: deep`，上限 16384、deadline 900 秒。它不是 Agent 日常默认值。

## 2. 根因对应

| 根因 | 动作 | 可观察证据 |
|---|---|---|
| 配方没有真正激活 | Runtime launch snapshot 与保存配置分离；DFlash 页显示已加载 Target/Draft/quant/cache 与待重启差异 | runtime state `launch_config`；DFlash 当前运行卡片 |
| 20K 冷 prefill | 不承诺首次前缀瞬时完成；默认生产预算和工具 thinking 策略减少无价值 decode；同前缀依赖 L1/L2 warm restore | `prefill_tokens_physical/restored`、`cache_status`、TTFT |
| 缓存与网关调度不可观测 | `/gateway/stats` 和 App 显示 queue、profile、effective budget、deadline、cache、实时请求与取消 | API 页“正在处理的请求”；请求响应头 |

## 3. P0–P2 状态

| 项 | 状态 | 说明 |
|---|---|---|
| 下载误删与状态误判止血 | 代码完成、实机通过 | 下载页无整目录删除；外部 `.part` 不再被认领；legacy 完成态自动对账；完整删除需 scope + 精确模型名 |
| 请求预算 / tool thinking | 代码完成、自动测试通过 | 32000 类请求在 production 实际为 4096；tool thinking=false |
| 去重 / 有界排队 | 代码完成、自动测试通过 | 两个相同并发仅一个进引擎；另一个 409；不同请求仍串行 |
| Claude reasoning / usage / stop reason | 代码完成、自动测试通过 | thinking block、非零输入估算、引擎输出 usage。所有 `length` → `max_tokens`；不会把截断内容伪装成 `end_turn`，同会话工具重试可自动升 8192/450s |
| App 活动请求观测与取消 | 代码完成、Swift build 通过 | 每 2 秒刷新；显示 Agent、输入、工具、预算、elapsed、cache |
| App 错误真相与恢复 | 代码完成、Swift 4/4 通过 | schema 错误显示 endpoint/字段且不冒充离线；健康轮询清旧错误；页面局部错误不污染 Runtime popover |
| 协作取消 | **代码完成、短真机通过** | 关闭 upstream + DFlash prefill boundary 检查。72K prompt 在 2048 prefill 取消：gateway 0.04s / engine 8.53s 清空。仍不宣称 Metal interrupt |
| 上下文精确准入 | **代码完成、真机通过** | tokenizer 262K、running engine hard limit 131K；对 Agent 发布 64K 建议窗口/49K 压缩阈值；exact chat template count；超硬限不占槽且不裁 tool history |
| 持久任务 / 验收 / 幂等 | **代码完成、自动测试通过** | task ledger、checkpoint/resume、final_candidate→verifying、file/external referee；非流式 replay/conflict/restart-safe failure；流式明确走 checkpoint |
| Drain / stall recovery | **代码完成、自动测试通过** | 有负载的 restart 等 idle；180s 无进展 × 3 才 Fast→Safe，避免误杀正常 prefill |
| Prometheus / 版本矩阵 | **代码完成、smoke 通过** | 8080 `/metrics`；四家 P0 本机版本无 drift |
| 27B Agent soak | 2026-08-23 真机 L0–L5 通过 | `scripts/productivity_matrix.py` → `signed_through=L5`。P0：Claude/`ccb`、Codex、Grok、OpenCode 各 yard 4/4。Codex 首轮因 `role: developer` 撞引擎 404，sanitize 映射后复测通过。硬 Metal 取消仍未宣称 |

### 当前恢复证据（2026-08-21，提交 `011cd8d`）

- Target：`lmstudio-community/Qwen3.8-27B-MLX-4bit`，3 个权重分片，共 `16,081,498,220` bytes，registry 为 `available / mlx / target`。
- Draft：`z-lab/Qwen3.8-27B-DFlash2`；`official_dflash2` 运行快照确认 `w4:gs64`，Target/Draft 均 loaded。
- 下载账本：`items=[]`，模型文件未被清理或移动。
- 门禁：非实时 Python 80 passed；前端 production build、原生 release build/codesign、GitHub CI 通过。
- 负面证据：本机完整 pytest 在 Runtime 在线时进入 live Agent 用例，3 个请求等待超过 60 秒后返回 429；测试中止后 scheduler 回到 `active=0 / waiting=0`。因此不能把“模型已恢复”写成“生产验收已通过”。

## 4. Target 恢复后的强制验收矩阵

| # | 项 | 2026-08-23 状态 | 证据 |
|---|---|---|---|
| 1 | 配方启动：Target、Draft、`w4:gs64`、`mode_used=dflash` | **已有**（官方 DFlash2 真机） | `AGENT-PRODUCTIVITY-EVIDENCE.md` L0；`/health` alias `Qwen3.8-27B-4bit` |
| 2 | 冷/热前缀可观测（physical/restored、cache_status） | **部分**：P0 真机请求带 COLD/WARM；固定 20K A/B 对照未单独成文 | gateway `recent_requests` |
| 3 | Claude/`ccb` 真实仓库 read→edit→test | **已有**（yard 4/4） | L3 `claude-code` |
| 4 | Grok 辅助+主任务 + yard | **已有**（yard 4/4） | L3 `grok` |
| 5 | OpenCode 与 Codex 同一 yard | **已有**（各 4/4；Codex 经 `developer`→`system`） | L3 `opencode` / `codex` |
| 6 | 取消：queued / prefill / decode 三阶段；10s 内槽空 | **新补丁短验收**：prefill 72K/processed 2048 时取消，gateway 0.04s、engine 8.53s 清空。历史完整 L5 仍保留；Metal interrupt 未宣称 | live probe + `AGENT-PRODUCTIVITY-EVIDENCE.md` |
| 7 | ≥2 小时 / 100 混合 soak | **未做** | — |
| 8 | L2 缓存压力与回收 | **未做** | — |
| 9 | 任务完成（一类）：空目录新建文件必须落盘 | **2026-08-23 晚真机 3/3**：`empty_write_py` / `empty_write_html` / `empty_glob_recover`。L3 yard 仍覆盖改已有仓库 | `AGENT-PRODUCTIVITY-EVIDENCE.md` L6 |

## 5. 发布判定

1–8 全部形成同一 build、同一 runtime commit、同一模型文件的证据，才标记「生产力级通过」。

**当前结论（2026-08-24）**

- 历史日用协议 + 四家 P0 yard 曾达到 `signed_through=L5`、`v051_eligible=true`；L4 仅是 20 次短补全，现统一命名为 session-stability gate，**不得再记为 `long_run_signed=true`**。
- 本轮长周期运行时自动回归通过后，只能恢复协议/短会话签字。`long_run_signed` 保持 false，直到用户在线下完成同一 commit、模型、配方的 2h/8h soak。
- Metal kernel interrupt、2 小时/8 小时 soak、L2 压测 **未宣称**。用户将在线下自行执行 `scripts/soak_production.py --hours 2|8`。
- 不得把 L5 软取消写成「10 秒硬停」；不得把 L4 写成长期 soak。
- L6 create-file 类晚间真机 3/3 已签。仍不得把 Metal 软取消或 2h soak 写成已过。
