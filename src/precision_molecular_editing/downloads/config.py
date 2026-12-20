from __future__ import annotations

import json
import os
from copy import deepcopy
from pathlib import Path
from urllib.parse import urlsplit

from .scope import normalize_bonds
from .._vendor.client_factory import PROVIDER_PRESETS, resolve_effective_endpoint, validate_api_base

PROJECT = Path(os.environ.get("PME_PROJECT_ROOT", Path(__file__).resolve().parents[3])).resolve()
DEFAULTS = {
    "root": "outputs/downloads", "env_file": ".env", "mode": "papers", "inputs": [],
    "topic": "", "max_papers": 0, "max_results": 0, "max_calls": 5000,
    "max_total_tokens": 50000000, "provider": "deepseek", "api_base": "",
    "model": "deepseek-flash", "max_output_tokens": 1200,
    "source_order": ["publisher", "scholar", "fallback"],
    "fallback_url": "https://sci-hub.st", "fallback_mirrors": [], "fallback_enabled": True,
    "proxy": "", "timeout_seconds": 25, "max_file_mb": 100,
    "max_browser_steps": 12, "request_interval_seconds": 3, "http_retries": 1,
    "browser_headless": True, "browser_shared_profile": True, "browser_cdp_url": "",
    "library_enabled": False, "library_url": "https://lib.shzu.edu.cn/",
    "library_institution": "Shihezi University",
    "port": 8765,
    "agent_enabled": False,
    "allow_fake_ip_dns": False,
}


TRIAGE_DEFAULTS = {
    "enabled": False, "target_domain": "molecular_skeletal_editing",
    "target_bond_edits": ["C-N", "C-O"],
    "intent_description": "分子骨架编辑的一手合成实验，关注目标键断裂、重排或单原子置换",
    "exclude_types": ["review", "perspective", "patent", "computational_only", "editorial", "book_chapter"],
    "require_concrete_yield": True, "require_si_pdf": True,
    "auto_approve_high_confidence": True, "dedup_against_reference_db": True,
    "reference_db_path": None,
}


def triage_profile(raw):
    if not isinstance(raw, dict) or set(raw) - TRIAGE_DEFAULTS.keys():
        raise ValueError("筛选规则包含无效字段")
    profile = {**deepcopy(TRIAGE_DEFAULTS), **raw}
    for key, default in TRIAGE_DEFAULTS.items():
        value = profile[key]
        if isinstance(default, bool) and type(value) is not bool:
            raise ValueError(f"{key} 必须为布尔值")
        if isinstance(default, str) and not (isinstance(value, str) and value.strip() and len(value) <= 800):
            raise ValueError(f"{key} 必须为非空短文本")
        if isinstance(default, list) and (not isinstance(value, list) or len(value) > 20 or
                not all(isinstance(v, str) and v.strip() and len(v) <= 50 for v in value)):
            raise ValueError(f"{key} 必须为短文本数组")
    if profile["enabled"]:
        profile["target_domain"] = profile["target_domain"].strip()
        profile["target_bond_edits"] = normalize_bonds(profile["target_domain"], profile["target_bond_edits"])
    path = profile["reference_db_path"]
    if path is not None:
        if not isinstance(path, str) or not path.endswith((".sqlite", ".sqlite3", ".db")):
            raise ValueError("参考库需要项目内 SQLite 文件")
        if not (PROJECT / path).resolve().is_relative_to(PROJECT):
            raise ValueError("参考库必须位于项目内")
    return profile


def validate(data):
    cfg = deepcopy(DEFAULTS)
    unknown = set(data) - set(cfg) - {"triage"}
    if unknown:
        raise ValueError("未知配置项: " + ", ".join(sorted(unknown)))
    cfg.update(data)
    if "triage" in cfg:
        cfg["triage"] = triage_profile(cfg["triage"])
    for key in ("agent_enabled", "fallback_enabled", "browser_headless", "allow_fake_ip_dns",
                "browser_shared_profile", "library_enabled"):
        if type(cfg[key]) is not bool:
            raise ValueError(f"{key} 必须为布尔值")
    if not isinstance(cfg["provider"], str) or cfg["provider"].strip().casefold() not in PROVIDER_PRESETS:
        raise ValueError("不支持的模型服务商：" + str(cfg["provider"]))
    cfg["provider"] = cfg["provider"].strip().casefold()
    if cfg["api_base"] is None:
        cfg["api_base"] = ""
    if not isinstance(cfg["api_base"], str):
        raise ValueError("API 地址必须为文本")
    cfg["api_base"] = validate_api_base(cfg["api_base"]) or ""
    if cfg["provider"] != "custom" and cfg["api_base"]:
        # Raises ValueError if a non-official api_base is paired with a built-in provider key.
        resolve_effective_endpoint(cfg["provider"], cfg["api_base"])
        cfg["api_base"] = ""
    if not isinstance(cfg["model"], str) or not cfg["model"].strip() or len(cfg["model"]) > 200:
        raise ValueError("模型名称不能为空，且不能超过200字符")
    for k, hi in {"max_papers": 10000, "max_results": 5000, "max_calls": 1_000_000,
                  "max_total_tokens": 10**10, "max_output_tokens": 32000,
                  "max_browser_steps": 100, "max_file_mb": 1000, "port": 65535,
                  "timeout_seconds": 120, "http_retries": 3}.items():
        if type(cfg[k]) is not int or not 1 <= cfg[k] <= hi:
            # 0 means unlimited for max_papers/max_results, and explicit zero-budget/no-retry for max_calls/tokens/retries.
            if not (k in ("max_papers", "max_results", "max_calls", "max_total_tokens", "http_retries") and type(cfg[k]) is int and cfg[k] == 0):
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
    cdp_url = (cfg.get("browser_cdp_url") or "").strip()
    if cdp_url:
        parsed_cdp = urlsplit(cdp_url)
        if (parsed_cdp.scheme != "http" or parsed_cdp.hostname not in ("127.0.0.1", "localhost")
                or not parsed_cdp.port or parsed_cdp.username is not None or parsed_cdp.password is not None
                or parsed_cdp.query or parsed_cdp.fragment):
            raise ValueError("browser_cdp_url 仅允许本机地址，如 http://127.0.0.1:9222")
        cfg["browser_cdp_url"] = f"http://127.0.0.1:{parsed_cdp.port}"
    else:
        cfg["browser_cdp_url"] = ""
    lib_url = (cfg.get("library_url") or "").strip()
    if not lib_url:
        lib_url = "https://lib.shzu.edu.cn/"
    parsed_lib = urlsplit(lib_url)
    if parsed_lib.scheme not in ("http", "https") or not parsed_lib.hostname or parsed_lib.username is not None:
        raise ValueError("无效的 library_url")
    cfg["library_url"] = lib_url
    lib_inst = (cfg.get("library_institution") or "").strip()
    if not lib_inst or len(lib_inst) > 200:
        raise ValueError("library_institution 不能为空且不能超过200字符")
    cfg["library_institution"] = lib_inst
    if not isinstance(cfg.get("fallback_mirrors"), list) or len(cfg["fallback_mirrors"]) > 10:
        raise ValueError("fallback_mirrors 必须为最多10个地址的数组")
    cleaned_mirrors = []
    for mirror in cfg["fallback_mirrors"]:
        if not isinstance(mirror, str) or not mirror.strip():
            raise ValueError("fallback_mirrors 包含无效地址")
        u = mirror.strip()
        parsed = urlsplit(u)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"无效的备用镜像地址: {u}")
        if parsed.username or parsed.password:
            raise ValueError("备用镜像地址不接受内嵌凭据")
        if u not in cleaned_mirrors:
            cleaned_mirrors.append(u)
    cfg["fallback_mirrors"] = cleaned_mirrors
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
    return {k: v for k, v in cfg.items() if k not in ("root", "env_file", "inputs", "topic", "mode", "triage")}
