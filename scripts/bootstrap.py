"""Bootstrap the local Linux workspace with only Python's standard library."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
import webbrowser

ROOT = Path(__file__).resolve().parents[1]
if not (ROOT / "pyproject.toml").is_file():
    raise SystemExit("请解压完整项目后运行 start.sh，缺少 pyproject.toml")
if sys.version_info < (3, 10):
    raise SystemExit("请安装 Python 3.10 或更高版本")

os.environ["PME_PROJECT_ROOT"] = str(ROOT)
sys.path.insert(0, str(ROOT / "src"))
from precision_molecular_editing import runtime
from precision_molecular_editing.downloads.config import load

VENV = ROOT / "work/venv"
PYTHON = VENV / "bin/python"
STAMP = VENV / ".pme_install_stamp"
SMOKE = VENV / ".pme_chromium.json"
PACKAGE = "precision_molecular_editing"


def initialize(root):
    for name, source, mode in [(".env", ".env.example", 0o600),
                               ("configs/downloads.json", "configs/downloads.template.json", 0o644)]:
        target = root / name
        if target.is_file():
            continue
        data = (root / source).read_bytes()
        fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        with os.fdopen(fd, "wb") as out:
            out.write(data)


def fingerprint():
    digest = hashlib.sha256()
    for name in ("pyproject.toml", "requirements-downloads-tested.txt"):
        digest.update((ROOT / name).read_bytes())
    digest.update(sys.version.encode())
    return digest.hexdigest()


def install(command, error):
    # Installer errors may echo proxy credentials and private package index URLs.
    result = subprocess.run(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if result.returncode:
        raise SystemExit(error)


def probe(config, port):
    script = ("import json,sys; from pathlib import Path; "
              "from precision_molecular_editing.runtime import report; "
              "print(json.dumps(report(sys.argv[1],int(sys.argv[2]),browser_cache=Path(sys.argv[3]))))")
    proc = subprocess.run([PYTHON, "-I", "-c", script, config, str(port), SMOKE], capture_output=True)
    if proc.returncode == 0:
        try:
            return json.loads(proc.stdout)
        except ValueError:
            pass
    return None


def setup(config, port, reinstall):
    stamp = fingerprint()
    checked = None
    if not reinstall and PYTHON.is_file() and STAMP.is_file() and STAMP.read_text().strip() == stamp:
        checked = probe(config, port)
    if not checked or not all(pkg["ok"] for pkg in checked["packages"].values()):
        print("正在准备 work/venv 和下载依赖…", flush=True)
        STAMP.unlink(missing_ok=True)
        SMOKE.unlink(missing_ok=True)
        if not PYTHON.is_file() or reinstall or not (VENV / "bin/pip").exists():
            install([sys.executable, "-m", "venv", VENV],
                    "创建虚拟环境失败，请检查磁盘、目录权限和 python3-venv\n" + runtime.VENV_FIX)
        command = [PYTHON, "-I", "-m", "pip", "install", "-e", ".[downloads,cloudflare]"]
        if reinstall:
            command.append("--force-reinstall")
        install(command, "安装依赖失败，请检查 PyPI 连接、代理和磁盘空间，修复后重试。")
        checked = probe(config, port)
        if not checked or not all(pkg["ok"] for pkg in checked["packages"].values()):
            raise SystemExit("依赖导入失败，请运行 work/venv/bin/python -m precision_molecular_editing doctor")
        STAMP.write_text(stamp + "\n")
    else:
        print("依赖指纹一致，已跳过 pip。")
    if reinstall or checked["chromium"]["status"] == "missing_binary":
        print("正在安装项目专用 Chromium…", flush=True)
        command = [PYTHON, "-I", "-m", "playwright", "install", "chromium"]
        if reinstall:
            command.append("--force")
        install(command, "Chromium 下载失败，请检查网络、代理和磁盘空间，再执行 bash start.sh")
        checked = probe(config, port)
    if not checked:
        raise SystemExit("无法执行自检，请用 --reinstall 重试。")
    browser = checked["chromium"]
    if browser["status"] != "ready":
        raise SystemExit("Chromium " + browser["status"] + " " + " ".join(browser.get("libraries", []))
                         + "\n" + browser["fix"] + "\n或使用 Docker Compose。")
    if "fix" in checked["python"]:
        raise SystemExit(checked["python"]["fix"])
    if "fix" in checked["stage2_tools"]:
        print("提取工具未装齐，不影响下载。需要时执行", checked["stage2_tools"]["fix"])
    print("Chromium", browser["version"], "就绪。")


def show(port, no_browser):
    url = f"http://127.0.0.1:{port}"
    print("工作台已运行", url, flush=True)
    if not no_browser and (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        try:
            webbrowser.open(url)
        except (OSError, webbrowser.Error):
            print("请在浏览器中手动打开以上地址。")


def reuse(port, no_browser):
    status = runtime.port_status(port)
    if status == "occupied_by_other":
        raise SystemExit(f"端口 {port} 被其他服务占用，请使用 --port <其他端口>")
    if status == "pme_running":
        show(port, no_browser)
        return True
    return False


def serve(config, port, no_browser):
    flags = ["-P"] if sys.version_info >= (3, 11) else ["-I"]
    command = [PYTHON, *flags, "-m", PACKAGE, "--config", config, "download-ui", "--port", str(port)]
    child = subprocess.Popen(command, start_new_session=True)

    def forward(signum, frame):
        child.send_signal(signum)

    for sig in (signal.SIGINT, signal.SIGTERM):
        signal.signal(sig, forward)
    try:
        deadline = time.monotonic() + 30
        while child.poll() is None:
            if runtime.port_status(port, timeout=0.3) == "pme_running":
                show(port, no_browser)
                break
            if time.monotonic() >= deadline:
                raise SystemExit("30 秒内未收到工作台健康响应，请检查端口和配置。")
            time.sleep(0.15)
        code = child.wait()
        return 0 if code in (-signal.SIGINT, -signal.SIGTERM) else code
    finally:
        if child.poll() is None:
            child.terminate()
            child.wait()


def main():
    parser = argparse.ArgumentParser(description="准备并启动本地论文下载工作台")
    parser.add_argument("--config", type=Path, default=ROOT / "configs/downloads.json")
    parser.add_argument("--port", type=runtime.port_number)
    parser.add_argument("--setup-only", action="store_true")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--reinstall", action="store_true")
    args = parser.parse_args()
    config = args.config.resolve()
    os.chdir(ROOT)
    os.environ.pop("PYTHONPATH", None)
    os.environ["PYTHONNOUSERSITE"] = "1"
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = str(ROOT / "work/download_browser")
    initialize(ROOT)
    try:
        cfg = load(config)
    except (OSError, ValueError, TypeError, AttributeError, RuntimeError):
        parser.error("下载配置缺失或无效，请对照 configs/downloads.template.json 检查 --config")
    port = args.port or cfg["port"]
    if any(item["present"] for key, item in runtime.network_env().items() if key != "NO_PROXY"):
        print("检测到系统代理。HTTP 客户端默认读取环境代理。Chromium 对 SOCKS5 和认证代理有限制，"
              "请在设置 → HTTP(S) 代理填写无凭据的本地地址，如 http://127.0.0.1:7890。")
    if not args.setup_only and reuse(port, args.no_browser):
        return 0
    setup(config, port, args.reinstall)
    if args.setup_only or reuse(port, args.no_browser):
        return 0
    return serve(config, port, args.no_browser)


if __name__ == "__main__":
    sys.exit(main())
