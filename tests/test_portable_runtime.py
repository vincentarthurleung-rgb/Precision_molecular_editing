"""Offline acceptance tests. Real Chromium is exercised separately on clean installs."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, HTTPServer
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import threading

from fastapi.testclient import TestClient
import pytest

from precision_molecular_editing import cli, runtime
from precision_molecular_editing.downloads import config, web

ROOT = Path(__file__).resolve().parents[1]


@contextmanager
def listener(service):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/healthz" else 404)
            self.end_headers()
            self.wfile.write(json.dumps({"status": "ok", "service": service}).encode())

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.02,))
        worker.start()
        try:
            yield server.server_port
        finally:
            server.shutdown()
            worker.join()


@pytest.fixture
def checkout(tmp_path):
    for name in ("pyproject.toml", "requirements-downloads-tested.txt", "start.sh",
                 ".env.example", "configs/downloads.template.json", "scripts/bootstrap.py"):
        dest = tmp_path / name
        dest.parent.mkdir(exist_ok=True)
        shutil.copy2(ROOT / name, dest)
    shutil.copytree(ROOT / "src/precision_molecular_editing", tmp_path / "src/precision_molecular_editing")
    return tmp_path


def test_doctor_without_optional_tools_or_secrets(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(runtime, "PROJECT", tmp_path)
    monkeypatch.setattr(runtime, "chromium_status", lambda cache: {"status": "ready"})
    monkeypatch.setattr(shutil, "which", lambda name: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sensitive-token")
    monkeypatch.delenv("all_proxy", raising=False)
    monkeypatch.setenv("ALL_PROXY", "socks5://fake-user:fake-password@localhost:1080")
    with listener(runtime.SERVICE) as port:
        monkeypatch.setattr(sys, "argv", ["pme", "doctor", "--json", "--port", str(port)])
        assert cli.main() == 0
    output = capsys.readouterr().out
    assert not any(key in output for key in ("sensitive-token", "fake-user", "fake-password"))
    data = json.loads(output)
    assert data["port_status"] == "pme_running"
    assert data["stage2_tools"]["status"] == "optional_for_download_required_for_extraction"
    assert data["network_env"]["ALL_PROXY"] == {"type": "socks5", "present": True}
    assert data["config_and_secrets"]["api_key_configured"]


def test_doctor_without_site_packages(checkout):
    cfg = checkout / "invalid.json"
    cfg.write_text('{"secret-setting": "private-value"}')
    cmd = [sys.executable, "-S", "-m", "precision_molecular_editing", "--config", str(cfg), "doctor", "--json"]
    proc = subprocess.run(cmd, cwd=checkout, text=True, capture_output=True,
                          env={**os.environ, "PYTHONPATH": str(checkout/"src"), "PME_PROJECT_ROOT": str(checkout)})
    assert proc.returncode == 1
    assert "private-value" not in proc.stdout + proc.stderr
    report = json.loads(proc.stdout)
    assert not report["config_and_secrets"]["config_valid"]
    assert not report["packages"]["fastapi"]["ok"]


@pytest.mark.parametrize("service", [runtime.SERVICE, "other"])
def test_reuse_before_venv(checkout, service):
    with listener(service) as port:
        result = subprocess.run([checkout/"start.sh", "--no-browser", "--port", str(port)],
                                cwd=checkout.parent, capture_output=True, text=True, timeout=10)
    assert not (checkout / "work").exists()
    assert (checkout / ".env").stat().st_mode & 0o777 == 0o600
    assert not json.loads((checkout / "configs/downloads.json").read_text())["allow_fake_ip_dns"]
    if service == runtime.SERVICE:
        assert result.returncode == 0 and str(port) in result.stdout
    else:
        assert result.returncode != 0 and "--port" in result.stderr


def test_setup_stamp_in_zip_checkout(checkout, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(checkout))
    monkeypatch.setattr(sys, "path", sys.path.copy())
    spec = importlib.util.spec_from_file_location("bootstrap", checkout / "scripts/bootstrap.py")
    bootstrap = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bootstrap)
    calls = []

    def install(cmd, error):
        calls.append(cmd)
        if "venv" in cmd:
            bootstrap.PYTHON.parent.mkdir(parents=True)
            bootstrap.PYTHON.touch()
            (bootstrap.PYTHON.parent/"pip").touch()

    monkeypatch.setattr(bootstrap, "install", install)
    monkeypatch.setattr(bootstrap, "probe", lambda *args: {
        "packages": {"playwright": {"ok": True}}, "python": {}, "stage2_tools": {},
        "chromium": {"status": "ready", "version": "test"}})
    bootstrap.initialize(checkout)
    (checkout / ".env").write_text("DEEPSEEK_API_KEY=keep-me")
    cfg = checkout / "configs/downloads.json"
    cfg.write_text('{"port":9876}')
    bootstrap.setup(cfg, 9876, False)
    assert len(calls) == 2 and "pip" in calls[1]
    calls.clear()
    bootstrap.initialize(checkout)
    bootstrap.setup(cfg, 9876, False)
    assert not calls and not (checkout / ".git").exists()
    assert "keep-me" in (checkout / ".env").read_text()
    assert json.loads(cfg.read_text()) == {"port": 9876}
    (checkout / "requirements-downloads-tested.txt").write_text("# updated")
    bootstrap.setup(cfg, 9876, False)
    assert any("pip" in cmd for cmd in calls)


def test_missing_system_library_message(monkeypatch):
    from playwright import sync_api
    def fail():
        raise RuntimeError("error while loading shared libraries: libnss3.so: missing")
    monkeypatch.setattr(sync_api, "sync_playwright", fail)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", "/unused")
    result = runtime.chromium_status()
    assert result["status"] == "missing_system_libs"
    assert "libnss3.so" in result["libraries"]
    assert "install-deps chromium" in result["fix"]


def test_container_host_and_port_override(tmp_path, monkeypatch):
    import uvicorn
    monkeypatch.setattr(config, "PROJECT", tmp_path)
    monkeypatch.setattr(web, "PROJECT", tmp_path)
    cfg = tmp_path / "downloads.json"
    cfg.write_text('{"port": 9876}')
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: calls.append((app, kwargs)))
    monkeypatch.delenv("PME_CONTAINER_HOST", raising=False)
    web.serve(cfg, port=9988)
    assert calls[-1][1]["port"] == 9988 and calls[-1][1]["host"] == "127.0.0.1"
    with pytest.raises(ValueError):
        web.serve(cfg, host="0.0.0.0")
    monkeypatch.setenv("PME_CONTAINER_HOST", "1")
    web.serve(cfg)
    app, args = calls[-1]
    assert args["host"] == "0.0.0.0" and args["port"] == 9876
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/healthz", headers={"host": "192.168.1.2"}).status_code == 403
        assert client.get("/", headers={"host": "testserver"}).status_code == 403
        assert client.put("/api/settings", json={"max_calls": 8}).status_code == 200
    assert json.loads(cfg.read_text())["root"] == "outputs/downloads"
