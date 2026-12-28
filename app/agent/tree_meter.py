"""Request boundary shared by planning, execution, summaries and isolated calls."""
import contextvars
import functools
import json
from contextlib import contextmanager

from app.agent.cancel import Cancelled


_current = contextvars.ContextVar("tree_meter", default=None)
_sending = contextvars.ContextVar("tree_sending", default=None)
_native_usage = contextvars.ContextVar("tree_native_usage", default=None)


@contextmanager
def meter_scope(tree, node="root", decision=False):
    token = _current.set((tree, node, decision) if tree else None)
    try:
        yield
    finally:
        _current.reset(token)


def sending():
    return _sending.get()


def native_usage(usage):
    if sending() and usage is not None:
        _native_usage.set({name: getattr(usage, name, None) for name in ("input_tokens", "output_tokens")})


def metered(method):
    @functools.wraps(method)
    def invoke(target, messages, *args, **kwargs):
        scope = _current.get()
        if not scope or sending():
            return method(target, messages, *args, **kwargs)
        tree, node, decision = scope
        model = getattr(target, "source", target)
        cfg = getattr(getattr(model, "_adapter", None), "_cfg", None)
        output = kwargs.get("max_tokens") or getattr(cfg, "max_tokens", 1024)
        body = [messages, kwargs.get("system"), kwargs.get("tools")]
        bound = getattr(model, "request_token_upper_bound", None)
        if tree.config.strict_tokens and (not callable(bound) or not getattr(model, "enforces_output_limit", False)):
            if node == "root" and not decision:
                tree.owner._expire_budget("strict_tokens: 模型无法提供可靠请求上界，未发送请求")
            raise Cancelled("strict_tokens: 模型无法提供可靠请求上界", reason="budget_exhausted")
        if tree.config.strict_tokens:
            kwargs["max_tokens"] = output
        if callable(bound):
            tokens = bound(messages, system=body[1], tools=body[2], max_tokens=output)
        else:
            from app.agent.context_budget import estimate_tokens
            tokens = estimate_tokens(json.dumps(body, ensure_ascii=False, default=str)) + output
        if type(tokens) is not int or tokens < output:
            raise Cancelled("invalid request bound", reason="budget_exhausted")
        if node != "root" and tree.routes[node].cross_model:
            from app.agent.context_budget import estimate_tokens
            from app.util.redact import redact
            wire = json.dumps(body, ensure_ascii=False, default=str)
            if redact(wire) != wire or any(isinstance(m, dict) and m.get("type") in {"reasoning", "compaction"}
                                           for m in messages):
                raise Cancelled("route.sensitive_context")
            size = estimate_tokens(wire)
            if size + output > (getattr(model, "context_size", None) or 0):
                raise Cancelled("route.context_limit")
        request = tree.begin(node, tokens, decision, kwargs.get("cancel"))
        token = _sending.set((tree, node, request))
        native_token = _native_usage.set(None)
        response = None
        try:
            tree.check_send(node)
            response = method(target, messages, *args, **kwargs)
            return response
        finally:
            _sending.reset(token)
            usage = getattr(response, "usage", None) or _native_usage.get()
            _native_usage.reset(native_token)
            tree.complete(node, request, usage, getattr(model, "provider", None))
    return invoke


def check_send():
    if sending():
        tree, node, _ = sending()
        tree.check_send(node)
