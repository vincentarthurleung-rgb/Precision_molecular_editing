import json
from io import BytesIO
import os
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image
import pytest

from precision_molecular_editing.chemistry_ml.annotate import annotate, outcome
from precision_molecular_editing.chemistry_ml.cross_verify import cross_verify
from precision_molecular_editing.chemistry_ml.ocsr import LoopbackML
from precision_molecular_editing.downloads import web
from precision_molecular_editing.downloads.config import DEFAULTS
from precision_molecular_editing.export_editpredict import split_groups, admission
from precision_molecular_editing.extraction_v2 import layout, pipeline, nodes
from precision_molecular_editing.upstream import ChemIR

MAPPED = "[OH:3][CH2:2][CH3:1]>>[CH3:1][CH:2]=[O:3]"


def fixture(folder, monkeypatch, literal="82%"):
    folder.mkdir(exist_ok=True, parents=True)
    pdf = folder/"paper.pdf"
    pdf.write_bytes(b"synthetic test source")
    target = folder/"eligible-manifest.json"
    report = {"status": "eligible_for_extraction", "asset_hashes": {"a": layout.sha(pdf)}}
    asset = {"id": "a", "role": "paper", "path": str(pdf), "sha256": layout.sha(pdf),
             "data": {"content_type": "application/pdf", "identity": {"status": "verified"}}}
    paper = {"id": "p", "assets": [asset], "data": {"triage": report, "doi": "10.1234/example"},
             "triage_report": report, "section_hints": {}}
    target.write_text(json.dumps({"schema": "pme.acquisition.v1", "papers": [paper],
                                  "triage_report": {"profile": {"enabled": True}}}))
    quote = f"Following General Procedure A, 1a (1 mmol) afforded 2a in {literal} yield."
    page = {"page": 3, "width": 600, "height": 800,
            "text": "Substrate Scope\nGeneral Procedure A\nStirred overnight.\n2a: "+quote+
                    "\n1H NMR (400 MHz)\nScheme 1. Structures\nScheme 2. Structures",
            "words": [{"text": "Scheme", "bbox": [25, 650, 70, 665]}]}
    monkeypatch.setattr(layout, "parse_pdf", lambda *a: ({"pages": [page]}, False))

    def crop(path, page, box, images):
        assert box[1] < 650 < box[3] <= 800
        images.mkdir(exist_ok=True)
        img = Image.new("RGB", (120, 60), "white")
        img.paste("black", (0, 0, 60, 60))
        tmp = images/"drawing.png"
        img.save(tmp)
        key = layout.sha(tmp)
        tmp.replace(images/(key+".png"))
        return key

    monkeypatch.setattr(layout, "crop_pdf", crop)
    fact = dict(substrate="1a", product="2a", performed=True, yield_literal=literal, target_status="unknown",
                basis="unknown", conditions=[], materials=[dict(name="1a", role="substrate", value=1, unit="mmol")],
                observed_properties=[], evidence_quote=quote, protocol="General Procedure A", core_reference=None,
                product_formula=None, neutral_exact_mass=None)
    return {"manifest": str(target), "drug_edit_kg": True}, folder/"extraction_v2", fact


class Model:
    def __init__(self, fact):
        self.fact = fact
        self.calls = []

    def request(self, node):
        self.calls.append(node["stage"])
        return {"protocol_node": {"conditions": ["Stirred overnight."]},
                "experiment_node": {"experiments": [self.fact]},
                "structure_node": {"molecules": [{"label": "1a", "bbox": [0, 0, 500, 1000], "smiles": "CCO"},
                                                {"label": "2a", "bbox": [500, 0, 1000, 1000], "smiles": "CC=O"}]}}[node["stage"]]

    def stats(self):
        return {"calls": len(self.calls)}


class Engine:
    def __init__(self, conflict=False):
        self.conflict = conflict
        self.calls = []

    def recognize(self, images):
        return [{"raw_smiles": ("COC" if self.conflict else "CCO") if Image.open(BytesIO(data)).getpixel((0, 0))[0] == 0
                else "CC=O", "confidence": .95, "atoms": []} for data in images]

    def map_reactions(self, reactions):
        self.calls.extend(reactions)
        return [MAPPED]*len(reactions)


def test_layout_and_integrity(tmp_path, monkeypatch):
    cfg, root, fact = fixture(tmp_path, monkeypatch)
    assert pipeline.run(cfg, "v2-dry-run")["model_calls"] == 0
    proc, exp, fig, again = json.loads((root/"layout.json").read_text())["p"]
    assert proc["kind"] == "general_procedures" and exp["kind"] == "scope_entries"
    assert "NMR" not in exp["text"] and exp["category"] == "core_skeletal_editing"
    assert fig["page"] == 3 and fig["image_sha256"] == again["image_sha256"]
    pages = [{"page": i+1, "text": t} for i, t in enumerate(
        ["Contents\nNMR spectra .... 3", "Precursor preparation\n1a: gave 15%\n15 hours, purification gave 8 mg.", "Copies of 1H and 13C NMR", "2a: gave 10%"])]
    items = layout.slice_pages(pages, {"role": "si", "sha256": "s"}, {}, tmp_path)
    assert items[0]["category"] == "precursor_preparation" and len(items) == 3
    assert [i["page"] for i in items if i["kind"] == "spectral_appendix_excluded"] == [3, 4]
    (tmp_path/"paper.pdf").write_bytes(b"changed")
    with pytest.raises(ValueError, match="SHA256"):
        pipeline.run(cfg, "v2-dry-run")


def test_arbitration():
    assert cross_verify("Cc1cccc(C)c1", "Cc1ccccc1C")["status"] == "structure_conflict"
    assert cross_verify("C[C@H](O)F", "C[C@@H](O)F")["stereo_status"] == "pending"
    assert cross_verify("OC", "CO", formula="C2H6O")["reason"] == "formula_mismatch"
    assert cross_verify("OC", "CO", exact_mass=45)["reason"] == "neutral_mass_mismatch"
    assert cross_verify("N[Boc]", "NC(=O)OC(C)(C)C")["status"] == "cross_verified_exact"
    assert cross_verify("C*", "C")["status"] == "structure_conflict"
    with pytest.raises(ValueError):
        LoopbackML("http://127.0.0.1@example.org:8080")


def test_mask_and_outcomes():
    row = annotate("CCO", "CC=O", MAPPED, "oxidation")
    assert row["editable_atom_mask"] == [0, 1, 1]
    assert row["primary_class"] == "oxidation" and row["delta_properties"]["MolWt"] < 0
    for bad in (MAPPED.replace("[O:3]", "O"), MAPPED.replace("[O:3]", "[O:2]"),
                MAPPED.replace("[O:3]", "[O:1]").replace("[CH3:1][CH:2]", "[CH3:3][CH:2]")):
        invalid = annotate("CCO", "CC=O", bad)
        assert invalid["net_edits"] == [] and "editable_atom_mask" not in invalid
        assert invalid["mapping"]["status"] == "unavailable"
    assert outcome("<5%")["is_positive"] is None and outcome("trace")["yield_percent"] is None
    assert outcome("ND")["is_positive"] is False and outcome("ND")["yield_percent"] is None
    assert outcome("0%")["is_positive"] is False and outcome("2%", performed=False)["is_positive"] is None


@pytest.mark.parametrize(("literal", "positive"), [("82%", True), ("ND", False), ("0%", False), ("<5%", None), ("trace", None)])
def test_export(tmp_path, monkeypatch, literal, positive):
    cfg, root, fact = fixture(tmp_path, monkeypatch, literal)
    engine, model = Engine(), Model(fact)
    assert pipeline.run(cfg, "v2-run", model=model, ocr=engine, mapper=engine)["mapped"] == 1
    assert len(model.calls) == 3 and engine.calls == ["CCO>>CC=O"]
    assert pipeline.run(cfg, "v2-export")["records"] == 1
    record = json.loads((root/"chemir.jsonl").read_text())
    assert not ChemIR().validate(record)
    row = json.loads((root/"annotations.jsonl").read_text())
    assert row["is_positive"] is positive and row["yield_literal"] == literal
    assert row["conditions"] == "Stirred overnight."
    assert admission(dict(row, category="precursor_preparation"), "cross-verified") == "non_core"
    # Default export (and legacy empty list without explicit opt-out) blocks non-skeletal oxidation reactions (CCO>>CC=O).
    assert pipeline.run(cfg, "v2-export-dataset")["samples"] == 0
    cfg["allowed_primary_classes"] = []
    assert pipeline.run(cfg, "v2-export-dataset")["samples"] == 0
    cfg["allowed_primary_classes_unfiltered"] = True
    assert pipeline.run(cfg, "v2-export-dataset")["samples"] == int(positive is not None)
    assert pipeline.run(cfg, "v2-export-dataset", "human-reviewed")["samples"] == 0
    if positive is None:
        return
    fast = json.loads((root/"cross-verified/editpredict_dataset.jsonl").read_text())
    assert fast["authority_tier"] == "cross_verified_no_human_review" and not fast["human_verified"]
    assert (root/"cross-verified/drug_edit_kg_export/edges.csv").exists()
    ext = record["extensions"]["editpredict"]
    record["curation_status"] = "reviewed"
    ext.update(human_verified=True, reviewed_annotation_sha256=ext["annotation_sha256"])
    cfg["reviewed_records"] = root/"external.jsonl"
    cfg["reviewed_records"].write_text(json.dumps(record))
    assert pipeline.run(cfg, "v2-export-dataset", "human-reviewed")["samples"] == 1
    assert json.loads((root/"human-reviewed/editpredict_dataset.jsonl").read_text())["authority_tier"] == "human_reviewed"
    (root/"annotations.jsonl").write_text(json.dumps(dict(row, is_positive=not positive)))
    with pytest.raises(ValueError):
        pipeline.run(cfg, "v2-export-dataset")


def test_conflict_panel(tmp_path, monkeypatch):
    monkeypatch.setattr(web, "load", lambda p: {**DEFAULTS, "root": str(tmp_path), "env_file": str(tmp_path/"none")})
    app = web.create_app(tmp_path/"cfg")
    jid = app.state.service.create(inputs=["10.1234/example"])
    cfg, root, fact = fixture(tmp_path/"jobs"/jid, monkeypatch)
    cfg["allowed_primary_classes"] = []
    cfg["allowed_primary_classes_unfiltered"] = True
    engine = Engine(True)
    monkeypatch.setattr(pipeline, "backend", lambda c: engine)
    assert pipeline.run(cfg, "v2-run", model=Model(fact))["conflicts"] == 1
    assert not engine.calls and pipeline.run(cfg, "v2-export-dataset")["samples"] == 0
    with TestClient(app) as client:
        item, = client.get("/api/v2/conflicts").json()
        base = f"/api/v2/conflicts/{jid}/{item['conflict_id']}/"
        assert client.get(base+"png").content.startswith(b"\x89PNG")
        assert all("<svg" in client.get(base+key).text for key in ("ocsr", "vision"))
        assert client.post(base+"resolve", json={"action": "manual", "smiles": "*"}).status_code == 400
        assert client.post(base+"resolve", json={"action": "vision"}).json()["mapped"] == 1
        assert client.get("/api/v2/conflicts").json() == []
        assert client.post(base+"resolve", json={"action": "exclude"}).status_code == 400
    assert len(json.loads((root/"state.json").read_text())["audit"]) == 1
    assert json.loads((root/"cross-verified/editpredict_dataset.jsonl").read_text())["structure_status"] == "human_resolved"


def test_scaffold_and_doi_transitive():
    data = [("ONE", "Cc1ccccc1"), ("one", "C1CCCCC1"), ("two", "NC1CCCCC1"), ("three", "Oc1ccccc1")]
    rows = [{"sample_id": str(i), "paper_doi": d, "substrate_smiles": s} for i, (d, s) in enumerate(data)]
    rows += [{"sample_id": str(i), "paper_doi": str(i), "substrate_smiles": "C1"+"C"*i+"1"} for i in range(6, 16)]
    split_groups(rows)
    assert len({r["split"] for r in rows[:4]}) == 1
    assert {r["split"] for r in rows} == {"train", "val", "test"}


def test_ledger_resume_and_image_routing(tmp_path, monkeypatch):
    from precision_molecular_editing.extraction_v2 import runner
    from precision_molecular_editing import incremental_model

    cfg, root, fact = fixture(tmp_path, monkeypatch)
    engine, model = Engine(), Model(fact)
    cfg["model"] = dict(enabled=True, max_calls=2, max_total_tokens=90000, vision_model="fixture",
                        vision_endpoint="http://127.0.0.1:8044/v1/chat/completions")

    class TextClient:
        def extract_json_result(self, messages, **kwargs):
            assert isinstance(messages[1]["content"], str)
            stage = "protocol_node" if "procedure/conditions" in messages[0]["content"] else "experiment_node"
            return runner.JSONExtractionResult(model.request({"stage": stage}), "", usage={"total_tokens": 100})

    def vision(self, messages, **kwargs):
        assert messages[1]["content"][-1]["image_url"]["url"].startswith("data:image/png;base64,")
        return runner.JSONExtractionResult(model.request({"stage": "structure_node"}), "", usage={"total_tokens": 500})

    for module in (runner, incremental_model):
        monkeypatch.setattr(module, "build_json_client_from_config", lambda *a, **kw: TextClient())
    monkeypatch.setattr(runner.VisionClient, "extract_json_result", vision)
    with pytest.raises(ValueError, match="budget_stop"):
        pipeline.run(cfg, "v2-run", ocr=engine, mapper=engine)
    cfg["model"]["max_calls"] = 3
    pipeline.run(cfg, "v2-run", ocr=engine, mapper=engine)
    usage = pipeline.run(cfg, "v2-run", ocr=engine, mapper=engine)["usage"]
    assert usage["cache_hits_this_invocation"] == 3 and len(model.calls) == 3
    assert usage["provider_reported_usage"]["total_tokens"] == 700


def test_bond_mask_and_subclass():
    row = annotate("C1CC1", "C1COC1", "[CH2:1]1[CH2:2][CH2:3]1>>[CH2:1]1[CH2:2][O:4][CH2:3]1")
    assert sum(row["editable_atom_mask"]) == 2
    assert row["sub_class"] == "oxygen_insertion"
    assert row["net_edits"]["introduced_atom_maps"] == [4] and len(row["reaction_center_bonds"]) == 3


def test_literal_and_hrms_safeguards(tmp_path, monkeypatch):
    cfg, root, fact = fixture(tmp_path, monkeypatch, "<5%")
    window = {"text": fact["evidence_quote"]}
    assert nodes.check_fact(fact, window)
    assert not nodes.check_fact(dict(fact, yield_literal="5%"), window)
    assert nodes.supported_target(dict(fact, target_status="not_detected")) == "unknown"
    adduct = nodes.hrms("HRMS [M+H]+: 47.0491, found: 47.0491.")
    assert adduct and cross_verify("CCO", "OCC", hrms=adduct)["status"] == "cross_verified_exact"
    assert cross_verify("CCO", "CCO", hrms={**adduct, "mz": 48.0})["reason"] == "hrms_mismatch"


def test_structure_conflict_and_stereo_never_mapped(tmp_path, monkeypatch):
    cfg, root, fact = fixture(tmp_path, monkeypatch)
    engine = Engine()
    for a, b in [("Cc1cccc(C)c1", "Cc1ccccc1C"), ("C[C@H](O)F", "C[C@@H](O)F")]:
        class DifferentReadings(Model):
            def request(self, node):
                result = super().request(node)
                if "molecules" in result:
                    result["molecules"][0]["smiles"] = b
                return result

        class ReadFirst(Engine):
            def recognize(self, images):
                return [{**r, "raw_smiles": a if r["raw_smiles"] == "CCO" else "CC=O"}
                        for r in super().recognize(images)]

        result = pipeline.run(cfg, "v2-run", model=DifferentReadings(fact), ocr=ReadFirst(), mapper=engine)
        assert result["mapped"] == 0 and not engine.calls
        assert pipeline.run(cfg, "v2-export-dataset")["samples"] == 0
        assert result["conflicts"] == int("@" not in a)


@pytest.mark.skipif(not os.getenv("PME_TEST_MOLSCRIBE_CHECKPOINT"), reason="未指定真实 MolScribe 测试权重")
def test_optional_real_models():
    pytest.importorskip("torch")
    pytest.importorskip("molscribe")
    pytest.importorskip("rxnmapper")
    from rdkit import Chem
    from rdkit.Chem import Draw
    from precision_molecular_editing.chemistry_ml.ocsr import LocalML

    checkpoint = Path(os.environ["PME_TEST_MOLSCRIBE_CHECKPOINT"])
    engine = LocalML(checkpoint)
    engine.preflight()
    buf = BytesIO()
    Draw.MolToImage(Chem.MolFromSmiles("Cc1ccccc1O")).save(buf, "PNG")
    assert engine.recognize([buf.getvalue()])[0]["raw_smiles"]
    mapped, = engine.map_reactions(["CCO>>CC=O"])
    assert annotate("CCO", "CC=O", mapped)["mapping"]["status"] == "proposed"


def test_primary_class_hard_filter_blocks_oxidation_impurities():
    from precision_molecular_editing.export_editpredict import admission, normalize_allowed_classes

    base = {
        "triage_status": "eligible_for_extraction",
        "paper_doi": "10.1038/example",
        "category": "core_skeletal_editing",
        "structure_status": "cross_verified_exact",
        "mapping": {"status": "proposed"},
        "net_edits": [{"broken_bonds": [], "formed_bonds": []}],
        "is_positive": True,
        "outcome_conflict": False,
    }
    allowed = normalize_allowed_classes(["skeletal_editing"])
    assert allowed == ["skeletal_editing"]
    assert admission({**base, "primary_class": "skeletal_editing"}, "cross-verified", allowed_primary_classes=allowed) is None
    assert admission({**base, "primary_class": "oxidation"}, "cross-verified", allowed_primary_classes=allowed) == "off_target_reaction_class"
    assert admission({**base, "primary_class": None}, "cross-verified", allowed_primary_classes=allowed) == "off_target_reaction_class"
    assert admission({**base, "primary_class": "oxidation"}, "cross-verified", allowed_primary_classes=None) is None
    with pytest.raises(ValueError):
        normalize_allowed_classes(["not_a_real_class"])


def test_resolve_conflict_preserves_per_tier_primary_class_filter(tmp_path, monkeypatch):
    cfg, root, fact = fixture(tmp_path, monkeypatch)
    engine = Engine(conflict=True)
    pipeline.run(cfg, "v2-run", model=Model(fact), ocr=engine, mapper=engine)

    # First export cross-verified with skeletal_editing filter -> 0 oxidation records exported.
    first = pipeline.run({**cfg, "allowed_primary_classes": ["skeletal_editing"]}, "v2-export-dataset", tier="cross-verified", mapper=engine)
    assert first["samples"] == 0
    assert first["allowed_primary_classes"] == ["skeletal_editing"]

    # Export human-reviewed with no filter -> must NOT clobber cross-verified's filter!
    pipeline.run({**cfg, "allowed_primary_classes": None}, "v2-export-dataset", tier="human-reviewed", mapper=engine)

    # Resolve the conflict by accepting vision ("CCO", yielding CCO >> CC=O oxidation).
    conflict = json.loads((root / "structure_conflicts.jsonl").read_text().splitlines()[0])
    pipeline.resolve(root, conflict["conflict_id"], "vision", mapper=engine)

    # Auto re-export of cross-verified MUST still keep allowed_primary_classes=["skeletal_editing"] and export 0!
    after = json.loads((root / "cross-verified" / "summary.json").read_text())
    assert after["allowed_primary_classes"] == ["skeletal_editing"]
    assert after["samples"] == 0


def test_legacy_state_and_rerun_preserve_primary_class_filter_on_resolve(tmp_path, monkeypatch):
    # Case 1: Legacy state (exported before exports_by_tier existed) -> resolve conflict -> must NOT leak oxidation.
    cfg, root, fact = fixture(tmp_path / "legacy", monkeypatch)
    engine = Engine(conflict=True)
    pipeline.run(cfg, "v2-run", model=Model(fact), ocr=engine, mapper=engine)
    pipeline.run({**cfg, "allowed_primary_classes": ["skeletal_editing"]}, "v2-export-dataset", tier="cross-verified", mapper=engine)
    state_path = root / "state.json"
    legacy_state = json.loads(state_path.read_text())
    legacy_state.pop("exports_by_tier", None)
    legacy_state["export"].pop("allowed_primary_classes", None)
    state_path.write_text(json.dumps(legacy_state))

    conflict = json.loads((root / "structure_conflicts.jsonl").read_text().splitlines()[0])
    pipeline.resolve(root, conflict["conflict_id"], "vision", mapper=engine)
    after_legacy = json.loads((root / "cross-verified" / "summary.json").read_text())
    assert after_legacy["allowed_primary_classes"] == ["skeletal_editing"]
    assert after_legacy["samples"] == 0

    # Case 2: Re-running v2-run after export -> then resolve conflict -> must STILL preserve skeletal_editing filter.
    cfg2, root2, fact2 = fixture(tmp_path / "rerun", monkeypatch)
    engine2 = Engine(conflict=True)
    pipeline.run(cfg2, "v2-run", model=Model(fact2), ocr=engine2, mapper=engine2)
    pipeline.run({**cfg2, "allowed_primary_classes": ["skeletal_editing"]}, "v2-export-dataset", tier="cross-verified", mapper=engine2)
    pipeline.run(cfg2, "v2-run", model=Model(fact2), ocr=engine2, mapper=engine2)
    conflict2 = json.loads((root2 / "structure_conflicts.jsonl").read_text().splitlines()[0])
    pipeline.resolve(root2, conflict2["conflict_id"], "vision", mapper=engine2)
    after_rerun = json.loads((root2 / "cross-verified" / "summary.json").read_text())
    assert after_rerun["allowed_primary_classes"] == ["skeletal_editing"]
    assert after_rerun["samples"] == 0
