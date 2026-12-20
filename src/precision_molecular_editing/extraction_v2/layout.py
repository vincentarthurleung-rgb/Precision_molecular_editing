"""Physical PDF pages and offsets always refer to the original Poppler layout."""
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile

from ..downloads.scope import needs_scope_review
from ..sources import digest, normalize, parse_pdf

SPECTRA = re.compile(
    r"(?im)^[ \t]*(?:(?:[A-Z]|\d+(?:\.\d+)*)[.)]?[ \t]+)?(?:copies of[ \t]+)?"
    r"(?:(?:1H|13C|19F|31P|and|,|/|NMR(?=[ \t]*[,/]|[ \t]+and))[ \t]*)*"
    r"(?:NMR(?: spectra)?|spectroscopic data|HRMS spectra)(?: of (?:the )?(?:products?|compounds?))?[ \t]*[:.]?[ \t]*$")
PROTOCOL = re.compile(r"^(?:\d+[.)]\s*)?((?:general|typical) procedures?(?:\s+[A-Z]\b)?)\b", re.I)
CAPTION = re.compile(r"^(?:Fig(?:ure)?\.?|Scheme|Table)\s*S?\d+\b", re.I)
LABEL = re.compile(r"^([1-9]\d*[a-z]{0,2})(?=[\s:,.]|$)")
UNITS = re.compile(r"^\(?\d+\s*(?:MHz|mL|mg|mmol|mol%|Hz|h|hours?|minutes?|min|seconds?|s|days?|°?C|K|equiv)\b", re.I)
ACTION = re.compile(r"\b(?:charged|stirred|afforded|obtained|gave|yield(?:ed)?|following|added|treated|reacted|prepared|procedure|mmol|mg|mL|ND|NR|trace)\b|%", re.I)
CHARACTERIZATION = re.compile(r"\b(?:1H|13C|19F)\s*NMR\b|\bHRMS\b", re.I)
CATEGORIES = [
    ("precursor_preparation", r"precursor|starting material|preparation of (?:the )?substrate|synthesis of (?:the )?substrate"),
    ("downstream_derivation", r"downstream|derivativi[sz]ation|derivatives of|synthetic applications?|further transformations?"),
    ("control_experiment", r"control experiments?|mechanistic (?:studies|experiments?)"),
    ("core_skeletal_editing", r"substrate scope|reaction scope|skeletal edit|ring (?:expansion|contraction)|atom (?:exchange|swap|insertion)|synthesis of (?:the )?products"),
]


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def manifest_papers(path):
    path = Path(path)
    data = json.loads(path.read_text())
    if path.name != "eligible-manifest.json" or data.get("schema") != "pme.acquisition.v1":
        raise ValueError("需要 Doc 02 的 eligible-manifest.json")
    if (data.get("triage_report", {}).get("profile") or {}).get("enabled") is not True:
        raise ValueError("清单未启用筛选门禁")
    if len({p["id"] for p in data["papers"]}) != len(data["papers"]):
        raise ValueError("重复的论文 ID")
    for paper in data["papers"]:
        report = paper["triage_report"]
        if report["status"] != "eligible_for_extraction" or report != paper["data"].get("triage"):
            raise ValueError("清单中含未放行的论文或不一致的裁决")
        if needs_scope_review(report, data["triage_report"]["profile"]):
            raise ValueError("旧外周自动放行缺少有效的外周证据，请继续下载任务并重新核对")
        if paper.get("section_hints", {}) != report.get("section_hints", {}):
            raise ValueError("章节提示与复核报告不一致")
        hashes = report["asset_hashes"]
        if set(hashes) != {a["id"] for a in paper["assets"]}:
            raise ValueError("文件清单与门禁记录不一致")
        if not any(a["role"] == "paper" for a in paper["assets"]) or len(hashes) != len(paper["assets"]):
            raise ValueError("正文缺失或附件清单不完整")
        for asset in paper["assets"]:
            meta = asset["data"]
            if (meta["identity"]["status"] != "verified" or meta["content_type"] != "application/pdf"
                    or meta.get("excluded_from_package") or meta.get("attachment_kind") in ("peer_review", "source_data")
                    or asset["role"] not in ("paper", "si") or hashes.get(asset["id"]) != asset["sha256"]
                    or sha(asset["path"]) != asset["sha256"]):
                raise ValueError("文献身份或 SHA256 核对失败")
    return data["papers"]


def category(line, hints, current):
    lower = normalize(line).casefold()
    for role, pattern in CATEGORIES[:-1]:
        if re.search(pattern, lower):
            return role
    if any(normalize(h).casefold() in lower for h in hints.get("non_core_sections", []) if h.strip()):
        return "non_core"
    if (re.search(CATEGORIES[-1][1], lower) or
            any(normalize(h).casefold() in lower for h in hints.get("core_editing_sections", []) if h.strip())):
        return "core_skeletal_editing"
    return current


def caption_bbox(page, caption, occurrence):
    """Use the nearest large vertical white space above (figure) or below (table)."""
    width, height = page["width"], page["height"]
    words = page["words"]
    anchor = caption.split()[0].lower().rstrip(".")
    matches = [w["bbox"] for w in words if w["text"].lower().rstrip(".") == anchor]
    if not matches:
        return None
    _, y, _, bottom = matches[min(occurrence, len(matches)-1)]
    lines = sorted({round(w["bbox"][1]) for w in words} | {0, round(height)})
    gaps = [(a, b) for a, b in zip(lines, lines[1:]) if b-a > 30 and a < height*.94 and b > height*.06]
    if anchor.startswith("table"):
        top, end = y-10, min(height, bottom+height*.46)
        for a, b in gaps:
            if a > bottom+65:
                end = min(end, a+20)
                break
    else:
        candidates = [(a, b) for a, b in gaps if b <= y+3 and y-b < height*.35]
        top = max(0, y-height*.46)
        if candidates:
            top = max(0, max(candidates, key=lambda g: g[1]-g[0])[0]-12)
        end = min(height, bottom+28)
    return [0, max(0, top), width, end]


def crop_pdf(path, page, bbox, folder):
    folder.mkdir(exist_ok=True, parents=True)
    scale = min(300/72, 3000/max(page["width"], page["height"]))
    x, y, right, bottom = [round(v*scale) for v in bbox]
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        prefix = Path(tmp)/"crop"
        subprocess.run(["pdftoppm", "-png", "-singlefile", "-f", str(page["page"]), "-l", str(page["page"]),
                        "-r", str(scale*72), "-x", str(x), "-y", str(y), "-W", str(right-x), "-H", str(bottom-y),
                        str(Path(path).resolve()), str(prefix)], check=True, capture_output=True, timeout=90)
        png = prefix.with_suffix(".png")
        key = sha(png)
        png.replace(folder/(key+".png"))
    return key


def slice_pages(pages, asset, hints, folder):
    result = []
    current = "unclassified"
    excluded = False
    for page in pages:
        text = page["text"]
        base = {"page": page["page"], "asset_sha256": asset["sha256"], "role": asset["role"]}
        toc = re.search(r"(?im)^\s*(?:table of )?contents\s*$", text) or len(re.findall(r"\.{4}|…{2}", text)) >= 3
        if excluded:
            result.append({**base, "kind": "spectral_appendix_excluded"})
            continue
        if toc:
            continue
        marker = SPECTRA.search(text) if asset["role"] == "si" else None
        if marker:
            excluded = True
            result.append({**base, "kind": "spectral_appendix_excluded", "start": marker.start(), "end": len(text)})
            text = text[:marker.start()]
        boundaries = []
        occurrences = {}
        for m in re.finditer(r"(?m)^[^\n]+", text):
            line = m[0].strip()
            if not line:
                continue
            proc, caption = PROTOCOL.match(line), CAPTION.match(line)
            heading = len(line) < 160 and not re.search(r"(?:[.;]$|%|\b(?:mg|mmol|afforded|gave)\b)", line)
            section = category(line, hints, current) if heading or caption else current
            if section != current and not caption:
                current = section
                boundaries.append((m.start(), None, {}, current))
            if caption:
                key = line.split()[0].lower()
                box = caption_bbox(page, line, occurrences.get(key, 0))
                occurrences[key] = occurrences.get(key, 0)+1
                info = {"caption": caption[0], "bbox": box}
                if box:
                    info["image_sha256"] = crop_pdf(asset["path"], page, box, folder)
                boundaries.append((m.start(), "figure_table_windows", info, section))
            elif proc:
                boundaries.append((m.start(), "general_procedures", {"label": proc[1]}, current))
            else:
                enclosed = re.search(r"\(([1-9]\d*[a-z]{0,2})\)", line)
                label = enclosed or LABEL.match(line)
                if not label or not ACTION.search(text[m.start():m.end()+240]):
                    continue
                if not enclosed:
                    if UNITS.match(line) or re.match(r"^\d+\s*(?:%|[.,]\d)", line):
                        continue
                    # A numbered section or a page number is not a compound heading.
                    if re.fullmatch(r"\d+\.?", line) or (re.match(r"^\d+\.\s", line) and not ACTION.search(line)):
                        continue
                boundaries.append((m.start(), "scope_entries", {"label": label[1]}, current))
        for index, (start, kind, info, role) in enumerate(boundaries):
            if not kind:
                continue
            end = boundaries[index+1][0] if index+1 < len(boundaries) else len(text)
            raw = text[start:end]
            stop = CHARACTERIZATION.search(raw)
            if stop:
                end = start+stop.start()
                # Keep characterization locators but avoid sending long spectral peak lists.
                section = raw[stop.start():]
                hrms = re.search(r"\bHRMS\b", section, re.I)
                if hrms:
                    position = hrms.start()
                    excerpt = section[position:position+600]
                    info.update(characterization=excerpt, characterization_start=end+position,
                                characterization_end=end+position+len(excerpt))
            segment = text[start:end].rstrip()
            if not segment.strip():
                continue
            window = {**base, **info, "category": role, "kind": kind, "start": start,
                      "end": start+len(segment), "text": segment}
            result.append({**window, "window_sha256": digest(window)})
    return result


def discover(paper, root):
    windows = []
    for asset in paper["assets"]:
        parsed, _ = parse_pdf(asset["path"], root/"cache")
        windows.extend(slice_pages(parsed["pages"], asset, paper.get("section_hints", {}), root/"images"))
    return windows
