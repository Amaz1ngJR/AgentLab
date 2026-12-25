import json
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from app.agent.runtime import AgentSession
from app.agent.session_router import SessionRouter
from app.config.loader import _parse_collaboration, use_workspace_root
from app.config.schemas import LLMConfig
from app.models.protocol import ToolCall
from app.storage import Storage
from tests.integration.test_agent_collaboration import Parent, calls
from tests.support.delegation import FakeRouter, registry, response


def config(**overrides):
    raw = dict(enabled=True, durable_messages=True, event_wait=True, dynamic_plan=True,
               tree_budget=dict(enabled=True, max_running=1, reserve_root_rounds=2, reserve_root_tools=2))
    raw.update(overrides)
    return _parse_collaboration(raw)


def intent():
    return dict(reason="独立只读调查", tasks=[dict(key="storage", role="research", instruction="inspect storage"),
                                         dict(key="runtime", role="reviewer", instruction="inspect runtime")])


@pytest.mark.parametrize("patch", [dict(nested_agents=True, dynamic_plan=False),
    dict(nested_agents=True, tree_budget={"enabled": False}), dict(role_routing=True, tree_budget={}),
    dict(role_profiles={"executor": ["https://host"]}), dict(tree_budget={"max_depth": 3}),
    dict(tree_budget={"max_running": True}), dict(tree_budget={"max_model_rounds": 4}),
    dict(tree_budget={"unknown": 1}), dict(tree_budget={"enabled": True}, durable_messages=False)])
def test_invalid_configuration(patch):
    with pytest.raises(ValueError):
        config(**patch)


def test_legacy_boolean_is_not_tree_authorization():
    settings = _parse_collaboration(True)
    assert settings.peer_messages and settings.dynamic_plan
    assert not settings.tree_budget.enabled and not settings.nested_agents and not settings.role_routing


def test_explicit_budget_preserves_coordination_before_fork(tmp_path, monkeypatch):
    from app.tools.registry import ToolExecutionError
    from tests.integration.test_tree_recovery import manager

    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db)
    try:
        monkeypatch.setattr(m.llm, "fork", lambda: pytest.fail("opened an inadmissible child"))
        m.start_collaboration()
        before = m.tree.ledger.available("root")
        with pytest.raises(ToolExecutionError, match="budget_exhausted: rounds"):
            m.spawn("inspect", max_steps=before["rounds"] - 2)
        assert m.tree.ledger.available("root") == before
        assert not m.children
    finally:
        m.finish()
        db.close()


@pytest.mark.parametrize('slots,short', [(1, False), (2, False), (1, True)])
def test_full_tree_parent_answers(tmp_path, slots, short):
    from tests.integration.test_tree_recovery import manager

    db = Storage(tmp_path / 'tree.db')
    db.create_session('s', 'agent', 'model', workspace=str(tmp_path))
    settings = config(tree_budget=dict(enabled=True, max_running=slots, max_total_tokens=120000,
                                       reserve_root_tokens=12000))
    m = manager(tmp_path, db, settings=settings)
    m.llm.fork = lambda: Parent.fork(m.llm)
    try:
        ids = [m.spawn('inspect', max_steps=4, max_tool_calls=3)['child_run_id'] for _ in range(slots)]
        tree = m.tree
        assert tree.active() == slots
        free = tree.ledger.available('root')
        assert all(free.values())
        if short:
            tree.ledger.begin_request('root', 'other', {'tokens': free['tokens'] - 1})
            tree.ledger.freeze('other', 'usage_unknown')
        for _ in ids:
            assert m.wait(ids, 3)['wake_reason'] == 'subagent_question'
            assert m.process_question() == int(not short)
            tree.ledger.assert_conserved()
        deadline = time.monotonic() + 3
        while not all(m.children[sid].done.is_set() for sid in ids) and time.monotonic() < deadline:
            m.pump()
            time.sleep(.005)
        m.pump()
        assert len(m.llm.decision.calls) == m.collaboration.box.stats['decisions'] == (0 if short else slots)
        for sid in ids:
            result = m.children[sid].result
            if short:
                assert 'tokens' in str(result)
            else:
                assert result.status == 'succeeded', result
        tree.ledger.assert_conserved()
    finally:
        m.finish()
        db.close()


@pytest.mark.parametrize('slots,rounds,child_options', [
    (1, 24, {'max_steps': 4}), (2, 24, {'max_steps': 4}),
    (1, 14, {}), (1, 15, {}),
])
def test_direct_tree_coordination(tmp_path, slots, rounds, child_options):
    class Direct(Parent):
        collaboration_config = config(tree_budget=dict(enabled=True, max_running=slots))

        def create_message(self, messages, **kwargs):
            if 'CHILD_FINDING' in str(messages):
                return response('综合 CHILD_FINDING')
            if not self.workers:
                return calls(ToolCall('spawn', 'spawn_agent', {'instruction': '调查', **child_options}))
            for message in messages:
                if isinstance(message.get('content'), list):
                    for block in message['content']:
                        if block.get('tool_use_id') == 'spawn':
                            sid = json.loads(block['content'])['child_run_id']
                            return calls(ToolCall('wait', 'wait_agent', {'ids': [sid], 'timeout': 2}))
            raise AssertionError(messages)

    with use_workspace_root(tmp_path):
        db = Storage(tmp_path / 'session.db')
        model = Direct()
        router = SessionRouter(db, lambda p, sid: AgentSession(model, registry(), orchestrate=False,
                               max_steps=rounds, max_task_steps=8, timeout_seconds=8), {})
        try:
            router.new()
            assert '综合 CHILD_FINDING' in router.current.chat('用多个 agent 调查任务恢复')
            assert len(model.decision.calls) == 1
            assert router.current.last_run_status == 'completed'
            assert router.current.child_records[0]['status'] == 'succeeded'
        finally:
            router.close_all()
            db.close()


class TreeModel(Parent):
    def __init__(self, settings, nested=True, coordinator=True):
        super().__init__()
        self.collaboration_config = settings
        self.plan = dict(version=1, execution=dict(mode="hybrid", max_parallel=1, allow_nested_subagents=nested),
            tasks=[dict(id="T", executor="subagent", content="调查恢复", subagent=dict(id="C", role="research",
                read_only=True, can_delegate=coordinator, instruction="inspect recovery", tools=["read_file"],
                max_steps=9, max_tool_calls=10))])
        self.responses = [response(json.dumps(self.plan)), response("root review")]

    def fork(self):
        if not self.workers and self.collaboration_config.nested_agents:
            request = calls(ToolCall("delegate", "request_subtasks", intent()))
            request.usage.update(input_tokens=10, output_tokens=5)
            worker = FakeRouter([request, response("coordinator done")])
        else:
            read = calls(ToolCall("read", "read_file", {"path": "fixture.txt"}))
            read.usage.update(input_tokens=10, output_tokens=5)
            worker = FakeRouter([read, response(f"evidence-{len(self.workers)}")])
        self.workers.append(worker)
        return worker


@pytest.mark.parametrize("tree", [False, True])
@pytest.mark.parametrize("restriction", ["initial", "steered", "quoted_veto", "control"])
def test_parent_constraints_guard_shared_writer(tmp_path, tree, restriction):
    from app.agent.cancel import CancelToken
    from app.tools.builtin.files import default_tools
    from app.tools.registry import ToolRegistry

    token = CancelToken()
    target = tmp_path / "marker.txt"
    target.write_text("original")
    tools = ToolRegistry()
    for tool in default_tools():
        tools.register(tool)
    goal = "用多个 Agent 调查任务恢复"
    readonly = "只读分析，不要修改文件。"
    if restriction == "initial":
        goal += "。" + readonly
    model = TreeModel(config() if tree else _parse_collaboration(True), False, False)
    model.plan["tasks"][0]["subagent"].update(role="executor", read_only=False,
        file_scope=[target.name], tools=["write_file"], instruction="write marker")
    model.responses[0] = response(json.dumps(model.plan))
    if restriction in {"steered", "quoted_veto"}:
        model.responses.insert(1, response(json.dumps(model.plan)))
        original = model.create_message
        def replan(*args, **kwargs):
            if not model.calls:
                assert token.steer(readonly if restriction == "steered" else
                                   "不要使用 `子 Agent`，请由主助手独自完成")
            return original(*args, **kwargs)
        model.create_message = replan

    def fork():
        write = calls(ToolCall("w", "write_file", {"path": target.name, "content": "changed"}))
        write.usage.update(input_tokens=10, output_tokens=4)
        worker = FakeRouter([write, response("done")])
        model.workers.append(worker)
        return worker

    model.fork = fork
    with use_workspace_root(tmp_path):
        db = Storage(tmp_path / "session.db")
        router = SessionRouter(db, lambda p, sid: AgentSession(model, tools, orchestrate=True,
                               max_steps=24, max_task_steps=12, timeout_seconds=8), {})
        try:
            router.new()
            router.current.chat(goal, cancel=token)
            assert target.read_text() == ("changed" if restriction == "control" else "original")
            assert len(model.workers) == int(restriction == "control")
            if restriction in {"initial", "steered"}:
                assert router.current.last_turn_execution.acceptance.read_only
            assert not token.cancelled
        finally:
            router.close_all()
            db.close()


@pytest.mark.parametrize('tree', [False, True])
@pytest.mark.parametrize('when', ['planning', 'dispatch', 'write', 'clarification', 'control',
                                  'veto', 'veto_write'])
def test_instruction_boundary(tmp_path, monkeypatch, tree, when):
    from app.agent.cancel import CancelToken
    from app.agent.agent_manager import AgentManager

    token = CancelToken()
    reached, release = threading.Event(), threading.Event()
    writes, registered = [], []
    tools = registry()
    model = TreeModel(config() if tree else _parse_collaboration(True), False, False)
    model.plan['tasks'][0]['subagent'].update(role='executor', read_only=False,
        file_scope=['a.py'], tools=['edit_file'], instruction='edit a.py')
    model.responses[0] = response(json.dumps(model.plan))
    if when == 'clarification':
        model.responses.insert(1, response(json.dumps(dict(version=1, tasks=[dict(id='P', content='只读解释', executor='parent')]))))
    if when == 'veto':
        # Even a planner that ignores the new restriction must not launch a worker.
        model.responses.insert(1, response(json.dumps(model.plan)))

    def barrier(point):
        if when == point and not reached.is_set():
            reached.set()
            assert release.wait(5)

    original = model.create_message
    def plan(*args, **kwargs):
        barrier('veto')
        barrier('clarification')
        barrier('planning')
        return original(*args, **kwargs)

    def fork():
        worker = FakeRouter([calls(ToolCall('edit', 'edit_file', {'path': 'a.py'})), response('done')])
        create = worker.create_message
        def edit(*args, **kwargs):
            barrier('veto_write')
            barrier('write')
            return create(*args, **kwargs)
        worker.create_message = edit
        model.workers.append(worker)
        return worker

    spawn = AgentManager.spawn
    def dispatch(self, *args, **kwargs):
        barrier('dispatch')
        result = spawn(self, *args, **kwargs)
        registered.append(result['child_run_id'])
        return result

    execute = tools.execute
    def record(name, *args, **kwargs):
        if name == 'edit_file':
            writes.append(name)
        return execute(name, *args, **kwargs)

    monkeypatch.setattr(tools, 'execute', record)
    monkeypatch.setattr(AgentManager, 'spawn', dispatch)
    model.create_message, model.fork = plan, fork
    def steer():
        if reached.wait(5):
            update = '不要再使用子 Agent，停止执行，等我确认'
            if when == 'clarification':
                update = '补充说明：只读解释即可'
            if when in {'veto', 'veto_write'}:
                update = '不要使用多 Agent，请由主助手独自完成'
            assert token.steer(update)
            release.set()

    with use_workspace_root(tmp_path):
        db = Storage(tmp_path / 'session.db')
        router = SessionRouter(db, lambda p, sid: AgentSession(model, tools, orchestrate=True,
            max_steps=24, max_task_steps=12, timeout_seconds=8), {})
        try:
            router.new()
            thread = threading.Thread(target=steer, daemon=True)
            if when != 'control':
                thread.start()
            answer = router.current.chat('用多个 agent 调查任务恢复并修改 a.py', cancel=token)
            if when != 'control':
                thread.join(6)
                assert release.is_set(), answer
            assert len(registered) == int(when in {'control', 'write', 'veto_write'}), answer
            assert len(writes) == int(when == 'control'), answer
            if when not in {'control', 'write', 'veto_write'}:
                assert not any(w.calls for w in model.workers)
            if when == 'veto':
                assert not token.cancelled and '委派允许: False' in str(model.calls[1])
                assert not model.workers
            if when == 'clarification':
                assert not token.cancelled and '只读解释即可' in str(model.calls[1])
        finally:
            router.close_all()
            db.close()


@pytest.mark.parametrize("mode", ["off", "ledger", "route", "nested"])
def test_tree_modes(tmp_path, mode):
    nested = mode == "nested"
    settings = _parse_collaboration(True) if mode == "off" else config(
        nested_agents=nested, role_routing=mode in {"route", "nested"})
    model = TreeModel(settings, nested, nested)
    with use_workspace_root(tmp_path):
        db = Storage(tmp_path / "session.db")
        delays = []
        save = db.save_delegation_checkpoint

        def measured(*args, **kwargs):
            before = time.perf_counter()
            result = save(*args, **kwargs)
            delays.append((time.perf_counter() - before) * 1000)
            return result

        db.save_delegation_checkpoint = measured
        router = SessionRouter(db, lambda p, sid: AgentSession(model, registry(), orchestrate=True, max_steps=24,
                                max_task_steps=12, timeout_seconds=8), {})
        try:
            sid = router.new()
            start = time.monotonic()
            answer = router.current.chat("用多个 agent 调查任务恢复")
            elapsed = time.monotonic() - start
            tasks = router.current.task_store.all()
            assert tasks and all(t.status == "completed" for t in tasks), (answer, [(t.id,t.error) for t in tasks])
            assert len(model.workers) == (3 if nested else 1), (answer, model.workers, tasks)
            root = db.list_collaboration_runs(sid)[0]["root_run_id"]
            data = db.load_run_tree(sid, root)
            print(mode, "checkpoint_ms", len(delays), round(sum(delays) / len(delays), 3), "max", round(max(delays), 3))
            if mode == "off":
                assert data is None
                print(mode, elapsed, router.current.last_turn_usage)
                return
            _, state = data
            assert not state["inflight"]
            from app.agent.budget_ledger import BudgetLedger
            ledger = BudgetLedger.restore(state["ledger"])
            print(mode, elapsed, ledger.used, ledger.frozen)
            assert ledger.used["rounds"] == len(model.calls) + sum(len(w.calls) for w in model.workers)
            assert len(state["nodes"]) == len(model.workers) + 1
            assert state["peak"] == 1
            assert ledger.used["tokens"] == sum(router.current.last_turn_usage[k] for k in ("input_tokens", "output_tokens"))
            if nested:
                assert sum(n["depth"] == 2 for n in state["nodes"].values()) == 2
                assert "evidence-1" in str(model.workers[0].calls[-1]["messages"])
                assert "evidence-2" in str(model.workers[0].calls[-1]["messages"])
                assert ledger.used["tools"] == 3
            for i, worker in enumerate(model.workers):
                names = {t["name"] for t in worker.calls[0]["tools"]}
                assert ("request_subtasks" in names) == (nested and not i)
                assert not names.intersection({"shell", "edit_file", "spawn_agent", "integrate_agent"})
        finally:
            router.close_all()
            db.close()


@pytest.mark.parametrize("external", [False, True])
def test_route_no_cloud_fallback(tmp_path, monkeypatch, external):
    from app.agent import role_routing
    from tests.integration.test_tree_recovery import manager
    from app.tools.registry import ToolExecutionError

    monkeypatch.delenv("AGENTLAB_ALLOWED_MODEL_PROFILES", raising=False)
    monkeypatch.delenv("AGENTLAB_LOCAL_ONLY", raising=False)
    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db, settings=config(role_routing=True, role_profiles={"research": ["target"]}))
    source = LLMConfig(provider="ollama", model="source", profile_name="root", base_url="http://localhost:11434/v1",
        api_key="fake-credential", auth_token=None, temperature=0.1, top_p=None, context_size=32000,
        timeout_seconds=5, stream=False, max_tokens=512, capabilities=["chat", "tools"])
    m.llm._adapter = SimpleNamespace(_cfg=source)
    m.llm.profile_name = "root"
    m.history.extend([{"type": "reasoning", "encrypted_content": "private-reasoning"},
                      {"type": "compaction", "encrypted_content": "private-prefix"}])
    target = replace(source, profile_name="target", model="other",
                     base_url="https://example.invalid" if external else source.base_url)
    client = FakeRouter([response("independent evidence")])
    client.context_size = 32000
    monkeypatch.setattr(role_routing, "load_config", lambda profile_name: target)
    monkeypatch.setattr(role_routing, "build_model_router", lambda cfg: client)
    try:
        if external:
            with pytest.raises(ToolExecutionError, match="route.rejected"):
                m.spawn("sensitive local finding", max_steps=3, max_tool_calls=2)
            assert not client.calls and not m.children and not m.llm.workers
        else:
            sid = m.spawn("inspect", max_steps=3, max_tool_calls=2)["child_run_id"]
            m.wait([sid], 3)
            assert m.snapshot(sid)["status"] == "succeeded"
            assert len(client.calls) == 1 and "private-" not in str(client.calls)
            assert m.tree.nodes[sid]["actual_profile"] == "target"
        assert "fake-credential" not in str(db.load_run_tree("s", "run"))
    finally:
        m.finish()
        db.close()


def test_branch_cancellation_and_late_usage(tmp_path):
    from tests.integration.test_tree_recovery import manager
    from app.agent.tasks import Task

    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db, settings=config(nested_agents=True))
    m.plan_store.add(Task("T", "inspect", status="in_progress"))
    m.tree.nested = True
    started, release, returned = threading.Event(), threading.Event(), threading.Event()

    class Slow(FakeRouter):
        def create_message(self, messages, **kwargs):
            started.set()
            release.wait(5)
            returned.set()
            return response("must not be published")

    coordinator = m.llm.fork()
    m.llm.fork = iter([coordinator, Slow([])]).__next__
    try:
        sid = m.spawn("inspect", task_id="T", _coordinator=True, max_steps=9, max_tool_calls=10)["child_run_id"]
        until = time.monotonic() + 3
        while not started.is_set() and time.monotonic() < until:
            m.wait([sid], 0.05, consume=False)
        assert started.is_set()
        m.close(sid)
        for child in m.children.values():
            assert child.done.wait(2)
        m.pump()
        release.set()
        assert returned.wait(2)
        until = time.monotonic() + 2
        while m.tree.unknown and time.monotonic() < until:
            m.pump()
            time.sleep(0.005)
        assert not m.tree.inflight and not m.tree.unknown
        assert m.tree.ledger.used["tokens"] == 17
        assert len(m.children) == 2 and len(coordinator.calls) == 1
        assert "must not be published" not in str(m.records())
        assert not m.tree.branches and not m.tree.waiting
    finally:
        release.set()
        m.finish()
        db.close()


@pytest.mark.parametrize("reason", ["role", "path", "duplicate", "parent", "unapproved"])
def test_no_partial_batch_or_forged_permissions(tmp_path, reason):
    from tests.integration.test_tree_recovery import manager
    from app.agent.tasks import Task
    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db, settings=config(nested_agents=True))
    m.plan_store.add(Task("T", "inspect", status="in_progress"))
    m.tree.nested = reason != "unapproved"
    try:
        child = m.llm.fork()
        args = intent()
        leaf = args["tasks"][1]
        if reason == "role":
            leaf["role"] = "executor"
        elif reason == "path":
            leaf["file_scope"] = ["../outside"]
        elif reason == "duplicate":
            leaf["key"] = "storage"
        elif reason == "parent":
            leaf["parent_node_id"] = "root"
        child.responses[0].tool_calls[0].arguments.update(args)
        m.llm.fork = lambda: child
        sid = m.spawn("inspect", task_id="T", _coordinator=True, max_steps=9, max_tool_calls=10)["child_run_id"]
        m.wait([sid], 3)
        assert len(m.tree.nodes) == 2 and len(m.plan_store.all()) == 1
        assert not m.tree.branches and not m.tree.waiting and not m.tree.inflight
        assert not any(row[0] == "batch.reserved" for row in db.conn.execute("SELECT operation FROM budget_entries"))
        assert m.tree.ledger.available("root", final=True)["rounds"] + m.tree.ledger.used["rounds"] == 32
    finally:
        m.finish()
        db.close()


def test_strict_unbounded_adapter_never_sends(tmp_path):
    from app.agent.cancel import Cancelled
    from app.agent.tree_meter import meter_scope
    from app.models.router import call_create_message
    from tests.integration.test_tree_recovery import manager
    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db, settings=config(tree_budget=dict(enabled=True, strict_tokens=True)))
    try:
        m.start_collaboration()
        with meter_scope(m.tree), pytest.raises(Cancelled, match="strict_tokens"):
            call_create_message(m.llm, [], cancel=m.cancel)
        assert not m.llm.calls and not m.tree.ledger.used["tokens"]
    finally:
        m.finish()
        db.close()


def test_leaf_decision_uses_suspended_parent_lease(tmp_path):
    from tests.integration.test_tree_recovery import manager
    from app.agent.tasks import Task
    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db, settings=config(nested_agents=True))
    m.plan_store.add(Task("T", "inspect", status="in_progress"))
    m.tree.nested = True
    coordinator = m.llm.fork()
    question = calls(ToolCall("q", "ask_parent", {"question": "which file?"}))
    question.usage.update(input_tokens=2, output_tokens=2)
    worker = FakeRouter([question, response("checked")])
    decision = FakeRouter([response('{"status":"answer","content":"storage.py"}')])
    m.llm.fork = iter([coordinator, worker, decision, FakeRouter([response("ok")])]).__next__
    try:
        sid = m.spawn("inspect", task_id="T", _coordinator=True, max_steps=10, max_tool_calls=10)["child_run_id"]
        assert m.wait([sid], 3).get("wake_reason") == "subagent_question"
        assert m.process_question() == 1
        m.wait([sid], 4)
        assert m.children[sid].done.is_set() and len(coordinator.calls) == 2
        assert len(decision.calls) == 1 and not decision.calls[0]["tools"]
        assert "storage.py" in str(worker.calls[-1]["messages"])
        assert not m.llm.decision.calls
        assert m.tree.peak == 1
    finally:
        m.finish()
        db.close()


def test_failed_root_verification_stays_undelivered(tmp_path):
    from tests.integration.test_tree_recovery import manager
    from app.tools.builtin.files import default_tools
    from app.tools.builtin.shell import SHELL
    db = Storage(tmp_path / "tree.db")
    db.create_session("s", "agent", "model", workspace=str(tmp_path))
    m = manager(tmp_path, db)
    for tool in [*default_tools(), SHELL]:
        m.tools.register(tool)
    write = calls(ToolCall("w", "write_file", dict(path="fixture.txt", content="not verified")))
    write.usage.update(input_tokens=2, output_tokens=2)
    m.llm.fork = lambda: FakeRouter([write, response("all tests passed")])
    try:
        with use_workspace_root(tmp_path):
            sid = m.spawn("write file", role="executor", file_scope=["fixture.txt"], max_steps=4,
                          max_tool_calls=3)["child_run_id"]
            m.wait([sid], 4)
            assert (tmp_path / "fixture.txt").read_text() == "not verified"
            result = m.integrate(sid, ["exit 1"])
            assert result["status"] == "verification_failed"
            assert m.unresolved() and not m.children[sid].delivery_accepted()
            assert m.tree.ledger.used["tools"] == 2
    finally:
        m.finish()
        db.close()
