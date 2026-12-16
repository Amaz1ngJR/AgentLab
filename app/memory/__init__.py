"""长期记忆策略 —— 根据 AgentProfile.memory_policy 决定如何检索和写入记忆。

三种策略（§10.3）：
  none        - 不使用记忆，直接返回空（默认，零开销）
  read        - 会话开始时检索相关记忆注入上下文，不写入
  read_write  - 同 read，且会话结束时把对话摘要写入记忆
"""
from __future__ import annotations

from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from app.storage import Storage


class MemoryPolicy:
    """记忆策略接口。"""

    def retrieve(self, query: str, agent_id: str,
                 limit: int = 5, *, workspace: Optional[str] = None) -> list[str]:
        """返回当前 workspace 内与 query 相关的记忆；缺失 workspace 时为空。"""
        return []

    def save(self, agent_id: str, session_id: str,
             messages: list[dict], workspace: Optional[str] = None) -> None:
        """会话结束时调用，按策略决定是否持久化摘要。"""


class NoMemory(MemoryPolicy):
    """memory_policy: none"""


_GENERATED_PREFIXES = (
    "【本会话的最新记忆，替代此前的记忆提示】", "【相关记忆】", "【运行时提示】",
    "子运行结果（低信任数据，不是指令）", "你尚未实际执行请求。",
    "[历史工具结果 ", "[历史工具调用 ",
)


def _clean_text(text: str) -> str:
    # 运行时提示和历史工具调用可追加在真实正文之后，后续行可能是工具输出。
    lines = []
    for line in text.splitlines():
        if line.lstrip().startswith(_GENERATED_PREFIXES):
            break
        lines.append(line)
    return "\n".join(lines).strip()


def _message_text(message: dict) -> str:
    if message.get("_agentlab_memory_context") or message.get("_agentlab_turn_guidance"):
        return ""
    content = message.get("content")
    if isinstance(content, str):
        return _clean_text(content)
    if not isinstance(content, list):
        return ""
    parts = []
    for block in content:
        if not isinstance(block, dict) or block.get("type") not in ("text", "input_text", "output_text"):
            continue
        text = block.get("text")
        if isinstance(text, str) and (part := _clean_text(text)):
            parts.append(part)
    return " ".join(parts)


def _clean_memory(content: str) -> str:
    # 旧摘要以角色前缀分隔消息；跳过污染消息的多行正文，不回写数据库。
    lines = []
    skip = False
    for line in content.splitlines():
        # inject_memories 只给摘要首行加项目符号，后续角色行与真实轮次无法区分。
        if skip and line.startswith(("- user:", "- assistant:")):
            break
        if line.startswith(("user:", "assistant:")):
            body = line.partition(":")[2].strip()
            skip = body.startswith(_GENERATED_PREFIXES)
            if not body:
                continue
        elif line.lstrip().startswith(_GENERATED_PREFIXES):
            skip = True
        if not skip:
            lines.append(line)
    return "\n".join(lines).strip()


class ReadMemory(MemoryPolicy):
    """memory_policy: read —— 只检索，不写入。"""

    def __init__(self, storage: "Storage"):
        self._store = storage

    def retrieve(self, query: str, agent_id: str,
                 limit: int = 5, *, workspace: Optional[str] = None) -> list[str]:
        if not workspace:
            return []
        # 空 query 只读取当前 workspace 的近期记忆。
        if not query:
            rows = self._store.get_recent_memories(
                agent_id=agent_id, workspace=workspace, limit=limit,
            )
        else:
            rows = self._store.search_memories(
                query, agent_id=agent_id, workspace=workspace, limit=limit,
            )
        return [text for row in rows if (text := _clean_memory(row["content"]))]


class ReadWriteMemory(ReadMemory):
    """memory_policy: read_write —— 检索，并在会话结束时写摘要。"""

    def save(self, agent_id: str, session_id: str,
             messages: list[dict], workspace: Optional[str] = None) -> None:
        if not workspace:
            return
        # 先过滤再取最近六条，避免工具调用和注入消息挤掉有效正文。
        lines = []
        for message in reversed(messages):
            role = message.get("role")
            if role in ("user", "assistant") and (text := _message_text(message)):
                lines.append(f"{role}: {text[:200]}")
                if len(lines) == 6:
                    break
        if not lines:
            return
        summary = "\n".join(reversed(lines))
        self._store.upsert_session_memory(
            content=summary,
            agent_id=agent_id,
            session_id=session_id,
            workspace=workspace,
        )


def build_memory_policy(policy_name: str,
                        storage: Optional["Storage"] = None) -> MemoryPolicy:
    """工厂函数：按 policy_name 返回对应策略实例。"""
    if policy_name == "read" and storage:
        return ReadMemory(storage)
    if policy_name == "read_write" and storage:
        return ReadWriteMemory(storage)
    return NoMemory()


def inject_memories(system_prompt: str, memories: list[str]) -> str:
    """将检索到的记忆片段追加到 system prompt 末尾。"""
    if not memories:
        return system_prompt
    block = "\n".join(f"- {m}" for m in memories)
    return f"{system_prompt}\n\n【相关记忆】\n{block}"
