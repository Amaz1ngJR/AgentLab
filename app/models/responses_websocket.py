"""Connection-local continuations for the public stateless Responses API."""
from __future__ import annotations

import json
import platform
import re
import socket
import threading
import time
from contextlib import contextmanager
from urllib import request

from app.agent.cancel import close_on_cancel
from app.models.openai_adapter import ProviderStreamError

_TERMINAL = {"response.completed", "response.failed", "response.incomplete", "response.error", "error"}


def _windows_websocket_proxy(host: str) -> str | None:
    if not isinstance(host, str) or request.getproxies_environment():
        return None

    import winreg

    proxies = request.getproxies_registry()
    proxy = proxies.get("socks") or proxies.get("https")
    if not proxy:
        return None
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            bypass = str(winreg.QueryValueEx(key, "ProxyOverride")[0])
    except OSError:
        return None
    entries = bypass.split(";")
    if "" not in entries:
        return None

    # urllib on Windows treats an empty entry as a regex that matches every host.
    # Match the remaining exclusions before overriding WebSocket proxy discovery.
    ip_patterns = []
    for entry in filter(None, entries):
        if entry == "<local>":
            if "." not in host:
                return None
            continue
        pattern = re.escape(entry).replace(r"\*", ".*").replace(r"\?", ".")
        if re.match(pattern, host, re.IGNORECASE):
            return None
        if re.fullmatch(r"[0-9.*?]+", entry):
            ip_patterns.append(pattern)
    if ip_patterns:
        try:
            address = socket.gethostbyname(host)
        except OSError:
            pass
        else:
            if any(re.match(pattern, address) for pattern in ip_patterns):
                return None
    if proxies.get("socks") and proxy.startswith("http://"):
        return "socks5h://" + proxy.removeprefix("http://")
    return proxy


def _transport_error(message, exc, audit, *, phase):
    error_type = type(exc).__name__
    close_codes = {}
    for direction in ("rcvd", "sent"):
        code = getattr(getattr(exc, direction, None), "code", None)
        if isinstance(code, int):
            close_codes[direction] = int(code)
    if audit is not None:
        audit.update(websocket_failure_phase=phase, websocket_exception_type=error_type)
        if close_codes:
            audit["websocket_close_codes"] = close_codes
    details = [error_type, *(f"{direction}={code}" for direction, code in close_codes.items())]
    from websockets.exceptions import ConnectionClosed

    return ProviderStreamError(
        f"{message} ({', '.join(details)})",
        retryable=phase == "receive_timeout" or isinstance(exc, (OSError, EOFError, ConnectionClosed)),
    )


class ResponsesWebSocket:
    def __init__(self):
        self.connection = None
        self.anchor = None
        self._last_activity = 0.0

    def open(self, client, timeout, *, extra_headers=None):
        transport = getattr(self.connection, "_connection", None)
        if transport is not None:
            try:
                if isinstance(getattr(transport, "close_code", None), int) or (
                    time.monotonic() - self._last_activity >= 20
                    and not transport.ping().wait(min(2, timeout))
                ):
                    self.close()
            except Exception:
                # This probe runs before response.create, so replacing the
                # connection cannot replay an admitted model request.
                try:
                    self.close()
                except Exception:
                    pass
        if self.connection is None:
            options = {"open_timeout": timeout, "close_timeout": 1, "ping_interval": None}
            if platform.system() == "Windows" and (proxy := _windows_websocket_proxy(client.base_url.host)):
                options["proxy"] = proxy
            self.connection = client.responses.connect(
                max_retries=0, websocket_connection_options=options,
                **({"extra_headers": extra_headers} if extra_headers else {}),
            ).__enter__()
            self._last_activity = time.monotonic()
            return True
        return False

    def response_headers(self):
        socket_transport = getattr(self.connection, "_connection", None)
        return getattr(getattr(socket_transport, "response", None), "headers", None)

    def close(self):
        connection, self.connection = self.connection, None
        self.anchor = None
        if connection is not None:
            connection.close()

    @contextmanager
    def stream(self, params, *, cancel, timeout, encode_output, audit):
        connection = self.connection
        inputs = params["input"]
        settings = {key: value for key, value in params.items()
                    if key not in {"input", "stream", "extra_headers"}}
        payload = {"type": "response.create", **settings, "input": inputs}
        anchor, self.anchor = self.anchor, None
        full_context_reason = "no_connection_anchor"
        if anchor is not None:
            response_id, old_settings, previous = anchor
            if settings != old_settings:
                full_context_reason = "settings_changed"
            elif len(inputs) <= len(previous) or inputs[:len(previous)] != previous:
                full_context_reason = "input_not_appended"
            elif (isinstance(tool_choice := params.get("tool_choice"), dict)
                  and tool_choice.get("type") == "allowed_tools"
                  and not params.get("tools")
                  and any(item.get("type") == "compaction" for item in previous)):
                # A continuation can lose the additional_tools declarations
                # from compacted history while still validating tool_choice.
                full_context_reason = "compacted_tool_history"
            else:
                payload.update(previous_response_id=response_id, input=inputs[len(previous):])
                full_context_reason = None

        if audit is not None:
            audit.update(transport="websocket", sent_input_items=len(payload["input"]),
                         continued_response_id=payload.get("previous_response_id"),
                         full_context_reason=full_context_reason)

        terminal = None
        last_activity = time.monotonic()

        def events():
            nonlocal terminal, last_activity
            while True:
                try:
                    event = connection.recv()
                except Exception as exc:
                    phase = "receive"
                    message = "Responses WebSocket interrupted after submission"
                    if timed_out.is_set():
                        phase = "receive_timeout"
                        message = "Responses WebSocket timed out waiting for a stream event"
                    raise _transport_error(message, exc, audit, phase=phase) from exc
                last_activity = time.monotonic()
                if event.type in _TERMINAL:
                    terminal = event
                yield event
                if terminal is not None:
                    return

        finished = threading.Event()
        timed_out = threading.Event()

        def timeout_close():
            remaining = timeout
            while not finished.wait(remaining):
                remaining = last_activity + timeout - time.monotonic()
                if remaining > 0:
                    continue
                timed_out.set()
                try:
                    connection.close()
                except Exception:
                    pass
                return

        watchdog = threading.Thread(target=timeout_close, name="agentlab-websocket-timeout", daemon=True)
        watchdog.start()
        try:
            with close_on_cancel(cancel, connection):
                if cancel is not None:
                    cancel.raise_if_cancelled()
                try:
                    connection.send_raw(json.dumps(payload, ensure_ascii=False))
                except Exception as exc:
                    raise _transport_error("Responses WebSocket send interrupted", exc, audit, phase="send") from exc
                if audit is not None:
                    audit["request_submitted"] = True
                yield events()
            response = getattr(terminal, "response", None)
            if (getattr(terminal, "type", None) == "response.completed"
                    and getattr(response, "status", None) == "completed"
                    and getattr(response, "id", None) and getattr(response, "output", None)):
                output = encode_output([item.model_dump(exclude_none=True) for item in response.output])
                if output and self.connection is connection:
                    self.anchor = (response.id, settings, inputs + output)
        finally:
            finished.set()
            self._last_activity = last_activity
            if terminal is None or timed_out.is_set() or (cancel is not None and cancel.cancelled):
                try:
                    self.close()
                except Exception:
                    pass
