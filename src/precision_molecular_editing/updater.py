"""Safe in-app updater supporting both Git repositories and ZIP source extracts."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import zipfile

from .downloads.config import PROJECT

DEFAULT_REPO = "vincentarthurleung-rgb/Precision_molecular_editing"
DEFAULT_BRANCH = "main"
RELEASE_SHA_FILE = "work/.pme_release_sha"

SAFE_ZIP_DIRS = ("src", "scripts", "tests", "docs", "deploy", ".github")
SAFE_ZIP_FILES = (
    "pyproject.toml", "README.md", "README.txt", "CHANGELOG.md", "AGENTS.md",
    "DOWNLOADS.txt", "DEPLOYMENT.txt",
    "EXTRACTION_V2.md", "start.sh", "run.sh", "Dockerfile", "docker-compose.yml",
    ".dockerignore", ".gitignore", ".gitattributes", ".env.example",
    "requirements-tested.txt", "requirements-downloads-tested.txt",
    "requirements-cloudflare-tested.txt",
    "configs/downloads.template.json", "configs/downloads_example.json",
    "configs/downloads_validation.json", "configs/v2.template.json",
)


class UpdateBlockedError(RuntimeError):
    pass


_LIFECYCLE_LOCK = threading.RLock()
_ACTIVE_UPDATE_ROOTS: set[str] = set()
_RESTARTING_ROOTS: set[str] = set()
_RESTART_LOCK_HANDLES: dict[str, object] = {}


def mark_restarting(root: Path | None = None) -> None:
    resolved = str(Path(root or PROJECT).resolve())
    with _LIFECYCLE_LOCK:
        _RESTARTING_ROOTS.add(resolved)


def clear_restarting(root: Path | None = None) -> None:
    resolved = str(Path(root or PROJECT).resolve())
    with _LIFECYCLE_LOCK:
        _RESTARTING_ROOTS.discard(resolved)
        handle = _RESTART_LOCK_HANDLES.pop(resolved, None)
    if handle is not None:
        try:
            fcntl.flock(handle, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            handle.close()
        except Exception:
            pass


def acquire_restart_lock(root: Path | None = None, *, service=None, workbench=None, keep_locked: bool = True) -> None:
    """Acquire exclusive project lock before accepting a restart so CLI processes are detected and blocked."""
    resolved = str(Path(root or PROJECT).resolve())
    lock_path = _lock_path(Path(resolved))
    handle = lock_path.open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        handle.close()
        raise UpdateBlockedError("当前有正在运行的更新、下载或独立 CLI 提取任务，请等待完成后再重启") from exc
    try:
        with _LIFECYCLE_LOCK:
            if resolved in _ACTIVE_UPDATE_ROOTS:
                raise UpdateBlockedError("系统正在执行在线更新，请等待更新完成后再重启")
            if resolved in _RESTARTING_ROOTS:
                raise UpdateBlockedError("系统正在重启，请勿重复操作")
            ensure_no_running_jobs(service, workbench)
            if keep_locked:
                _RESTARTING_ROOTS.add(resolved)
                _RESTART_LOCK_HANDLES[resolved] = handle
                handle = None
    finally:
        if handle is not None:
            try:
                fcntl.flock(handle, fcntl.LOCK_UN)
            finally:
                handle.close()


def _lock_path(root: Path | None = None) -> Path:
    resolved = Path(root or PROJECT).resolve()
    path = resolved / "work/update.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def assert_no_update_running(root: Path | None = None) -> None:
    resolved = str(Path(root or PROJECT).resolve())
    with _LIFECYCLE_LOCK:
        if resolved in _ACTIVE_UPDATE_ROOTS:
            raise UpdateBlockedError("系统正在执行在线更新，请等待更新完成后再操作")
        if resolved in _RESTARTING_ROOTS:
            raise UpdateBlockedError("系统正在重启以应用更新，请等待重启完成后再操作")
    lock_path = Path(resolved) / "work/update.lock"
    if not lock_path.exists():
        return
    with lock_path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            fcntl.flock(handle, fcntl.LOCK_UN)
        except BlockingIOError as exc:
            raise UpdateBlockedError("系统正在执行在线更新，请等待更新完成后再操作") from exc


@contextmanager
def task_admission_lock(root: Path | None = None):
    """Acquire shared file lock THEN in-process lifecycle lock (matches _update_lock order).

    Guarantees that no update can grab LOCK_EX mid-admission between DB mutation and dispatch,
    and prevents any write/dispatch during an active update or pending restart.
    """
    resolved = str(Path(root or PROJECT).resolve())
    lock_path = _lock_path(Path(resolved))
    with lock_path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UpdateBlockedError("系统正在执行在线更新，请等待更新完成后再操作") from exc
        try:
            with _LIFECYCLE_LOCK:
                if resolved in _ACTIVE_UPDATE_ROOTS:
                    raise UpdateBlockedError("系统正在执行在线更新，请等待更新完成后再操作")
                if resolved in _RESTARTING_ROOTS:
                    raise UpdateBlockedError("系统正在重启以应用更新，请等待重启完成后再操作")
                yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def operation_lock(root: Path | None = None):
    """Hold shared project-level lock for long-running CLI or worker operations.

    Blocks concurrent exclusive updates (LOCK_EX) and fails fast with UpdateBlockedError
    if an update or restart is already in progress, without holding _LIFECYCLE_LOCK
    across long I/O or model execution.
    """
    resolved = str(Path(root or PROJECT).resolve())
    lock_path = _lock_path(Path(resolved))
    with lock_path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UpdateBlockedError("系统正在执行在线更新，请等待更新完成后再操作") from exc
        try:
            with _LIFECYCLE_LOCK:
                if resolved in _ACTIVE_UPDATE_ROOTS:
                    raise UpdateBlockedError("系统正在执行在线更新，请等待更新完成后再操作")
                if resolved in _RESTARTING_ROOTS:
                    raise UpdateBlockedError("系统正在重启以应用更新，请等待重启完成后再操作")
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def maintenance_lock(root: Path | None = None):
    """Hold exclusive project-level lock for destructive/maintenance operations (e.g., clearing history).

    Mutually exclusive with all CLI/web operations (LOCK_SH), updates (LOCK_EX), and restarts.
    """
    resolved = str(Path(root or PROJECT).resolve())
    lock_path = _lock_path(Path(resolved))
    with lock_path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UpdateBlockedError("当前有正在运行的更新、下载或独立 CLI 提取任务，请等待完成后再清空") from exc
        try:
            with _LIFECYCLE_LOCK:
                if resolved in _ACTIVE_UPDATE_ROOTS:
                    raise UpdateBlockedError("系统正在执行在线更新，请等待更新完成后再清空")
                if resolved in _RESTARTING_ROOTS:
                    raise UpdateBlockedError("系统正在重启，请等待重启完成后再清空")
                yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


@contextmanager
def _update_lock(root: Path, *, service=None, workbench=None):
    resolved = str(Path(root).resolve())
    lock_path = _lock_path(Path(resolved))
    with lock_path.open("a+") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise UpdateBlockedError("已有更新或后台提取/下载任务正在执行，请等待完成后再更新") from exc
        try:
            with _LIFECYCLE_LOCK:
                if resolved in _ACTIVE_UPDATE_ROOTS:
                    raise UpdateBlockedError("已有更新任务正在执行，请稍后再试")
                if resolved in _RESTARTING_ROOTS:
                    raise UpdateBlockedError("系统正在重启，请等待重启完成后再操作")
                ensure_no_running_jobs(service, workbench)
                _ACTIVE_UPDATE_ROOTS.add(resolved)
            try:
                yield
            finally:
                with _LIFECYCLE_LOCK:
                    _ACTIVE_UPDATE_ROOTS.discard(resolved)
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def install_mode(root: Path) -> str:
    return "git" if (Path(root) / ".git").exists() else "zip"


def package_version(root: Path) -> str:
    pyproject = Path(root) / "pyproject.toml"
    if pyproject.is_file():
        m = re.search(r'(?m)^version\s*=\s*"([^"]+)"', pyproject.read_text(encoding="utf-8"))
        if m:
            return m.group(1)
    return "0.1.0"


def dependency_fingerprint(root: Path) -> str:
    h = hashlib.sha256()
    for rel in ("pyproject.toml", "requirements-downloads-tested.txt"):
        p = Path(root) / rel
        if p.is_file():
            h.update(p.read_bytes())
    h.update(sys.version.encode())
    return h.hexdigest()


def _git(root: Path, *args: str, timeout: float = 20.0) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(
            ["git", *args],
            cwd=str(root),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"连接 GitHub 或执行 Git 命令超时（>{int(timeout)}s），请检查网络、代理或 SSH 配置后重试") from exc


def _github_repo(root: Path, repo: str | None = None) -> str:
    if repo:
        return repo
    if install_mode(root) == "git":
        res = _git(root, "remote", "get-url", "origin")
        if res.returncode == 0:
            url = res.stdout.strip()
            m = re.search(r"github\.com[:/]([^/]+/[^/.]+?)(?:\.git)?$", url)
            if m:
                return m.group(1)
    return os.environ.get("PME_UPDATE_REPO", DEFAULT_REPO)


def current_version(root: Path | None = None) -> dict:
    root = Path(root or PROJECT).resolve()
    mode = install_mode(root)
    sha = None
    dirty = False
    if mode == "git":
        head = _git(root, "rev-parse", "HEAD")
        if head.returncode == 0:
            sha = head.stdout.strip()
        status = _git(root, "status", "--porcelain", "--untracked-files=no")
        dirty = bool(status.stdout.strip()) if status.returncode == 0 else False
    else:
        marker = root / RELEASE_SHA_FILE
        if marker.is_file():
            sha = marker.read_text(encoding="utf-8").strip() or None
    return {
        "version": package_version(root),
        "install_mode": mode,
        "current_sha": sha,
        "short_sha": sha[:7] if sha else None,
        "working_tree_clean": not dirty,
        "desktop_mode": os.environ.get("PME_DESKTOP_MODE") == "1",
        "repo": _github_repo(root),
        "branch": os.environ.get("PME_UPDATE_BRANCH", DEFAULT_BRANCH),
    }


def ensure_no_running_jobs(service=None, workbench=None) -> None:
    if service is not None:
        running = service.store.query("SELECT id FROM jobs WHERE status IN ('running', 'queued')")
        if running:
            raise UpdateBlockedError("当前有正在运行或排队中的下载/筛选任务，请先暂停或等待完成后再更新")
    if workbench is not None:
        active = list(getattr(workbench, "active", ()))
        if active:
            raise UpdateBlockedError(f"当前有正在运行或排队中的 V2 提取任务 ({active[0]})，请等待完成后再更新")
        for jid, future in list(getattr(workbench, "futures", {}).items()):
            if not future.done():
                raise UpdateBlockedError(f"当前有正在运行的 V2 提取任务 ({jid})，请等待完成后再更新")


def _default_http_get(url: str, timeout: float = 20.0) -> bytes:
    import httpx
    headers = {"User-Agent": "PrecisionMolecularEditing/0.1"}
    token = os.environ.get("PME_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if token:
        headers["Authorization"] = f"Bearer {token.strip()}"
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers=headers) as client:
            resp = client.get(url)
            if resp.status_code in (401, 403, 404) and "github.com" in url:
                raise ValueError(
                    f"GitHub ZIP 更新请求返回 HTTP {resp.status_code}：私有仓库不支持匿名 ZIP 在线更新，"
                    "请改用 git clone（SSH/授权）方式安装，或在 .env 中配置 PME_GITHUB_TOKEN"
                )
            resp.raise_for_status()
            return resp.content
    except httpx.TimeoutException as exc:
        raise ValueError(f"连接 GitHub 超时（>{int(timeout)}s），请检查网络或代理设置后重试") from exc
    except httpx.HTTPError as exc:
        raise ValueError(f"连接 GitHub 失败（{type(exc).__name__}），请检查网络或代理设置后重试") from exc


def check_update(
    root: Path | None = None,
    *,
    branch: str | None = None,
    repo: str | None = None,
    remote: str = "origin",
    http_get=None,
) -> dict:
    root = Path(root or PROJECT).resolve()
    info = current_version(root)
    target_branch = branch or info["branch"]
    target_repo = _github_repo(root, repo)
    mode = info["install_mode"]

    if mode == "git":
        fetched = _git(root, "fetch", remote, target_branch, timeout=30.0)
        if fetched.returncode != 0:
            raise ValueError("检查 GitHub 更新失败：" + (fetched.stderr.strip() or fetched.stdout.strip() or "网络或远端不可用"))
        remote_head = _git(root, "rev-parse", "FETCH_HEAD")
        if remote_head.returncode != 0:
            raise ValueError("无法解析远端最新提交")
        remote_sha = remote_head.stdout.strip()
        behind_res = _git(root, "rev-list", "--count", f"HEAD..{remote_sha}")
        behind = int(behind_res.stdout.strip() or 0) if behind_res.returncode == 0 else 0
        log_res = _git(root, "log", "--oneline", "-n", "20", f"HEAD..{remote_sha}")
        commits = [line for line in log_res.stdout.splitlines() if line.strip()] if log_res.returncode == 0 else []
        block_reason = None if info["working_tree_clean"] else "本地存在未提交的源码修改，为防止覆盖冲突，暂不支持自动合并更新"
        return {
            **info,
            "remote_sha": remote_sha,
            "remote_short_sha": remote_sha[:7],
            "has_update": behind > 0,
            "behind_count": behind,
            "commits": commits,
            "can_auto_update": info["working_tree_clean"],
            "block_reason": block_reason,
        }

    getter = http_get or _default_http_get
    raw = getter(f"https://api.github.com/repos/{target_repo}/commits/{target_branch}", timeout=20.0)
    payload = json.loads(raw.decode("utf-8"))
    remote_sha = payload["sha"]
    message = payload.get("commit", {}).get("message", "").splitlines()[0]
    has_update = info["current_sha"] != remote_sha
    return {
        **info,
        "remote_sha": remote_sha,
        "remote_short_sha": remote_sha[:7],
        "has_update": has_update,
        "behind_count": 1 if has_update else 0,
        "commits": [f"{remote_sha[:7]} {message}"] if has_update and message else [],
        "can_auto_update": True,
        "block_reason": None,
    }


def _copy_safe_zip_tree(extracted_root: Path, target_root: Path) -> int:
    copied = 0
    for rel_dir in SAFE_ZIP_DIRS:
        src_dir = extracted_root / rel_dir
        if not src_dir.is_dir():
            continue
        dst_dir = target_root / rel_dir
        if dst_dir.exists():
            shutil.rmtree(dst_dir)
        shutil.copytree(src_dir, dst_dir)
        copied += 1
    for rel_file in SAFE_ZIP_FILES:
        src_file = extracted_root / rel_file
        if not src_file.is_file():
            continue
        dst_file = target_root / rel_file
        dst_file.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_file, dst_file)
        copied += 1
    return copied


def apply_update(
    root: Path | None = None,
    *,
    service=None,
    workbench=None,
    branch: str | None = None,
    repo: str | None = None,
    remote: str = "origin",
    http_get=None,
    pip_runner=None,
) -> dict:
    root = Path(root or PROJECT).resolve()
    with _update_lock(root, service=service, workbench=workbench):
        status = check_update(root, branch=branch, repo=repo, remote=remote, http_get=http_get)
        before_sha = status["current_sha"]
        before_fp = dependency_fingerprint(root)
        logs = []

        if status["install_mode"] == "git":
            if not status["working_tree_clean"]:
                raise UpdateBlockedError(status["block_reason"] or "本地源码有未提交更改")
            if not status["has_update"]:
                return {
                    "updated": False,
                    "before_sha": before_sha,
                    "after_sha": before_sha,
                    "deps_updated": False,
                    "restart_required": False,
                    "log": ["当前已是最新版本"],
                }
            pulled = _git(root, "pull", "--ff-only", remote, status["branch"], timeout=60.0)
            if pulled.returncode != 0:
                raise ValueError("Git 快进更新失败：" + (pulled.stderr.strip() or pulled.stdout.strip()))
            logs.append(f"已通过 git pull --ff-only 更新至 {status['remote_short_sha']}")
        else:
            if not status["has_update"]:
                return {
                    "updated": False,
                    "before_sha": before_sha,
                    "after_sha": before_sha,
                    "deps_updated": False,
                    "restart_required": False,
                    "log": ["当前已是最新版本"],
                }
            getter = http_get or _default_http_get
            target_repo = _github_repo(root, repo)
            zip_url = f"https://codeload.github.com/{target_repo}/zip/refs/heads/{status['branch']}"
            raw_zip = getter(zip_url, timeout=60.0)
            if len(raw_zip) > 80 * 1024 * 1024:
                raise ValueError("源码压缩包体积超出安全上限")
            with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
                if zf.testzip():
                    raise ValueError("下载的源码压缩包校验失败")
                with tempfile.TemporaryDirectory(prefix="pme_update_") as tmp:
                    tmp_path = Path(tmp)
                    zf.extractall(tmp_path)
                    roots = [p for p in tmp_path.iterdir() if p.is_dir() and (p / "pyproject.toml").is_file()]
                    if len(roots) != 1:
                        raise ValueError("源码压缩包结构异常，缺少 pyproject.toml")
                    copied = _copy_safe_zip_tree(roots[0], root)
                    logs.append(f"已安全覆盖 {copied} 项源码目录/文件，本地配置与数据已完整保留")
            marker = root / RELEASE_SHA_FILE
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(status["remote_sha"] + "\n", encoding="utf-8")

        after_info = current_version(root)
        after_fp = dependency_fingerprint(root)
        deps_updated = False
        if after_fp != before_fp:
            cmd = [sys.executable, "-m", "pip", "install", "-e", ".[downloads]"]
            if pip_runner is not None:
                pip_runner(cmd, root)
            else:
                res = subprocess.run(cmd, cwd=str(root), capture_output=True, text=True)
                if res.returncode != 0:
                    raise ValueError("代码已更新，但依赖安装失败：" + (res.stderr.strip() or res.stdout.strip())[:400])
            stamp = root / "work/venv/.pme_install_stamp"
            if stamp.parent.is_dir():
                stamp.write_text(after_fp + "\n", encoding="utf-8")
            deps_updated = True
            logs.append("检测到依赖配置变化，已完成增量依赖更新")

        return {
            "updated": True,
            "before_sha": before_sha,
            "after_sha": after_info["current_sha"] or status["remote_sha"],
            "after_short_sha": (after_info["current_sha"] or status["remote_sha"])[:7],
            "deps_updated": deps_updated,
            "restart_required": True,
            "log": logs,
        }
