"""Exercise OpenCode Go compatibility through Settings and the chat loop."""

import json

import httpx
from fastapi.testclient import TestClient
from openai import OpenAI
import pytest

from gateway import settings_store
from gateway.api import app
from src import main_flow, opencode_go, providers


LEGACY_BASE_URL = "https://opencode.ai/zen/go/v1/"


def test_saved_settings_show_replacement_without_changing_credentials(tmp_path, monkeypatch):
    path = tmp_path / "settings.json"
    settings = {
        "api_keys": {"opencode": "fixture-secret"},
        "provider_overrides": {"opencode": {"base_url": LEGACY_BASE_URL}},
        "provider_models": {
            "opencode": [{"id": "glm-5.2", "context_length": 123}, "deepseek-v4-pro"],
            "deepseek": ["deepseek-v4-flash"],
        },
        "other": {"agent": {"default_model": {"provider": "opencode", "model": "glm-5.2"}}},
    }
    path.write_text(json.dumps(settings), encoding="utf-8")
    monkeypatch.setattr(settings_store, "SETTINGS_PATH", path)
    monkeypatch.setattr(providers, "SETTINGS_PATH", path)

    mgr = providers.ProviderManager()
    mgr._reload_provider_clients()
    with mgr.get_client("opencode") as upstream:
        assert str(upstream.base_url).rstrip("/") == opencode_go.BASE_URL
        assert upstream.api_key == "fixture-secret"
        assert upstream.timeout.connect == 30.0
        assert upstream.timeout.read == 300.0

    client = TestClient(app)
    result = client.get("/api/settings").json()
    assert result["api_keys"]["opencode"] is True
    assert result["provider_models"]["opencode"] == [{"id": "glm-5.3"}, "deepseek-v4-pro"]
    assert result["provider_models"]["deepseek"] == ["deepseek-v4-flash"]
    assert result["other"]["agent"]["default_model"]["model"] == "glm-5.3"
    assert client.get("/api/providers").json()["default"] == "opencode::glm-5.3"
    assert json.loads(path.read_text(encoding="utf-8")) == settings


def test_discover_go_chat_models_and_nested_limits(monkeypatch):
    monkeypatch.setenv("OPENCODE_API_KEY", "fixture-secret")
    original_client = httpx.AsyncClient

    def catalog(request):
        assert str(request.url) == opencode_go.MODELS_URL
        assert "Authorization" not in request.headers
        return httpx.Response(200, json={"data": [
            {"id": "minimax-m3", "type": "chat", "limit": {"context": 1000, "output": 100}},
            {"id": "text-embedding-3-small", "type": "embedding"},
            {"id": "jev-1.14", "type": "decision"},
        ]})

    def mock_client(**kwargs):
        return original_client(transport=httpx.MockTransport(catalog), **kwargs)

    monkeypatch.setattr(httpx, "AsyncClient", mock_client)
    result = TestClient(app).get("/api/discover-models", params={"provider_id": "opencode"})
    assert result.json() == {
        "models": [{"id": "minimax-m3", "context_length": 1000, "max_completion_tokens": 100}],
        "total": 1,
    }


@pytest.mark.parametrize(("effort", "expected"), [(None, None), ("low", "low"), ("high", "high"),
                                                  ("max", "max"), ("medium", None), ({"value": "low"}, None)])
def test_chat_sends_stable_session_and_current_model(tmp_path, monkeypatch, effort, expected):
    requests = []
    config_path = tmp_path / "settings.json"
    config_path.write_text(json.dumps({"provider_models": {"opencode": [
        "older-model", {"id": "glm-5.3", "reasoning_effort": effort, "max_completion_tokens": 8192},
    ]}}), encoding="utf-8")
    monkeypatch.setattr(providers, "SETTINGS_PATH", config_path)

    def stream(request):
        requests.append(request)
        payload = {
            "id": "fixture-chat",
            "object": "chat.completion.chunk",
            "created": 0,
            "model": "glm-5.3",
            "choices": [{"index": 0, "delta": {"content": "Ready"}, "finish_reason": "stop"}],
        }
        return httpx.Response(
            200, text=f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n",
            headers={"Content-Type": "text/event-stream"},
        )

    sdk = OpenAI(
        api_key="fixture-secret",
        base_url=opencode_go.BASE_URL,
        http_client=httpx.Client(transport=httpx.MockTransport(stream)),
    )
    monkeypatch.setattr(main_flow.provider_manager, "get_client", lambda _: sdk)
    monkeypatch.setattr(main_flow.provider_manager, "get_config", lambda _: {"base_url": LEGACY_BASE_URL})
    monkeypatch.setattr(main_flow, "prefetch_primary_tools", lambda: None)
    monkeypatch.setattr(main_flow, "record_api_call", lambda *args, **kwargs: None)
    messages = [{"role": "system", "content": "test"}]
    tools = [{"type": "function", "function": {"name": "check", "parameters": {"type": "object"}}}]

    with sdk:
        for session in ("first-chat", "first-chat", "second-chat"):
            messages.append({"role": "user", "content": "Reply Ready"})
            results = list(main_flow.generate_chat_responses_stream_native(
                messages, provider_id="opencode", model="glm-5.2",
                conversation_id=session, tools_override=tools, max_iterations=1,
            ))
            assert results[-1]["status"] == "completed"
            assert results[-1]["messages"][-1]["content"] == "Ready"

    assert [req.headers["x-opencode-session"] for req in requests] == [
        "first-chat", "first-chat", "second-chat",
    ]
    for request in requests:
        assert str(request.url) == f"{opencode_go.BASE_URL}/chat/completions"
        assert request.headers["User-Agent"] == "AuroraCoder"
        assert request.headers["Authorization"] == "Bearer fixture-secret"
        payload = json.loads(request.content)
        assert payload["model"] == "glm-5.3" and payload["max_tokens"] == 8192
        if expected is None:
            assert "reasoning_effort" not in payload
        else:
            assert payload["reasoning_effort"] == expected


def test_reasoning_effort_support_is_scoped_to_open_code_go_glm():
    assert opencode_go.supports_reasoning_effort(LEGACY_BASE_URL, "glm-5.3")
    assert opencode_go.supports_reasoning_effort(opencode_go.BASE_URL, "glm-5.3-flash")
    assert not opencode_go.supports_reasoning_effort(opencode_go.BASE_URL, "kimi-k3")
    assert not opencode_go.supports_reasoning_effort("https://example.invalid/v1", "glm-5.3")
