"""工具注册表 —— 管理 Agent 可以调用的所有能力。

使用场景:
  程序启动时把所有工具注册进来,Agent 循环通过 registry.schemas() 把工具描述
  发给模型,模型决定调哪个,Agent 再通过 registry.execute() 实际执行。

所有内置工具、MCP 工具和后续电脑控制动作都使用 ToolDescriptor。除了模型可见
schema,Descriptor 还携带 risk / target / scope / origin 等安全元数据,供审批和
审计使用。旧代码仍可导入 Tool,它是 ToolDescriptor 的兼容别名。
"""
from __future__ import annotations

import json
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from jsonschema import validators

from app.agent.cancel import Cancelled, CancelToken
from app.util.redact import redact


ApprovalResolver = Callable[[dict[str, Any]], Optional[str]]
AuditRedactor = Callable[[dict[str, Any], str], tuple[str, str]]
ToolAuditSink = Callable[["ToolAuditEvent"], None]
# 并发工具仅缓冲审计；存储/UI 回调仍在调用线程执行。
_deferred_audits: ContextVar[list | None] = ContextVar("deferred_tool_audits", default=None)

TOOL_RISKS = frozenset({
    "read",
    "observe",
    "network",
    "write",
    "browser_control",
    "desktop_control",
    "remote_execute",
    "execute",
    "destructive",
})

# 能力标签只用于决定模型看到哪些工具；ToolRegistry.execute() 始终使用完整注册表。
TOOL_CAPABILITIES = frozenset({
    "inspect",
    "filesystem_read",
    "filesystem_write",
    "code_search",
    "execute",
    "verify",
    "web_search",
    "web_fetch",
    "network",
    "custom",
})

# 未显式覆盖 requires_approval 时按风险决定。read 是本地无副作用读取;
# observe/network 需要按目标确认;其余会改变环境或执行代码,默认逐次审批。
_APPROVAL_REQUIRED_RISKS = TOOL_RISKS - {"read"}

# 只有对外发请求或会打开浏览器的工具按关键词收敛。本地能力(读写、执行、终端、
# MCP)一律常驻:少暴露一个 shell 会让模型改用它唯一看得见的动作工具去开网页,
# 代价远高于多暴露一个本地工具。
_GATED_TOOL_NAMES = frozenset({"web_search", "web_fetch"})
_IMAGE_HINTS = ("图片", "截图", "图像", "渲染", "界面", "image", "screenshot", "render", ".png", ".jpg", ".webp", ".gif")

# 命中即暴露 web_search/web_fetch。刻意不含"文档""搜索""web"——它们在普通写码
# 请求里太常见("搜索这个函数""看下文档""web server"),会把本地任务推上公网。
_WEB_HINTS = (
    "最新", "联网", "上网", "网上", "新闻", "官网", "查一下网上",
    "latest", "news", "changelog", "release notes", "search online",
)

_BROWSER_HINTS = (
    "打开网页", "浏览器", "点击网页", "网页截图", "登录网站", "访问网站",
    "open webpage", "open website", "browser", "click webpage", "website login",
)


class ToolExecutionError(Exception):
    """executor 可抛出的预期工具错误,消息会原样回传给模型。"""


class ProcessFailure(ToolExecutionError):
    """The command itself did not run or did not finish: a timeout, a failed
    spawn, or a dead PTY.

    Every other tool error is actionable feedback for the model (bad path, bad
    arguments, refused scope). A process failure is not something another
    model round can fix, so the executor fails the task instead of looping.
    """


class ToolOutcome(tuple):
    """(output, is_error) plus whether the failure was a process anomaly.

    Stays a 2-tuple, so unpacking, indexing and comparison keep working; only
    the executor reads `fatal` to decide whether the task can continue.
    """

    def __new__(cls, output: str, is_error: bool, *, fatal: bool = False):
        outcome = super().__new__(cls, (output, is_error))
        outcome.fatal = fatal
        return outcome

    @property
    def output(self) -> str:
        return self[0]

    @property
    def is_error(self) -> bool:
        return self[1]


def _clip(text: str, limit: int = 500) -> str:
    return text[:limit] + "…" if len(text) > limit else text


def _json_summary(value: Any) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, default=repr)
    except (TypeError, ValueError):
        text = repr(value)
    return redact(_clip(text))

# 审批结果不能放进模型可控的 args。Runtime 在 ToolRegistry.execute() 调用时
# 传入已批准 action，Registry 用 ContextVar 只在当前 executor 调用期间授予。
_approved_action: ContextVar[Optional[str]] = ContextVar(
    "approved_tool_action",
    default=None,
)
_cancel_token: ContextVar[Optional[CancelToken]] = ContextVar(
    "tool_cancel_token",
    default=None,
)


def is_approval_granted(action: str) -> bool:
    """当前工具执行上下文是否获得了指定审批动作。"""
    return _approved_action.get() == action


def current_cancel_token() -> Optional[CancelToken]:
    """返回当前工具调用的取消令牌，供阻塞型内置工具协作式停止。"""
    return _cancel_token.get()


def delegated_manager(tools: Any) -> Any:
    """读取 registry 上挂的委派/预算管理器；没挂则返回 None。

    `manager` 是可选契约：ToolRegistry 会初始化它，但测试和轻量场景会用不带该
    属性的 stub 顶替 registry。用函数统一读取，既避免各处直接点属性炸 AttributeError，
    也不用再把 `getattr(tools, "manager", None)` 抄 17 遍。
    """
    return getattr(tools, "manager", None)


@dataclass
class ToolAuditEvent:
    """一次工具执行或拒绝的结构化审计事件。"""

    tool_name: str
    risk: str
    target_type: str
    scope: str
    origin: str
    host: Optional[str]
    requires_observation: bool
    approval_action: Optional[str]
    outcome: str
    args_summary: str
    result_summary: str
    is_error: bool
    elapsed_seconds: float


@dataclass
class ToolDescriptor:
    """一个可被模型调用、可审批、可审计的能力描述。

    requires_approval 是兼容覆盖项。设为 None 时根据 risk 使用默认策略;
    旧工具可继续显式传 True/False。approval_resolver 可按参数提高审批要求,
    例如 workspace 外路径返回独立且不可持久化的 action。
    """

    name: str
    description: str
    input_schema: dict[str, Any]
    executor: Callable[[dict[str, Any]], str]
    # 保持旧 Tool 构造器的第 5/6 个位置参数顺序,兼容外部扩展。
    requires_approval: Optional[bool] = None
    approval_resolver: Optional[ApprovalResolver] = None
    risk: str = "read"
    target_type: str = "runtime"
    scope: str = "session"
    origin: str = "builtin"
    host: Optional[str] = None
    requires_observation: bool = False
    audit_redactor: Optional[AuditRedactor] = None
    # 工具能力标签：只影响模型可见集合，不影响 registry 的实际执行查找。
    capabilities: frozenset[str] = field(default_factory=frozenset)
    # 构造期编译一次的 JSON Schema 校验器。schema 是静态的，而校验在每个工具
    # 调用上都会发生(executor 预检 + registry 执行各一次)；每次重建 validator
    # 并对 schema 做 check_schema 是纯浪费(实测 0.52ms/次 vs 0.008ms/次)。
    _validator: Any = field(default=None, init=False, repr=False, compare=False)
    # 明确承诺执行器线程安全且无会话状态副作用；risk=read 本身不构成并发授权。
    parallel_safe: bool = False

    def __post_init__(self) -> None:
        if self.risk not in TOOL_RISKS:
            allowed = ", ".join(sorted(TOOL_RISKS))
            raise ValueError(
                f"unknown tool risk '{self.risk}' for {self.name}; expected one of: {allowed}"
            )
        capabilities = set(self.capabilities)
        if not capabilities:
            if self.name in {"read_file", "read_files", "list_dir"}:
                capabilities.update({"inspect", "filesystem_read"})
            elif self.name == "code_search":
                capabilities.update({"inspect", "code_search", "filesystem_read"})
            elif self.name in {"write_file", "edit_file"}:
                capabilities.update({"filesystem_write"})
            elif self.name == "shell":
                capabilities.update({"execute", "verify"})
            elif self.name == "web_search":
                capabilities.update({"web_search", "network"})
            elif self.name == "web_fetch":
                capabilities.update({"web_fetch", "network"})
            elif self.risk == "read":
                capabilities.add("inspect")
            else:
                capabilities.add("custom")
        unknown = capabilities - TOOL_CAPABILITIES
        if unknown:
            allowed = ", ".join(sorted(TOOL_CAPABILITIES))
            raise ValueError(
                f"unknown tool capability '{sorted(unknown)[0]}' for {self.name}; "
                f"expected one of: {allowed}"
            )
        self.capabilities = frozenset(capabilities)
        self._validator = self._build_validator()

    def _build_validator(self):
        """构造并自检 JSON Schema 校验器；schema 非法时返回 None。

        每个 ToolDescriptor 只做一次。schema 是构造参数,运行期不会变,所以把
        check_schema(编译期自检)挪到这里,不必每次调用工具都重跑一遍。
        """
        try:
            validator_cls = validators.validator_for(self.input_schema)
            validator_cls.check_schema(self.input_schema)
            return validator_cls(self.input_schema)
        except Exception:
            return None

    def validate_arguments(self, args: Any) -> str | None:
        """执行前校验模型参数；不做类型强转，也不补可能改变写入语义的缺省值。"""
        if not isinstance(args, dict):
            return "invalid arguments: expected an object"
        validator = self._validator
        if validator is None:
            return "invalid tool schema: execution refused"
        try:
            error = next(validator.iter_errors(args), None)
        except Exception:
            return "invalid tool schema: execution refused"
        if error is None:
            return None
        path = ".".join(str(part) for part in error.absolute_path) or "$"
        # 不回显 instance/message，避免将密码或大段文件正文带入错误事件。
        return f"invalid arguments at {path}: violates {error.validator}"

    def approval_action(self, args: dict[str, Any]) -> Optional[str]:
        """返回本次调用需要批准的动作名,无需审批则返回 None。"""
        if self.approval_resolver is not None:
            dynamic = self.approval_resolver(args or {})
            if dynamic:
                return dynamic
        needs_approval = (
            self.requires_approval
            if self.requires_approval is not None
            else self.risk in _APPROVAL_REQUIRED_RISKS
        )
        return self.name if needs_approval else None

    def audit_summary(
        self,
        args: dict[str, Any],
        result: str,
    ) -> tuple[str, str]:
        """生成脱敏、有界的参数和结果摘要。"""
        if self.audit_redactor is not None:
            try:
                args_summary, result_summary = self.audit_redactor(args or {}, result)
                return redact(_clip(str(args_summary))), redact(_clip(str(result_summary)))
            except Exception:
                # 审计回调不能影响工具主流程,失败时退回通用脱敏摘要。
                pass
        return _json_summary(args or {}), redact(_clip(str(result)))

    def to_schema(self) -> dict[str, Any]:
        """生成发给模型的工具描述字典(Anthropic 原生格式)。"""
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }


Tool = ToolDescriptor


class ToolRegistry:
    """工具注册表,存储所有已注册的工具并提供统一的执行入口。

    使用场景:
      1. 启动时调用 register() 把工具加进来
      2. 把 schemas() 的结果发给模型,让模型知道有哪些工具可用
      3. 模型返回工具调用请求后,调用 execute() 实际运行
    """

    def __init__(self, audit_sink: Optional[ToolAuditSink] = None, *, max_parallel_tools: int = 4) -> None:
        self.max_parallel_tools = max(1, min(16, max_parallel_tools))
        # 用字典存储,key 是工具名,方便按名称 O(1) 查找
        self._tools: dict[str, ToolDescriptor] = {}
        self._audit_sink = audit_sink
        # 本会话已被模型调用过的工具。动态暴露必须对它们单调:历史里已有 tool_use。
        self._used_tools: set[str] = set()
        # 委派/预算管理器。registry 自身不关心它做什么，只是执行器、编排器和
        # 运行时都要按需取用；显式声明成成员后，上层不必再反复 getattr 探测
        # （原先三处共写了 17 次 `getattr(tools, "manager", None)`）。
        # 注意这仍是**可选**契约：测试会用不带该属性的轻量 stub 顶替 registry，
        # 所以上层一律通过下面的 delegated_manager() 读取，不要直接点属性。
        self.manager: Any = None

    def register(self, tool: ToolDescriptor) -> None:
        """注册一个工具。同名工具会覆盖旧的。"""
        self._tools[tool.name] = tool

    def get(self, name: str) -> ToolDescriptor | None:
        """按名称查找工具。未注册时返回 None。"""
        return self._tools.get(name)

    def all(self) -> list[ToolDescriptor]:
        """返回所有已注册的工具列表。"""
        return list(self._tools.values())

    def schemas(
        self,
        *,
        capabilities: Iterable[str] | None = None,
        include: Iterable[str] | None = None,
        exclude: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """返回当前上下文需要暴露给模型的工具 Schema。

        默认保持旧行为返回全部工具；传入 capabilities/include/exclude 后只筛选
        模型可见集合，execute() 仍可查找完整注册表，避免动态暴露破坏历史调用。
        """
        selected = list(self._tools.values())
        if capabilities is not None:
            wanted = set(capabilities)
            selected = [tool for tool in selected if tool.capabilities & wanted]
        if include is not None:
            names = set(include)
            selected = [tool for tool in selected if tool.name in names]
        if exclude is not None:
            names = set(exclude)
            selected = [tool for tool in selected if tool.name not in names]
        return [tool.to_schema() for tool in selected]

    def schemas_for_task(
        self,
        task: str,
        *,
        mode: str = "direct",
        include: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按任务文本选择工具集合，按需提供浏览器、联网和图像工具。

        mode 保留给调用方标注阶段，当前不再用它增删本地工具——任务文本无法可靠
        预测模型中途需要什么(问"看下当前改动"也要 shell 跑 git diff)。
        """
        text = (task or "").lower()
        # 本地命令工具常驻，包括会话启动和后续输入。
        selected = {
            tool.name for tool in self._tools.values()
            if tool.name not in _GATED_TOOL_NAMES
            and tool.name != "view_image" and tool.target_type != "browser"
        }
        if any(word in text for word in _WEB_HINTS):
            selected.update(_GATED_TOOL_NAMES)
        if any(word in text for word in _BROWSER_HINTS):
            selected.update(
                tool.name for tool in self._tools.values()
                if tool.target_type == "browser"
            )
        # 已经调用过的工具必须继续可见：历史里留着它的 tool_use，中途从 tools
        # 数组消失会让后续每轮请求都带着模型无法解释的调用记录。
        selected.update(self._used_tools)
        if include is not None:
            selected.update(include)
        if any(word in text for word in _IMAGE_HINTS):
            selected.add("view_image")
        return self.schemas(include=selected)

    def schemas_for_stage(
        self,
        stage: str,
        *,
        task: str = "",
        include: Iterable[str] | None = None,
    ) -> list[dict[str, Any]]:
        """按执行阶段选择工具；阶段规则优先于模糊任务关键词。"""
        normalized = (stage or "direct").lower()
        stage_tools = {
            "inspect": {"read_file", "read_files", "read_tool_output", "list_dir", "code_search"},
            "analysis": {"read_file", "read_files", "read_tool_output", "list_dir", "code_search"},
            "plan": set(),
            "direct": None,
            "task": None,
            "loop": None,
            "verify": {"shell", "read_file", "read_tool_output", "code_search"},
        }
        selected = stage_tools.get(normalized)
        if selected is None:
            return self.schemas_for_task(task, mode=normalized, include=include)
        # 空集合是"这个阶段刻意不给工具"(如 plan),不要被 sticky 集合破坏。
        if selected:
            selected = set(selected) | self._used_tools
        else:
            selected = set(selected)
        if include is not None:
            selected |= set(include)
        return self.schemas(include=selected)

    def schema_names(self, *, capabilities: Iterable[str] | None = None) -> tuple[str, ...]:
        """返回模型当前可见工具名称，便于事件和调试记录。"""
        selected = self.schemas(capabilities=capabilities)
        return tuple(str(item["name"]) for item in selected)

    def record_denied(
        self,
        name: str,
        args: dict[str, Any],
        *,
        approval_action: Optional[str],
    ) -> None:
        """记录上层 ApprovalPolicy 拒绝的调用。"""
        tool = self._tools.get(name)
        if tool is None:
            return
        # 模型已经发出过这次 tool_use，后续轮次必须继续看见这个工具。
        self._used_tools.add(tool.name)
        self._emit_audit(
            tool,
            args,
            "User denied execution",
            approval_action=approval_action,
            outcome="denied",
            is_error=False,
            elapsed_seconds=0.0,
        )

    def _emit_audit(
        self,
        tool: ToolDescriptor,
        args: dict[str, Any],
        result: str,
        *,
        approval_action: Optional[str],
        outcome: str,
        is_error: bool,
        elapsed_seconds: float,
    ) -> None:
        if self._audit_sink is None:
            return
        args_summary, result_summary = tool.audit_summary(args, result)
        event = ToolAuditEvent(
            tool_name=tool.name,
            risk=tool.risk,
            target_type=tool.target_type,
            scope=tool.scope,
            origin=tool.origin,
            host=tool.host,
            requires_observation=tool.requires_observation,
            approval_action=approval_action,
            outcome=outcome,
            args_summary=args_summary,
            result_summary=result_summary,
            is_error=is_error,
            elapsed_seconds=elapsed_seconds,
        )
        deferred = _deferred_audits.get()
        if deferred is not None:
            deferred.append((self._audit_sink, event))
            return
        try:
            self._audit_sink(event)
        except Exception:
            # 审计存储故障不能把已经完成的用户操作变成工具失败。
            pass

    def parallel_capacity(self) -> int:
        return self.max_parallel_tools

    def prepare_parallel(self, name: str, args: dict, *, cancel=None):
        """主线程预检；自定义 execute 的 registry 必须自行实现此协议。"""
        if type(self).execute is not ToolRegistry.execute:
            return None
        return lambda: self.execute(name, args, cancel=cancel)

    def execute(
        self,
        name: str,
        args: dict[str, Any],
        *,
        approved_action: Optional[str] = None,
        cancel: Optional[CancelToken] = None,
    ) -> ToolOutcome:
        """执行指定工具,返回 (结果文本, 是否出错) 及失败类别。

        出错时不抛异常,而是把错误信息作为结果文本返回给模型,
        让模型看到错误后自行决定下一步(重试、换方案或告知用户)。
        返回值仍是可解包的二元组;`fatal` 标出超时/进程异常这类无法靠
        再来一轮模型调用解决的失败。

        approved_action 只能由 Runtime/Executor 在 ApprovalPolicy 放行后传入。
        Registry 会再次核对工具本次实际需要的动作，阻止绕过上层审批直接执行。
        """
        started = time.monotonic()
        tool = self._tools.get(name)
        if tool is None:
            return ToolOutcome(f"unknown tool: {name}", True)
        # 记在审批之前:即使这次被拦下,历史里也已经有了对应的 tool_use。
        self._used_tools.add(tool.name)
        validation_error = tool.validate_arguments(args)
        if validation_error is not None:
            self._emit_audit(
                tool, args if isinstance(args, dict) else {}, validation_error,
                approval_action=None, outcome="invalid_arguments", is_error=True,
                elapsed_seconds=time.monotonic() - started,
            )
            return ToolOutcome(validation_error, True)
        required_action = tool.approval_action(args)
        if required_action is not None and approved_action != required_action:
            result = f"approval required: {required_action}"
            self._emit_audit(
                tool,
                args or {},
                result,
                approval_action=required_action,
                outcome="approval_required",
                is_error=True,
                elapsed_seconds=time.monotonic() - started,
            )
            return ToolOutcome(result, True)

        if cancel is not None:
            cancel.raise_if_cancelled()
        approval_token = _approved_action.set(approved_action)
        cancel_context = _cancel_token.set(cancel)
        fatal = False
        try:
            # These builtins only read external data. A blocked DNS/HTTP request
            # must not hold up turn cancellation; writes still finish cooperatively.
            if (
                cancel is not None and tool.origin == "builtin"
                and tool.risk in {"read", "observe", "network"}
                and name in {"web_search", "web_fetch", "code_search", "read_file", "read_files", "list_dir"}
            ):
                import copy
                from app.agent.cancel import run_read_only_cancellable
                snapshot = copy.deepcopy(args or {})
                result = run_read_only_cancellable(lambda: tool.executor(snapshot), cancel)
            else:
                result = tool.executor(args or {})
            if cancel is not None:
                cancel.raise_if_cancelled()
            is_error = False
        except Cancelled:
            self._emit_audit(
                tool, args or {}, "Execution interrupted",
                approval_action=required_action, outcome="cancelled", is_error=False,
                elapsed_seconds=time.monotonic() - started,
            )
            raise
        except ToolExecutionError as exc:
            result = str(exc)
            is_error = True
            fatal = isinstance(exc, ProcessFailure)
        except Exception as exc:
            result = f"{type(exc).__name__}: {exc}"
            is_error = True
        finally:
            _cancel_token.reset(cancel_context)
            _approved_action.reset(approval_token)
        self._emit_audit(
            tool,
            args or {},
            result,
            approval_action=required_action,
            outcome="error" if is_error else "completed",
            is_error=is_error,
            elapsed_seconds=time.monotonic() - started,
        )
        return ToolOutcome(result, is_error, fatal=fatal)
