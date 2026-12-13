"""Local runtime diagnostics. Importable before installing third-party packages."""
import http.client
import importlib
import importlib.metadata
import importlib.util
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import socket
import stat
import sys

from .downloads.config import PROJECT, load

LOCAL = "127.0.0.1"
SERVICE = "precision-molecular-editing"
VENV_FIX = "sudo apt update && sudo apt install -y python3-venv"
LIB_FIX = "sudo work/venv/bin/python -m playwright install-deps chromium"
TOOLS_FIX = "sudo apt install -y poppler-utils tesseract-ocr"
PACKAGES = {
    "httpx": "httpx", "jsonschema": "jsonschema", "rdkit": "rdkit",
    "fastapi": "fastapi", "uvicorn": "uvicorn", "playwright": "playwright",
    "pypdf": "pypdf", "bs4": "beautifulsoup4", "jwt": "PyJWT",
    "python_multipart": "python-multipart",
}


def port_number(value):
    number = int(value)
    if not 1 <= number <= 65535:
        raise ValueError("端口必须在 1..65535 之间")
    return number


def port_status(port, timeout=0.7):
    # Never send a local health probe to a proxy or follow a redirect.
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((LOCAL, port))
            return "free"
        except OSError:
            pass
    client = http.client.HTTPConnection(LOCAL, port, timeout=timeout)
    try:
        client.request("GET", "/healthz")
        response = client.getresponse()
        if response.status == 200:
            body = json.loads(response.read(4096))
            if isinstance(body, dict) and body.get("status") == "ok" and body.get("service") == SERVICE:
                return "pme_running"
    except (OSError, http.client.HTTPException, ValueError, RecursionError):
        pass
    finally:
        client.close()
    return "occupied_by_other"


def network_env():
    result = {}
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        value = os.getenv(key.lower(), os.getenv(key, ""))
        scheme = value.partition("://")[0].lower()
        kind = scheme if scheme in ("http", "https", "socks4", "socks5", "socks5h") else "other"
        result[key] = {"present": bool(value), "type": kind if value and key != "NO_PROXY" else None}
    return result


def config_status(path):
    env = PROJECT / ".env"
    cfg = Path(path) if path else PROJECT / "configs/downloads.json"
    info = {"env_exists": env.is_file(), "env_mode": None, "env_0600": False,
            "api_key_configured": bool(os.getenv("DEEPSEEK_API_KEY")),
            "config_exists": cfg.is_file(), "config_valid": False}
    if info["env_exists"]:
        try:
            info["env_mode"] = format(stat.S_IMODE(env.stat().st_mode), "04o")
            info["env_0600"] = info["env_mode"] == "0600"
            for line in env.read_text().splitlines():
                key, _, raw = line.strip().removeprefix("export ").partition("=")
                if key.strip() == "DEEPSEEK_API_KEY":
                    info["api_key_configured"] = bool(os.getenv(key.strip(), " ".join(shlex.split(raw, comments=True))))
                    break
        except (OSError, ValueError):
            info["env_error"] = True
    try:
        port = load(cfg)["port"]
        info["config_valid"] = True
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        port = 8765
    return info, port


def package_status():
    packages = {}
    for module, dist in PACKAGES.items():
        try:
            if module == "rdkit":
                from rdkit import rdBase
                version = rdBase.rdkitVersion
            else:
                importlib.import_module(module)
                version = importlib.metadata.version(dist)
            packages[module] = {"ok": True, "version": version}
        except Exception:
            # Import errors can contain local paths, configuration or credentials.
            packages[module] = {"ok": False, "version": None}
    return packages


def browser_signature(executable):
    """Invalidate a bootstrap smoke test when Chromium or the system linker changes."""
    chrome = Path(executable)
    folder = next((p for p in chrome.parents if p.name.startswith("chromium-") and p.name[9:].isdigit()), None)
    if folder is None:
        return None
    directory = folder.with_name(folder.name.replace("chromium-", "chromium_headless_shell-"))
    shell = next((p for p in directory.glob("*/*headless*shell") if p.is_file() and os.access(p, os.X_OK)), None)
    if not shell:
        return None
    paths = [chrome, shell, Path("/etc/ld.so.cache")]
    return {str(path): path.stat().st_mtime_ns for path in paths if path.is_file()}


def chromium_status(cache=None):
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(PROJECT / "work/download_browser"))
    missing = {"status": "missing_binary", "fix": "bash scripts/setup_downloads.sh"}
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as engine:
            executable = engine.chromium.executable_path
            if not os.access(executable, os.X_OK):
                return missing
            signature = browser_signature(executable) if cache else None
            if signature and cache.is_file():
                try:
                    previous = json.loads(cache.read_text())
                    if previous["signature"] == signature:
                        return {"status": "ready", "version": previous["version"]}
                except (OSError, ValueError, TypeError, KeyError):
                    pass
            browser = engine.chromium.launch(headless=True, timeout=15000)
            try:
                if signature:
                    cache.write_text(json.dumps({"signature": signature, "version": browser.version}))
                return {"status": "ready", "version": browser.version}
            finally:
                browser.close()
    except ImportError:
        return {"status": "missing_playwright", "fix": "bash scripts/setup_downloads.sh"}
    except Exception as exc:
        message = str(exc)
        libs = sorted(set(re.findall(r"\blib[\w+.-]+\.so(?:\.\d+)*", message)))
        if libs or "shared libraries" in message or "missing dependencies" in message.lower():
            return {"status": "missing_system_libs", "libraries": libs, "fix": LIB_FIX}
        if "Executable doesn't exist" in message:
            return missing
        return {"status": "launch_failed", "fix": "bash scripts/setup_downloads.sh --reinstall"}


def report(path=None, port=None, *, browser_cache=None):
    python = {"version": platform.python_version(), "supported": sys.version_info >= (3, 10)}
    for module in ("venv", "ensurepip"):
        python[module] = importlib.util.find_spec(module) is not None
    if not python["venv"] or not python["ensurepip"]:
        python["fix"] = VENV_FIX
    config, default_port = config_status(path)
    packages = package_status()
    browser = chromium_status(browser_cache)
    tools = {name: shutil.which(name) for name in ("pdftotext", "pdftoppm", "tesseract")}
    if not all(tools.values()):
        tools.update(status="optional_for_download_required_for_extraction", fix=TOOLS_FIX)
    else:
        tools["status"] = "ready"
    port = port if port is not None else default_port
    status = port_status(port)
    ready = (python["supported"] and "fix" not in python and browser["status"] == "ready"
             and all(item["ok"] for name, item in packages.items() if name != "jwt")
             and (path is None or config["config_valid"]) and status != "occupied_by_other")
    return {"ok": ready, "python": python, "packages": packages, "chromium": browser,
            "stage2_tools": tools, "network_env": network_env(), "config_and_secrets": config,
            "port": port, "port_status": status}


def doctor(path=None, port=None, as_json=False):
    data = report(path, port)
    if as_json:
        print(json.dumps(data, ensure_ascii=False))
    else:
        for key, value in data.items():
            print(key, json.dumps(value, ensure_ascii=False))
        if not data["ok"]:
            print("请检查配置和端口，缺少运行依赖时执行 bash scripts/setup_downloads.sh")
    return 0 if data["ok"] else 1
