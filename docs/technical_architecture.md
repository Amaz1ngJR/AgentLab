# AgentLab 技术架构

> 基线：[v0.6.3](../app/version.py) 工作区实现。本文描述代码如何运行，不把产品设想、设计参考或目录占位当成已交付功能。图使用 Mermaid，实线表示主要调用或数据流，虚线表示可选路径、反馈或关联。状态图中的中文是概念状态，不是数据库枚举。

| 想了解的问题 | 从这里开始 |
|---|---|
| 程序在哪里运行，谁创建对象？ | [总体架构](#3-总体架构) · [部署边界](#4-部署边界) · [启动装配](#5-启动装配) |
| 一条消息如何变成工具调用？ | [模型层](#6-模型层) · [运行时](#7-运行时) · [工具与审批](#12-工具与审批) |
| 如何扩展能力？ | [Skill](#8-skill) · [MCP](#9-mcp) · [交互与协议](#11-交互与协议) |
| 如何追踪历史、诊断失败？ | [配置与数据](#10-配置与数据) · [观测与验证](#13-观测与验证) |

## 1. 系统边界

AgentLab 是本地 Python 应用。用户通过终端提交目标，**模型提出动作，运行时决定能否执行，工具和验证器提供结果证据**。即使选用云端模型，会话、任务、审批与工作区操作仍由本机管理；这不意味着发送给模型的上下文留在本机。

- 产品入口是 `agentlab` 或 `python -m app`，支持交互式 REPL 和 `-p` 单次请求。`auth` 子命令走独立的认证入口。
- `RuntimeService` 是进程内服务边界。Protocol v1 提供协商、序列化、事件和 JSONL 传输代码；正常 CLI 不需要先启动 HTTP 服务、浏览器前端或独立调度中心。
- `codex` 是模型配置入口，不是负责调度工具的外部 CLI。Claude、OpenAI、ChatGPT OAuth 和兼容网关共用本地运行时，端点能力并不相同。

## 2. 领域对象与生命周期

| 对象 | 所有者与有效期 | 不应混淆的概念 |
|---|---|---|
| 模型 profile | `load_config` 解析，`ModelRouter` 使用 | 选择协议、模型与端点，不赋予文件权限 |
| Agent profile | `profiles.py` 加载，会话工厂消费 | 决定角色、工具范围、Skill 和记忆策略，不是模型账号 |
| Session / Thread | `SessionRouter` 管理的会话及其协议视图 | 打开历史不等于重新执行历史命令 |
| Turn | 一次用户提交及其后续模型、工具和交互 | 一个 Turn 可含多次模型请求，不能按请求数统计用户轮次 |
| Run / Task | 执行过程与 `TaskStore` 中的工作项 | Task 是调度和清单单位，不必对应一个子 Agent |
| Child run | 父运行管理的委派单元 | 子执行成功与父级验收是两个状态 |
| Goal / Loop / Iteration | 验收目标、一次闭环运行、一次尝试 | 一次迭代可包含多个 Task；最终结论由验证证据决定 |

## 3. 总体架构

```mermaid
flowchart TB
    U[终端用户] --> CLI[app.cli]
    CLI --> S[RuntimeService]
    S --> R[SessionRouter]
    R --> A[AgentSession]
    S -. 显式目标命令 .-> L[LoopCommandHandler / LoopRunner]
    A --> D[Direct 工具循环]
    A --> O[Orchestrator]
    L --> O
    L --> V[Verifier]
    D --> M[ModelRouter]
    O --> M
    D --> T[ToolRegistry]
    O --> T
    C[ContextManager] --> M
    A --> C
    K[SkillCatalog / MemoryPolicy] --> A
    T --> P[审批与执行策略]
    P --> B[内置工具 / 进程 / MCP]
    T -. 委派工具 .-> G[AgentManager]
    M --> E[本地或远端模型端点]
    S --> DB[(SQLite)]
    A -. 会话与检查点 .-> DB
    T -. 审计 .-> DB
    L -. 迭代与证据 .-> DB
    S -. 事件 .-> CLI
```

图中省略了工厂注入的回调和适配器。读图时区分三条路径：

1. **控制路径**：服务选择会话，运行时分派执行策略；取消、追加输入、审批和预算能改变执行结果。
2. **模型数据路径**：历史、图片、记忆和可见工具构成请求。模型返回文本或结构化调用，不直接访问本地对象。
3. **证据路径**：工具执行记录、文件版本、命令退出码、验证报告和子任务收据用于判定完成。CLI 展示的最后一段文本不是事实来源。

## 4. 部署边界

```mermaid
flowchart LR
    subgraph Host[用户主机]
        subgraph Py[AgentLab Python 进程]
            Main[交互与运行时]
            Worker[子任务工作线程]
            Async[MCP 异步桥]
            Main --> Worker
            Main --> Async
        end
        Disk[(SQLite / 附件 / 配置)]
        FS[当前工作区或 Git worktree]
        Proc[Shell / PTY 子进程]
        MCP[MCP Server 子进程]
        Local[本地兼容模型服务]
        Main --> Disk
        Main --> FS
        Main --> Proc
        Proc --> FS
        Async -->|stdio| MCP
        Main --> Local
    end
    Main -->|模型请求| Cloud[外部模型网关]
    Main -->|搜索与抓取| Web[外部网站]
    MCP -. 依服务配置 .-> Browser[浏览器或其他系统]
```

工作区根目录、程序项目根目录和数据目录是三个概念。`-w` 改变本轮应用操作的工作区，不把配置、数据库或认证材料搬到目标仓库。Git worktree 隔离的是文件改动，不是网络、凭据或系统权限。进程沙箱只对经相应包装器启动的命令生效，见 §12。

## 5. 启动装配

入口：[pyproject.toml](../pyproject.toml) → [app/cli.py](../app/cli.py) 的 `main`、`_build_session`。模块启动时 [app/__main__.py](../app/__main__.py) 也调用同一个 `main`。

```mermaid
sequenceDiagram
    participant U as 用户
    participant C as CLI
    participant F as _build_session
    participant R as SessionRouter
    participant A as 会话工厂
    participant S as RuntimeService
    U->>C: profile / workspace / session / prompt
    C->>F: 解析参数并设置工作区
    F->>F: 加载配置、创建模型路由、发现工具与 Skill
    F->>F: 初始化 Storage、ApprovalBroker 和 Agent 配置
    F->>R: 提供会话工厂和存储
    R->>A: 创建或恢复指定会话
    A->>A: 建立 TaskStore、ToolRegistry、PTY、记忆与上下文策略
    A-->>R: AgentSession
    F->>S: 包装路由器并连接审批入口
    F-->>C: 返回服务
    alt 单次请求
        C->>S: 提交文本和可选图片
    else 交互模式
        C->>C: 进入 REPL，解析命令或提交消息
    end
```

**共享与隔离**：工厂复用存储、已发现的 MCP 服务、Skill 目录等资源；会话注册表则绑定本会话的 `todo_write`、请求统计、图片、提问和进程会话。复制一套全局工具表会丢掉这些绑定。模型配置及实际模型应按当前会话和请求读取，不能只看启动参数。

| 源码目录 | 主要职责 |
|---|---|
| [app/agent](../app/agent/) | 会话、执行模式、上下文、委派、验收、取消和恢复 |
| [app/models](../app/models/) · [app/auth](../app/auth/) | 模型协议、能力、传输、请求审计与 OAuth |
| [app/tools](../app/tools/) · [app/workspace](../app/workspace/) | 工具描述、执行、输出控制、文件隔离 |
| [app/skills](../app/skills/) · [app/mcp](../app/mcp/) | 提供工作方法与外部工具接入 |
| [app/config](../app/config/) · [app/memory](../app/memory/) · [app/storage](../app/storage/) | 配置解析、长期记忆策略、持久化 |
| [app/protocol](../app/protocol/) · [app/util](../app/util/) | 前端协议、输入协调、进程和展示辅助 |

## 6. 模型层

### 6.1 路由与协议适配

[router.py](../app/models/router.py) 的 `build_model_router` 先检查模型数据外发配置，再将 provider 映射为规范类型并创建适配器。未知 provider 报错，不默默切换到另一家云服务。

```mermaid
flowchart TB
    P[配置 profile] --> E[check_model_egress]
    E --> R[ModelRouter]
    R -->|openai| O[OpenAIAdapter]
    R -->|openai_chatgpt| C[ChatGPTAdapter]
    R -->|anthropic| A[AnthropicAdapter]
    R -->|兼容提供方| K[OpenAICompatibleAdapter]
    O --> OR[OpenAI Responses]
    C --> CR[ChatGPT OAuth Responses]
    A --> AM[Anthropic Messages]
    K --> CC[Chat Completions 兼容端点]
    OR --> N[统一响应与流式回调]
    CR --> N
    AM --> N
    CC --> N
    N --> RT[运行时]
```

| 路径 | 实现与差异 |
|---|---|
| OpenAI API | [openai_adapter.py](../app/models/openai_adapter.py) 负责 Responses 请求和输出项转换，不使用 ChatGPT 登录态 |
| ChatGPT OAuth | [chatgpt_adapter.py](../app/models/chatgpt_adapter.py) 与 [auth/chatgpt.py](../app/auth/chatgpt.py) 管理请求和认证；有专用压缩与连接续接逻辑 |
| Anthropic | [anthropic_adapter.py](../app/models/anthropic_adapter.py) 转换消息内容块、工具调用与结果，按供应商口径处理用量 |
| 兼容接口 | [compatible_adapter.py](../app/models/compatible_adapter.py) 面向 Ollama、LM Studio、vLLM 等兼容服务；协议可用不表示每个模型都支持工具或图片 |

### 6.2 能力判断、重试和统计

- [capabilities.py](../app/models/capabilities.py) 和 `ModelRouter.capability(name)` 暴露 `tools`、`parallel_tools`、`native_compaction`、`input_tokens`、`context_window` 等信息。读 `supported` 时区分 `True`、`False`、`None`，结合 `source` 和 `expires_at` 判断依据和时效。未知不是已支持，也不是永久禁用。
- 工具明确不可用而本轮要求变更或测试证据时，`AgentSession` 会阻塞。并行能力不足时可以串行，不能据此放宽工具权限。端点观测不应跨网关、账号或模型复用。
- [provider_retry.py](../app/models/provider_retry.py) 处理请求级重试；[errors.py](../app/protocol/errors.py) 提供结构化失败。网络重试、任务重规划和用户重新提交是三件事。策略拒绝不作为一般网络故障无限重试。
- [request_audit.py](../app/models/request_audit.py) 记录请求观测；[cache_usage.py](../app/models/cache_usage.py) 处理缓存用量。**未返回缓存字段不等于命中 0**。连接增量发送的 item 数也不等于缓存 token 数。

### 6.3 OAuth 连接续接

```mermaid
flowchart LR
    Q[准备下一次 OAuth 请求] --> W{有可复用连接且设置一致?}
    W -->|否| F[发送完整当前窗口]
    W -->|是| H{历史严格追加且允许增量?}
    H -->|是| I[发送新增项]
    H -->|否| F
    I --> R[接收响应并更新续接状态]
    F --> R
    R -. 后续请求 .-> Q
```

[responses_websocket.py](../app/models/responses_websocket.py)、[append_prefix.py](../app/models/append_prefix.py) 和 [codex_turn.py](../app/models/codex_turn.py) 分别涉及连接、前缀及轮次状态。压缩和历史改写会影响续接。登录、超时及网关诊断见 [ChatGPT OAuth 接入指南](chatgpt_oauth.md#chatgpt-oauth-接入指南)。

## 7. 运行时

### 7.1 一轮请求如何分流

[service.py](../app/agent/service.py) 管理活动运行、订阅和取消；[session_router.py](../app/agent/session_router.py) 选择会话；[runtime.py](../app/agent/runtime.py) 的 `AgentSession.chat` 准备本轮状态。`mode_router.py` 用本地输入、附件和会话状态选择模式，不为路由单独请求模型。恢复、跟进和当前进程状态还会影响最终分派。

```mermaid
flowchart TD
    I[输入] --> Cmd{显式目标或循环命令?}
    Cmd -->|是| H[LoopCommandHandler]
    H -->|启动或恢复循环| L[LoopRunner]
    Cmd -->|普通消息| A[AgentSession.chat]
    A --> S[判断上下文范围、执行模式与验收要求]
    S --> X{所需工具明确不可用?}
    X -->|是| B[blocked]
    X -->|否| D{最终模式为 Direct?}
    D -->|是| F[_chat_legacy]
    D -->|否| T[_chat_orchestrated]
    T --> O[Orchestrator.run]
    L -->|每次迭代| O
    O -->|普通请求| G[核对清单与子交付]
    F --> G
    O -->|迭代结果| V[Loop 验证路径]
    G --> R[答复、状态与检查点]
```

**关键区别**：`ExecutionMode` 的标签与实际执行器不是一一对应的。普通 `chat` 的代码分支是 Direct 与非 Direct；显式 `/goal`、`/loop` 通过命令处理器管理可持久化的目标和循环，不能仅凭模式提示推断已经启动 `LoopRunner`。

[models/protocol.py](../app/models/protocol.py) 是模型侧内部数据协议，含 `ToolCall`、`ToolResult` 和增量回调；[app/protocol](../app/protocol/) 是面向客户端的协议。Planner、Executor、Replanner 处理的是本地任务，不直接解析各家网关的原始事件。

### 7.2 Direct 与工具循环

```mermaid
sequenceDiagram
    participant A as AgentSession
    participant C as ContextManager
    participant M as ModelRouter
    participant T as ToolRegistry
    participant P as 审批与执行器
    participant E as TerminalExecution / Acceptance
    loop 直至答复、取消、阻塞或达到限制
        A->>C: 检查系统提示、工具与历史预算
        C-->>A: 可发送窗口或明确失败
        A->>M: 发送本轮输入
        M-->>A: 文本增量、工具调用和用量
        alt 需要工具
            A->>T: 按调用 ID 分派
            T->>P: 校验参数、权限和审批
            P-->>T: 结果、拒绝或错误
            T-->>E: 记录实际操作与命令状态
            T-->>A: 关联结果并回填历史
        else 返回候选答复
            A->>E: 核对本轮要求
            E-->>A: 可以结束、补证或阻塞
        end
    end
```

Direct 省略显式规划，不省略权限、预算和验收。`_chat_legacy` 是当前实现的方法名，不代表这条路径已经弃用。图片由 [attachments.py](../app/attachments.py) 管理；命令行图片输入和模型调用 `view_image` 是不同入口，最终受模型视觉能力限制。

### 7.3 上下文架构

#### 7.3.1 输入来源

```mermaid
flowchart LR
    A[角色与系统指令] --> R[组装请求]
    B[Skill 目录与已加载内容] --> R
    D[相关记忆] --> R
    E[当前历史、用户输入与附件] --> R
    F[当前可用工具 Schema] --> R
    R --> C[ContextManager]
    C --> M[ModelRouter]
    C -. 摘要与来源记录 .-> DB[(Storage)]
```

上下文管理针对**本次实际输入窗口**，不等于清空数据库，也不等于检索长期记忆。`task_snapshot.py` 保存继续任务所需的结构化信息；`models/history.py` 处理模型历史表示。不同来源要保留信任边界，检索内容与工具输出不能升级为用户授权。

#### 7.3.2 预算

[context_budget.py](../app/agent/context_budget.py) 与 [context.py](../app/agent/context.py) 协同检查窗口。历史之外还需计入固定系统输入和工具声明，并为输出保留空间。`compact_before_model_call` 是发送前检查点；`ensure_fits` 处理最终能否发送的问题。单看可见聊天文字长度无法解释预算。

#### 7.3.3 压缩策略

```mermaid
flowchart TD
    A[估算完整请求] --> B{需要压缩?}
    B -->|否| Z[最终容量检查]
    B -->|是| C{OAuth 原生能力可尝试?}
    C -->|否| G[通用 ContextCompressor]
    C -->|是| D[优先专用压缩端点]
    D -->|专用接口不支持| E[尝试原生流式路径]
    D -->|得到候选| H[核算候选完整输入]
    E -->|得到候选| H
    E -->|原生能力明确不可用| G
    G --> H
    H --> I{候选有效且有收益?}
    I -->|是| J[替换活动历史并记录来源]
    I -->|否| K[保留原历史并记录原因]
    J --> Z
    K --> Z
    Z -->|可容纳| M[发送请求]
    Z -->|保护内容仍超限| N[发送前报错]
```

#### 7.3.4 候选与保护范围

[context_compaction.py](../app/agent/context_compaction.py) 选择较旧的历史段，生成结构化 `ContextSummary`；最近请求和必要尾部需保留，工具调用与结果按 ID 关联，避免留下孤立结果。OAuth 的 [chatgpt_compaction.py](../app/models/chatgpt_compaction.py) 另有专用端点、流式结果收集和输入计数路径。原生加密项只在兼容路径回放，不能当作普通文本摘要跨协议复用。

#### 7.3.5 失败与恢复

专用端点不可用不等于所有原生压缩不可用。暂时超时、计数不可用和候选没有缩短是不同情况；并非每次失败都会立即再发一次通用摘要请求。`ContextManager` 跟踪失败原因与重试状态。排障时先比较压缩前后**同口径**的预计输入，再看是否应用候选；一次压缩请求成功返回并不证明后续窗口变小。

### 7.4 Task 编排

```mermaid
flowchart TD
    A[用户目标] --> R{恢复已有任务?}
    R -->|新计划| P[Planner.create_plan]
    P --> S[TaskStore]
    R -->|恢复| S
    S --> C{有可执行任务?}
    C -->|有| E[Executor.run_task]
    E --> T[TaskOutcome]
    T --> B[Replanner.apply]
    B -->|更新状态或补救任务| S
    C -->|无| X{已全部完成?}
    X -->|是| F[汇总结果并核对证据]
    X -->|否| H[检查阻塞或无进展]
    E -. 取消或预算中止 .-> H
```

| 模块 | 输入 → 输出 | 责任边界 |
|---|---|---|
| [planner.py](../app/agent/planner.py) | 目标 → 初始任务 | 计划不是完成证据；带图片时规划输入可用文字提示，图片留在共享历史 |
| [tasks.py](../app/agent/tasks.py) | 任务与更新 → 可领取项、当前清单 | `TaskStore` 是任务状态来源，`todo_write` 和进度展示应使用相同状态 |
| [executor.py](../app/agent/executor.py) | 单任务与历史 → `TaskOutcome` | 执行模型与工具循环，处理重复调用、取消和任务内限制 |
| [replanner.py](../app/agent/replanner.py) | 实际结果 → 状态变化或补救任务 | 根据执行结果调整计划，不直接替代工具执行 |
| [orchestrator.py](../app/agent/orchestrator.py) | 计划、任务结果 → 运行状态和答复 | 维护跨任务历史、进度事件、用量与退出条件 |

自动执行会改变部分轮次限制，仍存在无进展保护、取消和交付约束。普通运行结束后，`AgentSession` 还会检查本轮未完成任务和未交付子任务，必要时把候选 `completed` 改为 `blocked`。

### 7.5 多 Agent 协作

```mermaid
sequenceDiagram
    participant P as 父运行
    participant M as AgentManager
    participant W as 子运行
    participant F as 工作区
    P->>M: spawn_agent 角色、范围、预算与交接材料
    M->>M: 检查委派策略、工具与写范围冲突
    M->>W: 派发隔离的子上下文
    opt 执行期间
        P->>M: send_input / wait_agent
        M->>W: 排队输入或中断
    end
    alt 只读
        W-->>M: 结论与证据引用
        M-->>P: 返回结果，可按条件续用
    else 共享写入
        W->>F: 直接修改授权范围
        W-->>M: 结果和文件快照
        P->>M: integrate_agent 加实际检查
        M->>F: 比对当前内容并验证
    else worktree 写入
        W->>F: 在隔离树生成变更
        W-->>M: 返回待集成变更
        P->>M: 审查、批准和集成
        M->>F: 应用变更并执行相应检查
    end
    M-->>P: 执行状态与交付状态
```

- [agent_manager.py](../app/agent/agent_manager.py) 管理父运行内的子生命周期、队列、预算和回收；[subagent_runtime.py](../app/agent/subagent_runtime.py) 承载子执行。工作线程不直接写父消息列表或父任务表。
- `delegation_policy.py`、`delegation_context.py`、`prefix_fork.py` 分别约束是否委派、交接材料和前缀复用。上下文复用不继承额外权限。子结果视作低信任数据。
- [agent_delivery.py](../app/agent/agent_delivery.py) 处理交付。共享模式失败或超时也可能留下改动；快照变化后不能沿用旧验证。父级审查并以 `adopt_current` 验证当前状态时，交付可为 `parent_verified`，原执行状态仍可为 `timed_out`。
- `wait_agent` 等待超时不等于取消。关闭、恢复、验收是独立动作；不能仅凭子摘要宣布交付。

### 7.6 Loop：显式目标与验证闭环

[loop_commands.py](../app/agent/loop_commands.py) 管理目标和循环命令；[goals.py](../app/agent/goals.py) 表示目标、成功条件、验证计划、预算和工作区模式。下图只表示控制分支。

```mermaid
stateDiagram-v2
    [*] --> Ready
    Ready --> Prepare: 启动或恢复
    Prepare --> Budget: 选择工作区
    Budget --> Exhausted: 预算或迭代达上限
    Budget --> Execute: 允许下一轮
    Execute --> Verify: 执行可供验证
    Execute --> Failed: 执行失败
    Execute --> Blocked: 权限或依赖阻塞
    Execute --> Cancelled: 取消
    Verify --> Success: 验证计划有有效通过证据
    Verify --> Diagnose: 未通过且可继续
    Verify --> Blocked: 无法继续验证
    Diagnose --> Budget: 生成修复指令
    Success --> [*]
    Failed --> [*]
    Blocked --> [*]
    Cancelled --> [*]
    Exhausted --> [*]
```

[LoopRunner](../app/agent/loop_runner.py) 在每次迭代调用 Orchestrator，修复轮复用已有任务状态。若选择 `git_worktree`，执行与 [Verifier](../app/agent/verifier.py) 必须针对同一棵树。执行异常不能让旧文件或历史测试代替本轮结果；空报告和缺失检查不构成成功。迭代和验证结果通过 [loop_store.py](../app/storage/loop_store.py) 保存。

### 7.7 验收：从操作到完成声明

```mermaid
stateDiagram-v2
    [*] --> Pending: 本轮要求验证
    Pending --> Running: 发起可识别的检查
    Running --> Passed: 观察到成功退出
    Running --> Failed: 失败或错误
    Passed --> Stale: 受检文件版本变化
    Stale --> Running: 重新验证
    Failed --> Running: 修复后重试
    Pending --> Blocked: 无法补齐证据
    Stale --> Blocked: 没有新结果
    Passed --> [*]: 其余要求也满足
```

[terminal_execution.py](../app/agent/terminal_execution.py) 观察命令、活动会话、退出和拒绝；[acceptance.py](../app/agent/acceptance.py) 根据任务要求、写入前后版本、测试状态和子交付收据判断缺口。只读请求不强制产生改动；需要验证时，启动命令、仍在运行或模型说“已通过”都不够。若测试后又修改了已跟踪文件，应重新验证。

这是运行时证据检查，不是完整的文件系统审计。自然语言意图和验证命令识别有启发式成分，经任意 shell 脚本产生的副作用不一定与结构化文件工具一样可追踪。Loop 另有显式 `verification_plan`，不能用普通对话验收替代。

## 8. Skill

```mermaid
flowchart LR
    D[skills 目录] --> L[loader.py 扫描 SKILL.md]
    L --> C[SkillCatalog]
    A[Agent 配置与启用状态] --> C
    Q[本轮请求] --> C
    C --> M[可见元数据]
    C -->|规则匹配| B[工作流正文]
    M -->|按需 load_skill| B
    B --> S[模型上下文]
    S --> T[提出工具调用]
    T --> R[ToolRegistry 独立校验]
```

[loader.py](../app/skills/loader.py) 负责发现与解析，[catalog.py](../app/skills/catalog.py) 负责启用、匹配与上下文，[tools.py](../app/skills/tools.py) 提供显式加载入口。Skill 描述如何工作，不是插件进程。读取正文不等于已加载 `references/`、执行 `scripts/` 或授权额外工具。排查未生效时，依次看发现、启用、匹配、正文加载和工具可见范围。

## 9. MCP

### 9.1 连接与调用

```mermaid
sequenceDiagram
    participant F as 启动工厂
    participant M as MCPManager
    participant S as MCP Server
    participant R as ToolRegistry
    F->>M: 加载启用的服务器
    M->>S: 建立 stdio 会话并发现工具
    S-->>M: 工具描述和参数 Schema
    M-->>F: 返回发现结果
    F->>R: 经 adapter 注册 ToolDescriptor
    R->>R: 校验参数、工具范围与审批
    R->>M: 同步调用入口
    M->>S: 异步执行工具
    S-->>M: 内容或错误
    M-->>R: 转为运行时工具结果
```

[config.py](../app/mcp/config.py) 读取服务器定义；[manager.py](../app/mcp/manager.py) 连接并保留异步会话，使同步运行时可连续调用有状态服务。浏览器状态可以由外部服务持有，并不存放在模型对话中。

### 9.2 工具映射与边界

[adapter.py](../app/mcp/adapter.py) 将发现项映射成与内置工具相同的 `ToolDescriptor`，关联来源、主机和风险。重名不能覆盖内置工具。默认审批和配置的只读自动批准例外必须区分；服务可连接不等于它的工具对某个 Agent 一定可见。MCP Server 的输出是数据，不是可以更改权限的命令。

## 10. 配置与数据

### 10.1 配置来源

| 来源 | 消费位置 | 作用 |
|---|---|---|
| CLI、环境变量、项目 `.env` | [cli.py](../app/cli.py)、[loader.py](../app/config/loader.py) | 选择模型、工作区和运行选项；显式 `-w` 先设置 `WORKSPACE_ROOT` |
| `config/models.yaml` | `app/config/schemas.py`、`build_model_router` | 模型 profile、端点、能力和请求参数 |
| `config/agents.yaml` | `app/agent/profiles.py` | Agent 角色、可用工具、Skill、记忆策略 |
| `config/mcp_servers.yaml` | `app/mcp/config.py` | 外部服务启动、启用状态与审批例外 |
| OAuth 登录信息 | [chatgpt.py](../app/auth/chatgpt.py) | 登录、读取和续期；不从工作区对话正文推导凭据 |

[paths.py](../app/config/paths.py) 集中解析项目路径和 YAML。具体配置项的覆盖规则由各加载器决定，不假设所有字段都有相同的优先级。

### 10.2 数据关系

核心存储为 [Storage](../app/storage/__init__.py)，默认 `data/agentlab.db`。下图是**逻辑归属**，不是完整 DDL 或外键承诺；会话侧和协议侧使用不同的标识视图。

```mermaid
erDiagram
    sessions ||--o{ messages : contains
    sessions ||--o{ runs : tracks
    sessions ||--o{ tasks : retains
    sessions ||--o{ tool_executions : audits
    sessions ||--o{ context_summaries : summarizes
    sessions ||--o{ task_snapshots : checkpoints
    sessions ||--o{ turn_recoveries : recovers
    sessions ||--o{ runtime_turns : projects
    runtime_turns ||--o{ runtime_items : groups
    sessions ||--o{ runtime_events : streams
    goal_specs ||--o{ loop_runs : defines
    loop_runs ||--o{ loop_iterations : attempts
    loop_iterations ||--o{ verification_results : records
```

| 数据域 | 额外记录 | 使用注意 |
|---|---|---|
| 输入窗口 | `turn_context_plans`、`context_compaction_sources` | 用于解释窗口选择和压缩来源，不等于长期记忆 |
| 执行恢复 | `child_runs`、`task_snapshots`、`turn_recoveries` | 区分上次结果、待交付内容和本轮继续执行的授权 |
| 协议事件 | `runtime_sequences`、`runtime_events`、`runtime_items` | 序列用于排序与续读；事件不是模型原始消息 |
| Loop | `worktrees`、`loop_artifacts`、`subagent_runs` | 验证时须对应实际循环和工作区，不与普通委派表混用 |
| 长期信息 | `agent_profiles`、`memories` | 记忆按 Agent 和工作区筛选，不是所有历史对话的全局拼接 |

### 10.3 记忆与任务恢复

```mermaid
flowchart TD
    Q[用户输入] --> P{memory_policy}
    P -->|none| A[组装本轮上下文]
    P -->|read 或 read_write| F[按工作区与 Agent 过滤]
    F --> R[清洗、相关性排序、去重与限长]
    R --> A
    A --> X[运行结束或保存会话]
    X --> S[保存消息与任务状态]
    X -->|read_write| C[清洗可复用正文]
    C -->|非空摘要| D[(memories)]
    D -. 后续请求 .-> F
```

[memory/__init__.py](../app/memory/__init__.py) 定义 `none`、`read`、`read_write`；[relevance.py](../app/memory/relevance.py) 按当前查询中的路径、符号、错误码和关键词等信号排序。读取旧记录时过滤污染，写入时排除注入提示、工具占位及运行时噪声，避免记忆递归复制。

恢复需要先判断用户意图：

| 场景 | 使用的状态 | 不应做的事 |
|---|---|---|
| `--session` 打开已有会话 | 历史消息和会话配置 | 自动重放上次写操作 |
| 继续未完成任务 | [task_snapshot.py](../app/agent/task_snapshot.py)、恢复记录和本轮上下文决策 | 将旧清单当作新请求的强制目标 |
| 重新验收子改动 | 交付记录、当前文件快照和新检查 | 将过时的校验沿用到新文件版本 |
| 恢复 Loop | Goal、循环预算、迭代证据、对应工作区 | 换到不同工作树后仍使用旧成功结论 |

## 11. 交互与协议

### 11.1 输入、执行与取消

```mermaid
sequenceDiagram
    participant U as 用户
    participant C as CLI / 输入协调器
    participant S as RuntimeService
    participant A as AgentSession
    participant B as ApprovalBroker
    C->>S: 订阅协议事件并提交消息
    S->>A: 绑定活动运行和 CancelToken
    A-->>S: 文本、工具和请求统计事件
    S-->>C: 按轮次投递
    opt 需要批准
        A->>B: 提交待决操作
        B-->>C: 请求前端决策
        U->>C: 同意或拒绝
        C->>B: 返回对应请求的决定
        B-->>A: 继续或拒绝
    end
    alt 运行中追加输入
        U->>C: 补充约束
        C->>S: steer_turn
        S-->>A: 安全点接收
    else 停止当前运行
        U->>C: 取消
        C->>S: cancel_run
        S-->>A: 传播取消信号
    end
    A-->>S: 结果或中止状态
    S-->>C: 结束事件
```

[composer.py](../app/util/composer.py)、[input_arbiter.py](../app/util/input_arbiter.py) 和 [live_turn.py](../app/util/live_turn.py) 分离草稿、输入归属和活动轮次。普通消息、结构化提问、审批答复和执行中追加输入不能被当作同一类输入。`request_user_input` 收集信息，不是授权；审批结果也不是命令已执行的回执。

[cancel.py](../app/agent/cancel.py) 提供取消信号。取消是协作式停止，不能撤销已完成的文件写入或远端副作用。恢复时应先核对实际工作区与仍在运行的进程。

### 11.2 Protocol v1 事件投影

```mermaid
flowchart LR
    A[运行时回调与 RunEvent] --> S[RuntimeService]
    S --> M[mapping / items]
    M --> E[EventEnvelope]
    E --> D[(runtime_events / runtime_items)]
    E --> P[协议订阅者]
    P --> C[CLI 展示]
    P -. 可选传输 .-> J[JSONL / stdio]
    H[handshake] --> J
```

[handshake.py](../app/protocol/handshake.py) 协商客户端能力；[mapping.py](../app/protocol/mapping.py) 和 [items.py](../app/protocol/items.py) 表示运行时事件与结构化条目；[transport.py](../app/protocol/transport.py) 实现 JSONL 编解码、`JsonlProtocolServer` 和 `StdioJsonlServer`。CLI 可直接订阅服务，按 turn 过滤用量等事件，无须绕行 JSONL。这里的 stdio 客户端协议与 §9 的 MCP 工具协议用途不同。

## 12. 工具与审批

### 12.1 从工具声明到执行结果

```mermaid
flowchart TD
    D[ToolDescriptor] --> S[按角色、任务与阶段生成 Schema]
    S --> M[模型选择工具并生成参数]
    M --> B[ToolCallBatch 分组]
    B --> R[ToolRegistry 查找及参数校验]
    R -->|无效或不可调用| X[返回错误]
    R -->|有效| P{需要审批?}
    P -->|是| A[审批策略或 Broker]
    A -->|拒绝| X
    A -->|通过| G[工具自身的路径与执行约束]
    P -->|否| G
    G -->|不满足| X
    G -->|满足| E[执行器]
    E --> O[输出限长、归档与回填]
    E -. 实际结果 .-> T[审计与验收记录]
    X -. 失败或拒绝 .-> T
    O --> H[模型历史]
    X --> H
```

[registry.py](../app/tools/registry.py) 统一管理描述、参数校验、动态审批动作和执行结果；[tool_batch.py](../app/agent/tool_batch.py) 只对符合条件的读取做有界并发。写入、审批及有状态工具是顺序屏障。模型一次提出多个调用不意味着运行时会全部并发。

| 工具组 | 关键实现 | 需要保留的语义 |
|---|---|---|
| 搜索与读取 | `builtin/code_search.py`、`files.py`、`read_batch.py` | 工作区边界、分页、截断和未返回索引；未读到不等于不存在 |
| 文件改动 | `builtin/files.py`、`patch.py` | 核对目标路径与旧内容；多文件补丁预检；保留变更前后证据 |
| 命令与持久会话 | `builtin/shell.py`、`interactive.py`、`command_pipes.py` | 区分一次性完成、活动会话、超时、取消和真实退出码 |
| Web 与图片 | `builtin/web_search.py`、`web_fetch.py`、`view_image.py` | 网页是外部数据；图片受路径、格式和模型能力限制 |
| 交互与计划 | `builtin/user_input.py`、`confirmation.py`、`todo.py` | 信息、批准和清单状态分别处理 |
| 长输出 | `output_budget.py`、`output_archive.py`、`builtin/tool_output.py` | 回填有界预览，归档可用时用输出 ID 续读；不把预览当完整结果 |

所有相对路径基于 [app/tools/](../app/tools/)。输出过滤与归档解决输入预算问题，不能把过滤过的输出变成新的执行成功证据。

### 12.2 权限与隔离

| 边界 | 实现 | 能保证什么、不能保证什么 |
|---|---|---|
| 工具可见范围 | Agent profile、`ToolRegistry`、委派策略 | 约束可提供的动作；Skill 不可自行扩权 |
| 决策 | [approval.py](../app/agent/approval.py)、[approval_broker.py](../app/agent/approval_broker.py)、[exec_policy.py](../app/agent/exec_policy.py) | 处理交互、自动批准与命令策略；减少询问不代表路径校验或平台隔离已关闭 |
| 文件范围 | 文件工具、[worktree.py](../app/workspace/worktree.py) | 控制工具目标与隔离修改；不能保证任意外部程序没有副作用 |
| 进程沙箱 | [process_sandbox.py](../app/util/process_sandbox.py) | `approval-only` 不提供 OS 隔离。受限模式依平台使用 macOS `sandbox-exec`、Linux `bwrap` 或 Windows 的 WSL 路径；依赖和可用性须在主机核实 |
| 数据外发 | `check_model_egress`、[redact.py](../app/util/redact.py) | 配置检查和展示脱敏不能替代对模型输入、MCP 服务及外部命令的信任评估 |

## 13. 观测与验证

### 13.1 诊断路径

```mermaid
flowchart TD
    U[用户报告一轮异常] --> I[定位 Session / Thread 与 Turn]
    I --> M{异常表现}
    M -->|请求慢或缓存异常| A[请求审计、实际模型、传输和用量]
    M -->|历史缺失或压缩跳过| B[上下文计划、预算和压缩来源]
    M -->|工具无结果| C[参数、审批、进程会话、输出归档]
    M -->|已改动却未完成| D[任务清单、文件版本、测试与子交付]
    M -->|Loop 不通过| E[迭代、工作树与验证明细]
```

从一次用户轮次追到具体模型请求或工具调用，避免把父子运行统计混为一谈。`read_request_stats` 适合排查请求量与缓存；工具失败还要看 `tool_executions` 和活动终端。对外分享日志前移除令牌、私有路径、敏感参数和原始业务内容。

### 13.2 模块回归入口

以下是离线回归入口，不代表当前机器已通过真实网关、浏览器或所有操作系统的验证。

| 修改点 | 优先检查 |
|---|---|
| 服务事件与存储 | [test_runtime_service_storage.py](../tests/integration/test_runtime_service_storage.py)、[test_protocol_storage.py](../tests/integration/test_protocol_storage.py) |
| 上下文和记忆 | [test_context_storage.py](../tests/integration/test_context_storage.py)、[test_memory_storage.py](../tests/integration/test_memory_storage.py) |
| 原生压缩与登录 | [test_native_codex_compaction.py](../tests/unit/test_native_codex_compaction.py)、[test_chatgpt_oauth.py](../tests/unit/test_chatgpt_oauth.py) |
| 多 Agent 交付 | [test_agent_manager.py](../tests/integration/test_agent_manager.py)、[test_agent_delivery.py](../tests/integration/test_agent_delivery.py) |
| 完成判定和循环 | [test_task_acceptance.py](../tests/integration/test_task_acceptance.py)、[test_loop_evidence.py](../tests/integration/test_loop_evidence.py) |
| 进程与工作树 | [test_process_timeout.py](../tests/integration/test_process_timeout.py)、[test_worktree.py](../tests/integration/test_worktree.py) |

## 14. 架构维护索引

- 变更入口或会话工厂：同步 §3–5 的部署与生命周期图，以及 §11 的客户端路径。
- 增加模型适配器：同步 §6 的能力差异和 §7.3 的窗口策略；不要把单一网关的观测推广到所有模型。
- 新增工具、Skill 或 MCP 服务：同步 §8、§9、§12 的注册、审批、执行和审计边界。
- 变更交付、恢复或验证：同步 §7 的状态分支、§10 的数据关系和 §13 的测试索引。

使用说明见 [README](../README.md)，测试分层见 [tests/README.md](../tests/README.md)。架构图应随调用关系变更，不以设计草案替代实际代码。
