"""Stateless Responses compaction for the ChatGPT OAuth transport."""
from __future__ import annotations

import re

from openai import APIStatusError

from app.agent.cancel import Cancelled, close_on_cancel
from app.models.append_prefix import INSTRUCTION
from app.models.cache_usage import cache_usage
from app.models.openai_adapter import _repair_responses_tool_pairs
from app.models.request_audit import emit_request_event, start_request
from app.util.redact import redact


class NativeCompactionError(RuntimeError):
    """A native compaction request did not produce usable replacement history."""


def compact_responses(adapter, messages, *, system, cancel=None, timeout=None):
    # Retry once when the provider explicitly rejects replayed reasoning.
    output = _compact_once(adapter, messages, system=system, cancel=cancel, timeout=timeout, recover=True)
    if output is None:
        output = _compact_once(adapter, messages, system=system, cancel=cancel, timeout=timeout, recover=False)
    return output


def _compact_once(adapter, messages, *, system, cancel, timeout, recover):
    if cancel is not None:
        cancel.raise_if_cancelled()
    # Tool declarations are local append-only state, restored separately for
    # replay. Compaction itself is not allowed to call any tool.
    items = _repair_responses_tool_pairs(adapter._input_items([
        item for item in messages if item.get("type") != "additional_tools" and not item.get(INSTRUCTION)
    ]))
    if not items:
        raise NativeCompactionError("没有可发送给原生压缩的历史")
    params = {"model": adapter.model, "input": items, "store": False, "stream": True,
              # This request is already gated by the local budget (or /context compact).
              # Request compaction at the low threshold verified for this OAuth route.
              "context_management": [{"type": "compaction", "compact_threshold": 1024}]}
    if system:
        params["instructions"] = system
    if timeout is not None:
        params["timeout"] = timeout

    audit = start_request()
    request_id = status = error_code = None
    outcome = "failed"
    try:
        with adapter._native_compaction_request(audit) as (client, headers):
            if cancel is not None:
                cancel.raise_if_cancelled()
            if key := headers.get("session-id"):
                params["prompt_cache_key"] = key
            if audit is not None:
                client_id = f"agentlab-{audit['call_id']}-{audit['attempt']}"
                audit.update(client_request_id=client_id, sent_input_items=len(items), request_submitted=False)
                headers = {**headers, "X-Client-Request-Id": client_id}
            with client.responses.create(**params, extra_headers=headers) as stream, close_on_cancel(cancel, stream):
                if audit is not None:
                    audit["request_submitted"] = True
                response = stream.response
                status = response.status_code
                request_id = response.headers.get("x-request-id") or response.headers.get("x-openai-request-id")
                adapter._accept_turn_headers(response.headers, audit)
                output = _collect_compaction(stream, adapter, audit, cancel)
        outcome = "completed"
        return output
    except Cancelled:
        outcome = "cancelled"
        raise
    except NativeCompactionError:
        error_code = "invalid_compaction_output"
        raise
    except Exception as exc:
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
        if isinstance(exc, APIStatusError) and isinstance(exc.body, dict):
            error = exc.body.get("error", exc.body)
            code = error.get("code") if isinstance(error, dict) else None
            if isinstance(code, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,80}", code) and redact(code) == code:
                error_code = code
            if recover and adapter._recover_encrypted_history(code, status, params, audit):
                return None
        detail = f"HTTP {status}, {error_code}" if type(status) is int and status >= 400 else error_code
        request_ref = ""
        if isinstance(request_id, str) and re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", request_id) and redact(request_id) == request_id:
            request_ref = f", request_id={request_id}"
        raise NativeCompactionError(f"Responses 原生压缩请求失败 ({detail}{request_ref})") from None
    finally:
        if audit is not None:
            emit_request_event("model.request.finished", {
                **audit, "provider": adapter.provider, "model": adapter.model,
                "endpoint": "responses", "operation": "native_compaction", "status": outcome,
                "http_status": status, "request_id": request_id, "error_code": error_code,
            })


def _collect_compaction(stream, adapter, audit, cancel):
    items = {}
    for event in stream:
        if cancel is not None:
            cancel.raise_if_cancelled()
        if event.type == "response.metadata":
            adapter._accept_turn_headers(getattr(event, "headers", None), audit)
        elif event.type == "response.output_item.done":
            items[event.output_index] = event.item
        elif event.type == "response.completed" and event.response.status == "completed":
            if audit is not None:
                usage = getattr(event.response, "usage", None)
                audit.update(response_id=getattr(event.response, "id", None),
                             actual_model=getattr(event.response, "model", None),
                             input_tokens=getattr(usage, "input_tokens", None),
                             output_tokens=getattr(usage, "output_tokens", None),
                             cached_tokens=cache_usage(usage, provider="openai").get("cache_read_input_tokens"))
            items.update(enumerate(event.response.output or []))
            # Do not install a partial stream, nor a synthetic assistant reply
            # generated for this maintenance request. Only keep the opaque item.
            for _, item in sorted(items.items(), reverse=True):
                if item.type == "compaction" and isinstance(item.encrypted_content, str) and item.encrypted_content.strip():
                    return [item.model_dump(exclude_unset=True, exclude_none=True)]
            break
        elif event.type in {"response.failed", "response.incomplete", "response.error", "error"}:
            break
    raise NativeCompactionError("原生压缩流未完成或未返回有效的加密历史")
