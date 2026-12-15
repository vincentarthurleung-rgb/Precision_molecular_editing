"""Route image nodes to an explicitly selected multimodal endpoint under one ledger."""
import json
import os
from urllib.parse import urlsplit

import httpx

from .._vendor.client_factory import build_json_client_from_config
from .._vendor.deepseek_client import JSONExtractionResult
from ..downloads.config import PROJECT
from ..incremental_model import IncrementalModel
from ..model import load_env


class VisionClient:
    def __init__(self, settings):
        self.url = settings.get("vision_endpoint") or ""
        self.model = settings.get("vision_model")
        url = urlsplit(self.url)
        self.local = url.hostname == "127.0.0.1"
        if (not self.model or not url.hostname or url.username is not None or url.query or url.fragment
                or not (url.scheme == "https" or self.local and url.scheme == "http")):
            raise ValueError("请指定 vision_model 和支持图像的 HTTPS 或本机 Chat Completions 完整地址")
        self.headers = {}
        if not self.local:
            key = os.getenv("V2_VISION_API_KEY")
            if not key:
                raise ValueError("缺少 V2_VISION_API_KEY")
            self.headers["Authorization"] = "Bearer " + key

    def extract_json_result(self, messages, *, max_tokens, raw_response_sink, **kwargs):
        body = {"model": self.model, "messages": messages, "max_tokens": max_tokens,
                "response_format": {"type": "json_object"}, "temperature": 0}
        with httpx.Client(timeout=180, trust_env=not self.local, follow_redirects=False) as client:
            response = client.post(self.url, json=body, headers=self.headers)
            response.raise_for_status()
        raw_response_sink(response.content)
        data = response.json()
        choice = data["choices"][0]
        return JSONExtractionResult(payload=json.loads(choice["message"]["content"]), raw_response=response.text,
                                    usage=data.get("usage") or {}, finish_reason=choice.get("finish_reason"))


class ModelRunner:
    def __init__(self, root, settings, tasks):
        if settings.get("enabled") is not True:
            raise ValueError("请显式启用 model.enabled 并配置模型和调用预算")
        if (PROJECT/".env").is_file():
            load_env(PROJECT/".env")
        self.vision = VisionClient(settings) if any(t["images"] for t in tasks) else None
        if any(not t["images"] for t in tasks) and not build_json_client_from_config(
                settings.get("provider"), settings.get("model"), api_base=settings.get("api_base")):
            raise ValueError("未配置所选文本模型服务商的密钥或接口地址")
        limits = {"max_calls": 10, "max_total_tokens": 30000, **settings}
        if any(type(limits[k]) is not int or limits[k] < 0 for k in ("max_calls", "max_total_tokens")):
            raise ValueError("模型预算必须为非负整数")
        self.runner = IncrementalModel({"paper_key": "v2", "node_cache": root/"model", "env_file": None, "model": limits})

    def request(self, task):
        if task["images"]:
            task = {**task, "model_dependencies": {"vision_model": self.vision.model, "endpoint": self.vision.url}}
            return self.runner.request(task, client=self.vision)
        return self.runner.request(task)

    def stats(self):
        return self.runner.stats()
