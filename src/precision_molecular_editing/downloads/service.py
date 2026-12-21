from __future__ import annotations

import fcntl
import hashlib
import io
import json
import os
import re
import uuid
import zipfile
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

from .._vendor.io import atomic_write_json
from .agent import Agent, WaitingModel
from .browser import Browser
from .net import AccessBlocked, Network, Page
from .store import Store, encode, now
from . import triage as screening
from .config import triage_profile
from .scope import needs_scope_review
from ..eligibility import gate
from .discovery import DOI, OA_ENRICH_SOURCES, doi, discover, enrich_oa_links, metadata

TERMINAL = {"complete", "needs_review", "partial", "unavailable"}


def identify(value):
    if isinstance(value, dict):
        if set(value) - {"doi", "title", "url", "si_urls", "authors", "year"}:
            raise ValueError("论文对象包含未知字段")
        data = dict(value)
        raw = data.get("doi") or data.get("url") or data.get("title", "")
    else:
        raw, data = str(value).strip(), {}
    if not raw:
        raise ValueError("论文输入不能为空")
    identifier = doi(str(raw))
    if data.get("doi") and not identifier:
        raise ValueError("提供的 DOI 无法识别")
    if identifier:
        data["doi"] = identifier
        data.setdefault("url", "https://doi.org/" + identifier)
    elif str(raw).startswith(("https://", "http://")):
        data.setdefault("url", raw)
    else:
        data.setdefault("title", raw)
    data.setdefault("si_urls", [])
    if not isinstance(data["si_urls"], list) or not all(isinstance(u, str) for u in data["si_urls"]):
        raise ValueError("si_urls 必须为地址数组")
    key = data.get("doi") or data.get("url") or "title:" + re.sub(r"\s+", " ", data["title"].lower())
    data["input"] = value
    return key, data


def preview(cfg):
    unique = dict(identify(v) for v in cfg["inputs"])
    cap = cfg["max_papers"]
    selected_papers = list(unique.values()) if cap <= 0 else list(unique.values())[:cap]
    deferred_inputs = 0 if cap <= 0 else max(0, len(unique) - cap)
    return {"mode": cfg["mode"], "topic": cfg["topic"], "papers": selected_papers,
            "unique_inputs": len(unique), "deferred_inputs": deferred_inputs,
            "source_order": cfg["source_order"], "fallback_enabled": cfg["fallback_enabled"],
            "fallback_url": cfg["fallback_url"], "max_results": cfg["max_results"],
            "budget": {k: cfg[k] for k in ("max_calls", "max_total_tokens", "agent_enabled")},
            "estimated_tokens": None, "estimated_cost": None,
            "estimate_note": "尚无页面输入，无法可靠估算；不编造费用。",
            **({"triage": cfg["triage"]} if cfg.get("triage", {}).get("enabled") else {}),
            "network_calls": 0, "model_calls": 0, "files_written": 0}


def inspect_file(data):
    if data[:1024].lstrip().startswith(b"%PDF-"):
        from pypdf import PdfReader
        reader = PdfReader(io.BytesIO(data))
        if reader.is_encrypted or not len(reader.pages):
            raise ValueError("加密或无页面 PDF")
        text = "\n".join(p.extract_text() or "" for p in reader.pages[:2])[:30000]
        return {"type": "application/pdf", "extension": ".pdf", "pages": len(reader.pages), "first_pages_text": text}
    if zipfile.is_zipfile(io.BytesIO(data)):
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            if len(z.infolist()) > 10000 or sum(i.file_size for i in z.infolist()) > 500 * 1024 * 1024:
                raise ValueError("附件压缩包解压规模超过限制")
            if z.testzip():
                raise ValueError("附件压缩包校验失败")
            if "xl/workbook.xml" in z.namelist() and "[Content_Types].xml" in z.namelist():
                return {"type": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", "extension": ".xlsx", "pages": None, "first_pages_text": ""}
        return {"type": "application/zip", "extension": ".zip", "pages": None, "first_pages_text": ""}
    raise ValueError("内容不是可解析 PDF 或 SI ZIP；不会将 HTML 保存成 PDF")


def identity_check(info, paper, role, binding, parent_verified):
    text = info["first_pages_text"].lower()
    expected = paper.get("doi")
    found = sorted(set(doi(m[0]) for m in DOI.finditer(text)))
    tokens = re.findall(r"[a-z0-9]+", paper.get("title", "").lower())
    compact = " ".join(re.findall(r"[a-z0-9]+", text))
    title_score = sum(t in compact.split() for t in tokens) / len(tokens) if tokens else None
    authors = paper.get("authors", [])
    first = authors[0].get("family", "") if authors and isinstance(authors[0], dict) else (authors[0] if authors else "")
    author_ok = first.lower() in text if first else None
    if paper.get("metadata_conflicts"):
        status, reason = "conflict", "输入标题与DOI元数据不一致，需人工核对"
    elif role == "si" and binding == "explicit_attachment_link" and parent_verified:
        status, reason = "verified", "与已核对正文落地页具有明确附件关系"
    elif expected and expected in found and (title_score is None or title_score >= .65) and author_ok is not False:
        status, reason = "verified", "PDF前两页 DOI 一致，已提供标题时同时核对标题"
    elif title_score is not None and title_score >= .9 and author_ok:
        status, reason = "verified", "标题和第一作者一致；DOI仍保留独立核对结果"
    elif expected and found and expected not in found:
        status, reason = "conflict", "前两页存在其他DOI而未找到目标DOI，需人工核对"
    else:
        status, reason = "needs_review", "身份信息或附件关系不足"
    return {"status": status, "reason": reason, "expected_doi": expected, "observed_dois": found,
            "title_token_match": title_score, "first_author_match": author_ok,
            "binding": binding, "human_reviewed": False}


class Interrupted(Exception):
    pass


class ConcurrentDuplicateJobError(RuntimeError):
    def __init__(self, existing_jid: str):
        super().__init__(existing_jid)
        self.existing_jid = existing_jid


class Service:
    def __init__(self, cfg, *, network_factory=Network, browser_factory=Browser):
        self.cfg, self.store = cfg, Store(cfg["root"])
        self.network_factory, self.browser_factory = network_factory, browser_factory

    def _acquire_worker_lock(self, jid):
        directory = self.store.root / "jobs" / jid
        directory.mkdir(parents=True, exist_ok=True)
        lock = (directory / "worker.lock").open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            lock.close()
            return None

    def _try_lock_existing_worker(self, jid):
        lock_path = self.store.root.resolve() / "jobs" / jid / "worker.lock"
        if not lock_path.exists():
            return "none"
        lock = lock_path.open("a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return lock
        except BlockingIOError:
            lock.close()
            return None

    @staticmethod
    def _release_worker_lock(lock):
        if lock is None:
            return
        try:
            fcntl.flock(lock, fcntl.LOCK_UN)
        except Exception:
            pass
        try:
            lock.close()
        except Exception:
            pass

    def create(self, inputs=None, topic=None, mode=None, triage=None, *, active_job_ids=None, legacy_default_pairs=(), update_existing=True):
        from .. import updater

        cfg = dict(self.cfg)
        if triage is not None or "triage" in cfg:
            cfg["triage"] = triage_profile(triage if triage is not None else cfg["triage"])
        if inputs is not None:
            cfg["inputs"] = inputs
        if topic is not None:
            cfg["topic"] = topic.strip()
        if mode:
            cfg["mode"] = mode
        if cfg["mode"] not in ("papers", "topic") or not isinstance(cfg["inputs"], list):
            raise ValueError("mode 必须为papers/topic，inputs必须为数组")
        if cfg["mode"] == "topic" and not cfg["topic"]:
            raise ValueError("请输入检索主题")
        if cfg["mode"] == "papers" and not cfg["inputs"]:
            raise ValueError("请输入至少一篇论文")
        identified = dict(identify(v) for v in cfg["inputs"])
        signature = hashlib.sha256(encode(cfg).encode()).hexdigest()
        existing_rows = self.store.query("SELECT id,status,config FROM jobs WHERE signature=?", (signature,))
        if not existing_rows and legacy_default_pairs:
            matched_legacy = []
            seen_ids = set()
            for legacy_mp, legacy_mr in legacy_default_pairs:
                alt = {**cfg, "max_papers": legacy_mp, "max_results": legacy_mr}
                alt_sig = hashlib.sha256(encode(alt).encode()).hexdigest()
                for row in self.store.query(
                    "SELECT id,status,config FROM jobs WHERE signature=? AND status!='cancelled'",
                    (alt_sig,),
                ):
                    if row["id"] not in seen_ids:
                        seen_ids.add(row["id"])
                        matched_legacy.append(row)
            if len(matched_legacy) == 1:
                existing_rows = matched_legacy
            elif len(matched_legacy) > 1:
                raise ValueError("检测到多个匹配的历史任务，请使用 --job-id 指定要续跑的任务 ID: " + ", ".join(r["id"] for r in matched_legacy))
        if existing_rows:
            existing = existing_rows[0]
            jid = existing["id"]
            existing_cfg = json.loads(existing["config"])
            is_running = existing["status"] == "running" or (active_job_ids is not None and jid in active_job_ids)
            if update_existing and existing_cfg != cfg:
                if is_running:
                    raise updater.UpdateBlockedError("相同任务正在使用不同预算或配置运行，请等待完成或先暂停后再重新提交")
                lock = self._acquire_worker_lock(jid)
                if lock is None:
                    raise updater.UpdateBlockedError("相同任务正由其他进程执行中，请等待完成后再重新提交")
                try:
                    self.store.execute("UPDATE jobs SET config=?,updated_at=? WHERE id=?", (encode(cfg), now(), jid))
                    self.store.event(jid, "resubmit_settings", {
                        "max_papers": cfg["max_papers"],
                        "max_results": cfg["max_results"],
                        "max_calls": cfg["max_calls"],
                        "max_total_tokens": cfg["max_total_tokens"],
                        "agent_enabled": cfg["agent_enabled"],
                    })
                finally:
                    self._release_worker_lock(lock)
        else:
            jid = self.store.create_job(signature, cfg, list(identified.values()))
        if cfg["mode"] == "papers":
            for key, data in identified.items():
                self.store.add_paper(jid, key, data, selected=not cfg.get("triage", {}).get("enabled"))
        return jid

    def control(self, jid, action):
        from .. import updater
        if action not in ("pause", "resume", "continue", "cancel"):
            raise ValueError("无效操作")
        if action in ("resume", "continue"):
            self.commit_resume(jid, action)
            return
        ts = now()
        with self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT status,control FROM jobs WHERE id=?", (jid,)).fetchone()
            if not row:
                raise KeyError("任务不存在")
            cur_status = row["status"]
            if cur_status in ("complete", "cancelled"):
                verb = "暂停" if action == "pause" else "取消"
                raise updater.UpdateBlockedError(f"任务已处于 {cur_status} 状态，无法{verb}")
            new_status = "cancelled" if action == "cancel" else "paused"
            con.execute(
                "UPDATE jobs SET control=?,status=?,updated_at=? WHERE id=?",
                (action, new_status, ts, jid),
            )
            con.execute(
                "INSERT INTO events(job_id,time,stage,data) VALUES(?,?,?,?)",
                (jid, ts, "control", encode({"action": action})),
            )

    def _finalize_job_status(self, jid, target_status, error="", *, respect_control=True):
        """Atomically publish the final job status while respecting any latest pause/cancel intent."""
        ts = now()
        with self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT status,control FROM jobs WHERE id=?", (jid,)).fetchone()
            if not row:
                raise KeyError("任务不存在")
            control = row["control"] or ""
            final_status = target_status
            if respect_control and control == "cancel":
                final_status = "cancelled"
            elif respect_control and control == "pause":
                final_status = "paused"
            con.execute(
                "UPDATE jobs SET status=?,error=?,updated_at=? WHERE id=?",
                (final_status, error, ts, jid),
            )
            return final_status

    def checkpoint(self, jid):
        control = self.store.job(jid)["control"]
        if control:
            raise Interrupted(control)

    def prepare_create(self, inputs=None, topic=None, mode=None, triage=None):
        """Validate create payload and inspect existing job WITHOUT writing to SQLite."""
        cfg = dict(self.cfg)
        if triage is not None or "triage" in cfg:
            cfg["triage"] = triage_profile(triage if triage is not None else cfg["triage"])
        if inputs is not None:
            cfg["inputs"] = inputs
        if topic is not None:
            cfg["topic"] = topic.strip()
        if mode:
            cfg["mode"] = mode
        if cfg["mode"] not in ("papers", "topic") or not isinstance(cfg["inputs"], list):
            raise ValueError("mode 必须为papers/topic，inputs必须为数组")
        if cfg["mode"] == "topic" and not cfg["topic"]:
            raise ValueError("请输入检索主题")
        if cfg["mode"] == "papers" and not cfg["inputs"]:
            raise ValueError("请输入至少一篇论文")
        identified = dict(identify(v) for v in cfg["inputs"])
        signature = hashlib.sha256(encode(cfg).encode()).hexdigest()
        existing_rows = self.store.query("SELECT id,status,config FROM jobs WHERE signature=?", (signature,))
        return {
            "cfg": cfg,
            "identified": identified,
            "signature": signature,
            "existing": existing_rows[0] if existing_rows else None,
        }

    def commit_prepared_create(self, prepared, jid, *, update_existing=True, expect_new=False):
        """Atomically persist a new or reused job and its papers in one SQLite transaction."""
        import uuid
        cfg = prepared["cfg"]
        identified = prepared["identified"]
        signature = prepared["signature"]
        ts = now()
        with self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            existing = con.execute("SELECT id,status,config FROM jobs WHERE signature=?", (signature,)).fetchone()
            if existing:
                target_jid = existing["id"]
                if expect_new and target_jid != jid:
                    raise ConcurrentDuplicateJobError(target_jid)
                existing_cfg = json.loads(existing["config"])
                if existing["status"] == "running":
                    con.execute("UPDATE jobs SET status='queued',updated_at=? WHERE id=?", (ts, target_jid))
                    con.execute(
                        "INSERT INTO events(job_id,time,stage,data) VALUES(?,?,?,?)",
                        (target_jid, ts, "stale_running_recovered", encode({"reason": "resubmitted_without_live_worker"})),
                    )
                if update_existing and existing_cfg != cfg:
                    con.execute("UPDATE jobs SET config=?,updated_at=? WHERE id=?", (encode(cfg), ts, target_jid))
                    con.execute(
                        "INSERT INTO events(job_id,time,stage,data) VALUES(?,?,?,?)",
                        (
                            target_jid,
                            ts,
                            "resubmit_settings",
                            encode({
                                "max_papers": cfg["max_papers"],
                                "max_results": cfg["max_results"],
                                "max_calls": cfg["max_calls"],
                                "max_total_tokens": cfg["max_total_tokens"],
                                "agent_enabled": cfg["agent_enabled"],
                            }),
                        ),
                    )
            else:
                target_jid = jid
                con.execute(
                    "INSERT INTO jobs(id,signature,created_at,updated_at,status,config,inputs) VALUES(?,?,?,?,?,?,?)",
                    (target_jid, signature, ts, ts, "queued", encode(cfg), encode(list(identified.values()))),
                )
            if cfg["mode"] == "papers":
                selected = not cfg.get("triage", {}).get("enabled")
                status = "queued" if selected else "candidate"
                for key, data in identified.items():
                    pid = uuid.uuid5(uuid.NAMESPACE_URL, target_jid + ":" + key).hex[:20]
                    con.execute(
                        "INSERT OR IGNORE INTO papers VALUES(?,?,?,?,?,?,?)",
                        (pid, target_jid, key, encode(data), status, int(selected), ts),
                    )
        return target_jid

    def commit_resume(self, jid, action, *, settings_source=None):
        """Atomically update control, paper retry states, job config, and events in one SQLite transaction."""
        from .config import public_settings
        if action not in ("resume", "continue"):
            raise ValueError("无效操作")
        ts = now()
        with self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
            if not row:
                raise KeyError("任务不存在")
            job_cfg = json.loads(row["config"])
            if settings_source is not None:
                for key in public_settings(settings_source):
                    job_cfg[key] = settings_source[key]
            con.execute(
                "UPDATE jobs SET control='',status='queued',config=?,updated_at=? WHERE id=?",
                (encode(job_cfg), ts, jid),
            )
            if action == "resume":
                retryable = {"blocked", "waiting_model", "failed", "budget_stopped", "unavailable", "partial"}
                paper_rows = con.execute("SELECT * FROM papers WHERE job_id=? ORDER BY rowid", (jid,)).fetchall()
                for prow in paper_rows:
                    pdata = json.loads(prow["data"])
                    pstatus = prow["status"]
                    pselected = prow["selected"]
                    changed = False
                    if pselected and pstatus in retryable:
                        pdata["retry_requested"] = True
                        pdata["attempted_urls"] = []
                        pstatus = "queued"
                        changed = True
                    decision = pdata.get("triage", {})
                    if decision.get("status") == "post_borderline" and pdata.get("pre_triage"):
                        retry_download = decision["code"] in ("missing_paper", "missing_si")
                        retry_gate = decision["code"] in ("model_disabled", "invalid_model_result")
                        if retry_download or retry_gate:
                            pdata["retry_requested"] = True
                            pdata["attempted_urls"] = []
                            pre = pdata["pre_triage"]
                            pdata["triage"] = pre
                            new_status = "queued" if retry_download else "gate_pending"
                            self.store.decide_in_tx(
                                con,
                                prow["id"],
                                jid,
                                pdata,
                                pre,
                                selected=True,
                                status=new_status,
                                timestamp=ts,
                                event="triage_recheck_requested",
                            )
                            changed = False
                    elif pstatus == "queued" and pdata.get("attempted_urls"):
                        pdata["attempted_urls"] = []
                        changed = True
                    if changed:
                        con.execute(
                            "UPDATE papers SET data=?,status=?,updated_at=? WHERE id=?",
                            (encode(pdata), pstatus, ts, prow["id"]),
                        )
            con.execute(
                "INSERT INTO events(job_id,time,stage,data) VALUES(?,?,?,?)",
                (jid, ts, "control", encode({"action": action})),
            )
            if settings_source is not None:
                con.execute(
                    "INSERT INTO events(job_id,time,stage,data) VALUES(?,?,?,?)",
                    (jid, ts, "resume_settings", encode({k: job_cfg[k] for k in ("max_calls", "max_total_tokens", "agent_enabled")})),
                )

    def validate_select(self, jid, ids):
        job = self.store.job(jid)
        if job["config"].get("triage", {}).get("enabled"):
            raise ValueError("筛选任务请通过边界待确认进行裁决")
        known = {p["id"] for p in self.store.papers(jid)}
        if not ids or not set(ids).issubset(known):
            raise ValueError("请选择本任务内的候选论文")
        max_p = job["config"]["max_papers"]
        if max_p > 0 and len(ids) > max_p:
            raise ValueError("超过本批论文预算")

    def select(self, jid, ids):
        self.validate_select(jid, ids)
        ts = now()
        with self.store.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("UPDATE papers SET selected=0 WHERE job_id=?", (jid,))
            for pid in ids:
                con.execute("UPDATE papers SET selected=1,status=CASE WHEN status='candidate' THEN 'queued' ELSE status END WHERE id=?", (pid,))
            con.execute("UPDATE jobs SET status='queued',error='',updated_at=? WHERE id=?", (ts, jid))

    def clear_jobs(self, *, include_extracted: bool = False, include_assets: bool = False):
        import shutil
        from .. import updater
        jobs_dir = self.store.root.resolve() / "jobs"
        if jobs_dir.is_symlink():
            raise ValueError("任务目录为符号链接，请先核对存储位置")
        summary = {"removed_jobs": 0, "skipped_extracted": 0, "skipped_assets": 0, "cleanup_errors": []}
        held_locks = []
        try:
            with self.store.connect() as con:
                con.execute("BEGIN IMMEDIATE")
                assets = {r[0] for r in con.execute(
                    "SELECT DISTINCT p.job_id FROM papers p JOIN assets a ON p.id=a.paper_id")}
                rows = con.execute("SELECT id FROM jobs").fetchall()
                eligible = []
                for row in rows:
                    jid = row["id"]
                    child = jobs_dir / jid
                    if not re.fullmatch(r"[a-zA-Z0-9_-]+", jid) or child.is_symlink():
                        summary["cleanup_errors"].append(f"{jid}: 请核对任务目录")
                        continue
                    if not include_extracted and (child / "extraction_v2").exists():
                        summary["skipped_extracted"] += 1
                        continue
                    if jid in assets and not include_assets:
                        summary["skipped_assets"] += 1
                        continue
                    wlock = self._try_lock_existing_worker(jid)
                    if wlock is None:
                        raise updater.UpdateBlockedError("当前仍有任务正由其他进程持锁执行或交接中，请等待完成后再清空")
                    if wlock != "none":
                        held_locks.append(wlock)
                    eligible.append((jid, child))
                for jid, child in eligible:
                    # Retain the DB registration on I/O failure so the same action can retry.
                    try:
                        if child.exists():
                            shutil.rmtree(child)
                    except OSError as exc:
                        summary["cleanup_errors"].append(f"{jid}: {type(exc).__name__}")
                        continue
                    con.execute("DELETE FROM triage_decisions WHERE paper_id IN (SELECT id FROM papers WHERE job_id=?)", (jid,))
                    con.execute("DELETE FROM events WHERE job_id=?", (jid,))
                    con.execute("DELETE FROM assets WHERE paper_id IN (SELECT id FROM papers WHERE job_id=?)", (jid,))
                    con.execute("DELETE FROM papers WHERE job_id=?", (jid,))
                    con.execute("DELETE FROM jobs WHERE id=?", (jid,))
                    summary["removed_jobs"] += 1
        finally:
            for lock in held_locks:
                self._release_worker_lock(lock)
        return summary

    def delete_job(self, jid, *, include_extracted: bool = False, include_assets: bool = False):
        import shutil
        from .. import updater
        if not isinstance(jid, str) or not re.fullmatch(r"[a-zA-Z0-9_-]+", jid):
            raise ValueError("无效的任务 ID")
        jobs_dir = self.store.root.resolve() / "jobs"
        if jobs_dir.is_symlink():
            raise ValueError("任务目录为符号链接，请先核对存储位置")
        child = jobs_dir / jid
        if child.is_symlink():
            raise ValueError("任务目录为符号链接，已拒绝删除")
        wlock = None
        try:
            with self.store.connect() as con:
                con.execute("BEGIN IMMEDIATE")
                row = con.execute("SELECT id FROM jobs WHERE id=?", (jid,)).fetchone()
                if not row:
                    raise KeyError("任务不存在")
                wlock = self._try_lock_existing_worker(jid)
                if wlock is None:
                    raise updater.UpdateBlockedError("该任务正由其他进程持锁执行或交接中，请等待完成后再删除")
                if not include_extracted and (child / "extraction_v2").exists():
                    raise ValueError("该任务已包含 V2 提取/审阅/导出数据，如需强制删除请再次确认")
                asset_count = con.execute(
                    "SELECT COUNT(*) FROM assets a JOIN papers p ON a.paper_id=p.id WHERE p.job_id=?",
                    (jid,),
                ).fetchone()[0]
                if not include_assets and asset_count > 0:
                    raise ValueError(f"该任务已登记 {asset_count} 个已下载/导入的文献文件；删除将移除文献库索引（原文件保留在 files/ 目录），如需删除请再次确认")
                if child.exists():
                    shutil.rmtree(child)
                con.execute("DELETE FROM triage_decisions WHERE paper_id IN (SELECT id FROM papers WHERE job_id=?)", (jid,))
                con.execute("DELETE FROM events WHERE job_id=?", (jid,))
                con.execute("DELETE FROM assets WHERE paper_id IN (SELECT id FROM papers WHERE job_id=?)", (jid,))
                con.execute("DELETE FROM papers WHERE job_id=?", (jid,))
                con.execute("DELETE FROM jobs WHERE id=?", (jid,))
        finally:
            if wlock not in (None, "none"):
                self._release_worker_lock(wlock)
        return {"deleted": True, "id": jid, "removed_asset_records": asset_count}

    def recover_stale_running(self, jid):
        """Transition a crashed/abandoned running job to paused after verifying worker.lock is free."""
        from .. import updater
        row = self.store.job(jid)
        if row["status"] != "running":
            return {"recovered": False, "id": jid, "status": row["status"]}
        lock = self._acquire_worker_lock(jid)
        if lock is None:
            raise updater.UpdateBlockedError("该任务正由存活的工作进程执行中，无法作为中断任务恢复")
        try:
            ts = now()
            with self.store.connect() as con:
                con.execute("BEGIN IMMEDIATE")
                cur = con.execute("SELECT status FROM jobs WHERE id=?", (jid,)).fetchone()
                if not cur:
                    raise KeyError("任务不存在")
                if cur["status"] != "running":
                    return {"recovered": False, "id": jid, "status": cur["status"]}
                con.execute("UPDATE jobs SET status='paused',control='pause',updated_at=? WHERE id=?", (ts, jid))
                con.execute(
                    "INSERT INTO events(job_id,time,stage,data) VALUES(?,?,?,?)",
                    (jid, ts, "stale_running_recovered", encode({"reason": "manual_stale_recovery"})),
                )
            return {"recovered": True, "id": jid, "status": "paused"}
        finally:
            self._release_worker_lock(lock)

    def run(self, jid, *, sync_cfg=None, resume_if_controlled=False, retry=False, worker_lock=None):
        from .. import updater
        from . import config as dl_config
        directory = self.store.root / "jobs" / jid
        directory.mkdir(parents=True, exist_ok=True)
        lock = worker_lock
        try:
            with updater.operation_lock(dl_config.PROJECT):
                if lock is None:
                    lock = self._acquire_worker_lock(jid)
                    if lock is None:
                        return {"id": jid, "status": "already_running"}
                if retry:
                    self.commit_resume(jid, "resume", settings_source=sync_cfg)
                elif sync_cfg is not None or (resume_if_controlled and self.store.job(jid)["control"]):
                    self.commit_resume(jid, "continue", settings_source=sync_cfg)
                return self._run(jid, directory)
        finally:
            self._release_worker_lock(lock)

    def _run(self, jid, directory):
        cfg = self.store.job(jid)["config"]
        event = lambda stage, data: self.store.event(jid, stage, data)
        agent = None
        net = None
        browser = None
        target_status = None
        primary_error = ""
        respect_control = True
        recorded_job_failed = False
        try:
            agent = Agent(directory, cfg)
            net = self.network_factory(cfg, event)
            browser = self.browser_factory(directory / "browser", cfg, event)
            self.checkpoint(jid)
            self.store.update_job(jid, "running")
            smart = cfg.get("triage", {}).get("enabled")
            if smart:
                self._screen(jid, cfg, net, browser, agent, event)
            elif cfg["mode"] == "topic" and not self.store.papers(jid):
                self._search(jid, cfg, net, browser, agent)
                target_status = "awaiting_selection"
            if target_status is None and not smart and cfg["mode"] == "topic" and not any(p["selected"] for p in self.store.papers(jid)):
                target_status = "awaiting_selection"
            if target_status is None:
                completed = 0
                deferred = False
                # Process never-attempted queued papers before previously attempted or retried papers
                # so alternating retry/continue can never let an older paper jump ahead of fresh ones.
                ordered_papers = [
                    p for _, p in sorted(
                        enumerate(self.store.papers(jid)),
                        key=lambda item: (
                            1 if (item[1]["data"].get("retry_requested") or item[1]["data"].get("attempted_once")) else 0,
                            item[0],
                        ),
                    )
                ]
                for paper in ordered_papers:
                    if not paper["selected"]:
                        continue
                    if smart and paper["data"]["triage"]["status"] not in ("pre_auto_approved", "human_approved"):
                        continue
                    if not smart and paper["status"] in TERMINAL:
                        if paper["status"] != "complete" or (self._has(paper["id"], "paper") and self._has(paper["id"], "si")):
                            continue
                        paper["data"]["attempted_urls"] = []
                        self.store.event(jid, "cached_file_missing_or_changed", {"paper_id": paper["id"]})
                    elif paper["status"] in ("blocked", "failed", "waiting_model", "budget_stopped"):
                        # Only explicitly re-queued papers (via resume) are retried; continue skips prior failures.
                        continue
                    if cfg["max_papers"] > 0 and completed >= cfg["max_papers"]:
                        deferred = True
                        break
                    changed_flags = bool(paper["data"].pop("retry_requested", None))
                    if not paper["data"].get("attempted_once"):
                        paper["data"]["attempted_once"] = True
                        changed_flags = True
                    if changed_flags:
                        self.store.update_paper(paper["id"], paper["data"], paper["status"])
                    self.checkpoint(jid)
                    try:
                        if not smart or paper["status"] not in ("complete", "gate_pending"):
                            self._paper(jid, paper, cfg, net, browser, agent)
                        self.checkpoint(jid)
                        if smart:
                            current = self.store.paper(paper["id"])
                            result = gate.evaluate(current["assets"], cfg["triage"], directory, agent)
                            download_status = current["status"]
                            if download_status == "gate_pending":
                                download_status = "complete" if self._has(current["id"], "paper") and self._has(current["id"], "si") else "partial"
                            self.store.decide(current, result, selected=False, status=download_status)
                    except Interrupted:
                        raise
                    except WaitingModel as exc:
                        self.store.update_paper(paper["id"], self.store.paper(paper["id"])["data"], "waiting_model")
                        event("waiting_model", {"paper_id": paper["id"], "reason": str(exc)})
                    except Exception as exc:
                        if "model_" in str(exc) or "dispatch" in str(exc):
                            target_status = "budget_stopped"
                            primary_error = str(exc)[:500]
                            respect_control = False
                            event("budget_stopped", {"reason": primary_error})
                            break
                        self.store.update_paper(paper["id"], self.store.paper(paper["id"])["data"], "failed")
                        event("paper_failed", {"paper_id": paper["id"], "error_type": type(exc).__name__, "reason": str(exc)[:500]})
                    completed += 1
                if target_status is None:
                    states = {p["status"] for p in self.store.papers(jid) if p["selected"]}
                    target_status = "batch_limit" if deferred else "needs_attention" if states & {"blocked", "failed", "waiting_model", "needs_review", "partial", "unavailable"} else "complete"
                    if smart and not deferred and self.borderline(jid):
                        target_status = "needs_attention"
        except AccessBlocked as exc:
            event("blocked", {"reason": exc.reason, "url": exc.url})
            target_status = "blocked"
            primary_error = exc.reason[:500]
            respect_control = False
        except Interrupted as exc:
            target_status = "cancelled" if str(exc) == "cancel" else "paused"
            respect_control = True
        except Exception as exc:
            target_status = "budget_stopped" if "model_" in str(exc) or "dispatch" in str(exc) else "failed"
            primary_error = str(exc)[:500]
            respect_control = False
            event("job_failed", {"error_type": type(exc).__name__, "reason": primary_error})
            recorded_job_failed = True
        finally:
            cleanup_errors = []
            if browser is not None:
                try:
                    browser.close()
                except Exception as exc:
                    cleanup_errors.append(f"browser.close: {type(exc).__name__}: {exc}")
            if net is not None:
                try:
                    net.close()
                except Exception as exc:
                    cleanup_errors.append(f"net.close: {type(exc).__name__}: {exc}")
            try:
                self.export(jid)
            except Exception as exc:
                cleanup_errors.append(f"export: {type(exc).__name__}: {exc}")
            if agent is not None:
                try:
                    atomic_write_json(directory / "model_usage.json", agent.stats())
                except Exception as exc:
                    cleanup_errors.append(f"model_usage: {type(exc).__name__}: {exc}")
            if cleanup_errors:
                try:
                    event("cleanup_error", {"errors": cleanup_errors})
                except Exception:
                    pass
                combined_error = "; ".join(part for part in [primary_error, *cleanup_errors] if part)[:500]
                if target_status in (None, "complete", "needs_attention", "batch_limit", "awaiting_selection"):
                    target_status = "failed"
                    respect_control = False
                if not recorded_job_failed and target_status == "failed":
                    try:
                        event("job_failed", {"error_type": "CleanupOrPersistError", "reason": combined_error})
                    except Exception:
                        pass
            else:
                combined_error = primary_error
            self._finalize_job_status(jid, target_status or "failed", combined_error, respect_control=respect_control)
        return self.report(jid)

    def _screen(self, jid, cfg, net, browser, agent, event):
        profile = cfg["triage"]
        if cfg["mode"] == "topic" and not self.store.papers(jid):
            rows = discover(cfg["topic"], cfg["max_results"], net, browser, event, lambda: self.checkpoint(jid))
            for data in rows:
                key = data["doi"] or "title:" + data["title"].casefold()
                self.store.add_paper(jid, key, data, selected=False)
        # Keep the old verdict and asset bindings available to the human reviewer.
        papers = self.store.papers(jid)
        for paper in papers:
            old = paper["data"].get("triage", {})
            if needs_scope_review(old, profile):
                stage = "pre" if old["status"] == "pre_auto_approved" else "post"
                report = screening.decision(stage + "_borderline", "scope_recheck",
                                            "旧外周判定缺少有效的外周命中证据，请重新核对",
                                            previous_decision=old, asset_hashes=old.get("asset_hashes", {}),
                                            evidence_quotes=old.get("evidence_quotes", []),
                                            missing_checks=["peripheral_editing_match"])
                self.store.decide(paper, report, selected=False, status=report["status"], event="scope_recheck")

        def needs_screening(paper):
            old = paper["data"].get("triage")
            return not old or (old["status"] == "pre_borderline" and old["code"] == "model_disabled"
                               and cfg["agent_enabled"] and agent.configured())

        pending = [p for p in papers if needs_screening(p)]
        if not pending:
            return
        known = screening.collected(self.store, jid)
        known.update(p["data"]["doi"] for p in papers if not needs_screening(p) and p["data"].get("doi"))
        known_titles = {
            fp for p in papers if not needs_screening(p)
            for fp in (screening.title_fingerprint(p["data"].get("title")),) if fp
        }
        # Prefer English international editions (e.g. anie.*) over German mirror editions (ange.*) when deduplicating by title.
        pending.sort(key=lambda p: 1 if "10.1002/ange." in (p["data"].get("doi") or "").lower() else 0)
        reference, state = screening.reference_dois(profile)
        event("reference_db_dedup", {"reference_db_dedup": state})
        survivors = []
        for paper in pending:
            self.checkpoint(jid)
            data = paper["data"]
            result = screening.hard_filter(data, known, reference, profile["exclude_types"], known_titles)
            if not result and (cfg["mode"] == "papers" or (not data.get("abstract") and data.get("doi"))):
                try:
                    data = paper["data"] = self.resolve(data, net, screening_enabled=True)
                except Exception as exc:
                    event("metadata_unavailable", {"paper_id": paper["id"], "error_type": type(exc).__name__})
                result = screening.hard_filter(data, known, reference, profile["exclude_types"], known_titles)
            if data.get("doi"):
                known.add(data["doi"])
            tfp = screening.title_fingerprint(data.get("title"))
            if tfp:
                known_titles.add(tfp)
            data["reference_db_dedup"] = state
            if result:
                self.store.decide(paper, result, selected=False, status=result["status"])
            else:
                survivors.append(paper)
        for paper in survivors:
            self.checkpoint(jid)
            result = screening.screen(agent, paper, profile)
            approved = result["status"] == "pre_auto_approved"
            self.store.decide(paper, result, selected=approved, status="queued" if approved else result["status"])

    def _search(self, jid, cfg, net, browser, agent):
        try:
            queries = agent.queries(cfg["topic"])
        except WaitingModel:
            queries = [cfg["topic"]]
            self.store.event(jid, "model_deferred", {"reason": "未启用DeepSeek，使用原始主题检索"})
        for query in queries:
            self.checkpoint(jid)
            url = "https://scholar.google.com/scholar?q=" + quote(query)
            page = browser.snapshot(url)
            # Parse Scholar result cards separately so links never become fabricated metadata.
            from bs4 import BeautifulSoup
            html = browser.page.content()
            soup = BeautifulSoup(html, "html.parser")
            cards = soup.select(".gs_r.gs_or.gs_scl")
            if cfg["max_results"] > 0:
                cards = cards[:cfg["max_results"]]
            for card in cards:
                heading = card.select_one(".gs_rt")
                link = heading.select_one("a[href]") if heading else None
                if not link:
                    continue
                item = {"title": re.sub(r"^\[(?:PDF|HTML|BOOK|CITATION)\]\s*", "", heading.get_text(" ", strip=True)), "url": urljoin(page.url, link["href"]),
                        "discovery_url": url, "search_excerpt": card.get_text(" ", strip=True)[:2000]}
                key, data = identify(item["url"])
                data.update(item)
                self.store.add_paper(jid, key, data, selected=False)
                if cfg["max_results"] > 0 and len(self.store.papers(jid)) >= cfg["max_results"]:
                    return
        if not self.store.papers(jid):
            raise ValueError("未找到可识别的Scholar结果；请检查检索词或浏览器快照")

    def resolve(self, data, net, screening_enabled=False):
        data = dict(data)
        if not data.get("doi") and data.get("title") and not data.get("title_lookup_done"):
            query_url = "https://api.crossref.org/works?query.title=" + quote(data["title"]) + "&rows=5"
            raw, _, _ = net.get(query_url)
            candidates = json.loads(raw)["message"]["items"]
            normalize_title = lambda s: " ".join(re.findall(r"\w+", s.casefold()))
            matches = [c for c in candidates if c.get("title") and normalize_title(c["title"][0]) == normalize_title(data["title"])]
            unique = {c.get("DOI", "").lower() for c in matches if c.get("DOI")}
            data["title_lookup_done"] = True
            data["metadata_candidates"] = [{"doi": c.get("DOI"), "title": (c.get("title") or [""])[0]} for c in candidates]
            if len(unique) == 1:
                data["doi"] = unique.pop()
                data.setdefault("url", "https://doi.org/" + data["doi"])
        if data.get("doi") and not data.get("metadata_resolved"):
            raw, _, _ = net.get("https://api.crossref.org/works/" + quote(data["doi"], safe=""))
            message = json.loads(raw)["message"]
            if message.get("DOI") and message["DOI"].lower() != data["doi"]:
                raise ValueError("Crossref返回的DOI与请求不一致")
            resolved_title = (message.get("title") or [data.get("title", "")])[0]
            if data.get("title") and " ".join(re.findall(r"\w+", data["title"].casefold())) != " ".join(re.findall(r"\w+", resolved_title.casefold())):
                data["metadata_conflicts"] = [{"field": "title", "input": data["title"], "crossref": resolved_title}]
            data.update(title=resolved_title,
                        authors=message.get("author", []), publisher_url=message.get("URL"),
                        metadata_resolved=True, metadata_source="https://api.crossref.org/works/" + data["doi"])
            if screening_enabled:
                extra = metadata("crossref", message)
                for key in ("abstract", "venue", "types", "discovery_sources"):
                    if key in ("discovery_sources", "types"):
                        data[key] = list(dict.fromkeys(data.get(key, []) + extra[key]))
                    elif extra[key]:
                        data[key] = extra[key]
            data["metadata_links"] = data.get("metadata_links", []) + [{"url": l["URL"], "role": "paper", "binding": "crossref_link"}
                                      for l in message.get("link", []) if l.get("content-type") == "application/pdf"]
        if data.get("doi"):
            oa_sources = dict(data.get("oa_sources") or {})
            pending_sources = [s for s in OA_ENRICH_SOURCES if oa_sources.get(s) not in ("ok", "no_oa")]
            if pending_sources:
                oa_links, oa_urls, oa_meta, statuses = enrich_oa_links(data["doi"], net, sources=pending_sources)
                oa_sources.update(statuses)
                existing_links = {item.get("url") for item in data.get("metadata_links", []) if isinstance(item, dict)}
                merged_links = list(data.get("metadata_links", []))
                for item in oa_links:
                    if item["url"] not in existing_links:
                        existing_links.add(item["url"])
                        merged_links.append(item)
                data["metadata_links"] = merged_links
                if oa_urls:
                    data["urls"] = list(dict.fromkeys([*data.get("urls", []), *oa_urls]))
                if screening_enabled:
                    for key in ("abstract", "venue", "types"):
                        if key == "types" and oa_meta.get("types"):
                            data["types"] = list(dict.fromkeys(data.get("types", []) + oa_meta["types"]))
                        elif oa_meta.get(key) and not data.get(key):
                            data[key] = oa_meta[key]
                data["oa_sources"] = oa_sources
            data["oa_enriched"] = all(oa_sources.get(s) in ("ok", "no_oa") for s in OA_ENRICH_SOURCES)
        return data

    def _paper(self, jid, paper, cfg, net, browser, agent):
        pid, data = paper["id"], paper["data"]
        self.store.update_paper(pid, data, "running")
        self._reuse_project_documents(jid, pid, data)
        try:
            data = self.resolve(data, net)
        except Exception as exc:
            self.store.event(jid, "metadata_unavailable", {"reason": str(exc)[:300]}, pid)
        self.store.update_paper(pid, data, "running")
        # DOI-local reuse does not overwrite a file or inherit human review.
        if data.get("doi"):
            rows = self.store.query("SELECT a.*,p.data AS paper_data FROM assets a JOIN papers p ON a.paper_id=p.id WHERE p.id<>?", (pid,))
            for row in rows:
                meta = json.loads(row["data"])
                path = Path(row["path"])
                if row["role"] == "si" and self.store.query("SELECT id FROM assets WHERE paper_id=? AND role='paper' AND sha256=?", (row["paper_id"], row["sha256"])):
                    continue
                if json.loads(row["paper_data"]).get("doi") == data["doi"] and meta["identity"]["status"] == "verified" and path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == row["sha256"]:
                    self.store.add_asset(pid, row["role"], row["sha256"], path, {**meta, "reused_from_asset": row["id"]})
                    self.store.event(jid, "local_cache_hit", {"sha256": row["sha256"], "role": row["role"]}, pid)
        if self._has(pid, "paper") and self._has(pid, "si"):
            data.update(paper_status="verified", si_status="verified")
            self.store.update_paper(pid, data, "complete")
            return
        attempted = data.setdefault("attempted_urls", [])
        blocked = []
        model_needed = False
        landing_urls = [data.get("url"), data.get("publisher_url"), *data.get("urls", [])]
        # Explicit SI addresses remain unverified until their identity can be established.
        for url in data.get("si_urls", []):
            self._try(jid, pid, data, {"url": url, "role": "si", "binding": "user_supplied"}, net, browser, blocked)
        for source in cfg["source_order"]:
            self.checkpoint(jid)
            self.store.event(jid, "source", {"source": source}, pid)
            if source == "scholar" and not self._has(pid, "paper"):
                query = data.get("doi") or '"' + data.get("title", "") + '"'
                url = "https://scholar.google.com/scholar?q=" + quote(query)
                try:
                    page = browser.snapshot(url)
                    candidates = page.documents()
                    for item in candidates:
                        self._try(jid, pid, data, {**item, "discovery_url": url}, net, browser, blocked)
                        if self._has(pid, "paper"):
                            break
                    versions = [l for l in page.links if re.search(r"all \d+ versions|所有.*版本|全部.*版本", l["text"], re.I)]
                    for link in versions[:1]:
                        if self._has(pid, "paper"):
                            break
                        vp = browser.snapshot(link["url"])
                        for item in vp.documents()[:8]:
                            self._try(jid, pid, data, {**item, "discovery_url": link["url"]}, net, browser, blocked)
                    landing_urls.extend(l["url"] for l in page.links if l["url"].startswith("http") and "scholar.google" not in l["url"] and ".pdf" not in l["url"].lower())
                except AccessBlocked as exc:
                    blocked.append({"source": source, "url": exc.url, "reason": exc.reason})
                except Exception as exc:
                    self.store.event(jid, "source_failed", {"source": source, "reason": str(exc)[:400]}, pid)
            elif source == "publisher":
                for item in data.get("metadata_links", []):
                    if not self._has(pid, "paper"):
                        self._try(jid, pid, data, item, net, browser, blocked)
                visited = set()
                queue = [u for u in dict.fromkeys(landing_urls) if u][:5]
                steps = 0
                while queue and steps < cfg["max_browser_steps"]:
                    self.checkpoint(jid)
                    url = queue.pop(0)
                    if url in visited:
                        continue
                    visited.add(url)
                    steps += 1
                    if url in attempted:
                        continue
                    try:
                        page, direct = self._page(url, net, browser)
                        if direct:
                            self._save(jid, pid, data, "paper", *direct, discovery=url, binding="direct_url")
                            attempted.append(url)
                            continue
                        if page.url in visited and page.url != url:
                            continue
                        visited.add(page.url)
                        if len(page.snapshot()["text"].strip()) < 80:
                            page = browser.snapshot(url)
                        parent_doi = next(iter(page.meta.get("citation_doi", [])), "").lower()
                        parent_ok = bool(data.get("doi") and parent_doi == data["doi"])
                        if parent_doi and not data.get("doi"):
                            data["doi"] = parent_doi
                            data["title"] = next(iter(page.meta.get("citation_title", [])), data.get("title", ""))
                            parent_ok = True
                        items = page.documents()
                        if not items and not self._has(pid, "paper"):
                            rendered = browser.snapshot(url)
                            page = rendered
                            items = page.documents()
                        for item in items[:24]:
                            if item["role"] == "paper" and self._has(pid, "paper"):
                                continue
                            self._try(jid, pid, data, {**item, "discovery_url": page.url, "parent_verified": parent_ok}, net, browser, blocked)
                        if not items and not self._has(pid, "paper"):
                            try:
                                next_url = agent.link(data.get("doi", pid), page.snapshot(), data)
                                if next_url and next_url not in visited:
                                    queue.append(next_url)
                            except WaitingModel:
                                model_needed = True
                        attempted.append(url)
                    except AccessBlocked as exc:
                        blocked.append({"source": source, "url": exc.url, "reason": exc.reason})
                    except Exception as exc:
                        if "model_" in str(exc) or "dispatch" in str(exc):
                            raise
                        self.store.event(jid, "source_failed", {"url": url, "reason": str(exc)[:400]}, pid)
            elif source == "fallback" and cfg["fallback_enabled"] and not self._has(pid, "paper"):
                if not data.get("doi"):
                    self.store.event(jid, "fallback_skipped", {"reason": "尚无可靠DOI，不向备用来源提交猜测标识"}, pid)
                    continue
                mirrors = [u for u in dict.fromkeys([cfg.get("fallback_url", ""), *cfg.get("fallback_mirrors", [])]) if u]
                for base_url in mirrors:
                    if self._has(pid, "paper"):
                        break
                    self.checkpoint(jid)
                    url = base_url.rstrip("/") + "/" + quote(data["doi"], safe="/")
                    self.store.event(jid, "fallback_attempt", {"url": url, "trigger": "公开来源未取得已核对正文"}, pid)
                    try:
                        page, direct = self._page(url, net, browser)
                        if direct:
                            self._save(jid, pid, data, "paper", *direct, discovery=url, binding="fallback")
                        else:
                            docs = page.documents()
                            if not docs:
                                rendered = browser.snapshot(url)
                                docs = rendered.documents()
                            for item in docs[:5]:
                                self._try(jid, pid, data, {**item, "role": "paper", "discovery_url": url, "binding": "fallback"}, net, browser, blocked)
                                if self._has(pid, "paper"):
                                    break
                    except AccessBlocked as exc:
                        blocked.append({"source": source, "url": exc.url, "reason": exc.reason})
                    except Exception as exc:
                        self.store.event(jid, "fallback_failed", {"url": url, "reason": str(exc)[:400]}, pid)
        if cfg.get("library_enabled") and (not self._has(pid, "paper") or not self._has(pid, "si")):
            from . import library as shzu_library
            self.checkpoint(jid)
            self.store.event(jid, "library_fallback_start", {"library_url": cfg.get("library_url"), "doi": data.get("doi")}, pid)
            try:
                docs = shzu_library.fetch_via_library(data, landing_urls, cfg, browser, lambda st, d: self.store.event(jid, st, d, pid))
                for item in docs:
                    if item.get("role") == "paper" and self._has(pid, "paper"):
                        continue
                    self._try(jid, pid, data, item, net, browser, blocked, use_browser_session=True)
            except AccessBlocked as exc:
                blocked.append({"source": "library", "url": exc.url, "reason": exc.reason})
            except Exception as exc:
                self.store.event(jid, "library_failed", {"reason": str(exc)[:400]}, pid)
        data["blocked_steps"] = blocked
        data["paper_status"] = "verified" if self._has(pid, "paper") else "needs_review" if self._any(pid, "paper") else "not_found"
        data["si_status"] = "verified" if self._has(pid, "si") else "needs_review" if self._any(pid, "si") else "not_found_not_proven_absent"
        data["last_search_at"] = now()
        status = "complete" if self._has(pid, "paper") and self._has(pid, "si") else "needs_review" if any(a["data"]["identity"]["status"] != "verified" for a in self.store.assets(pid)) else "partial" if self.store.assets(pid) else "blocked" if blocked else "waiting_model" if model_needed else "unavailable"
        self.store.update_paper(pid, data, status)
        for block in blocked:
            self.store.event(jid, "blocked", block, pid)

    def _any(self, pid, role):
        return any(a["role"] == role for a in self.store.assets(pid))

    def _get(self, url, net, browser, *, use_browser_session=False):
        try:
            return net.get(url)
        except AccessBlocked:
            if use_browser_session or (browser.root / "manual_ready").exists():
                return browser.fetch(url)
            raise

    def _page(self, url, net, browser):
        try:
            return net.page(url)
        except AccessBlocked:
            if not (browser.root / "manual_ready").exists():
                raise
            raw, final, headers = browser.fetch(url)
            if raw[:1024].lstrip().startswith(b"%PDF-"):
                return None, (raw, final, headers)
            return Page(raw.decode("utf-8", errors="replace"), final), None

    def _has(self, pid, role):
        for a in self.store.assets(pid):
            if role == "si" and self.store.query("SELECT id FROM assets WHERE paper_id=? AND role='paper' AND sha256=?", (pid, a["sha256"])):
                continue
            path = Path(a["path"])
            if a["role"] == role and a["data"]["identity"]["status"] == "verified" and path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == a["sha256"]:
                return True
        return False

    def _reuse_project_documents(self, jid, pid, data):
        """Consult existing profile document paths without changing their records/caches."""
        if not data.get("doi") or self._has(pid, "paper"):
            return
        from .config import PROJECT
        candidates = {}
        for profile in (PROJECT / "configs").glob("*.json"):
            try:
                docs = json.loads(profile.read_text()).get("documents", {})
                for name, doc in docs.items():
                    path = Path(doc.get("path", "")).resolve()
                    if path.is_relative_to(PROJECT) and path.is_file() and path.suffix.lower() == ".pdf":
                        candidates[str(path)] = ("paper" if name == "paper" else "si", doc.get("sha256"))
            except (ValueError, OSError, AttributeError):
                continue
        for path, (role, frozen_hash) in candidates.items():
            if role != "paper":
                continue
            raw = Path(path).read_bytes()
            if frozen_hash and hashlib.sha256(raw).hexdigest() != frozen_hash:
                continue
            try:
                info = inspect_file(raw)
                if identity_check(info, data, "paper", "existing_project_document", False)["status"] == "verified":
                    self._save(jid, pid, data, role, raw, "local-existing:" + path, {},
                               discovery="existing_project_profile", binding="existing_project_document")
                    self.store.event(jid, "existing_project_cache_hit", {"path": path, "role": role}, pid)
                    break
            except Exception:
                continue

    def _try(self, jid, pid, paper, item, net, browser, blocked, *, use_browser_session=False):
        self.checkpoint(jid)
        use_session = use_browser_session or item.get("binding") == "library_carsi"
        try:
            data, final, headers = self._get(item["url"], net, browser, use_browser_session=use_session)
            # Attachment links can themselves lead to a supplement landing page.
            if not data[:1024].lstrip().startswith(b"%PDF-") and not zipfile.is_zipfile(io.BytesIO(data)):
                page = Page(data.decode("utf-8", errors="replace"), final)
                child_doi = next(iter(page.meta.get("citation_doi", [])), "").lower()
                if item["role"] == "si" and child_doi and paper.get("doi") and child_doi != paper["doi"]:
                    raise ValueError("SI链接指向另一篇论文，拒绝继承附件关系")
                links = page.documents()
                # Never relabel an article PDF as SI just because it occurs on a supplement landing page.
                links = [l for l in links if l["role"] == item["role"] or
                         (l["text"] == "embedded document" and not page.meta.get("citation_doi"))]
                for child in links[:5]:
                    self.checkpoint(jid)
                    child_data, child_url, child_headers = self._get(child["url"], net, browser, use_browser_session=use_session)
                    self._save(jid, pid, paper, item["role"], child_data, child_url, child_headers,
                               discovery=item.get("discovery_url", item["url"]), binding=item["binding"], parent_verified=item.get("parent_verified", False), label=child.get("text"))
                if not links:
                    raise ValueError("下载链接返回HTML，未找到文件")
                return
            self._save(jid, pid, paper, item["role"], data, final, headers,
                       discovery=item.get("discovery_url", item["url"]), binding=item["binding"], parent_verified=item.get("parent_verified", False), label=item.get("text"))
        except Interrupted:
            raise
        except AccessBlocked as exc:
            blocked.append({"url": exc.url, "reason": exc.reason})
        except Exception as exc:
            self.store.event(jid, "file_failed", {"url": item["url"], "role": item["role"], "reason": str(exc)[:400]}, pid)

    def _save(self, jid, pid, paper, role, data, final, headers, *, discovery, binding, parent_verified=False, label=None):
        info = inspect_file(data)
        if role == "paper" and info["type"] != "application/pdf":
            raise ValueError("正文必须为PDF")
        sha = hashlib.sha256(data).hexdigest()
        opposite = [a for a in self.store.assets(pid) if a["sha256"] == sha and a["role"] != role]
        if opposite and role == "si":
            raise ValueError("该文件与正文哈希相同，不能登记为SI")
        if opposite and role == "paper":
            for asset in opposite:
                meta = asset["data"]
                meta["prior_identity"] = meta["identity"]
                meta["identity"] = {**meta["identity"], "status": "conflict", "reason": "文件与正文相同，原SI角色不成立"}
                self.store.execute("UPDATE assets SET data=? WHERE id=?", (encode(meta), asset["id"]))
                self.store.event(jid, "asset_role_conflict", {"asset_id": asset["id"], "prior_identity": meta["prior_identity"]}, pid)
        folder = self.store.root / "files"
        folder.mkdir(exist_ok=True)
        target = folder / (sha + info["extension"])
        if not target.exists():
            tmp = folder / f".{sha}.{os.getpid()}.{uuid.uuid4().hex[:12]}.part"
            try:
                tmp.write_bytes(data)
                os.replace(tmp, target)
            finally:
                if tmp.exists():
                    try:
                        tmp.unlink()
                    except OSError:
                        pass
        if hashlib.sha256(target.read_bytes()).hexdigest() != sha:
            raise ValueError("已有文件哈希漂移")
        identity = identity_check(info, paper, role, binding, parent_verified)
        metadata = {"discovery_url": discovery, "final_url": final, "retrieved_at": now(), "sha256": sha,
                    "content_type": info["type"], "reported_content_type": headers.get("content-type"),
                    "pages": info["pages"], "bytes": len(data), "identity": identity,
                    "version": "unspecified", "version_confirmed": False, "source_link_text": label,
                    "parent_identity_verified": parent_verified,
                    "attachment_kind": "peer_review" if label and re.search("peer review", label, re.I) else "source_data" if label and re.search("source data", label, re.I) else "supporting_information" if role == "si" else None}
        aid = self.store.add_asset(pid, role, sha, target, metadata)
        self.store.event(jid, "file_saved", {"asset_id": aid, "role": role, "sha256": sha, "identity": identity["status"], "url": final}, pid)
        return aid

    def import_file(self, pid, role, data, filename):
        from .. import updater
        if role not in ("paper", "si"):
            raise ValueError("role 必须是 paper 或 si")
        paper = self.store.paper(pid)
        jid = paper["job_id"]
        limit = self.store.job(jid)["config"]["max_file_mb"] * 1024 * 1024
        if len(data) > limit:
            raise ValueError("文件超过大小限制")
        lock = self._acquire_worker_lock(jid)
        if lock is None:
            raise updater.UpdateBlockedError("该任务正在后台运行中，请先暂停或等待完成后再手动导入文件")
        try:
            paper = self.store.paper(pid)
            aid = self._save(jid, pid, paper["data"], role, data, "local-import:" + Path(filename).name, {},
                             discovery="manual_import", binding="manual_import")
            paper["data"][role + "_status"] = "verified" if self._has(pid, role) else "needs_review"
            if paper["data"].get("triage", {}).get("status") == "post_borderline" and paper["data"].get("pre_triage"):
                previous = paper["data"]["pre_triage"]
                self.store.decide(paper, previous, selected=True, status="gate_pending", event="triage_recheck_requested")
            else:
                self.store.update_paper(pid, paper["data"], "needs_review")
            self.export(jid)
            return aid
        finally:
            self._release_worker_lock(lock)

    def borderline(self, jid=None):
        sql = """SELECT p.* FROM triage_decisions t JOIN papers p ON t.paper_id=p.id
                 WHERE t.status IN ('pre_borderline','post_borderline')"""
        rows = self.store.query(sql + (" AND p.job_id=?" if jid else ""), (jid,) if jid else ())
        result = []
        for row in rows:
            data = json.loads(row["data"])
            report = data["triage"]
            files = [{"role": a["role"], "url": "/api/files/" + a["id"] + "?inline=true",
                      "identity": a["data"]["identity"]["status"]} for a in self.store.assets(row["id"])
                     if a["data"]["content_type"] == "application/pdf"]
            result.append({"paper_id": row["id"], "job_id": row["job_id"], "title": data.get("title"),
                           "doi": data.get("doi"), "abstract": data.get("abstract"), "files": files,
                           "triage_stage": report["status"].split("_")[0], "reason": report["reason"],
                           "code": report["code"], "evidence_quotes": report.get("evidence_quotes", []),
                           "yield_signal_hits": report.get("yield_signal_hits", []),
                           "missing_checks": report.get("missing_checks", [])})
        return result

    def adjudicate(self, pid, action, note=""):
        if action not in ("approve", "reject") or not isinstance(note, str) or len(note) > 2000:
            raise ValueError("裁决操作或备注无效")
        jid = self.store.paper(pid)["job_id"]
        directory = self.store.root / "jobs" / jid
        with (directory / "worker.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ValueError("任务处理中，请等待本批完成后再裁决")
            paper = self.store.paper(pid)
            report = paper["data"].get("triage", {})
            if report.get("status") not in ("pre_borderline", "post_borderline"):
                raise ValueError("只能裁决尚未处理的边界样本")
            pre = report["status"] == "pre_borderline"
            approve = action == "approve"
            if approve and not pre and not self._eligible_assets(paper):
                raise ValueError("须先补齐身份核对通过的可读正文并重新复核")
            state = ("human_approved" if pre else "eligible_for_extraction") if approve else "human_rejected"
            report = {**report, "status": state, "human_triage_override": approve, "note": note,
                      "rejection_code": None if approve else "human_rejected", "resolved_at": now()}
            queued = approve and pre
            self.store.decide(paper, report, selected=queued, status="queued" if queued else state,
                              event="human_triage_override" if approve else "human_rejected")
            job = self.store.job(jid)
            if not job["control"]:
                if queued:
                    self.store.update_job(jid, "queued")
                elif not self.borderline(jid) and not any(p["selected"] for p in self.store.papers(jid)):
                    self.store.update_job(jid, "complete")
            self.export(jid)
            return {"job_id": jid, "status": state, "queued": queued}

    @staticmethod
    def _eligible_assets(paper):
        expected = paper["data"]["triage"].get("asset_hashes", {})
        files = [a for a in gate.verified_files(paper["assets"]) if expected.get(a["id"]) == a["sha256"]]
        if len(files) != len(expected) or not any(a["role"] == "paper" for a in files):
            return []
        return files

    def _build_eligible_manifest(self, job, papers_list):
        jid = job["id"]
        papers = []
        for paper in papers_list:
            report = paper["data"].get("triage", {})
            if (report.get("status") != "eligible_for_extraction"
                    or needs_scope_review(report, job["config"].get("triage"))):
                continue
            files = self._eligible_assets(paper)
            if files:
                papers.append({**paper, "assets": files, "triage_report": report,
                               "section_hints": report.get("section_hints", {})})
        return {"schema": "pme.acquisition.v1", "job_id": jid, "exported_at": now(), "papers": papers,
                "triage_report": {"profile": job["config"].get("triage"), "eligible": len(papers)},
                "chemistry_extraction_started": False, "chemistry_profile_generated": False}

    def eligible_manifest(self, jid):
        job, papers_list = self.store.snapshot_job_papers(jid)
        return self._build_eligible_manifest(job, papers_list)

    def export(self, jid):
        directory = self.store.root / "jobs" / jid
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / "manifest.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for paper in self.store.papers(jid):
                assets = paper["assets"]
                paper_hashes = {a["sha256"] for a in assets if a["role"] == "paper"}
                for asset in assets:
                    if asset["data"].get("content_type") == "application/zip" and asset["data"].get("final_url", "").lower().endswith(".xlsx"):
                        raw = Path(asset["path"]).read_bytes()
                        if hashlib.sha256(raw).hexdigest() != asset["sha256"]:
                            raise ValueError("文件哈希发生变化")
                        info = inspect_file(raw)
                        if info["extension"] == ".xlsx":
                            meta = asset["data"]
                            meta["prior_file_type"] = {"content_type": meta["content_type"], "path": asset["path"]}
                            meta["content_type"] = info["type"]
                            target = Path(asset["path"]).with_suffix(".xlsx")
                            if not target.exists():
                                tmp = target.with_name(f".{target.name}.{os.getpid()}.{uuid.uuid4().hex[:12]}.part")
                                try:
                                    tmp.write_bytes(raw)
                                    os.replace(tmp, target)
                                finally:
                                    if tmp.exists():
                                        try:
                                            tmp.unlink()
                                        except OSError:
                                            pass
                            self.store.execute("UPDATE assets SET path=?,data=? WHERE id=?", (str(target), encode(meta), asset["id"]))
                            self.store.event(jid, "asset_type_corrected", {"asset_id": asset["id"], "prior_file_type": meta["prior_file_type"]}, paper["id"])
                    if asset["role"] == "si" and asset["sha256"] in paper_hashes and not asset["data"].get("excluded_from_package"):
                        meta = asset["data"]
                        meta["prior_identity"] = meta["identity"]
                        meta["identity"] = {**meta["identity"], "status": "conflict", "reason": "正文与SI文件相同，已排除该SI角色；保留原登记以供审计"}
                        meta["excluded_from_package"] = True
                        self.store.execute("UPDATE assets SET data=? WHERE id=?", (encode(meta), asset["id"]))
                        self.store.event(jid, "asset_role_corrected", {"asset_id": asset["id"], "prior_identity": meta["prior_identity"]}, paper["id"])
            job, papers = self.store.snapshot_job_papers(jid)
            exported_at = now()
            manifest = {"schema": "pme.acquisition.v1", "job_id": jid, "exported_at": exported_at,
                        "papers": papers, "chemistry_extraction_started": False, "chemistry_profile_generated": False}
            atomic_write_json(directory / "manifest.json", manifest)
            if job["config"].get("triage", {}).get("enabled"):
                eligible = self._build_eligible_manifest(job, papers)
                eligible["exported_at"] = exported_at
                atomic_write_json(directory / "eligible-manifest.json", eligible)
        return manifest

    @staticmethod
    def _read_usage_file(usage_path, ledger_path=None):
        from .agent import validate_ledger_data

        ledger_attempts = None
        if ledger_path is not None and ledger_path.exists():
            try:
                ledger_data = json.loads(ledger_path.read_text(encoding="utf-8"))
                validate_ledger_data(ledger_data)
                ledger_attempts = len(ledger_data["attempts"])
            except Exception as exc:
                reason = f"模型账本异常: {type(exc).__name__}: {exc}"
                return {"usage_available": False, "usage_complete": False, "usage_error": reason}, reason
        if not usage_path.exists():
            return {}, None
        try:
            raw = usage_path.read_text(encoding="utf-8")
            parsed = json.loads(raw)
        except Exception as exc:
            reason = f"模型统计文件损坏: {type(exc).__name__}"
            return {"usage_available": False, "usage_complete": False, "usage_error": reason}, reason
        if not isinstance(parsed, dict):
            reason = "模型统计文件损坏: 根节点必须为对象"
            return {"usage_available": False, "usage_complete": False, "usage_error": reason}, reason
        if "reported_usage" in parsed and not isinstance(parsed["reported_usage"], dict):
            reason = "模型统计文件损坏: reported_usage 必须为对象"
            return {"usage_available": False, "usage_complete": False, "usage_error": reason}, reason
        if "actual_dispatch_attempts_total" in parsed:
            total = parsed["actual_dispatch_attempts_total"]
            if isinstance(total, bool) or not isinstance(total, int) or total < 0:
                reason = "模型统计文件损坏: actual_dispatch_attempts_total 必须为非负整数"
                return {"usage_available": False, "usage_complete": False, "usage_error": reason}, reason
            if ledger_attempts is not None and total != ledger_attempts:
                reason = f"模型统计文件已过期: 统计记录 {total} 次调用，账本记录 {ledger_attempts} 次"
                return {**parsed, "usage_available": False, "usage_complete": False, "usage_stale": True, "usage_error": reason}, reason
        return parsed, None

    def report(self, jid, agent=None):
        job, papers = self.store.snapshot_job_papers(jid)
        job_dir = self.store.root / "jobs" / jid
        usage_path = job_dir / "model_usage.json"
        ledger_path = job_dir / "agent_v1" / "model_ledger.json"
        if agent is not None:
            try:
                usage, usage_error = agent.stats(), None
            except Exception as exc:
                usage_error = f"模型账本统计异常: {type(exc).__name__}: {exc}"
                usage = {"usage_available": False, "usage_complete": False, "usage_error": usage_error}
        else:
            usage, usage_error = self._read_usage_file(usage_path, ledger_path)
        for paper in papers:
            report = paper["data"].get("triage", {})
            if needs_scope_review(report, job["config"].get("triage")):
                paper["data"]["triage"] = {**report, "status": "scope_recheck", "reason": "旧外周判定需重新核对"}
        return {"triage": job["config"].get("triage"), "id": jid, "status": job["status"], "error": job["error"], "created_at": job["created_at"],
                "mode": job["config"]["mode"], "topic": job["config"]["topic"], "papers": papers,
                "usage": usage, "usage_error": usage_error, "manifest": str(self.store.root / "jobs" / jid / "manifest.json")}
