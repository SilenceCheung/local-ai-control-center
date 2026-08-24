# 长周期 Agent 生产运行时

更新：2026-08-24

## 结论

本项目不能再被定义成“把本地模型包装成 OpenAI API”。它要承担的是一层
**长周期 Agent 运行时**：在单槽 Apple Silicon 推理、不断增长的项目上下文、
多种协议和客户端重试行为之间，保证状态真实、资源有界、失败可恢复。

线上模型能完成而本地接入逐步失稳，不等于模型一定不可用。当前实证中的主要
差异是：线上服务通常有成熟的上下文压缩、缓存、弹性并发、超时续跑与协议终态；
本地项目此前只在单个请求层面做转发和限流。

## 已确认的系统性失效链

1. 客户端认为模型有 128K/200K 日用上下文，网关此前把 131K 物理上限直接对外。
2. Claude/Codex/OpenCode 每轮重复携带系统提示、数十个工具 schema 和完整历史。
3. 前缀发生小变化或缓存被淘汰后，大请求重新冷 prefill；本机一次约 29K prompt
   已观察到 76.3 秒冷 prefill。
4. 网关把日常输出收敛到 4096，但 Responses 协议此前把 `finish_reason=length`
   翻译为 `status=completed`；Anthropic 也曾把它映射为 `end_turn`。
5. Agent 因而误以为本轮自然结束，任务尚未落盘却停止；或者客户端按 429/超时
   盲目重试，重复占用唯一 MLX 槽。
6. 原验收用 20 个短补全表示“long-run signed”，没有覆盖上下文增长、压缩、
   预算耗尽后的续跑、缓存淘汰或最终任务交付。

这是一条设计缺陷链，不是 Claude 个例。Chat Completions、Responses、Anthropic
Messages 以及任何基于它们的 Agent 都可能受到影响。

## 新的运行时契约

### 1. 上下文分层

| 层级 | 当前默认 | 含义 |
|---|---:|---|
| 物理硬上限 | 131072 | 引擎、模型和 tokenizer 共同证明的安全上限 |
| Agent 建议窗口 | 65536 | 日常生产容量；客户端应以此规划会话 |
| 自动压缩阈值 | 49152（75%） | 达到后客户端应压缩，而不是继续堆原始历史 |
| 警告 / 临界 | 70% / 90% | 可观测信号；不会静默裁剪历史 |
| 输出档位 | 4K / 8K / 16K | production / artifact / 显式 deep |

物理上限是安全边界，不是 SLO。网关仍允许超过 64K、但未超过 131K 的显式请求；
它会发出压力与压缩信号，不会擅自删除工具结果或总结项目历史。

### 2. 回合终态

| 引擎结果 | 网关回合状态 | 客户端动作 |
|---|---|---|
| `stop` | `final_candidate` | 可以进入任务验收，但不代表文件/测试一定完成 |
| `tool_calls` | `tool_required` | 执行工具并继续，不能算最终完成 |
| `length` | `incomplete` | 明确续跑；Responses 发 `response.incomplete`，Anthropic 发 `max_tokens` |
| 取消 / 超时 | `cancelled` | 保留已落盘进度，按请求 ID 恢复 |
| 排队拒绝 | `rejected` | 根据明确 reason 退避，不能当模型不存在 |

响应头提供 `X-LocalAI-Turn-Outcome`、`X-LocalAI-Continuation-Required`、
`X-LocalAI-Context-Pressure`、`X-LocalAI-Compaction-Recommended` 等诊断信号。

### 3. 隐私安全的会话观测

网关按 Agent、协议、模型和系统契约生成不可逆 hash，持久化最多 128 个、24 小时
的会话摘要。只保存 token 数、回合数、缓存状态、前缀变化、连续预算耗尽和推断到的
客户端压缩；不保存 prompt 或工具输出。

该状态用于诊断和安全升档，不用于伪造 Agent 的业务记忆。项目事实、决策和未完成
事项仍应由 Agent 自身的压缩机制及仓库内持久文档承载。

### 4. 持久任务控制面

协议终态只负责一个模型回合，不能证明工程任务完成。需要长任务保障的调用方显式携带
`X-LocalAI-Task-ID`；网关在 `data/task_ledger.json` 维护任务状态：

`active → running → waiting_tool / waiting_continuation / interrupted / verifying → ready_to_complete → completed`

- `final_candidate` 只进入 `verifying`，不会自动变成 `completed`。
- checkpoint 支持 progress、artifact、tool、test、git、compaction、handoff，最多保留 64 条。
- ledger 默认最多 512 个任务；active 任务绝不因 TTL 自动淘汰，已完成/取消任务保留 30 天，
  容量满时只先清理最旧 terminal task。
- checkpoint 只持久化 evidence digest，不保存 prompt、tool output 或测试日志。
- 内置 referee 只检查白名单 workspace 下的文件存在、最小尺寸与 SHA-256；测试结果由外部
  referee 显式报告，HTTP 控制面不执行任意命令。
- 自动从 header 采用的任务可以稍后通过 `PUT /gateway/tasks/{id}/contract` 添加验收条件。
- `complete` 必须重新核验全部 acceptance criteria，未通过返回 409。

这是可选契约。没有 task header 的现有 Claude/Codex/OpenCode/Grok 请求仍保持原行为；
网关不会猜测不同客户端的“任务边界”。

### 5. 幂等与安全恢复

非流式请求可显式携带 `X-LocalAI-Idempotency-Key`。相同 key + 相同请求在 30 分钟内
重放内存结果，不再次占用 MLX；相同 key + 不同请求返回 conflict。响应正文不落盘，
因此网关重启或 bounded cache 淘汰后返回 `idempotency_result_unavailable`，引导客户端
检查任务 ledger/checkpoint，而不是盲目重做可能已产生文件副作用的回合。

流式 SSE 不做伪重放；显式 idempotency key 会返回 400，流式恢复使用 task ID + checkpoint。

## 各 Agent 的接入策略

- Codex：使用 Responses，并在 profile 中显式设置 `model_context_window=65536`
  与 `model_auto_compact_token_limit=49152`。
- Claude Code / ccb：设置 64K 自动压缩窗口、75% 阈值和 8192 输出预算。部分官方或
  第三方版本仍可能在 UI 显示 200K；以实际环境变量和网关 headers 为准。
- OpenCode：自定义 provider 必须显式声明 `limit.context` 与 `limit.output`。
- Grok Build：显式声明 64K context、4K 常规输出；辅助流与主任务继续由单槽调度区分。
- Cursor/Cline/Roo：共用 Chat contract；若客户端不读取 `/v1/models` 的能力字段，
  必须在客户端 UI 手工填写建议窗口。

## 生产 SLO 与发布门槛

`HTTP 200` 只表示本轮被协议层正常处理。生产门槛至少包括：

- 协议真值：三种协议对 `stop/tool_calls/length` 的语义一致，禁止假完成。
- 工具闭环：read → edit/write → test → referee，最终产物真实落盘。
- 长上下文：上下文逐轮增长、达到阈值、客户端压缩后继续，不能丢失关键任务状态。
- 恢复：队列拒绝、取消、网关重启后可继续；Runtime 不因网关刷新而重载。
- 性能：分别记录 cold/warm prefill、TTFT、decode、cache hit/restore/eviction，不能只看 tok/s。
- 长测：2 小时与 8 小时 soak 由用户线下运行；没有同一 commit、模型和配方证据时，
  `long_run_signed` 必须为 false。

## P0–P2 实施路线

### P0：终止假完成与上下文错配（本轮已落地）

- Responses `length` → `incomplete/max_output_tokens`；stream → `response.incomplete`。
- Anthropic `length` → `max_tokens`；Chat 保留 `finish_reason=length`。
- 拆分硬上下文、建议上下文、压缩阈值，统一生成 Agent 配置。
- 会话级连续预算耗尽触发 4K → 8K 一次性升档，并保留 450 秒 deadline。

### P1：可观测和恢复（控制面已落地，后续 UI）

- 会话摘要、上下文压力、压缩推断、前缀变化、缓存命中/未命中 counters。
- `/metrics` 使用低基数指标；`/gateway/stats` 提供逐请求和会话诊断。
- 新增持久 task ledger、检查点、resume、验收门禁和非流式幂等结果重放。
- App 后续增加“会话健康”视图：增长速度、预计到达压缩阈值时间、冷/热前缀、
  连续 incomplete、最近恢复动作。

### P2：完成度与容量治理

- 把生产力矩阵的“短会话稳定”与“长期 soak”分开签字。
- 新增无需加载 27B 的增长上下文协议回归；真机矩阵再做工具闭环和任务 referee。
- 基于实机数据决定是否增加 L1 cache entries。不能为了命中率盲目加缓存，避免统一内存
  压力反过来拖垮 Target、Draft 和 KV cache。
- 多模型/多 Runtime 是后续容量扩展，不应在单 M5 Max 单槽稳定前提前复杂化。
- App 的“会话健康/任务健康”仍是后续展示层；当前任务控制面已可通过 `/gateway/tasks`
  与 `/gateway/stats.task_supervisor` 使用和审计。

## 明确不做

- 不在网关内静默删除或总结 Agent 的工具历史。
- 不伪造 OpenAI 原生 opaque compaction item。
- 不把 tool call、`HTTP 200` 或 20 次短补全写成任务完成或长期稳定。
- 不通过无限增大 timeout、queue 或 cache 掩盖资源与协议问题。
