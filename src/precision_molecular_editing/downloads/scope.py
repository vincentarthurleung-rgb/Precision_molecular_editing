"""Scope checks shared by acquisition and offline V2 manifest readers."""
import re

PERIPHERAL = "peripheral_molecular_editing"
SKELETAL = "molecular_skeletal_editing"
BONDS = {
    PERIPHERAL: ("C-H", "C-F", "C-Cl", "C-O", "C-N"),
    SKELETAL: ("C-O", "C-N", "C-C", "C-S"),
}

_BOND_DASH_RE = re.compile(r"[\u2010-\u2015\u2212\u2500\u2501\ufe58\ufe63\uff0d]+")


def _norm_bond_text(text: str) -> str:
    cleaned = _BOND_DASH_RE.sub("-", str(text or "")).lower()
    cleaned = re.sub(r"\s*-\s*", "-", cleaned)
    return cleaned.strip()


def _bond_matches(target: str, observed: str) -> bool:
    t = _norm_bond_text(target)
    o = _norm_bond_text(observed)
    if not t or not o:
        return False
    if t == o:
        return True
    return re.search(r"(?<![a-z0-9])" + re.escape(t) + r"(?![a-z0-9])", o) is not None


def is_peripheral_profile(profile):
    return (profile or {}).get("target_domain") == PERIPHERAL


def normalize_bonds(domain, edits):
    if domain not in BONDS:
        raise ValueError("请选择骨架编辑或外周精准编辑")
    allowed = {bond.lower(): bond for bond in BONDS[domain]}
    if not isinstance(edits, list) or not edits or any(_norm_bond_text(e) not in allowed for e in edits):
        raise ValueError("请至少选择一个当前编辑方向支持的目标键：" + "、".join(BONDS[domain]))
    return list(dict.fromkeys(allowed[_norm_bond_text(e)] for e in edits))


def target_match(result, profile):
    if not isinstance(result, dict):
        return False
    peripheral = is_peripheral_profile(profile)
    if (result.get("peripheral_editing_match" if peripheral else "skeletal_editing_match") != "exact"
            or result.get("skeletal_editing_match" if peripheral else "peripheral_editing_match") == "exact"):
        return False
    edits = profile.get("target_bond_edits") or []
    if "target_domain" in profile:
        try:
            edits = normalize_bonds(profile["target_domain"], edits)
        except ValueError:
            return False
    observed = result.get("bond_edit_types")
    return isinstance(observed, list) and any(_bond_matches(t, o) for t in edits for o in observed)


def needs_scope_review(report, profile):
    """Never promote legacy peripheral approvals based only on a skeletal verdict."""
    if not is_peripheral_profile(profile) or report.get("human_triage_override") is True:
        return False
    if report.get("status") not in ("pre_auto_approved", "eligible_for_extraction"):
        return False
    return not target_match(report.get("model"), profile)
