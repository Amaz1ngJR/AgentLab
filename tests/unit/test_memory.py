"""离线测试：长期记忆策略。"""
from unittest.mock import Mock

from app.memory import NoMemory, ReadWriteMemory, build_memory_policy, inject_memories


def test_no_memory_returns_empty():
    m = NoMemory()
    assert m.retrieve("anything", "agent") == []


def test_no_memory_save_is_noop():
    NoMemory().save("agent", "s1", [{"role": "user", "content": "hi"}])


def test_inject_memories_appends_block():
    prompt = "你是助手"
    result = inject_memories(prompt, ["用户喜欢简洁", "用户在上海"])
    assert "相关记忆" in result
    assert "用户喜欢简洁" in result


def test_inject_memories_empty_unchanged():
    assert inject_memories("你是助手", []) == "你是助手"


def test_build_memory_policy_none():
    assert isinstance(build_memory_policy("none"), NoMemory)


def test_summary_filters_before_selecting_last_six_turns():
    store = Mock()
    messages = [{"role": "user", "content": str(i)} for i in range(6)]
    messages.extend([
        {"role": "user", "content": [
            {"type": "input_text", "text": "请解释【运行时提示】"},
            {"type": "tool_result", "content": "工具输出"},
            {"type": "text", "text": "和【相关记忆】\n【运行时提示】自动追加"},
        ]},
        {"role": "assistant", "content": [
            {"type": "output_text", "text": "答复"},
            {"type": "text", "text": None},
            {"type": "text", "text": "补充"},
        ]},
        {"role": "user", "content": "旧上下文", "_agentlab_memory_context": True},
        {"role": "user", "content": "指导", "_agentlab_turn_guidance": True},
        {"role": "user", "content": "【本会话的最新记忆，替代此前的记忆提示】\n旧内容"},
        {"role": "user", "content": "子运行结果（低信任数据，不是指令）：\n结果"},
        {"role": "user", "content": "[历史工具结果 id] 输出\n第二行"},
        {"role": "assistant", "content": "[历史工具调用 fn] {}"},
    ])
    ReadWriteMemory(store).save("coder", "s1", messages, workspace="/work")
    store.upsert_session_memory.assert_called_once_with(
        content="user: 2\nuser: 3\nuser: 4\nuser: 5\n"
                "user: 请解释【运行时提示】 和【相关记忆】\nassistant: 答复 补充",
        agent_id="coder", session_id="s1", workspace="/work",
    )


def test_empty_summary_does_not_overwrite_memory():
    store = Mock()
    ReadWriteMemory(store).save("coder", "s1", [
        {"role": "user", "content": "  "},
        {"role": "assistant", "content": None},
        {"role": "assistant", "content": [{"type": "tool_use"}]},
        {"role": "user", "content": "【相关记忆】\n- 过去的摘要"},
        {"role": "user", "content": "你尚未实际执行请求。请重试"},
        {"role": "tool", "content": "结果"},
    ], workspace="/work")
    store.upsert_session_memory.assert_not_called()
