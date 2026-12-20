"""Offline acquisition, model ledger and eligibility integration."""
import json
from pathlib import Path
import sqlite3

import pytest
from fastapi.testclient import TestClient

from precision_molecular_editing._vendor.deepseek_client import JSONExtractionResult
from precision_molecular_editing.downloads import config, discovery, triage, web
from precision_molecular_editing.downloads.net import AccessBlocked
from precision_molecular_editing.downloads.service import Service
from precision_molecular_editing.eligibility import gate
from test_downloads import FakeNetwork, FakeBrowser, pdf

TITLE = "Example skeletal editing"
PROFILE = config.triage_profile({"enabled": True})
PRE = {"is_primary_experimental": True, "is_review_or_patent": False, "is_computational_only": False,
       "skeletal_editing_match": "exact", "bond_edit_types": ["C-N"], "decision": "auto_approve",
       "confidence": .94, "evidence_quotes": ["Example skeletal editing"], "reason": "实验论文"}
POST = {"decision": "approve", "confidence": .93, "reason": "核心编辑",
        "skeletal_editing_match": "exact", "bond_edit_types": ["C-N"],
        "experimental_conditions": True, "concrete_yield": True,
        "core_editing_sections": ["General procedure"], "non_core_sections": [],
        "evidence_quotes": ["isolated yield 82%"]}


@pytest.mark.parametrize("data,code", [
    ({"doi": "10.1234/WO202322222A1"}, "reject_patent"),
    ({"url": "https://patents.google.com/patent/123"}, "reject_patent"),
    ({"title": "EP 123456A2"}, "reject_patent"),
    ({"type": "patent"}, "reject_patent"),
    ({"types": ["article", "review"]}, "reject_review_or_non_article"),
    ({"type": "peer-review"}, "reject_review_or_non_article"),
    ({"type": "component"}, "reject_review_or_non_article"),
    ({"type": "book-chapter"}, "reject_review_or_non_article"),
    ({"title": "Recent advances in C-N editing"}, "reject_review_or_non_article"),
])
def test_hard_filters(data, code):
    assert triage.hard_filter(data)["rejection_code"] == code


def test_no_invented_quotes_or_missing_abstract():
    data = {"title": TITLE, "abstract": "We isolated a product."}
    fabricated = {**PRE, "evidence_quotes": [TITLE, "Fake quote"]}
    assert triage.guard_triage_result(fabricated, data, PROFILE)["code"] == "unverified_quote_fallback"
    assert triage.guard_triage_result(PRE, {"title": TITLE}, PROFILE)["status"] == "pre_borderline"
    assert triage.guard_triage_result({**PRE, "confidence": .5}, data, PROFILE)["status"] == "pre_borderline"


def test_merge_preserves_conflicting_types_and_distinct_dois():
    rows = [discovery.metadata("openalex", {"doi": "https://doi.org/10.1234/ABC", "title": TITLE,
             "abstract_inverted_index": {"two": [1], "one": [0]}, "type": "article"}),
            discovery.metadata("crossref", {"title": [TITLE], "DOI": "10.1234/abc", "type": "review"}),
            discovery.metadata("europepmc", {"title": TITLE, "doi": "10.1234/xyz"})]
    first, second = discovery.merge(rows)
    assert first["abstract"] == "one two" and first["discovery_sources"] == ["openalex", "crossref"]
    assert triage.hard_filter(first)["rejection_code"] == "reject_review_or_non_article"
    assert second["doi"] == "10.1234/xyz"


@pytest.fixture
def setup(tmp_path, monkeypatch):
    class Network(FakeNetwork):
        calls = []
        responses = {
            "https://public.example/paper.pdf": pdf("Example skeletal editing Smith doi:10.1234/example"),
            "https://publisher.example/article": b'<meta name="citation_doi" content="10.1234/example"><p>Example skeletal editing Smith publisher article page with verified DOI information</p><a href="/si.pdf">Supporting Information</a>',
            "https://publisher.example/si.pdf": pdf("General procedure stirred 2 mmol isolated yield 82%"),
        }

        def get(self, url):
            if "api.openalex" in url:
                payload = {"results": [{"title": TITLE, "doi": "10.1234/example", "abstract_inverted_index": {"editing": [0]}}]}
            elif "query.bibliographic" in url:
                payload = {"message": {"items": [{"title": [TITLE], "DOI": "10.1234/EXAMPLE", "abstract": "C-N reaction"}]}}
            elif "europepmc" in url:
                payload = {"resultList": {"result": [{"title": "Overview of chemistry", "doi": "10.1234/review"}]}}
            elif "semanticscholar" in url:
                payload = {"data": []}
            else:
                return super().get(url)
            return json.dumps(payload).encode(), url, {}

    class Browser(FakeBrowser):
        def snapshot(self, url):
            if "q=editing" in url:
                raise AccessBlocked("captcha", url)
            return super().snapshot(url)

    calls = []

    class Client:
        def extract_json_result(self, messages, **kwargs):
            task = json.loads(messages[1]["content"])["task"]
            calls.append(task)
            assert kwargs["max_retries"] == 0
            return JSONExtractionResult(payload={"packet": PRE if task["item_key"] == "pre" else POST},
                                        raw_response="{}", usage={"total_tokens": 42}, finish_reason="stop")

    monkeypatch.setattr(config, "PROJECT", tmp_path)
    monkeypatch.setattr(triage, "PROJECT", tmp_path)
    monkeypatch.setattr(Service, "_reuse_project_documents", lambda *args: None)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    monkeypatch.setattr("precision_molecular_editing.model.build_json_client_from_config", lambda *a, **kw: Client())
    cfg = config.validate({"agent_enabled": True, "mode": "topic", "topic": "editing"})
    service = Service(cfg, network_factory=Network, browser_factory=Browser)
    monkeypatch.setattr(web, "Service", lambda cfg: service)
    monkeypatch.setattr(web, "load", lambda path: cfg)

    def parse(path, root):
        from precision_molecular_editing.downloads.service import inspect_file
        raw = Path(path).read_bytes()
        text = inspect_file(raw)["first_pages_text"]
        return {"pages": [{"page": 1, "text": text}]}, False

    monkeypatch.setattr(gate, "parse_pdf", parse)
    return service, calls, Network


def test_end_to_end_approval_and_manifest_integrity(setup, tmp_path):
    service, calls, net = setup
    jid = service.create(triage=PROFILE)
    report = service.run(jid)
    assert [c["item_key"] for c in calls] == ["pre", "post"], report
    assert report["usage"]["actual_dispatch_attempts_total"] == 2
    assert report["papers"][1]["data"]["triage"]["status"] == "pre_rejected"
    assert any(e["stage"] == "discovery_failed" and e["data"]["reason"] == "captcha" for e in service.store.events(jid))
    assert service.run(jid)["usage"]["actual_dispatch_attempts_total"] == 2
    with TestClient(web.create_app(tmp_path/"cfg")) as client:
        url = f"/api/jobs/{jid}/eligible-manifest"
        manifest = client.get(url).json()
        paper, = manifest["papers"]
        assert paper["triage_report"]["status"] == "eligible_for_extraction"
        assert paper["section_hints"]["core_editing_sections"] == ["General procedure"]
        assert not manifest["chemistry_extraction_started"]
        assert paper["triage_report"]["yield_signal_hits"][0]["page"] == 1
        from precision_molecular_editing.extraction_v2.layout import manifest_papers
        path = service.store.root / "jobs" / jid / "eligible-manifest.json"
        assert manifest_papers(path) == [paper]
        Path(paper["assets"][0]["path"]).write_bytes(b"tampered")
        assert not client.get(url).json()["papers"]


@pytest.mark.parametrize("text,code", [
    ("DFT study of the orbital energies. Calculated energy profile.", "non_experimental_content"),
    ("General procedure with 2 mmol catalyst. 99% purity, 95% ee, 10 mol%, 5 wt%, HPLC 82% RSD.", "no_concrete_yield_reported"),
    ("Stirred 2 mmol. Scheme 1 Table 1 Fig 2.", "yield_signal_uncertain_needs_check"),
    ("Charged 5 mg. References are separate.\nReferences\nobtained 89% yield", "no_concrete_yield_reported"),
])
def test_hard_gate_no_post_call(setup, text, code, monkeypatch):
    service, calls, net = setup
    monkeypatch.setattr(gate, "parse_pdf", lambda *args: ({"pages": [{"page": 1, "text": text}]}, False))
    jid = service.create(triage=PROFILE)
    paper = service.run(jid)["papers"][0]
    assert paper["data"]["triage"]["code"] == code
    assert len(calls) == 1 and not service.eligible_manifest(jid)["papers"]


def test_reference_and_local_dedup_without_model(setup, tmp_path):
    service, calls, net = setup
    with sqlite3.connect(tmp_path/"ref.sqlite3") as db:
        db.execute("create table reactions(paper_key,record_json)")
        db.execute("insert into reactions values('paper',?)", (json.dumps({"source": {"doi": "10.1234/EXAMPLE"}}),))
    jid = service.create(triage={**PROFILE, "reference_db_path": "ref.sqlite3"})
    assert service.run(jid)["papers"][0]["data"]["triage"]["status"] == "already_collected"
    old = service.create(mode="papers", inputs=["10.1234/example"])
    row = service.store.papers(old)[0]
    service.store.update_paper(row["id"], row["data"], "complete")
    jid = service.create(triage=PROFILE)
    assert service.run(jid)["papers"][0]["data"]["triage"]["status"] == "already_collected"
    assert not calls and not net.calls


def test_human_decisions_and_no_selection_bypass(setup, tmp_path):
    service, calls, net = setup
    service.cfg["agent_enabled"] = False
    with TestClient(web.create_app(tmp_path/"cfg")) as client:
        jid = service.create(triage=PROFILE)
        service.run(jid)
        url = "/api/triage/borderline?job_id=" + jid
        first, = client.get(url).json()
        assert first["triage_stage"] == "pre"
        pid = first["paper_id"]
        assert client.post(f"/api/jobs/{jid}/select", json={"paper_ids": [pid]}).status_code == 400
        resolve = f"/api/triage/{pid}/resolve"
        assert client.post(resolve, json={"action": "approve"}).json()["queued"]
        assert client.post(resolve, json={"action": "approve"}).status_code == 400
        service.run(jid)
        post, = client.get(url).json()
        assert post["triage_stage"] == "post" and len(post["files"]) == 2
        assert client.get(post["yield_signal_hits"][0]["url"]).status_code == 200
        assert client.post(resolve, json={"action": "approve", "note": "checked"}).status_code == 200
        paper, = service.eligible_manifest(jid)["papers"]
        assert paper["triage_report"]["human_triage_override"] and not calls
        assert not client.get(url).json()
        jid = service.create(mode="papers", inputs=["10.1234/other"], triage=PROFILE)
        service.run(jid)
        pid = service.store.papers(jid)[0]["id"]
        assert client.post(f"/api/triage/{pid}/resolve", json={"action": "reject"}).json()["status"] == "human_rejected"
        assert not service.eligible_manifest(jid)["papers"]


def test_common_budget_stops_before_post(setup):
    service, calls, net = setup
    service.cfg["max_calls"] = 1
    jid = service.create(triage=PROFILE)
    assert service.run(jid)["status"] == "budget_stopped"
    assert not service.eligible_manifest(jid)["papers"] and len(calls) == 1
    assert service.run(jid)["status"] == "budget_stopped"
    assert len(calls) == 1

def test_si_import_rechecks_after_human_preapproval(setup):
    service, calls, net = setup
    service.cfg["agent_enabled"] = False
    del net.responses["https://publisher.example/si.pdf"]
    jid = service.create(triage=PROFILE)
    paper = service.run(jid)["papers"][0]
    service.adjudicate(paper["id"], "approve")
    service.run(jid)
    assert service.borderline(jid)[0]["code"] == "missing_si"
    service.import_file(paper["id"], "si", pdf("Example skeletal editing Smith doi:10.1234/example 2 mg isolated yield 82%"), "si.pdf")
    assert not service.eligible_manifest(jid)["papers"]
    service.run(jid)
    assert service.borderline(jid)[0]["code"] == "model_disabled"
    assert not calls


def test_spectra_only_and_unverified_files_cannot_supply_yield(setup, monkeypatch):
    service, calls, net = setup

    def parse(path, root):
        pages = [{"page": 1, "text": "General procedure stirred for three hours with 2 mg."}]
        if b"General procedure" in Path(path).read_bytes():
            pages.extend([{"page": 2, "text": "NMR spectra"}, {"page": 3, "text": "NMR 99%"}])
        return {"pages": pages}, False

    monkeypatch.setattr(gate, "parse_pdf", parse)
    jid = service.create(triage=PROFILE)
    result = service.run(jid)["papers"][0]
    assert result["data"]["triage"]["rejection_code"] == "no_concrete_yield_reported"
    assert len(calls) == 1
    service.import_file(result["id"], "si", pdf("Other article 89% yield and 1 mg."), "other.pdf")
    assert not service.eligible_manifest(jid)["papers"]


def test_retry_after_increasing_budget_reuses_download(setup):
    service, calls, net = setup
    service.cfg["max_calls"] = 1
    jid = service.create(triage=PROFILE)
    assert service.run(jid)["status"] == "budget_stopped"
    before = list(net.calls)
    cfg = service.store.job(jid)["config"]
    cfg["max_calls"] = 2
    service.store.execute("UPDATE jobs SET config=? WHERE id=?", (json.dumps(cfg), jid))
    service.control(jid, "resume")
    assert service.run(jid)["status"] == "complete"
    assert service.eligible_manifest(jid)["papers"]
    assert len(calls) == 2 and before == net.calls


@pytest.mark.parametrize("bonds", [[], ["C-C"], ["C-O", "C-S"]])
def test_peripheral_rejects_empty_or_incompatible_bonds(setup, bonds):
    service, _, _ = setup
    with pytest.raises(ValueError, match="目标键"):
        service.create(triage={**PROFILE, "target_domain": "peripheral_molecular_editing",
                               "target_bond_edits": bonds})
    assert not service.store.query("SELECT id FROM jobs")


def test_peripheral_upgrade_requires_evidence_and_preserves_manual_decision(setup, monkeypatch):
    from precision_molecular_editing.extraction_v2 import layout

    service, calls, _ = setup
    profile = {**PROFILE, "target_domain": "peripheral_molecular_editing", "target_bond_edits": ["c–n"]}
    for packet in (PRE, POST):
        monkeypatch.setitem(packet, "skeletal_editing_match", "none")
        monkeypatch.setitem(packet, "peripheral_editing_match", "exact")
    jid = service.create(triage=profile)
    service.run(jid)
    path = service.store.root / "jobs" / jid / "eligible-manifest.json"
    paper, = layout.manifest_papers(path)
    assert [c["item_key"] for c in calls] == ["pre", "post"]
    assert service.store.job(jid)["config"]["triage"]["target_bond_edits"] == ["C-N"]
    assert not triage.target_match({**POST, "skeletal_editing_match": "exact"}, profile)

    # Simulate a v0.3.14 automatic verdict and its original exported manifest.
    legacy = paper["triage_report"]
    del legacy["model"]["peripheral_editing_match"]
    legacy["model"]["skeletal_editing_match"] = "exact"
    stored = service.store.paper(paper["id"])
    service.store.decide(stored, legacy, selected=False, status="complete")
    manifest = json.loads(path.read_text())
    manifest["papers"][0]["triage_report"] = legacy
    manifest["papers"][0]["data"]["triage"] = legacy
    path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="外周"):
        layout.manifest_papers(path)
    assert not service.eligible_manifest(jid)["papers"]
    assert service.report(jid)["papers"][0]["data"]["triage"]["status"] == "scope_recheck"
    assert service.create(triage=profile) == jid
    service.run(jid)
    pending, = service.borderline(jid)
    assert pending["code"] == "scope_recheck"
    assert not layout.manifest_papers(path)
    service.adjudicate(pending["paper_id"], "approve", "manual fixture")
    service.run(jid)
    approved, = layout.manifest_papers(path)
    assert approved["triage_report"]["human_triage_override"] is True
    assert approved["triage_report"]["previous_decision"] == legacy
    assert len(calls) == 2
