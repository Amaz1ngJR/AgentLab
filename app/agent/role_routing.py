"""Select a role profile before constructing a client or sharing history."""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from app.config.loader import check_model_egress, load_config
from app.config.schemas import LLMConfig, valid_profile_name
from app.models.context_window import DEFAULT_CONTEXT_LIMIT, positive_int
from app.models.router import _PROVIDERS, build_model_router


class RouteError(ValueError):
    """Only stable reason codes may reach the collaboration log."""


def _config(parent) -> LLMConfig | None:
    return getattr(getattr(parent, "_adapter", None), "_cfg", None)


def _local(cfg: LLMConfig) -> bool:
    if cfg.provider not in _PROVIDERS or cfg.provider == "openai_chatgpt":
        return False
    try:
        target = urlsplit(cfg.base_url or "")
        port = target.port
    except ValueError:
        return False
    if target.scheme not in {"http", "https"} or target.hostname not in {"localhost", "127.0.0.1", "::1"}:
        return False
    host = "[::1]" if target.hostname == "::1" else target.hostname
    # Reject userinfo, malformed IPv6 suffixes and ambiguous ports.
    return target.netloc.lower() == (host if port is None else f"{host}:{port}")


def _destination(cfg: LLMConfig) -> tuple:
    return (cfg.provider, cfg.model, cfg.base_url, cfg.api_key, cfg.auth_token, cfg.chatgpt_account)


def _load(name: str) -> LLMConfig:
    if not valid_profile_name(name):
        raise RouteError("invalid_profile")
    try:
        cfg = load_config(profile_name=name)
        check_model_egress(cfg)
    except PermissionError:
        raise RouteError("egress_denied") from None
    except Exception:
        raise RouteError("profile_unavailable") from None
    if cfg.profile_name != name or cfg.provider not in _PROVIDERS or not cfg.model:
        raise RouteError("invalid_profile")
    return cfg


def _validate(source: LLMConfig, target: LLMConfig, required_tools: bool, context_chars: int):
    if source.profile_name == target.profile_name:
        if _destination(source) != _destination(target):
            raise RouteError("target_changed")
    elif not (_local(source) and _local(target)):
        raise RouteError("boundary_denied")
    if required_tools and ("tools" not in target.capabilities or "tools" in target.disabled_capabilities):
        raise RouteError("tools_unavailable")
    if not positive_int(target.max_tokens):
        raise RouteError("invalid_output_limit")
    # Avoid provider metadata probes during selection. Reserve the entire output
    # allowance and estimate one input token per character before final packing.
    limit = DEFAULT_CONTEXT_LIMIT if target.context_size is None else positive_int(target.context_size)
    if not limit or context_chars + target.max_tokens > limit:
        raise RouteError("context_limit")


@dataclass(frozen=True)
class Route:
    requested_profile: str | None
    actual_profile: str | None
    reason: str
    cross_model: bool
    _parent: Any = field(repr=False)
    _source: LLMConfig | None = field(repr=False)
    _target: LLMConfig | None = field(repr=False, default=None)

    def recheck(self) -> None:
        try:
            source = _config(self._parent)
            if source != self._source:
                raise RouteError("source_changed")
            if source is not None:
                check_model_egress(source)
            else:
                check = getattr(self._parent, "check_egress", None)
                if callable(check):
                    check()
        except RouteError:
            raise
        except Exception:
            raise RouteError("egress_denied") from None
        if self._target is not None and _load(self.actual_profile) != self._target:
            raise RouteError("target_changed")

    def open(self):
        self.recheck()
        try:
            if self._target is None:
                return self._parent.fork()
            return build_model_router(deepcopy(self._target))
        except Exception:
            raise RouteError("client_unavailable") from None


def select_route(parent, role: str, profiles: dict[str, list[str]], *, explicit=None,
                 required_tools=True, context_chars=0) -> Route:
    source = deepcopy(_config(parent))
    current = getattr(parent, "profile_name", None)
    if role not in profiles:
        if explicit is not None and explicit != current:
            raise RouteError("profile_not_allowed")
        return Route(current, current, "parent_fork", False, parent, source)

    candidates = profiles[role]
    if not isinstance(candidates, list) or not candidates:
        raise RouteError("no_candidates")
    if explicit is not None:
        if explicit not in candidates:
            raise RouteError("profile_not_allowed")
        candidates = [explicit]
    if source is None:
        raise RouteError("unknown_source")
    if type(context_chars) is not int or context_chars < 0:
        raise RouteError("context_limit")

    rejected = "no_candidates"
    for index, name in enumerate(candidates):
        try:
            target = _load(name)
            _validate(source, target, required_tools, context_chars)
        except RouteError as exc:
            rejected = str(exc)
            continue
        except (TypeError, ValueError):
            rejected = "invalid_profile"
            continue
        reason = "explicit" if explicit is not None else ("fallback" if index else "role_profile")
        requested = candidates[0] if valid_profile_name(candidates[0]) else None
        return Route(requested, name, reason, source.profile_name != name,
                     parent, source, deepcopy(target))
    raise RouteError(rejected)
