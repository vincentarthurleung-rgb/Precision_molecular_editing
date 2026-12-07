from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

PROJECT = Path(os.environ.get("PME_PROJECT_ROOT", Path(__file__).resolve().parents[3])).resolve()
DEFAULTS = {
    "root": "outputs/downloads", "env_file": ".env", "mode": "papers", "inputs": [],
    "topic": "", "max_papers": 5, "max_results": 20, "max_calls": 10,
    "max_total_tokens": 30000, "model": "deepseek-flash", "max_output_tokens": 1200,
    "source_order": ["scholar", "publisher", "fallback"],
    "fallback_url": "https://sci-hub.st", "fallback_enabled": True,
    "proxy": "", "timeout_seconds": 25, "max_file_mb": 100,
    "max_browser_steps": 12, "request_interval_seconds": 3, "http_retries": 1,
    "browser_headless": True, "port": 8765,
    "agent_enabled": False,
    "allow_fake_ip_dns": False,
}


def validate(data):
    cfg = deepcopy(DEFAULTS)
    unknown = set(data) - set(cfg)
    if unknown:
        raise ValueError("未知配置项: " + ", ".join(sorted(unknown)))
    cfg.update(data)
    for key in ("agent_enabled", "fallback_enabled", "browser_headless", "allow_fake_ip_dns"):
        if type(cfg[key]) is not bool:
            raise ValueError(f"{key} 必须为布尔值")
    if not isinstance(cfg["model"], str) or not cfg["model"].strip() or len(cfg["model"]) > 200:
        raise ValueError("模型名称不能为空，且不能超过200字符")
    for k, hi in {"max_papers": 100, "max_results": 100, "max_calls": 1000,
                  "max_total_tokens": 10000000, "max_output_tokens": 8000,
                  "max_browser_steps": 100, "max_file_mb": 1000, "port": 65535,
                  "timeout_seconds": 120, "http_retries": 3}.items():
        if type(cfg[k]) is not int or not 1 <= cfg[k] <= hi:
            # Zero model calls is an explicit deterministic-only budget.
            if not (k in ("max_calls", "max_total_tokens", "http_retries") and type(cfg[k]) is int and cfg[k] == 0):
                raise ValueError(f"{k} 必须在 1..{hi} 范围内")
    if cfg["mode"] not in ("papers", "topic") or not isinstance(cfg["inputs"], list):
        raise ValueError("mode 必须为 papers/topic，inputs 必须为数组")
    if cfg["source_order"] not in (["scholar", "publisher", "fallback"], ["publisher", "scholar", "fallback"]):
        raise ValueError("备用来源必须排在 Scholar 和出版社之后")
    for key in ("fallback_url", "proxy"):
        if cfg[key] and (urlsplit(cfg[key]).scheme not in ("http", "https") or not urlsplit(cfg[key]).hostname):
            raise ValueError(f"无效的 {key}")
        if cfg[key] and urlsplit(cfg[key]).username:
            raise ValueError(f"{key} 不接受内嵌凭据，请使用本地环境代理")
    if not isinstance(cfg["request_interval_seconds"], (int, float)) or not 0 <= cfg["request_interval_seconds"] <= 60:
        raise ValueError("request_interval_seconds 必须在 0..60 范围内")
    for key in ("root", "env_file"):
        path = Path(cfg[key])
        cfg[key] = str((PROJECT / path).resolve() if not path.is_absolute() else path.resolve())
    if not Path(cfg["root"]).is_relative_to(PROJECT):
        raise ValueError("下载数据必须保存在本项目目录内")
    if cfg["env_file"] != str(PROJECT / ".env"):
        raise ValueError("仅使用本项目 .env")
    return cfg


def load(path):
    return validate(json.loads(Path(path).read_text()))


def public_settings(cfg):
    return {k: v for k, v in cfg.items() if k not in ("root", "env_file", "inputs", "topic", "mode")}
