from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.agent import role_routing as routing
from app.agent.role_routing import RouteError, select_route
from app.config.schemas import LLMConfig
from app.models.router import ModelRouter


@pytest.fixture
def registry(monkeypatch):
    monkeypatch.delenv("AGENTLAB_ALLOWED_MODEL_PROFILES", raising=False)
    monkeypatch.delenv("AGENTLAB_LOCAL_ONLY", raising=False)
    cfg = LLMConfig(provider="ollama", model="a", profile_name="root",
                    base_url="http://localhost:11434/v1", api_key="private", auth_token=None,
                    temperature=0.2, top_p=None, context_size=4096, timeout_seconds=10,
                    stream=False, max_tokens=512, capabilities=["chat", "tools"])
    profiles = {"root": cfg, "local": replace(cfg, profile_name="local", model="b")}
    monkeypatch.setattr(routing, "load_config", lambda profile_name: profiles[profile_name])
    return ModelRouter(SimpleNamespace(_cfg=cfg)), profiles


def test_unconfigured_role_forks_without_profile():
    parent = SimpleNamespace(fork=Mock())
    route = select_route(parent, "reader", {})
    assert not route.cross_model and route.open() is parent.fork.return_value
    parent.fork.assert_called_once_with()
    with pytest.raises(RouteError, match="profile_not_allowed"):
        select_route(parent, "reader", {}, explicit="local")


def test_ordered_fallback_and_isolated_clients(registry, monkeypatch):
    parent, configs = registry
    configs["weak"] = replace(configs["local"], profile_name="weak", disabled_capabilities=["tools"])
    monkeypatch.setattr(routing, "build_model_router", lambda cfg: ModelRouter(SimpleNamespace(_cfg=cfg)))
    roles = {"reader": ["missing", "weak", "local", "root"]}
    route = select_route(parent, "reader", roles)
    assert (route.requested_profile, route.actual_profile, route.reason) == ("missing", "local", "fallback")
    assert route.cross_model and "private" not in repr(route)
    first, second = route.open(), route.open()
    assert len({parent._cache_group, first._cache_group, second._cache_group}) == 3
    assert first._adapter._cfg is not second._adapter._cfg
    with pytest.raises(RouteError, match="tools_unavailable"):
        select_route(parent, "reader", roles, explicit="weak")
    assert select_route(parent, "reader", roles, required_tools=False).actual_profile == "weak"


@pytest.mark.parametrize("changes,reason", [
    ({"base_url": "https://cloud.invalid"}, "boundary_denied"),
    ({"base_url": "http://user@localhost"}, "boundary_denied"),
    ({"provider": "openai_chatgpt"}, "boundary_denied"),
    ({"capabilities": ["chat"]}, "tools_unavailable"),
    ({"max_tokens": 0}, "invalid_output_limit"),
    ({"context_size": 600}, "context_limit"),
    ({"profile_name": "root"}, "invalid_profile"),
])
def test_no_implicit_parent_fallback(registry, changes, reason):
    parent, configs = registry
    configs["local"] = replace(configs["local"], **changes)
    with pytest.raises(RouteError, match=reason):
        select_route(parent, "reader", {"reader": ["local"]}, context_chars=100)


@pytest.mark.parametrize("field", ["base_url", "provider", "model", "api_key", "auth_token", "chatgpt_account"])
def test_remote_requires_original_destination(registry, field):
    parent, configs = registry
    configs["root"].base_url = "https://cloud.invalid"
    roles = {"reader": ["root"]}
    assert not select_route(parent, "reader", roles).cross_model
    value = "openai" if field == "provider" else "changed"
    configs["root"] = replace(configs["root"], **{field: value})
    with pytest.raises(RouteError, match="target_changed"):
        select_route(parent, "reader", roles)


def test_recheck_before_open_and_send(registry, monkeypatch):
    parent, configs = registry
    route = select_route(parent, "reader", {"reader": ["local"]})
    builder = Mock()
    monkeypatch.setattr(routing, "build_model_router", builder)
    monkeypatch.setenv("AGENTLAB_ALLOWED_MODEL_PROFILES", "root")
    with pytest.raises(RouteError, match="egress_denied"):
        route.open()
    builder.assert_not_called()
    monkeypatch.delenv("AGENTLAB_ALLOWED_MODEL_PROFILES")
    route.open()
    configs["local"].api_key = "rotated"
    with pytest.raises(RouteError, match="^target_changed$"):
        route.recheck()


def test_loader_errors_are_not_exposed(registry, monkeypatch):
    parent, _ = registry
    load = Mock(side_effect=RuntimeError("private"))
    monkeypatch.setattr(routing, "load_config", load)
    with pytest.raises(RouteError, match="^profile_unavailable$"):
        select_route(parent, "reader", {"reader": ["../invalid", "local"]})
    load.assert_called_once_with(profile_name="local")
