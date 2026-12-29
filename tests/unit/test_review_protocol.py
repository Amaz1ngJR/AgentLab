"""Offline contract tests for review coverage and cross-round identity (T04/T05)."""
import json
from types import SimpleNamespace

import pytest

from app.agent.review_protocol import blockers, reconcile, review


def _chunk(cid="h1", path="x.py", n=1, width=1):
    text = f"@@ -4,1 +4,{n} @@\n-old\n" + "".join(f"+{i}:{'x' * width}\n" for i in range(n))
    return SimpleNamespace(chunk_id=cid, path=path, text=text, old_start=4, old_count=1,
                           new_start=4, new_count=n)


def _candidate(*chunks, gaps=()):
    return SimpleNamespace(chunks=chunks, paths=tuple(dict.fromkeys(c.path for c in chunks)), gaps=gaps)


def _finding(**changes):
    item = dict(severity="P1", category="logic", path="x.py", side="new", line_start=4, line_end=4,
                symbol="parse", title="bad return", trigger="empty input", evidence="returns None",
                impact="caller crashes", suggestion="return an empty list")
    return {**item, **changes}


def _check(item, verdict="resolved"):
    return dict(finding_id=item["finding_id"], verdict=verdict, evidence="checked current source",
                path=item["path"], line_start=4, line_end=4)


def _reply(chunks=(), checks=()):
    return json.dumps(dict(schema_version=1, chunks=[dict(chunk_id=cid, findings=items)
                                                    for cid, items in chunks], rechecks=checks))


def _batch(prompt):
    return json.loads(prompt.rsplit("\n", 1)[1])


def _clean(prompt):
    return _reply([(c["chunk_id"], []) for c in _batch(prompt)["chunks"]])


def _history(*items):
    return reconcile([], dict(findings=list(items), rechecks=[]), 1)


def test_no_changes_and_snapshot_gaps():
    def unexpected(_):
        pytest.fail("no model request expected")

    assert review(_candidate(), [], "", unexpected) == dict(findings=[], rechecks=[], covered=[], gaps=[])
    result = review(_candidate(_chunk(), gaps=("binary",)), [], "", _clean)
    assert result["covered"] == ["h1"] and result["gaps"] == ["binary"]


@pytest.mark.parametrize("bad", [
    "", "I cannot review that", "[]", "{}{}", '{"schema_version":1,' + _reply()[1:],
    _reply(), _reply([("h1", []), ("h1", [])]), _reply([("other", [])]),
    _reply([("h1", [])]).replace('"schema_version": 1', '"schema_version": true'),
    _reply([("h1", [])]).replace('"rechecks": []', '"rechecks": [], "approved": true'),
    *[_reply([("h1", [_finding(**changes)])]) for changes in (
        dict(path="else.py"), dict(side="both"), dict(line_start=True), dict(line_end=5),
        dict(line_start=3), dict(line_start=5), dict(severity="P4"), dict(evidence=" "),
        dict(trigger="x" * 2049), dict(title=[]), dict(state="resolved"), dict(attribution="none"),
    )],
], ids=lambda value: value[:18])
def test_invalid_reply_retried_only_once(bad):
    calls = []

    def ask(prompt):
        calls.append(prompt)
        return bad

    report = review(_candidate(_chunk()), [], "goal", ask)
    assert len(calls) == 2 and calls[1].endswith(calls[0]) and calls[0] != calls[1]
    assert report["gaps"] and not report["covered"] and not report["findings"]


def test_retry_succeeds_and_old_side_is_checked():
    candidate = _candidate(_chunk(n=0))
    replies = iter([_reply([("h1", [_finding()])]), _reply([("h1", [_finding(side="old")])])])
    report = review(candidate, [], "", lambda _: next(replies))
    assert report["covered"] == ["h1"] and not report["gaps"]
    assert report["findings"][0]["side"] == "old"


def test_transport_error_does_not_retry():
    calls = []

    def ask(prompt):
        calls.append(prompt)
        raise ValueError("cancelled")

    with pytest.raises(ValueError, match="cancelled"):
        review(_candidate(_chunk()), [], "", ask)
    assert len(calls) == 1


def test_no_evidence_cannot_close_disappeared_issue():
    history = _history(_finding())
    report = review(_candidate(), history, "", pytest.fail)
    assert report["gaps"] and not report["rechecks"]
    assert blockers(reconcile(history, report, 2), "P1")


def test_recheck_requires_real_deletion_and_skips_resolved():
    prior = _chunk()
    prior.text = "@@ -4,1 +4,1 @@\n-before\n+old\n"
    report = review(_candidate(prior), [], "", lambda _: _reply([("h1", [_finding()])]))
    history = reconcile([], report, 1)
    history.append(_history(_finding(trigger="negative input"))[0])
    history[1]["state"] = "resolved"
    check = dict(finding_id=history[0]["finding_id"], verdict="resolved", evidence="verified revert",
                 deletion="the new branch was removed")

    def ask(prompt):
        data = _batch(prompt)
        assert data["chunks"][0]["text"].endswith("-old\n")
        assert [item["finding_id"] for item in data["rechecks"]] == [check["finding_id"]]
        return _reply([("h1", [])], [check])

    deletion = _chunk(n=0)
    report = review(_candidate(deletion), history, "", ask, repair_chunks=[deletion])
    assert report["rechecks"] == [check] and not report["gaps"]
    assert not blockers(reconcile(history, report, 2), "P1")


def test_recheck_travels_with_repair_hunk_in_multi_batch_review():
    prior = _chunk()
    prior.text = "@@ -4,1 +4,1 @@\n-before\n+old\n"
    history = reconcile([], review(_candidate(prior), [], "", lambda _: _reply([("h1", [_finding()])])), 1)
    change = _chunk("repair")
    seen = []

    def ask(prompt):
        batch = _batch(prompt)
        seen.append(batch)
        if batch["rechecks"]:
            assert "repair" in [c["chunk_id"] for c in batch["chunks"]]
        return _reply([(c["chunk_id"], []) for c in batch["chunks"]],
                      [_check(f) for f in batch["rechecks"]])

    report = review(_candidate(_chunk("large", "other.py", 25, 110), change), history, "", ask,
                    max_chars=2200, repair_chunks=[change])
    assert len(seen) > 1 and not report["gaps"] and len(report["rechecks"]) == 1
    assert not blockers(reconcile(history, report, 2), "P1")


def test_recheck_set_and_fields_are_strict():
    history = _history(_finding())
    check = _check(history[0])
    for bad in ([], [check, check], [dict(check, verdict="ok")], [dict(check, path="other.py")],
                [dict(check, line_end=10)], [dict(check, deletion="also gone")], [dict(check, evidence="")],
                [dict(check, finding_id="spoof")], [{k: v for k, v in check.items() if k != "path"}]):
        report = review(_candidate(_chunk()), history, "", lambda _: _reply([("h1", [])], bad))
        assert report["gaps"] and not report["rechecks"]
        assert blockers(reconcile(history, report, 2), "P1")


def test_slices_preserve_line_numbers_overlap_and_require_all_acknowledgements():
    candidate = _candidate(_chunk(n=30, width=100))
    parts = []

    def ask(prompt):
        assert len(prompt) <= 1800
        part, = _batch(prompt)["chunks"]
        parts.append(part)
        return _clean(prompt)

    report = review(candidate, [], "goal", ask, max_chars=1800)
    assert report["covered"] == ["h1"] and not report["gaps"] and 1 < len(parts) <= 8
    assert parts[0]["new_start"] == 4 and parts[-1]["new_start"] + parts[-1]["new_count"] == 34
    for left, right in zip(parts, parts[1:]):
        assert left["new_start"] + left["new_count"] - 1 == right["new_start"]
        assert left["text"].splitlines()[-1] == right["text"].splitlines()[1]

    def miss_one(prompt):
        part = _batch(prompt)["chunks"][0]
        return "" if part == parts[1] else _clean(prompt)

    report = review(candidate, [], "goal", miss_one, max_chars=1800)
    assert not report["covered"] and report["gaps"]


def test_batch_limit_retains_only_complete_chunks():
    seen = []

    def ask(prompt):
        seen.append(prompt)
        assert len(prompt) <= 1800
        return _clean(prompt)

    candidate = _candidate(_chunk(), _chunk("long", width=30000))
    report = review(candidate, [], "", ask, max_chars=1800)
    assert len(seen) == 8 and report["covered"] == ["h1"] and "long" in str(report["gaps"])
    report = review(candidate, [], "", pytest.fail, max_chars=50)
    assert report["gaps"] and not report["covered"]


def test_file_limit():
    candidate = _candidate(*[_chunk(str(i), f"{i}.py") for i in range(51)])
    report = review(candidate, [], "", _clean)
    assert len(report["covered"]) == 50 and "50.py" in str(report["gaps"])


def test_move_downgrade_new_blocker_and_recurrence():
    history = _history(_finding())
    original = history[0]
    original["fix_count"] = 2
    moved = _finding(title="changed", severity="P3", line_start=9, line_end=9)
    check = dict(_check(original, "persists"), line_start=9, line_end=9)
    other = _finding(trigger="negative input")
    updated = reconcile(history, dict(findings=[moved, other], rechecks=[check]), 2)
    assert len(blockers(updated, "P1")) == 2
    assert updated[0]["finding_id"] == original["finding_id"] != updated[1]["finding_id"]
    assert updated[0]["severity"] == "P1" and updated[0]["line_start"] == 9
    assert original["line_start"] == 4 and original["last_round"] == 1
    closed = reconcile(updated, dict(findings=[], rechecks=[_check(f) for f in updated]), 3)
    assert not blockers(closed, "P2")
    reopened = reconcile(closed, dict(findings=[moved], rechecks=[]), 4)
    issue, = blockers(reopened, "P1")
    assert issue["finding_id"] == original["finding_id"] and issue["state"] == "reopened"
    assert issue["fix_count"] == 2 and issue["first_round"] == 1 and issue["last_round"] == 4


def test_only_explicit_complete_uncontested_recheck_can_close():
    history = _history(_finding())
    check = _check(history[0])
    for report in (dict(findings=[], rechecks=[]), dict(findings=[], rechecks=[check], verified=False),
                   dict(findings=[], rechecks=[check], gaps=["timeout"])):
        assert blockers(reconcile(history, report, 2), "P1")
    for report in (dict(findings=[_finding()], rechecks=[check]),
                   dict(findings=[], rechecks=[dict(check, verdict="uncertain")])):
        issue, = blockers(reconcile(history, report, 2), "P1")
        assert issue["state"] == "needs_human"


def test_host_rename_and_statement_anchor_not_title_determine_identity():
    history = _history(_finding(anchor="first"))
    report = dict(findings=[_finding(path="y.py", anchor="first"), _finding(path="y.py", anchor="second")],
                  renames={"x.py": "y.py"}, rechecks=[])
    a, b = reconcile(history, report, 2)
    assert a["finding_id"] == history[0]["finding_id"] != b["finding_id"]
    assert a["path"] == "y.py"


def test_threshold_and_causal_scope():
    history = _history(*[_finding(severity=s, trigger=s) for s in ("P0", "P1", "P2", "P3")],
                       _finding(attribution="preexisting"), _finding(trigger="maybe", attribution="uncertain"))
    assert [f["severity"] for f in blockers(history, "P0")] == ["P0"]
    assert len(blockers(history, "P1")) == 3 and len(blockers(history, "P2")) == 4
    assert history[-1]["state"] == "needs_human"
    with pytest.raises(ValueError):
        blockers(history, "P3")
