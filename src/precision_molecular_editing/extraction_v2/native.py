"""Compile draft literature records; a hypothetical failed target is never an observation."""
from ..fresh_native import claim, quantity
from ..sources import digest


def compile_record(row, fact):
    evidence = []
    for i, w in enumerate(row["provenance"]):
        evidence.append({"evidence_id": f"ev{i}", "source_type": "publication" if w["role"] == "paper" else "supporting_information",
                         "source": row["paper_doi"] or w["asset_sha256"],
                         "locator": f"PDF p. {w['page']}, chars {w['start']}:{w['end']}, SHA256 {w['window_sha256']}",
                         "evidence_type": "other", "verification": "unverified"})
    ids = [e["evidence_id"] for e in evidence]
    experiment = ["ev0"]
    post = claim(experiment, availability="post_experiment")
    inferred = claim(ids, "project_inferred", "post_experiment")
    species, inputs = [], []
    # A modeled target for a negative example stays only in the prediction extension.
    mapped = row["mapping"]["status"] == "proposed" and row["is_positive"] is True
    sides = row["mapped_reaction_smiles"].split(">>") if mapped else [None, None]
    for i, key in enumerate(("substrate", "product")):
        smi = row.get(key+"_smiles")
        species.append({"species_id": key, "name": fact[key], "structure_status": "known" if smi else "unresolved",
                        "smiles": smi, "mapped_smiles": sides[i], "claim": inferred if smi else claim(experiment)})
    inputs.append({"input_id": "in_substrate", "species_id": "substrate", "roles": ["substrate"],
                   "amounts": [], "claim": claim(experiment)})
    units = {"mg": "mass", "mmol": "moles", "mL": "volume", "equiv": "equivalents", "mol%": "loading"}
    for i, material in enumerate(fact["materials"]):
        if material["role"] == "substrate":
            if material["name"] != fact["substrate"]:
                continue
            participant = inputs[0]
        else:
            sid = f"material{i}"
            species.append({"species_id": sid, "name": material["name"], "structure_status": "unresolved",
                            "smiles": None, "mapped_smiles": None, "claim": claim(experiment)})
            participant = {"input_id": "in_"+sid, "species_id": sid, "roles": [material["role"]],
                           "amounts": [], "claim": claim(experiment)}
            inputs.append(participant)
        unit = material["unit"]
        if unit and material["value"] is not None:
            participant["amounts"].append({"kind": units[unit], "quantity": quantity(material["value"], unit, experiment),
                                           "relative_to_input_id": "in_substrate" if unit in ("equiv", "mol%") else None})
    measurements = []
    if not row["outcome_conflict"] and row["bound_value"] is not None and fact["performed"]:
        q = quantity(row["bound_value"], "%", experiment, availability="post_experiment")
        q["relation"] = row["relation"]
        measurements.append({"measurement_id": "yield", "kind": "yield", "quantity": q,
                             "basis_input_id": "in_substrate", "basis": fact["basis"], "scope": "single_product",
                             "species_ids": ["product"], "analysis": fact["yield_literal"]})
    mapping = {"status": "unavailable", "reaction_smiles": None, "input_species_ids": [], "product_species_ids": [],
               "missing_reason": "Target not observed or no verified complete mapping.", "claim": claim([], "unknown", "unknown")}
    edits = []
    if mapped:
        mapping = {"status": "proposed", "reaction_smiles": row["mapped_reaction_smiles"], "input_species_ids": ["substrate"],
                   "product_species_ids": ["product"], "missing_reason": None, "claim": inferred}
        edits = [{"edit_id": "edit1", "substrate_species_ids": ["substrate"], "product_species_ids": ["product"],
                  "atom_property_changes": [], "claim": inferred,
                  **{k: v for k, v in row["net_edits"].items() if k not in ("status", "claim_kind")}}]
    return {"schema_version": "3.0.0", "record_type": "reaction_instance", "origin": "literature",
            "reaction_id": row["reaction_id"], "curation_status": "draft",
            "relationships": {"method_ids": [], "route_id": None, "replicate_of": None, "substrate_group_id": None},
            "species": species, "inputs": inputs, "operations": [
                {"operation_id": "experiment", "sequence": 1, "kind": "other",
                 "input_ids": [x["input_id"] for x in inputs], "parameters": [],
                 "note": row["conditions"], "claim": claim(ids)}] if row["conditions"] else [],
            "outcome": {"experiment_status": "performed" if fact["performed"] else "unclear",
                        "target_status": row["target_status"], "target_species_ids": ["product"],
                        "observed": [{"species_id": "product", "role": "target", "claim": post}] if row["is_positive"] else [],
                        "findings": [], "measurements": measurements, "claim": post},
            "mapping": mapping, "net_edits": edits, "mechanism": {"status": "unannotated", "pathways": []},
            "assets": [], "evidence": evidence,
            "extensions": {"extraction": {"experiment_class": "editing" if row["category"] == "core_skeletal_editing" else row["category"],
                           "task_masks": {"yield": False, "site": False,
                           "mechanism_auxiliary": False, "method_recommendation": False}},
                           "editpredict": {"human_verified": False, "annotation_sha256": digest(row),
                                           "yield_literal": fact["yield_literal"], "fact": fact, "provenance": row["provenance"]}}}
