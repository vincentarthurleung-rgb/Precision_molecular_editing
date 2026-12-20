"""One job-local extraction workspace. No writes to the ChemIR authority database."""
from collections import Counter, defaultdict
from contextlib import contextmanager, nullcontext
import fcntl
import hashlib
from io import BytesIO
import json
from pathlib import Path
import uuid

from .._vendor.io import atomic_write_json, atomic_write_jsonl
from ..chemistry_ml.annotate import annotate, outcome
from ..chemistry_ml.cross_verify import cross_verify
from ..chemistry_ml.ocsr import backend
from ..export_editpredict import export, invalidate, normalize_allowed_classes
from .runner import ModelRunner
from ..sources import digest, normalize
from ..upstream import ChemIR
from . import layout, nodes
from .native import compile_record


@contextmanager
def locked(root, *, blocking=True):
    root.mkdir(exist_ok=True, parents=True)
    with (root/"v2.lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | (0 if blocking else fcntl.LOCK_NB))
        yield


def molecule_crop(folder, figure, box):
    from PIL import Image
    path = folder/(figure+".png")
    if layout.sha(path) != figure:
        raise ValueError("figure hash mismatch")
    with Image.open(path) as source:
        bounds = [round(n*(source.width if i % 2 == 0 else source.height)/1000) for i, n in enumerate(box)]
        if bounds[2]-bounds[0] < 10 or bounds[3]-bounds[1] < 10:
            raise ValueError("无效的单分子区域")
        stream = BytesIO()
        source.crop(bounds).save(stream, "PNG")
    data = stream.getvalue()
    key = hashlib.sha256(data).hexdigest()
    (folder/(key+".png")).write_bytes(data)
    return key


def provenance(window):
    return {k: window[k] for k in ("role", "asset_sha256", "page", "start", "end", "window_sha256", "image_sha256", "bbox",
                                   "characterization_start", "characterization_end") if k in window}


def plan(papers, root):
    windows = {}
    tasks = {}
    for paper in papers:
        items = layout.discover(paper, root)
        windows[paper["id"]] = items
        for window in items:
            if window["kind"] == "spectral_appendix_excluded":
                continue
            if window["kind"] == "figure_table_windows" and not window.get("image_sha256"):
                continue
            task = nodes.node(window, root/"images")
            window["node"] = task["id"]
            if task["id"] in tasks:
                tasks[task["id"]]["source_provenance"].extend(task["source_provenance"])
            else:
                tasks[task["id"]] = task
    atomic_write_json(root/"layout.json", windows)
    return windows, tasks


def batch(items, fn, size=8):
    results = []
    for start in range(0, len(items), size):
        part = items[start:start+size]
        values = fn(part)
        if len(values) != len(part):
            raise ValueError("推理结果数量不匹配")
        results.extend(values)
    return results


def assemble(papers, windows, packets, root, engine, cfg):
    jobs, rejected, crops = [], [], {}
    for paper in papers:
        source = windows[paper["id"]]
        graphs, protocols = defaultdict(list), defaultdict(list)
        for w in source:
            packet = packets.get(w.get("node"), {})
            for item in packet.get("molecules", []):
                try:
                    key = molecule_crop(root/"images", w["image_sha256"], item["bbox"])
                except ValueError as exc:
                    rejected.append({"window": w["window_sha256"], "reason": str(exc)})
                    continue
                graphs[item["label"]].append({**item, "image_sha256": key, "source": provenance(w)})
                crops[key] = root/"images"/(key+".png")
            if w["kind"] == "general_procedures" and "conditions" in packet:
                if all(nodes.supported(x, w["text"]) for x in packet["conditions"]):
                    protocols[normalize(w["label"]).casefold()].append((w, packet))
        for w in source:
            for fact in packets.get(w.get("node"), {}).get("experiments", []):
                if not nodes.check_fact(fact, w):
                    rejected.append({"window": w["window_sha256"], "reason": "unverified_experiment_source", "fact": fact})
                    continue
                refs = [provenance(w)]
                conditions = list(fact["conditions"])
                protocol = protocols.get(normalize(fact["protocol"] or "").casefold(), [])
                if len(protocol) == 1 and protocol[0][0]["category"] == w["category"]:
                    refs.append(provenance(protocol[0][0]))
                    conditions.extend(protocol[0][1]["conditions"])
                control = fact.get("core_reference")
                linked = [u for u in source if u.get("category") == "core_skeletal_editing"
                          and control and control in (u.get("label"), u.get("caption"))]
                if len(linked) == 1:
                    refs.append(provenance(linked[0]))
                readings = {}
                for side in ("substrate", "product"):
                    matches = graphs[fact[side]]
                    if len({(g["image_sha256"], g["smiles"]) for g in matches}) == 1:
                        readings[side] = matches[0]
                        if matches[0]["source"] not in refs:
                            refs.append(matches[0]["source"])
                rid = "v2_"+digest([paper["id"], w["window_sha256"], fact])[:24]
                jobs.append({"reaction_id": rid, "paper_id": paper["id"], "paper_hash": digest(paper),
                             "paper_doi": paper["data"].get("doi"), "category": w["category"],
                             "core_reference": control if len(linked) == 1 else None, "provenance": refs,
                             "conditions": "\n".join(conditions), "fact": fact, "graphs": readings,
                             "hrms": nodes.hrms(w.get("characterization", "")) if w["kind"] == "scope_entries" else None})
    if len({job["reaction_id"] for job in jobs}) != len(jobs):
        raise ValueError("重复实验条目，请核对源窗口")
    used = sorted({item["image_sha256"] for job in jobs for item in job["graphs"].values()})
    predictions = {}
    for offset in range(0, len(used), 8):
        keys = used[offset:offset+8]
        values = batch([crops[k].read_bytes() for k in keys], engine.recognize)
        predictions.update(zip(keys, values))
    for job in jobs:
        for side, graph in job["graphs"].items():
            prediction = predictions[graph["image_sha256"]]
            constraints = {}
            if side == "product":
                constraints = {"formula": job["fact"]["product_formula"], "exact_mass": job["fact"]["neutral_exact_mass"], "hrms": job["hrms"]}
            check = cross_verify(prediction["raw_smiles"], graph["smiles"], **constraints,
                                 abbreviations=cfg.get("abbreviations"))
            graph.update(prediction=prediction, check=check, conflict_id=digest([job["reaction_id"], side, graph, prediction]))
    atomic_write_jsonl(root/"unresolved_fields.jsonl", rejected)
    return jobs


def ready_pair(job):
    graphs = job["graphs"]
    if job.get("excluded") or set(graphs) != {"substrate", "product"}:
        return None
    pair = []
    for side in ("substrate", "product"):
        check = graphs[side]["check"]
        if check["status"] not in ("cross_verified_exact", "human_resolved"):
            return None
        pair.append(check["smiles"])
    return ">>".join(pair)


def compile_state(state, root, mapper):
    pending = sorted({pair for job in state["jobs"] if (pair := ready_pair(job)) and pair not in state["mappings"]})
    if pending:
        state["mappings"].update(zip(pending, batch(pending, mapper.map_reactions)))
    records, rows, conflicts = [], [], []
    native = ChemIR()
    for job in state["jobs"]:
        graphs, fact = job["graphs"], job["fact"]
        statuses = {g["check"]["status"] for g in graphs.values()}
        for side, g in graphs.items():
            if not job.get("excluded") and g["check"]["status"] == "structure_conflict":
                conflicts.append({**g, "reaction_id": job["reaction_id"], "side": side, "doi": job["paper_doi"]})
        pair = ready_pair(job)
        status = next((s for s in ("structure_conflict", "cross_verified_connectivity_only") if s in statuses), "unresolved")
        if pair:
            status = "human_resolved" if "human_resolved" in statuses else "cross_verified_exact"
        row = {k: v for k, v in job.items() if k not in ("graphs", "fact")}
        row.update(sample_id=job["reaction_id"], triage_status="eligible_for_extraction",
                   structure_status="excluded" if job.get("excluded") else status, human_verified=False,
                   curation_status="draft", mapping={"status": "unavailable"}, net_edits=[],
                   observed_properties=[{"literal": s, "claim": {"kind": "observed"}} for s in fact["observed_properties"]],
                   structure_evidence=graphs, **outcome(fact["yield_literal"], nodes.supported_target(fact), fact["performed"]))
        if pair:
            left, right = pair.split(">>")
            row.update(substrate_smiles=left, product_smiles=right)
            row.update(annotate(left, right, state["mappings"][pair], row["conditions"]))
        record = compile_record(row, fact)
        errors = native.validate(record)
        if errors:
            raise ValueError("ChemIR 3.0.0: " + " | ".join(errors[:5]))
        row["record_hash"] = digest(record)
        rows.append(row)
        records.append(record)
    atomic_write_jsonl(root/"structure_conflicts.jsonl", conflicts)
    atomic_write_jsonl(root/"chemir.jsonl", records)
    atomic_write_jsonl(root/"annotations.jsonl", rows)
    state["compiled_hashes"] = {name: layout.sha(root/name) for name in ("chemir.jsonl", "annotations.jsonl")}
    state["compile_id"] = uuid.uuid4().hex
    atomic_write_json(root/"state.json", state)
    for tier in ("cross-verified", "human-reviewed"):
        invalidate(root/tier)
    return {"records": len(rows), "conflicts": len(conflicts), "structures": dict(Counter(r["structure_status"] for r in rows)),
            "mapped": sum(r["mapping"]["status"] == "proposed" for r in rows)}


def load_state(root, papers):
    state = json.loads((root/"state.json").read_text())
    if state["manifest_hash"] != digest(papers):
        raise ValueError("放行清单已变化，请重新运行 v2-run")
    return state


def _read_tier_filter(mapping):
    """Parse a persisted filter record without ever promoting legacy empty arrays to unfiltered.

    Returns (status, filter_list) where status is one of:
    - "missing": no allowed_primary_classes field present
    - "invalid": field cannot be parsed as valid primary classes
    - "ambiguous_empty": empty list without explicit allowed_primary_classes_unfiltered=True
    - "valid": verified non-empty class list, or [] with allowed_primary_classes_unfiltered=True
    """
    if not isinstance(mapping, dict) or "allowed_primary_classes" not in mapping or mapping["allowed_primary_classes"] is None:
        return "missing", None
    try:
        norm = normalize_allowed_classes(mapping["allowed_primary_classes"])
    except ValueError:
        return "invalid", None
    if norm is None:
        if mapping.get("allowed_primary_classes_unfiltered") is True:
            return "valid", []
        return "ambiguous_empty", None
    return "valid", list(norm)


def _snapshot_tier_exports(root, state):
    """Capture per-tier export settings BEFORE compile_state() or review invalidates summary.json.

    Every tier must have a verifiable allowed_primary_classes filter (either a non-empty class
    list, or an empty list explicitly accompanied by allowed_primary_classes_unfiltered=True in
    state.exports_by_tier). If a tier's filter is legacy/ambiguous, summary-only unfiltered,
    conflicting, or previously invalidated, omit it so auto-export leaves that tier invalidated
    instead of silently exporting an unfiltered dataset.
    """
    saved = dict(state.get("exports_by_tier") or {})
    invalidated = set(state.get("invalidated_tiers") or [])
    result = {}
    for tier in ("cross-verified", "human-reviewed"):
        if tier in invalidated:
            # Previously invalidated due to conflict/missing/legacy filter; stay invalidated until explicit export.
            continue

        saved_entry = saved.get(tier) if isinstance(saved.get(tier), dict) else None
        saved_status, saved_filter = _read_tier_filter(saved_entry)

        summary_status, summary_filter = "missing", None
        summary_path = root/tier/"summary.json"
        if summary_path.is_file():
            try:
                prev_summary = json.loads(summary_path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                summary_status = "invalid"
            else:
                summary_status, summary_filter = _read_tier_filter(prev_summary)

        if saved_status in ("invalid", "ambiguous_empty") or summary_status in ("invalid", "ambiguous_empty"):
            continue
        if saved_status == "valid" and summary_status == "valid" and saved_filter != summary_filter:
            # Conflicting filter records: refuse to auto-export this tier.
            continue
        if saved_status == "valid":
            tier_cfg = dict(saved_entry)
            tier_cfg["allowed_primary_classes"] = list(saved_filter)
            if saved_filter == []:
                tier_cfg["allowed_primary_classes_unfiltered"] = True
            else:
                tier_cfg.pop("allowed_primary_classes_unfiltered", None)
            result[tier] = tier_cfg
        elif summary_status == "valid" and summary_filter:
            # Only recover a non-empty restrictive filter from summary-only legacy state;
            # never recover an unfiltered export from summary.json alone.
            tier_cfg = dict(saved_entry) if saved_entry is not None else dict(state.get("export") or {})
            tier_cfg["allowed_primary_classes"] = list(summary_filter)
            tier_cfg.pop("allowed_primary_classes_unfiltered", None)
            result[tier] = tier_cfg
    return result


def _apply_tier_snapshot(root, state):
    """Validate and persist per-tier filter state before any operation that invalidates summaries."""
    tier_exports = _snapshot_tier_exports(root, state)
    existing_tiers = [t for t in ("cross-verified", "human-reviewed") if (root/t).exists()]
    invalidated = set(state.get("invalidated_tiers") or [])
    for tier in ("cross-verified", "human-reviewed"):
        if tier in tier_exports:
            invalidated.discard(tier)
        elif tier in existing_tiers or tier in (state.get("exports_by_tier") or {}):
            invalidated.add(tier)
    state["exports_by_tier"] = tier_exports
    if invalidated:
        state["invalidated_tiers"] = sorted(invalidated)
    else:
        state.pop("invalidated_tiers", None)
    return existing_tiers, tier_exports


def _project_root_for_lock() -> Path:
    from ..downloads import config as dl_config
    return Path(dl_config.PROJECT).resolve()


def resolve(root, conflict_id, action, smiles=None, note="", mapper=None):
    from .. import updater
    try:
        with updater.operation_lock(_project_root_for_lock()), locked(root, blocking=False):
            papers = layout.manifest_papers(root.parent/"eligible-manifest.json")
            state = load_state(root, papers)
            for job in state["jobs"]:
                for graph in job["graphs"].values():
                    check = graph["check"]
                    if graph["conflict_id"] != conflict_id or check["status"] != "structure_conflict" or job.get("excluded"):
                        continue
                    if action != "exclude" and layout.sha(root/"images"/(graph["image_sha256"]+".png")) != graph["image_sha256"]:
                        raise ValueError("裁剪图已变化，不能裁决")
                    new_check = None
                    if action != "exclude":
                        raw = {"ocsr": check["ocsr"], "vision": check["vision"], "manual": smiles}.get(action)
                        result = cross_verify(raw, raw, formula=check["formula"], exact_mass=check["exact_mass"], hrms=check.get("hrms"),
                                              abbreviations=state["ml"].get("abbreviations"))
                        if result["status"] != "cross_verified_exact":
                            raise ValueError("无效 SMILES 或违反原文分子式、质量约束")
                        new_check = {**check, "status": "human_resolved", "smiles": result["smiles"],
                                     "resolution_action": action, "resolution_input": raw}
                    # Persist validated tier filter / invalidation state BEFORE applying the resolution
                    # or touching summary.json, so a write failure never drops filter conflict evidence
                    # and never persists an uncompiled resolution.
                    existing_tiers, tier_exports = _apply_tier_snapshot(root, state)
                    atomic_write_json(root/"state.json", state)
                    if action == "exclude":
                        job["excluded"] = True
                    else:
                        graph["check"] = new_check
                        state["resolutions"][conflict_id] = new_check
                    from ..downloads.store import now
                    state["audit"].append({"time": now(), "conflict_id": conflict_id, "reaction_id": job["reaction_id"],
                                           "action": action, "note": note, "before": check, "after": graph["check"]})
                    result = compile_state(state, root, mapper or backend(state["ml"]))
                    for tier in existing_tiers:
                        tier_cfg = tier_exports.get(tier)
                        if tier_cfg is not None:
                            export_id = uuid.uuid4().hex
                            exported = export(root, {**tier_cfg, "compile_id": state["compile_id"], "export_id": export_id}, papers, tier)
                            committed = dict(tier_cfg)
                            committed["export_id"] = export_id
                            committed["review_inputs_hash"] = digest(exported["review_inputs"])
                            state.setdefault("exports_by_tier", {})[tier] = committed
                            atomic_write_json(root/"state.json", state)
                    return result
            raise ValueError("该分歧不存在或已经处理")
    except BlockingIOError as exc:
        raise updater.UpdateBlockedError("当前任务正在执行提取或编译，请等待完成后再裁决") from exc


def export_settings(cfg):
    from ..export_editpredict import resolve_allowed_classes
    settings = {k: cfg[k] for k in ("parquet", "drug_edit_kg") if k in cfg}
    resolved = resolve_allowed_classes(cfg)
    settings["allowed_primary_classes"] = [] if resolved is None else list(resolved)
    if resolved is None:
        settings["allowed_primary_classes_unfiltered"] = True
    if cfg.get("reviewed_records"):
        settings["reviewed_records"] = str(Path(cfg["reviewed_records"]).resolve())
    return settings


def run(cfg, command, tier="cross-verified", *, model=None, ocr=None, mapper=None, progress=None, lock_held=False):
    from .. import updater
    manifest = Path(cfg["manifest"]).resolve()
    root = manifest.parent/"extraction_v2"
    if not manifest.is_file():
        raise ValueError("找不到放行清单 " + str(manifest))
    with updater.operation_lock(_project_root_for_lock()), (nullcontext() if lock_held else locked(root)):
        papers = layout.manifest_papers(manifest)
        cfg = dict(cfg)
        if cfg.get("molscribe_checkpoint"):
            cfg["molscribe_checkpoint"] = str(Path(cfg["molscribe_checkpoint"]).resolve())
        engine = backend(cfg)
        if command in ("v2-export", "v2-export-dataset"):
            state = load_state(root, papers)
            if command == "v2-export-dataset":
                if any(layout.sha(root/name) != state["compiled_hashes"][name]
                       for name in ("chemir.jsonl", "annotations.jsonl")):
                    raise ValueError("导出输入已变化，请重新编译")
                export_id = uuid.uuid4().hex
                export_cfg = {**cfg, "export_id": export_id}
                if state.get("compile_id"):
                    export_cfg["compile_id"] = state["compile_id"]
                result = export(root, export_cfg, papers, tier)
                saved_export = export_settings(cfg)
                saved_export["export_id"] = export_id
                saved_export["review_inputs_hash"] = digest(result["review_inputs"])
                state["export"] = saved_export
                state.setdefault("exports_by_tier", {})[tier] = saved_export
                invalidated = [t for t in (state.get("invalidated_tiers") or []) if t != tier]
                if invalidated:
                    state["invalidated_tiers"] = invalidated
                else:
                    state.pop("invalidated_tiers", None)
                atomic_write_json(root/"state.json", state)
                return result
            _apply_tier_snapshot(root, state)
            return compile_state(state, root, mapper or engine)
        windows, tasks = plan(papers, root)
        summary = {"papers": len(papers), "root": str(root), "nodes": dict(Counter(t["stage"] for t in tasks.values())),
                   "windows": dict(Counter(w["kind"] for items in windows.values() for w in items))}
        if progress:
            progress("layout", layout_summary=summary, total_nodes=len(tasks), completed_nodes=0)
        if command == "v2-dry-run":
            return {**summary, "model_calls": 0}
        if model is None:
            model = ModelRunner(root, cfg.get("model", {}), tasks.values())
            if ocr is None and any(t["images"] for t in tasks.values()):
                engine.preflight()
        try:
            packets = {}
            for key, node in tasks.items():
                if progress:
                    progress(node["stage"], completed_nodes=len(packets))
                packets[key] = model.request(node)
            if progress:
                progress("ocsr", completed_nodes=len(packets))
        finally:
            atomic_write_json(root/"model_usage.json", model.stats())
        jobs = assemble(papers, windows, packets, root, ocr or engine, cfg)
        state = {"manifest_hash": digest(papers), "jobs": jobs, "mappings": {}, "audit": [], "resolutions": {},
                 "ml": {k: cfg[k] for k in ("ml_service_url", "device", "molscribe_checkpoint", "abbreviations") if k in cfg},
                 "export": export_settings(cfg)}
        if (root/"state.json").exists():
            previous = json.loads((root/"state.json").read_text())
            for k in ("audit", "resolutions"):
                state[k] = previous[k]
            if previous.get("manifest_hash") == state["manifest_hash"]:
                _, inherited_tiers = _apply_tier_snapshot(root, previous)
                if inherited_tiers:
                    state["exports_by_tier"] = inherited_tiers
                if previous.get("invalidated_tiers"):
                    state["invalidated_tiers"] = list(previous["invalidated_tiers"])
            excluded = {a["conflict_id"] for a in state["audit"] if a["action"] == "exclude"}
            for job in jobs:
                for graph in job["graphs"].values():
                    key = graph["conflict_id"]
                    if key in excluded:
                        job["excluded"] = True
                    if key in state["resolutions"]:
                        graph["check"] = state["resolutions"][key]
        if progress:
            progress("mapping", experiments=len(jobs))
        return {**summary, **compile_state(state, root, mapper or engine), "usage": model.stats()}
