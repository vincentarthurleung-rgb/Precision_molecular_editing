"""Comprehensive stability regression tests for v0.3.30 (all 5 root-cause groups)."""
from __future__ import annotations

import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from precision_molecular_editing import updater
from precision_molecular_editing.downloads import service as service_mod
from precision_molecular_editing.downloads.browser import Browser
from precision_molecular_editing.downloads.web import create_app
from test_downloads import FakeBrowser, FakeNetwork, pdf


def _make_app(tmp_path, monkeypatch, extra_cfg=None):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    (tmp_path / "configs").mkdir(exist_ok=True)
    (tmp_path / ".env").write_text("", encoding="utf-8")
    cfg = {"root": "outputs/downloads", "env_file": ".env", "max_papers": 0, "max_results": 0}
    if extra_cfg:
        cfg.update(extra_cfg)
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    app = create_app(cfg_path)
    return app, app.state.service


def _wait_worker_idle(svc, jid):
    for _ in range(400):
        lock = svc._acquire_worker_lock(jid)
        if lock is not None:
            svc._release_worker_lock(lock)
            return
        time.sleep(0.01)
    raise AssertionError("worker lock did not release in time")


# ---------------------------------------------------------------------------
# Group A: Export & task completion consistency
# ---------------------------------------------------------------------------


def test_group_a_manifest_write_failure_first_overwrite_interrupt_and_recovery(tmp_path, monkeypatch):
    app, svc = _make_app(tmp_path, monkeypatch)
    svc.network_factory = FakeNetwork
    svc.browser_factory = FakeBrowser

    download_calls = {"n": 0}

    def fake_paper(jid, paper, cfg, net, browser, agent):
        download_calls["n"] += 1
        raw_p = pdf(f"paper doi:{paper['data'].get('doi')}")
        raw_si = pdf(f"si doi:{paper['data'].get('doi')}")
        svc._save(jid, paper["id"], paper["data"], "paper", raw_p, "https://public.example/p.pdf", {},
                  discovery="test", binding="direct")
        svc._save(jid, paper["id"], paper["data"], "si", raw_si, "https://public.example/si.pdf", {},
                  discovery="test", binding="same_article_page", parent_verified=True)
        svc.store.update_paper(paper["id"], paper["data"], "complete")

    svc._paper = fake_paper

    # 1. First-time manifest write failure -> job must be failed (not complete), manifest missing on disk.
    jid1 = svc.create(inputs=["10.1234/first-fail"])
    root1 = svc.store.root / "jobs" / jid1
    orig_atomic = service_mod.atomic_write_json

    def fail_manifest(path, data, *a, **kw):
        if Path(path).name == "manifest.json":
            raise OSError("disk full on manifest")
        return orig_atomic(path, data, *a, **kw)

    with patch.object(service_mod, "atomic_write_json", fail_manifest):
        svc.run(jid1)

    assert not (root1 / "manifest.json").exists()
    job1 = svc.store.job(jid1)
    assert job1["status"] == "failed"
    assert "export" in job1["error"] and "disk full on manifest" in job1["error"]
    assert download_calls["n"] == 1

    # Recover without re-downloading already-complete paper.
    svc.run(jid1, resume_if_controlled=False)
    assert download_calls["n"] == 1
    assert svc.store.job(jid1)["status"] == "complete"
    assert svc.store.job(jid1)["error"] == ""
    disk_m1 = json.loads((root1 / "manifest.json").read_text(encoding="utf-8"))
    assert disk_m1["papers"][0]["status"] == "complete"

    # 2. Overwrite manifest write failure -> old queued manifest stays on disk, job MUST be failed (not complete).
    jid2 = svc.create(inputs=["10.1234/overwrite-fail"])
    root2 = svc.store.root / "jobs" / jid2
    svc.export(jid2)
    assert json.loads((root2 / "manifest.json").read_text(encoding="utf-8"))["papers"][0]["status"] == "queued"

    with patch.object(service_mod, "atomic_write_json", fail_manifest):
        svc.run(jid2)

    # Inspect disk BEFORE calling any endpoint that regenerates manifest.
    assert json.loads((root2 / "manifest.json").read_text(encoding="utf-8"))["papers"][0]["status"] == "queued"
    job2 = svc.store.job(jid2)
    assert job2["status"] == "failed"
    assert "export" in job2["error"]

    # Recovery without re-downloading.
    calls_before = download_calls["n"]
    svc.run(jid2)
    assert download_calls["n"] == calls_before
    assert svc.store.job(jid2)["status"] == "complete"
    assert json.loads((root2 / "manifest.json").read_text(encoding="utf-8"))["papers"][0]["status"] == "complete"

    # 3. Interrupted (paused) with manifest write failure -> stays paused, records error.
    jid3 = svc.create(inputs=["10.1234/interrupt-fail"])
    svc.control(jid3, "pause")
    with patch.object(service_mod, "atomic_write_json", fail_manifest):
        svc.run(jid3)
    job3 = svc.store.job(jid3)
    assert job3["status"] == "paused"
    assert "export" in job3["error"]


def test_group_a_concurrent_export_never_overwrites_newer_and_keeps_manifests_same_generation(tmp_path, monkeypatch):
    app, svc = _make_app(tmp_path, monkeypatch)
    triage = {"enabled": True}
    jid = svc.create(inputs=["10.1234/race-a"], triage=triage)
    paper = svc.store.papers(jid)[0]
    root = svc.store.root / "jobs" / jid

    # Pre-save verified paper asset so eligible-manifest can include it once eligible.
    raw = pdf("Example skeletal editing doi:10.1234/race-a 85% yield 2 mg")
    aid = svc._save(jid, paper["id"], paper["data"], "paper", raw, "https://public.example/p.pdf", {},
                    discovery="test", binding="direct")
    sha = hashlib.sha256(raw).hexdigest()

    # Order 1: old thread enters export first, pauses inside lock-held papers() call while new thread updates DB,
    # then new thread exports after old thread releases lock.
    entered = threading.Event()
    release_old = threading.Event()
    orig_papers = svc.store.papers

    def slow_old_papers(*a, **kw):
        res = orig_papers(*a, **kw)
        if threading.current_thread().name == "old_export" and not entered.is_set():
            entered.set()
            assert release_old.wait(5)
        return res

    with patch.object(svc.store, "papers", slow_old_papers):
        t_old = threading.Thread(target=svc.export, args=(jid,), name="old_export")
        t_old.start()
        assert entered.wait(5)

        # Concurrently promote paper to eligible_for_extraction and complete.
        fresh_paper = svc.store.paper(paper["id"])
        fresh_paper["data"]["triage"] = {
            "status": "eligible_for_extraction",
            "code": "auto_approved",
            "reason": "verified",
            "asset_hashes": {aid: sha},
        }
        svc.store.update_paper(paper["id"], fresh_paper["data"], "complete")

        t_new = threading.Thread(target=svc.export, args=(jid,), name="new_export")
        t_new.start()
        release_old.set()
        t_old.join(timeout=5)
        t_new.join(timeout=5)

    m_disk = json.loads((root / "manifest.json").read_text(encoding="utf-8"))
    e_disk = json.loads((root / "eligible-manifest.json").read_text(encoding="utf-8"))
    assert m_disk["papers"][0]["status"] == "complete"
    assert len(e_disk["papers"]) == 1
    assert m_disk["exported_at"] == e_disk["exported_at"]


# ---------------------------------------------------------------------------
# Group B: User control & background finalization consistency
# ---------------------------------------------------------------------------


def test_group_b_control_event_failure_rolls_back_atomically(tmp_path, monkeypatch):
    app, svc = _make_app(tmp_path, monkeypatch)
    with TestClient(app, raise_server_exceptions=False) as client:
        for action in ("pause", "cancel"):
            jid = svc.create(inputs=[f"10.1234/tx-{action}"])
            svc.store.execute(
                "CREATE TRIGGER stop_ctrl BEFORE INSERT ON events WHEN NEW.stage='control' "
                "BEGIN SELECT RAISE(ABORT,'forced_event_failure'); END"
            )
            try:
                res = client.post(f"/api/jobs/{jid}/{action}")
            finally:
                svc.store.execute("DROP TRIGGER stop_ctrl")
            assert res.status_code == 500
            job = svc.store.job(jid)
            assert job["status"] == "queued"
            assert job["control"] == ""


def test_group_b_finalization_and_control_race_both_orders(tmp_path, monkeypatch):
    app, svc = _make_app(tmp_path, monkeypatch)
    svc.network_factory = FakeNetwork
    svc.browser_factory = FakeBrowser

    def mark_complete(jid, paper, *a):
        svc.store.update_paper(paper["id"], paper["data"], "complete")

    svc._paper = mark_complete

    with TestClient(app, raise_server_exceptions=False) as client:
        # Order 1: pause/cancel arrives right before _finalize_job_status commits complete.
        orig_finalize = svc._finalize_job_status
        for action, expected_status in (("pause", "paused"), ("cancel", "cancelled")):
            jid = svc.create(inputs=[f"10.1234/race-{action}"])

            def hook(target_jid, status, error="", *, respect_control=True):
                if target_jid == jid and status == "complete":
                    res = client.post(f"/api/jobs/{jid}/{action}")
                    assert res.status_code == 200
                return orig_finalize(target_jid, status, error, respect_control=respect_control)

            with patch.object(svc, "_finalize_job_status", hook):
                svc.run(jid)
            job = svc.store.job(jid)
            assert job["status"] == expected_status
            assert job["control"] == action

        # Order 2: background finishes complete first, then pause/cancel arrives -> HTTP 409, zero DB mutation.
        jid_done = svc.create(inputs=["10.1234/already-complete"])
        svc.run(jid_done)
        assert svc.store.job(jid_done)["status"] == "complete"
        for action in ("pause", "cancel"):
            res = client.post(f"/api/jobs/{jid_done}/{action}")
            assert res.status_code == 409
            job = svc.store.job(jid_done)
            assert job["status"] == "complete"
            assert job["control"] == ""


# ---------------------------------------------------------------------------
# Group C: Concurrent file saving & manual import lock protection
# ---------------------------------------------------------------------------


def test_group_c_concurrent_same_file_save_no_part_collision(tmp_path, monkeypatch):
    app, svc = _make_app(tmp_path, monkeypatch)
    pids = [svc.store.papers(svc.create(inputs=[f"10.1234/same-pdf-{i}"]))[0]["id"] for i in range(2)]
    payload = pdf("identical molecular editing pdf content 10.1234/same")
    expected_sha = hashlib.sha256(payload).hexdigest()

    barrier = threading.Barrier(2)
    orig_write_bytes = Path.write_bytes

    def synced_write(self_path, data):
        res = orig_write_bytes(self_path, data)
        if self_path.suffix == ".part":
            barrier.wait(timeout=5)
        return res

    def do_import(pid):
        return svc.import_file(pid, "paper", payload, "same.pdf")

    with patch.object(Path, "write_bytes", synced_write), ThreadPoolExecutor(max_workers=2) as pool:
        aids = list(pool.map(do_import, pids))

    assert len(aids) == 2 and all(aids)
    for pid in pids:
        assets = svc.store.assets(pid)
        assert len(assets) == 1
        assert assets[0]["sha256"] == expected_sha
        assert hashlib.sha256(Path(assets[0]["path"]).read_bytes()).hexdigest() == expected_sha
    # No leftover .part files.
    assert not list((svc.store.root / "files").glob("*.part"))


def test_group_c_manual_import_blocked_under_worker_lock_and_preserves_assets_after_release(tmp_path, monkeypatch):
    app, svc = _make_app(tmp_path, monkeypatch)
    with TestClient(app, raise_server_exceptions=False) as client:
        jid = svc.create(inputs=["10.1234/import-lock"])
        paper = svc.store.papers(jid)[0]
        # Simulate downloaded paper asset already recorded.
        paper_bytes = pdf("downloaded main paper doi:10.1234/import-lock")
        svc._save(jid, paper["id"], paper["data"], "paper", paper_bytes, "https://public.example/paper.pdf", {},
                  discovery="test", binding="direct")
        svc.store.update_paper(paper["id"], paper["data"], "partial")

        lock = svc._acquire_worker_lock(jid)
        assert lock is not None
        try:
            res = client.post(
                f"/api/import/{paper['id']}?role=si",
                files={"file": ("si.pdf", pdf("manual si 10.1234/import-lock"), "application/pdf")},
            )
            assert res.status_code == 409
            assert svc.store.paper(paper["id"])["status"] == "partial"
            assert len(svc.store.assets(paper["id"])) == 1
        finally:
            svc._release_worker_lock(lock)

        # After lock release, manual import succeeds and keeps both downloaded paper and imported SI.
        res_ok = client.post(
            f"/api/import/{paper['id']}?role=si",
            files={"file": ("si.pdf", pdf("manual si 10.1234/import-lock"), "application/pdf")},
        )
        assert res_ok.status_code == 200
        roles = {a["role"] for a in svc.store.assets(paper["id"])}
        assert roles == {"paper", "si"}


# ---------------------------------------------------------------------------
# Group D: Cleanup exception isolation (single & combined failures)
# ---------------------------------------------------------------------------


def test_group_d_cleanup_failures_isolated_and_combined(tmp_path, monkeypatch):
    app, svc = _make_app(tmp_path, monkeypatch)

    with TestClient(app, raise_server_exceptions=False) as client:
        for mode in ("browser_only", "net_only", "combined"):
            jid = svc.create(inputs=[f"10.1234/cleanup-{mode}"])
            svc.control(jid, "pause")
            root = svc.store.root / "jobs" / jid
            closed = []

            class FakeNet:
                def __init__(self, *a):
                    pass

                def close(self):
                    closed.append("net")
                    if mode in ("net_only", "combined"):
                        raise RuntimeError("net close boom")

            class FakeContext:
                def close(self):
                    closed.append("context")
                    if mode in ("browser_only", "combined"):
                        raise RuntimeError("context close boom")

            def make_browser(*a):
                b = Browser(*a)
                b.context = FakeContext()
                return b

            def fake_paper(j, p, *a):
                if mode == "combined":
                    raise RuntimeError("primary paper boom")
                svc.store.update_paper(p["id"], p["data"], "complete")

            svc.network_factory = FakeNet
            svc.browser_factory = make_browser
            svc._paper = fake_paper

            orig_atomic = service_mod.atomic_write_json

            def maybe_fail_manifest(path, data, *a, **kw):
                if mode == "combined" and Path(path).name == "manifest.json":
                    raise OSError("manifest write boom")
                return orig_atomic(path, data, *a, **kw)

            with patch.object(service_mod, "atomic_write_json", maybe_fail_manifest):
                res = client.post(f"/api/jobs/{jid}/resume")
                assert res.status_code == 200
                _wait_worker_idle(svc, jid)

            assert closed == ["context", "net"]
            updater.ensure_no_running_jobs(svc)
            detail = client.get(f"/api/jobs/{jid}").json()
            assert detail["status"] == "failed"
            assert detail["error"]
            if mode == "browser_only":
                assert "browser.close" in detail["error"]
                assert (root / "manifest.json").exists()
                assert (root / "model_usage.json").exists()
            elif mode == "net_only":
                assert "net.close" in detail["error"]
                assert (root / "manifest.json").exists()
                assert (root / "model_usage.json").exists()
            else:
                assert "browser.close" in detail["error"]
                assert "net.close" in detail["error"]
                assert "export" in detail["error"]
                assert any(e["stage"] == "cleanup_error" for e in detail["events"])


# ---------------------------------------------------------------------------
# Group E: Ledger & model_usage integrity tolerance
# ---------------------------------------------------------------------------


def test_group_e_ledger_and_usage_integrity_all_failure_modes(tmp_path, monkeypatch):
    app, svc = _make_app(tmp_path, monkeypatch)
    svc.network_factory = FakeNetwork
    svc.browser_factory = FakeBrowser
    svc._paper = lambda j, p, *a: svc.store.update_paper(p["id"], p["data"], "complete")

    with TestClient(app, raise_server_exceptions=False) as client:
        # 1. Corrupt / malformed ledgers: preserve original file, fail job cleanly, detail stays HTTP 200 with usage_error.
        bad_ledgers = [
            ("truncated", "{"),
            ("empty_obj", "{}"),
            ("bad_attempts_type", json.dumps({"attempts": "not-a-list"})),
            ("bool_tokens", json.dumps({"attempts": [{"usage": {"total_tokens": True}}]})),
        ]
        for label, raw_text in bad_ledgers:
            jid = svc.create(inputs=[f"10.1234/ledger-{label}"])
            root = svc.store.root / "jobs" / jid
            ledger = root / "agent_v1" / "model_ledger.json"
            ledger.parent.mkdir(parents=True, exist_ok=True)
            ledger.write_text(raw_text, encoding="utf-8")

            svc.run(jid)
            assert ledger.read_text(encoding="utf-8") == raw_text
            detail_res = client.get(f"/api/jobs/{jid}")
            assert detail_res.status_code == 200
            detail = detail_res.json()
            assert detail["status"] == "failed"
            assert detail["error"]
            assert detail["usage_error"]
            assert detail["usage"]["usage_available"] is False
            assert "actual_dispatch_attempts_total" not in detail["usage"]

        # 2. Missing model_usage.json -> HTTP 200, usage is {} (not fabricated zeros).
        jid_missing = svc.create(inputs=["10.1234/usage-missing"])
        r_missing = client.get(f"/api/jobs/{jid_missing}")
        assert r_missing.status_code == 200
        assert r_missing.json()["usage"] == {}
        assert r_missing.json()["usage_error"] is None

        # 3. Corrupt model_usage.json variants -> detail HTTP 200 + usage_error, list HTTP 200.
        bad_usages = [
            ("trunc", "{"),
            ("list_root", "[]"),
            ("bad_reported", json.dumps({"reported_usage": "bad"})),
            ("bool_total", json.dumps({"actual_dispatch_attempts_total": True})),
        ]
        for label, raw_text in bad_usages:
            jid = svc.create(inputs=[f"10.1234/usage-corrupt-{label}"])
            root = svc.store.root / "jobs" / jid
            root.mkdir(parents=True, exist_ok=True)
            (root / "model_usage.json").write_text(raw_text, encoding="utf-8")
            assert client.get("/api/jobs").status_code == 200
            res = client.get(f"/api/jobs/{jid}")
            assert res.status_code == 200
            body = res.json()
            assert body["usage_error"]
            assert body["usage"]["usage_available"] is False

        # 4. Stale historical usage file mismatching ledger -> HTTP 200 with usage_stale & usage_error.
        jid_stale = svc.create(inputs=["10.1234/usage-stale"])
        root_stale = svc.store.root / "jobs" / jid_stale
        (root_stale / "agent_v1").mkdir(parents=True, exist_ok=True)
        (root_stale / "agent_v1" / "model_ledger.json").write_text(
            json.dumps({"attempts": [{"usage": {"total_tokens": 100}}, {"usage": {"total_tokens": 200}}]}),
            encoding="utf-8",
        )
        (root_stale / "model_usage.json").write_text(
            json.dumps({"actual_dispatch_attempts_total": 1, "reported_usage": {"total_tokens": 100}}),
            encoding="utf-8",
        )
        res_stale = client.get(f"/api/jobs/{jid_stale}")
        assert res_stale.status_code == 200
        body_stale = res_stale.json()
        assert body_stale["usage_error"]
        assert body_stale["usage"]["usage_stale"] is True
        assert body_stale["usage"]["usage_available"] is False

        # 5. model_usage.json write error -> job MUST be failed (not complete) with error recorded.
        jid_wfail = svc.create(inputs=["10.1234/usage-write-fail"])
        orig_atomic = service_mod.atomic_write_json

        def fail_usage(path, data, *a, **kw):
            if Path(path).name == "model_usage.json":
                raise OSError("usage write denied")
            return orig_atomic(path, data, *a, **kw)

        with patch.object(service_mod, "atomic_write_json", fail_usage):
            svc.run(jid_wfail)
        job_wfail = svc.store.job(jid_wfail)
        assert job_wfail["status"] == "failed"
        assert "model_usage" in job_wfail["error"]
