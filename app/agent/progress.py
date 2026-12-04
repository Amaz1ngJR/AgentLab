"""User-visible progress, separate from answers and evidence."""
from app.agent.tasks import Task
from app.tools.registry import Tool
from app.util.redact import redact


PROGRESS_TOOL = Tool(
    name="report_progress",
    description=(
        "向用户说明接下来要做什么、为什么。不执行操作，也不代表任务完成。"
        "多步骤修复、排查或验证：首批操作前说明调查方向；拿到新证据并决定下一步时说明依据。"
        "与下一批实际工具调用一起发出，不要为进度单独等待一轮。"
        "简单问答、单次查询和重复操作不播报。不输出内部思考、原始日志、敏感信息或未验证的完成声明。"
    ),
    input_schema={
        "type": "object",
        "properties": {
            "next_step": {"type": "string", "minLength": 1, "maxLength": 120},
            "reason": {"type": "string", "minLength": 1, "maxLength": 160},
        },
        "required": ["next_step", "reason"],
        "additionalProperties": False,
    },
    executor=lambda _: "进度已记录。",
)


def progress_line(value: str, limit: int = 160) -> str:
    # Remove control characters before writing model text to a terminal.
    plain = "".join(char if char.isprintable() else " " for char in value)
    result = redact(" ".join(plain.split()))
    return result if len(result) <= limit else result[:limit - 1] + "…"


def progress_text(args: dict) -> str:
    step, reason = progress_line(args["next_step"]), progress_line(args["reason"])
    return f"{step} — {reason}" if step and reason else ""


def describe_plan_change(before: list[Task], after: list[Task], reason: str = "") -> str:
    old = {task.id: task.content for task in before}
    new = {task.id: task.content for task in after}
    if list(old.items()) == list(new.items()) or (not old and len(new) < 2):
        return ""  # Routine status updates stay in the task panel.
    changed = [progress_line(content, 72) for task_id, content in new.items() if old.get(task_id) != content]
    details = ["；".join(changed[:3])] if changed else []
    if len(changed) > 3:
        details.append(f"另有 {len(changed) - 3} 项")
    if removed := len(old.keys() - new.keys()):
        details.append(f"移除 {removed} 项")
    title = "拆分任务" if not old else "调整计划"
    text = f"{title}：{'；'.join(details) or '调整执行顺序'}"
    return f"{text} — {reason}" if (reason := progress_line(reason)) else text
