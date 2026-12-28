"""Stateless Responses compaction for the ChatGPT OAuth transport."""
from __future__ import annotations

import re
from time import monotonic

from openai import APIError

from app.agent.cancel import Cancelled, close_on_cancel
from app.models.append_prefix import INSTRUCTION
from app.models.capabilities import CapabilityCache
from app.models.openai_adapter import _repair_responses_tool_pairs
from app.models.provider_retry import call_with_retry, classify_provider_error
from app.models.rate_limits import observe_limits
from app.models.request_audit import emit_request_event, request_usage_fields, start_request
from app.agent.tree_meter import check_send, native_usage, sending
from app.util.redact import redact


class NativeCompactionError(RuntimeError):
    """A native compaction request did not produce usable replacement history."""

    def __init__(self, message, *, code="invalid_compaction_output", retryable=False, retry_after=None):
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.retry_after = retry_after


def _safe_code(value, fallback):
    if isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", value) and redact(value) == value:
        return value
    return fallback


_CAPABILITY_TTL = 600


def new_capability_cache():
    return CapabilityCache(lambda: monotonic(), _CAPABILITY_TTL)


def _endpoint_missing(status, code):
    return (status == 401 and code == "hardened_oauth_rule_missing"
            or status in {405, 501}
            or status == 404 and code in {"NotFoundError", "not_found", "route_not_found", "endpoint_not_found"})


def _error_code(exc):
    body = exc.body if isinstance(exc.body, dict) else {}
    error = body.get("error", body)
    code = error.get("code") if isinstance(error, dict) else None
    return _safe_code(code or getattr(exc, "code", None), type(exc).__name__)


def count_compacted_input(adapter, messages, *, system, tools, cancel):
    """Best effort: some OAuth gateways do not expose Responses input_tokens."""
    if cancel is not None:
        cancel.raise_if_cancelled()
    try:
        with adapter._native_compaction_request(None) as (client, headers):
            cache = adapter._capability_cache
            scope = adapter.capability_scope()
            if cache.get(scope, "input_tokens").supported is False:
                return None
            params = adapter._params(messages, tools, system, None)
            fields = {key: params[key] for key in ("model", "input", "instructions", "tools", "tool_choice")
                      if key in params}
            try:
                result = client.responses.input_tokens.count(**fields, extra_headers=headers, timeout=10)
            except APIError as exc:
                if _endpoint_missing(getattr(exc, "status_code", None), _error_code(exc)):
                    cache.record(scope, "input_tokens", False)
                return None
            count = getattr(result, "input_tokens", None)
            if type(count) is int and count >= 0:
                cache.record(scope, "input_tokens", True)
                return count
            return None
    except Cancelled:
        raise
    except (APIError, ValueError):
        return None
    finally:
        if cancel is not None:
            cancel.raise_if_cancelled()


def _stream_failure(event):
    response = getattr(event, "response", None)
    error = getattr(response, "error", None) or getattr(event, "error", None) or event
    if hasattr(error, "model_dump"):
        error = error.model_dump()
    fields = error if isinstance(error, dict) else getattr(error, "__dict__", {})
    reason = getattr(getattr(response, "incomplete_details", None), "reason", None)
    code = _safe_code(fields.get("code") or reason, event.type)
    delay = fields.get("retry_after_seconds", fields.get("retry_after"))
    if not isinstance(delay, (float, int)):
        match = re.search(r"try again in ([0-9]+(?:\.[0-9]+)?)s", str(fields.get("message", "")), re.I)
        delay = float(match[1]) if match else None
    transient = code in {"server_error", "server_is_overloaded", "service_unavailable",
                         "overloaded", "rate_limit_exceeded", "temporarily_unavailable"}
    return NativeCompactionError(f"原生压缩流失败 ({code})", code=code,
                                 retryable=transient, retry_after=delay)


def compact_responses(adapter, messages, *, system, cancel=None, timeout=None):
    dedicated = True

    def attempt():
        nonlocal dedicated
        try:
            return _compact_once(adapter, messages, system=system, cancel=cancel, timeout=timeout,
                                 dedicated=dedicated)
        except _UnsupportedCompactEndpoint:
            if sending():
                raise
            dedicated = False
            return _compact_once(adapter, messages, system=system, cancel=cancel, timeout=timeout,
                                 dedicated=False)
    return call_with_retry(attempt, max_retries=0 if sending() else 1, cancel=cancel)


class _UnsupportedCompactEndpoint(NativeCompactionError):
    pass


def _compact_once(adapter, messages, *, system, cancel, timeout, dedicated):
    if cancel is not None:
        cancel.raise_if_cancelled()
    # Tool declarations are local append-only state, restored separately for
    # replay. Compaction itself is not allowed to call any tool.
    items = _repair_responses_tool_pairs(adapter._input_items([
        item for item in messages if item.get("type") != "additional_tools" and not item.get(INSTRUCTION)
    ]))
    if not items:
        raise NativeCompactionError("没有可发送给原生压缩的历史")
    params = {"model": adapter.model, "input": items}
    if system:
        params["instructions"] = system
    if timeout is not None:
        params["timeout"] = timeout

    audit = start_request()
    if audit is not None:
        audit.setdefault("profile_name", adapter._cfg.profile_name)
    scope = None
    request_id = status = error_code = None
    outcome = "failed"
    try:
        with adapter._native_compaction_request(audit) as (client, headers):
            if cancel is not None:
                cancel.raise_if_cancelled()
            cache = adapter._capability_cache
            scope = adapter.capability_scope()
            if cache.get(scope, "compact").supported is False:
                dedicated = False
            if not dedicated:
                if cache.get(scope, "stream_compaction").supported is False:
                    raise NativeCompactionError("当前端点不支持流式压缩")
                params.update(store=False, stream=True,
                              context_management=[{"type": "compaction", "compact_threshold": 1024}])
            if key := headers.get("session-id"):
                params["prompt_cache_key"] = key
            if audit is not None:
                client_id = f"agentlab-{audit['call_id']}-{audit['attempt']}"
                audit.update(client_request_id=client_id, sent_input_items=len(items), request_submitted=False)
                headers = {**headers, "X-Client-Request-Id": client_id}
            send = client.responses.with_streaming_response.compact if dedicated else client.responses.create
            check_send()
            with send(**params, extra_headers=headers) as stream, close_on_cancel(cancel, stream):
                if audit is not None:
                    audit["request_submitted"] = True
                response = stream if dedicated else stream.response
                status = response.status_code
                request_id = response.headers.get("x-request-id") or response.headers.get("x-openai-request-id")
                adapter._accept_turn_headers(response.headers, audit)
                if dedicated:
                    # The SDK output union can misclassify retained input_text as
                    # assistant output. Replay the JSON items without coercion.
                    output = stream.json().get("output")
                    if audit is not None or sending():
                        result = stream.parse()
                        native_usage(getattr(result, "usage", None))
                    if audit is not None:
                        audit.update(response_id=getattr(result, "id", None),
                                     **request_usage_fields(getattr(result, "usage", None), provider="openai"))
                    if not isinstance(output, list) or not all(isinstance(item, dict) for item in output):
                        raise NativeCompactionError("原生压缩返回的历史格式无效")
                    summaries = [item.get("encrypted_content") for item in output if item.get("type") == "compaction"]
                    if not summaries or not all(isinstance(value, str) and value.strip() for value in summaries):
                        raise NativeCompactionError("原生压缩未返回有效的加密历史")
                else:
                    output = _collect_compaction(stream, adapter, audit, cancel)
            cache.record(scope, "compact" if dedicated else "stream_compaction", True)
        outcome = "completed"
        return output
    except Cancelled:
        outcome = "cancelled"
        raise
    except NativeCompactionError as exc:
        error_code = exc.code
        if audit is not None and exc.retry_after is not None:
            audit["retry_after_seconds"] = exc.retry_after
        if adapter._recover_encrypted_history(error_code, None, params, audit):
            exc.retryable = True
        raise
    except Exception as exc:
        observe_limits(audit, error=exc)
        # SDK exception bodies may contain the prompt or opaque state. Never
        # surface their text in a compaction event or failure cooldown.
        if cancel is not None and cancel.cancelled:
            outcome = "cancelled"
            cancel.raise_if_cancelled()
        error_code = type(exc).__name__
        status = getattr(exc, "status_code", None) or status
        request_id = getattr(exc, "request_id", None) or request_id
        if audit is not None and type(getattr(exc, "status_code", None)) is int:
            audit["request_submitted"] = True
        decision = classify_provider_error(exc)
        retryable = decision.retryable
        if isinstance(exc, APIError):
            error_code = _error_code(exc)
            if adapter._recover_encrypted_history(error_code, None if status == 200 else status, params, audit):
                retryable = True
        unsupported_inline = (not dedicated and status == 400 and error_code == "unsupported_parameter"
                              and getattr(exc, "param", None) == "context_management")
        if scope is not None and (_endpoint_missing(status, error_code) or unsupported_inline):
            cache.record(scope, "compact" if dedicated else "stream_compaction", False)
            if dedicated:
                raise _UnsupportedCompactEndpoint("当前端点不支持专用压缩") from None
        detail = f"HTTP {status}, {error_code}" if type(status) is int and status >= 400 else error_code
        request_ref = ""
        if isinstance(request_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", request_id) and redact(request_id) == request_id:
            request_ref = f", request_id={request_id}"
        raise NativeCompactionError(f"Responses 原生压缩请求失败 ({detail}{request_ref})",
                                    code=error_code, retryable=retryable,
                                    retry_after=decision.retry_after_seconds) from None
    finally:
        if audit is not None:
            emit_request_event("model.request.finished", {
                **audit, "provider": adapter.provider, "model": adapter.model,
                "endpoint": "responses/compact" if dedicated else "responses",
                "operation": "native_compaction", "status": outcome,
                "http_status": status, "request_id": request_id, "error_code": error_code,
            })


def _collect_compaction(stream, adapter, audit, cancel):
    items = {}
    for event in stream:
        if cancel is not None:
            cancel.raise_if_cancelled()
        if event.type == "codex.rate_limits":
            observe_limits(audit, event=event)
        elif event.type == "response.metadata":
            adapter._accept_turn_headers(getattr(event, "headers", None), audit)
        elif event.type == "response.output_item.done":
            items[event.output_index] = event.item
        elif event.type == "response.completed" and event.response.status == "completed":
            native_usage(getattr(event.response, "usage", None))
            if audit is not None:
                usage = getattr(event.response, "usage", None)
                audit.update(response_id=getattr(event.response, "id", None),
                             actual_model=getattr(event.response, "model", None),
                             **request_usage_fields(usage, provider="openai"))
            items.update(enumerate(event.response.output or []))
            # Do not install a partial stream, nor a synthetic assistant reply
            # generated for this maintenance request. Only keep the opaque item.
            for _, item in sorted(items.items(), reverse=True):
                if item.type == "compaction" and isinstance(item.encrypted_content, str) and item.encrypted_content.strip():
                    return [item.model_dump(exclude_unset=True, exclude_none=True)]
            break
        elif event.type in {"response.failed", "response.incomplete", "response.error", "error"}:
            raise _stream_failure(event)
    raise NativeCompactionError("原生压缩流未完成或未返回有效的加密历史")
