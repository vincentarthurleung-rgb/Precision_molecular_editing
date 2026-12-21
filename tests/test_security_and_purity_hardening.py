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
    import os
    import threading
    from precision_molecular_editing.desktop import RESTART_MARKER, RESTART_MARKER_TOKEN, is_valid_restart_marker

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    monkeypatch.setenv("PME_DESKTOP_MODE", "1")
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")
    client = TestClient(create_app(cfg_path), raise_server_exceptions=False)

    # 0-byte, truncated, or corrupted non-UTF-8 marker must never be considered valid or raise.
    empty_marker = tmp_path / "work" / "empty_probe"
    empty_marker.parent.mkdir(parents=True, exist_ok=True)
    empty_marker.write_text("", encoding="utf-8")
    assert is_valid_restart_marker(empty_marker) is False
    empty_marker.write_bytes(b"\xff\xfe\x80\x00")
    assert is_valid_restart_marker(empty_marker) is False
    empty_marker.write_text(RESTART_MARKER_TOKEN + "\n", encoding="utf-8")
    assert is_valid_restart_marker(empty_marker) is True

    # Simulate an I/O error right after the temp file is created (before atomic publish).
    real_replace = os.replace
    fail_once = {"flag": True}

    def flaky_replace(src, dst):
        if fail_once["flag"] and str(dst).endswith(RESTART_MARKER):
            fail_once["flag"] = False
            raise OSError("simulated atomic marker publish failure")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", flaky_replace)
    resp = client.post("/api/system/restart")
    assert resp.status_code == 500
    assert not (tmp_path / "work" / RESTART_MARKER).exists()
    assert not list((tmp_path / "work").glob(f"{RESTART_MARKER}.*.tmp"))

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
        marker_path = tmp_path / "work" / RESTART_MARKER
        assert is_valid_restart_marker(marker_path) is True
        assert marker_path.read_text(encoding="utf-8").strip() == RESTART_MARKER_TOKEN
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
    assert 'data-action="continue">继续下一批' in html
    assert "paperRows(filtered,select,d)" in html


def test_repeated_state_write_failure_during_export_and_resolve_never_reverts_filter(tmp_path, monkeypatch):
    from precision_molecular_editing.extraction_v2 import layout
    from precision_molecular_editing.sources import digest

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    job_dir = tmp_path / "outputs/downloads/jobs/j_double_fail"
    v2_root = job_dir / "extraction_v2"
    (v2_root / "cross-verified").mkdir(parents=True, exist_ok=True)

    pdf_path = job_dir / "paper.pdf"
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
    manifest_path = job_dir / "eligible-manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "schema": "pme.acquisition.v1",
                "job_id": "j_double_fail",
                "triage_report": {"profile": {"enabled": True}},
                "papers": papers,
            }
        ),
        encoding="utf-8",
    )

    # Simulate state after interrupted skeletal_editing export: summary.json has skeletal_editing,
    # while state.json still holds the older explicit unfiltered export config.
    (v2_root / "cross-verified" / "summary.json").write_text(
        json.dumps({"tier": "cross-verified", "allowed_primary_classes": ["skeletal_editing"]}),
        encoding="utf-8",
    )
    state = {
        "manifest_hash": digest(layout.manifest_papers(manifest_path)),
        "compiled_hashes": {},
        "mappings": {},
        "audit": [],
        "resolutions": {},
        "ml": {},
        "exports_by_tier": {
            "cross-verified": {
                "allowed_primary_classes": [],
                "allowed_primary_classes_unfiltered": True,
            }
        },
        "jobs": [
            {
                "reaction_id": "r1",
                "paper_id": "p1",
                "paper_doi": "10.1038/test",
                "paper_hash": digest(papers[0]),
                "category": "core_skeletal_editing",
                "conditions": {"reagents": [], "solvents": [], "temperature": "", "time": "", "atmosphere": ""},
                "fact": {
                    "yield_literal": "82%",
                    "performed": True,
                    "observed_properties": [],
                    "evidence_quote": "afforded product in 82% yield",
                    "target_status": "detected",
                },
                "graphs": {
                    "substrate": {
                        "conflict_id": "c1",
                        "image_sha256": "img1",
                        "check": {
                            "status": "structure_conflict",
                            "ocsr": "CCO",
                            "vision": "CC=O",
                            "formula": None,
                            "exact_mass": None,
                        },
                    }
                },
            }
        ],
    }
    (v2_root / "state.json").write_text(json.dumps(state), encoding="utf-8")

    # Persistent state.json write failure during first resolve() must NOT delete summary.json!
    real_atomic_write = v2_pipeline.atomic_write_json
    block_writes = {"flag": True}

    def flaky_atomic_write(path, payload):
        if block_writes["flag"] and path.name == "state.json":
            raise OSError("simulated persistent disk failure")
        return real_atomic_write(path, payload)

    class DummyChemIR:
        def validate(self, record):
            return []

    monkeypatch.setattr(v2_pipeline, "ChemIR", DummyChemIR)
    monkeypatch.setattr(v2_pipeline, "compile_record", lambda row, fact: {"reaction_id": row["reaction_id"]})
    monkeypatch.setattr(v2_pipeline, "atomic_write_json", flaky_atomic_write)
    with pytest.raises(OSError, match="simulated persistent disk failure"):
        v2_pipeline.resolve(v2_root, "c1", "exclude", mapper=object())

    # Conflict evidence in summary.json MUST still be intact on disk!
    assert (v2_root / "cross-verified" / "summary.json").is_file()
    still_on_disk = json.loads((v2_root / "state.json").read_text(encoding="utf-8"))
    assert still_on_disk["jobs"][0].get("excluded") is not True

    # Recover writes and retry resolve(): must persist invalidated_tiers and NEVER auto-export.
    block_writes["flag"] = False
    v2_pipeline.resolve(v2_root, "c1", "exclude", mapper=object())
    final_state = json.loads((v2_root / "state.json").read_text(encoding="utf-8"))
    assert "cross-verified" in (final_state.get("invalidated_tiers") or [])
    assert "cross-verified" not in (final_state.get("exports_by_tier") or {})
    assert not (v2_root / "cross-verified" / "summary.json").exists()
    assert not (v2_root / "cross-verified" / "editpredict_dataset.jsonl").exists()


def test_continue_batch_advances_to_second_paper_when_first_is_partial(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg = dl_config.validate(
        {
            "root": str(tmp_path / "outputs/downloads"),
            "env_file": str(tmp_path / ".env"),
            "mode": "papers",
            "inputs": ["10.1038/first-partial", "10.1038/second-queued"],
            "max_papers": 1,
        }
    )
    svc = Service(cfg)
    jid = svc.create()

    dispatched = []

    def fake_paper(self, job_id, paper, cfg_, net, browser, agent):
        dispatched.append(paper["data"]["doi"])
        if paper["data"]["doi"] == "10.1038/first-partial":
            paper["data"]["paper_status"] = "verified"
            paper["data"]["si_status"] = "not_found_not_proven_absent"
            self.store.update_paper(paper["id"], paper["data"], "partial")
        else:
            paper["data"]["paper_status"] = "verified"
            paper["data"]["si_status"] = "verified"
            self.store.update_paper(paper["id"], paper["data"], "complete")

    monkeypatch.setattr(Service, "_paper", fake_paper)
    monkeypatch.setattr(Service, "_has", lambda self, pid, role: self.store.paper(pid)["status"] == "complete")

    # Batch 1: processes paper 1 (partial), defers paper 2 (queued) -> batch_limit.
    res1 = svc.run(jid)
    assert res1["status"] == "batch_limit"
    assert dispatched == ["10.1038/first-partial"]

    # Clicking "继续下一批" (continue) must advance to paper 2, NOT re-run paper 1!
    svc.control(jid, "continue")
    res2 = svc.run(jid)
    assert dispatched == ["10.1038/first-partial", "10.1038/second-queued"]
    assert res2["status"] == "needs_attention"
    statuses = {p["data"]["doi"]: p["status"] for p in svc.store.papers(jid)}
    assert statuses == {"10.1038/first-partial": "partial", "10.1038/second-queued": "complete"}

    # Even if resume is called while paper 1 is partial and a fresh paper 3 is queued,
    # never-attempted paper 3 must run BEFORE paper 1 is retried (zero starvation).
    svc.store.add_paper(jid, "doi:10.1038/third-fresh", {"doi": "10.1038/third-fresh", "si_urls": []}, selected=True)
    svc.control(jid, "resume")
    res3 = svc.run(jid)
    assert res3["status"] == "batch_limit"
    assert dispatched[-1] == "10.1038/third-fresh"


def test_alternating_resume_and_continue_preserves_fresh_paper_priority(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg = dl_config.validate(
        {
            "root": str(tmp_path / "outputs/downloads"),
            "env_file": str(tmp_path / ".env"),
            "mode": "papers",
            "inputs": ["10.1038/paper-a", "10.1038/paper-b", "10.1038/paper-c"],
            "max_papers": 1,
        }
    )
    svc = Service(cfg)
    jid = svc.create()

    dispatched = []

    def fake_paper(self, job_id, paper, cfg_, net, browser, agent):
        doi_val = paper["data"]["doi"]
        dispatched.append(doi_val)
        if doi_val == "10.1038/paper-a":
            paper["data"]["paper_status"] = "verified"
            paper["data"]["si_status"] = "not_found_not_proven_absent"
            self.store.update_paper(paper["id"], paper["data"], "partial")
        else:
            paper["data"]["paper_status"] = "verified"
            paper["data"]["si_status"] = "verified"
            self.store.update_paper(paper["id"], paper["data"], "complete")

    monkeypatch.setattr(Service, "_paper", fake_paper)
    monkeypatch.setattr(Service, "_has", lambda self, pid, role: self.store.paper(pid)["status"] == "complete")

    # Run 1: A -> partial; B, C queued
    assert svc.run(jid)["status"] == "batch_limit"
    # Click "重试未完成" (resume): B (fresh) must run before A (retried)
    svc.control(jid, "resume")
    assert svc.run(jid)["status"] == "batch_limit"
    # Click "继续下一批" (continue): C (fresh) MUST run before A (already attempted)!
    svc.control(jid, "continue")
    assert svc.run(jid)["status"] == "batch_limit"
    # Next continue: all fresh papers done, now A runs
    svc.control(jid, "continue")
    svc.run(jid)
    assert dispatched == ["10.1038/paper-a", "10.1038/paper-b", "10.1038/paper-c", "10.1038/paper-a"]


def test_stale_export_hidden_and_download_blocked_after_failed_recompile_or_invalidate(tmp_path, monkeypatch):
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
    wb = app.state.workbench
    v2_root = wb.root(jid)
    tier_dir = v2_root / "cross-verified"
    tier_dir.mkdir(parents=True, exist_ok=True)

    pdf_path = v2_root.parent / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%original\n")
    pdf_sha = layout.sha(pdf_path)
    triage_rep = {"status": "eligible_for_extraction", "asset_hashes": {"a1": pdf_sha}}
    papers = [
        {
            "id": "p1",
            "doi": "10.1038/s41467-025-62547-7",
            "triage_report": triage_rep,
            "data": {"doi": "10.1038/s41467-025-62547-7", "triage": triage_rep},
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
    manifest_payload = {
        "schema": "pme.acquisition.v1",
        "job_id": jid,
        "triage_report": {"profile": {"enabled": True}},
        "papers": papers,
    }
    manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")
    manifest_hash = digest(layout.manifest_papers(manifest_path))

    (v2_root / "chemir.jsonl").write_text('{"reaction_id":"r1"}\n', encoding="utf-8")
    (v2_root / "annotations.jsonl").write_text('{"reaction_id":"r1","structure_status":"cross_verified_exact"}\n', encoding="utf-8")
    hashes_v1 = {name: layout.sha(v2_root / name) for name in ("chemir.jsonl", "annotations.jsonl")}

    ds_path = tier_dir / "editpredict_dataset.jsonl"
    ex_path = tier_dir / "excluded.jsonl"
    ds_bytes = b'{"reaction_id":"r1"}\n'
    ex_bytes = b""
    ds_path.write_bytes(ds_bytes)
    ex_path.write_bytes(ex_bytes)
    artifact_hashes = {
        "editpredict_dataset.jsonl": {"sha256": layout.sha(ds_path), "size": len(ds_bytes)},
        "excluded.jsonl": {"sha256": layout.sha(ex_path), "size": len(ex_bytes)},
    }
    state_v1 = {
        "manifest_hash": manifest_hash,
        "compile_id": "comp-v1",
        "compiled_hashes": hashes_v1,
        "exports_by_tier": {
            "cross-verified": {
                "export_id": "exp-v1",
                "allowed_primary_classes": ["skeletal_editing"],
            }
        },
    }
    summary_v1 = {
        "tier": "cross-verified",
        "samples": 1,
        "allowed_primary_classes": ["skeletal_editing"],
        "compile_id": "comp-v1",
        "compiled_hashes": hashes_v1,
        "export_id": "exp-v1",
        "artifact_hashes": artifact_hashes,
    }
    (v2_root / "state.json").write_text(json.dumps(state_v1), encoding="utf-8")
    (tier_dir / "summary.json").write_text(json.dumps(summary_v1), encoding="utf-8")

    # Matching manifest, compilation version, committed export_id, and artifact hashes -> downloadable.
    assert "cross-verified" in wb.exports(v2_root)
    name, payload = wb.download(jid, "cross-verified", "dataset_jsonl")
    assert name == "editpredict_dataset.jsonl" and b"r1" in payload

    # P1 (uncommitted export): summary has new export_id (e.g. state.json write failed) -> hidden & 404.
    (tier_dir / "summary.json").write_text(json.dumps({**summary_v1, "export_id": "exp-uncommitted"}), encoding="utf-8")
    assert wb.exports(v2_root) == {}
    with pytest.raises(KeyError):
        wb.download(jid, "cross-verified", "dataset_jsonl")
    (tier_dir / "summary.json").write_text(json.dumps(summary_v1), encoding="utf-8")
    assert "cross-verified" in wb.exports(v2_root)

    # P1 (artifact file mix-up / tampering): dataset JSONL replaced with different content -> hidden & 404.
    ds_path.write_bytes(b'{"reaction_id":"r1","primary_class":"oxidation"}\n')
    assert wb.exports(v2_root) == {}
    with pytest.raises(KeyError):
        wb.download(jid, "cross-verified", "dataset_jsonl")
    ds_path.write_bytes(ds_bytes)
    assert "cross-verified" in wb.exports(v2_root)

    # P2 (source PDF tampered or paper withdrawn from manifest): hidden & 404.
    pdf_path.write_bytes(b"%PDF-1.4\n%tampered\n")
    assert wb.exports(v2_root) == {}
    with pytest.raises(KeyError):
        wb.download(jid, "cross-verified", "dataset_jsonl")
    pdf_path.write_bytes(b"%PDF-1.4\n%original\n")
    assert "cross-verified" in wb.exports(v2_root)

    manifest_path.write_text(json.dumps({**manifest_payload, "papers": []}), encoding="utf-8")
    assert wb.exports(v2_root) == {}
    with pytest.raises(KeyError):
        wb.download(jid, "cross-verified", "dataset_jsonl")
    manifest_path.write_text(json.dumps(manifest_payload), encoding="utf-8")
    assert "cross-verified" in wb.exports(v2_root)

    # Failure scenario 1: annotations.jsonl overwritten with structure_conflict, state.json write failed.
    (v2_root / "annotations.jsonl").write_text('{"reaction_id":"r1","structure_status":"structure_conflict"}\n', encoding="utf-8")
    assert wb.exports(v2_root) == {}
    with pytest.raises(KeyError):
        wb.download(jid, "cross-verified", "dataset_jsonl")

    # Failure scenario 2: state.json updated to comp-v2 with new hashes, but invalidate() failed to delete old summary.json.
    hashes_v2 = {name: layout.sha(v2_root / name) for name in ("chemir.jsonl", "annotations.jsonl")}
    (v2_root / "state.json").write_text(
        json.dumps({**state_v1, "compile_id": "comp-v2", "compiled_hashes": hashes_v2}),
        encoding="utf-8",
    )
    assert wb.exports(v2_root) == {}
    with pytest.raises(KeyError):
        wb.download(jid, "cross-verified", "dataset_jsonl")


def test_clear_jobs_endpoint_and_raised_batch_limits(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    # Raised limits validate cleanly.
    validated = dl_config.validate({"max_papers": 500, "max_results": 500, "max_calls": 10000, "max_total_tokens": 100000000})
    assert validated["max_papers"] == 500 and validated["max_results"] == 500

    app = create_app(cfg_path)
    client = TestClient(app)
    jid1 = app.state.service.create(inputs=["10.1038/s41467-025-62547-7"], mode="papers")
    jid2 = app.state.service.create(inputs=["10.1038/s41467-025-99999-9"], mode="papers")

    # Write a real triage_decisions row on jid1 to verify FK-safe deletion order (no HTTP 500).
    paper1 = app.state.service.store.papers(jid1)[0]
    app.state.service.store.decide(paper1, {"status": "pre_rejected", "code": "reject_review", "reason": "review"}, selected=False, status="complete")

    job1_dir = app.state.service.store.root / "jobs" / jid1
    job1_dir.mkdir(parents=True, exist_ok=True)
    (job1_dir / "marker.txt").write_text("old", encoding="utf-8")

    # Mark jid2 as already having V2 extraction artifacts -> must be protected by default clear.
    job2_v2 = app.state.service.store.root / "jobs" / jid2 / "extraction_v2"
    job2_v2.mkdir(parents=True, exist_ok=True)

    # Blocked with 409 when an external CLI/worker holds shared operation_lock (LOCK_SH).
    with updater.operation_lock(tmp_path):
        assert client.post("/api/jobs/clear").status_code == 409
    assert len(client.get("/api/jobs").json()) == 2

    # Clears jid1 (including triage_decisions) while protecting jid2 with V2 artifacts.
    resp = client.post("/api/jobs/clear")
    assert resp.status_code == 200
    body = resp.json()
    assert body["cleared"] is True
    assert body["removed_jobs"] == 1
    assert body["skipped_extracted"] == 1
    assert [j["id"] for j in client.get("/api/jobs").json()] == [jid2]
    assert not job1_dir.exists()
    assert job2_v2.exists()


def test_peripheral_profile_target_match_distinguishes_skeletal_from_peripheral():
    periph_profile = {"target_domain": "peripheral_molecular_editing", "target_bond_edits": ["C-O"]}
    skel_profile = {"target_domain": "molecular_skeletal_editing", "target_bond_edits": ["C-O"]}

    skeletal_only = {"skeletal_editing_match": "exact", "bond_edit_types": ["C-O"]}
    peripheral_exact = {"skeletal_editing_match": "none", "peripheral_editing_match": "exact", "bond_edit_types": ["C-O"]}

    assert triage.target_match(skeletal_only, skel_profile) is True
    assert triage.target_match(skeletal_only, periph_profile) is False
    assert triage.target_match(peripheral_exact, periph_profile) is True
    assert triage.target_match(peripheral_exact, skel_profile) is False


def test_review_inputs_verification_and_corrupted_summary_isolation(tmp_path, monkeypatch):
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
    wb = app.state.workbench
    v2_root = wb.root(jid)
    (v2_root / "cross-verified").mkdir(parents=True, exist_ok=True)
    (v2_root / "human-reviewed").mkdir(parents=True, exist_ok=True)

    pdf_path = v2_root.parent / "paper.pdf"
    pdf_path.write_bytes(b"%PDF-1.4\n%ok\n")
    pdf_sha = layout.sha(pdf_path)
    triage_rep = {"status": "eligible_for_extraction", "asset_hashes": {"a1": pdf_sha}}
    papers = [
        {
            "id": "p1",
            "doi": "10.1038/s41467-025-62547-7",
            "triage_report": triage_rep,
            "data": {"doi": "10.1038/s41467-025-62547-7", "triage": triage_rep},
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
        json.dumps({"schema": "pme.acquisition.v1", "job_id": jid, "triage_report": {"profile": {"enabled": True}}, "papers": papers}),
        encoding="utf-8",
    )
    (v2_root / "chemir.jsonl").write_text('{"reaction_id":"r1"}\n', encoding="utf-8")
    (v2_root / "annotations.jsonl").write_text('{"reaction_id":"r1"}\n', encoding="utf-8")
    rev_path = (v2_root / "reviewed_records.jsonl").resolve()
    rev_bytes = b'{"reaction_id":"r1","curation_status":"reviewed"}\n'
    rev_path.write_bytes(rev_bytes)
    hashes = {name: layout.sha(v2_root / name) for name in ("chemir.jsonl", "annotations.jsonl")}

    state = {
        "manifest_hash": digest(layout.manifest_papers(manifest_path)),
        "compile_id": "c1",
        "compiled_hashes": hashes,
        "exports_by_tier": {
            "cross-verified": {"export_id": "e-cv", "allowed_primary_classes": ["skeletal_editing"]},
            "human-reviewed": {"export_id": "e-hr", "allowed_primary_classes": ["skeletal_editing"]},
        },
    }
    (v2_root / "state.json").write_text(json.dumps(state), encoding="utf-8")

    for tier, exp_id in (("cross-verified", "e-cv"), ("human-reviewed", "e-hr")):
        td = v2_root / tier
        (td / "editpredict_dataset.jsonl").write_bytes(b'{"reaction_id":"r1"}\n')
        (td / "excluded.jsonl").write_bytes(b"")
        art = {
            "editpredict_dataset.jsonl": {"sha256": layout.sha(td / "editpredict_dataset.jsonl"), "size": 21},
            "excluded.jsonl": {"sha256": layout.sha(td / "excluded.jsonl"), "size": 0},
        }
        review_inputs = {"human_excluded": {"exists": False, "sha256": None, "size": 0}}
        if tier == "human-reviewed":
            review_inputs["reviewed_records"] = {
                "exists": True,
                "sha256": layout.sha(rev_path),
                "size": len(rev_bytes),
                "path": str(rev_path),
            }
        (td / "summary.json").write_text(
            json.dumps(
                {
                    "tier": tier,
                    "samples": 1,
                    "allowed_primary_classes": ["skeletal_editing"],
                    "compile_id": "c1",
                    "compiled_hashes": hashes,
                    "export_id": exp_id,
                    "artifact_hashes": art,
                    "review_inputs": review_inputs,
                }
            ),
            encoding="utf-8",
        )

    assert set(wb.exports(v2_root)) == {"cross-verified", "human-reviewed"}

    # Deleting reviewed_records.jsonl invalidates human-reviewed ONLY; cross-verified remains valid.
    rev_path.unlink()
    assert set(wb.exports(v2_root)) == {"cross-verified"}
    with pytest.raises(KeyError):
        wb.download(jid, "human-reviewed", "dataset_jsonl")
    rev_path.write_bytes(rev_bytes)
    assert set(wb.exports(v2_root)) == {"cross-verified", "human-reviewed"}

    # Adding human_excluded.jsonl invalidates BOTH tiers.
    (v2_root / "human_excluded.jsonl").write_text('{"reaction_id":"r1"}\n', encoding="utf-8")
    assert wb.exports(v2_root) == {}
    (v2_root / "human_excluded.jsonl").unlink()
    assert set(wb.exports(v2_root)) == {"cross-verified", "human-reviewed"}

    # Truncating/corrupting cross-verified/summary.json hides ONLY cross-verified; human-reviewed stays downloadable.
    (v2_root / "cross-verified" / "summary.json").write_text("{corrupted", encoding="utf-8")
    assert set(wb.exports(v2_root)) == {"human-reviewed"}
    name, payload = wb.download(jid, "human-reviewed", "dataset_jsonl")
    assert name == "editpredict_dataset.jsonl" and b"r1" in payload


def test_resubmit_reused_job_refreshes_budget_and_blocks_running_conflict(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_a = dl_config.validate(
        {
            "root": str(tmp_path / "outputs/downloads"),
            "env_file": str(tmp_path / ".env"),
            "mode": "papers",
            "inputs": ["10.1038/p1", "10.1038/p2", "10.1038/p3"],
            "max_papers": 1,
            "agent_enabled": False,
            "max_calls": 0,
        }
    )
    svc = Service(cfg_a)
    jid = svc.create()
    # Simulate resume overwriting jobs.config to wider/unlimited budget B while keeping signature A.
    cfg_b = {**cfg_a, "max_papers": 0, "agent_enabled": True, "max_calls": 30}
    svc.store.execute("UPDATE jobs SET config=? WHERE id=?", (json.dumps(cfg_b), jid))

    # If the job is currently running with different config B, resubmitting A must raise UpdateBlockedError (409).
    with pytest.raises(updater.UpdateBlockedError):
        svc.create(active_job_ids={jid})

    # When idle, resubmitting A must restore exact config A instead of keeping stale B.
    reused = svc.create()
    assert reused == jid
    effective = svc.store.job(jid)["config"]
    assert effective["max_papers"] == 1
    assert effective["agent_enabled"] is False
    assert effective["max_calls"] == 0


def test_cli_legacy_default_resume_and_explicit_zero_separation(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / ".env").write_text("", encoding="utf-8")
    base = {
        "root": str(tmp_path / "outputs/downloads"),
        "env_file": str(tmp_path / ".env"),
        "mode": "papers",
        "inputs": ["10.1038/legacy-1", "10.1038/legacy-2"],
    }
    legacy_svc = Service(dl_config.validate({**base, "max_papers": 200, "max_results": 200}))
    legacy_jid = legacy_svc.create()

    # Omitted limits in upgraded CLI config -> matches unique legacy (200, 200) job and resumes it.
    new_svc = Service(dl_config.validate(base))
    resumed_jid = new_svc.create(legacy_default_pairs=((200, 200), (5, 20)))
    assert resumed_jid == legacy_jid

    # Explicit 0, 0 (legacy_default_pairs=()) must NOT silently merge with a separate legacy job.
    legacy2_svc = Service(dl_config.validate({**base, "inputs": ["10.1038/legacy-3"], "max_papers": 200, "max_results": 200}))
    legacy2_jid = legacy2_svc.create()
    explicit_zero_svc = Service(dl_config.validate({**base, "inputs": ["10.1038/legacy-3"], "max_papers": 0, "max_results": 0}))
    explicit_jid = explicit_zero_svc.create(legacy_default_pairs=())
    assert explicit_jid != legacy2_jid


def test_unlimited_discovery_keeps_all_60_scholar_cards_and_store_avoids_n_plus_one(tmp_path, monkeypatch):
    from types import SimpleNamespace

    # 1. Unlimited smart discovery must not truncate a 60-card Scholar page at 50.
    cards_html = "".join(
        f'<div class="gs_r gs_or gs_scl"><h3 class="gs_rt"><a href="https://doi.org/10.1038/s-{i}">Paper {i}</a></h3></div>'
        for i in range(60)
    )

    class EmptyNet:
        def get(self, url):
            raise RuntimeError("offline")

    class FakeBrowser:
        def __init__(self):
            self.page = SimpleNamespace(content=lambda: cards_html)

        def snapshot(self, url):
            return SimpleNamespace(url=url)

    found = discovery.discover("skeletal editing", 0, EmptyNet(), FakeBrowser(), lambda *a: None, lambda: None)
    assert len(found) == 60

    # 2. Store.papers(jid) and Store.paper(pid) must be O(1) queries, not O(N) / O(N^2).
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg = dl_config.validate(
        {
            "root": str(tmp_path / "outputs/downloads"),
            "env_file": str(tmp_path / ".env"),
            "mode": "papers",
            "inputs": [f"10.1038/batch-{i}" for i in range(40)],
        }
    )
    svc = Service(cfg)
    jid = svc.create()
    pid = svc.store.papers(jid)[0]["id"]

    calls = []
    real_query = svc.store.query

    def counting_query(sql, params=()):
        calls.append(sql)
        return real_query(sql, params)

    monkeypatch.setattr(svc.store, "query", counting_query)
    batch_rows = svc.store.papers(jid)
    assert len(batch_rows) == 40
    assert len(calls) == 2

    calls.clear()
    single = svc.store.paper(pid)
    assert single["id"] == pid
    assert len(calls) == 2

    # 3. Settings UI must guard empty numeric limit inputs instead of coercing "" to 0.
    from pathlib import Path
    ui_html = (Path(dl_config.__file__).resolve().parent / "ui.html").read_text(encoding="utf-8")
    assert "function readNonEmptyInt(sel,label)" in ui_html


def test_delete_single_job_endpoint_respects_locks_v2_protection_and_fk_order(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app)
    jid1 = app.state.service.create(inputs=["10.1038/del-1"], mode="papers")
    jid2 = app.state.service.create(inputs=["10.1038/del-2"], mode="papers")

    # Add triage_decisions row + job dir on jid1.
    p1 = app.state.service.store.papers(jid1)[0]
    app.state.service.store.decide(p1, {"status": "pre_rejected", "code": "reject_review", "reason": "review"}, selected=False, status="complete")
    j1_dir = app.state.service.store.root / "jobs" / jid1
    j1_dir.mkdir(parents=True, exist_ok=True)
    (j1_dir / "note.txt").write_text("tmp", encoding="utf-8")

    # Add extraction_v2 on jid2.
    j2_v2 = app.state.service.store.root / "jobs" / jid2 / "extraction_v2"
    j2_v2.mkdir(parents=True, exist_ok=True)

    # Blocked with 409 when CLI/update holds operation_lock.
    with updater.operation_lock(tmp_path):
        assert client.delete(f"/api/jobs/{jid1}").status_code == 409

    # Blocked with 409 when job is running.
    app.state.service.store.update_job(jid1, "running")
    assert client.delete(f"/api/jobs/{jid1}").status_code == 409
    app.state.service.store.update_job(jid1, "complete")

    # Deleting jid1 succeeds and leaves jid2 untouched.
    r1 = client.delete(f"/api/jobs/{jid1}")
    assert r1.status_code == 200
    assert r1.json() == {"deleted": True, "id": jid1, "removed_asset_records": 0}
    assert not j1_dir.exists()
    assert [j["id"] for j in client.get("/api/jobs").json()] == [jid2]
    assert client.delete(f"/api/jobs/{jid1}").status_code == 404

    # Deleting a job with registered assets requires explicit include_assets=true confirmation.
    import io
    from pypdf import PdfWriter
    pdf_buf = io.BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(pdf_buf)
    jid3 = app.state.service.create(inputs=["10.1038/del-3"], mode="papers")
    p3 = app.state.service.store.papers(jid3)[0]
    app.state.service.import_file(p3["id"], "paper", pdf_buf.getvalue(), "del3.pdf")
    r3_blocked = client.delete(f"/api/jobs/{jid3}")
    assert r3_blocked.status_code == 400
    assert "已登记 1 个" in r3_blocked.json()["detail"]
    r3_ok = client.delete(f"/api/jobs/{jid3}?include_assets=true")
    assert r3_ok.status_code == 200
    assert r3_ok.json()["removed_asset_records"] == 1

    # Deleting jid2 without include_extracted is refused (400), succeeds with include_extracted=true.
    assert client.delete(f"/api/jobs/{jid2}").status_code == 400
    r2 = client.delete(f"/api/jobs/{jid2}?include_extracted=true")
    assert r2.status_code == 200
    assert not j2_v2.exists()
    assert client.get("/api/jobs").json() == []


def test_cli_job_id_resume_applies_current_budget_and_single_omitted_limit_resumes_legacy(tmp_path, monkeypatch):
    import sys
    from precision_molecular_editing import cli

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")

    # 1. --job-id resume must apply current stricter budget & agent_enabled=False instead of stale unlimited config.
    wide_cfg = dl_config.validate(
        {
            "root": "outputs/downloads",
            "env_file": ".env",
            "mode": "papers",
            "inputs": ["10.1038/j1", "10.1038/j2", "10.1038/j3"],
            "max_papers": 0,
            "max_calls": 30,
            "agent_enabled": True,
        }
    )
    svc = Service(wide_cfg)
    jid = svc.create()

    strict_cfg_path = tmp_path / "configs/strict.json"
    strict_cfg_path.write_text(
        json.dumps(
            {
                "root": "outputs/downloads",
                "env_file": ".env",
                "mode": "papers",
                "inputs": ["10.1038/j1", "10.1038/j2", "10.1038/j3"],
                "max_papers": 1,
                "max_calls": 0,
                "agent_enabled": False,
            }
        ),
        encoding="utf-8",
    )
    observed = {}

    def fake_inner_run(self, job_id, directory):
        observed["cfg"] = self.store.job(job_id)["config"]
        return {"id": job_id, "status": "complete"}

    monkeypatch.setattr(Service, "_run", fake_inner_run)
    monkeypatch.setattr(sys, "argv", ["pme", "--config", str(strict_cfg_path), "download-run", "--job-id", jid])
    assert cli.main() == 0
    assert observed["cfg"]["max_papers"] == 1
    assert observed["cfg"]["max_calls"] == 0
    assert observed["cfg"]["agent_enabled"] is False

    # 2. Omitting only ONE limit field (max_results or max_papers) still resumes the unique legacy v0.3.16 job.
    legacy_one = Service(
        dl_config.validate(
            {
                "root": "outputs/downloads",
                "env_file": ".env",
                "mode": "papers",
                "inputs": ["10.1038/single-omit-a"],
                "max_papers": 10,
                "max_results": 200,
            }
        )
    ).create()
    single_omit_path = tmp_path / "configs/single_omit.json"
    single_omit_path.write_text(
        json.dumps(
            {
                "root": "outputs/downloads",
                "env_file": ".env",
                "mode": "papers",
                "inputs": ["10.1038/single-omit-a"],
                "max_papers": 10,
            }
        ),
        encoding="utf-8",
    )
    seen_jid = {}

    def capture_inner_run(self, job_id, directory):
        seen_jid["id"] = job_id
        return {"id": job_id, "status": "complete"}

    monkeypatch.setattr(Service, "_run", capture_inner_run)
    monkeypatch.setattr(sys, "argv", ["pme", "--config", str(single_omit_path), "download-run"])
    assert cli.main() == 0
    assert seen_jid["id"] == legacy_one


def test_busy_cli_job_id_resume_makes_zero_db_mutations_when_worker_locked(tmp_path, monkeypatch):
    import fcntl
    import sys
    from precision_molecular_editing import cli

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")

    strict_cfg = dl_config.validate(
        {
            "root": "outputs/downloads",
            "env_file": ".env",
            "mode": "papers",
            "inputs": ["10.1038/busy-1"],
            "max_papers": 1,
            "max_calls": 0,
            "agent_enabled": False,
        }
    )
    svc = Service(strict_cfg)
    jid = svc.create()
    svc.control(jid, "pause")
    events_before = len(svc.store.events(jid))

    wide_cfg_path = tmp_path / "configs/wide.json"
    wide_cfg_path.write_text(
        json.dumps(
            {
                "root": "outputs/downloads",
                "env_file": ".env",
                "mode": "papers",
                "inputs": ["10.1038/busy-1"],
                "max_papers": 0,
                "max_calls": 30,
                "agent_enabled": True,
            }
        ),
        encoding="utf-8",
    )

    job_dir = svc.store.root / "jobs" / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    with (job_dir / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(sys, "argv", ["pme", "--config", str(wide_cfg_path), "download-run", "--job-id", jid])
        rc = cli.main()
        assert rc == 2
        after = svc.store.job(jid)
        assert after["status"] == "paused"
        assert after["control"] == "pause"
        assert after["config"]["max_papers"] == 1
        assert after["config"]["max_calls"] == 0
        assert after["config"]["agent_enabled"] is False
        assert len(svc.store.events(jid)) == events_before


def test_delete_job_enforces_include_assets_independently_and_legacy_excludes_cancelled(tmp_path, monkeypatch):
    import io
    import sys
    from pypdf import PdfWriter
    from precision_molecular_editing import cli

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app)
    jid = app.state.service.create(inputs=["10.1038/both-flags"], mode="papers")
    p = app.state.service.store.papers(jid)[0]
    buf = io.BytesIO()
    w = PdfWriter()
    w.add_blank_page(width=72, height=72)
    w.write(buf)
    app.state.service.import_file(p["id"], "paper", buf.getvalue(), "both.pdf")
    v2_dir = app.state.service.store.root / "jobs" / jid / "extraction_v2"
    v2_dir.mkdir(parents=True, exist_ok=True)

    # All 3 partial/false combinations MUST be refused with 400; only both True succeeds.
    assert client.delete(f"/api/jobs/{jid}").status_code == 400
    assert client.delete(f"/api/jobs/{jid}?include_extracted=true&include_assets=false").status_code == 400
    assert client.delete(f"/api/jobs/{jid}?include_extracted=false&include_assets=true").status_code == 400
    assert len(app.state.service.store.papers(jid)[0]["assets"]) == 1
    assert client.delete(f"/api/jobs/{jid}?include_extracted=true&include_assets=true").status_code == 200

    # Cross-product (5, 200) and cancelled (200, 200) jobs must NOT be implicitly hijacked by omitted-limit CLI.
    custom_jid = Service(
        dl_config.validate(
            {
                "root": "outputs/downloads",
                "env_file": ".env",
                "mode": "papers",
                "inputs": ["10.1038/custom-cross"],
                "max_papers": 5,
                "max_results": 200,
            }
        )
    ).create()
    cancelled_svc = Service(
        dl_config.validate(
            {
                "root": "outputs/downloads",
                "env_file": ".env",
                "mode": "papers",
                "inputs": ["10.1038/cancelled-legacy"],
                "max_papers": 200,
                "max_results": 200,
            }
        )
    )
    cancelled_jid = cancelled_svc.create()
    cancelled_svc.control(cancelled_jid, "cancel")

    dispatched_ids = []
    monkeypatch.setattr(Service, "run", lambda self, j, **kw: (dispatched_ids.append(j), {"id": j, "status": "complete"})[1])
    for doi_val, forbidden_id in (("10.1038/custom-cross", custom_jid), ("10.1038/cancelled-legacy", cancelled_jid)):
        p_cfg = tmp_path / f"configs/{doi_val.split('/')[-1]}.json"
        p_cfg.write_text(
            json.dumps({"root": "outputs/downloads", "env_file": ".env", "mode": "papers", "inputs": [doi_val]}),
            encoding="utf-8",
        )
        monkeypatch.setattr(sys, "argv", ["pme", "--config", str(p_cfg), "download-run"])
        assert cli.main() == 0
        assert dispatched_ids[-1] != forbidden_id


def test_web_resume_continue_and_cli_auto_resume_respect_external_worker_lock(tmp_path, monkeypatch):
    import fcntl
    import sys
    from precision_molecular_editing import cli

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env","max_papers":0,"max_results":0}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app)
    jid = app.state.service.create(inputs=["10.1038/ext-lock-1"], mode="papers")
    app.state.service.control(jid, "pause")
    app.state.service.cfg["max_papers"] = 3
    events_before = len(app.state.service.store.events(jid))

    job_dir = app.state.service.store.root / "jobs" / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    with (job_dir / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Web resume & continue must return 409 with zero DB/control/config/event mutation.
        assert client.post(f"/api/jobs/{jid}/resume").status_code == 409
        assert client.post(f"/api/jobs/{jid}/continue").status_code == 409
        row = app.state.service.store.job(jid)
        assert row["status"] == "paused"
        assert row["control"] == "pause"
        assert row["config"]["max_papers"] == 0
        assert len(app.state.service.store.events(jid)) == events_before
        # Pause/cancel must still be accepted even while worker holds lock.
        assert client.post(f"/api/jobs/{jid}/pause").status_code == 200

    # Ordinary CLI auto-resume of legacy (200, 200) job while worker.lock is held must also make zero DB mutations.
    legacy_svc = Service(
        dl_config.validate(
            {
                "root": "outputs/downloads",
                "env_file": ".env",
                "mode": "papers",
                "inputs": ["10.1038/auto-busy-1"],
                "max_papers": 200,
                "max_results": 200,
            }
        )
    )
    legacy_jid = legacy_svc.create()
    legacy_svc.control(legacy_jid, "pause")
    legacy_events = len(legacy_svc.store.events(legacy_jid))
    cli_cfg_path = tmp_path / "configs/auto_busy.json"
    cli_cfg_path.write_text(
        json.dumps({"root": "outputs/downloads", "env_file": ".env", "mode": "papers", "inputs": ["10.1038/auto-busy-1"]}),
        encoding="utf-8",
    )
    legacy_dir = legacy_svc.store.root / "jobs" / legacy_jid
    legacy_dir.mkdir(parents=True, exist_ok=True)
    with (legacy_dir / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        monkeypatch.setattr(sys, "argv", ["pme", "--config", str(cli_cfg_path), "download-run"])
        assert cli.main() == 2
        after = legacy_svc.store.job(legacy_jid)
        assert after["status"] == "paused"
        assert after["control"] == "pause"
        assert after["config"]["max_papers"] == 200
        assert after["config"]["max_results"] == 200
        assert len(legacy_svc.store.events(legacy_jid)) == legacy_events


def test_clear_jobs_requires_explicit_include_assets_independently_of_include_extracted(tmp_path, monkeypatch):
    import io
    from pypdf import PdfWriter

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app)
    buf = io.BytesIO()
    w = PdfWriter()
    w.add_blank_page(width=72, height=72)
    w.write(buf)
    pdf_bytes = buf.getvalue()

    j_plain = app.state.service.create(inputs=["10.1038/clr-a"], mode="papers")
    p_plain = app.state.service.store.papers(j_plain)[0]
    app.state.service.import_file(p_plain["id"], "paper", pdf_bytes, "a.pdf")

    j_v2 = app.state.service.create(inputs=["10.1038/clr-b"], mode="papers")
    p_v2 = app.state.service.store.papers(j_v2)[0]
    app.state.service.import_file(p_v2["id"], "paper", pdf_bytes, "b.pdf")
    (app.state.service.store.root / "jobs" / j_v2 / "extraction_v2").mkdir(parents=True, exist_ok=True)

    # Omitting include_assets (even with include_extracted=true) must protect both asset-bearing jobs.
    r1 = client.post("/api/jobs/clear?include_extracted=true")
    assert r1.status_code == 200
    assert r1.json()["removed_jobs"] == 0
    assert r1.json()["skipped_assets"] == 2

    # Explicit include_assets=false also protects both.
    r2 = client.post("/api/jobs/clear?include_extracted=true&include_assets=false")
    assert r2.status_code == 200
    assert r2.json()["removed_jobs"] == 0
    assert r2.json()["skipped_assets"] == 2

    # Explicit include_assets=true + include_extracted=true clears both.
    r3 = client.post("/api/jobs/clear?include_extracted=true&include_assets=true")
    assert r3.status_code == 200
    assert r3.json()["removed_jobs"] == 2
    assert client.get("/api/jobs").json() == []


def test_select_delete_clear_respect_worker_lock_and_pool_submit_failure_rolls_back(tmp_path, monkeypatch):
    import fcntl
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env","max_papers":0,"max_results":0}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app, raise_server_exceptions=False)
    jid = app.state.service.create(topic="skeletal editing C-O", mode="topic")
    p1 = app.state.service.store.add_paper(jid, "doi:10.1038/sel-1", {"doi": "10.1038/sel-1", "si_urls": []}, selected=False)
    p2 = app.state.service.store.add_paper(jid, "doi:10.1038/sel-2", {"doi": "10.1038/sel-2", "si_urls": []}, selected=False)
    app.state.service.store.update_job(jid, "awaiting_selection")

    # 1. While external worker holds worker.lock: select, delete, and clear MUST all return 409 with zero mutations.
    job_dir = app.state.service.store.root / "jobs" / jid
    job_dir.mkdir(parents=True, exist_ok=True)
    with (job_dir / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert client.post(f"/api/jobs/{jid}/select", json={"paper_ids": [p1]}).status_code == 409
        assert client.delete(f"/api/jobs/{jid}").status_code == 409
        assert client.post("/api/jobs/clear").status_code == 409
        assert app.state.service.store.job(jid)["status"] == "awaiting_selection"
        assert all(not p["selected"] for p in app.state.service.store.papers(jid))

    # 2. If pool.submit fails during resume, job status, control, config, and events MUST remain untouched and lock released.
    app.state.service.control(jid, "pause")
    app.state.service.cfg["max_papers"] = 3
    events_before = len(app.state.service.store.events(jid))

    def broken_submit(self, *args, **kwargs):
        raise RuntimeError("simulated executor shutdown")

    monkeypatch.setattr(ThreadPoolExecutor, "submit", broken_submit)
    resp = client.post(f"/api/jobs/{jid}/resume")
    assert resp.status_code == 500
    after = app.state.service.store.job(jid)
    assert after["status"] == "paused"
    assert after["control"] == "pause"
    assert after["config"]["max_papers"] == 0
    assert len(app.state.service.store.events(jid)) == events_before
    # Lock must have been released on submit failure.
    probe = app.state.service._acquire_worker_lock(jid)
    assert probe is not None
    app.state.service._release_worker_lock(probe)


def test_create_handoff_submit_rollback_atomic_resume_and_saturated_pool_select(tmp_path, monkeypatch):
    import threading
    from concurrent.futures import ThreadPoolExecutor

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env","max_papers":0,"max_results":0}', encoding="utf-8")

    # 1. pool.submit failure on POST /api/jobs leaves zero DB rows and zero job directories.
    app = create_app(cfg_path)
    client = TestClient(app, raise_server_exceptions=False)
    real_submit = ThreadPoolExecutor.submit

    def fail_submit(self, *args, **kwargs):
        raise RuntimeError("pool rejected")

    monkeypatch.setattr(ThreadPoolExecutor, "submit", fail_submit)
    r_fail = client.post("/api/jobs", json={"mode": "papers", "inputs": ["10.1038/new-fail"]})
    assert r_fail.status_code == 500
    assert app.state.service.store.query("SELECT id FROM jobs") == []
    assert app.state.service.store.query("SELECT id FROM papers") == []
    jobs_root = app.state.service.store.root / "jobs"
    assert not jobs_root.exists() or list(jobs_root.iterdir()) == []
    monkeypatch.setattr(ThreadPoolExecutor, "submit", real_submit)

    # 2. New job holds worker.lock across handoff so concurrent delete returns 409.
    entered = threading.Event()
    release = threading.Event()

    def slow_run(self, jid, **kw):
        entered.set()
        release.wait(timeout=5)
        self._release_worker_lock(kw.get("worker_lock"))
        return {"id": jid, "status": "complete"}

    monkeypatch.setattr(Service, "run", slow_run)
    r_new = client.post("/api/jobs", json={"mode": "papers", "inputs": ["10.1038/handoff-new"]})
    assert r_new.status_code == 200
    new_jid = r_new.json()["id"]
    assert entered.wait(timeout=3)
    # Independent Service instance (simulating second process) must get UpdateBlockedError on delete_job.
    other_svc = Service(dl_config.load(cfg_path))
    with pytest.raises(updater.UpdateBlockedError):
        other_svc.delete_job(new_jid)
    release.set()

    # 3. Mid-transaction failure during resume_settings event rolls back control, status, config, and events.
    jid_res = app.state.service.create(inputs=["10.1038/tx-resume"], mode="papers")
    app.state.service.control(jid_res, "pause")
    app.state.service.cfg["max_papers"] = 3
    events_before = len(app.state.service.store.events(jid_res))
    app.state.service.store.execute(
        "CREATE TRIGGER fail_resume_settings BEFORE INSERT ON events "
        "WHEN NEW.stage='resume_settings' BEGIN SELECT RAISE(ABORT, 'simulated event write failure'); END"
    )
    try:
        r_tx = client.post(f"/api/jobs/{jid_res}/resume")
        assert r_tx.status_code == 500
        row = app.state.service.store.job(jid_res)
        assert row["status"] == "paused"
        assert row["control"] == "pause"
        assert row["config"]["max_papers"] == 0
        assert len(app.state.service.store.events(jid_res)) == events_before
    finally:
        app.state.service.store.execute("DROP TRIGGER IF EXISTS fail_resume_settings")

    # 4. Saturated thread pool + invalid empty select does NOT hold worker.lock; immediate valid select succeeds (200).
    blocker = threading.Event()
    started_count = {"n": 0}
    started_ev = threading.Event()

    def block_worker(self, jid, **kw):
        started_count["n"] += 1
        if started_count["n"] >= 2:
            started_ev.set()
        blocker.wait(timeout=5)
        self._release_worker_lock(kw.get("worker_lock"))
        return {"id": jid, "status": "complete"}

    monkeypatch.setattr(Service, "run", block_worker)
    app2 = create_app(cfg_path)
    client2 = TestClient(app2, raise_server_exceptions=False)
    try:
        client2.post("/api/jobs", json={"mode": "papers", "inputs": ["10.1038/sat-1"]})
        client2.post("/api/jobs", json={"mode": "papers", "inputs": ["10.1038/sat-2"]})
        assert started_ev.wait(timeout=3)

        jid_sel = app2.state.service.create(topic="skeletal editing sat", mode="topic")
        pid_sel = app2.state.service.store.add_paper(jid_sel, "doi:10.1038/sat-3", {"doi": "10.1038/sat-3", "si_urls": []}, selected=False)
        app2.state.service.store.update_job(jid_sel, "awaiting_selection")

        assert client2.post(f"/api/jobs/{jid_sel}/select", json={"paper_ids": []}).status_code == 400
        assert client2.post(f"/api/jobs/{jid_sel}/select", json={"paper_ids": [pid_sel]}).status_code == 200
    finally:
        blocker.set()


def test_post_borderline_web_resume_concurrent_create_and_stale_running_recovery(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env","max_papers":0,"max_results":0}', encoding="utf-8")

    dispatched = []

    def stub_run(self, jid, **kw):
        dispatched.append(jid)
        self._release_worker_lock(kw.get("worker_lock"))
        return {"id": jid, "status": "complete"}

    monkeypatch.setattr(Service, "run", stub_run)
    app = create_app(cfg_path)
    client = TestClient(app)

    # 1. All 4 post_borderline codes (missing_paper, missing_si, model_disabled, invalid_model_result) resume cleanly (200).
    jid = app.state.service.create(
        inputs=["10.1038/pb-1", "10.1038/pb-2", "10.1038/pb-3", "10.1038/pb-4"],
        mode="papers",
    )
    codes = ["missing_paper", "missing_si", "model_disabled", "invalid_model_result"]
    papers = app.state.service.store.papers(jid)
    pre = {"status": "pre_auto_approved", "code": "high_confidence", "reason": "ok"}
    for p, code in zip(papers, codes):
        app.state.service.store.decide(p, pre, selected=True, status="queued")
        p_fresh = app.state.service.store.paper(p["id"])
        app.state.service.store.decide(
            p_fresh,
            {"status": "post_borderline", "code": code, "reason": code},
            selected=False,
            status="partial",
        )
    r_res = client.post(f"/api/jobs/{jid}/resume")
    assert r_res.status_code == 200
    by_doi = {p["data"]["doi"]: p for p in app.state.service.store.papers(jid)}
    assert by_doi["10.1038/pb-1"]["status"] == "queued" and by_doi["10.1038/pb-1"]["selected"] == 1
    assert by_doi["10.1038/pb-2"]["status"] == "queued" and by_doi["10.1038/pb-2"]["selected"] == 1
    assert by_doi["10.1038/pb-3"]["status"] == "gate_pending" and by_doi["10.1038/pb-3"]["selected"] == 1
    assert by_doi["10.1038/pb-4"]["status"] == "gate_pending" and by_doi["10.1038/pb-4"]["selected"] == 1

    # 2. Concurrent create race: another process inserts the same signature between prepare_create and commit_prepared_create.
    real_commit = Service.commit_prepared_create
    race_state = {"injected": False, "real_jid": None}

    def racing_commit(self, prepared, pre_jid, **kw):
        if not race_state["injected"] and kw.get("expect_new"):
            race_state["injected"] = True
            other = Service(dl_config.load(cfg_path))
            race_state["real_jid"] = other.create(inputs=["10.1038/race-dup"], mode="papers")
        return real_commit(self, prepared, pre_jid, **kw)

    monkeypatch.setattr(Service, "commit_prepared_create", racing_commit)
    r_race = client.post("/api/jobs", json={"mode": "papers", "inputs": ["10.1038/race-dup"]})
    assert r_race.status_code == 200
    assert r_race.json()["id"] == race_state["real_jid"]
    assert client.get(f"/api/jobs/{race_state['real_jid']}").status_code == 200
    monkeypatch.setattr(Service, "commit_prepared_create", real_commit)

    # 3. Stale 'running' status (no live worker, no lock) MUST recover and dispatch on resubmit.
    dispatched.clear()
    jid_stale = app.state.service.create(inputs=["10.1038/stale-run"], mode="papers")
    app.state.service.store.update_job(jid_stale, "running")
    r_stale = client.post("/api/jobs", json={"mode": "papers", "inputs": ["10.1038/stale-run"]})
    assert r_stale.status_code == 200
    assert r_stale.json()["id"] == jid_stale
    assert jid_stale in dispatched
    assert any(e["stage"] == "stale_running_recovered" for e in app.state.service.store.events(jid_stale))


def test_cli_retry_flag_and_recover_stale_running_endpoint(tmp_path, monkeypatch):
    import fcntl
    import sys
    from precision_molecular_editing import cli

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env","max_papers":0,"max_results":0}', encoding="utf-8")

    # 1. CLI --retry transitions all 4 post_borderline codes via commit_resume; omitting --retry leaves them untouched.
    svc = Service(dl_config.load(cfg_path))
    jid = svc.create(inputs=["10.1038/cr-1", "10.1038/cr-2", "10.1038/cr-3", "10.1038/cr-4"], mode="papers")
    codes = ["missing_paper", "missing_si", "model_disabled", "invalid_model_result"]
    pre = {"status": "pre_auto_approved", "code": "high_confidence", "reason": "ok"}
    for p, code in zip(svc.store.papers(jid), codes):
        svc.store.decide(p, pre, selected=True, status="queued")
        pf = svc.store.paper(p["id"])
        svc.store.decide(pf, {"status": "post_borderline", "code": code, "reason": code}, selected=False, status="partial")

    monkeypatch.setattr(Service, "_run", lambda self, j, d: {"id": j, "status": "complete"})
    # Without --retry: papers remain selected=0 / partial.
    monkeypatch.setattr(sys, "argv", ["pme", "--config", str(cfg_path), "download-run", "--job-id", jid])
    assert cli.main() == 0
    assert all(p["selected"] == 0 for p in svc.store.papers(jid))

    # With --retry: missing_paper/missing_si -> queued, model_disabled/invalid_model_result -> gate_pending.
    monkeypatch.setattr(sys, "argv", ["pme", "--config", str(cfg_path), "download-run", "--job-id", jid, "--retry"])
    assert cli.main() == 0
    by_doi = {p["data"]["doi"]: p for p in svc.store.papers(jid)}
    assert by_doi["10.1038/cr-1"]["status"] == "queued" and by_doi["10.1038/cr-1"]["selected"] == 1
    assert by_doi["10.1038/cr-2"]["status"] == "queued" and by_doi["10.1038/cr-2"]["selected"] == 1
    assert by_doi["10.1038/cr-3"]["status"] == "gate_pending" and by_doi["10.1038/cr-3"]["selected"] == 1
    assert by_doi["10.1038/cr-4"]["status"] == "gate_pending" and by_doi["10.1038/cr-4"]["selected"] == 1

    # 2. POST /api/jobs/{jid}/recover-stale rejects live worker.lock (409), recovers stale running -> paused (200), unblocking delete.
    app = create_app(cfg_path)
    client = TestClient(app)
    jid_s = app.state.service.create(inputs=["10.1038/stale-rec"], mode="papers")
    app.state.service.store.update_job(jid_s, "running")
    job_dir = app.state.service.store.root / "jobs" / jid_s
    job_dir.mkdir(parents=True, exist_ok=True)
    with (job_dir / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert client.post(f"/api/jobs/{jid_s}/recover-stale").status_code == 409

    # Lock released (crashed worker): delete still blocked while running, recover-stale turns it paused, then delete succeeds.
    assert client.delete(f"/api/jobs/{jid_s}").status_code == 409
    r_rec = client.post(f"/api/jobs/{jid_s}/recover-stale")
    assert r_rec.status_code == 200
    assert r_rec.json() == {"recovered": True, "id": jid_s, "status": "paused"}
    assert client.delete(f"/api/jobs/{jid_s}").status_code == 200


def test_cli_ordinary_resume_does_not_retry_and_rolls_back_atomically_on_write_error(tmp_path, monkeypatch):
    import sqlite3
    import sys
    from precision_molecular_editing import cli

    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir()
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env","max_papers":1,"max_results":10}', encoding="utf-8")

    svc = Service(dl_config.load(cfg_path))
    jid = svc.create(inputs=["10.1038/ord-1"], mode="papers")
    p = svc.store.papers(jid)[0]
    pre = {"status": "pre_auto_approved", "code": "high_confidence", "reason": "ok"}
    svc.store.decide(p, pre, selected=True, status="queued")
    pf = svc.store.paper(p["id"])
    svc.store.decide(pf, {"status": "post_borderline", "code": "missing_si", "reason": "no si"}, selected=False, status="partial")
    svc.control(jid, "pause")

    # 1. Ordinary CLI resume (without --retry) from paused state must NOT re-queue the partial/post_borderline paper.
    monkeypatch.setattr(Service, "_run", lambda self, j, d: {"id": j, "status": "complete"})
    monkeypatch.setattr(sys, "argv", ["pme", "--config", str(cfg_path), "download-run", "--job-id", jid])
    assert cli.main() == 0
    p_after = svc.store.papers(jid)[0]
    assert p_after["selected"] == 0 and p_after["status"] == "partial"

    # 2. Mid-transaction DB write failure on ordinary CLI resume must roll back status, control, config, and events.
    svc.control(jid, "pause")
    events_before = len(svc.store.events(jid))
    new_cfg_path = tmp_path / "configs/downloads_new.json"
    new_cfg_path.write_text('{"root":"outputs/downloads","env_file":".env","max_papers":5,"max_results":10}', encoding="utf-8")
    svc.store.execute(
        "CREATE TRIGGER fail_cli_resume_ev BEFORE INSERT ON events "
        "WHEN NEW.stage='resume_settings' BEGIN SELECT RAISE(ABORT, 'simulated cli write failure'); END"
    )
    try:
        monkeypatch.setattr(sys, "argv", ["pme", "--config", str(new_cfg_path), "download-run", "--job-id", jid])
        with pytest.raises(sqlite3.IntegrityError):
            cli.main()
        row = svc.store.job(jid)
        assert row["status"] == "paused"
        assert row["control"] == "pause"
        assert row["config"]["max_papers"] == 1
        assert len(svc.store.events(jid)) == events_before
    finally:
        svc.store.execute("DROP TRIGGER IF EXISTS fail_cli_resume_ev")


def test_corrupted_model_ledger_marks_job_failed_without_leaving_queued_or_blocking_updates(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg = dl_config.validate(
        {
            "root": str(tmp_path / "outputs/downloads"),
            "env_file": str(tmp_path / ".env"),
            "mode": "papers",
            "inputs": ["10.1038/corrupt-ledger"],
        }
    )
    svc = Service(cfg)
    jid = svc.create()
    svc.control(jid, "pause")
    job_dir = svc.store.root / "jobs" / jid
    ledger_path = job_dir / "agent_v1" / "model_ledger.json"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    # Corrupt the model call ledger before CLI ordinary resume initializes Agent.
    corrupt_bytes = b"{corrupted-ledger"
    ledger_path.write_bytes(corrupt_bytes)

    res = svc.run(jid, sync_cfg=cfg, resume_if_controlled=True)
    assert res["status"] == "failed"
    row = svc.store.job(jid)
    assert row["status"] == "failed"
    assert row["error"]
    assert ledger_path.read_bytes() == corrupt_bytes
    assert any(e["stage"] == "job_failed" for e in svc.store.events(jid))
    # Must NOT block updates after initialization failure.
    updater.ensure_no_running_jobs(service=svc)

    # Also verify web/browser_factory init failure closes already-created net and marks job failed.
    closed = []

    class FakeNet:
        def close(self):
            closed.append("net")

    def failing_browser(*_a, **_k):
        raise RuntimeError("simulated browser init failure")

    cfg2 = dl_config.validate(
        {
            "root": str(tmp_path / "outputs/downloads"),
            "env_file": str(tmp_path / ".env"),
            "mode": "papers",
            "inputs": ["10.1038/browser-init-fail"],
        }
    )
    svc2 = Service(cfg2, network_factory=lambda *_a, **_k: FakeNet(), browser_factory=failing_browser)
    jid2 = svc2.create()
    assert jid2 != jid
    res2 = svc2.run(jid2)
    assert res2["status"] == "failed"
    assert svc2.store.job(jid2)["status"] == "failed"
    assert "simulated browser init failure" in (svc2.store.job(jid2)["error"] or "")
    assert closed == ["net"]
    updater.ensure_no_running_jobs(service=svc2)
