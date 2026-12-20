"""Revalidate admission before exporting leakage-connected paper/scaffold groups."""
import csv
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
import uuid

from rdkit import Chem
from rdkit.Chem.Scaffolds import MurckoScaffold

from ._vendor.io import atomic_write_jsonl, atomic_write_json, iter_jsonl
from .chemistry_ml.annotate import annotate
from .sources import digest
from .upstream import ChemIR


def split_groups(rows):
    # A paper with two scaffolds also joins papers on either scaffold, transitively.
    parent = {}

    def root(x):
        parent.setdefault(x, x)
        while x != parent[x]:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for row in rows:
        scaffold = MurckoScaffold.MurckoScaffoldSmiles(smiles=row["substrate_smiles"])
        paper = "doi:" + row["paper_doi"].strip().lower()
        parent[root("scaffold:" + scaffold)] = root(paper)
        row["murcko_scaffold"] = scaffold
    groups = defaultdict(list)
    for row in rows:
        groups[root("doi:" + row["paper_doi"].strip().lower())].append(row)
    targets = {"train": .8*len(rows), "val": .1*len(rows), "test": .1*len(rows)}
    for group in sorted(groups.values(), key=lambda g: (-len(g), min(r["sample_id"] for r in g))):
        name = max(targets, key=targets.get)
        for row in group:
            row["split"] = name
        targets[name] -= len(group)
    return rows


VALID_PRIMARY_CLASSES = (
    "skeletal_editing", "halogenation", "oxidation",
    "amination_nitration", "ch_activation", "macrocyclization",
)
DEFAULT_ALLOWED_PRIMARY_CLASSES = ("skeletal_editing",)


def normalize_allowed_classes(raw, *, default_if_none=False):
    if raw is None:
        return list(DEFAULT_ALLOWED_PRIMARY_CLASSES) if default_if_none else None
    if not isinstance(raw, (list, tuple)):
        raise ValueError("allowed_primary_classes 必须为类别数组")
    items = []
    for item in raw:
        if not isinstance(item, str) or item not in VALID_PRIMARY_CLASSES:
            raise ValueError("不支持的目标反应类别: " + str(item))
        if item not in items:
            items.append(item)
    return items or None


def resolve_allowed_classes(cfg):
    """Shared class-filter policy across CLI, workbench API, and auto-re-exports.

    Default is skeletal_editing. An empty list only disables filtering when accompanied
    by allowed_primary_classes_unfiltered=True (explicit opt-out), so legacy v0.3.0
    configs that saved allowed_primary_classes=[] as their default cannot silently
    leak oxidation or other off-target reactions.
    """
    if "allowed_primary_classes" not in cfg or cfg.get("allowed_primary_classes") is None:
        return list(DEFAULT_ALLOWED_PRIMARY_CLASSES)
    norm = normalize_allowed_classes(cfg.get("allowed_primary_classes"))
    if norm is None:
        if cfg.get("allowed_primary_classes_unfiltered") is True:
            return None
        return list(DEFAULT_ALLOWED_PRIMARY_CLASSES)
    return norm


def admission(row, tier, *, allowed_primary_classes=None):
    if tier not in ("cross-verified", "human-reviewed"):
        raise ValueError("unknown tier")
    if row.get("triage_status") != "eligible_for_extraction" or not row.get("paper_doi"):
        return "missing_eligibility_or_doi"
    if row["category"] != "core_skeletal_editing" and not (
            row["category"] == "control_experiment" and row.get("core_reference")):
        return "non_core"
    if row.get("structure_status") not in ("cross_verified_exact", "human_resolved"):
        return "structure_not_confirmed"
    if row.get("mapping", {}).get("status") != "proposed" or not row.get("net_edits"):
        return "mapping_unavailable"
    if type(row.get("is_positive")) is not bool or row.get("outcome_conflict"):
        return "uncertain_outcome"
    if allowed_primary_classes and row.get("primary_class") not in allowed_primary_classes:
        return "off_target_reaction_class"
    if tier == "human-reviewed" and not (row.get("curation_status") == "reviewed" and row.get("human_verified") is True):
        return "human_review_required"
    return None


def write_kg(folder, records):
    folder.mkdir(exist_ok=True)
    nodes = {}
    with (folder/"edges.csv").open("w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["source", "target", "reaction_id", "paper_doi", "is_positive", "authority_tier", "split"])
        for r in records:
            structures = [r["substrate_smiles"], r["product_smiles"]]
            nodes.update({digest(s): s for s in structures})
            writer.writerow([*map(digest, structures), r["reaction_id"], r["paper_doi"], r["is_positive"],
                             r["authority_tier"], r["split"]])
    with (folder/"nodes.csv").open("w", newline="") as out:
        writer = csv.writer(out)
        writer.writerow(["id", "smiles"])
        writer.writerows(sorted(nodes.items()))


def invalidate(folder):
    # Remove only generated files. External reviews and unrelated files are never touched.
    for name in ("summary.json", "editpredict_dataset.jsonl", "editpredict_dataset.parquet",
                 "excluded.jsonl", "drug_edit_kg_export/edges.csv", "drug_edit_kg_export/nodes.csv"):
        (folder/name).unlink(missing_ok=True)


def review_snapshot(root, cfg, tier, *, parse=False):
    """Hash exactly the bytes used for admission. Never read paths from a summary."""
    paths = {"human_excluded": root / "human_excluded.jsonl"}
    if tier == "human-reviewed":
        paths["reviewed_records"] = Path(cfg.get("reviewed_records") or root / "reviewed_records.jsonl").resolve()
    fingerprints, rows = {}, {}
    for name, path in paths.items():
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            raw = None
        fingerprints[name] = {
            "exists": raw is not None,
            "sha256": hashlib.sha256(raw).hexdigest() if raw is not None else None,
            "size": len(raw or b""),
        }
        if name == "reviewed_records":
            fingerprints[name]["path"] = str(path)
        if parse:
            rows[name] = {}
            for line in (raw or b"").splitlines():
                if line.strip():
                    record = json.loads(line.decode("utf-8"))
                    if not isinstance(record, dict) or not record.get("reaction_id"):
                        raise ValueError(f"审阅记录格式错误：{name}")
                    rows[name][record["reaction_id"]] = record
    return fingerprints, rows


def export(root, cfg, papers, tier="cross-verified"):
    if tier not in ("cross-verified", "human-reviewed"):
        raise ValueError("unknown tier")
    native = ChemIR()
    records = {r["reaction_id"]: r for r in iter_jsonl(root/"chemir.jsonl")}
    review_inputs, decisions = review_snapshot(root, cfg, tier, parse=True)
    excluded_ids = decisions["human_excluded"].keys()
    reviewed = decisions.get("reviewed_records", {})
    allowed_classes = resolve_allowed_classes(cfg)
    eligible = {p["id"]: p for p in papers}
    accepted, exclusions = [], []
    for row in iter_jsonl(root/"annotations.jsonl"):
        rid = row["reaction_id"]
        paper = eligible.get(row["paper_id"])
        record = records.get(rid)
        if not paper or digest(paper) != row["paper_hash"] or not record or digest(record) != row["record_hash"] or native.validate(record):
            raise ValueError("来源或 ChemIR 已变化，请重新编译")
        fingerprint = digest({k: v for k, v in row.items() if k != "record_hash"})
        if fingerprint != record["extensions"]["editpredict"]["annotation_sha256"]:
            raise ValueError("训练标注与 ChemIR 指纹不一致，请重新编译")
        row.update(curation_status="draft", human_verified=False)
        if tier == "human-reviewed" and rid in reviewed:
            review = reviewed[rid]
            fields = review.get("extensions", {}).get("editpredict", {})
            if (review.get("curation_status") == "reviewed" and fields.get("human_verified") is True
                    and fields.get("reviewed_annotation_sha256") == fingerprint == fields.get("annotation_sha256")
                    and not native.validate(review)
                    and all(review[k] == record[k] for k in ("species", "inputs", "operations", "outcome", "net_edits", "mapping", "evidence"))):
                row.update(curation_status="reviewed", human_verified=True)
        reason = "human_excluded" if rid in excluded_ids else admission(row, tier, allowed_primary_classes=allowed_classes)
        if not reason:
            checked = annotate(row["substrate_smiles"], row["product_smiles"], row["mapped_reaction_smiles"], row["conditions"])
            if any(checked.get(k) != row.get(k) for k in ("net_edits", "editable_atom_mask", "reaction_center_bonds")):
                reason = "mapping_mismatch"
        if reason:
            exclusions.append({"reaction_id": rid, "reason": reason, "primary_class": row.get("primary_class")})
            continue
        row["authority_tier"] = "human_reviewed" if tier == "human-reviewed" else "cross_verified_no_human_review"
        accepted.append(row)
    split_groups(accepted)
    folder = root/tier
    invalidate(folder)
    atomic_write_jsonl(folder/"editpredict_dataset.jsonl", accepted)
    atomic_write_jsonl(folder/"excluded.jsonl", exclusions)
    if cfg.get("parquet"):
        import pyarrow as pa
        import pyarrow.parquet as pq
        pq.write_table(pa.Table.from_pylist(accepted), folder/"editpredict_dataset.parquet")
    if cfg.get("drug_edit_kg"):
        write_kg(folder/"drug_edit_kg_export", accepted)
    compiled_hashes = {
        name: hashlib.sha256((root/name).read_bytes()).hexdigest()
        for name in ("chemir.jsonl", "annotations.jsonl")
    }
    compile_id = cfg.get("compile_id")
    if not compile_id and (root/"state.json").is_file():
        try:
            compile_id = json.loads((root/"state.json").read_text(encoding="utf-8")).get("compile_id")
        except (OSError, ValueError):
            compile_id = None
    export_id = cfg.get("export_id") or uuid.uuid4().hex
    artifact_hashes = {}
    for rel in (
        "editpredict_dataset.jsonl",
        "excluded.jsonl",
        "editpredict_dataset.parquet",
        "drug_edit_kg_export/nodes.csv",
        "drug_edit_kg_export/edges.csv",
    ):
        artifact_path = folder / rel
        if artifact_path.is_file():
            raw = artifact_path.read_bytes()
            artifact_hashes[rel] = {"sha256": hashlib.sha256(raw).hexdigest(), "size": len(raw)}
    summary = {"tier": tier, "samples": len(accepted), "excluded": len(exclusions), "output": str(folder),
               "allowed_primary_classes": [] if allowed_classes is None else list(allowed_classes),
               "compiled_hashes": compiled_hashes,
               "export_id": export_id,
               "artifact_hashes": artifact_hashes,
               "review_inputs": review_inputs,
               "splits": {name: sum(r["split"] == name for r in accepted) for name in ("train", "val", "test")}}
    if compile_id:
        summary["compile_id"] = compile_id
    if allowed_classes is None:
        summary["allowed_primary_classes_unfiltered"] = True
    summary.update(positive=sum(r["is_positive"] for r in accepted),
                   negative=sum(not r["is_positive"] for r in accepted),
                   classes=dict(Counter(r["primary_class"] or "unclassified" for r in accepted)),
                   excluded_reasons=dict(Counter(r["reason"] for r in exclusions)))
    if review_snapshot(root, cfg, tier)[0] != review_inputs:
        invalidate(folder)
        raise ValueError("导出期间人工审阅依据已变化，请核对后重新导出")
    atomic_write_json(folder/"summary.json", summary)
    return summary
