"""Regression tests for v0.3.1 security, dataset purity, cache isolation, mutex, library session, OA errors, and bond matching."""
from __future__ import annotations

import json
import pytest
from fastapi.testclient import TestClient

from precision_molecular_editing import updater
from precision_molecular_editing._vendor.client_factory import (
    build_json_client_from_config,
    resolve_effective_endpoint,
)
from precision_molecular_editing.downloads import config as dl_config
from precision_molecular_editing.downloads import discovery, library, triage
from precision_molecular_editing.downloads.agent import Agent
from precision_molecular_editing.downloads.net import AccessBlocked
from precision_molecular_editing.downloads.service import Service
from precision_molecular_editing.downloads.web import create_app
from precision_molecular_editing.extraction_v2 import pipeline as v2_pipeline
from precision_molecular_editing.incremental_model import IncrementalModel


def test_builtin_provider_key_cannot_be_sent_to_custom_api_base(tmp_path, monkeypatch):
    monkeypatch.setattr(dl_config, "PROJECT", tmp_path)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-official-openai-secret")
    with pytest.raises(ValueError, match="内置服务商"):
        resolve_effective_endpoint("openai", "https://evil-relay.example.com/v1")
    with pytest.raises(ValueError, match="内置服务商"):
        build_json_client_from_config("openai", "gpt-4o-mini", api_base="https://evil-relay.example.com/v1")
    with pytest.raises(ValueError, match="内置服务商"):
        dl_config.validate({"provider": "openai", "api_base": "https://evil-relay.example.com/v1"})


def test_library_sso_requires_exact_https_origin_before_and_during_fill(monkeypatch):
    monkeypatch.setenv("SHZU_LIBRARY_USERNAME", "2024010099")
    monkeypatch.setenv("SHZU_LIBRARY_PASSWORD", "pw-secret")

    class SpoofPage:
        def __init__(self, url, drift_after_user=False):
            self.url = url
            self.drift_after_user = drift_after_user
            self.filled = {}

        def locator(self, selector):
            page = self
            class Loc:
                first = property(lambda s: s)
                def count(self): return 1 if selector in ("#username", "#password", "#login_submit") else 0
                def is_visible(self): return False
                def fill(self, val):
                    page.filled[selector] = val
                    if selector == "#username" and page.drift_after_user:
                        page.url = "https://evil-authserver.shzu.edu.cn/phish"
                def click(self): pass
            return Loc()

        def wait_for_timeout(self, ms): pass
        def wait_for_load_state(self, state, timeout=15000): pass

    # Non-HTTPS or spoofed suffix must never receive credentials.
    p_http = SpoofPage("http://authserver.shzu.edu.cn/authserver/login")
    assert library.authenticate_shzu_carsi(p_http, {}) is False
    assert p_http.filled == {}

    p_spoof = SpoofPage("https://evil-authserver.shzu.edu.cn/authserver/login")
    assert library.authenticate_shzu_carsi(p_spoof, {}) is False
    assert p_spoof.filled == {}

    # Origin drift mid-fill must abort before filling password.
    p_drift = SpoofPage("https://authserver.shzu.edu.cn/authserver/login", drift_after_user=True)
    with pytest.raises(AccessBlocked) as exc:
        library.authenticate_shzu_carsi(p_drift, {})
    assert exc.value.reason == "login_required"
    assert "#password" not in p_drift.filled


def test_snapshot_tier_exports_rejects_missing_or_conflicting_filters(tmp_path):
    # Case 1: state.exports_by_tier has dict missing allowed_primary_classes, summary.json has valid filter -> recovers from summary
    tier_dir = tmp_path / "cross-verified"
    tier_dir.mkdir(parents=True)
    (tier_dir / "summary.json").write_text(json.dumps({"allowed_primary_classes": ["skeletal_editing"]}), encoding="utf-8")
    state = {"exports_by_tier": {"cross-verified": {"parquet": False}}}
    snap = v2_pipeline._snapshot_tier_exports(tmp_path, state)
    assert snap["cross-verified"]["allowed_primary_classes"] == ["skeletal_editing"]

    # Case 2: state and summary disagree -> omit tier (refuse silent auto-export)
    state_conflict = {"exports_by_tier": {"cross-verified": {"allowed_primary_classes": []}}}
    assert "cross-verified" not in v2_pipeline._snapshot_tier_exports(tmp_path, state_conflict)

    # Case 3: neither state nor summary has allowed_primary_classes -> omit tier
    (tier_dir / "summary.json").write_text(json.dumps({"samples": 1}), encoding="utf-8")
    assert "cross-verified" not in v2_pipeline._snapshot_tier_exports(tmp_path, {"exports_by_tier": {"cross-verified": {}}})


def test_model_cache_isolates_different_custom_endpoints(tmp_path, monkeypatch):
    calls = []

    class FakeResult:
        def __init__(self, endpoint):
            self.payload = {"packet": {"queries": [endpoint]}}
            self.raw_response = json.dumps(self.payload)
            self.usage = {"total_tokens": 10}
            self.finish_reason = "stop"

    def fake_build(provider, model, *, api_base=None, **kwargs):
        class FakeClient:
            def extract_json_result(self, messages, **kw):
                calls.append(api_base)
                return FakeResult(api_base)
        return FakeClient()

    monkeypatch.setattr("precision_molecular_editing.downloads.agent.build_json_client_from_config", fake_build)
    monkeypatch.setattr("precision_molecular_editing.incremental_model.build_json_client_from_config", fake_build)

    # 1. Downloads Agent with two different local endpoints & same model name
    cfg1 = {**dl_config.DEFAULTS, "env_file": str(tmp_path / ".env"), "agent_enabled": True,
            "provider": "custom", "api_base": "http://127.0.0.1:11434/v1", "model": "same-model"}
    cfg2 = {**cfg1, "api_base": "http://127.0.0.1:11435/v1"}
    r1 = Agent(tmp_path / "dl", cfg1).queries("test topic")
    r2 = Agent(tmp_path / "dl", cfg2).queries("test topic")
    assert r1 == ["http://127.0.0.1:11434/v1"]
    assert r2 == ["http://127.0.0.1:11435/v1"]
    assert len(calls) == 2

    # 2. V2 IncrementalModel with two different local endpoints & same model name
    calls.clear()
    node = {
        "id": "n1", "stage": "exp", "request": {"x": 1},
        "schema": {"type": "object", "properties": {"queries": {"type": "array"}}},
        "system": "sys", "prompt_version": "v1", "schema_version": "s1",
        "contract_version": "c1", "max_output_tokens": 100, "source_provenance": {},
    }
    m1 = IncrementalModel({"paper_key": "p1", "node_cache": tmp_path / "v2", "env_file": None,
                           "model": {"provider": "custom", "api_base": "http://127.0.0.1:11434/v1", "model": "same-model", "max_calls": 10, "max_total_tokens": 50000}})
    m2 = IncrementalModel({"paper_key": "p1", "node_cache": tmp_path / "v2", "env_file": None,
                           "model": {"provider": "custom", "api_base": "http://127.0.0.1:11435/v1", "model": "same-model", "max_calls": 10, "max_total_tokens": 50000}})
    assert m1.request(node)["queries"] == ["http://127.0.0.1:11434/v1"]
    assert m2.request(node)["queries"] == ["http://127.0.0.1:11435/v1"]
    assert len(calls) == 2


def test_update_and_restart_mutex_leaves_db_untouched_on_409(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("PME_DESKTOP_MODE", "1")
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="0.3.1"\n', encoding="utf-8")
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app)
    jid = app.state.service.create(inputs=["10.1038/s41467-025-62547-7"], mode="papers")
    app.state.service.store.update_job(jid, "paused")
    pid = app.state.service.store.papers(jid)[0]["id"]

    # During active update: resume, select, review, export, resolve must return 409 AND NOT mutate job status!
    with updater._update_lock(tmp_path, service=app.state.service, workbench=app.state.workbench):
        assert client.post(f"/api/jobs/{jid}/resume").status_code == 409
        assert app.state.service.store.job(jid)["status"] == "paused"
        assert client.post(f"/api/jobs/{jid}/select", json={"paper_ids": [pid]}).status_code == 409
        assert app.state.service.store.job(jid)["status"] == "paused"
        assert client.post(f"/api/v2/jobs/{jid}/records/r1/review", json={"action": "reject"}).status_code == 409
        assert client.post(f"/api/v2/jobs/{jid}/export", json={"tier": "cross-verified"}).status_code == 409
        assert client.post(f"/api/v2/conflicts/{jid}/c1/resolve", json={"action": "exclude"}).status_code == 409

    # After restart is accepted, starting a V2 extraction must return 409.
    class FakeTimer:
        def __init__(self, delay, fn): pass
        def start(self): pass
    monkeypatch.setattr("threading.Timer", FakeTimer)
    try:
        assert client.post("/api/system/restart").status_code == 200
        assert client.post(f"/api/v2/jobs/{jid}/run", json={"mode": "run"}).status_code == 409
        assert client.post(f"/api/jobs/{jid}/resume").status_code == 409
    finally:
        updater.clear_restarting(tmp_path)


def test_library_session_reused_without_manual_ready_marker(tmp_path, monkeypatch):
    monkeypatch.setattr(dl_config, "PROJECT", tmp_path)
    cfg = dl_config.validate({"root": str(tmp_path / "dl"), "env_file": str(tmp_path / ".env")})
    svc = Service(cfg)

    class BlockedNet:
        def get(self, url):
            raise AccessBlocked("login_required", url)

    fetched = []
    class SessionBrowser:
        root = tmp_path / "no_manual_ready"
        def fetch(self, url):
            fetched.append(url)
            return b"%PDF-1.4\n", url, {"content-type": "application/pdf"}

    raw, final, _ = svc._get("https://pubs.acs.org/doi/pdf/10.1021/test", BlockedNet(), SessionBrowser(), use_browser_session=True)
    assert raw.startswith(b"%PDF-")
    assert fetched == ["https://pubs.acs.org/doi/pdf/10.1021/test"]


def test_oa_enrich_marks_error_json_and_wrong_doi_as_failed():
    class ErrorNet:
        def get(self, url):
            if "openalex" in url:
                return json.dumps({"error": "rate_limited"}).encode(), url, {}
            if "unpaywall" in url:
                return json.dumps({"doi": "10.9999/wrong-paper"}).encode(), url, {}
            if "europepmc" in url:
                return json.dumps({"message": "Internal error"}).encode(), url, {}
            if "semanticscholar" in url:
                return json.dumps({"message": "Too Many Requests"}).encode(), url, {}
            return b"{}", url, {}

    _, _, _, statuses = discovery.enrich_oa_links("10.1021/target.paper", ErrorNet())
    assert statuses == {"openalex": "failed", "unpaywall": "failed", "europepmc": "failed", "semanticscholar": "failed"}


def test_generic_bond_matching_and_bilingual_title_dedup():
    # Generic across C-O, C-N, C-F, C-Cl, C-S, C-C without overfitting or prefix false positives.
    assert triage.target_match({"skeletal_editing_match": "exact", "bond_edit_types": ["C–O键断裂/氧原子删除"]}, {"target_bond_edits": ["C-O"]}) is True
    assert triage.target_match({"skeletal_editing_match": "exact", "bond_edit_types": ["C─F defluorination"]}, {"target_bond_edits": ["C-F"]}) is True
    assert triage.target_match({"skeletal_editing_match": "exact", "bond_edit_types": ["C–Cl bond cleavage"]}, {"target_bond_edits": ["C-Cl"]}) is True
    assert triage.target_match({"skeletal_editing_match": "exact", "bond_edit_types": ["C-S insertion"]}, {"target_bond_edits": ["C-S"]}) is True
    # Must NOT false-positive on element prefixes (C-C must not match C-Cl; C-F must not match C-Fe)
    assert triage.target_match({"skeletal_editing_match": "exact", "bond_edit_types": ["C-Cl bond cleavage"]}, {"target_bond_edits": ["C-C"]}) is False
    assert triage.target_match({"skeletal_editing_match": "exact", "bond_edit_types": ["C-Fe complexation"]}, {"target_bond_edits": ["C-F"]}) is False

    # Bilingual/duplicate title dedup
    title = "Skeletal Editing of Hydroxyl Oxindoles via Organoiodine-Catalyzed Oxygen Atom Insertion Reaction"
    fp = triage.title_fingerprint(title)
    assert fp is not None
    res = triage.hard_filter({"doi": "10.1002/ange.202519764", "title": title}, known_titles={fp})
    assert res["status"] == "already_collected"


def test_v030_legacy_empty_allowed_classes_tightens_to_skeletal_editing(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    # Simulate legacy v0.3.0 configs/v2.json where default allowed_primary_classes was []
    (tmp_path / "configs/v2.json").write_text(json.dumps({
        "manifest": "outputs/downloads/jobs/X/eligible-manifest.json",
        "model": {"enabled": False, "provider": "deepseek", "api_base": None, "model": None,
                  "vision_endpoint": None, "vision_model": None, "max_calls": 10, "max_total_tokens": 30000},
        "device": "auto", "molscribe_checkpoint": "weights/molscribe.pth",
        "ml_service_url": None, "ml_port": 8766, "parquet": False, "drug_edit_kg": False,
        "allowed_primary_classes": [], "reviewed_records": None,
    }), encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    cfg = app.state.workbench.configuration()
    assert cfg["allowed_primary_classes"] == ["skeletal_editing"]


def test_consecutive_conflict_resolutions_keep_conflicting_tier_invalidated(tmp_path):
    # Simulate conflicting state.exports_by_tier ([]) vs summary.json (["skeletal_editing"])
    tier_dir = tmp_path / "cross-verified"
    tier_dir.mkdir(parents=True)
    (tier_dir / "summary.json").write_text(json.dumps({"allowed_primary_classes": ["skeletal_editing"]}), encoding="utf-8")
    state = {"exports_by_tier": {"cross-verified": {"allowed_primary_classes": []}}}

    # 1st resolution snapshot: detects conflict, clears dirty exports_by_tier, marks invalidated_tiers
    _, tier_exports_1 = v2_pipeline._apply_tier_snapshot(tmp_path, state)
    assert "cross-verified" not in tier_exports_1
    assert "cross-verified" not in state["exports_by_tier"]
    assert "cross-verified" in state.get("invalidated_tiers", [])

    # Summary invalidated by compile_state()
    (tier_dir / "summary.json").unlink()

    # 2nd consecutive resolution: must STILL stay invalidated and refuse auto-export
    _, tier_exports_2 = v2_pipeline._apply_tier_snapshot(tmp_path, state)
    assert "cross-verified" not in tier_exports_2
    assert "cross-verified" in state.get("invalidated_tiers", [])


def test_cli_operation_lock_import_and_dry_run_mutex_with_update(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    # 1. CLI operation_lock held -> update_lock must be blocked
    with updater.operation_lock(tmp_path):
        with pytest.raises(updater.UpdateBlockedError):
            with updater._update_lock(tmp_path):
                pass

    # 2. Update lock held -> CLI operation_lock, /api/import, /api/v2/jobs/{jid}/dry-run must be blocked
    app = create_app(cfg_path)
    client = TestClient(app)
    jid = app.state.service.create(inputs=["10.1038/s41467-025-62547-7"], mode="papers")
    app.state.service.store.update_job(jid, "paused")
    pid = app.state.service.store.papers(jid)[0]["id"]
    with updater._update_lock(tmp_path, service=app.state.service, workbench=app.state.workbench):
        with pytest.raises(updater.UpdateBlockedError):
            with updater.operation_lock(tmp_path):
                pass
        imp = client.post(f"/api/import/{pid}?role=paper", files={"file": ("a.pdf", b"%PDF-1.4\n", "application/pdf")})
        assert imp.status_code == 409
        assert app.state.service.store.assets(pid) == []
        dry = client.post(f"/api/v2/jobs/{jid}/dry-run")
        assert dry.status_code == 409


def test_oa_duplicate_links_across_sources_mark_all_finding_sources_ok():
    shared_pdf = "https://europepmc.org/articles/PMC123456?pdf=render"

    class SameLinkNet:
        def get(self, url):
            if "openalex" in url:
                return json.dumps({
                    "doi": "https://doi.org/10.1038/test",
                    "best_oa_location": {"pdf_url": shared_pdf},
                }).encode(), url, {}
            if "unpaywall" in url:
                return json.dumps({
                    "doi": "10.1038/test",
                    "best_oa_location": {"url_for_pdf": shared_pdf},
                }).encode(), url, {}
            if "europepmc" in url:
                return json.dumps({
                    "resultList": {"result": [{
                        "doi": "10.1038/test",
                        "pmcid": "PMC123456",
                        "fullTextUrlList": {"fullTextUrl": [{"documentStyle": "pdf", "availabilityCode": "OA", "url": shared_pdf}]},
                    }]}
                }).encode(), url, {}
            if "semanticscholar" in url:
                return json.dumps({
                    "externalIds": {"DOI": "10.1038/test"},
                    "openAccessPdf": {"url": shared_pdf},
                }).encode(), url, {}
            return b"{}", url, {}

    links, _, _, statuses = discovery.enrich_oa_links("10.1038/test", SameLinkNet())
    assert len(links) == 1
    assert statuses == {"openalex": "ok", "unpaywall": "ok", "europepmc": "ok", "semanticscholar": "ok"}


def test_shared_filter_policy_tightens_legacy_cli_empty_list():
    from precision_molecular_editing.export_editpredict import resolve_allowed_classes
    assert resolve_allowed_classes({}) == ["skeletal_editing"]
    assert resolve_allowed_classes({"allowed_primary_classes": []}) == ["skeletal_editing"]
    assert resolve_allowed_classes({"allowed_primary_classes": ["halogenation"]}) == ["halogenation"]
    assert resolve_allowed_classes({"allowed_primary_classes": [], "allowed_primary_classes_unfiltered": True}) is None


def test_restart_blocks_when_external_cli_holds_shared_lock_and_reverse(tmp_path, monkeypatch):
    import subprocess, sys, time
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setenv("PME_DESKTOP_MODE", "1")
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "pyproject.toml").write_text('[project]\nversion="0.3.6"\n', encoding="utf-8")
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app)

    # 1. Separate Python process holds LOCK_SH on work/update.lock (simulating CLI extraction/download)
    lock_file = tmp_path / "work/update.lock"
    lock_file.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen(
        [sys.executable, "-c",
         f"import fcntl, sys, time; f=open({str(lock_file)!r}, 'a+'); fcntl.flock(f, fcntl.LOCK_SH|fcntl.LOCK_NB); print('LOCKED', flush=True); time.sleep(30)"],
        stdout=subprocess.PIPE, text=True,
    )
    try:
        assert holder.stdout.readline().strip() == "LOCKED"
        assert client.post("/api/system/restart").status_code == 409
    finally:
        holder.terminate()
        holder.wait(timeout=5)

    # 2. Reverse: desktop restart accepted -> holds LOCK_EX -> separate process cannot acquire LOCK_SH
    class FakeTimer:
        def __init__(self, delay, fn): pass
        def start(self): pass
    monkeypatch.setattr("threading.Timer", FakeTimer)
    try:
        assert client.post("/api/system/restart").status_code == 200
        probe = subprocess.run(
            [sys.executable, "-c",
             f"import fcntl, sys; f=open({str(lock_file)!r}, 'a+'); fcntl.flock(f, fcntl.LOCK_SH|fcntl.LOCK_NB)"],
            capture_output=True, text=True,
        )
        assert probe.returncode != 0
    finally:
        updater.clear_restarting(tmp_path)


def test_cli_download_run_blocked_during_update_without_creating_job(tmp_path, monkeypatch):
    from precision_molecular_editing import cli
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env","mode":"papers","inputs":["10.1038/test"]}', encoding="utf-8")

    import sys
    monkeypatch.setattr(sys, "argv", ["pme", "--config", str(cfg_path), "download-run"])
    with updater._update_lock(tmp_path):
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code != 0
    # Ensure no job row was persisted while update lock was held
    svc = Service(dl_config.load(cfg_path))
    assert svc.store.query("SELECT id FROM jobs") == []


def test_v2_concurrent_export_returns_409_immediately_without_deadlock(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app)
    jid = app.state.service.create(inputs=["10.1038/s41467-025-62547-7"], mode="papers")
    v2_root = app.state.workbench.root(jid)
    v2_root.mkdir(parents=True, exist_ok=True)
    (v2_root.parent / "eligible-manifest.json").write_text(
        json.dumps({"papers": [{"id": "p1", "doi": "10.1038/test", "triage": {"status": "eligible_for_extraction"}, "assets": []}]}),
        encoding="utf-8",
    )
    (v2_root / "state.json").write_text(json.dumps({"manifest_hash": "x", "compiled_hashes": {}, "jobs": []}), encoding="utf-8")

    # Hold job-level v2.lock (simulating an active V2 rerun worker): concurrent export/review/resolve must immediately return 409.
    with v2_pipeline.locked(v2_root):
        assert client.post(f"/api/v2/jobs/{jid}/export", json={"tier": "cross-verified"}).status_code == 409
        assert client.post(f"/api/v2/jobs/{jid}/records/r1/review", json={"decision": "reject"}).status_code == 409
        assert client.post(f"/api/v2/conflicts/{jid}/c1/resolve", json={"action": "exclude"}).status_code == 409


def test_legacy_empty_tier_filter_does_not_promote_to_unfiltered_on_snapshot(tmp_path):
    root = tmp_path / "extraction_v2"
    (root / "cross-verified").mkdir(parents=True)
    # Legacy v0.3.5 / v0.3.0 artifact: empty allowed_primary_classes without explicit opt-out flag.
    (root / "cross-verified" / "summary.json").write_text(
        json.dumps({"tier": "cross-verified", "allowed_primary_classes": []}),
        encoding="utf-8",
    )
    legacy_state = {
        "exports_by_tier": {"cross-verified": {"allowed_primary_classes": []}},
    }
    _, tier_exports = v2_pipeline._apply_tier_snapshot(root, legacy_state)
    assert "cross-verified" not in tier_exports
    assert "cross-verified" in (legacy_state.get("invalidated_tiers") or [])

    # Summary-only unfiltered without state confirmation must also stay invalidated.
    (root / "cross-verified" / "summary.json").write_text(
        json.dumps({"tier": "cross-verified", "allowed_primary_classes": [], "allowed_primary_classes_unfiltered": True}),
        encoding="utf-8",
    )
    summary_only_state = {}
    _, tier_exports = v2_pipeline._apply_tier_snapshot(root, summary_only_state)
    assert "cross-verified" not in tier_exports
    assert "cross-verified" in (summary_only_state.get("invalidated_tiers") or [])

    # New explicit opt-out recorded in BOTH state and summary is preserved.
    explicit_state = {
        "exports_by_tier": {
            "cross-verified": {
                "allowed_primary_classes": [],
                "allowed_primary_classes_unfiltered": True,
            }
        }
    }
    _, tier_exports = v2_pipeline._apply_tier_snapshot(root, explicit_state)
    assert tier_exports["cross-verified"]["allowed_primary_classes"] == []
    assert tier_exports["cross-verified"]["allowed_primary_classes_unfiltered"] is True
    assert "invalidated_tiers" not in explicit_state


def test_interrupted_export_followed_by_review_reset_preserves_filter_invalidation(tmp_path, monkeypatch):
    from precision_molecular_editing.extraction_v2 import layout
    from precision_molecular_editing.sources import digest

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    jid = app.state.service.create(inputs=["10.1038/s41467-025-62547-7"], mode="papers")
    v2_root = app.state.workbench.root(jid)
    (v2_root / "cross-verified").mkdir(parents=True, exist_ok=True)
    pdf_path = v2_root.parent / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%test\n")
    pdf_sha = layout.sha(pdf_path)
    triage_rep = {"status": "eligible_for_extraction", "asset_hashes": {"a1": pdf_sha}}
    papers = [
        {
            "id": "p1",
            "doi": "10.1038/test",
            "triage_report": triage_rep,
            "data": {"doi": "10.1038/test", "triage": triage_rep},
            "assets": [
                {
                    "id": "a1",
                    "role": "paper",
                    "path": str(pdf_path),
                    "sha256": pdf_sha,
                    "data": {"identity": {"status": "verified"}, "content_type": "application/pdf"},
                }
            ],
        }
    ]
    manifest_path = v2_root.parent / "eligible-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema": "pme.acquisition.v1",
                "job_id": jid,
                "triage_report": {"profile": {"enabled": True}},
                "papers": papers,
            }
        ),
        encoding="utf-8",
    )

    row = {"reaction_id": "r1", "paper_id": "p1", "primary_class": "oxidation"}
    row["record_hash"] = digest(row)
    (v2_root / "annotations.jsonl").write_text(json.dumps(row) + "\n", encoding="utf-8")
    (v2_root / "chemir.jsonl").write_text(json.dumps({"reaction_id": "r1"}) + "\n", encoding="utf-8")
    hashes = {name: layout.sha(v2_root / name) for name in ("chemir.jsonl", "annotations.jsonl")}

    # Simulate interrupted export: summary.json has skeletal_editing, while state.json still has old unfiltered config.
    (v2_root / "cross-verified" / "summary.json").write_text(
        json.dumps({"tier": "cross-verified", "allowed_primary_classes": ["skeletal_editing"]}),
        encoding="utf-8",
    )
    state = {
        "manifest_hash": digest(layout.manifest_papers(manifest_path)),
        "compiled_hashes": hashes,
        "jobs": [],
        "exports_by_tier": {
            "cross-verified": {
                "allowed_primary_classes": [],
                "allowed_primary_classes_unfiltered": True,
            }
        },
    }
    (v2_root / "state.json").write_text(json.dumps(state), encoding="utf-8")

    app.state.workbench.review_record(jid, "r1", {"decision": "reset"})

    persisted = json.loads((v2_root / "state.json").read_text(encoding="utf-8"))
    assert "cross-verified" in (persisted.get("invalidated_tiers") or [])
    assert "cross-verified" not in (persisted.get("exports_by_tier") or {})
    assert not (v2_root / "cross-verified" / "summary.json").exists()
    # Subsequent conflict resolution snapshot must stay invalidated.
    assert v2_pipeline._snapshot_tier_exports(v2_root, persisted) == {}


def test_desktop_restart_failure_releases_exclusive_lock(tmp_path, monkeypatch):
    from pathlib import Path
    import threading
    from precision_molecular_editing.desktop import RESTART_MARKER

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    monkeypatch.setenv("PME_DESKTOP_MODE", "1")
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")
    client = TestClient(create_app(cfg_path), raise_server_exceptions=False)

    real_write_text = Path.write_text
    fail_once = {"flag": True}

    def flaky_write_text(self, *args, **kwargs):
        if fail_once["flag"] and self.name == RESTART_MARKER:
            fail_once["flag"] = False
            raise OSError("simulated marker write failure")
        return real_write_text(self, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", flaky_write_text)
    resp = client.post("/api/system/restart")
    assert resp.status_code == 500
    assert not (tmp_path / "work" / RESTART_MARKER).exists()

    # Exclusive lock and _RESTARTING_ROOTS must have been released on error.
    updater.assert_no_update_running(tmp_path)
    with updater.operation_lock(tmp_path):
        pass

    # Retry restart now succeeds cleanly (stub Timer so test process does not receive SIGTERM).
    started = []

    class DummyTimer:
        def __init__(self, interval, fn):
            self.interval = interval
            self.fn = fn

        def start(self):
            started.append(self.interval)

    monkeypatch.setattr(threading, "Timer", DummyTimer)
    try:
        retry = client.post("/api/system/restart")
        assert retry.status_code == 200
        assert retry.json()["restarting"] is True
        assert started == [0.25]
    finally:
        updater.clear_restarting(tmp_path)


def test_cli_download_run_does_not_initialize_sqlite_when_update_locked(tmp_path, monkeypatch):
    import sys
    from precision_molecular_editing import cli

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    dl_dir = tmp_path / "outputs/fresh_downloads"
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text(
        json.dumps({"root": "outputs/fresh_downloads", "env_file": ".env", "mode": "papers", "inputs": ["10.1038/test"]}),
        encoding="utf-8",
    )

    monkeypatch.setattr(sys, "argv", ["pme", "--config", str(cfg_path), "download-run"])
    with updater._update_lock(tmp_path):
        with pytest.raises(SystemExit) as exc:
            cli.main()
        assert exc.value.code == 2
        assert not (dl_dir / "acquisition.sqlite3").exists()
        assert not dl_dir.exists()


def test_ui_html_surfaces_batch_limit_deferred_papers():
    from pathlib import Path

    ui_path = Path(dl_config.__file__).resolve().parent / "ui.html"
    html = ui_path.read_text(encoding="utf-8")
    assert "function paperDeferredByBatch(p,job)" in html
    assert "if(d.status==='batch_limit')" in html
    assert "继续下一批" in html
    assert "paperRows(filtered,select,d)" in html
