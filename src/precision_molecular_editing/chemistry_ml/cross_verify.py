"""Two independent graph readings; auxiliary chemistry can veto, never repair."""
import re
import math

from rdkit import Chem
from rdkit.Chem import rdMolDescriptors
from rdkit.Chem.Draw import rdMolDraw2D

# One attachment point per token. Do not expand text inside arbitrary element names.
ABBREVIATIONS = {"Ts": "S(=O)(=O)c1ccc(C)cc1", "Boc": "C(=O)OC(C)(C)C",
                 "Cbz": "C(=O)OCc1ccccc1", "OMs": "OS(=O)(=O)C",
                 "OTf": "OS(=O)(=O)C(F)(F)F", "TBS": "[Si](C)(C)C(C)(C)C"}


def canonical(raw, abbreviations=None):
    if not raw or not isinstance(raw, str) or re.search(r"\s|\.", raw) or len(raw) > 2000:
        raise ValueError("expected one molecular graph")
    table = {**ABBREVIATIONS, **(abbreviations or {})}
    fragments = []

    def marker(match):
        key = match[1] or match[2]
        fragments.append(key)
        return f"[{len(fragments)}*]"

    pattern = "|".join(map(re.escape, sorted(table, key=len, reverse=True)))
    marked = re.sub(rf"\[({pattern})\]|({pattern})", marker, raw)
    if "*" in raw:
        raise ValueError("unresolved wildcard")
    mol = Chem.MolFromSmiles(marked)
    if mol is None:
        raise ValueError("invalid SMILES")
    for i, key in enumerate(fragments, 1):
        atom = next(a for a in mol.GetAtoms() if a.GetAtomicNum() == 0 and a.GetIsotope() == i)
        fragment = Chem.MolFromSmiles(table[key])
        if atom.GetDegree() != 1 or not fragment or atom.GetBonds()[0].GetBondType() != Chem.BondType.SINGLE:
            raise ValueError("ambiguous abbreviation")
        expanded = Chem.RWMol(Chem.CombineMols(mol, fragment))
        expanded.AddBond(atom.GetNeighbors()[0].GetIdx(), mol.GetNumAtoms(), Chem.BondType.SINGLE)
        expanded.RemoveAtom(atom.GetIdx())
        mol = expanded.GetMol()
        Chem.SanitizeMol(mol)
    if not mol.GetNumHeavyAtoms() or any(a.GetAtomicNum() == 0 for a in mol.GetAtoms()):
        raise ValueError("unknown atom")
    for atom in mol.GetAtoms():
        atom.SetAtomMapNum(0)
    return {"smiles": Chem.MolToSmiles(mol), "connectivity": Chem.MolToSmiles(mol, isomericSmiles=False),
            "formula": rdMolDescriptors.CalcMolFormula(mol), "mass": rdMolDescriptors.CalcExactMolWt(mol)}


def cross_verify(ocsr, vision, *, formula=None, exact_mass=None, hrms=None, abbreviations=None):
    result = {"status": "structure_conflict", "ocsr": ocsr, "vision": vision,
              "formula": formula, "exact_mass": exact_mass, "hrms": hrms}
    try:
        for role, raw in (("a", ocsr), ("b", vision)):
            result[role] = canonical(raw, abbreviations)
            if formula and result[role]["formula"] != formula:
                return {**result, "reason": "formula_mismatch"}
            if hrms:
                ion = {"+H": "[H+]", "+Na": "[Na+]", "-H": "[H+]"}[hrms["adduct"]]
                mass = rdMolDescriptors.CalcExactMolWt(Chem.MolFromSmiles(ion))
                predicted = result[role]["mass"] + (-mass if hrms["adduct"] == "-H" else mass)
                if not math.isclose(predicted, hrms["mz"], rel_tol=5e-6):
                    return {**result, "reason": "hrms_mismatch"}
            if exact_mass is not None and not math.isclose(result[role]["mass"], float(exact_mass), rel_tol=5e-6):
                return {**result, "reason": "neutral_mass_mismatch"}
    except (ValueError, RuntimeError, StopIteration):
        return {**result, "reason": "invalid_graph"}
    a, b = result["a"], result["b"]
    if a["smiles"] == b["smiles"]:
        return {**result, "status": "cross_verified_exact", "smiles": a["smiles"]}
    if a["connectivity"] == b["connectivity"] and a["formula"] == b["formula"]:
        return {**result, "status": "cross_verified_connectivity_only", "stereo_status": "pending"}
    return {**result, "reason": "graph_mismatch"}


def svg(raw, abbreviations=None):
    try:
        mol = Chem.MolFromSmiles(canonical(raw, abbreviations)["smiles"])
        drawer = rdMolDraw2D.MolDraw2DSVG(330, 240)
        drawer.DrawMolecule(mol)
        drawer.FinishDrawing()
        return drawer.GetDrawingText()
    except (ValueError, RuntimeError, StopIteration):
        return '<svg xmlns="http://www.w3.org/2000/svg" width="330" height="240"><text x="80" y="120">Invalid SMILES</text></svg>'
