from dataclasses import replace

import pytest

from app.agent.agent_mailbox import AgentMailbox
from app.agent.cancel import Cancelled, CancelToken
from app.config.schemas import CollaborationConfig


@pytest.mark.parametrize("bad", [
    {"enabled": "false"}, {"max_questions_per_child": True}, {"question_timeout_seconds": 0},
    {"progress_interval_seconds": float("nan")}, {"max_decisions_per_run": 1.5},
])
def test_config(bad):
    with pytest.raises(ValueError):
        CollaborationConfig(**bad)


def test_fifo_and_late_answer():
    now = [0]
    box = AgentMailbox("run", CollaborationConfig(), lambda: now[0])
    q = box.submit("a", "?", "", 4)
    other = box.submit("b", "?", "", 7)
    assert box.wait() and box.claim() == q
    assert not box.resolve(replace(q, run_id="old"), "answer", "wrong")
    assert not box.resolve(replace(q, child_run_id="b"), "answer", "wrong")
    now[0] = 5
    assert box.receive(q, CancelToken()).status == "expired"
    assert not box.resolve(q, "answer", "late")
    assert box.claim() == other
    assert box.resolve(other, "answer", "ok")
    assert not box.resolve(other, "blocked", "duplicate")
    assert box.receive(other, CancelToken()).content == "ok"
    assert not box.wait()


def test_cancel_and_progress():
    box = AgentMailbox("run", CollaborationConfig(), lambda: 0)
    token = CancelToken()
    q = box.submit("a", "?", "", 10)
    token.cancel()
    with pytest.raises(Cancelled):
        box.receive(q, token)
    assert not box.resolve(q, "answer", "late")
    box.report("b", "first")
    assert box.drain(set())[1]["b"] == ("first", 1)
    for i in range(100):
        assert box.report("b", str(i)) == "coalesced"
    assert not box.drain(set())[1]
    assert box.drain({"b"})[1]["b"] == ("99", 100)


@pytest.mark.parametrize("setting", ["collaboration: true", "collaboration: false", ""])
def test_collaboration_switch(tmp_path, monkeypatch, setting):
    from app.config import loader
    monkeypatch.setattr(loader, "CONFIG_DIR", tmp_path)
    (tmp_path / "models.yaml").write_text(f"models: {{test: {{model: demo}}}}\n{setting}")
    config = loader.load_config("test").collaboration
    if setting == "collaboration: true":
        assert config == CollaborationConfig(
            enabled=True, event_wait=True, durable_messages=True,
            peer_messages=True, shared_findings=True, dynamic_plan=True,
        )
    else:
        assert config == CollaborationConfig()


@pytest.mark.parametrize("setting", ['"false"', "1", "null", "{unknown: true}", "{peer_messages: true}"])
def test_invalid_collaboration_settings(tmp_path, monkeypatch, setting):
    from app.config import loader
    monkeypatch.setattr(loader, "CONFIG_DIR", tmp_path)
    (tmp_path / "models.yaml").write_text(f"models: {{test: {{model: demo}}}}\ncollaboration: {setting}")
    with pytest.raises(ValueError, match="collaboration|横向协作"):
        loader.load_config("test")


def test_config_from_yaml(tmp_path, monkeypatch):
    from app.config import loader
    monkeypatch.setattr(loader, "CONFIG_DIR", tmp_path)
    path = tmp_path / "models.yaml"
    path.write_text("models: {test: {model: demo}}\ncollaboration: {enabled: true, max_decisions_per_run: 2}")
    cfg = loader.load_config("test")
    assert cfg.collaboration == CollaborationConfig(enabled=True, max_decisions_per_run=2)
    path.write_text("models: {test: {model: demo}}\ncollaboration: {question_timeout_seconds: -1}")
    with pytest.raises(ValueError):
        loader.load_config("test")
