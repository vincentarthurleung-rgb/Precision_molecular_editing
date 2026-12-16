"""Local workbench over V2's job files. No authority database writes."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from importlib.util import find_spec
from io import BytesIO
import json
import os
from pathlib import Path
import re
import shutil
from threading import Lock
from urllib.parse import urlsplit
import uuid
from zipfile import ZipFile, ZIP_DEFLATED

import httpx

from .._vendor.client_factory import (
    ALL_SECRET_ENV_KEYS,
    PROVIDER_PRESETS,
    list_provider_presets,
    provider_key_status,
    resolve_effective_endpoint,
    validate_api_base,
)
from .._vendor.io import atomic_write_json, atomic_write_jsonl, iter_jsonl
from ..downloads.store import now
from ..export_editpredict import admission, invalidate
from ..sources import digest
from ..upstream import ChemIR
from . import layout, pipeline

TIERS = ("cross-verified", "human-reviewed")
FILES = {"dataset_jsonl": "editpredict_dataset.jsonl", "dataset_parquet": "editpredict_dataset.parquet",
         "summary_json": "summary.json", "excluded_jsonl": "excluded.jsonl"}
MODEL_FIELDS = {"enabled", "provider", "api_base", "model", "max_calls", "max_total_tokens", "vision_endpoint", "vision_model"}
FIELDS = {"model", "device", "molscribe_checkpoint", "ml_service_url", "ml_port", "drug_edit_kg", "parquet"}


def read(path):
    return json.loads(path.read_text()) if path.is_file() else {}


def safe_file(root, *parts):
    path = root.joinpath(*parts)
    if path.resolve() != root.resolve().joinpath(*parts) or not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("文件路径越界")
    return path


def validate(settings, project):
    model = settings["model"]
    for value in (settings["drug_edit_kg"], settings["parquet"], model["enabled"]):
        if type(value) is not bool:
            raise ValueError("开关必须是布尔值")
    for value, low, high in ((settings["ml_port"], 1, 65535), (model["max_calls"], 0, 1_000_000),
                             (model["max_total_tokens"], 0, 10**10)):
        if type(value) is not int or not low <= value <= high:
            raise ValueError("端口或预算范围无效")
    if settings["device"] not in ("auto", "cpu", "cuda:0"):
        raise ValueError("设备选项无效")
    provider = (model.get("provider") or "deepseek")
    if not isinstance(provider, str) or provider.strip().casefold() not in PROVIDER_PRESETS:
        raise ValueError("V2 文本模型服务商无效")
    model["provider"] = provider.strip().casefold()
    model["api_base"] = validate_api_base(model.get("api_base"))
    if model["provider"] != "custom" and model["api_base"]:
        resolve_effective_endpoint(model["provider"], model["api_base"])
        model["api_base"] = None
    for value in (model["model"], model["vision_model"], model["vision_endpoint"],
                  settings["ml_service_url"], settings["molscribe_checkpoint"]):
        if value is not None and (not isinstance(value, str) or not value.strip() or len(value) > 1024
                                  or re.search(r"[\x00-\x1f\\]", value)):
            raise ValueError("模型设置须为非空文本或 null")
    checkpoint = settings["molscribe_checkpoint"]
    if checkpoint:
        target = (project/checkpoint).resolve()
        if (".." in Path(checkpoint).parts or not target.is_relative_to(project)
                or target.suffix.lower() not in (".pt", ".pth", ".ckpt", ".bin", ".safetensors")):
            raise ValueError("权重须为项目目录内的模型文件")
        settings["molscribe_checkpoint"] = str(target.relative_to(project))
    for endpoint, worker in [(settings["ml_service_url"], True), (model["vision_endpoint"], False)]:
        if not endpoint:
            continue
        url = urlsplit(endpoint)
        local = url.hostname in ("127.0.0.1", "localhost")
        if not url.hostname or url.username is not None or url.query or url.fragment or re.search(r"\s", endpoint):
            raise ValueError("服务地址不能包含凭据、查询参数或空白")
        if worker:
            if not local or url.scheme != "http" or not url.port or url.path not in ("", "/"):
                raise ValueError("ML 服务仅支持 http://127.0.0.1:端口 或 localhost")
            settings["ml_service_url"] = f"http://127.0.0.1:{url.port}"
        elif url.scheme != "https" and not (local and url.scheme == "http"):
            raise ValueError("视觉模型需使用 HTTPS 或本机 HTTP")
        elif local:
            model["vision_endpoint"] = url._replace(netloc="127.0.0.1" + (f":{url.port}" if url.port else "")).geturl()
    return settings


def drawing(smiles, mask=None, edits=None):
    from rdkit import Chem
    from rdkit.Chem.Draw import rdMolDraw2D
    mol = Chem.MolFromSmiles(smiles) if smiles else None
    if mol is None:
        return '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 340 160"><text x="130" y="86">未解析</text></svg>'
    heavy = [a.GetIdx() for a in mol.GetAtoms() if a.GetAtomicNum() > 1]
    atoms, bonds = [], []
    if mask is not None:
        if len(mask) != len(heavy) or any(v not in (0, 1) for v in mask):
            raise ValueError("位点掩码无效")
        atoms = [i for i, v in zip(heavy, mask) if v]
        for pair in edits or []:
            a, b = pair["substrate_indices"]
            if a is not None and b is not None:
                bond = mol.GetBondBetweenAtoms(heavy[a], heavy[b])
                if bond and (heavy[a] in atoms or heavy[b] in atoms):
                    bonds.append(bond.GetIdx())
    coral = (217/255, 72/255, 59/255)
    drawer = rdMolDraw2D.MolDraw2DSVG(400, 210)
    drawer.DrawMolecule(mol, highlightAtoms=atoms, highlightBonds=bonds,
                        highlightAtomColors=dict.fromkeys(atoms, coral), highlightBondColors=dict.fromkeys(bonds, coral))
    drawer.FinishDrawing()
    return drawer.GetDrawingText()


class V2WorkbenchService:
    def __init__(self, service, project):
        self.service, self.store = service, service.store
        self.project = Path(project).resolve()
        self.config = self.project/"configs/v2.json"
        self.guard = Lock()
        self.pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="v2")
        self.active = set()
        if not self.config.exists():
            self.configuration()

    def configuration(self, changes=None):
        with self.guard:
            template = self.config.with_name("v2.template.json")
            if not template.exists():
                template = Path(__file__).resolve().parents[3]/"configs/v2.template.json"
            defaults = read(template)
            if not defaults:
                raise ValueError("缺少 configs/v2.template.json，请检查项目安装目录")
            saved = read(self.config)
            cfg = {**defaults, **saved, "model": {**defaults["model"], **saved.get("model", {})}}
            # Upgrade safeguard: legacy v0.3.0 templates persisted allowed_primary_classes=[] as default.
            # Without an explicit opt-out flag, tighten legacy empty lists to skeletal_editing.
            if (cfg.get("allowed_primary_classes") == []
                    and not cfg.get("allowed_primary_classes_unfiltered")):
                from ..export_editpredict import DEFAULT_ALLOWED_PRIMARY_CLASSES
                cfg["allowed_primary_classes"] = list(DEFAULT_ALLOWED_PRIMARY_CLASSES)
            if changes is not None:
                if (not isinstance(changes, dict) or changes.keys() - FIELDS or
                        not isinstance(changes.get("model", {}), dict) or changes.get("model", {}).keys() - MODEL_FIELDS):
                    raise ValueError("只接受 V2 白名单设置，禁止提交密钥和清单路径")
                cfg.update({k: v for k, v in changes.items() if k != "model"})
                cfg["model"].update(changes.get("model", {}))
            validate(cfg, self.project)
            if changes is not None or not self.config.exists():
                atomic_write_json(self.config, cfg)
            return cfg

    def settings(self, changes=None):
        cfg = self.configuration(changes)
        public = {k: cfg[k] for k in FIELDS}
        public["model"] = {k: cfg["model"].get(k) for k in MODEL_FIELDS}
        if cfg["ml_service_url"]:
            try:
                with httpx.Client(timeout=1, trust_env=False) as client:
                    response = client.post(cfg["ml_service_url"]+"/health", json=[])
                    ready = response.status_code == 200 and response.json() == []
            except (httpx.HTTPError, ValueError):
                ready = False
        else:
            ready = (self.project/(cfg["molscribe_checkpoint"] or "")).is_file() and all(
                find_spec(pkg) for pkg in ("torch", "molscribe", "rxnmapper"))
        ks = provider_key_status(cfg["model"].get("provider", "deepseek"), cfg["model"].get("api_base"))
        return dict(public, deepseek_key_configured=bool(os.getenv("DEEPSEEK_API_KEY")),
                    text_key_configured=ks["configured"],
                    text_provider_label=ks["label"],
                    text_provider_local_no_key=ks["local_no_key_ok"],
                    vision_key_configured=bool(os.getenv("V2_VISION_API_KEY")),
                    poppler_ok=all(shutil.which(x) for x in ("pdftotext", "pdftoppm")),
                    ml_ready=ready, parquet_ready=find_spec("pyarrow") is not None)

    def root(self, jid):
        if not re.fullmatch(r"[a-zA-Z0-9_-]+", jid):
            raise KeyError("任务不存在")
        self.store.job(jid)
        root = safe_file(self.store.root, "jobs", jid, "extraction_v2")
        for folder in TIERS:
            safe_file(root, folder, "drug_edit_kg_export")
        return root

    @staticmethod
    def manifest(root):
        path = safe_file(root.parent, "eligible-manifest.json")
        data = read(path)
        if (not data.get("papers") or data.get("schema") != "pme.acquisition.v1"
                or data.get("job_id", root.parent.name) != root.parent.name
                or (data.get("triage_report", {}).get("profile") or {}).get("enabled") is not True
                or any(p["triage_report"]["status"] != "eligible_for_extraction" for p in data["papers"])):
            raise ValueError("任务尚无可抽取的放行清单")
        return path, data["papers"]

    def job_config(self, root):
        path, _ = self.manifest(root)
        cfg = self.configuration()
        cfg["manifest"] = str(path)
        cfg["reviewed_records"] = str(root/"reviewed_records.jsonl")
        if cfg["molscribe_checkpoint"]:
            cfg["molscribe_checkpoint"] = str(self.project/cfg["molscribe_checkpoint"])
        return cfg

    def status(self, root):
        meta = read(root/"workbench.json")
        status = meta.get("status", "not_started")
        if status == "running" and root.parent.name not in self.active:
            try:
                with pipeline.locked(root, blocking=False):
                    fresh = read(root/"workbench.json")
                    if fresh:
                        meta = fresh
                        status = meta.get("status", "not_started")
                    if status == "running" and root.parent.name not in self.active:
                        meta.update(status="failed", error="任务中断，请检查账本后重新启动")
                        status = "failed"
            except BlockingIOError:
                pass
        if status not in ("failed", "running"):
            meta["status"] = ("completed" if (root/"state.json").exists() else
                              "dry_run_ready" if (root/"layout.json").exists() else status)
        return meta

    def eligible_jobs(self):
        jobs = []
        for job in self.store.query("SELECT id,created_at FROM jobs ORDER BY created_at DESC"):
            root = self.root(job["id"])
            try:
                path, papers = self.manifest(root)
            except (KeyError, ValueError):
                continue
            jobs.append({"jid": job["id"], "created_at": job["created_at"], "papers": len(papers),
                         "eligible_manifest": str(path), "status": self.status(root)["status"],
                         "exports": self.exports(root)})
        return jobs

    def overview(self):
        jobs = self.store.query("SELECT id,status FROM jobs")
        count = sum(1 for j in jobs for _ in iter_jsonl(self.root(j["id"])/"structure_conflicts.jsonl"))
        return {"running_downloads": sum(j["status"] == "running" for j in jobs),
                "borderline_triage": len(self.service.borderline()), "running_v2": len(self.active),
                "structure_conflicts": count, "ready_for_v2_jobs": len(self.eligible_jobs())}

    @staticmethod
    def usage(root, cfg):
        attempts = read(root/"model/ledger.json").get("attempts", [])
        actual = sum(a.get("usage", {}).get("total_tokens", 0) for a in attempts)
        reserved = sum(a.get("reservation", 0) for a in attempts if "total_tokens" not in a.get("usage", {}))
        model = cfg["model"]
        return {"enabled": model["enabled"], "max_calls": model["max_calls"], "max_total_tokens": model["max_total_tokens"],
                "calls": len(attempts), "actual_tokens": actual, "reserved_tokens": reserved,
                "remaining_calls": max(0, model["max_calls"]-len(attempts)),
                "remaining_tokens": max(0, model["max_total_tokens"]-actual-reserved)}

    def dry_run(self, jid):
        root = self.root(jid)
        cfg = self.job_config(root)
        try:
            with pipeline.locked(root, blocking=False):
                summary = pipeline.run(cfg, "v2-dry-run", lock_held=True)
        except BlockingIOError as exc:
            raise ValueError("当前任务正在执行，请稍后预览") from exc
        except FileNotFoundError as exc:
            raise ValueError("缺少 PDF 或 Poppler 工具，请检查文件和设置") from exc
        return {**summary, "budget": self.usage(root, cfg)}

    def start(self, jid, mode):
        from .. import updater
        updater.assert_no_update_running(self.project)
        if mode not in ("run", "export_only"):
            raise ValueError("执行模式无效")
        root = self.root(jid)
        cfg = self.job_config(root)
        if mode == "export_only" and not (root/"state.json").exists():
            raise ValueError("没有可重新编译的记录")
        stack = ExitStack()
        try:
            stack.enter_context(pipeline.locked(root, blocking=False))
        except BlockingIOError:
            return {"jid": jid, "started": False, "status": "running"}
        meta = {"status": "running", "stage": "queued", "started_at": now(), "logs": []}

        def progress(stage, **values):
            if stage != meta["stage"]:
                meta["logs"] = (meta["logs"] + [{"time": now(), "stage": stage}])[-30:]
            meta.update(stage=stage, **values)
            atomic_write_json(root/"workbench.json", meta)

        def worker():
            try:
                progress("compile" if mode == "export_only" else "parsing")
                command = "v2-export" if mode == "export_only" else "v2-run"
                pipeline.run(cfg, command, progress=progress, lock_held=True)
                progress("done", status="completed", finished_at=now())
            except Exception as exc:
                error = str(exc) if isinstance(exc, (ValueError, ImportError, RuntimeError)) else type(exc).__name__
                for key in ALL_SECRET_ENV_KEYS:
                    if os.getenv(key):
                        error = error.replace(os.environ[key], "[已隐藏]")
                progress("failed", status="failed", error=error[:500], finished_at=now())
            finally:
                self.active.discard(jid)
                stack.close()

        from .. import updater

        try:
            with updater.task_admission_lock(self.project):
                self.active.add(jid)
                progress("queued")
                self.pool.submit(worker)
        except Exception:
            self.active.discard(jid)
            stack.close()
            raise
        return {"started": True, "jid": jid, "status": "running"}

    @staticmethod
    def exports(root):
        state = read(root/"state.json")
        if not isinstance(state, dict):
            return {}
        # 1. Verify current eligible-manifest.json and all registered source PDFs still match state.manifest_hash.
        manifest_path = root.parent / "eligible-manifest.json"
        if not manifest_path.is_file() or not state.get("manifest_hash"):
            return {}
        try:
            papers = layout.manifest_papers(manifest_path)
        except (OSError, ValueError, KeyError):
            return {}
        if digest(papers) != state.get("manifest_hash"):
            return {}

        # 2. Verify compiled inputs on disk match state.compiled_hashes.
        expected_hashes = state.get("compiled_hashes")
        if not isinstance(expected_hashes, dict) or any(
            not (root/name).is_file() or layout.sha(root/name) != expected_hashes.get(name)
            for name in ("chemir.jsonl", "annotations.jsonl")
        ):
            return {}

        compile_id = state.get("compile_id")
        invalidated = set(state.get("invalidated_tiers") or [])
        committed_by_tier = state.get("exports_by_tier") if isinstance(state.get("exports_by_tier"), dict) else {}
        result = {}
        for tier in TIERS:
            if tier in invalidated:
                continue
            committed = committed_by_tier.get(tier)
            if not isinstance(committed, dict) or not committed.get("export_id"):
                continue
            try:
                summary = read(safe_file(root, tier, "summary.json"))
            except (OSError, ValueError):
                continue
            if not isinstance(summary, dict) or not summary:
                continue
            # 3. Verify compilation version, input hashes, and committed export transaction ID.
            if summary.get("compiled_hashes") != expected_hashes:
                continue
            if compile_id and summary.get("compile_id") != compile_id:
                continue
            if summary.get("export_id") != committed.get("export_id"):
                continue
            if "allowed_primary_classes" in committed and summary.get("allowed_primary_classes") != committed.get("allowed_primary_classes"):
                continue

            # 3b. Verify human review inputs (human_excluded.jsonl for both tiers; reviewed_records.jsonl for human-reviewed).
            review_inputs = summary.get("review_inputs")
            if isinstance(review_inputs, dict):
                def _fp(path: Path):
                    if path.is_file():
                        return {"exists": True, "sha256": layout.sha(path), "size": path.stat().st_size}
                    return {"exists": False, "sha256": None, "size": 0}
                exp_excl = review_inputs.get("human_excluded")
                if not isinstance(exp_excl, dict) or _fp(root / "human_excluded.jsonl") != exp_excl:
                    continue
                if tier == "human-reviewed":
                    exp_rev = review_inputs.get("reviewed_records")
                    if not isinstance(exp_rev, dict) or not exp_rev.get("path"):
                        continue
                    live_rev = _fp(Path(exp_rev["path"]))
                    if any(live_rev[k] != exp_rev.get(k) for k in ("exists", "sha256", "size")):
                        continue
            elif tier == "human-reviewed" or (root / "human_excluded.jsonl").is_file():
                continue

            # 4. Verify every exported artifact against recorded SHA256, size, and sample count.
            artifact_hashes = summary.get("artifact_hashes")
            if not isinstance(artifact_hashes, dict) or "editpredict_dataset.jsonl" not in artifact_hashes or "excluded.jsonl" not in artifact_hashes:
                continue
            tier_dir = safe_file(root, tier)
            integrity_ok = True
            for rel, meta in artifact_hashes.items():
                if not isinstance(meta, dict) or not meta.get("sha256") or not isinstance(meta.get("size"), int):
                    integrity_ok = False
                    break
                parts = tuple(Path(rel).parts)
                try:
                    artifact_path = safe_file(tier_dir, *parts)
                except ValueError:
                    integrity_ok = False
                    break
                if not artifact_path.is_file():
                    integrity_ok = False
                    break
                if artifact_path.stat().st_size != meta["size"] or layout.sha(artifact_path) != meta["sha256"]:
                    integrity_ok = False
                    break
            if not integrity_ok:
                continue
            dataset_path = safe_file(tier_dir, "editpredict_dataset.jsonl")
            actual_samples = sum(1 for line in dataset_path.read_text(encoding="utf-8").splitlines() if line.strip())
            if actual_samples != summary.get("samples"):
                continue

            files = [
                k for k, name in FILES.items()
                if (name == "summary.json" or name in artifact_hashes) and safe_file(tier_dir, name).is_file()
            ]
            if (
                "drug_edit_kg_export/nodes.csv" in artifact_hashes
                and "drug_edit_kg_export/edges.csv" in artifact_hashes
                and all(safe_file(tier_dir, "drug_edit_kg_export", name).is_file() for name in ("nodes.csv", "edges.csv"))
            ):
                files.append("kg_zip")
            result[tier] = {**summary, "artifacts": files}
        return result

    def details(self, jid):
        root = self.root(jid)
        meta = self.status(root)
        rows = list(iter_jsonl(root/"annotations.jsonl"))
        counts = {"total": len(rows), "cross_verified": sum(r["structure_status"] == "cross_verified_exact" for r in rows),
                  "conflicts": sum(1 for _ in iter_jsonl(root/"structure_conflicts.jsonl")),
                  "mapped": sum(r["mapping"]["status"] == "proposed" for r in rows),
                  "positive": sum(r["is_positive"] is True for r in rows),
                  "negative": sum(r["is_positive"] is False for r in rows)}
        issues = Counter(item["reason"] for item in iter_jsonl(root/"unresolved_fields.jsonl"))
        issues.update(r["mapping_error"] for r in rows if r.get("mapping_error"))
        issues.update(r["structure_status"] for r in rows if r["structure_status"] in (
            "unresolved", "cross_verified_connectivity_only"))
        summary = meta.get("layout_summary", {})
        if meta["status"] != "running" and (root/"layout.json").exists():
            windows = read(root/"layout.json")
            summary = {"papers": len(windows), "windows": dict(Counter(
                w["kind"] for items in windows.values() for w in items))}
        return {"jid": jid, "error": None, "logs": [], **meta, "layout_summary": summary,
                "model_usage": self.usage(root, self.configuration()), "counts": counts,
                "unresolved_fields": dict(issues), "exports": self.exports(root)}

    @staticmethod
    def find_row(root, rid):
        row = next((r for r in iter_jsonl(root/"annotations.jsonl") if r["reaction_id"] == rid), None)
        if not row:
            raise KeyError("反应不存在")
        return row

    def records(self, jid, filter, positive, q, page, page_size):
        if (filter not in ("all", "mapped", "conflicts", "reviewed", "excluded") or
                positive not in ("all", "true", "false") or page < 1 or not 1 <= page_size <= 100):
            raise ValueError("筛选或分页参数无效")
        root = self.root(jid)
        reviewed = {r["reaction_id"]: r["extensions"]["editpredict"]["reviewed_annotation_sha256"]
                    for r in iter_jsonl(root/"reviewed_records.jsonl")}
        rejected = {r["reaction_id"]: r.get("note") for r in iter_jsonl(root/"human_excluded.jsonl")}
        rows = []
        for row in iter_jsonl(root/"annotations.jsonl"):
            rid = row["reaction_id"]
            fingerprint = digest({k: v for k, v in row.items() if k != "record_hash"})
            flags = {"reviewed": reviewed.get(rid) == fingerprint and rid not in rejected,
                     "excluded": rid in rejected or row["structure_status"] == "excluded",
                     "mapped": row["mapping"]["status"] == "proposed",
                     "conflicts": row["structure_status"] == "structure_conflict"}
            if filter != "all" and not flags[filter]:
                continue
            if positive != "all" and row["is_positive"] is not (positive == "true"):
                continue
            if q and not any(q.casefold() in str(row.get(k) or "").casefold() for k in
                             ("reaction_id", "paper_doi", "substrate_smiles", "product_smiles", "primary_class", "sub_class", "conditions")):
                continue
            status = "excluded" if flags["excluded"] else "reviewed" if flags["reviewed"] else "draft"
            rows.append({**{k: v for k, v in row.items() if k != "structure_evidence"},
                         "review_status": status, "annotation_sha256": fingerprint, "note": rejected.get(rid),
                         "blocked_reason": admission(row, "cross-verified")})
        start = (page-1)*page_size
        items = rows[start:start+page_size]
        ids = {r["reaction_id"] for r in items}
        facts = {r["reaction_id"]: r["extensions"]["editpredict"]["fact"] for r in iter_jsonl(root/"chemir.jsonl")
                 if r["reaction_id"] in ids}
        assets = {(p["id"], a["sha256"]): a["id"] for p in self.manifest(root)[1] for a in p["assets"]}
        for row in items:
            row["fact"] = facts.get(row["reaction_id"])
            for ref in row["provenance"]:
                ref["asset_id"] = assets.get((row["paper_id"], ref["asset_sha256"]))
        return {"total": len(rows), "page": page, "page_size": page_size, "items": items}

    def svg(self, jid, rid):
        row = self.find_row(self.root(jid), rid)
        return {"substrate_svg": drawing(row.get("substrate_smiles"), row.get("editable_atom_mask"), row.get("reaction_center_bonds")),
                "product_svg": drawing(row.get("product_smiles"))}

    def review_record(self, jid, rid, data):
        action, note = data.get("decision"), data.get("note", "")
        if (data.keys() - {"decision", "note", "annotation_sha256"} or action not in ("approve", "reject", "reset")
                or not isinstance(note, str) or len(note) > 1000):
            raise ValueError("审阅操作或备注无效")
        root = self.root(jid)
        from .. import updater
        try:
            with pipeline.locked(root, blocking=False):
                path, _ = self.manifest(root)
                state = pipeline.load_state(root, layout.manifest_papers(path))
                if any(layout.sha(root/name) != state["compiled_hashes"][name] for name in ("chemir.jsonl", "annotations.jsonl")):
                    raise ValueError("编译文件已变化，请重新编译")
                row = self.find_row(root, rid)
                fingerprint = digest({k: v for k, v in row.items() if k != "record_hash"})
                if data.get("annotation_sha256", fingerprint) != fingerprint:
                    raise ValueError("标注已更新，请刷新页面重新审阅")
                approved_path = root/"reviewed_records.jsonl"
                excluded_path = root/"human_excluded.jsonl"
                approved = {r["reaction_id"]: r for r in iter_jsonl(approved_path)}
                excluded = {r["reaction_id"]: r for r in iter_jsonl(excluded_path)}
                approved.pop(rid, None)
                excluded.pop(rid, None)
                entry = {"reaction_id": rid, "decision": action, "note": note, "time": now(), "annotation_sha256": fingerprint}
                if action == "approve":
                    reason = admission(row, "cross-verified")
                    if reason:
                        raise ValueError("请先解决导出门禁问题 " + reason)
                    record = next(r for r in iter_jsonl(root/"chemir.jsonl") if r["reaction_id"] == rid)
                    fields = record["extensions"]["editpredict"]
                    if fields["annotation_sha256"] != fingerprint or digest(record) != row["record_hash"]:
                        raise ValueError("当前记录与标注不匹配")
                    record["curation_status"] = "reviewed"
                    fields.update(human_verified=True, reviewed_annotation_sha256=fingerprint)
                    if ChemIR().validate(record):
                        raise ValueError("审阅副本未通过 ChemIR 校验")
                    approved[rid] = record
                elif action == "reject":
                    excluded[rid] = entry
                pipeline._apply_tier_snapshot(root, state)
                state["compile_id"] = uuid.uuid4().hex
                atomic_write_json(root/"state.json", state)
                for tier in TIERS:
                    invalidate(root/tier)
                atomic_write_jsonl(approved_path, approved.values())
                atomic_write_jsonl(excluded_path, excluded.values())
                with (root/"review_history.jsonl").open("a") as log:
                    log.write(json.dumps(entry, ensure_ascii=False)+"\n")
                return entry
        except BlockingIOError as exc:
            raise updater.UpdateBlockedError("当前任务正在执行提取或编译，请等待完成后再审阅") from exc

    def export(self, jid, data):
        from ..export_editpredict import DEFAULT_ALLOWED_PRIMARY_CLASSES, normalize_allowed_classes
        tier = data.get("tier", "cross-verified")
        if tier not in TIERS or data.keys() - {"tier", "drug_edit_kg", "parquet", "allowed_primary_classes"}:
            raise ValueError("导出选项无效")
        root = self.root(jid)
        from .. import updater
        try:
            with pipeline.locked(root, blocking=False):
                cfg = self.job_config(root)
                for k in ("parquet", "drug_edit_kg"):
                    if k in data:
                        if type(data[k]) is not bool:
                            raise ValueError("导出选项应为布尔值")
                        cfg[k] = data[k]
                if "allowed_primary_classes" in data and data["allowed_primary_classes"] is not None:
                    norm = normalize_allowed_classes(data["allowed_primary_classes"])
                    cfg["allowed_primary_classes"] = [] if norm is None else list(norm)
                    if norm is None:
                        cfg["allowed_primary_classes_unfiltered"] = True
                    else:
                        cfg.pop("allowed_primary_classes_unfiltered", None)
                elif ("allowed_primary_classes" not in cfg or cfg.get("allowed_primary_classes") is None
                      or (cfg.get("allowed_primary_classes") == [] and not cfg.get("allowed_primary_classes_unfiltered"))):
                    cfg["allowed_primary_classes"] = list(DEFAULT_ALLOWED_PRIMARY_CLASSES)
                if cfg["parquet"] and not find_spec("pyarrow"):
                    raise ValueError("当前环境尚未安装 pyarrow，请关闭 Parquet 或安装可选依赖")
                if not (root/"state.json").exists():
                    raise ValueError("请先完成提取")
                safe_file(root, tier, "drug_edit_kg_export")
                pipeline.run(cfg, "v2-export-dataset", tier, lock_held=True)
                return self.exports(root)[tier]
        except BlockingIOError as exc:
            raise updater.UpdateBlockedError("当前任务正在执行提取或编译，请等待完成后再导出") from exc

    def download(self, jid, tier, artifact):
        root = self.root(jid)
        if tier not in TIERS or artifact not in (*FILES, "kg_zip"):
            raise KeyError("无此导出文件")
        with pipeline.locked(root):
            if artifact not in self.exports(root).get(tier, {}).get("artifacts", []):
                raise KeyError("暂无该文件，请先导出")
            if artifact == "kg_zip":
                buffer = BytesIO()
                with ZipFile(buffer, "w", ZIP_DEFLATED) as archive:
                    for name in ("nodes.csv", "edges.csv"):
                        archive.write(safe_file(root, tier, "drug_edit_kg_export", name), name)
                return "drug_edit_kg.zip", buffer.getvalue()
            name = FILES[artifact]
            return name, safe_file(root, tier, name).read_bytes()
