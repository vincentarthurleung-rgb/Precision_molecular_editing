"""Offline tests for multi-provider OpenAI-compatible model configuration (downloads & V2 independent)."""
from __future__ import annotations

import json
import httpx
import pytest
from fastapi.testclient import TestClient

from precision_molecular_editing._vendor.client_factory import (
    OpenAICompatibleJSONClient,
    build_json_client_from_config,
    normalize_chat_endpoint,
    provider_key_status,
)
from precision_molecular_editing.downloads.web import create_app


def test_normalize_chat_endpoint_and_validation():
    assert normalize_chat_endpoint("https://relay.example.com") == "https://relay.example.com/v1/chat/completions"
    assert normalize_chat_endpoint("https://relay.example.com/v1") == "https://relay.example.com/v1/chat/completions"
    assert normalize_chat_endpoint("https://relay.example.com/v1/chat/completions") == "https://relay.example.com/v1/chat/completions"
    assert normalize_chat_endpoint("http://localhost:11434/v1") == "http://127.0.0.1:11434/v1/chat/completions"
    with pytest.raises(ValueError):
        normalize_chat_endpoint("http://relay.example.com/v1")
    with pytest.raises(ValueError):
        normalize_chat_endpoint("https://user:pass@relay.example.com/v1")


def test_provider_isolation_and_client_building(monkeypatch):
    for key in ("DEEPSEEK_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "SILICONFLOW_API_KEY", "LLM_API_KEY", "CUSTOM_API_KEY"):
        monkeypatch.delenv(key, raising=False)

    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-test")
    # OpenAI key must never silently satisfy deepseek or gemini.
    assert build_json_client_from_config("deepseek", "deepseek-chat") is None
    assert build_json_client_from_config("gemini", "gemini-2.5-flash") is None
    oa = build_json_client_from_config("openai", "gpt-4o-mini")
    assert oa is not None
    assert isinstance(oa.client, OpenAICompatibleJSONClient)
    assert oa.client.endpoint == "https://api.openai.com/v1/chat/completions"
    assert oa.model_name == "gpt-4o-mini"

    monkeypatch.setenv("GEMINI_API_KEY", "gm-test")
    gm = build_json_client_from_config("gemini", "gemini-2.5-flash")
    assert gm is not None
    assert gm.client.endpoint == "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"

    monkeypatch.setenv("SILICONFLOW_API_KEY", "sf-test")
    sf = build_json_client_from_config("siliconflow", "deepseek-ai/DeepSeek-V3")
    assert sf is not None
    assert sf.client.endpoint == "https://api.siliconflow.cn/v1/chat/completions"

    # Custom remote relay requires LLM_API_KEY (or CUSTOM_API_KEY) + api_base.
    assert build_json_client_from_config("custom", "my-model", api_base="https://relay.example.com/v1") is None
    monkeypatch.setenv("LLM_API_KEY", "relay-key")
    relay = build_json_client_from_config("custom", "my-model", api_base="https://relay.example.com/v1")
    assert relay is not None
    assert relay.client.endpoint == "https://relay.example.com/v1/chat/completions"

    # Local custom endpoint (e.g. Ollama / vLLM) works without an API key.
    monkeypatch.delenv("LLM_API_KEY", raising=False)
    local_status = provider_key_status("custom", "http://127.0.0.1:11434/v1")
    assert local_status["configured"] is True
    assert local_status["local_no_key_ok"] is True
    local_client = build_json_client_from_config("custom", "qwen2.5:14b", api_base="http://127.0.0.1:11434/v1")
    assert local_client is not None


def test_openai_compatible_client_extract_json_result(monkeypatch):
    captured = {}

    class FakeResponse:
        status_code = 200
        content = json.dumps({
            "choices": [{"finish_reason": "stop", "message": {"content": '{"packet": {"ok": true}}'}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 8, "total_tokens": 20},
        }).encode("utf-8")
        text = content.decode("utf-8")

        def raise_for_status(self):
            return None

        def json(self):
            return json.loads(self.text)

    class FakeClient:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, json=None, headers=None):
            captured["url"] = url
            captured["json"] = json
            captured["headers"] = headers
            return FakeResponse()

    monkeypatch.setattr(httpx, "Client", FakeClient)
    client = OpenAICompatibleJSONClient("https://relay.example.com/v1", "sk-relay-secret")
    raw_seen = []
    res = client.extract_json_result(
        [{"role": "user", "content": "hi"}],
        model="gpt-4o-mini",
        max_tokens=200,
        raw_response_sink=raw_seen.append,
    )
    assert captured["url"] == "https://relay.example.com/v1/chat/completions"
    assert captured["json"]["model"] == "gpt-4o-mini"
    assert captured["headers"]["Authorization"] == "Bearer sk-relay-secret"
    assert res.payload == {"packet": {"ok": True}}
    assert res.usage["total_tokens"] == 20
    assert len(raw_seen) == 1


def test_independent_download_and_v2_provider_settings(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    monkeypatch.setenv("SILICONFLOW_API_KEY", "sf-secret-never-expose")
    monkeypatch.setenv("GEMINI_API_KEY", "gm-secret-never-expose")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)

    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app)

    # Configure downloads agent to use SiliconFlow.
    dl_put = client.put("/api/settings", json={
        "provider": "siliconflow",
        "api_base": "",
        "model": "deepseek-ai/DeepSeek-V3",
        "agent_enabled": True,
    })
    assert dl_put.status_code == 200
    dl_get = client.get("/api/settings")
    assert dl_get.status_code == 200
    dl_data = dl_get.json()
    assert dl_data["provider"] == "siliconflow"
    assert dl_data["model"] == "deepseek-ai/DeepSeek-V3"
    assert dl_data["api_key_configured"] is True
    assert dl_data["provider_label"] == "硅基流动 (SiliconFlow)"
    assert "SILICONFLOW_API_KEY" not in dl_get.text
    assert "sf-secret-never-expose" not in dl_get.text

    # Configure V2 text extraction independently to use Gemini.
    v2_put = client.put("/api/v2/settings", json={
        "model": {
            "enabled": True,
            "provider": "gemini",
            "api_base": None,
            "model": "gemini-2.5-flash",
            "max_calls": 15,
            "max_total_tokens": 50000,
        }
    })
    assert v2_put.status_code == 200
    v2_data = v2_put.json()
    assert v2_data["model"]["provider"] == "gemini"
    assert v2_data["model"]["model"] == "gemini-2.5-flash"
    assert v2_data["text_key_configured"] is True
    assert v2_data["text_provider_label"] == "Google Gemini"
    assert "GEMINI_API_KEY" not in v2_put.text
    assert "gm-secret-never-expose" not in v2_put.text

    # Confirm downloads settings remained SiliconFlow (fully independent).
    assert client.get("/api/settings").json()["provider"] == "siliconflow"
