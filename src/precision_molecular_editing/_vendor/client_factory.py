"""Copied JSON-client factory subset; no external application dependency."""
from __future__ import annotations
import json,os
from typing import Any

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

def _select_json_provider(provider: str | None = None) -> str:
    # Credential presence is never a provider-selection policy. In particular,
    # an OpenAI key cannot silently replace missing DeepSeek configuration.
    return (provider or os.getenv("L1_PROVIDER") or "deepseek").casefold()

def build_json_client_from_config(provider: str | None = None, model_name: str | None = None,
                                  *, connect_timeout_seconds: float | None = None,
                                  read_timeout_seconds: float | None = None,
                                  max_retries: int | None = None) -> Any | None:
    """Return a configured JSON client without making a network request."""
    selected = _select_json_provider(provider)
    deepseek_key = os.getenv("DEEPSEEK_API_KEY")
    from precision_molecular_editing._vendor.policy import DEFAULT_L1_MODEL_NAME
    configured_model = model_name or os.getenv("MODEL_NAME") or DEFAULT_L1_MODEL_NAME
    timeout_config = resolve_l1_timeout_config(connect_timeout_seconds=connect_timeout_seconds,
                                               read_timeout_seconds=read_timeout_seconds,
                                               max_retries=max_retries)
    if selected == "deepseek" and deepseek_key:
        from precision_molecular_editing._vendor.deepseek_client import DeepSeekClient
        return ConfiguredJSONClient(DeepSeekClient(deepseek_key, **timeout_config), configured_model)
    return None
