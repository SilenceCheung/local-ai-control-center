# Durable Task Supervisor

更新：2026-08-24

## 解决什么问题

模型协议只知道一次生成是否停止、需要工具或耗尽 token，不知道“项目任务是否完成”。
Task Supervisor 是 8080 上的可选任务控制面，把多轮 Agent 调用绑定到一个持久 task，
并把交付验收与模型的自然停笔分开。

没有 `X-LocalAI-Task-ID` 的请求保持完全兼容，仍享受上下文准入、协议真值、有界排队、
取消和 watchdog；但不会获得任务级 checkpoint / referee / completed 保证。

## 状态契约

| 事件 | task state | 含义 |
|---|---|---|
| 创建 / resume | `active` | 可以继续工作 |
| 请求占用 Runtime | `running` | 当前 turn 正在执行 |
| `tool_calls` | `waiting_tool` | 客户端必须执行工具并继续 |
| `length` | `waiting_continuation` | 输出未完成，必须续跑 |
| 取消 / 拒绝 / 错误 | `interrupted` | 从最近落盘 checkpoint 恢复 |
| 模型自然 `stop` | `verifying` | 只是候选完成，尚未验收 |
| 全部 criteria 通过 | `ready_to_complete` | referee 已通过 |
| 显式 complete | `completed` | 唯一正式完成态 |
| 显式 cancel | `cancelled` | 停止跟踪；在 TTL 内仍可 resume |

## 最小接入

先准备 manifest：

```json
{
  "task_id": "release_2026_08_24",
  "workspace_root": "/Users/you/AI/project",
  "acceptance_criteria": [
    {"id": "artifact", "kind": "file_min_bytes", "path": "dist/result.html", "min_bytes": 512},
    {"id": "tests", "kind": "external", "label": "project test suite"}
  ]
}
```

工作区必须位于项目根，或预先加入：

```yaml
agent_runtime:
  task_workspace_roots:
    - ~/AI/project
```

创建并检查：

```bash
local-ai task create task-manifest.json
local-ai task status release_2026_08_24
```

随后在同一任务的模型请求中增加：

```text
X-LocalAI-Task-ID: release_2026_08_24
```

Task ID 不是 OpenAI/Anthropic 标准字段。Agent wrapper、SDK 或支持自定义 header 的客户端
需要显式注入；不能假设所有第三方 CLI 会自动发送。

## Checkpoint 与恢复

checkpoint JSON 示例：

```json
{
  "kind": "test",
  "status": "passed",
  "artifact_paths": ["dist/result.html"],
  "evidence": {"command": "pytest", "passed": 157}
}
```

```bash
local-ai task checkpoint release_2026_08_24 checkpoint.json
local-ai task resume release_2026_08_24
```

ledger 只保留 `evidence_digest`，不会保存上述 evidence 正文、prompt 或工具输出。真正的日志
仍应保存在 CI、Agent 客户端或项目的审计文件中。

## 验收与完成

内置 referee 支持：

- `file_exists`
- `file_min_bytes`
- `sha256`（流式读取文件，不把大文件一次载入内存）
- `external`（由 CI / 独立 referee 报告）

external report 文件：

```json
{
  "reports": [
    {"criterion_id": "tests", "status": "passed", "evidence": "157 passed"}
  ]
}
```

```bash
local-ai task verify release_2026_08_24 reports.json
local-ai task complete release_2026_08_24 reports.json
```

只要一个 criterion 未通过，complete 返回 HTTP 409。网关不会通过 HTTP 执行任意 shell；
测试命令由 Agent/CI 执行，结果作为 external referee 提交。

## 幂等与重试

非流式请求可增加：

```text
X-LocalAI-Idempotency-Key: a-client-generated-unique-key
```

- 相同 key + 相同请求：30 分钟内重放内存响应，不再次运行模型。
- 相同 key + 不同请求：`idempotency_key_conflict`。
- 网关重启或响应正文淘汰：`idempotency_result_unavailable`，通过 task/checkpoint 恢复。
- 流式 SSE：不伪重放，返回 `idempotency_stream_not_supported`；使用 task checkpoint。

持久层只保存 key/request 的 hash、原 request ID、task ID 和过期时间，不保存 key 原文、
prompt 或 response body。默认最多保留 256 个幂等指纹、64 个内存响应。

## 容量与故障边界

- 每个 task 最多 64 个 checkpoints。
- 默认最多 512 个 tasks。
- active task 不按 TTL 淘汰；completed/cancelled 默认保留 30 天。
- 容量满时只清理最旧 terminal task；如果全部是 active，拒绝新建而不是丢任务。
- ledger 原子写入。现有 ledger 无法解析时拒绝覆盖并在 `/gateway/stats.task_supervisor`
  报错，不会静默重建空账本。

## HTTP API

| Method | Path |
|---|---|
| POST | `/gateway/tasks` |
| GET | `/gateway/tasks` |
| GET | `/gateway/tasks/{id}` |
| PUT | `/gateway/tasks/{id}/contract` |
| POST | `/gateway/tasks/{id}/checkpoints` |
| POST | `/gateway/tasks/{id}/resume` |
| POST | `/gateway/tasks/{id}/cancel` |
| POST | `/gateway/tasks/{id}/verify` |
| POST | `/gateway/tasks/{id}/complete` |
