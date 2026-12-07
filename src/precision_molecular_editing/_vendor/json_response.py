"""Copied provider-neutral JSON response parser."""
from __future__ import annotations
import json,re
from typing import Any

class GenericJSONResponseError(ValueError):
    def __init__(self, error_type: str, message: str, *, raw_response: Any = None, parsed_json_type: str = "unknown"):
        super().__init__(message); self.error_type = error_type; self.raw_response = raw_response; self.parsed_json_type = parsed_json_type

def _type_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, dict):
        return "dict"
    if isinstance(value, list):
        return "list"
    if isinstance(value, str):
        return "string"
    return type(value).__name__

def parse_json_object_response(value: Any) -> tuple[dict[str, Any], list[str]]:
    """Provider-neutral JSON parsing. This function knows nothing about L1 claims."""
    warnings: list[str] = []; raw = value
    if isinstance(value, str):
        text = value.strip()
        fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, flags=re.IGNORECASE | re.DOTALL)
        if fence:
            text = fence.group(1).strip(); warnings.append("json_response_markdown_fence_stripped")
        try:
            value = json.loads(text)
        except json.JSONDecodeError as exc:
            raise GenericJSONResponseError("json_parse_failed", str(exc), raw_response=raw, parsed_json_type="string") from exc
    if not isinstance(value, dict):
        raise GenericJSONResponseError("response_not_object", "LLM response JSON must be an object", raw_response=raw, parsed_json_type=_type_name(value))
    return value, warnings
