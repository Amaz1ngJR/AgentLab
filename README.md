# AgentLab

AgentLab 是运行在 macOS、Linux 和 Windows 终端里的个人 AI 助手。你可以用自然语言让它读懂项目、排查报错、修改代码并运行测试，也可以让它整理文档、分析截图或搜索网页。

可以使用 ChatGPT、Claude 等云端模型，也可以通过 Ollama 在本机运行模型。不同模型支持的工具和图片能力有所不同。

[功能介绍](#功能介绍) · [安装](#安装) · [选择模型](#选择模型) · [开始使用](#开始使用) · [常用命令](#常用命令) · [常见问题](#常见问题)

## 功能介绍

### 阅读和修改项目

- **代码搜索**：按文件名、路径、关键词、正则表达式或函数名查找代码，定位到具体文件和行号。
- **文件编辑**：浏览目录、同时阅读多份文件、创建文档，或一次修改多个文件中的相关内容。
- **命令执行**：运行构建、测试和诊断命令，查看退出结果。输出过长时可先看摘要，再让助手展开指定部分。
- **交互式终端**：保持终端会话，适合远程登录、交互式安装或在 Python 解释器中连续尝试多条命令。

### 查资料和处理图片

- **联网搜索**：搜索最新资料、阅读网页正文、比较不同来源，并给出参考链接。
- **图片分析**：直接粘贴截图或附加本地图片，让助手结合项目代码分析报错、解释图表或检查界面。
- **浏览器操作**：可选启用浏览器控制，让助手打开页面、截图、点击和填写表单。默认关闭，启用方法见[常见问题](#常见问题)。

### 管理对话和长期任务

- **多轮对话与模型切换**：边生成边阅读回答，随时追问。可为不同项目选择本地或云端模型。
- **独立会话与角色**：为开发、资料调研和日常运维分别建立会话，切换工作时保留各自的对话和任务清单。
- **长期记忆**：启用后，助手可以在同一工作区、同一角色的新会话中参考相关历史信息，减少重复说明。
- **长对话整理**：接近对话容量上限时自动整理较早的内容，也可手动压缩，给后续工作留出空间。
- **多 Agent 协作**：把独立问题分给多个助手并行调查，也能按文件范围分工修改，由主助手汇总和检查结果。
- **工作流（Skill）**：把经常重复的操作整理成可复用的步骤，例如代码审查、设备排障或文档发布。

### 跟进进度和控制操作

- **任务面板与执行记录**：查看哪些步骤待处理、正在执行或已完成，以及助手读了哪些文件、运行了哪些命令。还可以查看耗时和模型用量。
- **操作审批**：写入文件、执行命令或操作浏览器前，按提示检查操作内容，选择允许或拒绝。需要你决定方案时，可以提出修改意见。
- **中断与继续**：执行中可补充要求、调整方向，或暂停工作，稍后回到原会话继续。
- **自动修复与验证**：给出目标和测试命令，让助手根据失败结果继续修复。结束后可查看实际测试结果和文件改动。

## 安装

需要 **Python 3.11 或更高版本**。下载或克隆本项目后，在 AgentLab 项目根目录打开终端。

### macOS / Linux

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

### Windows PowerShell

```powershell
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
```

如果安装的是其他受支持的 Python 版本，请将 `-3.11` 换成对应版本。若 PowerShell 不允许激活脚本，可直接用 `.\.venv\Scripts\python.exe -m pip install -e .` 安装，再用 `.\.venv\Scripts\agentlab.exe` 代替下文的 `agentlab`。

安装后运行 `agentlab --help` 确认命令可用。以后打开新终端，只需重新激活虚拟环境，无需重复安装。

## 选择模型

以下方式任选一种。示例中的 `-w .` 表示让 AgentLab 在终端当前目录工作。

### 使用 ChatGPT 账号

运行登录命令，按提示在浏览器完成授权，然后启动 AgentLab：

```bash
agentlab auth login chatgpt --account default
agentlab --profile codex -w .
```

查看登录状态或退出登录：

```bash
agentlab auth status chatgpt --account default
agentlab auth logout chatgpt --account default
```

如果有多个账号，登录时给每个账号指定不同的 `--account` 名称，在 AgentLab 项目根目录的 `.env` 中用 `CHATGPT_ACCOUNT=work` 选择名为 `work` 的账号。

### 使用本地模型 Ollama

安装 [Ollama](https://ollama.com/download) 并启动服务。如果服务没有自动启动，在单独的终端运行 `ollama serve`，保持该窗口打开。然后下载模型并启动 AgentLab：

```bash
ollama pull qwen3:14b
agentlab --profile local_qwen3_14b -w .
```

### 使用 Claude 或 OpenAI 网关

在 AgentLab 项目根目录创建或编辑 `.env`。以 Claude 网关为例，将地址和密钥替换为服务商提供的值：

```dotenv
ACTIVE_PROFILE=llm_claude
LLM_AI_BASE_URL=https://your-gateway.example.com
LLM_AI_KEY=your-api-key
```

使用 OpenAI 网关时，将 `ACTIVE_PROFILE` 改为 `llm_gpt`。确认 [config/models.yaml](config/models.yaml) 中对应的 `model` 是你的网关提供的模型，然后执行 `agentlab -w .`。

**不要提交 `.env` 或把密钥粘贴到对话中。** 使用云端模型时，作为请求内容的代码、工具输出、图片及网页内容可能发送到所选服务商。

## 开始使用

如果不想每次指定 `--profile`，在 AgentLab 项目根目录的 `.env` 中设置 `ACTIVE_PROFILE`，例如 `ACTIVE_PROFILE=codex`。命令行指定的 `--profile` 优先。

### 在项目中对话

激活虚拟环境后，进入你要处理的项目目录，运行：

```bash
agentlab -w .
```

也可以直接指定其他目录：`agentlab -w /path/to/project`。第一次使用，建议先提出一个只读请求，再决定是否让它修改文件。例如：

> 先不要修改文件。请告诉我这个项目如何启动、测试入口在哪里，以及你参考了哪些文件。

> 帮我排查刚才失败的测试，先解释原因，再做最小修改。修复后重新跑相关测试，告诉我结果。

> 请分别检查前端和后端的接口定义，可以委派两个只读子任务，最后汇总字段不一致的地方。

出现审批提示时，先检查文件路径、命令和影响范围，再决定是否允许。运行中可按 **Esc** 或 **Ctrl-C** 中断。中断不会撤销已经写入的文件。

### 只执行一次

用 `-p` 提交单次请求，完成后自动退出。分析图片需要所选模型支持视觉输入。

```bash
agentlab -w . -p "概括这个项目的用途和安装步骤"
agentlab -w . --image ./error.png -p "分析截图中的报错，给出排查步骤"
```

### 在对话中使用截图

复制截图后，在输入框按 **Ctrl+V** 或 **Shift+Insert** 粘贴，也可以输入 `/paste-image`，再写下问题。已有图片文件时，可以直接把图片和问题一起发送：

```text
/image ./error.png -- 这个报错和刚才修改的配置有关吗？
```

发送前用 `/attachments` 查看待发送图片。选错图片时，输入 `/attachments clear` 清空后重新添加。

### 为不同工作创建会话

在对话中输入 `/session agents` 查看可用角色。假设列表中有 `coder`，可以这样建立一个专门排查登录问题的会话：

```text
/session new coder 登录问题排查
```

输入 `/session list` 查看会话列表，用 `/session open <会话ID>` 切回之前的工作。不同会话各自保留对话和任务；如果想让多个助手共同处理**同一个任务**，直接在当前对话中说明分工即可。

要自定义角色，可参考[角色配置模板](config/agents.example.yaml) 编辑 `config/agents.yaml`。每个角色都能单独选择是否使用长期记忆：`none` 不使用，`read` 只参考已有记忆，`read_write` 还会保存对话摘要供以后参考。

### 子 Agent 进度与提问

[config/models.yaml](config/models.yaml) 中的 `collaboration: true` 为所有模型开启父子协作、同级通信、发现共享和动态计划，并将协作消息保存在本地数据库。设为 `false` 或省略此项即可关闭。重新加载配置后对新任务生效。旧版分项配置仍然有效。

支持隔离决策的父模型可为受管理子任务提供两个工具。

- `report_progress` 上报进展。终端每 10 秒合并展示，结束前刷新最后一条，不消耗父模型轮次。
- `ask_parent` 在当前工作区等待答复。每个子运行最多提问 3 次，父级每轮运行最多决策 8 次，每次占用一个模型轮次并保留收尾额度。等待上限默认 60 秒。

跨模块协作可在计划顶层或首次 `spawn_agent` 时提供 `shared_contract`，用不超过 1500 个字符说明公共接口、数据格式和验证职责。直接子任务共享这些约定。普通执行者的 `file_scope` 限制写入，可通过已授权的只读工具查阅工作区内的相关接口和测试。嵌套叶子任务仍遵守原有读取范围。

提问时可用 `include_reads=true` 附上最近两次成功的 `read_file` 或 `code_search` 结果片段。请避免传入敏感资料。缺少技术信息时，决策模型可将问题转交正在运行的父 Agent。父级核实后用 `send_input(mode="answer", sid=..., question_id=..., text=...)` 答复。纯编排等待时最多追加一轮父级答复。授权冲突、已过期或无法确认的问题仍会阻塞，未决问题不会跨进程重放。

输入 `/readonly 检查当前改动` 可显式限制本轮只读。父 Agent 的普通 `send_input(mode="steer")` 只补充资料，提到“只读模式”不会改变权限。需要收紧子任务权限时使用 `mode="read_only"`。普通消息或答复都不能恢复写权限。

重开会话时，已完成或经父级复核的协作消息默认汇总展示。输入 `/collaboration history` 查看当前会话的问答摘要和交付状态。未确认交付和异常记录仍会直接显示。

### 运行树与角色模型（可选）

`collaboration: true` 仍然使用单层委派和同模型 fork，不自动启用嵌套或切换模型。需要全局预算时，将这个布尔值替换为下面的映射，重新加载配置。建议先验证单层账本，然后单独打开角色路由或嵌套。

```yaml
collaboration:
  enabled: true
  event_wait: true
  durable_messages: true
  peer_messages: true
  shared_findings: true
  dynamic_plan: true
  nested_agents: false         # 是否允许计划授权只读协调者继续委派
  role_routing: false          # 是否按角色选择模型
  role_profiles: {}            # 各角色可选的本机模型配置名，按优先顺序排列
  tree_budget:
    enabled: true              # 是否启用整棵运行树的共享预算
    max_depth: 2               # 最大委派深度，根为 0
    max_agents_total: 8        # 最多接受的子运行次数，包含重试
    max_running: 4             # 整棵树最多同时执行的子任务数
    max_per_model: 4           # 每个模型配置最多同时发送的请求数
    max_model_rounds: 48       # 整棵树最多使用的模型轮次
    max_tool_calls: 160        # 整棵树最多调用工具的次数
    max_total_tokens: 120000   # 输入和输出合计的 token 预算
    timeout_seconds: 900       # 整棵树最长运行秒数
    reserve_root_rounds: 4     # 为主 Agent 收尾保留的模型轮次
    reserve_root_tools: 8      # 为主 Agent 验证保留的工具调用次数
    reserve_root_tokens: 12000 # 为主 Agent 收尾保留的 token 数
    strict_tokens: false       # 是否拒绝无法证明请求上界的模型
```

开启 `nested_agents` 还需要 `dynamic_plan`，并在执行计划中同时声明 `execution.allow_nested_subagents: true` 和对应 `subagent.can_delegate: true`。只读 `research` 协调者可通过 `request_subtasks` 一次申请一至两个只读 `research` / `reviewer` 叶子。写入、测试命令和最终交付验证仍由根级控制。

开启 `role_routing` 后，可将 `role_profiles` 设为例如 `{research: [local_a], reviewer: [local_b, local_a]}`，名称须换成真实配置。未配置的角色沿用父模型；候选全部不可用时不回退到其他模型。跨配置路由首版只支持双方均为本机回环地址的受批准配置。默认 token 预留包含估算，**不是硬限额**。详见[第四阶段验收与限制](docs/agent_collaboration_phase4_validation.md)。

### 继续之前的工作

默认打开当前工作区最近的会话。**打开会话不会自动继续执行任务**。如需接着做，进入会话后输入 `/resume`，也可以附加说明，例如 `/resume 只修复失败的测试，不要提交代码`。

```bash
agentlab -w . --new-session           # 开始新对话
agentlab -w . --last-session          # 打开最近的会话
agentlab -w . --session <会话ID>      # 打开指定会话，替换整个占位符
```

### 让 AgentLab 反复修复并验证

如果有明确的验收命令，可以在对话中用 `/goal new` 创建目标，再用 `/loop start` 启动。以下示例假设当前项目有 `tests/test_login.py`，请替换为你的实际测试命令：

```text
/goal new 修复登录失败的问题 :: python -m pytest -q tests/test_login.py
/loop start
```

结束后用 `/loop evidence` 查看验证结果，`/loop diff` 查看改动。若循环中断，可用 `/loop resume` 继续。

### 审查当前改动（实验功能，默认关闭）

在 [config/models.yaml](config/models.yaml) 将 `review.enabled` 设为 `true` 后，在 Git 仓库根目录使用 `/review`。审查按 HEAD 到最终文件的差异进行，包含未忽略的新文件，不单独检查暂存版本，也不运行验证命令。`/review show <review_id>` 可在同一会话和工作区查看历史，关闭开关后仍可用。

仅供开发联调：再将 `review.allow_fix` 设为 `true`，才可显式启动以下两种模式。它们不会改变普通聊天或 `/loop start` 的行为。

```text
/review fix --threshold P1 --max-fixes 3 :: python -m pytest -q tests/test_login.py
/loop start <goal_id> --review
```

第一种从当前文件开始，交付只含修复增量。第二种要求工作区干净，先在隔离树执行本会话的 Goal。使用 `/loop evidence <loop_id>` 查看每轮验证和复查，`/loop diff <loop_id>` 查看增量摘要和复现命令。隔离树留在 `data/worktrees/`，不自动应用、提交或推送。生成修复方案或等待写入审批时取消，可用 `/loop resume <loop_id>` 沿用原批次重新生成方案并审批。写入结果未知时只保留现场供人工检查。

**使用 pytest 验证时**，请直接运行 `pytest` 或 `python -m pytest`，并允许在隔离树写入临时 JUnit 报告。程序会自动添加报告参数，执行结束后清理报告。仅收集、全部跳过、全部预期失败或缺少有效报告都会阻塞验证。自动新增的回归测试使用运行 AgentLab 的 Python 解释器，该环境需安装 pytest。

在 Windows PowerShell 中，可使用 `/review fix :: .\.venv\Scripts\python.exe -m pytest -q`。路径含空格时可使用 `/review fix :: & 'C:\Dev Tools\Python\python.exe' -m pytest -q`。验证命令请直接指定解释器或 pytest 可执行文件，避免变量展开、管道和串联命令。

**验证失败时**，程序可处理两类能定位到本次修改的 Python 错误。一类是 pytest 断言直接引用了唯一可编辑的已修改模块，另一类是 `python -m py_compile` 明确指出了已修改文件中的语法错误。局部变量或参数遮蔽导入名、环境异常、无法定位或其他非零退出都会停止自动修复。修复后会重新执行验证。复核时需要原问题位置的修改或删除证据。只改 Python 注释或格式不能关闭问题。

**只在可信项目上批准验证命令。** Git worktree 只隔离文件版本，默认 `approval-only` 下命令仍有当前用户的系统权限。macOS 使用 POSIX 目录描述符，Windows 使用本地盘上的原生文件句柄。两端均拒绝链接和嵌套仓库中的修复写入，Windows 还拒绝目录联接等重解析点。涉及受保护路径、P0 或证据不完整时停止并交给人工处理。删除会话会清除关联的审查数据库记录，磁盘上的隔离目录仍保留。详见[设计与验收计划](docs/auto_review_repair_loop.md)。

## 常用命令

以下命令在 AgentLab 对话中输入，不是在系统终端中执行。

| 想做什么 | 命令 |
|---|---|
| 查看可用模型、当前模型 | `/model list`、`/model current` |
| 切换模型 | `/model switch <profile>` |
| 查看会话、打开历史会话 | `/session list`、`/session open <会话ID>` |
| 查看当前会话、修改标题 | `/session`、`/session rename <标题>` |
| 归档当前会话，保留历史记录 | `/session archive` |
| 永久删除指定会话及其消息 | `/session delete <会话ID>` |
| 查看可用角色、用指定角色新建会话 | `/session agents`、`/session new <角色ID>` |
| 查看最近一条含 Mermaid 图的回复 | `/diagram` 打开最后一张，`/diagram 2` 打开第二张。用 ← → 切图，↑ ↓ 滚动，Esc 退出。窗口缩放时自动重绘。 |
| 继续未完成的任务 | `/resume [补充说明]` |
| 从文件或剪贴板添加图片 | `/image <路径>`、`/paste-image` |
| 查看或清空待发送的图片 | `/attachments`、`/attachments clear` |
| 清理当前会话的历史图片，保留文字 | `/attachments clear-session` |
| 查看会话用量、额度和剩余上下文 | `/usage`、`/usage limits`、`/context` |
| 按模型汇总工作区用量 | `/usage today`、`/usage week`、`/usage all` |
| 查看终端输出压缩状态 | `/rtk` |
| 手动压缩较早的对话 | `/context compact` |
| 关闭或开启自动压缩 | `/context disable-auto-compact`、`/context enable-auto-compact` |
| 查看当前目标与循环状态 | `/goal`、`/loop status` |
| 查看验证结果和文件改动 | `/loop evidence`、`/loop diff` |
| 继续未完成的修复循环 | `/loop resume` |
| 清空当前会话的消息和任务 | `/reset` |
| 查看已安装的版本 | `/version` |
| 退出 | `exit`、`quit` 或 Ctrl-D |

## 模型用量与额度

在对话中输入 `/usage`，查看本会话的输入、输出、缓存命中率和服务商回报的额度。下方明细按模型、用途、首次调用和重试拆分。多 Agent 任务还会按主 Agent 和子 Agent 角色展示用量，旧记录缺少角色时单独列出。每次尝试计一次请求，重试、失败、限流和压缩可能重叠。

- `/usage today` 和 `/usage week` 分别从本机当天零点、周一零点开始统计。`/usage all` 包含当前工作区仍保存的全部会话，包括已归档会话。
- `/usage limits` 查看近 7 天各配置和请求模型最近一次回报的请求数、Token 限额、订阅窗口、点数及最近限流时间。多个模型可能共享同一额度，切换账号后仍可能看到原账号的历史记录。
- 以上四个子命令可加 `--global`，例如 `/usage week --global`，汇总同一本地数据库中的全部工作区。

**统计范围**　只统计本地保存的模型请求。汇总输入包含缓存读写，输出已含服务商计入的推理 Token。缓存命中率按可计算的缓存读取量除以对应输入总量。缺少数据会显示“未知”或“部分”，费用不会根据 Token 猜测。

**额度提示**　AgentLab 从已有请求的响应头或 Codex 流事件中读取额度，不单独轮询。剩余比例不高于 10%、余量为零或触发限流时会提示。超过 15 分钟的记录标为历史快照，过了重置时间则等待下次回报。限流后的建议等待时间和额度重置时间各自显示，不改变重试策略。

## 常见问题

**找不到 `agentlab` 命令？** 先确认已激活安装时使用的虚拟环境。也可以在 AgentLab 项目根目录运行 `python -m app --help` 检查安装。

**提示没有选择模型或找不到配置？** 检查 `--profile` 或 `.env` 中的 `ACTIVE_PROFILE` 是否与 [config/models.yaml](config/models.yaml) 中的名称一致。`.env` 放在 AgentLab 项目根目录，不是 `-w` 指定的工作目录。

**Ollama 连接失败？** 确认服务正在运行，再用 `ollama list` 检查是否已下载 `qwen3:14b`。

**如何启用浏览器操作？** 安装 Node.js LTS，确认 `npx --version` 可用。如果还没有 `config/mcp_servers.yaml`，将 [配置模板](config/mcp_servers.example.yaml) 复制为该文件。把 `playwright` 下的 `enabled` 改为 `true`，重启 AgentLab。首次使用可能需要下载浏览器组件。请勿让模型访问你不愿分享的页面。

## 更多文档

- [ChatGPT 登录、配置与排障](docs/chatgpt_oauth.md)
- [技术架构与模块详图](docs/technical_architecture.md)
- [开发与测试指南](tests/README.md)
