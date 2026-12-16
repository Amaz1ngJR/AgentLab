"""Memory policy integration with real, temporary SQLite storage."""
from app.memory import ReadMemory, ReadWriteMemory, build_memory_policy, inject_memories
from app.storage import Storage


def _store(tmp_path):
    return Storage(tmp_path / "test.db")


def test_read_memory_retrieves(tmp_path):
    s = _store(tmp_path)
    s.write_memory("用户喜欢 Python", scope="agent", agent_id="coder", workspace="/workspace")
    m = ReadMemory(s)
    results = m.retrieve("Python", "coder", workspace="/workspace")
    assert any("Python" in r for r in results)


def test_read_memory_does_not_save(tmp_path):
    s = _store(tmp_path)
    m = ReadMemory(s)
    m.save("coder", "s1", [{"role": "user", "content": "hi"}])
    results = s.search_memories("hi", workspace="/workspace")
    assert results == []


def test_read_write_memory_saves_summary(tmp_path):
    s = _store(tmp_path)
    m = ReadWriteMemory(s)
    msgs = [
        {"role": "user", "content": "帮我优化这段代码"},
        {"role": "assistant", "content": "好的，我来看一下"},
    ]
    m.save("coder", "s1", msgs, workspace="/work")
    results = s.search_memories("优化", agent_id="coder", workspace="/work")
    assert len(results) == 1
    assert results[0]["scope"] == "session"


def test_read_memory_rejects_missing_and_other_workspace(tmp_path):
    s = _store(tmp_path)
    s.write_memory("private", scope="agent", agent_id="coder", workspace="/one")
    m = ReadMemory(s)
    assert m.retrieve("private", "coder") == []
    assert m.retrieve("private", "coder", workspace="/two") == []


def test_read_write_memory_updates_same_session_summary(tmp_path):
    s = _store(tmp_path)
    m = ReadWriteMemory(s)
    m.save("coder", "s1", [{"role": "user", "content": "old"}], workspace="/work")
    m.save("coder", "s1", [{"role": "user", "content": "new"}], workspace="/work")
    rows = s.search_memories("", agent_id="coder", workspace="/work")
    assert len(rows) == 1
    assert "new" in rows[0]["content"]


def test_build_memory_policy_read_write(tmp_path):
    s = _store(tmp_path)
    m = build_memory_policy("read_write", s)
    assert isinstance(m, ReadWriteMemory)


def test_three_session_reopens_keep_only_real_turns(tmp_path):
    messages = []
    expected = []
    for i in range(3):
        s = _store(tmp_path)
        memory = ReadWriteMemory(s)
        recent = memory.retrieve("", "coder", workspace="/one")
        if recent:
            messages.append({
                "role": "user", "_agentlab_memory_context": True,
                "content": "【本会话的最新记忆，替代此前的记忆提示】\n"
                           + inject_memories("", recent).lstrip(),
            })
        messages.extend([
            {"role": "user", "content": [{"type": "input_text", "text": f"问题{i}"}]},
            {"role": "assistant", "content": [{"type": "output_text", "text": f"答案{i}"}]},
        ])
        expected.extend([f"user: 问题{i}", f"assistant: 答案{i}"])
        memory.save("coder", "s1", messages, workspace="/one")
        s.close()

        s = _store(tmp_path)
        rows = s.get_recent_memories(agent_id="coder", workspace="/one")
        assert [row["content"] for row in rows] == ["\n".join(expected)]
        assert ReadMemory(s).retrieve("", "coder", workspace="/one") == ["\n".join(expected)]
        assert ReadMemory(s).retrieve("", "coder", workspace="/two") == []
        s.close()


def test_legacy_memory_is_filtered_without_modifying_storage(tmp_path):
    s = _store(tmp_path)
    old = ("user: 【本会话的最新记忆，替代此前的记忆提示】\n【相关记忆】\n- 旧提示\n"
           "assistant:   \nuser: 如何处理【相关记忆】？\n【运行时提示】自动追加\n"
           "user: [历史工具结果 id] 输出\n下一行\nassistant: 正常答复")
    s.write_memory(old, agent_id="coder", workspace="/one")
    s.write_memory("user: 【运行时提示】自动追加\nassistant: ", agent_id="coder", workspace="/one")
    nested = "user: " + inject_memories("", ["user: 旧问题\nassistant: 旧答案"]).lstrip()
    s.write_memory(nested, agent_id="coder", workspace="/one")
    memory = ReadMemory(s)
    expected = ["user: 如何处理【相关记忆】？\nassistant: 正常答复"]
    assert memory.retrieve("", "coder", workspace="/one") == expected
    assert memory.retrieve("正常答复", "coder", workspace="/one") == expected
    assert memory.retrieve("正常答复", "coder", workspace="/two") == []
    assert s.search_memories("旧提示", workspace="/one")[0]["content"] == old
    assert len(s.get_recent_memories(workspace="/one")) == 3
    s.close()
