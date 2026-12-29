# AgentLab 结构化判断与正则审计

本次审计覆盖 `app/` 下的 Python 代码。通过 Python AST 统计标准库 `re` 及其别名对 `compile / match / fullmatch / search / findall / finditer / split / sub / subn` 的直接调用点。编译后反复使用的同一模式只按编译点计数。数字反映代码位置，不代表执行次数或风险等级。

| 范围 | 改造前 | 改造后 |
| --- | ---: | ---: |
| app 全部 | 164 处，46 个文件 | 77 处，27 个文件 |
| 其中 app/agent | 87 处，20 个文件 | 11 处，6 个文件 |

## 判断依据

| 业务场景 | 当前依据 | 数据缺失或冲突时的行为 |
| --- | --- | --- |
| 用户输入与协作 | `TurnRequest`、`Delegation`、`CancelToken`、当前策略与已保存的授权标志 | 策略关闭或用户撤销优先。引用、代码块和粘贴区内的指令不能单独开启委派 |
| 子任务权限 | `read_only` 必须是布尔值，`file_scope` 必须是路径集合。写入还要检查角色、父级限制、路径及冲突 | 拒绝把字符串转成布尔值或拆成单个字符作为授权范围 |
| 任务恢复与重排 | `execution.blocker.reason`、`child_ids`、`retry_of` 和已验收的子任务记录 | 交付依赖必须全部满足。旧快照仅兼容已知交付记录格式，无法解释的旧错误不自动重试 |
| 子任务交付 | `TerminalExecution` 收到的进程退出记录与工具错误标志 | 缺失、多条或非零退出码均不通过。自定义 shell 工具须在执行时调用 `record_shell_exit` |
| 补丁与验收 | 复用 `parse_patch`，读取操作中的源路径与移动目标，比较文件版本 | 解析失败时不从残缺补丁头提取变更 |
| 自动审查 | `Invocation` 解析命令参数。直接运行 pytest 时使用临时 JUnit XML，并与源码 AST、导入绑定、候选路径交叉核对 | 不从 stdout 推断修复文件。无法唯一归因、缺失报告、空测试集或仅跳过时阻塞 |
| 自动修复 | 路径组件、文件类型、Python 语法树与审批准入 | 保留敏感内容、受保护文件和绕过行为的拦截。静态检查不能代替进程隔离 |
| 模型与工具适配 | 优先原生工具调用。兼容文本时按 JSON 层级、字符串边界、标签和参数类型解析。流式压缩重试读取服务端数值字段 | 不完整标签和非法参数不生成调用。无有效重试时间时交给通用重试策略 |
| 工具与预览 | HTML 解析器提取 canonical 链接。大仓库的变更预览按 shell 参数分组 | 仍须校验目标 URL。预览只供显示，不能授权写入 |

## 仍需文本解释的边界

- 自然语言请求仍由兼容规则推断。需要确定只读时使用 `/readonly <任务>`。指定角色模型时使用独立的 `model_profile: <名称>` 指令。交接正文不承担授权职责。
- 测试要求通过 `TestDirective` 区分保留、要求运行和明确免测。“不要跳过测试”和“不要删除测试用例”不会取消验收。只有用户明确要求执行时，行内引用的测试命令才作为验收条件。
- JUnit XML 的失败正文仍包含 pytest 格式化的栈帧。只有报告中的文件名、函数位置、断言行和候选模块相互吻合，才能提出自动修复目标。自定义回溯格式或间接导入可能需要人工核实。
- 兼容模型仍可从正文恢复裸 JSON 工具调用，后续工具权限和审批仍然生效。任务快照中的结论只作为恢复线索。
- 普通 shell 命令的参数识别覆盖有限语法。命令被识别为测试与测试已经通过是两个独立判断。

## 剩余正则清单

以下路径均相对 `app/`。新增业务逻辑应优先使用协议字段、解析器和运行时记录。

| 用途 | 文件 | 处数 |
| --- | --- | ---: |
| 引用与词元 | agent/turn_request.py | 2 |
| 修复保护、敏感内容、非 Python 或损坏源码的测试识别 | agent/repair_executor.py | 4 |
| 共享发现过滤、错误标识、Git 转义与对象名 | agent/findings.py、agent/review_runner.py、agent/recovery_git.py、agent/recovery_git_index.py | 5 |
| Markdown 展示、JSON 围栏、终端样式 | util/markdown.py、util/json_extract.py、util/text.py | 18 |
| 工具输出压缩、展示、终端控制码与退出码展示 | tools/rtk_builtin.py、util/tool_display.py、tools/builtin/interactive.py、tools/builtin/shell.py | 17 |
| 脱敏及协作存储过滤 | util/redact.py、storage/collaboration_store.py | 6 |
| Git 差异块与敏感内容 | workspace/git_review.py | 3 |
| 记忆检索、临时内容与可复用信息分类 | memory/relevance.py、memory/__init__.py | 6 |
| 用户指定搜索模式与输出归档标识 | tools/builtin/code_search.py、tools/output_archive.py | 4 |
| 图片与粘贴占位符、配置变量、账号标识 | cli.py、config/loader.py、auth/chatgpt.py | 4 |
| 代理通配符、配额时长、请求标识与工具版本后缀 | models/responses_websocket.py、models/rate_limits.py、models/chatgpt_compaction.py、models/append_prefix.py | 8 |

## 回归验证

[离线 CI](../.github/workflows/offline-tests.yml) 在 macOS 和 Windows 上分别运行权限、委派、验收、自动审查和修复测试，并上传 JUnit 报告。测试会在带空格的临时路径创建虚拟环境，检查仅收集时阻塞和真实运行时通过。Windows 原生写入用例还覆盖目录联接，普通 shell 与 WSL 沙箱仍按原有策略运行。

运行 `python -m pytest -q tests/`。重点用例位于 `tests/unit/test_structured_decisions.py`、`tests/unit/test_plan_patch.py`、`tests/unit/test_review_checks.py` 和 `tests/integration/test_review_repair.py`。
