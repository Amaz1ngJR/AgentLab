from app.agent.findings import Findings


def test_visibility_versions_and_conflicts(tmp_path):
    paths = {key: tmp_path / key for key in ("main", "worktree")}
    for key, path in paths.items():
        path.mkdir()
        (path / "api.py").write_text(key)
    events = []

    def resolve(sid, path):
        if sid == "denied":
            raise ValueError()
        return paths[sid] / path

    def emit(*args):
        events.append(args)
        return len(events)

    index = Findings(emit, resolve)
    for sid, path in paths.items():
        index.register(sid, sid, path)
    index.register("denied", "D", tmp_path)

    def publish(text):
        return index.execute("main", "publish_finding", dict(topic="api", summary=text,
            evidence=[dict(path="api.py", lines=[1, 1])]), 3)

    def query(sid="main", **args):
        return index.execute(sid, "list_findings", args, 3)["findings"]

    first = publish("string")
    assert first["status"] == "current"
    assert not query("denied")
    assert query("worktree")[0]["status"] == "isolated"
    publish("string")
    assert len(query()) == 1 and len(query()[0]["sources"]) == 2
    other = publish("integer")
    assert [i["status"] for i in query()] == ["disputed", "disputed"]
    args = {"finding_id": other["finding_id"]}
    assert index.execute("worktree", "withdraw_finding", args, 3)["status"] == "forbidden"
    index.execute("main", "withdraw_finding", args, 3)
    assert query()[0]["status"] == "current"
    (paths["main"] / "api.py").write_text("changed")
    assert query()[0]["status"] == "stale"
    assert query(status="withdrawn")[0]["summary"] == "integer"
    assert publish("api_key=private")["status"] == "invalid_finding"
    assert all(str(tmp_path) not in str(event) for event in events)
