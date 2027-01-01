"""ChatGPT plan Responses transport; execution remains in AgentLab."""
from __future__ import annotations

import copy
from contextlib import ExitStack, contextmanager, suppress
import json
from threading import Lock, Thread

from app.agent.cancel import close_on_cancel
from app.auth.chatgpt import RESOURCE, TokenManager
from app.models.openai_adapter import (
    OpenAIAdapter, ProviderStreamError, _convert_messages_to_responses_format,
    _repair_responses_tool_pairs, _to_responses_tool,
)
from app.models.protocol import ModelResponse, ToolCall
from app.models.provider_retry import _retry_after, _status_code, classify_provider_error
from app.models.cache_usage import cache_usage
from app.models.codex_turn import TURN_STATE_HEADER, current_codex_turn
from app.models.rate_limits import observe_limits
from app.models.request_audit import (
    ResponsesRequestPrefix, emit_request_event, request_usage_fields, start_request,
)
from app.models.token_progress import StreamingTokenProgress
from app.models.context_window import positive_int
from app.models.responses_websocket import ResponsesWebSocket
from app.util.redact import redact

NAMESPACE = "agentlab"
TEMPORARY_CODES = {"subscription_sharing_usage_unavailable", "subscription_sharing_user_unavailable",
                   "server_error", "internal_error", "service_unavailable", "rate_limit_exceeded", "overloaded"}


def _error_field(value, name):
    return value.get(name) if isinstance(value, dict) else getattr(value, name, None)


class ChatGPTError(ProviderStreamError):
    def __init__(self, code, *, status=None, request_id=None, param=None, retry_after=None,
                 detail=None, retryable=False):
        self.code, self.status_code, self.request_id = code, status, request_id
        self.param, self.retry_after = param, retry_after
        hint = {
            "cyber_policy": "模型服务端因网络安全策略拒绝了请求",
            "subscription_sharing_usage_limit_exceeded": "额度限制，请查看 https://chatgpt.com/settings/usage",
            "subscription_sharing_user_not_eligible": "该账号或工作区暂不支持 ChatGPT 额度授权",
            "subscription_sharing_invalid_user": "登录身份不可用，请检查账号或重新登录",
            "subscription_sharing_unsupported_capability": "请求包含当前授权路线不支持的能力",
            "admission_denied": "请求未获准，请检查账号权限、地区或登录状态",
        }.get(code, "服务端拒绝或中断了模型请求")
        fields = [code]
        if status is not None:
            fields.append(f"状态 {status}")
        if request_id:
            fields.append(f"request_id={request_id}")
        if param:
            fields.append(f"param={param}")
        message = f"ChatGPT 请求失败 ({', '.join(fields)})：{hint}"
        if isinstance(detail, str) and detail.strip():
            message += "。服务端：" + " ".join(redact(detail).split())[:360]
        super().__init__(message, retryable=code != "cyber_policy" and (retryable or code in TEMPORARY_CODES))


class ChatGPTAdapter:
    stream_max_retries = 5  # Codex's default budget per transport.
    _include_rejected = False

    def __init__(self, cfg):
        self._cfg = cfg
        self.tokens = TokenManager(cfg.chatgpt_account)
        self._request_prefix = ResponsesRequestPrefix()
        self._client_lock = Lock()
        self._transport_lock = Lock()
        self._sdk = None
        self._websocket = ResponsesWebSocket()
        self._websocket_unavailable = False
        self._websocket_fallback_reason = None
        self._session_bound = False
        self._responses_cache_key = None
        self._websocket_scoped_turn = None
        self._rejected_reasoning_ids: set[str] = set()
        self._save_rejected_reasoning = None
        self._required_mode_rejected = False
        from app.models.chatgpt_compaction import new_capability_cache
        self._capability_cache = new_capability_cache()
        self._capability_client = None
        self._warmup = None
        self._preconnected = False

    replays_encrypted_reasoning = True

    def capability_scope(self):
        client = self._sdk or self._capability_client
        return (str(client.base_url if client else RESOURCE).rstrip("/"), self.tokens.account, self.model)

    def bind_conversation(self, *, cache_key=None):
        key = cache_key if self._cfg.profile_name == "codex" else None
        with self._transport_lock:
            self._session_bound = True
            if key != self._responses_cache_key:
                self._websocket.close()
                self._clear_turn_state()
                self._websocket_unavailable = False
                self._websocket_fallback_reason = None
                self._responses_cache_key = key

    def bind_reasoning_recovery(self, load, save):
        route = json.dumps([self.provider, self.model, self._cfg.profile_name, self._cfg.chatgpt_account])
        self._rejected_reasoning_ids.update(load(route))
        self._save_rejected_reasoning = lambda ids: save(route, ids)

    @staticmethod
    def prepare_request_history(messages, tools, system):
        from app.models.append_prefix import prepare_history
        prepare_history(messages, tools, system)

    @staticmethod
    def rebuild_request_history(candidate, original, *, system, tools):
        from app.models.append_prefix import rebuild_compacted_history
        return rebuild_compacted_history(candidate, original, system=system, tools=tools)

    def _client(self):
        from openai import OpenAI
        with self._client_lock:
            token = self.tokens.access_token()
            if self._sdk is None or self._sdk.api_key != token:
                # A new login can reuse the same local account label.
                self._capability_cache.clear()
                if self._sdk is not None:
                    self._websocket.close()
                    self._clear_turn_state()
                    self._sdk.close()
                self._sdk = OpenAI(api_key=token, base_url=RESOURCE, organization="", project="",
                                   timeout=self._cfg.timeout_seconds, max_retries=0)
            return self._sdk

    def fallback_after_stream_retries(self, exc):
        with self._transport_lock:
            if self._websocket_unavailable or not getattr(exc, "websocket_attempt", False):
                return False
            self._websocket_unavailable = True
            self._websocket_fallback_reason = "stream_retries_exhausted"
            with suppress(Exception):
                self._websocket.close()
            return True

    def prewarm(self):
        """Overlap the first WebSocket handshake with interactive input."""
        if (not self._session_bound or not self._cfg.chatgpt_websocket
                or self._websocket_unavailable or self._websocket.connection is not None
                or self._warmup is not None):
            return

        def connect():
            with self._transport_lock, suppress(Exception):
                if self._websocket.connection is None and not self._websocket_unavailable:
                    self._preconnected = self._websocket.open(
                        self._client(), min(3, self._cfg.timeout_seconds),
                        extra_headers=self._conversation_headers(),
                    )

        self._warmup = Thread(target=connect, name="agentlab-codex-prewarm", daemon=True)
        self._warmup.start()

    def close(self):
        if self._warmup is not None:
            self._warmup.join()
            self._warmup = None
        with self._client_lock:
            try:
                self._websocket.close()
            finally:
                self._clear_turn_state()
                if self._sdk is not None:
                    self._sdk.close()
                    self._sdk = None
                self._capability_client = None

    def _clear_turn_state(self):
        turn = current_codex_turn()
        if turn is not None:
            turn[1].pop(self, None)
        self._websocket_scoped_turn = None

    def _turn_routing_headers(self):
        turn = current_codex_turn()
        token = turn[1].get(self) if turn is not None else None
        return {TURN_STATE_HEADER: token} if token else {}

    def _accept_turn_headers(self, headers, audit):
        observe_limits(audit, headers=headers)
        turn = current_codex_turn()
        if turn is None:
            return False
        # WebSocket headers can have repeated fields, whose mapping lookups raise.
        items = (getattr(headers, "raw_items", None) or getattr(headers, "multi_items", None)
                 or getattr(headers, "items", None))
        if not callable(items):
            return False
        values = {value for key, value in items()
                  if isinstance(key, str) and key.lower() == TURN_STATE_HEADER
                  and isinstance(value, str) and value.strip()}
        if len(values) != 1:
            return False
        turn[1].setdefault(self, values.pop())
        if audit is not None:
            audit["turn_state_received"] = True
        return True

    def _conversation_headers(self):
        key = self._responses_cache_key
        return {"session-id": key, "thread-id": key} if key else {}

    @contextmanager
    def _native_compaction_request(self, audit):
        with self._transport_lock:
            client = self._client()
            self._capability_client = client
            if audit is not None:
                audit.update(transport="http", turn_state_sent=bool(self._turn_routing_headers()),
                             turn_state_received=False)
            yield client, {**self._conversation_headers(), **self._turn_routing_headers()}

    @contextmanager
    def _stream(self, params, cancel, audit):
        with self._transport_lock, ExitStack() as resources:
            if cancel is not None:
                cancel.raise_if_cancelled()
            client = self._client()
            if not self._session_bound:
                resources.callback(self.close)
            routing_headers = {**self._conversation_headers(), **self._turn_routing_headers()}
            if self._responses_cache_key:
                params = {**params, "prompt_cache_key": self._responses_cache_key}
            if audit is not None:
                _, digest = self._request_prefix.fixed_prefix(params)
                audit.update(send_fixed_prefix_sha256=digest, turn_state_sent=False,
                             turn_state_received=False, request_submitted=False)
            if self._session_bound and self._cfg.chatgpt_websocket and not self._websocket_unavailable:
                if audit is not None:
                    audit["transport"] = "websocket"
                try:
                    turn = current_codex_turn()
                    turn_id = turn[0] if turn is not None else None
                    has_affinity = TURN_STATE_HEADER in routing_headers
                    if (self._websocket_scoped_turn is not turn_id
                            and (self._websocket_scoped_turn is not None or has_affinity)):
                        self._websocket.close()
                        self._websocket_scoped_turn = None
                    opened = self._websocket.open(
                        client, min(10, self._cfg.timeout_seconds), extra_headers=routing_headers,
                    )
                except Exception as exc:
                    observe_limits(audit, error=exc)
                    if cancel is not None:
                        cancel.raise_if_cancelled()
                    status = _status_code(exc)
                    missing_support = isinstance(exc, ImportError) or isinstance(exc.__cause__, ImportError)
                    invalid_handshake = False
                    if not missing_support:
                        from websockets.exceptions import InvalidHandshake
                        invalid_handshake = status is None and isinstance(exc, InvalidHandshake)
                    if audit is not None:
                        audit.update(websocket_failure_phase="handshake", websocket_exception_type=type(exc).__name__)
                    if status != 426 and not missing_support and not invalid_handshake:
                        decision = classify_provider_error(exc)
                        error = ChatGPTError(
                            "websocket_handshake_failed" if status not in {401, 403} else "admission_denied",
                            status=status, retry_after=_retry_after(exc),
                            retryable=decision.retryable or (status is None and isinstance(exc, OSError))
                            or status in {408, 429} or (
                                isinstance(status, int) and 500 <= status <= 599),
                        )
                        error.websocket_attempt = True
                        raise error from exc
                    # The upgrade failed before response.create could be sent.
                    self._websocket_unavailable = True
                    self._websocket_fallback_reason = "upgrade_required" if status == 426 else type(exc).__name__
                else:
                    if opened or self._preconnected:
                        self._preconnected = False
                        if audit is not None:
                            audit["turn_state_sent"] = has_affinity
                        self._accept_turn_headers(self._websocket.response_headers(), audit)
                        if self._turn_routing_headers():
                            self._websocket_scoped_turn = turn_id
                    if audit is not None:
                        audit["turn_state_socket_affinity"] = (
                            turn_id is not None and self._websocket_scoped_turn is turn_id
                        )
                    try:
                        with self._websocket.stream(
                            params, cancel=cancel, timeout=self._cfg.timeout_seconds,
                            encode_output=self._input_items, audit=audit,
                        ) as stream:
                            yield stream, "websocket"
                    except Exception as exc:
                        exc.websocket_attempt = True
                        raise
                    return
            if audit is not None:
                audit.update(transport="http", sent_input_items=len(params["input"]),
                             full_context_reason="http_full_context",
                             turn_state_sent=TURN_STATE_HEADER in routing_headers)
                if self._websocket_fallback_reason:
                    audit["websocket_fallback"] = self._websocket_fallback_reason
            if routing_headers:
                params = {**params, "extra_headers": {**params.get("extra_headers", {}), **routing_headers}}
            with client.responses.create(**params) as stream:
                raw = getattr(stream, "_raw_stream", None)
                response = getattr(stream, "response", None) or getattr(raw, "response", None)
                self._accept_turn_headers(getattr(response, "headers", None), audit)
                if audit is not None:
                    audit["request_submitted"] = True
                yield stream, "http"

    @property
    def provider(self):
        return "openai_chatgpt"

    @property
    def model(self):
        return self._cfg.model

    @property
    def supports_vision(self):
        return "vision" in self._cfg.capabilities

    def fetch_context_size(self):
        """Use this account's catalog, not the generic API model's maximum.

        ContextWindowResolver caches this per router and honors explicit config
        first. A failed lookup keeps its conservative fallback and short retry TTL.
        """
        import httpx
        response = httpx.get(RESOURCE + "/models", timeout=3, follow_redirects=False,
            headers={"Authorization": "Bearer " + self.tokens.access_token()})
        response.raise_for_status()
        for model in response.json().get("models", []):
            if model.get("slug") == self.model:
                return positive_int(model.get("context_window"))
        return None

    def _input_items(self, messages):
        inputs = []
        for message in messages:
            if message.get("type") == "additional_tools":
                inputs.append(copy.deepcopy({key: message[key] for key in ("type", "role", "tools")}))
                continue
            if message.get("type") == "compaction":
                inputs.append(copy.deepcopy(message))
                continue
            if message.get("type") == "reasoning":
                # Stateless Responses needs the opaque reasoning item, in place.
                # Plain summaries without encrypted state cannot restore reasoning.
                if (isinstance(message.get("encrypted_content"), str) and message["encrypted_content"]
                        and "***" not in message["encrypted_content"]  # Legacy storage redaction marker.
                        and isinstance(message.get("id"), str) and message["id"]
                        and message["id"] not in self._rejected_reasoning_ids):
                    state = {key: copy.deepcopy(message[key]) for key in
                             ("type", "id", "summary", "encrypted_content") if key in message}
                    state["summary"] = state.get("summary") or []
                    inputs.append(state)
                continue
            if message.get("role") in {"system", "developer"}:
                content = message.get("content", "")
                if isinstance(content, str):
                    content = [{"type": "input_text", "text": content}]
                converted = _convert_messages_to_responses_format([
                    {"type": "message", "role": "developer", "content": content}])
            else:
                converted = _convert_messages_to_responses_format([message])
            if message.get("type") == "message" and message.get("role") == "assistant":
                if message.get("phase") in {"commentary", "final_answer"}:
                    for item in converted:
                        item["phase"] = message["phase"]
            inputs.extend(converted)
        # The common converter intentionally strips provider-specific fields.
        # Restore namespace on calls by stable call_id, including persisted history.
        namespaces = {m.get("call_id"): m.get("namespace") for m in messages
                      if m.get("type") == "function_call"}
        for item in inputs:
            if item.get("role") == "system":
                item["role"] = "developer"
            if item.get("type") == "function_call" and namespaces.get(item["call_id"]):
                item["namespace"] = namespaces[item["call_id"]]
        return inputs

    def _params(self, messages, tools, system, effort, *, require_tool=False):
        from app.models.append_prefix import INSTRUCTION, definitions_in, tool_bindings, wire_definition
        stable = any(m.get(INSTRUCTION) for m in messages)
        params = dict(model=self.model, input=_repair_responses_tool_pairs(self._input_items(messages)),
                      store=False, stream=True)
        if not self._include_rejected:
            params["include"] = ["reasoning.encrypted_content"]
        if system and not stable:
            params["instructions"] = system
        if effort:
            params["reasoning"] = {"effort": effort}
        if self._cfg.service_tier is not None:
            params["service_tier"] = self._cfg.service_tier
        if stable:
            bindings = tool_bindings(messages, tools)
            compacted = any(item.get("type") == "compaction" for item in params["input"])
            if bindings and (require_tool or compacted):
                # The gateway validates required mode against top-level tools.
                # It also needs active tools there for automatic calls after
                # native compaction, even when the full input is replayed.
                definitions = definitions_in(messages)
                params["tools"] = [wire_definition(tool, definitions) for tool in tools]
                inputs = []
                for item in params["input"]:
                    if item.get("type") == "additional_tools":
                        remaining = [tool for tool in item["tools"] if tool["name"] not in bindings]
                        if remaining:
                            inputs.append({**item, "tools": remaining})
                    else:
                        inputs.append(item)
                params["input"] = inputs
            params["tool_choice"] = ({"type": "allowed_tools", "mode": "required" if require_tool else "auto",
                "tools": [{"type": "function", "name": name} for name in bindings]} if bindings else "none")
        elif tools:
            params["tools"] = [{"type": "namespace", "name": NAMESPACE,
                "description": "AgentLab local tools, subject to user approval.",
                "tools": [_to_responses_tool(t) for t in tools]}]
            if require_tool:
                params["tool_choice"] = "required"
        return params

    def _recover_encrypted_history(self, code, status, params, audit):
        if code != "invalid_encrypted_content" or status not in {None, 400}:
            return False
        # The server may reject multiple items one at a time. Quarantine this
        # replay set together so recovery only sends one additional full request.
        rejected = {item["id"] for item in params["input"] if item.get("type") == "reasoning"}
        rejected.difference_update(self._rejected_reasoning_ids)
        if not rejected:
            return False
        self._rejected_reasoning_ids.update(rejected)
        if audit is not None:
            audit["quarantined_reasoning_items"] = len(rejected)
        if self._save_rejected_reasoning is not None:
            try:
                self._save_rejected_reasoning(rejected)
            except Exception:
                if audit is not None:
                    audit["reasoning_recovery_persist_failed"] = True
        return True

    def _unsupported_include(self, status, param, code, audit):
        if self._include_rejected or status not in (None, 400, 422):
            return False
        if code not in {"unsupported_parameter", "unknown_parameter", "invalid_request_error",
                        "unsupported_value", "invalid_value"}:
            return False
        if not isinstance(param, str) or param.partition(".")[0].partition("[")[0] != "include":
            return False
        self._include_rejected = True
        if audit is not None:
            audit["reasoning_include_rejected"] = True
        return True

    def _degrade_required_mode(self, required, status, param, audit):
        """Required mode re-declares the active tools at the top level; whether the
        gateway accepts that next to the history's declarations is its call. On an
        explicit tools validation error, stop asking for it: the retry and later
        requests use the proven auto shape, and the caller's correction message
        still tells the model to call the tool."""
        if not required or status not in {None, 400} or not isinstance(param, str):
            return False
        if param.partition(".")[0].partition("[")[0] not in {"tools", "tool_choice"}:
            return False
        self._required_mode_rejected = True
        if audit is not None:
            audit["required_tool_choice_rejected"] = True
        return True

    def chat(self, messages, temperature=None):
        return self.create_message(messages).text

    def create_message(self, messages, tools=None, system=None, temperature=None,
                       max_tokens=None, on_progress=None, on_text_delta=None,
                       on_thinking_delta=None, cancel=None, reasoning_effort_override=None, require_tool=False):
        from openai import APIStatusError
        required = bool(require_tool and tools and not self._required_mode_rejected)
        params = self._params(messages, tools, system,
                              reasoning_effort_override or self._cfg.reasoning_effort,
                              require_tool=required)
        progress = StreamingTokenProgress(on_progress, 0)
        progress.emit(force=True)
        final = None
        request_id = None
        response_id = None
        response_usage = None
        http_status = None
        error_code = None
        outcome = "failed"
        reasoning = []
        completed_items = {}
        streamed_text = {}
        if cancel:
            cancel.raise_if_cancelled()
        audit = start_request()
        if audit is not None:
            audit.setdefault("profile_name", self._cfg.profile_name)
            client_request_id = f"agentlab-{audit['call_id']}-{audit['attempt']}"
            audit.update(client_request_id=client_request_id, **self._request_prefix.describe(params))
            params["extra_headers"] = {"X-Client-Request-Id": client_request_id}
        try:
            with self._stream(params, cancel, audit) as (stream, transport):
                response = getattr(stream, "response", None)
                http_status = getattr(response, "status_code", None)
                headers = getattr(response, "headers", None) or {}
                request_id = headers.get("x-request-id") or headers.get("x-openai-request-id")
                with close_on_cancel(cancel, stream):
                    for event in stream:
                        if cancel:
                            cancel.raise_if_cancelled()
                        kind = event.type
                        if kind == "codex.rate_limits":
                            observe_limits(audit, event=event)
                            continue
                        if kind == "response.metadata" and self._accept_turn_headers(getattr(event, "headers", None), audit):
                            if transport == "websocket":
                                self._websocket_scoped_turn = current_codex_turn()[0]
                                if audit is not None:
                                    audit["turn_state_socket_affinity"] = True
                        if kind in {"response.failed", "response.error", "error", "response.incomplete"}:
                            failed = getattr(event, "response", None)
                            response_id = getattr(failed, "id", None)
                            response_usage = getattr(failed, "usage", None)
                            error = getattr(failed, "error", None) or getattr(event, "error", None)
                            code = (_error_field(error, "code") or _error_field(event, "code")
                                    or _error_field(error, "type") or kind)
                            status = _error_field(event, "status")
                            event_status = status if type(status) is int else None
                            if http_status is None and event_status is not None:
                                http_status = status
                            request_id = (_error_field(event, "request_id") or _error_field(error, "request_id")
                                          or request_id)
                            retryable = transport == "websocket" and code in {
                                "previous_response_not_found", "websocket_connection_limit_reached",
                            }
                            # A successful HTTP handshake does not set the status of a stream error.
                            param = _error_field(error, "param") or _error_field(event, "param")
                            recovered = (self._recover_encrypted_history(code, event_status, params, audit)
                                         or self._unsupported_include(event_status, param, code, audit)
                                         or self._degrade_required_mode(required, event_status, param, audit))
                            if transport == "websocket" and (recovered or code == "websocket_connection_limit_reached"):
                                with suppress(Exception):
                                    self._websocket.close()
                            raise ChatGPTError(code, status=http_status, request_id=request_id,
                                param=param,
                                detail=_error_field(error, "message") or _error_field(event, "message"),
                                retryable=retryable or recovered)
                        if kind == "response.output_text.delta":
                            streamed_text.setdefault(event.output_index, []).append(event.delta)
                            if on_text_delta:
                                on_text_delta(event.delta)
                            progress.add_text(event.delta)
                        elif kind == "response.reasoning_summary_text.delta":
                            reasoning.append(event.delta)
                            if on_thinking_delta:
                                on_thinking_delta(event.delta)
                            progress.add_reasoning(event.delta)
                        elif kind == "response.function_call_arguments.delta":
                            progress.add_text(event.delta)
                        elif kind == "response.output_item.done":
                            completed_items[event.output_index] = event.item
                        elif kind == "response.completed":
                            final = event.response
                            response_id = getattr(final, "id", None)
                            response_usage = final.usage
            if final is not None and final.status == "completed":
                outcome = "completed"
            else:
                error_code = "stream_not_completed"
        except APIStatusError as exc:
            observe_limits(audit, error=exc)
            if audit is not None:
                audit["request_submitted"] = True
            request_id = exc.request_id or request_id
            http_status = exc.status_code
            if cancel:
                cancel.raise_if_cancelled()
            body = exc.body if isinstance(exc.body, dict) else {}
            error = body.get("error", body)
            code = error.get("code") if isinstance(error, dict) else None
            if not code and exc.status_code >= 500:
                code = "service_unavailable"
            if not code and exc.status_code == 429:
                code = "rate_limit_exceeded"
            error_code = code or "admission_denied"
            param = error.get("param") if isinstance(error, dict) else None
            recovered = (self._recover_encrypted_history(error_code, http_status, params, audit)
                         or self._unsupported_include(http_status, param, error_code, audit)
                         or self._degrade_required_mode(required, http_status, param, audit))
            raise ChatGPTError(error_code, status=exc.status_code,
                               request_id=exc.request_id,
                               param=param,
                               retry_after=_retry_after(exc), retryable=recovered) from None
        except Exception as exc:
            observe_limits(audit, error=exc)
            error_code = getattr(exc, "code", None) or type(exc).__name__
            http_status = http_status or _status_code(exc)
            # Closing an in-flight stream can manifest as an SDK/transport error.
            if cancel:
                cancel.raise_if_cancelled()
            raise
        finally:
            if audit is not None:
                emit_request_event("model.request.finished", {
                    **audit, "provider": self.provider, "model": self.model,
                    "actual_model": getattr(final, "model", None),
                    "service_tier": params.get("service_tier"),
                    "actual_service_tier": getattr(final, "service_tier", None),
                    "reasoning_effort": reasoning_effort_override or self._cfg.reasoning_effort,
                    "request_id": request_id, "response_id": response_id,
                    "http_status": http_status,
                    "status": "cancelled" if cancel and cancel.cancelled and outcome != "completed" else outcome,
                    "error_code": error_code,
                    **request_usage_fields(response_usage, provider="openai"),
                })
        if cancel:
            cancel.raise_if_cancelled()
        if final is None or final.status != "completed":
            raise ProviderStreamError("ChatGPT 流未完成；未提交工具调用或会话结果", retryable=False)
        output, calls, text = [], [], []
        from app.models.append_prefix import INSTRUCTION, tool_bindings
        bindings = (tool_bindings(messages, tools) if any(m.get(INSTRUCTION) for m in messages)
                    else {t["name"]: t["name"] for t in tools or []})
        call_ids = set()
        # Some streams omit output items from the terminal response. Only recover
        # after a successful completion, and never build tool calls from deltas.
        items = {index: item.model_dump(exclude_none=True)
                 for index, item in completed_items.items()}
        items.update({index: item.model_dump(exclude_none=True)
                      for index, item in enumerate(final.output or [])})
        for index, chunks in streamed_text.items():
            value = items.get(index)
            if value is None:
                items[index] = {"type": "message", "role": "assistant",
                    "content": [{"type": "output_text", "text": "".join(chunks)}]}
            elif value.get("type") == "message" and not any(
                    part.get("text") or part.get("refusal") for part in value.get("content") or []):
                value["content"] = [{"type": "output_text", "text": "".join(chunks)}]
        for index in sorted(items):
            value = items[index]
            output.append(value)
            if value["type"] == "message":
                for part in value.get("content") or []:
                    text.append(part.get("text") or part.get("refusal") or "")
            elif value["type"] == "function_call":
                if value["name"] not in bindings or value.get("namespace") not in {None, NAMESPACE}:
                    raise ProviderStreamError("ChatGPT 返回了未声明的工具或 namespace")
                if not value.get("call_id") or value["call_id"] in call_ids:
                    raise ProviderStreamError("ChatGPT 返回了缺失或重复的工具调用 ID；未执行工具")
                call_ids.add(value["call_id"])
                try:
                    arguments = json.loads(value["arguments"])
                    if not isinstance(arguments, dict):
                        raise ValueError()
                except ValueError:
                    raise ProviderStreamError("ChatGPT 返回了无效的工具参数；未执行工具") from None
                calls.append(ToolCall(id=value["call_id"], name=bindings[value["name"]], arguments=arguments))
        usage = final.usage
        if not calls and not any(text):
            raise ProviderStreamError("ChatGPT 已结束但没有返回文本或工具调用，不能判定任务完成")
        in_tokens = getattr(usage, "input_tokens", 0) or 0
        out_tokens = getattr(usage, "output_tokens", 0) or 0
        details = cache_usage(usage, provider="openai")
        reasoning_tokens = getattr(getattr(usage, "output_tokens_details", None), "reasoning_tokens", None)
        if isinstance(reasoning_tokens, int):
            details["reasoning_tokens"] = reasoning_tokens
        progress.set_usage(input_tokens=in_tokens, output_tokens=out_tokens, final=True)
        return ModelResponse(text="".join(text), tool_calls=calls, provider_payload=output,
            usage={"input_tokens": in_tokens, "output_tokens": out_tokens, **details},
            finish_reason=final.status, actual_model=final.model, reasoning="".join(reasoning))

    format_tool_results = staticmethod(OpenAIAdapter.format_tool_results)
