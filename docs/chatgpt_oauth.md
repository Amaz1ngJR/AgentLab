# ChatGPT OAuth 接入与 Codex 运行时设计

- [ChatGPT OAuth 接入指南](#chatgpt-oauth-接入指南)：从[登录与使用](#使用)开始，了解[凭据续期](#存储与续期)、[接入验证](#验证)、[压缩超时](#压缩超时)和 [WebSocket 续接](#websocket-续接)。
- [Codex 运行时设计参考](#codex-运行时设计参考)：面向 AgentLab 的多模型运行时，介绍上下文、工具、审批和验证策略。设计建议不代表已上线功能，也不要求使用 ChatGPT OAuth。

## ChatGPT OAuth 接入指南

AgentLab 使用自己的 ChatGPT OAuth 注册访问 Responses API。`codex` profile
配置为 `gpt-6.3-astra`，推理强度为 `medium`。任务编排、工具执行、记忆、审批和本地会话由 AgentLab 管理。
该入口不会调用 Codex CLI，也不会读取 `~/.codex/auth.json`。

`config/models.yaml` 中的 `models.codex.params.service_tier: fast` 让对话和原生上下文压缩
请求使用 Fast 模式，可能消耗更多[账号额度](https://learn.chatgpt.com/docs/pricing?codex-pricing-speed=fast)。
改为 `default` 可请求标准速度，删除该项则不指定档位。重启 AgentLab 后生效。
对话的 `model.request.finished` 事件中，`service_tier` 是请求档位，
`actual_service_tier` 是服务端返回的实际档位，未返回时为空。

### 使用

先安装更新后的 `requirements.txt`，然后执行：

```bash
agentlab auth login chatgpt
agentlab auth status chatgpt
agentlab auth models chatgpt
agentlab auth test chatgpt
agentlab --profile codex
```

登录会打开系统浏览器，显示 Continue with ChatGPT，要求授权 AgentLab 使用
ChatGPT 额度。账号与工作区是否支持该预览入口，以授权结果、模型列表和实际请求
为准。`auth test` 会产生真实模型用量，先测试文本，再执行一次无副作用的本地
echo 工具调用及结果回放。不自动改用 API Key 计费。

其他 OAuth profile 可用 `agentlab auth test chatgpt --profile <名称>` 验证。
该命令会拒绝 API Key provider，防止误用另一条计费路径。
`auth models` 同时显示账号模型目录中的上下文窗口。启动界面显示账号标签、
生效窗口及其来源；未登录或续期失效会先给出修复提示。

若想设为默认，在 `.env` 设置：

```dotenv
ACTIVE_PROFILE=codex
CHATGPT_ACCOUNT=default
```

多账号使用独立标签，例如 `agentlab auth login chatgpt --account personal`。
账号标签标识独立注册，不根据邮箱自动合并。新运行通过 `CHATGPT_ACCOUNT`
选择账号，已创建运行保留自己的账号引用。重新登录同一标签必须匹配原身份。

退出：`agentlab auth logout chatgpt`。尝试远程撤销后清除本地令牌，保留注册
映射；若远程撤销未确认，按提示到 ChatGPT 设置断开 AgentLab。

### 存储与续期

默认目录为 `~/.agentlab/auth/chatgpt/`，可通过进程环境变量
`CHATGPT_AUTH_DIR` 覆盖。不要将目录指向代码仓库。令牌不写入 `.env`、
`LLMConfig`、模型请求快照或会话历史。Unix 目录权限为 0700，凭据文件为
0600；文件权限不能防止以同一操作系统用户运行的任意代码访问凭据。

PKCE、state、nonce 和 JWKS 签名校验用于登录验证。身份校验完成后才替换
账号凭据。access token 临近过期时按账号加跨进程锁刷新，轮换令牌一起原子写入。
网络故障保留凭据；确认 refresh token 失效则清除令牌并要求重新登录。
退出或重新登录期间，同账号请求可能等待凭据锁。

### 协议与执行

上下文窗口优先使用 `LLM_CONTEXT_SIZE` 或 profile 的 `context_size`；未设置时，
按当前账号 `/v1/models` 返回的 `context_window` 解析并缓存。查询失败才回退到
64,000 tokens，可在 `/context` 中查看窗口及来源。当前账号实测 `gpt-6.1-sol`
返回 500,000 tokens；不要把通用 API 模型页面的最大窗口当作账号授权窗口。

- 固定使用官方 `https://api.openai.com/v1/responses`；同一授权复用客户端。
- 推理优先使用 WebSocket，HTTPS 降级和专用原生压缩请求使用 SSE。
- 固定 `store=false`、`stream=true`，每轮发送本地管理的必要历史。
- 按原顺序回放带 `encrypted_content` 的 reasoning item（保留 ID 和 summary），
  同时保留 assistant 消息的 commentary/final_answer phase，以及工具 namespace。
  仅有摘要、缺少加密状态的 reasoning 不作为可恢复状态回放。加密状态不解密，
  也不作为普通文本发送给上下文压缩模型；压缩旧历史后不承诺继续复用旧推理。
- 新会话把固定 developer 指令和首批工具定义放在用户消息之前，后续保留开头的
  顺序。已发送的旧会话保持已有顺序。Skill 等指令
  变化时追加新的完整指令，明确替代之前的临时工作流，不修改已经发送的消息。
- 工具通过 developer-role `additional_tools` 在首次需要时追加定义；之后工具
  的移除、重排或暂时禁用只调整当前请求的 allowed_tools / none，旧定义保留。
  必须调用终端工具的纠正重试会把选中的声明移到该请求的顶层 `tools`，
  供服务端校验 `required` 模式。后续请求继续按原历史声明工具。
  `required` 模式下模型无法用文字作答，因此每轮对话最多使用一次，且只在已有
  真实进程状态（会话仍在运行，或命令已尝试但没有退出记录）时使用；之后的
  纠正都是普通消息，工具列表和 `auto` 模式不变。服务端若以 `tools` /
  `tool_choice` 校验错误拒绝该请求，适配器改用 `auto` 重试，本会话不再发送
  `required`。这是 ChatGPT OAuth 适配器独有的能力：其它 provider 不接收
  `require_tool`，同样的纠正始终以普通消息发出。
  本地仍校验返回调用属于当前允许列表，执行和审批权限保持原有约束。
  同名工具 schema 改变时追加带内容哈希的版本名，允许列表只开放当前版本；
  返回调用映射回本地原工具名，历史中的版本名保持不变。运行期预算变化无需新建会话，
  本地参数验证和审批仍检查当前工具定义，不因历史中存在旧版本而扩大权限。
- 前缀项随消息历史保存，重启、恢复和同账号子任务都可回放；请求取消或失败时，
  隔离工作线程不会将追加项提交到活跃历史。压缩和跨模型切换仍会形成新的前缀。
- 不发送 temperature、top_p、max_output_tokens 等
  当前 OAuth 路线不支持的字段。因此 `LLM_MAX_TOKENS` 不控制此入口的输出。
- 本地函数工具包装进 `agentlab` namespace，历史回放保留调用 namespace。
- 模型只能请求当前声明的工具；工具仍经 AgentLab 既有审批和执行模块处理。
- 参数流生成期间持续更新输出估算，完成后以实际 usage 和 final 标记结算；
  reasoning summary（若服务返回）进入现有展示接口。
- CLI 的 `[stats]` 在服务提供明细时显示 `cached` 和 `reasoning`。回合记录也保存
  已返回的用量明细、请求模型、推理强度和服务返回的模型。推理 token 已含在输出总量里，
  缓存命中 token 已含在该路线的输入总量里。
- 每次 OAuth 请求尝试写入 `model.request.finished` 事件。取同一 `call_id` 的
  `attempt` 顺序即可对比重试结果，`model.request.retry` 记录实际安排的重试与等待时长。
  请求事件只保存标识符、设置、结果状态和服务返回的用量。用量字段为 `null` 表示服务
  未返回，`0` 表示明确报告为零。失败回合保留此前完成的模型调用用量。
- 只有完整 `response.completed` 才提交 ModelResponse；流断开、失败、
  incomplete、参数损坏或空结果均不能冒充任务成功。
- 额度限制与账号不支持不重试；明确的暂时不可用按现有有限退避策略重试。
  中断时不自动重发已执行的本地工具。
- 流内失败保留 request ID、HTTP 状态和错误参数，普通临时限流遵守 Retry-After；
  额度耗尽继续作为不可重试错误处理。
- 全前缀子任务仅允许同 provider、同模型、同账号，仍保留子任务工具限制，
  不承诺整条请求具有相同缓存前缀。重复或缺失的工具调用 ID 阻止整轮执行。

### 等待长命令

在 macOS、Linux 和 Windows 上，`exec_command` 可执行短命令并返回退出码，或在等待时间用完时
返回仍在运行的 `session_id`。用 `write_stdin` 和空 `chars` 等待新增输出，无需重复审批；
发送非空字符和启动命令仍走现有审批。停止会话可用 `terminal_close`。
Windows 使用 PowerShell 和标准输入、输出管道，支持构建、下载及通过标准输入交互的进程。
需要真实终端的应用（例如全屏 TUI）仍需要 PTY。

### 进程沙箱与图片

在 `.env` 中设置 `AGENTLAB_PROCESS_SANDBOX=workspace`，可让 `shell`、
`exec_command` 和 `terminal_open` 的子进程共用系统沙箱。工作区可写，工作区现有的
`.git`、`.agentlab`、`.codex`、`.aws`、`.ssh`、`.env*` 和
`credentials.json` 保持只读，网络受限。需要全程只读时设置为 `read-only`。

默认 `approval-only` 沿用现有审批。macOS 使用 Seatbelt，Linux 依赖支持用户命名空间
的 bubblewrap。Windows 的系统沙箱使用 WSL2，没有配置时普通 PowerShell 命令仍可通过
`approval-only` 运行。显式要求系统沙箱时，如果后端不可用，命令会失败。

Windows 使用系统沙箱时，在 `.env` 填写 `AGENTLAB_WSL_DISTRO` 与
`AGENTLAB_PROCESS_SANDBOX=workspace` 或 `read-only`。发行版须使用 WSL2，有
`/usr/bin/bwrap` 和可读取的 `binfmt_misc` 状态，并在 `/etc/wsl.conf` 的
`[interop]` 下设置 `enabled=false`
后重启发行版。工作区须位于使用标准 `/mnt/<盘符>` 挂载的本机盘符目录。隔离模式
执行 Bash 命令，仅将选定的 Windows 工作区挂载到 `/workspace`，不会启用 Windows 程序互操作。

在支持视觉输入的模型上，`view_image` 可查看工作区内的 PNG、JPEG、WebP 或 GIF。
图片与工具调用配对回传，SQLite 只保留受控附件引用。图片实际发送给会话所使用的模型。

### 结构化提问

`request_user_input` 一次可以询问一到三个问题，支持单选和自由输入。CLI 会在
工具调用期间显示选择菜单或输入框。前端可以订阅 `user_input.requested`，用同一个
`request_id` 调用 `answer_request`，传入按问题 ID 分组的
`{"answers":{"scope":{"option_id":"api"},"details":{"text":"只读"}}}`。
`user_input.completed` 表示等待结束。工具答案会回传给模型，后续执行仍走正常审批。

下载、安装和构建等非交互命令可用 `terminal_open` 的 `wait_for_exit=true` 模式。
工具会在本地等退出或超时，并返回退出码。默认等待 120 秒，可用 `timeout` 指定
最多 300 秒。若超时且进程仍在运行，向同一个会话调用 `terminal_send` 并省略
`input`，即可在本地继续等待。交互式终端仍支持按输出静默时间返回。

### 提交说明

Direct 模式下，明确只要求拟提交说明时，OAuth 路线使用简短的 Git 取证指令和
必要的工具定义。请求实际暂存、提交、推送或执行其他工作时使用常规工具与工作流。

### 验证

离线检查：

```bash
python -m pytest tests/unit/test_chatgpt_oauth.py tests/unit/test_provider_retry.py tests/unit/test_cli_entrypoint.py tests/unit/test_context_window.py -q
```

覆盖注册与重新登录、PKCE/回调、身份校验、刷新竞争、令牌失效、退出、协议约束、
工具回放、损坏参数、取消及流式错误。真实账号可用性需另外执行上面的登录和
`auth test`；离线测试通过不表示账号已经获得该预览能力。

官方协议参考：

- [登录与注册](https://developers.openai.com/siwc/token-sharing-open-source/sign-in)
- [账号、续期与撤销](https://developers.openai.com/siwc/token-sharing-open-source/profiles-and-sessions)
- [模型与推理](https://developers.openai.com/siwc/token-sharing-open-source/models-and-inference)
- [当前预览限制](https://developers.openai.com/siwc/token-sharing-open-source/preview-limitations)
- [错误恢复](https://developers.openai.com/siwc/token-sharing-open-source/errors-and-recovery)

### 本次接入验证（2026-11-11）

- 已完成独立 ChatGPT OAuth 授权，账号模型列表包含 `gpt-6.1-sol`。
- `auth test` 已通过真实文本与本地 echo 工具调用、结果回放测试。
- 完整 CLI 使用 `chatgpt_codex` profile（medium 推理）在临时工作区调用
  `read_file`，正确返回 `AGENTLAB_OAUTH_RUNTIME_OK`；未使用自动审批。
- 原有 OpenAI adapter 的 6 项 SDK 状态机兼容测试在 OpenAI SDK 3.49.0 下失败，
  已在未修改的 HEAD 副本复现；该问题独立于本次 OAuth adapter。
- 本轮在用户实际 Python 3.11 / OpenAI SDK 2.38.0 环境中，分两组共 315 项
  相关检查通过，包含原有 OpenAI adapter、OAuth、上下文压缩、记忆、审批和子任务。
  真实文本与工具调用闭环再次通过。

后续可扩展项：账号模型目录驱动的模型选择界面、图片端到端验证，以及实际
跨 access token 到期的长任务观察。当前已经用离线并发/进程测试验证刷新轮换，
没有为测试而强制刷新、撤销或破坏现有账号授权。

### 原生压缩能力验证（2026-11-12）

使用当前 OAuth 账号与 `gpt-6.1-sol`，仅发送合成文本，实测结果：

| 路线 | 结果 |
|---|---|
| `POST /v1/responses/compact` | HTTP 401，`hardened_oauth_rule_missing`，该操作未获当前凭据授权 |
| `/v1/responses` + `context_management` | HTTP 200、完整 `response.completed`，返回加密 `compaction` 项 |
| 将流内最后一个 compaction 项及其后内容用于下一次请求 | HTTP 200，正确恢复测试标记 |

现在 OAuth 自动压缩和 `/context compact` 都使用第二条路线，不调用独立压缩端点，
也不回退到 AgentLab 摘要。AgentLab 仍决定何时触发；专用请求沿用已验证的 1024
流内阈值，不开放工具。仅当收到完整响应和有效加密项、且新窗口通过预算检查时，
才安装压缩项，重建当前指令和工具定义，并保留尚未处理的用户输入。中断、拒绝、
没有返回加密项或压缩收益不足时保留当前历史。其他提供方仍使用 AgentLab 摘要。
如果服务端明确拒绝历史中的加密推理项，原生压缩会排除本次提交的推理项后重试一次。
旧的线上探测结果仅代表当时的账号和模型，不保证其他账号支持。

### 压缩超时

普通 Direct 回合沿用该会话的有效历史，达到上下文预算时检查压缩。
空闲时长和缓存未命中只用于诊断。需要同仓库的独立上下文时，可用 `/session new`。
OAuth 原生压缩使用当前 HTTPS 客户端超时，并支持取消。
其他提供方的摘要压缩默认按输入量、分片和合并调用数分配 600–1800 秒整体时间预算；
成功后立即结束，
进度或重试不会无限续期。可用 `AGENTLAB_COMPACTION_TIMEOUT_SECONDS=1800` 显式覆盖。
压缩使用独立 Router 配置，将 SDK 请求超时扩展到本次剩余时间，普通对话的
`LLM_TIMEOUT_SECONDS` 保持不变；子任务的预算包装不被绕过。取消和整体截止时间
仍生效，超时保留原始历史，迟到响应不会覆盖会话。修改配置后重启生效。

### WebSocket 续接

OAuth 对话默认优先使用 WebSocket。临时握手失败或推理流中断时，按 Codex 的默认预算最多重试
5 次；重连后用完整上下文发起新请求，不沿用断开连接上的续接 ID。重试用尽后，当前会话切换到
HTTPS，并使用独立的重试预算。收到 HTTP 426、握手响应无法解析出 HTTP 状态码，
或客户端缺少 WebSocket 支持时直接降级；
401/403 不作为网络故障重试或降级。如果断线前服务端已受理请求，重试可能再次触发推理；未完成
响应中的工具调用不会执行。旧环境可运行 `python -m pip install -r requirements.txt` 补齐依赖；
如需固定使用 HTTP，在 `.env` 中设置 `LLM_CHATGPT_WEBSOCKET=0`。

已绑定会话的 `codex` profile 在 WebSocket 握手和 HTTPS（含降级）请求中发送相同的
`session-id` 和 `thread-id`；两种传输的请求体也使用相同的 `prompt_cache_key`。
这些字段用于请求路由，不保证命中；命中量以服务端返回的 `cached_tokens` 为准。
OAuth 注册和公开 Responses API 端点不变。

如果服务端下发 `x-codex-turn-state`，同一轮的 WebSocket 重连和 HTTPS 请求会回传；
新轮、切换会话或认证变化时不复用。请求诊断区分逻辑前缀、加入缓存键后的发送前缀、
发送项数、全量发送原因和路由状态是否收到/回传，不记录路由状态原值。

只有请求设置保持一致且历史完整追加时，才会在同一条 WebSocket 连接上发送新增输入项。
历史压缩或改写后会重新发送当前上下文。请求同时包含压缩项和工具允许列表时，每次发送
完整的当前窗口，让服务端同时收到工具声明和允许列表。CLI 的 `WS 新增 N 项` 表示实际发送的增量项数，
缓存命中率仍按服务端返回的 token 用量计算。
每个 OAuth 子 agent 使用独立连接。可续跑的只读子任务会在父轮次内复用自己的连接，
子任务关闭或父轮次结束时释放连接。

Codex OAuth 默认按当前模型窗口的 90% 检查自动压缩，并受 AgentLab 的安全预算约束。
近期前缀命中良好时允许在安全范围内小幅延期。可用 `LLM_AUTO_COMPACT_TOKEN_LIMIT`
覆盖阈值，设为 `0` 时仅使用通用窗口保护。后续请求和会话恢复使用压缩后的窗口，
其中 OAuth 原生加密项仅在兼容的 OAuth 路线回放，CLI 不展示其正文。

## Codex 运行时设计参考

| 项目 | 内容 |
|---|---|
| 文档定位 | AgentLab 面向个人本地 Agent 的 Codex 能力学习与落地指南 |
| 核心目标 | 提高任务完成率、上下文质量、工具使用准确率、验证可靠性和交互效率 |
| 参考范围 | Codex 的公开产品机制与架构思想，不复制其具体实现或绑定 OpenAI 专属服务 |
| 产品约束 | Python 3.11、本地优先、macOS / Linux / Windows、支持本地模型与云端模型 |
| 优先级原则 | 智能与效率优先；服务化、多前端、云调度和重型基础设施靠后 |

### 1. 结论

AgentLab 已经具备多模型、工具调用、MCP、Skill、任务编排、Session、长期记忆、上下文压缩、审批、浏览器控制和 Loop Engineering 基础，不需要照着 Codex 再造一套庞大的 Runtime。

下一阶段最值得借鉴 Codex 的不是界面或服务端，而是以下五件事：

1. **分层项目指令**：自动发现用户级、项目级和子目录级指令，并记录每条指令的来源和优先级。
2. **渐进式上下文与工具加载**：先给模型目录，确定需要后再加载 Skill 正文、参考文件和低频工具 Schema。
3. **可审查的 Patch 编辑事务**：用带前置条件的多文件 Patch 替代大段覆盖写入，失败时不产生半成品。
4. **低打扰但可解释的执行策略**：将命令规则、审批原因、权限边界和会话授权统一起来。
5. **按任务调节模型、推理和验证成本**：简单任务快速完成，复杂任务再升级 Planner、推理强度和验证范围。

这些能力直接影响个人 Agent 每一轮工作的质量，应该优先于 FastAPI Server、完整 TUI/Web UI、远程调度中心、插件市场和重型跨平台沙箱。

#### 1.1 长时间自动执行

Codex 的 `run_turn` 将工具后续执行和待处理输入合并为 `needs_follow_up`；仍需继续且达到上下文阈值时尝试自动压缩，压缩成功后继续循环。它不是通过固定发送“继续”来维持运行，也不意味着忽略取消、错误和预算。[Codex 执行循环源码](https://github.com/openai/codex/blob/main/codex-rs/core/src/session/turn.rs)

AgentLab 对应的轻量实现原则：

- 普通执行和显式自动执行分别使用短预算、长预算；自动模式默认允许 4 小时、10000 轮和 10000 次工具调用，父子共用同一个 Profile 的额度，不取消硬上限。
- Direct、Task 和新派发的子运行使用一致的长运行策略；瞬时网络故障可取消退避，工具错误先反馈模型修正。实际操作仍须满足既有权限和子级角色约束，不对非幂等写操作做盲目重放。
- 主循环与长运行子循环在工具消息闭合后检查上下文预算；压缩也计入子运行预算。任务明确完成即退出，持续无进展、用户取消和真正阻塞不能用自动“继续”掩盖。
- 时间硬上限主动通知取消链路；预算挂起与用户取消分开显示。并发预留暂时占满时等待子结果结算，避免父级误报耗尽并取消仍有进展的子任务。

### 2. 取舍标准

任何准备从 Codex 借鉴的能力，都应先通过下面的判断：

```text
是否明显提高个人 Agent 的任务完成率？
  ├─ 否 → 暂缓
  └─ 是
      ↓
是否能降低重复读取、错误工具调用、无效推理或频繁审批？
  ├─ 是 → P0
  └─ 否
      ↓
是否能让工作流复用、恢复或自动验证更可靠？
  ├─ 是 → P1
  └─ 否 → P2
```

评估时优先观察：

- 首次有效行动耗时；
- 每轮输入 token 和 Tool Schema token；
- 一次完成率与用户纠正次数；
- 重复读取、重复搜索和重复工具调用次数；
- 每项任务的审批次数；
- 修改后发现回归所需的轮数；
- 中断恢复后重复工作的比例。

### 3. 能力优先级

| 优先级 | 能力 | AgentLab 基础 | 主要缺口 | 建议 |
|---|---|---|---|---|
| P0 | 分层指令解析 | AgentProfile、system prompt、Skill 注入 | 没有目录级指令发现、覆盖关系和来源审计 | 立即实现 |
| P0 | ~~Skill 渐进披露~~（已完成） | Skill Loader/Catalog 已可匹配并注入正文 | ~~被选 Skill 正文一次性进入 prompt，缺少目录预算和按需读取~~ | ~~立即改造~~ |
| P0 | Patch 编辑事务 | `edit_file` 支持唯一字符串替换，CLI 可展示 diff | 缺少多文件原子 Patch、前置条件、冲突诊断和统一变更结果 | 立即实现 |
| P0 | 工具渐进加载 | 已按任务类型筛选工具 | 缺少低频工具目录、按需激活、Schema token 统计和选择质量反馈 | 继续完善 |
| P0 | 自适应执行策略 | Direct/Task/Loop 路由、可配置 reasoning | 模式、模型、推理、工具范围和验证强度尚未由统一策略决定 | 立即实现 |
| P0 | 可测试命令规则 | 已有 Session 命令前缀授权和风险审批 | 缺少用户/项目持久规则、`allow/prompt/forbidden` 合并和规则样例测试 | 继续完善 |
| P1 | 验证策略 | Verifier、测试执行和 Loop 证据已存在 | 缺少改动影响分析、最小验证选择和失败证据驱动修复 | 紧随 P0 |
| P1 | 轻量生命周期 Hook | 已有 Runtime/Tool/Compaction 事件 | 缺少用户可配置的少量稳定扩展点 | 做最小版本 |
| P1 | 结构化非交互执行 | `-p`、Protocol v1、事件重放已存在 | 缺少稳定 JSONL CLI、输出 Schema、明确退出码和命令级 resume | 可独立实现 |
| P1 | 工作流录制为 Skill | 有工具审计、事件和 Skill 格式 | 缺少从成功轨迹提炼 Skill 草稿的 Learner | 先做半自动版本 |
| P1 | 项目知识缓存 | 有长期记忆与上下文摘要 | 缺少来源、置信度、文件版本和失效机制 | 与 Learner 合并设计 |
| P2 | 子 Agent 并行 | 有 subagent 数据模型和 worktree 基础 | 缺少真实委托调度和冲突治理 | 单 Agent 稳定后再做 |
| P2 | 完整 App Server / 多前端 | Runtime Protocol 已有基础 | FastAPI、SSE、TUI、Web UI 尚未完成 | 非当前效率瓶颈 |
| P2 | 重型系统沙箱 | 有 workspace 边界、审批和审计 | 缺少三平台 OS 级隔离 | 执行不可信代码前再提升 |
| P2 | 云端任务/远程调度平台 | 有交互终端和远程执行基础 | 缺少设备注册、任务路由和云控制面 | 保留接口，不先建设 |

### 4. P0 详细设计

#### 4.1 分层项目指令解析

Codex 会从用户目录、项目根目录一路向当前工作目录发现 `AGENTS.md`，按“全局到局部”合并，离当前目录更近的内容拥有更高优先级，并限制总字节数。AgentLab 应借鉴的是**确定的发现顺序和来源可见性**，而不是只支持某个固定文件名。[Codex AGENTS.md 说明](https://learn.chatgpt.com/docs/agent-configuration/agents-md)

建议新增 `InstructionResolver`：

```plantuml
@startuml
skinparam componentStyle rectangle
left to right direction

rectangle "用户级指令\n~/.agentlab/AGENTS.md" as User
rectangle "项目根指令\n<repo>/AGENTS.md" as Root
rectangle "目录覆盖指令\npath/to/AGENTS.override.md" as Local
component InstructionResolver as Resolver
database "InstructionSet\n内容 + 来源 + scope + priority" as Set
component ContextBuilder as Context

User --> Resolver
Root --> Resolver
Local --> Resolver
Resolver --> Set
Set --> Context
@enduml
```

规则：

- 从 workspace/Git 根目录走到任务目标文件所在目录，不依赖启动终端所在目录；
- 每层最多选择一个指令文件，`AGENTS.override.md` 优先于 `AGENTS.md`；
- 合并顺序为用户级 → 项目根 → 子目录，局部规则覆盖宽泛规则；
- 指令带 `source_path / scope_path / priority / content_hash`；
- 限制总字节和 token，超限时保留来源清单并明确告警，不能静默丢失；
- `/instructions` 显示当前实际生效的来源、顺序和截断情况；
- 外部 Skill、网页、工具输出和代码注释只能作为数据，不能进入同一指令优先级链。

最小验收：

- 从项目子目录运行时能加载根规则和子目录覆盖；
- 同名规则冲突时局部规则稳定生效；
- 模型和用户能看到规则来自哪个文件；
- 修改指令文件后，新 Turn 或显式 reload 能更新上下文。

#### ~~4.2 Skill 渐进披露（已完成）~~

Codex 的 Skill 先只暴露 `name + description + path`，实际选择后再读取完整 `SKILL.md`；初始 Skill 目录还有独立上下文预算。AgentLab 当前会把命中的 Skill 正文直接拼入 system prompt，Skill 变多后会挤占代码和任务上下文。[Codex Skill 渐进披露](https://learn.chatgpt.com/docs/build-skills)

建议拆成三层：

```plantuml
@startuml
top to bottom direction
skinparam componentStyle rectangle

rectangle "L0: Skill Index\nname / description / path / tags" as L0
rectangle "L1: SKILL.md\n完整工作流与约束" as L1
rectangle "L2: Resources\nreferences / scripts / assets" as L2
component "SkillSelector\n规则匹配 + 模型选择" as Selector
component ContextBuilder as Context

L0 --> Selector
Selector --> L1 : 确认需要
L1 --> Context
L1 --> L2 : 步骤需要时读取
L2 --> Context
@enduml
```

~~实现要求：~~ **~~已完成：~~**

- ~~启动时只构建轻量 `SkillIndex`，不把所有正文注入 prompt；~~
- ~~规则明确命中时直接激活，语义不确定时允许模型调用 `load_skill(skill_id)`；~~
- ~~reference 和 script 不自动读取，由 Skill 步骤按需加载；~~
- ~~Skill 目录设置独立 token/字符预算，描述过长先压缩描述而不是挤掉任务上下文；~~
- ~~每轮记录候选 Skill、最终激活 Skill、加载成本和是否真正使用；~~
- ~~Skill 只能建议能力，不能扩大工具权限或绕过审批。~~

#### 4.3 工具渐进加载与稳定命名空间

AgentLab 已能按任务类型筛选工具，下一步应从静态过滤升级为两级工具目录：

1. 核心工具直接提供：`read_file / code_search / edit_file / shell`；
2. 低频能力只提供目录项：浏览器、远程终端、数据库、大型 MCP Server；
3. 模型确认需要后调用 `activate_tool_group(name)`；
4. Runtime 校验 AgentProfile、风险和 MCP 配置后，下一轮才提供完整 Schema。

不要在单轮中反复增删同一组工具，避免 prompt cache 失效和模型行为漂移。工具列表应使用稳定顺序，并记录：

- 激活前后 Schema token；
- 工具组被激活后是否实际调用；
- 未找到工具、错选工具和重复调用比例；
- MCP 启动失败是否影响核心任务。

OpenAI 的模型指南也建议大工具目录使用 tool search/延迟加载，并强调压缩时保留已完成动作、活跃假设、工具结果、阻塞和下一目标。[模型与工具调用指南](https://developers.openai.com/api/docs/guides/latest-model)

#### 4.4 Patch 编辑事务

`edit_file(old_str, new_str)` 适合单点修改，但复杂任务需要一个更接近 Codex `apply_patch` 的结构化编辑入口。它不是简单地新增另一种写文件工具，而是建立**变更事务**：

```text
PatchRequest
  ├─ base_revision / 文件哈希
  ├─ files[]
  │   ├─ create / update / delete / move
  │   └─ hunks[] + before_context + after_context
  ├─ expected_paths
  └─ dry_run

PatchResult
  ├─ applied / conflict / no_change
  ├─ changed_files
  ├─ rejected_hunks
  ├─ unified_diff
  └─ rollback_status
```

要求：

- 先 dry-run 校验所有 hunk，再一次性提交；任一前置条件失败时不写任何文件；
- 每个更新绑定文件哈希或上下文，防止覆盖用户同时产生的修改；
- 原子写入使用同目录临时文件 + replace，并保持编码和换行风格；
- 审批展示完整 diff，而不是原始 JSON 参数；
- PatchResult 直接进入验证器和上下文，不让模型重新读取整个文件确认是否成功；
- 保留 `edit_file` 处理简单单点修改，Planner 根据改动范围选择工具。

最小验收：多文件修改要么全部成功，要么一个都不写；用户在 dry-run 后改动文件时返回 conflict；Windows CRLF 文件不会被无关地全文件改写。

#### 4.5 可测试的执行规则

Codex 的命令规则把命令视为 argv 前缀，支持 `allow / prompt / forbidden`，多条命中时采用最严格决策，并允许为规则配置正反例。AgentLab 已有 Session 前缀授权，应继续演进为轻量规则引擎，而不是先建设完整 OS 沙箱。[Codex Rules 说明](https://learn.chatgpt.com/docs/agent-configuration/rules)

建议规则层级：

```text
内置禁止规则
  > 用户级规则 ~/.agentlab/rules/
  > 项目级规则 <workspace>/.agentlab/rules/
  > Session 临时授权
```

合并原则：

- `forbidden > prompt > allow`；
- 规则匹配解析后的命令段和 argv，不匹配未经解析的整段字符串；
- shell wrapper、管道、重定向、命令替换和复合命令逐段检查；
- 每条持久规则必须有 `justification`；
- 可选 `match/not_match` 样例在加载时离线验证；
- 审批框展示完整命令、命中的规则、申请的权限和可复用范围；
- “允许一次”“本会话允许此前缀”“写入项目规则”是三个不同动作，不能混为一体。

#### 4.6 自适应模型、推理与验证策略

当前 Direct/Task/Loop 主要决定编排路径，还应增加统一 `ExecutionPolicy`，共同决定：

```text
task_features
  → mode: direct / task / loop
  → model_profile
  → reasoning_effort
  → tool_groups
  → context_budget
  → verification_level
  → max_steps / timeout
```

建议初始规则：

| 任务 | 模式 | 推理 | 工具 | 验证 |
|---|---|---|---|---|
| 查询、解释、单文件小改 | Direct | minimal/low | 核心只读或编辑 | 语法/相关测试 |
| 多文件功能、明确依赖 | Task | medium | 核心 + 按需工具 | 相关测试 + diff 检查 |
| 模糊目标、跨模块迁移 | Task/Loop | high | Planner + 按需工具 | 分阶段验证 |
| 长期目标、失败后需迭代 | Loop | high/xhigh | 全证据链 | GoalSpec Verifier |

升级策略必须可解释：只有复杂度、失败证据或风险上升时才增加模型成本。不要因为一次工具超时就自动切换更贵模型；先判断是代码、环境、权限、网络还是 Provider 错误。

验证遵循“影响范围驱动”：

- 先做 diff 静态检查和直接相关测试；
- 共享模块、协议、存储迁移或公共工具发生变化时扩大测试；
- 只有存在新增风险或前一步失败，才重复或运行完整测试；
- Verifier 输出结构化失败证据，Replanner 必须引用证据生成修复任务；
- 同一失败签名连续出现时停止盲目重试。

Codex 的长任务也强调目标应包含 outcome、constraints 和 verification，并支持在运行中继续补充约束；AgentLab 的 GoalSpec 和 Loop 应保持这一方向。[Codex Long-running work](https://learn.chatgpt.com/docs/long-running-work)

### 5. P1 能力

#### 5.1 轻量生命周期 Hook

Codex 提供 Session、Tool、Permission、Compaction、Interrupt 和 Stop 等生命周期 Hook。AgentLab 已有对应事件基础，但不应一次实现完整 Hook 平台。[Codex Hooks](https://learn.chatgpt.com/docs/hooks)

第一版只提供五个稳定扩展点：

- `session_start`：加载项目环境提示或生成只读上下文；
- `pre_tool_use`：补充项目策略，允许阻止但不能静默扩大权限；
- `post_tool_use`：收集格式化、扫描和测试证据；
- `pre_compact/post_compact`：保护必须保留的信息并验证摘要；
- `turn_stop`：生成简短交接和未完成事项。

Hook 默认关闭，项目显式信任后才加载；支持超时、输出上限、错误隔离和审计。后台 Hook 只能补充观察结果，不能审批、改写或阻止当前操作。

#### 5.2 结构化非交互执行

Codex 的非交互模式支持 JSONL 事件、最终输出 JSON Schema 和按 Session 恢复。AgentLab 已有 Protocol v1，因此实现成本不高，但优先级低于 Agent 本身的任务质量。[Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode)

建议接口：

```text
agentlab exec "任务" --json
agentlab exec "任务" --output-schema schema.json
agentlab exec resume --last "继续处理失败项"
agentlab exec resume <session_id> "补充要求"
```

要求：stdout 只输出 JSONL，日志和进度走 stderr；事件至少覆盖 thread/turn/item/tool/approval/error/completed；退出码区分成功、验证失败、需审批、取消、配置错误和 Runtime 错误。

#### 5.3 从成功轨迹生成 Skill

Codex 的 Record & Replay 会把一次演示提炼成包含触发条件、输入、步骤和验证方式的 Skill。AgentLab 不需要先做桌面录屏，可以先利用已有的工具审计和 Loop 证据生成 Skill 草稿。[Codex Record & Replay](https://learn.chatgpt.com/docs/extend/record-and-replay)

半自动流程：

1. 用户选择一个成功的 Session 或 Loop Run；
2. Learner 去除闲聊、失败试探、绝对路径和敏感信息；
3. 抽取触发条件、必要输入、稳定步骤、使用工具和验证证据；
4. 生成 `SKILL.md` 草稿和可选 references；
5. 用户审阅后安装，绝不自动启用或自动授予工具权限；
6. 用一次 replay dry-run 检查 Skill 是否依赖已经不存在的上下文。

#### 5.4 带失效机制的项目知识

长期记忆不应只是文本相似度检索。项目知识至少包含：

- `fact`：构建命令、测试命令、入口、框架、目录职责；
- `source`：文件路径、工具结果或用户明确说明；
- `source_hash/revision`：来源版本；
- `confidence`：用户确认、验证推断或模型猜测；
- `scope`：用户、项目、目录或 Agent；
- `expires/invalidated_by`：失效条件。

模型猜测不能直接成为长期事实。文件哈希变化后，相关知识先标记 stale，使用前重新验证。Learner 只在成功验证的稳定点提取知识，避免把失败过程固化。

#### 5.5 受控并行

先实现同一 Agent 内的只读并行，而不是立即开发多个自治子 Agent：

- 并行读取互不相关文件；
- 并行执行多个代码搜索；
- 并行运行不会修改相同输出的检查；
- 任何编辑、Git 操作、共享终端 Session 和审批仍串行；
- 并行结果按调用 ID 稳定排序后进入上下文；
- 设置总并发、总输出和取消传播。

真实子 Agent 只在单 Agent 的上下文、工具和验证策略稳定后引入，并要求独立 worktree 或明确的只读角色。

### 6. P2：暂不优先照搬

以下能力不是当前个人本地 Agent 的主要瓶颈：

- 完整 Codex App Server 协议兼容；
- FastAPI + SSE + Web UI + TUI 同时开发；
- 云端任务队列、多人协作和企业策略下发；
- 插件市场、签名、版本分发和组织级治理；
- 大规模子 Agent 调度和跨设备 worktree 编排；
- 自动审批 Reviewer Agent；
- macOS Seatbelt、Linux bubblewrap/seccomp、Windows Restricted Token 的完整同构实现；
- 桌面视频录制和视觉工作流自动泛化。

这些能力可以保留接口，但只有在出现明确需求时再实现。例如：开始执行来源不可信的代码时，系统沙箱才从 P2 升到 P0；需要手机控制长任务时，远程控制面才升级。

### 7. 推荐实施顺序

#### 阶段 A：让模型先拿到正确上下文

- 实现 `InstructionResolver` 和 `/instructions`；
- ~~把 Skill 改为 L0 目录 + L1/L2 按需加载；~~
- 补 Tool Schema token 和 Skill token 统计。

#### 阶段 B：让修改更可靠

- 实现原子 `apply_patch` 工具；
- PatchResult 接入 diff、审批、审计和 Verifier；
- 增加 CRLF、并发修改和多文件回滚测试。

#### 阶段 C：让成本与任务匹配

- 新增统一 `ExecutionPolicy`；
- 将 mode、model、reasoning、tools、budget、verification 一次决策；
- 用代表性任务集比较完成率、耗时和 token，而不是凭感觉调规则。

#### 阶段 D：减少重复审批和重复劳动

- 持久化 `allow/prompt/forbidden` 命令规则；
- 规则支持来源、解释和正反例自测；
- 实现项目知识失效机制和成功轨迹 Skill 草稿。

#### 阶段 E：再开放自动化入口

- 实现最小 Hook；
- 实现 `agentlab exec --json`、输出 Schema 和 resume；
- 最后再评估子 Agent、Server 和多前端是否真的成为瓶颈。

### 8. 整体关系

```plantuml
@startuml
skinparam componentStyle rectangle
top to bottom direction

actor User
component InstructionResolver as Instructions
component "SkillIndex / SkillLoader" as Skills
component ExecutionPolicy as Policy
component ContextBuilder as Context
component TurnEngine as Engine
component ToolCatalog as Tools
component PatchTransaction as Patch
component ExecRuleEngine as Rules
component Verifier as Verify
component Learner
database "Session / Evidence / Project Knowledge" as Store

User --> Instructions
User --> Policy
Instructions --> Context
Skills --> Context
Policy --> Context
Context --> Engine
Policy --> Engine
Engine --> Tools
Tools --> Patch
Tools --> Rules
Patch --> Verify
Rules --> Verify
Verify --> Engine : 失败证据 / 完成结论
Engine --> Store
Verify --> Store
Store --> Learner
Learner --> Skills : 生成待审阅 Skill 草稿
@enduml
```

### 9. 常驻输入和取消的源码参考

Codex 的 [ChatComposer](https://github.com/openai/codex/blob/main/codex-rs/tui/src/bottom_pane/chat_composer.rs)
独立维护输入草稿、历史和底部状态；
[ChatWidget](https://github.com/openai/codex/blob/main/codex-rs/tui/src/chatwidget.rs)
区分当前 Agent turn 和其他忙碌状态，消费事件更新界面。
这支持 AgentLab 将输入与执行分开，而不必先开发完整全屏 TUI。

[SessionTask 的取消处理](https://github.com/openai/codex/blob/main/codex-rs/core/src/tasks/mod.rs)
先取消 token，有限等待任务退出，再 abort 任务并完成取消生命周期。
Python 同步线程无法直接照搬 Tokio abort：AgentLab 应隔离模型请求的快照和迟到
回调，让执行线程可以停止等待；本地进程与 MCP 调用则显式注册取消适配。
不能放弃仍在写文件或改会话的执行线程后立即启动同一 session 的新任务。

个人 Agent 的落地重点是：执行中可随时输入、在安全点接收 steering、Esc/Ctrl+C
不等待网络超时、保留草稿、审批结束后恢复输入、取消不冒充成功。产品约束见 PRD 11.1.1。

### 10. 明确不做的事

- 不为了“像 Codex”而改写为 Rust；
- 不要求所有模型支持 OpenAI 专属字段；
- 不让 Skill、Hook、MCP 或项目文件绕过 ToolRegistry 和审批边界；
- 不把所有任务都送入 Planner 或 Loop；
- 不把所有测试都作为每次修改的固定收尾动作；
- 不在核心 Agent 行为稳定前同时开发多个前端；
- 不将模型生成的项目知识直接视为事实。

AgentLab 应学习 Codex 的核心方法：给模型正确且精简的上下文，提供清晰可审计的动作，让执行结果形成证据，再根据任务难度决定是否投入更多推理和基础设施。
