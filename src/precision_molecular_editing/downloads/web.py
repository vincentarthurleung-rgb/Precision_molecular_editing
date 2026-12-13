from __future__ import annotations

import json
import os
import subprocess
import sys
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
    service = Service(cfg)
    pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="paper-download")
    futures = {}

    @asynccontextmanager
    async def lifespan(app):
        yield
        for jid, future in futures.items():
            if not future.done():
                service.control(jid, "pause")
        pool.shutdown(wait=True, cancel_futures=True)

    app = FastAPI(title="分子编辑 · 文献下载", lifespan=lifespan)
    app.state.service = service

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

    def dispatch(jid):
        current = futures.get(jid)
        if current and not current.done():
            return
        # Config snapshots are persisted per job; worker ownership is also locked on disk.
        futures[jid] = pool.submit(service.run, jid)

    @app.get("/", response_class=HTMLResponse)
    def index():
        return Path(__file__).with_name("ui.html").read_text()

    @app.get("/healthz")
    def health():
        return {"status": "ok", "service": "precision-molecular-editing"}

    @app.get("/api/settings")
    def settings():
        agent = Agent(Path(cfg["root"]) / "status", service.cfg)
        return {**public_settings(service.cfg), "api_key_configured": agent.configured(),
                "api_key_source": "项目本地环境变量／.env", "data_root": cfg["root"]}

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

    @app.post("/api/jobs")
    async def create(request: Request):
        data = await request.json()
        if set(data) - {"inputs", "topic", "mode", "triage"}:
            raise ValueError("无效任务字段")
        if len(json.dumps(data)) > 100000:
            raise ValueError("任务输入过大")
        jid = service.create(**data)
        dispatch(jid)
        return {"id": jid}

    @app.get("/api/jobs/{jid}")
    def job(jid: str):
        return {**service.report(jid), "events": service.store.events(jid)}

    @app.post("/api/jobs/{jid}/select")
    async def select(jid: str, request: Request):
        ids = (await request.json()).get("paper_ids", [])
        service.select(jid, ids)
        dispatch(jid)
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
        return await run_in_threadpool(service.adjudicate, pid, data.get("action"), data.get("note", ""))

    @app.get("/api/jobs/{jid}/eligible-manifest")
    def eligible(jid: str):
        return service.eligible_manifest(jid)

    @app.post("/api/jobs/{jid}/{action}")
    def action(jid: str, action: str):
        if action == "resume" and futures.get(jid) and not futures[jid].done():
            raise ValueError("任务仍在结束当前请求，请稍后再继续")
        service.control(jid, action)
        if action == "resume":
            job_cfg = service.store.job(jid)["config"]
            for key in public_settings(service.cfg):
                job_cfg[key] = service.cfg[key]
            service.store.execute("UPDATE jobs SET config=? WHERE id=?", (json.dumps(job_cfg), jid))
            service.store.event(jid, "resume_settings", {k: job_cfg[k] for k in ("max_calls", "max_total_tokens", "agent_enabled")})
            dispatch(jid)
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
        service.store.job(jid)
        return service.export(jid)

    return app


def serve(path, port=None, host="127.0.0.1"):
    import uvicorn
    if host != "127.0.0.1":
        raise ValueError("仅允许本机监听")
    if os.environ.get("PME_CONTAINER_HOST") == "1":
        host = "0.0.0.0"
    cfg = load(path)
    uvicorn.run(create_app(path), host=host, port=cfg["port"] if port is None else port, workers=1)
