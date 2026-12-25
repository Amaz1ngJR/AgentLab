"""Run-local evidence. A match is a reading hint, never an acceptance receipt."""
import hashlib
import json
import re
from pathlib import Path
from uuid import NAMESPACE_URL, uuid4, uuid5

from app.util.redact import redact


def _safe(text):
    return (text == redact(text) and not re.search(
        r'://|(?:^|[\s=:])(?:/|~[/\\]|[A-Za-z]:\\)|```|(?:password|token|secret|api.key)\s*[:=]|<think>', text, re.I))


def _fingerprint(path, lines=None):
    if not path.is_file() or path.stat().st_size > 8_000_000:
        raise ValueError("invalid evidence file")
    with path.open("rb") as src:
        data = src.read(8_000_001)
    if len(data) > 8_000_000 or (lines and not 1 <= lines[0] <= lines[1] <= len(data.splitlines())):
        raise ValueError("invalid evidence range")
    return hashlib.sha256(data).hexdigest()


class Findings:
    def __init__(self, emit, resolve):
        self.emit, self.resolve = emit, resolve
        self.members = {}
        self.items = {}

    def register(self, sid, task_id, workspace):
        key = hashlib.sha256(str(workspace.resolve()).encode()).hexdigest()
        self.members[sid] = task_id, key

    def restore(self, sid, mid, kind, payload, seq, task_id):
        if kind == "finding.published":
            self.items[mid] = dict(payload, finding_id=mid, attempt_id=sid, task_id=task_id, seq=seq)
        elif mid in self.items:
            self.items[mid]["status"] = payload["status"]

    def _change(self, item, status):
        if item["status"] in {status, "withdrawn"}:
            return
        kind = "finding.withdrawn" if status == "withdrawn" else "finding.invalidated"
        self.emit(item["attempt_id"], item["finding_id"], kind, {"status": status})
        item["status"] = status

    def supersede(self, sid):
        for item in self.items.values():
            if item["attempt_id"] == sid:
                self._change(item, "stale")

    def execute(self, sid, name, args, revision, *, call_id=None):
        if sid not in self.members:
            return {"status": "forbidden"}
        if name == "list_findings":
            return self._list(sid, args)
        if name == "withdraw_finding":
            item = self.items.get(args["finding_id"])
            if not item or item["attempt_id"] != sid:
                return {"status": "forbidden"}
            self._change(item, "withdrawn")
            return {"status": "withdrawn"}
        if name != "publish_finding" or not all(_safe(args[k]) for k in ("topic", "summary")):
            return {"status": "invalid_finding"}
        mid = "finding_" + (uuid5(NAMESPACE_URL, f"{sid}:{call_id}") if call_id else uuid4()).hex
        if mid in self.items:
            return {"finding_id": mid, "status": self.items[mid]["status"]}
        task_id, workspace = self.members[sid]
        evidence = []
        try:
            for ref in args.get("evidence", []):
                path = Path(ref["path"])
                if (path.is_absolute() or ".." in path.parts or not _safe(str(path)) or
                        not _safe(ref.get("symbol", "")) or set(ref) - {"path", "symbol", "lines"}):
                    raise ValueError("invalid reference")
                fingerprint = _fingerprint(self.resolve(sid, str(path)), ref.get("lines"))
                evidence.append(dict(ref, path=str(path), fingerprint=fingerprint))
        except (OSError, ValueError, IndexError):
            return {"status": "invalid_evidence"}
        payload = dict(topic=args["topic"], summary_text=args["summary"], evidence=evidence,
                       revision=revision, workspace_id=workspace, status="current" if evidence else "unverified")
        seq = self.emit(sid, mid, "finding.published", payload)
        self.restore(sid, mid, "finding.published", payload, seq, task_id)
        return {"finding_id": mid, "status": payload["status"]}

    def _visible_status(self, sid, item):
        matches = True
        for ref in item["evidence"]:
            try:
                file = self.resolve(sid, ref["path"])
                matches &= _fingerprint(file) == ref["fingerprint"]
            except (OSError, ValueError):
                return None  # Do not reveal even the existence of an unreadable source.
        if item["status"] != "current":
            return item["status"]
        if not matches:
            if self.members[sid][1] != item["workspace_id"]:
                return "isolated"
            self._change(item, "stale")
        return item["status"]

    def _list(self, sid, args):
        merged, variants = {}, {}
        for item in self.items.values():
            if item["status"] == "withdrawn" and args.get("status") != "withdrawn":
                continue
            status = self._visible_status(sid, item)
            if not status:
                continue
            evidence = item["evidence"]
            version = item["topic"], tuple(sorted((e["path"], e["fingerprint"]) for e in evidence))
            summary = item["summary_text"]
            if status == "current":
                variants.setdefault(version, set()).add(summary)
            if args.get("path") and not any(e["path"] == args["path"] for e in evidence):
                continue
            if args.get("task_id") and args["task_id"] != item["task_id"]:
                continue
            key = version, summary, json.dumps(evidence, sort_keys=True), status
            result = merged.setdefault(key, dict(topic=item["topic"], summary=summary, evidence=evidence,
                                                 status=status, sources=[]))
            result.update(finding_id=item["finding_id"], seq=item["seq"])
            result["sources"].append({k: item[k] for k in ("task_id", "finding_id", "revision", "workspace_id")})
        visible = []
        for (version, _, _, status), result in merged.items():
            if status == "current" and len(variants[version]) > 1:
                result["status"] = "disputed"
            if not args.get("status") or args["status"] == result["status"]:
                visible.append(result)
        visible.sort(key=lambda r: (r["status"] == "current", r["seq"]), reverse=True)
        return {"trust": "low", "findings": visible[:min(10, args.get("limit", 5))]}
