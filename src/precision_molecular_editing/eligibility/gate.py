"""Verify identities and experimental signals before sampling a small PDF packet."""
import hashlib
from pathlib import Path
import re
import subprocess

import jsonschema

from ..sources import normalize, parse_pdf
from ..downloads.agent import WaitingModel
from ..downloads.triage import BOOL, COMMON, TEXTS, decision, quoted, semantic, target_match

POST = {**COMMON, "decision": {"enum": ["approve", "borderline", "reject"]},
        "experimental_conditions": BOOL, "concrete_yield": BOOL,
        "core_editing_sections": TEXTS, "non_core_sections": TEXTS}
EXPERIMENT = re.compile(r"\b(?:mmol|[µμu]mol|mg|ml|(?:general|typical) procedure|charged|stirred|irradiated)\b", re.I)
PERCENT = re.compile(r"(?<![\d.])(\d{1,3}(?:\.\d+)?)\s*%")
CONTEXT = re.compile(r"\b(?:yields?|yielded|afforded|obtained|isolated|NMR|GC|HPLC|conversion|Table|Scheme|Fig)\b", re.I)
OTHER = r"(?:mol|wt|v/v|w/w|ee|e\.e\.|dr|d\.r\.|purity|selectivity|confidence|RSD|conversion|loading|EtOAc|MeOH|acetonitrile|enantiomeric excess)"
BEFORE = re.compile(r"\b" + OTHER + r"\b\s*(?:[:=,]|of|was|is|>|<|\()\s*$|\b" + OTHER + r"\s*$", re.I)
AFTER = re.compile(r"^\s*" + OTHER + r"(?!\w)", re.I)
SPECTRA = re.compile(r"(?im)^\s*(?:\d+\.?\s*)?(?:copies of |selected )?(?:(?:1H|13C|and|,|/)\s*)*(?:NMR|HRMS|mass) spectra\b")
REFERENCES = re.compile(r"(?im)^\s*(?:\d+[.)]?\s*)?(?:references|bibliography|literature cited)\s*$")


def yield_signals(text):
    for match in PERCENT.finditer(text):
        start, end = match.span()
        before, after = text[max(0, start-120):start], text[end:end+120]
        if float(match[1]) > 100 or BEFORE.search(before) or AFTER.search(after):
            continue
        if CONTEXT.search(before + " " + after):
            yield {"value": match[1] + "%", "snippet": normalize(before + match[0] + after)}


def verified_files(assets):
    files = []
    for asset in assets:
        meta = asset["data"]
        if (meta["identity"]["status"] != "verified" or meta.get("excluded_from_package")
                or meta["content_type"] != "application/pdf"
                or meta.get("attachment_kind") in ("peer_review", "source_data")):
            continue
        path = Path(asset["path"])
        if path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == asset["sha256"]:
            files.append(asset)
    return files


def inspect_documents(assets, profile, root):
    samples = {"paper": [], "si": []}
    checks = {"yield_signal_hits": [], "missing_checks": [], "asset_hashes": {},
              "experimental_pages": [], "figures": 0, "percent_count": 0}
    for asset in verified_files(assets):
        role = asset["role"]
        if role == "paper" and samples["paper"]:
            continue
        try:
            pages = parse_pdf(asset["path"], root)[0]["pages"]
        except (OSError, ValueError, subprocess.SubprocessError, IndexError, SyntaxError):
            checks["missing_checks"].append("pdf_parse_failed")
            continue
        usable = []
        for page in pages:
            text = page["text"]
            if role == "si" and SPECTRA.search(text) and not EXPERIMENT.search(text) and page["page"] > 1:
                if not re.search(r"contents|\.{3}", text, re.I):
                    break
            body = REFERENCES.split(text, 1)[0]
            usable.append((page["page"], body))
            if body != text:
                break
        readable = sum(len(re.findall(r"[^\W_]", text)) >= 16 and text.count("�") < len(text)*.05
                       for _, text in usable)
        if not readable or (role == "paper" and readable < len(usable)*.5):
            checks["missing_checks"].append("unreadable_" + role)
            continue
        checks["asset_hashes"][asset["id"]] = asset["sha256"]
        for page, text in usable:
            locator = {"asset_id": asset["id"], "role": role, "page": page,
                       "url": f"/api/files/{asset['id']}?inline=true#page={page}"}
            if page <= (2 if role == "paper" else 3) and len(samples[role]) < 3:
                samples[role].append(normalize(text)[:2200])
            checks["figures"] += len(re.findall(r"\b(?:Tables?|Schemes?|Figs?|Figures?)\b", text, re.I))
            checks["percent_count"] += text.count("%")
            if EXPERIMENT.search(text) and len(checks["experimental_pages"]) < 10:
                checks["experimental_pages"].append(locator)
            for hit in yield_signals(text):
                if len(checks["yield_signal_hits"]) >= 20:
                    break
                checks["yield_signal_hits"].append({**locator, **hit})
    return checks, samples


def evaluate(assets, profile, root, agent):
    checks, samples = inspect_documents(assets, profile, root)

    def route(status, code, reason, **details):
        if status == "post_borderline":
            checks["missing_checks"].append(code)
        return decision(status, code, reason, **checks, **details)

    if not samples["paper"]:
        return route("post_borderline", "missing_paper", "需要身份核对通过且正文可读取的 PDF")
    if profile["require_si_pdf"] and not samples["si"]:
        return route("post_borderline", "missing_si", "缺少通过身份核对且有可读文本的 SI PDF")
    if profile["require_concrete_yield"] and checks["figures"] >= 3 and checks["percent_count"] < 3:
        return route("post_borderline", "yield_signal_uncertain_needs_check", "产率可能仅存在于图表，请核对原页")
    if not checks["experimental_pages"]:
        return route("post_rejected", "non_experimental_content", "全文未检出合成投料或实验操作")
    if profile["require_concrete_yield"] and not checks["yield_signal_hits"]:
        return route("post_rejected", "no_concrete_yield_reported", "未检出有反应语境的具体数值产率")
    try:
        if profile.get("target_domain") == "peripheral_molecular_editing":
            schema = {**POST, "peripheral_editing_match": {"enum": ["exact", "possible", "none"]}}
            prompt = (
                "Assess whether the MAIN reaction is the targeted PERIPHERAL molecular edit "
                "(late-stage site-selective peripheral modification preserving the core skeleton), not skeletal core remodeling. "
                "Set peripheral_editing_match='exact' only when the main reaction matches the targeted peripheral edit. "
                "Verify actual experimental conditions and yield from the sampled text only. "
                "Separate verbatim core section headings from precursor preparation, downstream derivatives, "
                "mechanism and spectra. Reject clear mismatches or computation-only studies. Use borderline if uncertain."
            )
        else:
            schema = POST
            prompt = (
                "Assess whether the MAIN reaction is the targeted skeletal edit, not peripheral decoration. "
                "Verify actual experimental conditions and yield from the sampled text only. "
                "Separate verbatim core section headings from precursor preparation, downstream derivatives, "
                "mechanism and spectra. Reject clear mismatches or computation-only studies. Use borderline if uncertain."
            )
        result = semantic(agent, "post", profile, samples, schema, prompt)
    except WaitingModel as exc:
        return route("post_borderline", "model_disabled", str(exc))
    except (jsonschema.ValidationError, KeyError):
        return route("post_borderline", "invalid_model_result", "模型复核格式不合法")
    text = " ".join(samples["paper"] + samples["si"])
    if not quoted(result, text):
        return route("post_borderline", "unverified_quote_fallback", "引用无法在抽样页面核实")
    details = {"model": result, "evidence_quotes": result["evidence_quotes"],
               "section_hints": {k: [v for v in result[k] if normalize(v) in text]
                                 for k in ("core_editing_sections", "non_core_sections")}}
    if result["decision"] == "reject":
        return route("post_rejected", "semantic_reject", result["reason"], **details)
    if (result["decision"] == "approve" and result["confidence"] >= .85 and target_match(result, profile)
            and result["experimental_conditions"] and (result["concrete_yield"] or not profile["require_concrete_yield"])
            and profile["auto_approve_high_confidence"]):
        return route("eligible_for_extraction", "high_confidence", result["reason"], **details)
    return route("post_borderline", "needs_scope_check", result["reason"], **details)
