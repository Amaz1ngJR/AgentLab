# ChatGPT OAuth 模型接入

AgentLab 使用自己的 ChatGPT OAuth 注册访问 Responses API。`codex` profile
配置为 `gpt-6.2-sol`，推理强度为 `medium`。任务编排、工具执行、记忆、审批和本地会话由 AgentLab 管理。
该入口不会调用 Codex CLI，也不会读取 `~/.codex/auth.json`。

## 使用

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

## 存储与续期

默认目录为 `~/.agentlab/auth/chatgpt/`，可通过进程环境变量
`CHATGPT_AUTH_DIR` 覆盖。不要将目录指向代码仓库。令牌不写入 `.env`、
`LLMConfig`、模型请求快照或会话历史。Unix 目录权限为 0700，凭据文件为
0600；文件权限不能防止以同一操作系统用户运行的任意代码访问凭据。

PKCE、state、nonce 和 JWKS 签名校验用于登录验证。身份校验完成后才替换
账号凭据。access token 临近过期时按账号加跨进程锁刷新，轮换令牌一起原子写入。
网络故障保留凭据；确认 refresh token 失效则清除令牌并要求重新登录。
退出或重新登录期间，同账号请求可能等待凭据锁。

## 协议与执行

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

## 等待长命令

在 macOS、Linux 和 Windows 上，`exec_command` 可执行短命令并返回退出码，或在等待时间用完时
返回仍在运行的 `session_id`。用 `write_stdin` 和空 `chars` 等待新增输出，无需重复审批；
发送非空字符和启动命令仍走现有审批。停止会话可用 `terminal_close`。
Windows 使用 PowerShell 和标准输入、输出管道，支持构建、下载及通过标准输入交互的进程。
需要真实终端的应用（例如全屏 TUI）仍需要 PTY。

## 进程沙箱与图片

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

## 结构化提问

`request_user_input` 一次可以询问一到三个问题，支持单选和自由输入。CLI 会在
工具调用期间显示选择菜单或输入框。前端可以订阅 `user_input.requested`，用同一个
`request_id` 调用 `answer_request`，传入按问题 ID 分组的
`{"answers":{"scope":{"option_id":"api"},"details":{"text":"只读"}}}`。
`user_input.completed` 表示等待结束。工具答案会回传给模型，后续执行仍走正常审批。

下载、安装和构建等非交互命令可用 `terminal_open` 的 `wait_for_exit=true` 模式。
工具会在本地等退出或超时，并返回退出码。默认等待 120 秒，可用 `timeout` 指定
最多 300 秒。若超时且进程仍在运行，向同一个会话调用 `terminal_send` 并省略
`input`，即可在本地继续等待。交互式终端仍支持按输出静默时间返回。

## 提交说明

Direct 模式下，明确只要求拟提交说明时，OAuth 路线使用简短的 Git 取证指令和
必要的工具定义。请求实际暂存、提交、推送或执行其他工作时使用常规工具与工作流。

## 验证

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

## 本次接入验证（2026-11-11）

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

## 原生压缩能力验证（2026-11-12）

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

## 压缩超时

普通 Direct 回合沿用该会话的有效历史，达到上下文预算时检查压缩。
空闲时长和缓存未命中只用于诊断。需要同仓库的独立上下文时，可用 `/session new`。
OAuth 原生压缩使用当前 HTTPS 客户端超时，并支持取消。
其他提供方的摘要压缩默认按输入量、分片和合并调用数分配 600–1800 秒整体时间预算；
成功后立即结束，
进度或重试不会无限续期。可用 `AGENTLAB_COMPACTION_TIMEOUT_SECONDS=1800` 显式覆盖。
压缩使用独立 Router 配置，将 SDK 请求超时扩展到本次剩余时间，普通对话的
`LLM_TIMEOUT_SECONDS` 保持不变；子任务的预算包装不被绕过。取消和整体截止时间
仍生效，超时保留原始历史，迟到响应不会覆盖会话。修改配置后重启生效。

## WebSocket 续接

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
