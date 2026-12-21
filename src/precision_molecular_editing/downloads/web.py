from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

from .._vendor.io import atomic_write_json
from .agent import Agent
from .config import PROJECT, load, public_settings, validate
from .service import Service, preview
from .access import AccessGate


def create_app(config_path):
    container = os.environ.get("PME_CONTAINER_HOST") == "1"
    config_path = Path(config_path).resolve()
    cfg = load(config_path)
    from ..model import load_env
    if Path(cfg["env_file"]).exists():
        load_env(cfg["env_file"])
    gate = AccessGate()
    from ..extraction_v2.workbench import V2WorkbenchService
    service = Service(cfg)
    workbench = V2WorkbenchService(service, PROJECT)
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="paper-download")
    futures = {}

    @asynccontextmanager
    async def lifespan(app):
        yield
        for jid, future in futures.items():
            if not future.done():
                try:
                    service.control(jid, "pause")
                except Exception:
                    pass
        pool.shutdown(wait=True, cancel_futures=True)
        workbench.pool.shutdown(wait=True)

    app = FastAPI(title="分子编辑 · 文献下载", lifespan=lifespan)
    boot_id = uuid.uuid4().hex[:12]
    app.state.boot_id = boot_id
    app.state.service = service
    app.state.workbench = workbench

    @app.middleware("http")
    async def local_only(request: Request, call_next):
        host = request.url.hostname
        local = host in ("127.0.0.1", "localhost")
        if container and not local:
            return JSONResponse({"detail": "容器仅接受本机访问"}, status_code=403)
        local = local or host == "::1" or (host == "testserver" and gate.host is None)
        if not local and host != gate.host:
            return JSONResponse({"detail": "仅接受本地访问"}, status_code=403)
        if not local:
            from starlette.concurrency import run_in_threadpool
            if not await run_in_threadpool(gate.verify, request.headers.get("Cf-Access-Jwt-Assertion", "")):
                return JSONResponse({"detail": "请通过 Cloudflare Access 登录"}, status_code=401)
        origin = request.headers.get("origin")
        if origin and (urlsplit(origin).hostname != host or urlsplit(origin).netloc != request.headers.get("host") or (not local and origin != gate.origin)):
            return JSONResponse({"detail": "拒绝跨站请求"}, status_code=403)
        if request.headers.get("sec-fetch-site") == "cross-site" and request.method not in ("GET", "HEAD", "OPTIONS"):
            return JSONResponse({"detail": "拒绝跨站请求"}, status_code=403)
        response = await call_next(request)
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Referrer-Policy"] = "no-referrer"
        response.headers["Content-Security-Policy"] = "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-ancestors 'none'; object-src 'none'"
        return response

    @app.exception_handler(ValueError)
    async def bad_value(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=400)

    @app.exception_handler(KeyError)
    async def not_found(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=404)

    from .. import updater

    @app.exception_handler(updater.UpdateBlockedError)
    async def update_blocked(request, exc):
        return JSONResponse({"detail": str(exc)}, status_code=409)

    def dispatch(jid, *, lock_held=False, worker_lock=None):
        def _submit():
            current = futures.get(jid)
            if current and not current.done():
                service._release_worker_lock(worker_lock)
                return
            try:
                futures[jid] = pool.submit(service.run, jid, worker_lock=worker_lock)
            except Exception:
                service._release_worker_lock(worker_lock)
                raise

        if lock_held:
            _submit()
            return
        with updater.task_admission_lock(PROJECT):
            # Config snapshots are persisted per job; worker ownership is also locked on disk.
            _submit()

    def dispatch_gated(jid, worker_lock, commit_fn, *, cleanup_dir=None):
        """Schedule worker FIRST with a gate so pool.submit failure causes zero DB mutations,
        and cancel/release synchronously if commit_fn fails while queued."""
        import shutil
        import threading
        ready = threading.Event()
        abort = {"flag": False}
        lock_state = {"released": False}
        state_mu = threading.Lock()

        def _release_once():
            with state_mu:
                if lock_state["released"]:
                    return
                lock_state["released"] = True
            service._release_worker_lock(worker_lock)
            if cleanup_dir is not None and abort["flag"]:
                shutil.rmtree(cleanup_dir, ignore_errors=True)

        def _gated_run():
            ready.wait()
            if abort["flag"]:
                _release_once()
                return {"id": jid, "status": "aborted"}
            with state_mu:
                lock_state["released"] = True
            return service.run(jid, worker_lock=worker_lock)

        try:
            fut = pool.submit(_gated_run)
        except Exception:
            abort["flag"] = True
            _release_once()
            raise
        futures[jid] = fut
        try:
            commit_fn()
        except Exception:
            abort["flag"] = True
            ready.set()
            if fut.cancel():
                if futures.get(jid) is fut:
                    futures.pop(jid, None)
                _release_once()
            else:
                if futures.get(jid) is fut:
                    futures.pop(jid, None)
            raise
        ready.set()

    @app.get("/", response_class=HTMLResponse)
    def index():
        return HTMLResponse(
            Path(__file__).with_name("ui.html").read_text(encoding="utf-8"),
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/healthz")
    def health():
        return {"status": "ok", "service": "precision-molecular-editing", "boot_id": boot_id}

    @app.get("/api/settings")
    def settings():
        from .library import library_credentials_status
        agent = Agent(Path(cfg["root"]) / "status", service.cfg)
        ks = agent.key_status()
        lib_cred = library_credentials_status()
        return {**public_settings(service.cfg), "api_key_configured": ks["configured"],
                "provider_label": ks["label"],
                "provider_local_no_key": ks["local_no_key_ok"],
                "library_credentials_configured": lib_cred["configured"],
                "library_username_masked": lib_cred["username_masked"],
                "api_key_source": "项目本地环境变量／.env", "data_root": cfg["root"]}

    @app.put("/api/settings/library-credentials")
    async def update_library_credentials(request: Request):
        from .library import save_library_credentials
        if gate.host is not None:
            raise HTTPException(403, "远程模式不允许通过网页修改本地凭据")
        data = await request.json()
        if not isinstance(data, dict) or set(data) - {"username", "password"}:
            raise ValueError("仅接受 username 和 password 字段")
        status = save_library_credentials(
            Path(cfg["env_file"]),
            str(data.get("username") or ""),
            str(data.get("password") or ""),
        )
        return {
            "library_credentials_configured": status["configured"],
            "library_username_masked": status["username_masked"],
            "note": "图书馆账号密码已安全写入项目本地 .env（不会写入配置文件或 Git）",
        }

    @app.post("/api/library/login-window")
    async def open_library_login_window():
        if gate.host is not None:
            raise HTTPException(403, "远程模式不可在本机打开浏览器窗口")
        target = service.cfg.get("library_url") or "https://lib.shzu.edu.cn/"
        subprocess.Popen([
            sys.executable, "-m", "precision_molecular_editing.downloads.browser",
            str(config_path), "--library-login", target,
        ])
        return {"status": "opened", "note": "已打开石河子大学图书馆持久化登录窗口。完成 CARSI 登录（建议勾选 7 天免登录）后关闭窗口即可，后续下载将自动复用登录态。"}

    @app.put("/api/settings")
    async def update_settings(request: Request):
        data = await request.json()
        if set(data) - set(public_settings(service.cfg)):
            raise ValueError("仅可更新界面公开设置，不接受密钥或数据目录")
        updated = validate({**service.cfg, **data})
        # The same bind-mounted configuration is also read from the host checkout.
        saved = dict(updated)
        for key in ("root", "env_file"):
            if Path(updated[key]).is_relative_to(PROJECT):
                saved[key] = str(Path(updated[key]).relative_to(PROJECT))
        atomic_write_json(config_path, saved)
        service.cfg = updated
        return {"saved": True, "applies_to": "新任务及下一次手动继续；运行中的任务使用原配置"}

    @app.post("/api/preview")
    async def dry_run(request: Request):
        data = await request.json()
        return preview(validate({**service.cfg, **data}))

    @app.get("/api/jobs")
    def jobs():
        rows = service.store.query("SELECT id,status,error,created_at,updated_at FROM jobs ORDER BY created_at DESC")
        return rows

    @app.post("/api/jobs/clear")
    def clear_jobs(include_extracted: bool = False, include_assets: bool = False):
        with updater.maintenance_lock(PROJECT):
            running_dl = service.store.query("SELECT id FROM jobs WHERE status='running'")
            if running_dl or any(not f.done() for f in futures.values()) or bool(workbench.active):
                raise updater.UpdateBlockedError("当前仍有任务正在后台运行，请先暂停或等待完成后再清空")
            summary = service.clear_jobs(include_extracted=include_extracted, include_assets=include_assets)
            futures.clear()
        return {"cleared": not summary["cleanup_errors"], **summary}

    @app.post("/api/jobs")
    async def create(request: Request):
        import uuid
        from .service import ConcurrentDuplicateJobError
        data = await request.json()
        if set(data) - {"inputs", "topic", "mode", "triage"}:
            raise ValueError("无效任务字段")
        if len(json.dumps(data)) > 100000:
            raise ValueError("任务输入过大")
        with updater.task_admission_lock(PROJECT):
            for _attempt in range(2):
                prepared = service.prepare_create(**data)
                existing = prepared["existing"]
                if existing is not None:
                    jid = existing["id"]
                    existing_cfg = json.loads(existing["config"])
                    active_ids = {k for k, f in futures.items() if not f.done()}
                    if jid in active_ids:
                        if existing_cfg != prepared["cfg"]:
                            raise updater.UpdateBlockedError("相同任务正在使用不同预算或配置运行，请等待完成或先暂停后再重新提交")
                        return {"id": jid}
                    worker_lock = service._acquire_worker_lock(jid)
                    if worker_lock is None:
                        if existing_cfg != prepared["cfg"]:
                            raise updater.UpdateBlockedError("相同任务正由其他进程执行中，请等待完成后再重新提交")
                        return {"id": jid}
                    dispatch_gated(jid, worker_lock, lambda: service.commit_prepared_create(prepared, jid, update_existing=True))
                    return {"id": jid}
                jid = uuid.uuid4().hex[:16]
                cleanup_dir = service.store.root / "jobs" / jid
                worker_lock = service._acquire_worker_lock(jid)
                if worker_lock is None:
                    raise updater.UpdateBlockedError("任务目录锁定失败，请重试")
                try:
                    dispatch_gated(
                        jid,
                        worker_lock,
                        lambda: service.commit_prepared_create(prepared, jid, update_existing=True, expect_new=True),
                        cleanup_dir=cleanup_dir,
                    )
                    return {"id": jid}
                except ConcurrentDuplicateJobError:
                    # Another process inserted the same signature concurrently; loop once to reuse the real ID.
                    continue
            raise updater.UpdateBlockedError("并发创建同一任务冲突，请重试")

    @app.get("/api/jobs/{jid}")
    def job(jid: str):
        return {**service.report(jid), "events": service.store.events(jid)}

    @app.delete("/api/jobs/{jid}")
    def delete_job(jid: str, include_extracted: bool = False, include_assets: bool = False):
        with updater.maintenance_lock(PROJECT):
            row = service.store.job(jid)
            if (
                row["status"] == "running"
                or (futures.get(jid) and not futures[jid].done())
                or jid in workbench.active
            ):
                raise updater.UpdateBlockedError("该任务正在运行中，请先暂停或等待完成后再删除")
            result = service.delete_job(jid, include_extracted=include_extracted, include_assets=include_assets)
            futures.pop(jid, None)
        return result

    @app.post("/api/jobs/{jid}/select")
    async def select(jid: str, request: Request):
        ids = (await request.json()).get("paper_ids", [])
        with updater.task_admission_lock(PROJECT):
            if futures.get(jid) and not futures[jid].done():
                raise updater.UpdateBlockedError("该任务正在运行中，请等待完成或暂停后再修改勾选")
            job_row = service.store.job(jid)
            if job_row["status"] == "running":
                raise updater.UpdateBlockedError("该任务正在运行中，请等待完成或暂停后再修改勾选")
            # Validate inputs BEFORE acquiring worker.lock or queuing on the thread pool.
            service.validate_select(jid, ids)
            worker_lock = service._acquire_worker_lock(jid)
            if worker_lock is None:
                raise updater.UpdateBlockedError("该任务正由其他进程执行中，请等待完成后再修改勾选")
            dispatch_gated(jid, worker_lock, lambda: service.select(jid, ids))
        return {"selected": len(ids)}

    @app.get("/api/triage/borderline")
    def borderline(job_id: str | None = None):
        return service.borderline(job_id)

    @app.post("/api/triage/{pid}/resolve")
    async def adjudicate(pid: str, request: Request):
        from starlette.concurrency import run_in_threadpool
        data = await request.json()
        if not isinstance(data, dict) or set(data) - {"action", "note"}:
            raise ValueError("裁决请求无效")
        def _run_adjudicate():
            with updater.task_admission_lock(PROJECT):
                return service.adjudicate(pid, data.get("action"), data.get("note", ""))
        return await run_in_threadpool(_run_adjudicate)

    @app.get("/api/jobs/{jid}/eligible-manifest")
    def eligible(jid: str):
        return service.eligible_manifest(jid)

    @app.post("/api/jobs/{jid}/recover-stale")
    def recover_stale_job(jid: str):
        with updater.maintenance_lock(PROJECT):
            if futures.get(jid) and not futures[jid].done():
                raise updater.UpdateBlockedError("该任务仍在本服务后台线程中运行，无法作为中断任务恢复")
            return service.recover_stale_running(jid)

    @app.post("/api/jobs/{jid}/{action}")
    def action(jid: str, action: str):
        with updater.task_admission_lock(PROJECT):
            if action in ("resume", "continue"):
                if futures.get(jid) and not futures[jid].done():
                    raise updater.UpdateBlockedError("任务仍在结束当前请求，请稍后再继续")
                service.store.job(jid)
                worker_lock = service._acquire_worker_lock(jid)
                if worker_lock is None:
                    raise updater.UpdateBlockedError("该任务正由其他进程执行中，请等待当前进程结束后再继续")
                dispatch_gated(
                    jid,
                    worker_lock,
                    lambda: service.commit_resume(jid, action, settings_source=service.cfg),
                )
            else:
                service.control(jid, action)
        return {"action": action}

    @app.post("/api/manual/{jid}")
    async def manual(jid: str, request: Request):
        from .net import public_url
        import fcntl
        url = (await request.json()).get("url", "")
        known = {e["data"].get("url") for e in service.store.events(jid) if e["stage"] == "blocked"}
        if url not in known:
            raise ValueError("只能接管本任务中已记录的受阻页面")
        public_url(url, allow_fake_ip=service.cfg.get("allow_fake_ip_dns", False))
        directory = service.store.root / "jobs" / jid
        with (directory / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("请先暂停任务并等待当前请求完成，再接管浏览器")
        with (directory / "manual_browser.log").open("a") as log:
            process = subprocess.Popen([sys.executable, "-m", "precision_molecular_editing.downloads.browser",
                                        str(config_path), jid, url], stdout=log, stderr=log)
        service.store.event(jid, "manual_browser_requested", {"url": url, "pid": process.pid})
        return {"requested": True, "note": "在Linux桌面操作独立浏览器；关闭窗口后点击继续。启动错误见任务事件和manual_browser.log。"}

    @app.get("/api/library")
    def library():
        return service.store.papers()

    @app.post("/api/import/{pid}")
    async def import_file(pid: str, role: str, file: UploadFile):
        limit = service.cfg["max_file_mb"] * 1024 * 1024
        data = await file.read(limit + 1)
        if len(data) > limit:
            raise ValueError("文件超过大小限制")
        with updater.task_admission_lock(PROJECT):
            paper = service.store.paper(pid)
            jid = paper["job_id"]
            if futures.get(jid) and not futures[jid].done():
                raise updater.UpdateBlockedError("该任务正在后台运行中，请先暂停或等待完成后再手动导入文件")
            aid = service.import_file(pid, role, data, file.filename or "import.pdf")
        return {"asset_id": aid}

    @app.get("/api/files/{aid}")
    def file(aid: str, inline: bool = False):
        rows = service.store.query("SELECT * FROM assets WHERE id=?", (aid,))
        if not rows:
            raise HTTPException(404)
        path = Path(rows[0]["path"]).resolve()
        if not path.is_relative_to(service.store.root.resolve()) or not path.is_file():
            raise HTTPException(404)
        import hashlib
        if hashlib.sha256(path.read_bytes()).hexdigest() != rows[0]["sha256"]:
            raise HTTPException(409, "文件哈希发生变化，不能作为已核对文件提供")
        if inline and path.suffix.lower() == ".pdf":
            return FileResponse(path, media_type="application/pdf", filename=path.name, content_disposition_type="inline")
        return FileResponse(path, filename=path.name, content_disposition_type="attachment")

    @app.get("/api/manifests/{jid}")
    def manifest(jid: str):
        with updater.operation_lock(PROJECT):
            service.store.job(jid)
            return service.export(jid)

    @app.get("/workbench.js")
    def workbench_script():
        return FileResponse(Path(__file__).with_name("workbench.js"), media_type="application/javascript", headers={"Cache-Control": "no-store"})

    @app.get("/workbench.css")
    def workbench_style():
        return FileResponse(Path(__file__).with_name("workbench.css"), media_type="text/css", headers={"Cache-Control": "no-store"})

    @app.get("/api/overview")
    def overview():
        return workbench.overview()

    @app.get("/api/v2/settings")
    def v2_settings():
        return workbench.settings()

    @app.put("/api/v2/settings")
    def update_v2(body: dict):
        return workbench.settings(body)

    @app.get("/api/v2/eligible-jobs")
    def eligible_jobs():
        return workbench.eligible_jobs()

    @app.post("/api/v2/jobs/{jid}/dry-run")
    def v2_preview(jid: str):
        with updater.operation_lock(PROJECT):
            return workbench.dry_run(jid)

    @app.post("/api/v2/jobs/{jid}/run")
    def start_v2(jid: str, body: dict | None = None):
        from ..updater import UpdateBlockedError
        if body and body.keys() - {"mode"}:
            raise ValueError("仅支持选择运行模式")
        try:
            return workbench.start(jid, (body or {}).get("mode", "run"))
        except UpdateBlockedError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/api/v2/jobs/{jid}")
    def progress(jid: str):
        return workbench.details(jid)

    @app.get("/api/v2/jobs/{jid}/records")
    def records(jid: str, filter: str = "all", positive: str = "all", q: str = "", page: int = 1, page_size: int = 15):
        return workbench.records(jid, filter, positive, q, page, page_size)

    @app.get("/api/v2/jobs/{jid}/records/{rid}/svg")
    def structures(jid: str, rid: str):
        return workbench.svg(jid, rid)

    @app.post("/api/v2/jobs/{jid}/records/{rid}/review")
    def review(jid: str, rid: str, body: dict):
        with updater.operation_lock(PROJECT):
            return workbench.review_record(jid, rid, body)

    @app.post("/api/v2/jobs/{jid}/export")
    def dataset(jid: str, body: dict):
        with updater.operation_lock(PROJECT):
            return workbench.export(jid, body)

    @app.get("/api/v2/jobs/{jid}/download/{tier}/{artifact}")
    def artifact_download(jid: str, tier: str, artifact: str):
        from fastapi.responses import Response
        name, data = workbench.download(jid, tier, artifact)
        return Response(data, media_type="application/zip" if name.endswith(".zip") else "application/octet-stream",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})

    conflict_root = workbench.root

    def pending(root):
        from .._vendor.io import iter_jsonl
        path = root / "structure_conflicts.jsonl"
        if path.is_file():
            for item in iter_jsonl(path):
                if item["check"]["status"] == "structure_conflict":
                    yield item

    @app.get("/api/v2/conflicts")
    def conflicts():
        result = []
        for job in service.store.query("SELECT id FROM jobs"):
            for item in pending(conflict_root(job["id"])):
                result.append({"job_id": job["id"], "page": item["source"]["page"], "role": item["source"]["role"],
                               **{k: item[k] for k in ("conflict_id", "doi", "side", "label")},
                               **{k: item["check"][k] for k in ("reason", "ocsr", "vision")}})
        return result

    @app.get("/api/v2/conflicts/{jid}/{cid}/{view}")
    def structure_image(jid: str, cid: str, view: str):
        from fastapi.responses import Response
        from ..chemistry_ml.cross_verify import svg
        from ..extraction_v2.layout import sha
        root = conflict_root(jid)
        item = next((r for r in pending(root) if r["conflict_id"] == cid), None)
        if not item or view not in ("png", "ocsr", "vision"):
            raise HTTPException(404)
        if view == "png":
            path = root / "images" / (item["image_sha256"] + ".png")
            if not path.resolve().is_relative_to(root.resolve()) or not path.is_file() or sha(path) != item["image_sha256"]:
                raise HTTPException(409, "原图缺失或已变化")
            return FileResponse(path, media_type="image/png")
        state = json.loads((root / "state.json").read_text())
        return Response(svg(item["check"][view], state["ml"].get("abbreviations")), media_type="image/svg+xml")

    @app.post("/api/v2/conflicts/{jid}/{cid}/resolve")
    def adjudicate(jid: str, cid: str, body: dict):
        import httpx
        from ..extraction_v2.pipeline import resolve
        action, note, smiles = body.get("action"), body.get("note", ""), body.get("smiles")
        if action not in ("ocsr", "vision", "manual", "exclude") or not isinstance(note, str) or len(note) > 1000:
            raise ValueError("裁决选项或备注无效")
        if action == "manual" and (not isinstance(smiles, str) or not 0 < len(smiles) <= 2000):
            raise ValueError("请输入修正后的 SMILES")
        try:
            with updater.operation_lock(PROJECT):
                return resolve(conflict_root(jid), cid, action, smiles, note)
        except updater.UpdateBlockedError:
            raise
        except (ImportError, RuntimeError, OSError, httpx.HTTPError) as exc:
            raise HTTPException(409, "请检查 V2 的文件、映射环境和导出配置") from exc

    @app.get("/api/system/version")
    def system_version():
        from ..updater import current_version
        return current_version(PROJECT)

    @app.post("/api/system/check-update")
    def system_check_update():
        from ..updater import check_update
        return check_update(PROJECT)

    @app.post("/api/system/update")
    def system_update():
        from ..updater import UpdateBlockedError, apply_update
        try:
            return apply_update(PROJECT, service=service, workbench=workbench)
        except UpdateBlockedError as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post("/api/system/restart")
    def system_restart():
        import signal
        import threading
        from ..desktop import RESTART_MARKER, RESTART_MARKER_TOKEN
        from ..updater import UpdateBlockedError
        if gate.host is not None:
            raise HTTPException(403, "远程模式不允许通过网页重启后端")
        desktop_mode = os.environ.get("PME_DESKTOP_MODE") == "1"
        try:
            updater.acquire_restart_lock(PROJECT, service=service, workbench=workbench, keep_locked=desktop_mode)
        except UpdateBlockedError as exc:
            raise HTTPException(409, str(exc)) from exc
        if desktop_mode:
            marker = PROJECT / "work" / RESTART_MARKER
            tmp_marker = marker.with_name(f"{RESTART_MARKER}.{os.getpid()}.{threading.get_ident()}.tmp")
            try:
                marker.parent.mkdir(parents=True, exist_ok=True)
                with tmp_marker.open("w", encoding="utf-8") as fh:
                    fh.write(RESTART_MARKER_TOKEN + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp_marker, marker)
                threading.Timer(0.25, lambda: os.kill(os.getpid(), signal.SIGTERM)).start()
            except Exception:
                try:
                    tmp_marker.unlink(missing_ok=True)
                except Exception:
                    pass
                try:
                    marker.unlink(missing_ok=True)
                except Exception:
                    pass
                if not marker.exists():
                    updater.clear_restarting(PROJECT)
                raise
            return {"restarting": True, "mode": "desktop_managed", "boot_id": boot_id}
        return {"restarting": False, "mode": "manual", "note": "请关闭并重新运行启动命令以加载新版本"}

    return app


def serve(path, port=None, host="127.0.0.1"):
    import uvicorn
    if host != "127.0.0.1":
        raise ValueError("仅允许本机监听")
    if os.environ.get("PME_CONTAINER_HOST") == "1":
        host = "0.0.0.0"
    cfg = load(path)
    uvicorn.run(create_app(path), host=host, port=cfg["port"] if port is None else port, workers=1)
