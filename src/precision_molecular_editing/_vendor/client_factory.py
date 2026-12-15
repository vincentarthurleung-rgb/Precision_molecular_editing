"""Multi-provider OpenAI-compatible JSON-client factory; no external application dependency."""
from __future__ import annotations

import json
import os
import re
import time
from typing import Any, Callable
from urllib.parse import urlsplit

PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "id": "deepseek",
        "label": "DeepSeek",
        "endpoint": "https://api.deepseek.com/v1/chat/completions",
        "env_key": "DEEPSEEK_API_KEY",
        "default_model": "deepseek-chat",
        "suggested_models": ["deepseek-chat", "deepseek-reasoner", "deepseek-flash"],
    },
    "openai": {
        "id": "openai",
        "label": "OpenAI",
        "endpoint": "https://api.openai.com/v1/chat/completions",
        "env_key": "OPENAI_API_KEY",
        "default_model": "gpt-4o-mini",
        "suggested_models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1", "o4-mini"],
    },
    "gemini": {
        "id": "gemini",
        "label": "Google Gemini",
        "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "env_key": "GEMINI_API_KEY",
        "default_model": "gemini-2.5-flash",
        "suggested_models": ["gemini-2.5-flash", "gemini-2.5-pro", "gemini-2.0-flash"],
    },
    "siliconflow": {
        "id": "siliconflow",
        "label": "硅基流动 (SiliconFlow)",
        "endpoint": "https://api.siliconflow.cn/v1/chat/completions",
        "env_key": "SILICONFLOW_API_KEY",
        "default_model": "deepseek-ai/DeepSeek-V3",
        "suggested_models": [
            "deepseek-ai/DeepSeek-V3",
            "deepseek-ai/DeepSeek-R1",
            "Qwen/Qwen2.5-72B-Instruct",
            "Qwen/Qwen3-32B",
        ],
    },
    "custom": {
        "id": "custom",
        "label": "自定义 OpenAI 兼容 / 中转站",
        "endpoint": "",
        "env_key": "LLM_API_KEY",
        "default_model": "",
        "suggested_models": [],
    },
}

ALL_SECRET_ENV_KEYS = (
    "DEEPSEEK_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "SILICONFLOW_API_KEY",
    "LLM_API_KEY",
    "CUSTOM_API_KEY",
    "V2_VISION_API_KEY",
    "SHZU_LIBRARY_PASSWORD",
    "PME_GITHUB_TOKEN",
    "GITHUB_TOKEN",
)


def list_provider_presets() -> list[dict[str, Any]]:
    return [dict(item) for item in PROVIDER_PRESETS.values()]


def _positive_number(value: Any, default: float) -> float:
    try:
        parsed = float(value)
        return parsed if parsed > 0 else default
    except (TypeError, ValueError):
        return default


def _nonnegative_int(value: Any, default: int) -> int:
    try:
        parsed = int(value)
        return parsed if parsed >= 0 else default
    except (TypeError, ValueError):
        return default


def resolve_l1_timeout_config(*, connect_timeout_seconds: float | None = None,
                              read_timeout_seconds: float | None = None,
                              max_retries: int | None = None) -> dict[str, Any]:
    """Resolve CLI values over environment values over conservative defaults."""
    connect = connect_timeout_seconds if connect_timeout_seconds is not None else os.getenv("L1_CONNECT_TIMEOUT_SECONDS")
    read = read_timeout_seconds if read_timeout_seconds is not None else (os.getenv("L1_READ_TIMEOUT_SECONDS") or os.getenv("L1_TIMEOUT_SECONDS"))
    retries = max_retries if max_retries is not None else os.getenv("L1_MAX_RETRIES")
    return {"connect_timeout_seconds": _positive_number(connect, 20.0),
            "read_timeout_seconds": _positive_number(read, 120.0),
            "max_retries": _nonnegative_int(retries, 2)}


def validate_api_base(api_base: str | None) -> str | None:
    if api_base is None:
        return None
    text = str(api_base).strip()
    if not text:
        return None
    if len(text) > 1024 or re.search(r"[\x00-\x1f\s\\]", text):
        raise ValueError("API 地址不能包含空白或非法字符")
    parsed = urlsplit(text)
    local = parsed.hostname in ("127.0.0.1", "localhost")
    if not parsed.hostname or parsed.username is not None or parsed.password is not None or parsed.query or parsed.fragment:
        raise ValueError("API 地址不能包含凭据、查询参数或片段")
    if parsed.scheme != "https" and not (local and parsed.scheme == "http"):
        raise ValueError("API 地址必须使用 HTTPS（本机 127.0.0.1 / localhost 允许 HTTP）")
    if local:
        netloc = "127.0.0.1" + (f":{parsed.port}" if parsed.port else "")
        text = parsed._replace(netloc=netloc).geturl()
    return text.rstrip("/")


def normalize_chat_endpoint(api_base: str) -> str:
    cleaned = validate_api_base(api_base)
    if not cleaned:
        raise ValueError("API 地址不能为空")
    parsed = urlsplit(cleaned)
    path = parsed.path.rstrip("/")
    if path.endswith("/chat/completions"):
        return cleaned
    if not path:
        return cleaned + "/v1/chat/completions"
    return cleaned + "/chat/completions"


def _select_json_provider(provider: str | None = None) -> str:
    # Credential presence is never a provider-selection policy.
    return (provider or os.getenv("L1_PROVIDER") or "deepseek").strip().casefold()


def _resolve_provider_api_key(selected: str) -> str | None:
    preset = PROVIDER_PRESETS.get(selected)
    if not preset:
        return None
    if selected == "custom":
        return os.getenv("LLM_API_KEY") or os.getenv("CUSTOM_API_KEY")
    return os.getenv(preset["env_key"])


def resolve_effective_endpoint(provider: str | None = None, api_base: str | None = None) -> str:
    """Resolve the exact chat completions endpoint and enforce official-key origin binding."""
    selected = _select_json_provider(provider)
    preset = PROVIDER_PRESETS.get(selected)
    if not preset:
        return ""
    if selected != "custom":
        if api_base and str(api_base).strip():
            norm = normalize_chat_endpoint(str(api_base))
            if norm != preset["endpoint"]:
                raise ValueError("内置服务商密钥仅绑定官方地址；如需中转站请切换为「自定义 OpenAI 兼容 / 中转站」")
        return preset["endpoint"]
    if not api_base or not str(api_base).strip():
        return ""
    return normalize_chat_endpoint(str(api_base))


def provider_key_status(provider: str | None = None, api_base: str | None = None) -> dict[str, Any]:
    selected = _select_json_provider(provider)
    preset = PROVIDER_PRESETS.get(selected)
    if not preset:
        return {
            "provider": selected,
            "label": selected,
            "env_key": "LLM_API_KEY",
            "configured": False,
            "local_no_key_ok": False,
            "endpoint": "",
        }
    try:
        endpoint = resolve_effective_endpoint(selected, api_base)
    except ValueError:
        endpoint = ""
    is_local = bool(endpoint and urlsplit(endpoint).hostname in ("127.0.0.1", "localhost"))
    has_key = bool(_resolve_provider_api_key(selected))
    endpoint_ready = bool(endpoint)
    return {
        "provider": selected,
        "label": preset["label"],
        "env_key": preset["env_key"],
        "configured": endpoint_ready and (has_key or is_local),
        "has_key": has_key,
        "local_no_key_ok": is_local,
        "endpoint": endpoint,
    }


class OpenAICompatibleJSONClient:
    """Generic OpenAI Chat Completions compatible JSON client (OpenAI/Gemini/SiliconFlow/Relay/Local)."""

    def __init__(
        self,
        endpoint: str,
        api_key: str | None = None,
        *,
        connect_timeout_seconds: float = 20.0,
        read_timeout_seconds: float = 120.0,
        max_retries: int = 2,
        sleep_fn=time.sleep,
    ):
        self.endpoint = normalize_chat_endpoint(endpoint)
        self.local = urlsplit(self.endpoint).hostname in ("127.0.0.1", "localhost")
        self.api_key = api_key
        if not self.api_key and not self.local:
            raise ValueError("缺少所选模型服务商的 API 密钥")
        self.connect_timeout_seconds = float(connect_timeout_seconds)
        self.read_timeout_seconds = float(read_timeout_seconds)
        self.max_retries = int(max_retries)
        self.sleep_fn = sleep_fn

    def extract_json_result(
        self,
        prompt: Any,
        model: str,
        temperature: float | None = 0.0,
        top_p: float | None = 1.0,
        max_tokens: int | None = None,
        max_retries: int | None = None,
        raw_response_sink: Callable[[bytes], Any] | None = None,
        **_: Any,
    ) -> Any:
        import httpx
        from precision_molecular_editing._vendor.deepseek_client import (
            DeepSeekExtractionError,
            JSONExtractionResult,
        )
        from precision_molecular_editing._vendor.json_response import (
            GenericJSONResponseError,
            parse_json_object_response,
        )

        messages = prompt if isinstance(prompt, list) else [{"role": "system", "content": prompt}]
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "response_format": {"type": "json_object"},
        }
        if temperature is not None:
            payload["temperature"] = temperature
        if top_p is not None:
            payload["top_p"] = top_p
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens

        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"

        retries = self.max_retries if max_retries is None else int(max_retries)
        timeout = httpx.Timeout(
            connect=self.connect_timeout_seconds,
            read=self.read_timeout_seconds,
            write=self.connect_timeout_seconds,
            pool=self.connect_timeout_seconds,
        )
        last_exception: Exception | None = None
        last_error = "unknown_error"
        last_raw: Any = None
        last_finish_reason: str | None = None
        last_status: int | None = None
        for attempt in range(retries + 1):
            try:
                with httpx.Client(timeout=timeout, trust_env=not self.local, follow_redirects=False) as client:
                    response = client.post(self.endpoint, json=payload, headers=headers)
                    response.raise_for_status()
                raw_bytes = response.content
                if raw_response_sink is not None:
                    raw_response_sink(raw_bytes)
                data = response.json()
                choice = data["choices"][0]
                last_finish_reason = choice.get("finish_reason")
                message = choice.get("message") or {}
                content = message.get("content")
                if isinstance(content, list):
                    content = "".join(
                        part.get("text", "") for part in content if isinstance(part, dict)
                    )
                last_raw = content
                parsed, warnings = parse_json_object_response(content or "")
                return JSONExtractionResult(
                    payload=parsed,
                    raw_response=response.text,
                    warnings=warnings,
                    usage=data.get("usage") or {},
                    finish_reason=last_finish_reason,
                )
            except (httpx.HTTPError, ValueError, KeyError, GenericJSONResponseError) as exc:
                last_exception = exc
                status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
                if isinstance(exc, httpx.TimeoutException):
                    err_type, retryable = "timeout", True
                elif isinstance(exc, httpx.HTTPStatusError):
                    err_type = f"http_{status}"
                    retryable = status in (429, 500, 502, 503, 504)
                elif isinstance(exc, httpx.TransportError):
                    err_type, retryable = "transport", True
                else:
                    err_type, retryable = "schema_parse_failure", False
                last_error = err_type
                last_status = status
                if attempt < retries and retryable:
                    self.sleep_fn(min(2.0 * (attempt + 1), 6.0))
                    continue
                raise DeepSeekExtractionError(
                    err_type,
                    f"模型接口调用失败（{err_type}）",
                    attempt + 1,
                    error_kind=err_type,
                    retryable=retryable,
                    raw_response=last_raw,
                    status_code=status,
                    finish_reason=last_finish_reason,
                    cause=exc,
                ) from exc
        raise DeepSeekExtractionError(
            last_error,
            f"模型接口调用失败（{last_error}）",
            retries + 1,
            error_kind=last_error,
            status_code=last_status,
            cause=last_exception,
        ) from last_exception


class ConfiguredJSONClient:
    def __init__(self, client: Any, model_name: str | None = None):
        self.client, self.model_name = client, model_name

    def extract_json(self, prompt: str, **kwargs: Any) -> dict[str, Any]:
        if self.model_name:
            kwargs["model"] = self.model_name
        return self.client.extract_json(prompt, **kwargs)

    def extract_json_result(self, prompt: str, **kwargs: Any) -> Any:
        if self.model_name:
            kwargs["model"] = self.model_name
        method = getattr(self.client, "extract_json_result", None)
        if method is None:
            payload = self.client.extract_json(prompt, **kwargs)
            from precision_molecular_editing._vendor.deepseek_client import JSONExtractionResult
            return JSONExtractionResult(payload=payload, raw_response=json.dumps(payload, ensure_ascii=False))
        return method(prompt, **kwargs)


def build_json_client_from_config(provider: str | None = None, model_name: str | None = None,
                                  *, api_base: str | None = None,
                                  connect_timeout_seconds: float | None = None,
                                  read_timeout_seconds: float | None = None,
                                  max_retries: int | None = None) -> Any | None:
    """Return a configured JSON client without making a network request."""
    selected = _select_json_provider(provider)
    preset = PROVIDER_PRESETS.get(selected)
    if not preset:
        return None
    from precision_molecular_editing._vendor.policy import DEFAULT_L1_MODEL_NAME
    configured_model = model_name or os.getenv("MODEL_NAME") or preset["default_model"] or DEFAULT_L1_MODEL_NAME
    timeout_config = resolve_l1_timeout_config(connect_timeout_seconds=connect_timeout_seconds,
                                               read_timeout_seconds=read_timeout_seconds,
                                               max_retries=max_retries)
    api_key = _resolve_provider_api_key(selected)
    endpoint = resolve_effective_endpoint(selected, api_base)
    if not endpoint:
        return None
    if selected == "deepseek":
        if not api_key:
            return None
        from precision_molecular_editing._vendor.deepseek_client import DeepSeekClient
        return ConfiguredJSONClient(DeepSeekClient(api_key, **timeout_config), configured_model)
    is_local = urlsplit(endpoint).hostname in ("127.0.0.1", "localhost")
    if not api_key and not is_local:
        return None
    return ConfiguredJSONClient(
        OpenAICompatibleJSONClient(endpoint, api_key, **timeout_config),
        configured_model,
    )
