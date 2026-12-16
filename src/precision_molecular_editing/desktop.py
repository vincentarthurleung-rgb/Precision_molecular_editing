"""Desktop window host and backend lifecycle manager for Ubuntu/Linux."""
from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser

from .downloads.config import PROJECT, load
from .runtime import port_status

RESTART_MARKER = ".desktop_restart_requested"
RESTART_MARKER_TOKEN = "pme-restart-v1"


def is_valid_restart_marker(marker: Path) -> bool:
    if not marker.is_file():
        return False
    try:
        return marker.read_bytes().strip() == RESTART_MARKER_TOKEN.encode("ascii")
    except OSError:
        return False


def health_ok(port: int, timeout: float = 0.7) -> bool:
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        client.request("GET", "/healthz")
        resp = client.getresponse()
        if resp.status != 200:
            return False
        data = json.loads(resp.read(4096))
        return isinstance(data, dict) and data.get("status") == "ok" and data.get("service") == "precision-molecular-editing"
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        client.close()


def wait_for_health(port: int, proc: subprocess.Popen | None = None, timeout: float = 30.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc is not None and proc.poll() is not None:
            return False
        if health_ok(port):
            return True
        time.sleep(0.25)
    return False


def find_chromium(project_root: Path | None = None) -> str | None:
    override = os.environ.get("PME_DESKTOP_BROWSER", "").strip()
    if override:
        override_path = Path(override)
        if override_path.is_file() and os.access(override_path, os.X_OK):
            return str(override_path)
        found_override = shutil.which(override)
        if found_override:
            return found_override
    for binary in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(binary)
        if found:
            return found
    root = Path(project_root or PROJECT).resolve()
    browsers = Path(os.environ.get("PLAYWRIGHT_BROWSERS_PATH", root / "work/download_browser"))
    if browsers.is_dir():
        for pattern in ("chromium-*/chrome-linux/chrome", "chromium-*/chrome-linux64/chrome", "chromium_headless_shell-*/chrome-linux/headless_shell"):
            matches = sorted(browsers.glob(pattern), reverse=True)
            for match in matches:
                if match.is_file() and os.access(match, os.X_OK) and "headless" not in match.name:
                    return str(match)
    return None


def start_server(config_path: Path, port: int, project_root: Path) -> subprocess.Popen:
    env = dict(os.environ)
    env["PME_PROJECT_ROOT"] = str(project_root)
    env["PME_DESKTOP_MODE"] = "1"
    env["PYTHONNOUSERSITE"] = "1"
    pythonpath = env.get("PYTHONPATH", "")
    src_dir = str(project_root / "src")
    if src_dir not in pythonpath.split(os.pathsep):
        env["PYTHONPATH"] = src_dir + (os.pathsep + pythonpath if pythonpath else "")
    return subprocess.Popen(
        [sys.executable, "-P", "-m", "precision_molecular_editing", "--config", str(config_path), "download-ui", "--port", str(port)],
        cwd=str(project_root),
        env=env,
    )


def stop_server(proc: subprocess.Popen | None, timeout: float = 15.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)


def notify_error(message: str) -> None:
    print(message, file=sys.stderr, flush=True)
    if not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        return
    if shutil.which("zenity"):
        subprocess.run(["zenity", "--error", "--title=分子精准编辑工作台", "--text=" + message], check=False)
    elif shutil.which("notify-send"):
        subprocess.run(["notify-send", "分子精准编辑工作台", message], check=False)


def _open_pywebview(url: str, title: str) -> bool:
    try:
        import webview  # type: ignore
    except ImportError:
        return False
    webview.create_window(title, url, width=1360, height=880, min_size=(960, 640))
    webview.start()
    return True


def _launch_chromium_app(chromium: str, url: str, profile_dir: Path) -> subprocess.Popen:
    profile_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        chromium,
        f"--app={url}",
        f"--user-data-dir={profile_dir}",
        "--class=PrecisionMolecularEditing",
        "--new-window",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    scale = os.environ.get("PME_DEVICE_SCALE_FACTOR", "").strip()
    if scale:
        cmd.append(f"--force-device-scale-factor={scale}")
    return subprocess.Popen(cmd)


def run_desktop(config_path: str | Path, *, port: int | None = None, backend: str = "auto", project_root: Path | None = None) -> int:
    root = Path(project_root or PROJECT).resolve()
    cfg_path = Path(config_path).resolve()
    cfg = load(cfg_path)
    target_port = cfg["port"] if port is None else int(port)
    url = f"http://127.0.0.1:{target_port}"
    marker = root / "work" / RESTART_MARKER
    marker.unlink(missing_ok=True)

    status = port_status(target_port)
    if status == "occupied_by_other":
        notify_error(f"端口 {target_port} 已被其他程序占用，请关闭占用程序或使用 --port 指定其他端口。")
        return 1

    server_proc: subprocess.Popen | None = None
    managed = status == "free"
    stop_requested = threading.Event()

    def handle_signal(signum, frame):
        stop_requested.set()
        stop_server(server_proc)

    prev_sigint = signal.getsignal(signal.SIGINT)
    prev_sigterm = signal.getsignal(signal.SIGTERM)
    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    if managed:
        server_proc = start_server(cfg_path, target_port, root)
        if not wait_for_health(target_port, server_proc, timeout=30.0):
            stop_server(server_proc)
            notify_error("后端服务启动失败，请查看 work/desktop.log 或运行 ./run.sh doctor 排查。")
            return 1

    # Watch for in-app restart requests while the desktop window stays open.
    def watch_restarts():
        nonlocal server_proc
        while not stop_requested.is_set():
            if managed and is_valid_restart_marker(marker) and server_proc is not None:
                marker.unlink(missing_ok=True)
                stop_server(server_proc)
                server_proc = start_server(cfg_path, target_port, root)
                wait_for_health(target_port, server_proc, timeout=30.0)
            time.sleep(0.4)

    watcher = threading.Thread(target=watch_restarts, daemon=True)
    watcher.start()

    try:
        if backend == "pywebview":
            if not _open_pywebview(url, "分子编辑 · 科研工作台"):
                notify_error("未安装 pywebview 或缺少 GTK WebKit 运行库。")
                return 1
            return 0
        if backend == "auto":
            chromium = find_chromium(root)
            if chromium:
                win = _launch_chromium_app(chromium, url, root / "work/desktop_profile")
                while not stop_requested.is_set():
                    if win.poll() is not None:
                        break
                    time.sleep(0.3)
                if win.poll() is None:
                    win.terminate()
                return 0
            if _open_pywebview(url, "分子编辑 · 科研工作台"):
                return 0
        # Final fallback: system browser while keeping server alive until Ctrl+C.
        webbrowser.open(url)
        while not stop_requested.is_set():
            if server_proc is not None and server_proc.poll() is not None and not marker.is_file():
                break
            time.sleep(0.5)
        return 0
    finally:
        stop_requested.set()
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        if managed:
            stop_server(server_proc)
