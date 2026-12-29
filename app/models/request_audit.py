"""Turn-scoped request events without request bodies or credentials."""
from contextlib import contextmanager
from contextvars import Context, ContextVar
from dataclasses import dataclass, field
from functools import wraps
import hashlib
import json
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit
from uuid import uuid4

from app.models.rate_limits import observe_limits


@dataclass
class RequestGroup:
    call_id: str = field(default_factory=lambda: uuid4().hex)
    attempts: int = 0
    profile_name: str | None = None


_observer = ContextVar("model_request_observer", default=None)
_group: ContextVar[RequestGroup | None] = ContextVar("model_request_group", default=None)
_attempt: ContextVar[dict | None] = ContextVar("model_request_attempt", default=None)
_purpose: ContextVar[str | None] = ContextVar("model_request_purpose", default=None)
_agent_role: ContextVar[str] = ContextVar("model_request_agent_role", default="main")
_review = ContextVar("review_request", default=None)


@contextmanager
def review_requests(before_attempt, **metadata):
    """Charge provider retries at the same boundary as the request audit."""
    token = _review.set((before_attempt, metadata))
    try:
        yield
    finally:
        _review.reset(token)


@contextmanager
def observe_model_requests(observer):
    token = _observer.set(observer)
    try:
        yield
    finally:
        _observer.reset(token)


@contextmanager
def model_request_purpose(purpose):
    token = _purpose.set(purpose)
    try:
        yield
    finally:
        _purpose.reset(token)


def copy_request_observer(*, agent_role: str = "main") -> Context:
    context = Context()
    context.run(_observer.set, _observer.get())
    context.run(_agent_role.set, agent_role)
    return context


def emit_request_event(kind, payload):
    observer = _observer.get()
    if observer is not None:
        try:
            observer(kind, payload)
        except Exception:
            # A diagnostics sink must not change provider retry or tool behavior.
            pass


@contextmanager
def request_group(on_retry, *, enabled, profile_name=None):
    if not enabled or _observer.get() is None:
        yield on_retry
        return
    group = RequestGroup(profile_name=profile_name)
    token = _group.set(group)

    def report_retry(attempt, delay, error):
        emit_request_event("model.request.retry", {
            "call_id": group.call_id, "after_attempt": group.attempts,
            "delay_seconds": delay,
        })
        if on_retry is not None:
            on_retry(attempt, delay, error)

    try:
        yield report_retry
    finally:
        _group.reset(token)


def start_request():
    review = _review.get()
    if review:
        review[0]()
    if _observer.get() is None:
        return None
    routed_group = _group.get()
    group = routed_group or RequestGroup()
    group.attempts += 1
    audit = {"call_id": group.call_id, "attempt": group.attempts, "agent_role": _agent_role.get()}
    if review:
        audit.update(review[1])
    if routed_group is not None:
        audit["profile_name"] = group.profile_name
    if purpose := _purpose.get():
        audit["purpose"] = purpose
    return audit


def record_attempt(**fields):
    attempt = _attempt.get()
    if attempt is not None:
        attempt.update({key: value for key, value in fields.items()
                        if isinstance(value, (str, int))})


def _gateway_id(base_url):
    if base_url is None:
        return None
    try:
        url = urlsplit(str(base_url))
        host, port = url.hostname, url.port
    except ValueError:
        return None
    if not host:
        return None
    if ":" in host:  # Keep IPv6 and port unambiguous.
        host = f"[{host}]"
    return f"{host}:{port}" if port is not None else host


def _strip_block_marker(block):
    """Remove the protocol-level cache_control key from one content block.

    Only block-level markers are protocol fields. Tool input under a tool_use
    block may legitimately contain a business argument named cache_control,
    so stripping must not recurse into nested payloads.
    """
    if isinstance(block, dict):
        return {key: value for key, value in block.items() if key != "cache_control"}
    return block


def _flatten_items(items: list) -> list:
    """Expand messages into comparable content units.

    The cache is a prefix over rendered tokens, so its real granularity is the
    content block, not the message. Anthropic merges adjacent same-role
    messages, and tool results or reminders can append blocks to an existing
    message; comparing whole messages would report those pure appends as
    prefix rewrites.
    """
    flattened = []
    for item in items:
        if not isinstance(item, dict):
            flattened.append({"role": None, "block": item})
            continue
        content = item.get("content")
        blocks = content if isinstance(content, list) else [content]
        for block in blocks:
            flattened.append({"role": item.get("role"), "block": _strip_block_marker(block)})
    return flattened


class RequestPrefixTracker:
    """Hash-only comparison of consecutive request prefixes for one adapter.

    The messages cache is a prefix match: a change inside the overlap of two
    requests invalidates everything after it. Recording which fixed part
    changed (model/system/tools) and where the item overlap first diverged
    makes that failure visible without ever logging request bodies.
    """

    def __init__(self):
        self._lock = Lock()
        self._previous_items: tuple[bytes, ...] = ()
        self._previous_fixed: dict[str, bytes] = {}

    @staticmethod
    def _digest(value) -> bytes:
        # Preserve key order: the cache key is derived from the exact rendered
        # bytes, so a reordered tool_use.input is a different prefix even when
        # the mapping is equal. sort_keys would hide exactly that change.
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                             default=str).encode("utf-8")
        return hashlib.sha256(encoded).digest()

    def record(self, *, fixed: dict, items: list) -> None:
        if _attempt.get() is None:
            return
        digests = tuple(self._digest(entry) for entry in _flatten_items(items))
        parts = {key: self._digest(value) for key, value in fixed.items()}
        with self._lock:
            previous = self._previous_items
            self._previous_items = digests
            previous_fixed = self._previous_fixed
            self._previous_fixed = parts
        common = next((index for index, (before, after) in enumerate(zip(previous, digests))
                       if before != after), min(len(previous), len(digests)))
        rewrite = bool(previous) and common < len(previous)
        changed = sorted(key for key, digest in parts.items()
                         if key in previous_fixed and previous_fixed[key] != digest)
        record_attempt(
            prefix_items=len(digests),
            prefix_common_items=common if previous else None,
            prefix_rewritten=rewrite,
            prefix_changed_parts=",".join(changed) or None,
        )
        if rewrite or changed:
            emit_request_event("model.request.prefix_changed", {
                "rewrite_at_item": common if rewrite else None,
                "changed_parts": changed,
            })


class ResponsesRequestPrefix:
    """Compare sanitized outgoing requests while retaining only per-item hashes."""

    def __init__(self):
        self._lock = Lock()
        self._previous = ()

    @staticmethod
    def _encode(value):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")

    @classmethod
    def _fixed_parts(cls, params):
        inputs = params["input"]
        fixed_count = next((i for i, item in enumerate(inputs)
                            if item.get("role") not in {"developer", "system"}), len(inputs))
        fixed = {key: params[key] for key in (
            "model", "instructions", "tools", "reasoning", "tool_choice", "prompt_cache_key",
        ) if key in params}
        fixed["input"] = inputs[:fixed_count]
        return fixed_count, fixed

    @classmethod
    def fixed_prefix(cls, params):
        fixed_count, fixed = cls._fixed_parts(params)
        return fixed_count, hashlib.sha256(cls._encode(fixed)).hexdigest()

    def describe(self, params):
        fixed_count, fixed = self._fixed_parts(params)
        encoded = [self._encode(item) for item in params["input"]]
        digests = tuple(hashlib.sha256(item).digest() for item in encoded)
        with self._lock:
            previous, self._previous = self._previous, digests
        common = next((i for i, (before, after) in enumerate(zip(previous, digests))
                       if before != after), min(len(previous), len(digests)))
        return {
            "input_items": len(encoded),
            "input_bytes": 2 + sum(map(len, encoded)) + max(0, len(encoded) - 1),
            "fixed_prefix_items": fixed_count,
            "fixed_prefix_sha256": hashlib.sha256(self._encode(fixed)).hexdigest(),
            "fixed_prefix_parts_sha256": {
                key: hashlib.sha256(self._encode(value)).hexdigest() for key, value in fixed.items()
            },
            "previous_input_items": len(previous) if previous else None,
            "common_input_prefix_items": common if previous else None,
        }

    def record(self, params, *, base_url):
        attempt = _attempt.get()
        if attempt is not None:
            key = params.get("prompt_cache_key")
            attempt.update(
                self.describe(params),
                gateway_id=_gateway_id(base_url),
                prompt_cache_key_sent="prompt_cache_key" in params,
                prompt_cache_key_sha256=hashlib.sha256(key.encode("utf-8")).hexdigest()
                if key is not None else None,
            )


def audited_request(method):
    """Audit a single adapter invocation, including recursive gateway fallbacks."""
    @wraps(method)
    def invoke(adapter, *args, **kwargs):
        audit = start_request()
        if audit is None:
            return method(adapter, *args, **kwargs)
        cfg = adapter._cfg
        audit.setdefault("profile_name", cfg.profile_name)
        audit.update(provider=cfg.provider, model=adapter.model,
                     reasoning_effort=kwargs.get("reasoning_effort_override") or cfg.reasoning_effort,
                     status="failed", request_id=None, response_id=None,
                     input_tokens=None, cached_tokens=None, output_tokens=None)
        token = _attempt.set(audit)
        started = monotonic()
        try:
            response = method(adapter, *args, **kwargs)
            if audit["status"] == "failed":
                record_attempt(status="completed", actual_model=response.actual_model)
            return response
        except Exception as error:
            from app.agent.cancel import Cancelled
            observe_limits(audit, error=error)
            record_attempt(status="cancelled" if isinstance(error, Cancelled) else "failed",
                           request_id=getattr(error, "request_id", None),
                           http_status=getattr(error, "status_code", None),
                           error_code=getattr(error, "code", None) or type(error).__name__)
            raise
        finally:
            _attempt.reset(token)
            audit["elapsed_ms"] = round((monotonic() - started) * 1000)
            emit_request_event("model.request.finished", audit)
    return invoke


def request_usage_fields(usage, *, provider):
    from app.models.cache_usage import cache_usage

    cache = cache_usage(usage, provider=provider)
    compatible = provider == "compatible"
    details = getattr(usage, "completion_tokens_details" if compatible else "output_tokens_details", None)
    return dict(
        input_tokens=getattr(usage, "prompt_tokens" if compatible else "input_tokens", None),
        output_tokens=getattr(usage, "completion_tokens" if compatible else "output_tokens", None),
        cached_tokens=cache.get("cache_read_input_tokens"),
        cache_creation_input_tokens=cache.get("cache_creation_input_tokens"),
        reasoning_tokens=getattr(details, "reasoning_tokens", None),
    )


def record_usage(usage, *, provider, response=None):
    if _attempt.get() is None:
        return
    record_attempt(
        response_id=getattr(response, "id", None),
        actual_model=getattr(response, "model", None),
        **request_usage_fields(usage, provider=provider),
    )


def record_stream(stream):
    if _attempt.get() is None:
        return
    raw = getattr(stream, "_raw_stream", None)
    response = getattr(stream, "response", None) or getattr(raw, "response", None)
    headers = getattr(response, "headers", None) or {}
    observe_limits(_attempt.get(), headers=headers)
    record_attempt(request_id=getattr(stream, "request_id", None) or headers.get("x-request-id"),
                   http_status=getattr(response, "status_code", None))
