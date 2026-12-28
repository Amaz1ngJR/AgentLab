"""Root-owned checkpoints, in the same SQLite transaction as delegated tasks."""
import hashlib
import json
from uuid import uuid4


DDL = (
    """CREATE TABLE IF NOT EXISTS budget_entries(
        session_id TEXT NOT NULL, root_run_id TEXT NOT NULL, seq INTEGER NOT NULL,
        epoch INTEGER NOT NULL, operation_id TEXT NOT NULL, request_id TEXT, operation TEXT NOT NULL,
        delta_json TEXT NOT NULL, previous_digest TEXT NOT NULL, digest TEXT NOT NULL,
        PRIMARY KEY(session_id,root_run_id,seq), UNIQUE(session_id,root_run_id,operation_id))""",
    """CREATE TABLE IF NOT EXISTS budget_leases(
        session_id TEXT NOT NULL, root_run_id TEXT NOT NULL, lease_id TEXT NOT NULL,
        parent_lease TEXT, node_id TEXT NOT NULL, revision INTEGER NOT NULL, state_json TEXT NOT NULL,
        PRIMARY KEY(session_id,root_run_id,lease_id))""",
    """CREATE TABLE IF NOT EXISTS run_tree_nodes(
        session_id TEXT NOT NULL, root_run_id TEXT NOT NULL, node_id TEXT NOT NULL,
        parent_node_id TEXT, depth INTEGER NOT NULL, revision INTEGER NOT NULL, node_json TEXT NOT NULL,
        PRIMARY KEY(session_id,root_run_id,node_id))""",
    """CREATE TABLE IF NOT EXISTS run_tree_heads(
        session_id TEXT NOT NULL, root_run_id TEXT NOT NULL, revision INTEGER NOT NULL,
        digest TEXT NOT NULL, snapshot_json TEXT NOT NULL, PRIMARY KEY(session_id,root_run_id))""",
)


def encode(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":"))


def checksum(*parts):
    return hashlib.sha256(encode(parts).encode()).hexdigest()


def usage_receipt(sid, usage, provider):
    if not isinstance(usage, dict):
        return None
    counts = {k: usage.get(k) for k in ("input_tokens", "output_tokens")}
    if provider == "anthropic":
        for field in ("cache_read_input_tokens", "cache_creation_input_tokens"):
            counts[field] = usage.get(field, 0)
    if any(type(value) is not int or value < 0 for value in counts.values()):
        return None
    return dict(node_id=sid, counts=counts)


def apply_usage(state, ledger, rid, receipt):
    """Apply a normalized receipt to a checkpoint, never to the scheduler."""
    previous = state["receipts"].get(rid)
    if previous is not None:
        if previous == receipt or receipt in state["usage_conflicts"].get(rid, []):
            return None
        state["usage_conflicts"].setdefault(rid, []).append(receipt)
        return "usage.conflict"
    counts = receipt["counts"]
    ledger.settle(rid, dict(rounds=1, tokens=sum(counts.values())))
    for key in state["usage"]:
        state["usage"][key] += counts[key]
    state["unknown"].pop(rid, None)
    state["inflight"].pop(rid, None)
    state["receipts"][rid] = receipt
    return "request.settled"


class RunTreeStore:
    def reconcile_tree_usage(self, session_id, root_run_id, epoch, revision, sid, rid, usage, provider):
        """Closed-tree writer: no collaboration events, tasks, messages or new requests."""
        from app.agent.budget_ledger import BudgetLedger

        receipt = usage_receipt(sid, usage, provider)
        if receipt is None:
            raise ValueError("invalid usage receipt")
        key = (session_id, root_run_id)
        with self._tx() as con:
            # Own the write transaction before reading; don't publish a nested, uncommitted result.
            con.execute("BEGIN IMMEDIATE")
            if self.collaboration_head(*key)["epoch"] != epoch:
                raise ValueError("stale tree owner")
            saved = self.load_run_tree(*key)
            if not saved or saved[0] != revision:
                raise ValueError("stale tree revision")
            state = saved[1]
            if state["nodes"]["root"]["state"] == "running" or state["inflight"]:
                raise ValueError("tree still active")
            if not con.execute("""SELECT 1 FROM budget_entries WHERE session_id=? AND root_run_id=?
                    AND epoch=? AND operation='tree.closed'""", (*key, epoch)).fetchone():
                raise ValueError("missing closed checkpoint")
            previous = state.setdefault("receipts", {}).get(rid)
            owner = previous["node_id"] if previous else state["unknown"].get(rid)
            if not sid or owner != sid or not any(e[:3] == ["begin_request", sid, rid] and e[3]["rounds"] == 1
                                                   for e in state["ledger"]["events"]):
                raise ValueError("unknown request or wrong owner")
            ledger = BudgetLedger.restore(state["ledger"])
            state.setdefault("usage_conflicts", {})
            kind = apply_usage(state, ledger, rid, receipt)
            if kind:
                ledger.assert_conserved()
                state["ledger"] = ledger.snapshot()
                closed = {e[1] for e in state["ledger"]["events"] if e[0] == "close_lease"}
                for lease, projection in state["leases"].items():
                    if lease not in closed:
                        projection["remaining"] = ledger.available(lease)
                revision += 1
                self._save_tree(con, session_id, dict(root=root_run_id, epoch=epoch, revision=revision,
                    operation_id=uuid4().hex, request_id=rid, kind=kind, state=state, plan_revision=state["plan_revision"]))
        return revision, state, ledger

    def _save_tree(self, con, session_id, entry):
        root, epoch, revision = entry["root"], entry["epoch"], entry["revision"]
        key = (session_id, root)
        head = self.collaboration_head(*key)
        if head["epoch"] != epoch or head["plan_revision"] != entry["plan_revision"]:
            raise ValueError("stale tree owner or plan")
        con.execute("INSERT OR IGNORE INTO run_tree_heads VALUES(?,?,0,'','{}')", key)
        last = con.execute("SELECT revision,digest,snapshot_json FROM run_tree_heads WHERE session_id=? AND root_run_id=?",
                           key).fetchone()
        operation = entry["operation_id"]
        state = entry["state"]
        if last[0] == revision and encode(state) == last[2]:
            if con.execute("SELECT 1 FROM budget_entries WHERE session_id=? AND root_run_id=? AND seq=? AND operation_id=?",
                           (*key, revision, operation)).fetchone():
                return
        if revision != last[0] + 1:
            raise ValueError("tree checkpoint conflict")
        # Persist changed keys only, including individual request/lease records.
        previous = json.loads(last[2])
        changes = _diff(previous, state)
        digest = checksum(last[1], revision, epoch, operation, entry["kind"], changes)
        updated = con.execute("""UPDATE run_tree_heads SET revision=?,digest=?,snapshot_json=?
            WHERE session_id=? AND root_run_id=? AND revision=?""", (revision, digest, encode(state), *key, revision - 1))
        if updated.rowcount != 1:
            raise ValueError("concurrent tree checkpoint")
        con.execute("INSERT INTO budget_entries VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (*key, revision, epoch, operation, entry.get("request_id"), entry["kind"], encode(changes), last[1], digest))
        for sid, node in state["nodes"].items():
            parent = node["parent_node_id"]
            con.execute("INSERT OR REPLACE INTO run_tree_nodes VALUES(?,?,?,?,?,?,?)",
                        (*key, sid, parent, node["depth"], revision, encode(node)))
            con.execute("INSERT OR REPLACE INTO budget_leases VALUES(?,?,?,?,?,?,?)",
                        (*key, sid, parent, sid, revision, encode(state["leases"][sid])))

    def load_run_tree(self, session_id, root_run_id):
        key = (session_id, root_run_id)
        with self._runtime_lock:
            head = self._con.execute("SELECT * FROM run_tree_heads WHERE session_id=? AND root_run_id=?", key).fetchone()
            state, digest, seq = {}, "", 0
            for row in self._con.execute("SELECT * FROM budget_entries WHERE session_id=? AND root_run_id=? ORDER BY seq", key):
                seq += 1
                changes = json.loads(row["delta_json"])
                expected = checksum(digest, seq, row["epoch"], row["operation_id"], row["operation"], changes)
                if row["seq"] != seq or row["previous_digest"] != digest or expected != row["digest"]:
                    raise ValueError("invalid budget journal")
                digest = expected
                for path, *values in changes:
                    target = state
                    for part in path[:-1]:
                        target = target[part]
                    if len(values) == 2 and values[0] == "append":
                        target[path[-1]].extend(values[1])
                    elif values:
                        target[path[-1]] = values[0]
                    else:
                        del target[path[-1]]
            if not head and not seq:
                if self._con.execute("SELECT 1 FROM budget_leases WHERE session_id=? AND root_run_id=?", key).fetchone():
                    raise ValueError("missing tree journal")
                return None
            if (not head or head["revision"] != seq or head["digest"] != digest
                    or head["snapshot_json"] != encode(state)):
                raise ValueError("inconsistent tree checkpoint")
            for table, field, column in (("budget_leases", "leases", "state_json"), ("run_tree_nodes", "nodes", "node_json")):
                rows = self._con.execute(f"SELECT * FROM {table} WHERE session_id=? AND root_run_id=?", key).fetchall()
                if len(rows) != len(state[field]) or any(row["revision"] != seq or
                        row[column] != encode(state[field][row["node_id"]]) for row in rows):
                    raise ValueError("inconsistent tree projection")
            return seq, state


def _diff(old, new, path=()):
    changes = []
    for key in old.keys() - new.keys():
        changes.append([(*path, key)])
    for key, value in new.items():
        if key not in old or old[key] != value:
            if isinstance(value, dict) and isinstance(old.get(key), dict):
                changes.extend(_diff(old[key], value, (*path, key)))
            elif key == "events" and isinstance(old.get(key), list) and value[:len(old[key])] == old[key]:
                changes.append([(*path, key), "append", value[len(old[key]):]])
            else:
                changes.append([(*path, key), value])
    return changes
