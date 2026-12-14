"""EditPredict annotations are derived candidates, separate from experimental truth."""
import json
import re

from rdkit import Chem, rdBase
from rdkit.Chem import Crippen, Descriptors, Lipinski, QED, rdMolDescriptors

from ..chemistry import check_structures, mapped_graph_difference

DESCRIPTORS = {"MolLogP": Crippen.MolLogP, "MolWt": Descriptors.MolWt,
               "TPSA": rdMolDescriptors.CalcTPSA, "HBD": Lipinski.NumHDonors,
               "HBA": Lipinski.NumHAcceptors, "NumRotatableBonds": Lipinski.NumRotatableBonds,
               "RingCount": Lipinski.RingCount, "QED": QED.qed}


def outcome(raw, target="unknown", performed=True):
    value = re.sub(r"\s+", "", raw or "").lower()
    percent = re.fullmatch(r"(<|≤|<=|>|≥|>=)?(\d+(?:\.\d+)?)%", value)
    relation = number = None
    if percent and float(percent[2]) <= 100:
        number = float(percent[2])
        relation = {None: "eq", "<": "lt", "<=": "le", "≤": "le", ">": "gt", ">=": "ge", "≥": "ge"}[percent[1]]
    exact = number if relation == "eq" else None
    negative = value in ("nd", "n.d.", "nr", "n.r.", "not_detected", "notdetected", "noreaction") or exact == 0
    positive = exact is not None and exact > 0
    contradiction = (negative and target == "detected") or (positive and target == "not_detected")
    if not performed or contradiction:
        target = "unknown"
    elif negative or positive:
        target = "detected" if positive else "not_detected"
    return {"target_status": target, "yield_literal": raw, "yield_percent": exact, "relation": relation,
            "bound_value": number, "is_positive": {"detected": True, "not_detected": False}.get(target),
            "outcome_conflict": contradiction}


def properties(substrate, product):
    def calculate(mol):
        return {key: float(fn(mol)) for key, fn in DESCRIPTORS.items()}

    a, b = calculate(substrate), calculate(product)
    tag = {"source": "rdkit_computed_project_inferred", "rdkit": rdBase.rdkitVersion}
    return {"substrate_properties": {**tag, **a}, "product_properties": {**tag, **b},
            "delta_properties": {**tag, **{k: b[k]-a[k] for k in a}}}


def classify(left, right, edits, conditions):
    def sizes(mol):
        return sorted(len(r) for r in mol.GetRingInfo().AtomRings())

    a, b = sizes(left), sizes(right)
    atoms = {x.GetAtomMapNum(): x.GetSymbol() for m in (left, right) for x in m.GetAtoms()}
    removed, added = [[atoms[i] for i in edits[k]] for k in ("removed_atom_maps", "introduced_atom_maps")]
    ring_added = [x.GetSymbol() for x in right.GetAtoms() if x.IsInRing() and x.GetAtomMapNum() in edits["introduced_atom_maps"]]
    if max(b, default=0) >= 12 and max(b) > max(a, default=0):
        return "macrocyclization", "macrocycle_formation"
    if len(removed) == len(added) == 1 and removed != added and ring_added:
        return "skeletal_editing", f"single_atom_swap_{removed[0]}_to_{added[0]}"
    if len(ring_added) == 1 and ring_added[0] in ("O", "N") and not removed:
        return "skeletal_editing", {"O": "oxygen_insertion", "N": "nitrogen_insertion"}[ring_added[0]]
    if len(a) == len(b) and a != b:
        return "skeletal_editing", "ring_expansion" if sum(b) > sum(a) else "ring_contraction"
    if set(added) & {"F", "Cl", "Br", "I"}:
        return "halogenation", "ch_halogenation" if not removed else "halogen_substitution"
    if "N" in added and (re.search(r"nitration|amination|nitro group", conditions, re.I)
                         or len(added) == 1 and not removed):
        return "amination_nitration", "nitration" if "nitrat" in conditions.lower() else "amination"
    oxygen_double = any(b["after"]["order"] == "double" and "O" in {atoms[i] for i in b["after"]["atom_maps"]}
                        for b in edits["changed_bonds"])
    if oxygen_double or re.search(r"oxidation|oxidant|oxidative", conditions, re.I):
        return "oxidation", "oxidation"
    if re.search(r"C[-–]H activation", conditions, re.I):
        return "ch_activation", "ch_activation"
    if a != b or re.search(r"skeletal editing|rearrangement", conditions, re.I):
        return "skeletal_editing", "other_rearrangement"
    return None, None


def annotate(substrate, product, mapped, conditions=""):
    unavailable = {"mapping": {"status": "unavailable"}, "net_edits": []}
    try:
        if not mapped:
            raise ValueError("missing_mapping")
        sides = mapped.split(">>")
        if len(sides) != 2:
            raise ValueError("invalid_reaction")
        structures = [{"species_id": k, "smiles": smi, "mapped_smiles": side}
                      for k, smi, side in zip(("substrate", "product"), (substrate, product), sides)]
        diagnostics = check_structures({"species": structures})
        if any(s["issues"] or not s["status"].startswith("parseable") for s in diagnostics["structure_reports"]):
            raise ValueError("mapped_plain_structure_mismatch")
        edits = mapped_graph_difference(mapped)
        left, right = map(Chem.MolFromSmiles, sides)
        maps = [atom.GetAtomMapNum() for atom in left.GetAtoms()]
        if not set(maps).intersection(atom.GetAtomMapNum() for atom in right.GetAtoms()):
            raise ValueError("no_conserved_atom")
        bonds = edits["broken_bonds"] + edits["formed_bonds"] + [b["before"] for b in edits["changed_bonds"]]
        center = set(edits["removed_atom_maps"]) | {i for bond in bonds for i in bond["atom_maps"]}
        if not center.intersection(maps):
            raise ValueError("no_substrate_center")
        # Mask order follows the actual exported canonical SMILES, not the mapper traversal.
        plain = Chem.Mol(left)
        for atom in plain.GetAtoms():
            atom.SetAtomMapNum(0)
        canonical = Chem.MolToSmiles(plain)
        order = json.loads(plain.GetProp("_smilesAtomOutputOrder"))
        index = {maps[i]: j for j, i in enumerate(i for i in order if plain.GetAtomWithIdx(i).GetAtomicNum() > 1)}
        mask = [int(n in center) for n in index]
        if not any(mask):
            raise ValueError("no_heavy_atom_center")
        primary, sub = classify(left, right, edits, conditions)
        product_mol = Chem.MolFromSmiles(product)
        return {"substrate_smiles": canonical, "product_smiles": Chem.MolToSmiles(product_mol),
                "mapped_reaction_smiles": mapped, "mapping": {"status": "proposed"},
                "editable_atom_mask": mask, "substrate_atom_maps": list(index), "net_edits": edits,
                "reaction_center_bonds": [{"atom_maps": b["atom_maps"],
                                           "substrate_indices": [index.get(n) for n in b["atom_maps"]]} for b in bonds],
                "primary_class": primary, "sub_class": sub, **properties(plain, product_mol)}
    except (ValueError, RuntimeError, AttributeError, TypeError) as exc:
        return {**unavailable, "mapping_error": str(exc)}
