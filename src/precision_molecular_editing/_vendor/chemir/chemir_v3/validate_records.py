"""Validate ChemIR v3 JSON/JSONL shape and cross references; no chemistry inference."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from jsonschema import Draft202012Validator

HERE = Path(__file__).resolve().parent
SCHEMA = json.loads((HERE / "reaction.schema.json").read_text(encoding="utf-8"))
Draft202012Validator.check_schema(SCHEMA)
VALIDATOR = Draft202012Validator(SCHEMA)


def walk(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from walk(child)
    elif isinstance(value, list):
        for child in value:
            yield from walk(child)


def validate_record(record, *, training=False):
    errors = [f"{'/'.join(map(str, e.absolute_path)) or '/'}: {e.message}"
              for e in VALIDATOR.iter_errors(record)]
    if errors:
        return errors

    def index(items, key, context):
        result = {}
        for item in items:
            if item[key] in result:
                errors.append(f"{context}: duplicate {key} {item[key]}")
            result[item[key]] = item
        return result

    species = index(record["species"], "species_id", "species")
    inputs = index(record["inputs"], "input_id", "inputs")
    operations = index(record["operations"], "operation_id", "operations")
    evidence = index(record["evidence"], "evidence_id", "evidence")
    for item in species.values():
        if item.get("structure_id") is not None and item["structure_status"] != "known":
            errors.append("unresolved species cannot have a computed structure_id")
        naming = item.get("naming")
        if naming:
            for original in naming["original_names"]:
                refs = [evidence.get(ref) for ref in original["evidence_ids"]]
                if any(ref and ref["source_type"] not in {"publication", "supporting_information", "lab_record", "synthetic_fixture"} for ref in refs):
                    errors.append("original_names must reference the original publication/SI/lab source, not curator aliases")
    index(record["outcome"]["measurements"], "measurement_id", "measurements")
    index(record["net_edits"], "edit_id", "net_edits")
    index(record["mechanism"]["pathways"], "pathway_id", "pathways")

    for obj in walk(record):
        for key in ("species_id", "actor_species_ids", "input_species_ids", "output_species_ids", "product_species_ids", "substrate_species_ids", "target_species_ids", "species_ids"):
            if key in obj:
                values = [obj[key]] if key == "species_id" else obj[key]
                for ref in values:
                    if ref not in species:
                        errors.append(f"{key}: unknown species {ref}")
        for key in ("relative_to_input_id", "basis_input_id", "input_ids"):
            if key in obj:
                refs = obj[key] if isinstance(obj[key], list) else [obj[key]]
                for ref in refs:
                    if ref is not None and ref not in inputs:
                        errors.append(f"{key}: unknown input {ref}")
        for ref in obj.get("evidence_ids", []):
            if ref not in evidence:
                errors.append(f"unknown evidence {ref}")
        if "availability" in obj and "evidence_ids" in obj:
            supports = [evidence[r] for r in obj["evidence_ids"] if r in evidence]
            if obj["kind"] == "observed" and any(e["source_type"] in {"project_note", "computation", "chemical_database"} for e in supports):
                errors.append("observed claim cannot use a project note/computation as experimental observation")
        if "actor_sites" in obj:
            for site in obj["actor_sites"]:
                if site["species_id"] not in obj["actor_species_ids"]:
                    errors.append("actor_sites must belong to actor_species_ids")
            if not obj["actor_species_ids"]:
                errors.append("interaction needs an actor species; use an unresolved species if identity is unknown")

    experiment_class = record.get("extensions", {}).get("extraction", {}).get("experiment_class")
    if experiment_class == "editing" and not any("substrate" in item["roles"] for item in record["inputs"]):
        errors.append("editing experiment inputs: at least one substrate is required")
    sequences = [item["sequence"] for item in record["operations"]]
    if len(sequences) != len(set(sequences)):
        errors.append("operations: sequence values must be unique")
    for item in record["inputs"]:
        for amount in item["amounts"]:
            q = amount["quantity"]
            if q["value"] is not None and q["value"] < 0:
                errors.append("input amounts must be non-negative")
            if amount["kind"] in {"equivalents", "loading"} and q["status"] == "known" and amount["relative_to_input_id"] is None:
                errors.append("known equivalents/loading requires relative_to_input_id")

    outcome = record["outcome"]
    observed_ids = {item["species_id"] for item in outcome["observed"]}
    target_observed = {item["species_id"] for item in outcome["observed"] if item["role"] == "target"}
    targets = set(outcome["target_species_ids"])
    if outcome["target_status"] == "detected" and (not target_observed or not target_observed <= targets):
        errors.append("detected target must be present in observed and target_species_ids")
    if outcome["target_status"] == "not_detected" and targets & observed_ids:
        errors.append("not_detected target cannot also be observed")
    if outcome["target_status"] in {"detected", "not_detected"} and outcome["experiment_status"] != "performed":
        errors.append("detected/not_detected requires a performed experiment")
    for m in outcome["measurements"]:
        unobserved = set(m["species_ids"]) - observed_ids
        if unobserved:
            q = m["quantity"]
            nondetection_measurement = (
                outcome["target_status"] == "not_detected" and unobserved <= targets
                and (m["kind"] == "detection_limit" or (
                    m["kind"] == "yield" and q["status"] == "known"
                    and (q["relation"] in {"lt", "le"} or q["value"] == 0)
                ))
            )
            # A reported upper bound does not, by itself, establish nondetection.
            uncertain_upper_bound = (
                outcome["target_status"] == "unknown" and unobserved <= targets
                and m["kind"] == "yield" and q["status"] == "known"
                and q["relation"] in {"lt", "le"}
            )
            if not (nondetection_measurement or uncertain_upper_bound):
                errors.append("unobserved species require an explicit upper bound or a reported zero/nondetection")
        if m["scope"] == "combined_products" and len(m["species_ids"]) < 2:
            errors.append("combined_products requires at least two species")
        if m["scope"] == "single_product" and len(m["species_ids"]) != 1:
            errors.append("single_product requires exactly one species")
        q = m["quantity"]
        if m["kind"] in {"yield", "conversion", "recovery", "purity", "ee"} and q["status"] == "known":
            if q["unit"] != "%" or not (-100 if m["kind"] == "ee" else 0) <= q["value"] <= 100:
                errors.append(f"{m['kind']} must use percent with a valid range")
        if m["kind"] == "yield" and q["status"] == "known" and m["basis_input_id"] is None:
            errors.append("known yield requires basis_input_id")

    mapping = record["mapping"]
    input_species = {item["species_id"] for item in record["inputs"]}
    if not set(mapping["input_species_ids"]) <= input_species:
        errors.append("mapping inputs must reference actually charged species")
    if not set(mapping["product_species_ids"]) <= observed_ids:
        errors.append("mapping products must reference observed species, not merely desired products")
    if record["net_edits"] and mapping["status"] == "unavailable":
        errors.append("net_edits require an available reaction mapping")
    for edit in record["net_edits"]:
        if not set(edit["substrate_species_ids"]) <= {i["species_id"] for i in record["inputs"] if "substrate" in i["roles"]}:
            errors.append("net edit substrate must have substrate input role")
        if not set(edit["substrate_species_ids"]) <= set(mapping["input_species_ids"]) or not set(edit["product_species_ids"]) <= set(mapping["product_species_ids"]):
            errors.append("net edit scope must be covered by mapping")
        for change in edit["changed_bonds"]:
            if set(change["before"]["atom_maps"]) != set(change["after"]["atom_maps"]):
                errors.append("changed_bonds must keep the same endpoints")

    mechanism = record["mechanism"]
    if (mechanism["status"] == "unannotated") != (not mechanism["pathways"]):
        errors.append("unannotated mechanism must have no pathways; partial/annotated needs pathways")
    for path in mechanism["pathways"]:
        steps = index(path["steps"], "step_id", path["pathway_id"])
        if not path["entry_step_ids"]:
            errors.append("pathway needs an entry step")
        for ref in path["entry_step_ids"]:
            if ref not in steps:
                errors.append(f"unknown entry step {ref}")
        for step in steps.values():
            context_species = set(step["input_species_ids"] + step["output_species_ids"])
            for interaction in step["interactions"]:
                references = set(interaction["actor_species_ids"])
                references.update(site["species_id"] for site in interaction["actor_sites"] + interaction["target_sites"])
                if not references <= context_species:
                    errors.append("interaction species must belong to its step inputs/outputs")
            for ref in step["next_step_ids"]:
                if ref not in steps:
                    errors.append(f"unknown next step {ref}")
            for ref in step["operation_ids"]:
                if ref not in operations:
                    errors.append(f"unknown operation {ref}")
        reachable, pending = set(), list(path["entry_step_ids"])
        while pending:
            ref = pending.pop()
            if ref in steps and ref not in reachable:
                reachable.add(ref)
                pending.extend(steps[ref]["next_step_ids"])
        if set(steps) - reachable:
            errors.append("pathway contains steps unreachable from entry points")

    if record["origin"] != "schema_fixture" and any(e["source_type"] == "synthetic_fixture" or e["verification"] == "synthetic" for e in evidence.values()):
        errors.append("synthetic evidence cannot enter a literature/lab record")
    if training:
        if record["origin"] == "schema_fixture":
            errors.append("schema fixtures are never training examples")
        if record["curation_status"] != "reviewed":
            errors.append("training requires reviewed curation status")
        if outcome["experiment_status"] != "performed":
            errors.append("training requires a performed experiment")
        if any(e["verification"] != "checked_against_source" for e in evidence.values()):
            errors.append("training requires checked evidence; task-specific label masks are still required")
        for item in record["inputs"]:
            sp = species.get(item["species_id"])
            if sp and (not sp.get("naming") or (sp["structure_status"] == "known" and sp.get("structure_id") is None)):
                errors.append("training requires input naming metadata and a structure_id for known input structures")
    return errors


def load_records(path):
    text = Path(path).read_text(encoding="utf-8-sig")
    if Path(path).suffix == ".jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    value = json.loads(text)
    return value if isinstance(value, list) else [value]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("paths", nargs="+")
    parser.add_argument("--training", action="store_true", help="Apply additional real-data admission checks, not proof of training suitability")
    args = parser.parse_args()
    total = failed = 0
    seen = set()
    for path in args.paths:
        for record in load_records(path):
            total += 1
            errors = validate_record(record, training=args.training)
            key = record.get("reaction_id")
            if key in seen:
                errors.append(f"duplicate reaction_id across records: {key}")
            seen.add(key)
            if errors:
                failed += 1
                print(f"FAIL {key}: " + " | ".join(errors))
    print(f"Validated {total} record(s); {failed} failed. Chemistry and source truth require separate checks.")
    raise SystemExit(1 if failed else 0)


if __name__ == "__main__":
    main()
