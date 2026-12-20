"""No network, weights, external reviews or real model calls."""
from io import BytesIO
import json
from pathlib import Path
import shutil
import subprocess
from threading import Event
import time
from xml.etree import ElementTree
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from precision_molecular_editing.downloads import web
from precision_molecular_editing.downloads.config import DEFAULTS
from precision_molecular_editing.extraction_v2 import pipeline
from test_extraction_v2_and_export import Engine, Model, fixture


def workspace(project, monkeypatch, conflict=False):
    project = Path(project).resolve()
    folder = project/"library"
    monkeypatch.setattr(web, "PROJECT", project)
    monkeypatch.setattr(web, "load", lambda p: {**DEFAULTS, "root": str(folder), "env_file": str(folder/"none")})
    app = web.create_app(project/"configs/downloads.json")
    jid = app.state.service.create(inputs=["10.1234/example"])
    cfg, root, fact = fixture(folder/"jobs"/jid, monkeypatch)
    engine = Engine(conflict)
    engine.preflight = lambda: None
    model = Model(fact)
    monkeypatch.setattr(pipeline, "backend", lambda c: engine)
    monkeypatch.setattr(pipeline, "ModelRunner", lambda *args: model)
    return app, jid, root, model


@pytest.fixture
def bench(tmp_path, monkeypatch):
    app, jid, root, model = workspace(tmp_path, monkeypatch)
    with TestClient(app) as client:
        yield client, "/api/v2/jobs/"+jid, root, model


def wait(client, url):
    for _ in range(200):
        result = client.get(url).json()
        if result["status"] != "running":
            return result
        time.sleep(.025)
    pytest.fail("worker did not finish")


def test_settings_and_static(bench, tmp_path, monkeypatch):
    client, url, root, model = bench
    monkeypatch.setenv("DEEPSEEK_API_KEY", "private-key")
    monkeypatch.setenv("V2_VISION_API_KEY", "private-key")
    path = "/api/v2/settings"
    settings = client.get(path)
    assert settings.json()["deepseek_key_configured"] and settings.json()["vision_key_configured"]
    assert "private-key" not in settings.text
    assert (tmp_path/"configs/v2.json").is_file()
    for data in [{"DEEPSEEK_API_KEY": "x"}, {"model": {"api_key": "x"}}, {"manifest": "a"},
                 {"device": "gpu"}, {"ml_service_url": "http://127.0.0.1@example.org:8000"},
                 {"model": {"vision_endpoint": "https://a:b@example.org"}}, {"model": {"max_calls": True}},
                 {"molscribe_checkpoint": "../out.pt"}, {"molscribe_checkpoint": "/tmp/out.pth"}]:
        assert client.put(path, json=data).status_code == 400
    (tmp_path/"weights").symlink_to(tmp_path.parent, target_is_directory=True)
    assert client.put(path, json={"molscribe_checkpoint": "weights/model.pt"}).status_code == 400
    (tmp_path/"weights").unlink()
    assert client.put(path, json={"device": "cpu", "model": {"max_calls": 7}}).json()["model"]["max_calls"] == 7
    assert client.get(path).json()["device"] == "cpu"
    assert client.put(path, headers={"Origin": "https://example.com"}, json={}).status_code == 403
    assert client.post(url+"/run", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    html = client.get("/")
    assert all('data-view="'+name+'"' in html.text for name in ("new", "extract", "conflicts", "export"))
    assert "img-src 'self' data:" in html.headers["Content-Security-Policy"]
    assert client.get("/workbench.css").status_code == 200
    js = client.get("/workbench.js")
    assert "function switchView" in js.text
    if shutil.which("node"):
        for script in (html.text.split("<script>")[1].split("</script>")[0], js.text):
            subprocess.run(["node", "--check"], input=script, text=True, check=True)


def test_preview_run_lock_progress(bench, monkeypatch):
    client, url, root, model = bench
    service = client.app.state.service
    jid = root.parent.name
    service.store.update_job(jid, "running")
    monkeypatch.setattr(service, "borderline", lambda: [1, 2])
    assert client.get("/api/overview").json() == dict(running_downloads=1, borderline_triage=2, running_v2=0,
                                                      structure_conflicts=0, ready_for_v2_jobs=1)
    assert client.get("/api/v2/eligible-jobs").json()[0]["jid"] == jid
    preview = client.post(url+"/dry-run").json()
    assert preview["windows"]["scope_entries"] == 1 and preview["budget"]["remaining_calls"] == 10
    assert not model.calls and client.get(url).json()["status"] == "dry_run_ready"
    release = Event()
    original = model.request
    monkeypatch.setattr(model, "request", lambda node: (release.wait(3), original(node))[1])
    assert client.post(url+"/run").json()["started"]
    try:
        assert client.get("/api/overview").json()["running_v2"] == 1
        assert not client.post(url+"/run").json()["started"]
    finally:
        release.set()
    d = wait(client, url)
    assert d["status"] == "completed" and d["counts"]["mapped"] == 1 and d["completed_nodes"] == 3
    assert client.post(url+"/run", json={"mode": "export_only"}).json()["started"]
    assert wait(client, url)["status"] == "completed" and len(model.calls) == 3


def test_review_download_and_exclusion(bench):
    client, url, root, _ = bench
    client.post(url+"/run")
    assert wait(client, url)["status"] == "completed"
    records = url+"/records"
    item, = client.get(records+"?filter=mapped&positive=true&q=example").json()["items"]
    assert client.get(records+"?positive=false").json()["total"] == 0
    base = records+"/"+item["reaction_id"]
    svg = client.get(base+"/svg").json()
    for key in ("substrate_svg", "product_svg"):
        assert ElementTree.fromstring(svg[key]).tag.endswith("svg")
    assert "#d9483b" in svg["substrate_svg"].lower()
    review = base+"/review"
    assert client.post(review, json={"decision": "approve", "annotation_sha256": "old"}).status_code == 400
    strict = {"tier": "human-reviewed", "drug_edit_kg": True, "allowed_primary_classes": []}
    assert client.post(url+"/export", json=strict).json()["samples"] == 0
    before = (root/"chemir.jsonl").read_bytes()
    for _ in range(2):
        assert client.post(review, json={"decision": "approve", "note": "checked"}).status_code == 200
    assert (root/"chemir.jsonl").read_bytes() == before
    approved = json.loads((root/"reviewed_records.jsonl").read_text())
    assert approved["extensions"]["editpredict"]["reviewed_annotation_sha256"] == item["annotation_sha256"]
    assert client.get(records+"?filter=reviewed").json()["total"] == 1
    # Omitting allowed_primary_classes defaults to skeletal_editing only, blocking oxidation (CCO>>CC=O).
    assert client.post(url+"/export", json={"tier": "human-reviewed"}).json()["samples"] == 0
    result = client.post(url+"/export", json=strict).json()
    assert result["samples"] == result["positive"] == 1 and result["splits"]["train"] == 1
    download = url+"/download/human-reviewed/"
    assert client.get(download+"dataset_jsonl").json()["authority_tier"] == "human_reviewed"
    with ZipFile(BytesIO(client.get(download+"kg_zip").content)) as z:
        assert sorted(z.namelist()) == ["edges.csv", "nodes.csv"]
    assert client.post(url+"/export", json={"allowed_primary_classes": []}).json()["samples"] == 1
    fast = client.get(url+"/download/cross-verified/dataset_jsonl").json()
    assert not fast["human_verified"] and fast["authority_tier"] == "cross_verified_no_human_review"
    for suffix in ("../state.json", "%2e%2e%2fstate.json", "config", "summary.json", "dataset_parquet"):
        assert client.get(download+suffix).status_code == 404
    assert client.post(review, json={"decision": "reject"}).status_code == 200
    assert client.get(download+"dataset_jsonl").status_code == 404
    for opt in (strict, {}):
        assert client.post(url+"/export", json=opt).json()["excluded_reasons"] == {"human_excluded": 1}
    assert client.post(review, json={"decision": "reset"}).status_code == 200
    assert client.post(url+"/export", json={}).json()["samples"] == 0
    assert client.post(url+"/export", json={"allowed_primary_classes": []}).json()["samples"] == 1
    assert client.post(url+"/export", json=strict).json()["samples"] == 0


def test_conflict_overview_and_no_approval(tmp_path, monkeypatch):
    app, jid, root, _ = workspace(tmp_path, monkeypatch, conflict=True)
    url = "/api/v2/jobs/"+jid
    with TestClient(app) as client:
        client.post(url+"/run")
        assert wait(client, url)["counts"]["conflicts"] == 1
        assert client.get("/api/overview").json()["structure_conflicts"] == 1
        row, = client.get(url+"/records?filter=conflicts").json()["items"]
        assert client.post(url+"/records/"+row["reaction_id"]+"/review", json={"decision": "approve"}).status_code == 400


@pytest.mark.parametrize("tier", ["cross-verified", "human-reviewed"])
def test_review_input_change_during_export_fails_closed(bench, monkeypatch, tier):
    from precision_molecular_editing import export_editpredict

    client, url, root, _ = bench
    assert client.post(url+"/run").json()["started"]
    assert wait(client, url)["status"] == "completed"
    item, = client.get(url+"/records").json()["items"]
    rid = item["reaction_id"]
    assert client.post(url+"/records/"+rid+"/review", json={"decision": "approve"}).status_code == 200
    options = {"tier": tier, "allowed_primary_classes": ["oxidation"]}
    assert client.post(url+"/export", json=options).json()["samples"] == 1
    split = export_editpredict.split_groups

    def replace_after_admission(rows):
        split(rows)
        if tier == "human-reviewed":
            (root/"reviewed_records.jsonl").write_bytes(b"")
        else:
            (root/"human_excluded.jsonl").write_text(json.dumps({"reaction_id": rid})+"\n")

    with monkeypatch.context() as change:
        change.setattr(export_editpredict, "split_groups", replace_after_admission)
        assert client.post(url+"/export", json=options).status_code == 400
    assert client.get(url+"/download/"+tier+"/dataset_jsonl").status_code == 404
    assert not (root/tier/"summary.json").exists()
    assert client.post(url+"/export", json=options).json()["samples"] == 0


def test_wrong_review_path_type_isolated_per_tier(bench):
    client, url, root, _ = bench
    assert client.post(url+"/run").json()["started"]
    assert wait(client, url)["status"] == "completed"
    for tier in ("cross-verified", "human-reviewed"):
        assert client.post(url+"/export", json={"tier": tier}).status_code == 200
    path = root/"human-reviewed"/"summary.json"
    summary = json.loads(path.read_text())
    summary["review_inputs"]["reviewed_records"]["path"] = ["wrong type"]
    path.write_text(json.dumps(summary))
    assert client.get(url).status_code == 200
    assert client.get(url+"/download/human-reviewed/dataset_jsonl").status_code == 404
    assert client.get(url+"/download/cross-verified/dataset_jsonl").status_code == 200
    assert client.post(url+"/export", json={"tier": "cross-verified"}).status_code == 200


def test_clear_keeps_imports_and_failed_directories_are_retryable(tmp_path, monkeypatch):
    from test_downloads import pdf
    from precision_molecular_editing import updater

    app, jid, _, _ = workspace(tmp_path, monkeypatch)
    service = app.state.service
    saved = service.create(inputs=["10.1234/second"])
    paper, = service.store.papers(saved)
    aid = service.import_file(paper["id"], "paper", pdf("fixture DOI 10.1234/second"), "sample.pdf")
    jobs = service.store.root/"jobs"
    with TestClient(app) as client:
        with updater.maintenance_lock(tmp_path):
            assert client.post("/api/v2/jobs/"+jid+"/run").status_code == 409
        assert client.get("/api/v2/jobs/"+saved+"/download/cross-verified/dataset_jsonl").status_code == 404
        assert not (jobs/saved/"extraction_v2").exists()

        def fail(*args, **kwargs):
            raise OSError("simulated")

        with monkeypatch.context() as io:
            io.setattr(shutil, "rmtree", fail)
            body = client.post("/api/jobs/clear").json()
            assert not body["cleared"] and body["cleanup_errors"]
            assert len(client.get("/api/jobs").json()) == 2
        body = client.post("/api/jobs/clear").json()
        assert body["cleared"] and body["removed_jobs"] == body["skipped_assets"] == 1
        assert not (jobs/jid).exists()
        assert client.get("/api/files/"+aid).status_code == 200
