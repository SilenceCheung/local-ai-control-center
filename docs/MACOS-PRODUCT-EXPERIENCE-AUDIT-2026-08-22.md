# Local AI macOS Product Experience Audit

日期：2026-08-22  
阶段：Phase 1 — 产品理解、体验审计与改造基线  
结论：本阶段仅审计和建立基线，没有修改业务逻辑、数据模型、API、用户流程或 Swift UI 实现。

## 1. 结论先行

Local AI 已经不是演示原型：它具备原生菜单栏入口、完整控制台、双模式 Runtime、模型库、DFlash 配方、OpenAI/Anthropic 兼容网关、Agent 配置、监控、日志和基准测试。当前最重要的问题不是“做得更像 Apple”，而是把已有能力重排成可信、可判断、可恢复的生产工具。

当前产品体验可进入系统优化，但还不能标记为 Production Ready 或 Mac App Store Ready：

- P0 体验真值问题：DFlash 页面首帧在异步数据未返回时，用 `heretic` 和 `off` 充当默认值，短暂展示错误配方；稳定加载后才恢复为“官方 DFlash 2”。
- P0 发行门禁问题：`dist/Local AI.app` 当前为 ad-hoc 签名，虽然启用了 Hardened Runtime，但不是 Developer ID 签名，也没有有效公证票据。
- P1 信息架构问题：Agent、日志、Runtime 事件和 API 指标都“有数据”，但缺少面向生产判断的摘要、严重度和下一步动作。
- P1 多语言问题：本地静态字符串中英文键完全一致，但 Agent 指引由后端返回英文，中文界面会出现大段英文内容。
- P1 可访问性与键盘门禁尚未完成：源码已有标签、Reduce Motion、Differentiate Without Color 等基础，但还需 Accessibility Inspector、VoiceOver、Full Keyboard Access 的真实验收。

## 2. Product Map

### 2.1 核心价值

在 Apple Silicon Mac 上，以可观测、可恢复、对 Agent 兼容的方式运行本地 Qwen3.8，并通过 DFlash2 投机解码提升生成速度，同时保留 Safe 模式作为稳定回退。

### 2.2 主要用户目标

1. 快速确认本地 Runtime 是否真的可用、运行的是哪个模型和配方。
2. 一键启动或停止，必要时在 Safe / Fast 之间切换。
3. 将同一网关稳定接入 Codex CLI、Claude Code、OpenCode、Cursor、Cline 等 Agent。
4. 在出现慢响应、429、模型缺失、配方未生效或缓存异常时，立即知道原因和恢复动作。
5. 管理模型、下载任务、日志、监控和基准数据，而不误删本地文件。

### 2.3 主要流程

```text
启动 App
  -> 菜单栏查看 Runtime 真值
  -> 启动 Runtime / 选择 Safe 或 Fast
  -> 确认 Target、Draft、量化、配方、缓存和端点
  -> 复制或测试 Agent 配置
  -> 日常编码生产
  -> 监控 TTFT、tok/s、接受率、队列、缓存和错误
  -> 出现问题时查看可操作诊断并恢复
```

### 2.4 信息架构

- 第一层：菜单栏状态入口与状态浮窗，用于快速判断和常用控制。
- 第二层：控制台主窗口。
  - 控制：总览、Runtime、模型
  - 解码：DFlash
  - 接入：API、Agent
  - 观测：监控、日志、基准
- 第三层：Settings 独立窗口。
  - 通用、Runtime、服务、高级
- 辅助层：Help、About、确认框、文件夹选择、右键菜单和系统菜单栏命令。

## 3. Screen Inventory

### 3.1 窗口与一级页面

| 层级 | 页面/窗口 | 核心任务 | 必须覆盖的状态 |
|---|---|---|---|
| 菜单栏 | 状态图标与 Popover | 快速判断、启动/停止、Safe/Fast、复制 API | idle、starting、running、warning、error、restart required |
| 控制台 | 总览 | 全局健康、模型、网关、Agent、当前动作 | stopped、running、partial failure、loading |
| 控制台 | Runtime | 模式切换、进程、事件 | starting、ready、unreachable、crashed、restarting |
| 控制台 | 模型 / 已安装 | 选择 Target/Draft、查看兼容性和占用 | empty、selected、active、missing、external change |
| 控制台 | 模型 / 发现 | 搜索 Hugging Face 并进入下载 | loading、results、empty、network error、detail |
| 控制台 | 模型 / 下载 | 暂停、继续、取消、清理任务记录 | empty、queued、downloading、paused、failed、completed |
| 控制台 | DFlash | 激活配方、核对 Target/Draft/量化/块和缓存 | loading、in sync、pending restart、missing model、running |
| 控制台 | API | 端点、别名、吞吐、队列、缓存、错误 | healthy、degraded、rate limited、cancelled |
| 控制台 | Agent | 接入指引、复制配置、连通测试 | unknown、connected、seen before、unsupported、test failed |
| 控制台 | 监控 | 内存、压力、CPU、TTFT、tok/s、接受率 | no runtime、active、warning、critical |
| 控制台 | 日志 | 分类、筛选、搜索、复制、诊断 | empty、important、errors only、high volume |
| 控制台 | 基准 | Safe/Fast A/B、历史结果 | empty、running、cancelled、completed、failed |
| Settings | 通用 | 语言、登录启动、项目与模型目录 | valid、missing path、permission denied |
| Settings | Runtime | Target、Draft、配方和端口 | saved、dirty、restart required、invalid |
| Settings | 服务 | 控制平面与网关生命周期 | installed、running、stopped、unavailable |
| Settings | 高级 | 数据目录、诊断和恢复 | normal、reset confirm、failure |

### 3.2 系统级界面

- About panel、Help window。
- App、File、Edit、View、Navigation、Runtime、Window、Help 菜单。
- 模型删除确认、退出确认、重启确认。
- 文件夹选择和模型目录授权。
- 表格右键菜单、代码块复制、日志复制。
- 窗口最小尺寸、全屏、非活动窗口、深色/浅色、Increase Contrast、Reduce Transparency。

## 4. Current-Run Visual Baseline

以下截图均来自本次审计运行。完整证据目录：

`/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22`

### Step 1 — 总览（深色）

![总览深色](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/01-overview-dark.png)

### Step 2 — Runtime

![Runtime](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/02-runtime-dark.png)

### Step 3 — 已安装模型

![已安装模型](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/03-models-installed-dark.png)

### Step 4 — 模型详情

![模型详情](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/04-models-detail-dark.png)

### Step 5 — 模型发现

![模型发现](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/05-models-discover-dark.png)

### Step 6 — 下载空状态

![下载空状态](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/06-models-downloads-empty-dark.png)

### Step 7 — DFlash 首帧错误状态

![DFlash 首帧](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/07-dflash-dark.png)

### Step 8 — API

![API](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/08-api-dark.png)

### Step 9 — Agent

![Agent](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/09-agents-dark.png)

### Step 10 — 监控

![监控](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/10-monitoring-dark.png)

### Step 11 — 日志

![日志](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/11-logs-dark.png)

### Step 12 — 基准

![基准](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/12-benchmark-dark.png)

### Step 13–16 — Settings 四个面板

![通用设置](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/13-settings-general-dark.png)

![Runtime 设置](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/14-settings-runtime-dark.png)

![服务设置](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/15-settings-services-dark.png)

![高级设置](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/16-settings-advanced-dark.png)

### Step 17–19 — 最小窗口与浅色模式

![最小窗口深色](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/17-overview-min-window-dark.png)

![最小窗口浅色](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/18-overview-min-window-light.png)

![模型最小窗口浅色](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/19-models-min-window-light.png)

### Step 20 — DFlash 稳定加载后的真实状态

![DFlash 稳定状态](/Users/silence/.codex/visualizations/2026/08/21/01a021e6-bcd5-7780-b8a8-c006ae10ed25/local-ai-product-audit-2026-08-22/20-dflash-loaded-dark.jpeg)

首帧与稳定状态的差异证明：后端和保存配置不是根因，视图的 nil fallback 才是根因。

## 5. Audit Findings

### P0 — 必须先修

#### P0-1 DFlash 首帧展示错误配方和错误开关

- 证据：Step 7 首帧显示 Heretic；Step 20 稳定后显示“官方 DFlash 2”，API 同时返回 `recipe_id=official_dflash2`、`in_sync=true`。
- 根因：`PagesDFlash.swift` 在数据为空时使用 `store.dflash?.recipeId ?? store.recipes?.active ?? "heretic"`，开关也通过 `store.dflash?.mode == .fast` 把 nil 解释成关闭。
- 风险：用户会以为配置没有生效，重复切换或重启；这直接破坏生产工具最重要的“真值可信度”。
- Phase 2 动作：引入明确的 `loading / loaded / failed` 展示状态；加载前显示占位并禁用写操作，禁止用业务值充当加载默认值；只有取得服务端快照后才呈现配方和开关。
- 验收：冷启动、切页、后端慢 3 秒、后端失败四种情况下，界面都不能显示错误业务值。

#### P0-2 当前包不可作为生产发行版

- 证据：`codesign --verify` 通过，Hardened Runtime 存在；`scripts/release_check.sh` 失败在 `bundle is not signed with Developer ID Application`。
- 风险：无法完成 Apple 公证与 Gatekeeper 生产验证。
- Phase 2/发行动作：Developer ID 签名、secure timestamp、notarytool、公证票据 staple、Gatekeeper 开启状态下 `spctl` 验证、干净 Mac 首次启动验证。
- 说明：Developer ID 主版本与 Mac App Store 支线继续保持双轨，不混用 entitlement 和运行架构。

### P1 — 生产体验主线

#### P1-1 Overview 缺少“现在能不能工作”的决策层

- 当前优势：状态、模型、API 和 Agent 都有数据。
- 问题：层级偏平，信息被分散在多组 Form 卡片中；启动按钮远离核心状态；错误和下一动作不够聚合。
- 动作：首屏固定三层：生产状态摘要、主动作、影响生产的阻塞项；技术指标下沉为详情。
- 验收：新用户 5 秒内回答“是否可用、是否 Fast、哪个模型、Agent 能否连接、下一步做什么”。

#### P1-2 Agent 页面从“配置文本列表”升级为“接入与验收中心”

- 问题：每个 Agent 重复 Base URL/API Key/Model，大段英文 instructions 混入中文 UI，页面过长。
- 动作：左侧 Agent 状态列表，右侧单 Agent 详情；统一配置作为共享区；每个 Agent 提供安装、配置、连通、工具调用、长请求五级验收；后端返回结构化 key 而不是最终英文文案。
- 验收：中文和英文界面完全一致；单个 Agent 的接入步骤、最近验证、错误和修复动作在一个视区内完成。

#### P1-3 “重要日志”筛选语义失真

- 证据：Step 11 中“重要优先”仍出现大量 `GET /v1/models`。
- 根因：后端 `_IMPORTANT_RE` 包含宽泛单词 `model`，健康探测路径因包含 `models` 被判为重要。
- 动作：按结构化事件、级别、来源和 request_id 分类；健康探测默认降噪；保留“全部 / 重要 / 错误”互斥层级，并显示命中数。
- 验收：默认重要视图不被健康探测淹没，错误可在两次交互内定位到相关请求。

#### P1-4 API 指标缺少生产语义

- 问题：错误数、队列、限流、缓存和 429 有数值，但缺少时间窗口、阈值、严重度和恢复动作。
- 动作：显示错误率而非只有累计数；区分客户端取消、网关保护、上游失败；展示当前并发、排队原因、Retry-After、缓存命中率和最近异常。
- 验收：429 出现时明确告诉用户是并发保护、排队超时、冷 prefill 还是 Runtime 不健康。

#### P1-5 Accessibility 与键盘生产门禁

- 当前基础：使用系统控件、若干 accessibility label、Reduce Motion、Differentiate Without Color、键盘快捷键。
- 缺口：尚未用 Accessibility Inspector、VoiceOver、Full Keyboard Access 完整走通；组合后的 AX 语义可能过长；图表和状态变化的朗读顺序未验收。
- 动作：建立页面级标题、分组、焦点顺序、状态公告、图表摘要；所有图标按钮提供动态 tooltip；验证 Tab、Shift-Tab、箭头、Escape、Return 和菜单命令。
- 验收：不使用鼠标可完成启动、停止、切换页面、复制配置、运行 Agent 测试和查看错误。

### P2 — 清晰度与效率

- 模型表格：支持列宽、排序、中心省略和更清晰的兼容性状态；默认空 Inspector 改成有任务价值的说明。
- 下载空状态：使用居中任务型 Empty State，主动作是发现模型；继续保持“从列表移除不删除本地模型文件”的安全语义。
- Runtime 事件：把 JSON 详情转成摘要、时间、结果、耗时、错误和可展开技术细节。
- 监控：加入时间范围、阈值、最后更新时间、无 Runtime 时的启动动作和历史最后值。
- 基准：新增 TTFT、prefill、decode、acceptance、cache mode、上下文长度和硬件/配方快照；避免旧结果脱离环境被误读。
- Settings：将项目路径和底层服务细节下沉；把 “Remove” 明确为“卸载后台服务”，区分停止、卸载和删除数据。
- Help：从静态说明升级为可搜索的故障诊断入口，错误卡直接跳转相关帮助。

### P3 — 视觉与动效精修

- 保留系统 SF Pro、SF Symbols、系统 accent 和语义色，不建立第二套设计语言。
- 扩展 tokens：除 4/8/12/16/24 间距与 6/8/12 圆角外，增加语义表面、文字、边框、状态、布局宽度和动画时长。
- 减少“所有内容都放 Card/Form Section”的容器堆叠；用标题层级、留白、表格和 inspector 建立节奏。
- 动效限定 150–250ms，用于状态替换、列表插入、展开和运行状态；Reduce Motion 下改为淡入淡出或无动画。
- 统一中文术语：Runtime、Agent、Safe、Fast、DFlash 等保留品牌/技术词，其余说明保持一种语言。

## 6. HIG 与 App Store Readiness

### 6.1 当前符合项

- 原生 SwiftUI/AppKit 窗口、Sidebar、Toolbar、Form、Table、Settings、Alert 和系统菜单。
- 使用 SF Symbols、系统颜色、深浅色、系统窗口控制和标准快捷键。
- 最小窗口未出现明显横向裁切；模型 Inspector 在窄窗口下自动折叠。
- 本地化资源随 App bundle 提供，中英文各 423 个键且一一对应。
- `PrivacyInfo.xcprivacy`、Info.plist、两套 strings 均通过 `plutil -lint`。

### 6.2 Developer ID 主版本

必须完成：

1. 所有可执行文件使用 Developer ID Application 签名。
2. Hardened Runtime、secure timestamp、最小必要 entitlement。
3. 使用 `notarytool` 提交公证并 staple ticket。
4. 在 Gatekeeper assessment 开启的干净 Mac 上验证首次下载、移动到 `/Applications`、启动、更新和卸载。
5. 构建号、营销版本、README/发行说明统一；当前文档为 v0.4.3-dev，而 App bundle 仍为 v0.4.1 (21)。

Apple 官方要求参考：[Notarizing macOS software before distribution](https://developer.apple.com/documentation/security/notarizing-macos-software-before-distribution)、[Preparing your app for distribution](https://developer.apple.com/documentation/xcode/preparing-your-app-for-distribution)。

### 6.3 Mac App Store 独立架构支线

当前 Developer ID 架构不能原样提交 Mac App Store。独立支线至少需要：

1. App Sandbox 与独立 bundle identifier、签名、entitlements。
2. Runtime/helper/模型和配置的自包含或明确审核允许的下载策略，不能从外部路径执行会改变功能的代码。
3. 用户选择目录通过 `NSOpenPanel` 获取权限，跨启动访问使用 security-scoped bookmark。
4. 后台进程、登录启动、退出后的进程存续必须符合用户同意和 App Review 规则。
5. App Store 更新完全走 App Store；所有语言资源包含在单一 App bundle。

Apple 官方要求参考：[App Review Guidelines 2.4.5 / 2.5.2](https://developer.apple.com/app-store/review/guidelines/)、[Accessing files from the macOS App Sandbox](https://developer.apple.com/documentation/security/accessing-files-from-the-macos-app-sandbox)。

### 6.4 Privacy 与多语言

- 隐私清单必须覆盖 App 和所有第三方 SDK 的真实数据收集及 required-reason API；当前清单声明 UserDefaults 与 FileTimestamp，正式提交前需用 Xcode privacy report 复核全 bundle。
- App Store Connect 还需要单独填写 App Privacy 与 macOS 隐私政策 URL；这不同于 bundle 内的 Privacy Manifest。
- 建议迁移到 String Catalog 以支持抽取、复数、设备变化和翻译状态；动态服务端文案改为结构化 message key + arguments。
- App Store 元数据、截图、说明、关键词、隐私政策需要按语言单独本地化。

Apple 官方参考：[Privacy manifest files](https://developer.apple.com/documentation/bundleresources/privacy-manifest-files)、[Manage app privacy](https://developer.apple.com/help/app-store-connect/manage-app-information/manage-app-privacy/)、[Localizing and varying text with a string catalog](https://developer.apple.com/documentation/xcode/localizing-and-varying-text-with-a-string-catalog)、[Localize app information](https://developer.apple.com/help/app-store-connect/manage-app-information/localize-app-information/)。

## 7. Verification Baseline

| 检查 | 结果 | 备注 |
|---|---|---|
| Swift build + tests | PASS | 4/4 测试通过；存在 LoginItem DEBUG 不可达代码与 CLT search path warnings |
| Info.plist | PASS | `plutil -lint` |
| PrivacyInfo.xcprivacy | PASS | `plutil -lint` |
| en / zh-Hans strings | PASS | 各 423 键，缺失差异为 0 |
| `git diff --check` | PASS | 无空白错误 |
| 当前 App bundle 结构与 codesign | PASS | bundle 可验证，Hardened Runtime 存在 |
| Developer ID release gate | FAIL（预期） | 当前为 ad-hoc，非 Developer ID |
| Notarization / staple / Gatekeeper | BLOCKED | 需 Developer ID 签名产物 |
| VoiceOver / Full Keyboard Access | PENDING | 需下一轮真实验收 |
| 菜单栏 Popover 当前运行截图 | BLOCKED | 审计末段 Mac 自动锁定；源码与历史行为已核对，但不计入 current-run visual evidence |
| Active Runtime / generation 状态 | PENDING | 本轮基线时 Runtime 停止，Phase 2 后做完整生产场景回归 |

## 8. Phase 2 实施顺序

1. P0 真值状态：DFlash loading/error/loaded 状态模型；同时检查所有页面的 nil fallback 是否伪造业务值。
2. P0 发行事实：版本统一、Developer ID/notarization 自动化门禁，不宣称 App Store Ready。
3. P1 生产首页：全局 readiness、阻塞项、主动作和恢复动作。
4. P1 Agent 接入与验收中心；结构化多语言文案。
5. P1 日志与 API 可观测性；429、队列、缓存、错误率与 request_id。
6. P1 Accessibility/keyboard/VoiceOver 全流程。
7. P2 模型、下载、Runtime、监控、基准、Settings、Help 重排。
8. P3 tokens、间距、视觉、动效和 App Icon/商店资产。

每个步骤独立提交，保留 before/after 截图、回归命令和回滚点；任何 UI 改造不得改变现有 API、数据模型和业务流程语义。
