"""Offline tests for Ubuntu desktop shell, .desktop registration, and safe Git/ZIP updater."""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import sys
import zipfile

from fastapi.testclient import TestClient
import pytest

from precision_molecular_editing import desktop, updater
from precision_molecular_editing.downloads.web import create_app


def _seed_preserved_files(root: Path) -> dict[Path, bytes]:
    preserved = {
        root / ".env": b"DEEPSEEK_API_KEY=secret-do-not-overwrite\n",
        root / "configs/downloads.json": b'{"port": 8765, "max_papers": 9}\n',
        root / "configs/v2.json": b'{"device": "cuda:0"}\n',
        root / "outputs/downloads/test.pdf": b"%PDF-1.4 sample\n",
        root / "weights/molscribe.pth": b"weights-bytes",
    }
    for path, data in preserved.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return preserved


def test_install_desktop_writes_valid_entry_and_shortcut(tmp_path):
    script = Path(__file__).resolve().parents[1] / "scripts/install_desktop.py"
    import importlib.util
    spec = importlib.util.spec_from_file_location("test_install_desktop", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    apps = tmp_path / "apps"
    desk = tmp_path / "Desktop"
    desk.mkdir()
    proj = tmp_path / "proj"
    (proj / "scripts").mkdir(parents=True)
    (proj / "scripts/launch_desktop.sh").write_text("#!/usr/bin/env bash\n", encoding="utf-8")

    result = mod.install_desktop(proj, applications_dir=apps, shortcut_dir=desk, create_shortcut=True)
    entry = Path(result["desktop_entry"]).read_text(encoding="utf-8")
    assert "Terminal=false" in entry
    assert "StartupWMClass=PrecisionMolecularEditing" in entry
    assert str(proj / "scripts/launch_desktop.sh") in entry
    assert Path(result["desktop_shortcut"]).is_file()


def test_desktop_manages_server_lifecycle_and_chromium(tmp_path, monkeypatch):
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.parent.mkdir(parents=True)
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")
    (tmp_path / "work/download_browser/chromium-123/chrome-linux").mkdir(parents=True)
    chrome = tmp_path / "work/download_browser/chromium-123/chrome-linux/chrome"
    chrome.write_text("#!/bin/sh\n", encoding="utf-8")
    chrome.chmod(0o755)
    # System stable browser takes precedence over bundled Playwright test Chromium.
    monkeypatch.delenv("PME_DESKTOP_BROWSER", raising=False)
    monkeypatch.setattr(desktop.shutil, "which", lambda name: "/usr/bin/google-chrome-stable" if name == "google-chrome-stable" else None)
    assert desktop.find_chromium(tmp_path) == "/usr/bin/google-chrome-stable"
    # Fallback to Playwright Chromium when no system browser is installed.
    monkeypatch.setattr(desktop.shutil, "which", lambda name: None)
    assert desktop.find_chromium(tmp_path) == str(chrome)
    # Explicit override via PME_DESKTOP_BROWSER takes top priority.
    monkeypatch.setenv("PME_DESKTOP_BROWSER", str(chrome))
    assert desktop.find_chromium(tmp_path) == str(chrome)
    monkeypatch.delenv("PME_DESKTOP_BROWSER", raising=False)

    events = []

    class FakeProc:
        def __init__(self, code=0):
            self.code = code
        def poll(self):
            return self.code
        def terminate(self):
            events.append("terminate")

    monkeypatch.setattr(desktop, "port_status", lambda port: "free")
    monkeypatch.setattr(desktop, "start_server", lambda cfg, port, root: (events.append(("start", port)), FakeProc(None))[1])
    monkeypatch.setattr(desktop, "wait_for_health", lambda port, proc=None, timeout=30.0: True)
    monkeypatch.setattr(desktop, "stop_server", lambda proc, timeout=15.0: events.append("stop_server"))
    monkeypatch.setattr(desktop, "_launch_chromium_app", lambda c, url, p: (events.append(("window", url)), FakeProc(0))[1])

    rc = desktop.run_desktop(cfg_path, port=19876, backend="auto", project_root=tmp_path)
    assert rc == 0
    assert ("start", 19876) in events
    assert ("window", "http://127.0.0.1:19876") in events
    assert "stop_server" in events


def test_git_updater_preserves_user_data_and_blocks_dirty_tree(tmp_path):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", str(bare), str(seed)], check=True, capture_output=True)
    for cmd in (["git", "config", "user.email", "t@example.com"], ["git", "config", "user.name", "Tester"]):
        subprocess.run(cmd, cwd=seed, check=True)
    (seed / "pyproject.toml").write_text('[project]\nname="p"\nversion="0.1.0"\n', encoding="utf-8")
    (seed / "src").mkdir()
    (seed / "src/app.py").write_text("VAL = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=seed, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "branch", "-M", "main"], cwd=seed, check=True)
    subprocess.run(["git", "push", "-u", "origin", "main"], cwd=seed, check=True, capture_output=True)

    local = tmp_path / "local"
    subprocess.run(["git", "clone", "-b", "main", str(bare), str(local)], check=True, capture_output=True)
    preserved = _seed_preserved_files(local)

    # Push a new commit to remote.
    (seed / "src/app.py").write_text("VAL = 2\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=seed, check=True)
    subprocess.run(["git", "commit", "-m", "feat: update app"], cwd=seed, check=True, capture_output=True)
    subprocess.run(["git", "push", "origin", "main"], cwd=seed, check=True, capture_output=True)

    check = updater.check_update(local, branch="main")
    assert check["install_mode"] == "git"
    assert check["has_update"] is True
    assert check["behind_count"] == 1
    assert check["can_auto_update"] is True

    res = updater.apply_update(local, branch="main")
    assert res["updated"] is True
    assert res["restart_required"] is True
    assert (local / "src/app.py").read_text(encoding="utf-8") == "VAL = 2\n"
    for path, data in preserved.items():
        assert path.read_bytes() == data

    # Dirty working tree must refuse auto-update.
    (local / "src/app.py").write_text("VAL = 999\n", encoding="utf-8")
    dirty_check = updater.check_update(local, branch="main")
    assert dirty_check["working_tree_clean"] is False
    assert dirty_check["can_auto_update"] is False
    with pytest.raises(updater.UpdateBlockedError):
        updater.apply_update(local, branch="main")


def test_zip_updater_preserves_data_and_runs_pip_on_dep_change(tmp_path):
    local = tmp_path / "zip_install"
    (local / "src/precision_molecular_editing").mkdir(parents=True)
    (local / "src/precision_molecular_editing/hello.py").write_text("V = 1\n", encoding="utf-8")
    (local / "pyproject.toml").write_text('[project]\nversion="0.1.0"\n', encoding="utf-8")
    preserved = _seed_preserved_files(local)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("repo-main/pyproject.toml", '[project]\nversion="0.2.0"\n')
        zf.writestr("repo-main/src/precision_molecular_editing/hello.py", "V = 2\n")
        zf.writestr("repo-main/configs/downloads.template.json", '{"port": 8765}\n')
    zip_bytes = buf.getvalue()

    def fake_get(url, timeout=20.0):
        if "api.github.com" in url:
            return json.dumps({"sha": "abc1234567890", "commit": {"message": "zip release"}}).encode()
        return zip_bytes

    pip_calls = []
    res = updater.apply_update(
        local,
        branch="main",
        http_get=fake_get,
        pip_runner=lambda cmd, root: pip_calls.append((cmd, root)),
    )
    assert res["updated"] is True
    assert res["deps_updated"] is True
    assert len(pip_calls) == 1
    assert (local / "src/precision_molecular_editing/hello.py").read_text(encoding="utf-8") == "V = 2\n"
    assert (local / "work/.pme_release_sha").read_text(encoding="utf-8").strip() == "abc1234567890"
    for path, data in preserved.items():
        assert path.read_bytes() == data


def test_system_endpoints_and_running_job_block(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("PME_DESKTOP_MODE", "1")
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="0.1.0"\n', encoding="utf-8")
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app)

    ver = client.get("/api/system/version")
    assert ver.status_code == 200
    assert ver.json()["desktop_mode"] is True

    # Simulate a running download job: update & restart must return 409.
    jid = app.state.service.create(inputs=["10.1038/s41467-025-62547-7"], mode="papers")
    app.state.service.store.update_job(jid, "running")
    blocked_update = client.post("/api/system/update")
    assert blocked_update.status_code == 409
    blocked_restart = client.post("/api/system/restart")
    assert blocked_restart.status_code == 409

    # Queued download job must also block update & restart.
    app.state.service.store.update_job(jid, "queued")
    assert client.post("/api/system/update").status_code == 409
    assert client.post("/api/system/restart").status_code == 409

    # Active V2 extraction job in workbench.active must block update & restart with 409.
    app.state.service.store.update_job(jid, "complete")
    app.state.workbench.active.add("v2-job-1")
    assert client.post("/api/system/update").status_code == 409
    assert client.post("/api/system/restart").status_code == 409
    app.state.workbench.active.discard("v2-job-1")

    # Reverse direction: while an update is active, starting a download job or V2 extraction must return 409.
    with updater._update_lock(tmp_path, service=app.state.service, workbench=app.state.workbench):
        assert client.post("/api/jobs", json={"inputs": ["10.1234/blocked"], "mode": "papers"}).status_code == 409
        assert client.post(f"/api/v2/jobs/{jid}/run", json={"mode": "run"}).status_code == 409
        assert client.post("/api/system/restart").status_code == 409

    # Once job finishes, restart writes marker (mock Timer so no delayed SIGTERM fires).
    app.state.service.store.update_job(jid, "complete")
    timers = []
    class FakeTimer:
        def __init__(self, delay, fn):
            timers.append((delay, fn))
        def start(self):
            pass
    monkeypatch.setattr("threading.Timer", FakeTimer)
    ok_restart = client.post("/api/system/restart")
    assert ok_restart.status_code == 200
    assert ok_restart.json()["restarting"] is True
    health = client.get("/healthz")
    assert health.status_code == 200
    assert health.json()["boot_id"] == ok_restart.json()["boot_id"]
    assert len(timers) == 1
    assert (tmp_path / "work" / desktop.RESTART_MARKER).is_file()


def test_git_timeout_raises_friendly_value_error(tmp_path, monkeypatch):
    def fake_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(cmd=["git", "fetch"], timeout=30.0)

    monkeypatch.setattr(updater.subprocess, "run", fake_run)
    with pytest.raises(ValueError, match="超时"):
        updater._git(tmp_path, "fetch", "origin", "main", timeout=30.0)
