"""Acquisition boundaries: no external network or paid model in this test suite."""
import io
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from precision_molecular_editing.downloads.config import DEFAULTS, PROJECT, validate
from precision_molecular_editing.downloads.net import AccessBlocked, Network, Page, challenge, public_url
from precision_molecular_editing.downloads.service import Service, doi, identify, inspect_file, identity_check, preview


def pdf(text):
    text = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    stream = f"BT /F1 11 Tf 20 750 Td ({text}) Tj ET".encode()
    objects = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
               b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
               b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
               b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream"]
    out = b"%PDF-1.4\n"
    offsets = [0]
    for i, obj in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{i} 0 obj\n".encode() + obj + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n"
    out += b"".join(f"{p:010d} 00000 n \n".encode() for p in offsets[1:])
    return out + f"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    monkeypatch.setattr(Service, "_reuse_project_documents", lambda *a: None)
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    return {**DEFAULTS, "root": str(tmp_path / "library"), "env_file": str(tmp_path / "absent.env"),
            "request_interval_seconds": 0, "inputs": ["10.1234/example"]}


class FakeNetwork:
    responses = {}
    calls = []

    def __init__(self, cfg, event):
        self.event = event

    def get(self, url):
        self.calls.append(url)
        if "api.crossref.org" in url:
            return json.dumps({"message": {"title": ["Example skeletal editing"], "author": [{"family": "Smith"}], "URL": "https://publisher.example/article"}}).encode(), url, {}
        value = self.responses.get(url, ValueError("not found"))
        if isinstance(value, Exception):
            raise value
        return value, url, {}

    def page(self, url):
        body, url, headers = self.get(url)
        return (None, (body, url, headers)) if body.startswith(b"%PDF") else (Page(body.decode(), url), None)

    def close(self):
        pass


class FakeBrowser:
    def __init__(self, root, cfg, event):
        self.root = Path(root)

    def snapshot(self, url):
        if "scholar.google" in url:
            return Page('<a href="https://public.example/paper.pdf">[PDF]</a>', url)
        return Page("<p>No links</p>", url)

    def close(self):
        pass


@pytest.fixture
def service(cfg):
    FakeNetwork.calls = []
    FakeNetwork.responses = {
        "https://public.example/paper.pdf": pdf("Example skeletal editing Smith doi:10.1234/example"),
        "https://publisher.example/article": b'<meta name="citation_doi" content="10.1234/example"><p>Example skeletal editing Smith publisher article page with verified DOI information</p><a href="/si.pdf">Supporting Information</a>',
        "https://publisher.example/si.pdf": pdf("Supplementary experimental procedures"),
    }
    return Service(cfg, network_factory=FakeNetwork, browser_factory=FakeBrowser)


def test_doi_and_preview_are_deterministic_and_do_not_write(cfg):
    assert doi("https://doi.org/10.1234/ABC).") == "10.1234/abc"
    cfg["inputs"] *= 3
    result = preview(cfg)
    assert result["unique_inputs"] == 1 and result["model_calls"] == 0
    assert not Path(cfg["root"]).exists()


def test_real_pdf_parser_and_html_rejection():
    assert inspect_file(pdf("test"))["pages"] == 1
    with pytest.raises(ValueError, match="HTML"):
        inspect_file(b"<html>200 OK captcha</html>")
    with pytest.raises(Exception):
        inspect_file(b"%PDF- invalid bytes")


def test_identity_cannot_be_promoted_by_filename_or_input():
    info = inspect_file(pdf("different paper doi:10.9999/different"))
    result = identity_check(info, {"doi": "10.1234/example", "title": "Example skeletal editing"}, "paper", "fallback", False)
    assert result["status"] == "conflict" and not result["human_reviewed"]
    assert identity_check(inspect_file(pdf("si")), {}, "si", "manual_import", False)["status"] == "needs_review"


def test_paper_si_manifest_and_rerun_without_download(service):
    jid = service.create()
    result = service.run(jid)
    assert result["status"] == "complete"
    assets = result["papers"][0]["assets"]
    assert {a["role"] for a in assets} == {"paper", "si"}
    assert all(a["data"]["identity"]["status"] == "verified" for a in assets)
    assert result["usage"]["actual_dispatch_attempts_total"] == 0
    calls = len(FakeNetwork.calls)
    assert service.run(jid)["status"] == "complete"
    assert len(FakeNetwork.calls) == calls
    manifest = json.loads(Path(result["manifest"]).read_text())
    assert manifest["chemistry_extraction_started"] is False


def test_public_failure_then_fallback_and_si_preserved(service):
    FakeNetwork.responses["https://public.example/paper.pdf"] = ValueError("404")
    FakeNetwork.responses["https://sci-hub.st/10.1234/example"] = b'<iframe src="https://backup.example/real.pdf"></iframe>'
    FakeNetwork.responses["https://backup.example/real.pdf"] = pdf("Example skeletal editing Smith doi:10.1234/example")
    result = service.run(service.create())
    assert result["status"] == "complete"
    calls = FakeNetwork.calls
    assert calls.index("https://public.example/paper.pdf") < calls.index("https://sci-hub.st/10.1234/example")
    assert calls.index("https://publisher.example/article") < calls.index("https://sci-hub.st/10.1234/example")


def test_unavailable_fallback_is_not_success(service):
    FakeNetwork.responses.clear()
    result = service.run(service.create())
    assert result["status"] == "needs_attention"
    assert not result["papers"][0]["assets"]
    assert any(e["stage"] == "fallback_failed" for e in service.store.events(result["id"]))


def test_blocked_file_records_handoff_and_other_papers_continue(service):
    FakeNetwork.responses["https://public.example/paper.pdf"] = AccessBlocked("captcha", "https://public.example/paper.pdf")
    service.cfg["inputs"].append({"doi": "10.1234/second", "url": "https://public.example/second.pdf"})
    FakeNetwork.responses["https://public.example/second.pdf"] = pdf("Example skeletal editing doi:10.1234/second")
    result = service.run(service.create())
    assert len(result["papers"]) == 2
    assert result["papers"][0]["data"]["blocked_steps"]
    assert result["papers"][1]["assets"]


def test_pause_resume_preserves_job_and_does_not_duplicate(service):
    jid = service.create()
    service.control(jid, "pause")
    assert service.run(jid)["status"] == "paused"
    assert not FakeNetwork.calls
    service.control(jid, "resume")
    assert service.run(jid)["status"] == "complete"
    service.control(jid, "resume")
    service.run(jid)
    assert len(service.store.paper(service.store.papers(jid)[0]["id"])["assets"]) == 2


def test_import_dedup_preserves_unverified_si(service):
    jid = service.create()
    pid = service.store.papers(jid)[0]["id"]
    raw = pdf("unidentified supplementary material")
    first = service.import_file(pid, "si", raw, "si.pdf")
    assert first == service.import_file(pid, "si", raw, "another-name.pdf")
    assert len(service.store.assets(pid)) == 1
    assert service.store.assets(pid)[0]["data"]["identity"]["status"] == "needs_review"


def test_wrong_identity_not_reused_as_verified(service):
    FakeNetwork.responses["https://public.example/paper.pdf"] = pdf("Other study doi:10.9999/wrong")
    result = service.run(service.create())
    assert result["papers"][0]["data"]["paper_status"] == "needs_review"
    assert not service._has(result["papers"][0]["id"], "paper")


def test_scholar_all_versions_is_tried_before_fallback(service, monkeypatch):
    FakeNetwork.responses["https://public.example/paper.pdf"] = ValueError("404")
    original = FakeBrowser.snapshot
    def snapshot(self, url):
        if "versions" in url:
            return Page('<a href="https://public.example/v2.pdf">[PDF]</a>', url)
        p = original(self, url)
        p.links.append({"url": "https://scholar.google.com/versions", "text": "All 3 versions"})
        return p
    monkeypatch.setattr(FakeBrowser, "snapshot", snapshot)
    FakeNetwork.responses["https://public.example/v2.pdf"] = pdf("Example skeletal editing Smith doi:10.1234/example")
    result = service.run(service.create())
    assert result["status"] == "complete"
    assert not any("sci-hub.st" in c for c in FakeNetwork.calls)


def test_public_url_rejects_local_targets():
    for url in ("http://127.0.0.1/a", "http://[::1]/", "file:///etc/passwd", "http://x:y@example.com/"):
        with pytest.raises(ValueError):
            public_url(url)


def test_challenges_and_parser_do_not_treat_every_login_link_as_block():
    assert challenge('<a href="/login">Login</a>', "https://example.com") is None
    assert challenge('<div class="g-recaptcha">', "https://example.com") == "captcha"
    page = Page('<a href="/si.pdf">Supporting Information</a><iframe src="//x.example/p.pdf"></iframe>', "https://pub.example/article")
    assert page.documents()[0]["url"].startswith("https://")
    assert {l["role"] for l in page.documents()} == {"paper", "si"}


def test_model_budget_and_exact_cache_without_network(cfg, monkeypatch):
    from precision_molecular_editing.downloads.agent import Agent
    from precision_molecular_editing.model import ModelRunner
    from precision_molecular_editing._vendor.deepseek_client import JSONExtractionResult
    cfg.update(agent_enabled=True, max_calls=1, max_total_tokens=30000)
    monkeypatch.setenv("DEEPSEEK_API_KEY", "test-only")
    calls = []
    class Client:
        def extract_json_result(self, messages, **kw):
            calls.append(messages)
            return JSONExtractionResult(payload={"packet": {"queries": ["nitrogen insertion"]}}, raw_response='{"packet":{"queries":["nitrogen insertion"]}}', usage={"total_tokens": 12}, finish_reason="stop")
    monkeypatch.setattr("precision_molecular_editing.model.build_json_client_from_config", lambda *a, **kw: Client())
    a = Agent(Path(cfg["root"]), cfg)
    assert a.queries("same topic") == a.queries("same topic")
    assert len(calls) == 1
    with pytest.raises(ValueError, match="call_limit"):
        a.queries("new topic")


def test_agent_rejects_unobserved_url(cfg, monkeypatch):
    from precision_molecular_editing.downloads.agent import Agent
    a = Agent(cfg["root"], cfg)
    monkeypatch.setattr(a, "request", lambda *a: {"action": "open", "url": "https://invented.example/"})
    with pytest.raises(ValueError, match="已观察"):
        a.link("x", {"links": [{"url": "https://real.example"}]}, {})


def test_web_settings_upload_and_origin_boundary(tmp_path, monkeypatch):
    import precision_molecular_editing.downloads.web as web
    cfg = {**DEFAULTS, "root": str(tmp_path / "downloads"), "env_file": str(tmp_path / "missing.env")}
    monkeypatch.setattr(web, "load", lambda p: cfg)
    monkeypatch.setattr(web, "validate", lambda d: d)
    config = tmp_path / "config.json"
    config.write_text("{}")
    app = web.create_app(config)
    service = app.state.service
    jid = service.create(inputs=["10.1234/example"])
    pid = service.store.papers(jid)[0]["id"]
    with TestClient(app) as client:
        assert client.get("/").status_code == 200
        settings = client.get("/api/settings").json()
        assert "DEEPSEEK_API_KEY" not in json.dumps(settings)
        assert client.put("/api/settings", json={"max_calls": 9}).status_code == 200
        assert client.put("/api/settings", json={"api_key": "no"}).status_code == 400
        assert client.post("/api/jobs", headers={"Origin": "https://evil.example"}, json={}).status_code == 403
        r = client.post(f"/api/import/{pid}?role=paper", files={"file": ("p.pdf", pdf("doi:10.1234/example"), "application/pdf")})
        assert r.status_code == 200
        assert client.get("/api/files/" + r.json()["asset_id"]).status_code == 200
        assert client.get("/api/manifests/" + jid).json()["chemistry_extraction_started"] is False


def test_config_does_not_allow_fallback_first_or_external_root():
    with pytest.raises(ValueError):
        validate({"source_order": ["fallback", "scholar", "publisher"]})
    with pytest.raises(ValueError):
        validate({"root": "/tmp/not-in-project"})


def test_fragment_anchor_cannot_turn_paper_into_si(service):
    page = Page('<meta name="citation_pdf_url" content="/paper.pdf"><a href="#supplement">Supporting information</a><a href="/si.pdf">Supporting information</a>', "https://p.example/article")
    assert len(page.documents()) == 2
    jid = service.create()
    pid = service.store.papers(jid)[0]["id"]
    data = pdf("Example skeletal editing doi:10.1234/example")
    service.import_file(pid, "paper", data, "p.pdf")
    with pytest.raises(ValueError, match="不能登记为SI"):
        service.import_file(pid, "si", data, "renamed-si.pdf")


def test_missing_cached_file_is_not_reported_complete(service):
    jid = service.create()
    service.run(jid)
    asset = service.store.papers(jid)[0]["assets"][0]
    Path(asset["path"]).unlink()
    service.run(jid)
    assert Path(asset["path"]).exists()
    assert any(e["stage"] == "cached_file_missing_or_changed" for e in service.store.events(jid))


def test_fake_ip_dns_is_explicit_and_never_allows_literal_private(monkeypatch):
    import socket
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("198.18.0.12", 443))])
    with pytest.raises(ValueError):
        public_url("https://public.example")
    assert public_url("https://public.example", allow_fake_ip=True)
    with pytest.raises(ValueError):
        public_url("https://198.18.0.12", allow_fake_ip=True)


def test_title_lookup_requires_exact_unique_title(service):
    class Net:
        def get(self, url):
            msg = {"items": [{"DOI": "10.1234/example", "title": ["Example skeletal editing"]}]} if "query.title=" in url else {"title": ["Example skeletal editing"], "author": []}
            return json.dumps({"message": msg}).encode(), url, {}
    assert service.resolve({"title": "Example skeletal editing"}, Net())["doi"] == "10.1234/example"
    assert "doi" not in service.resolve({"title": "Other editing"}, Net())


def test_http_redirect_guard_and_retry_budget(cfg):
    import httpx
    from precision_molecular_editing.downloads.net import Network
    calls, guarded = [], []
    def handler(request):
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(302, headers={"Location": "http://127.0.0.1/secret"})
        return httpx.Response(200, content=b"never reached")
    def guard(url):
        guarded.append(url)
        if "127.0.0.1" in url:
            raise ValueError("private redirect")
    net = Network(cfg, guard=guard)
    net.client.close()
    net.client = httpx.Client(transport=httpx.MockTransport(handler))
    with pytest.raises(ValueError, match="private redirect"):
        net.get("https://example.com")
    assert len(calls) == 1 and len(guarded) == 2
    net.close()


def test_topic_selection_separates_discovery_from_download(service, monkeypatch):
    from types import SimpleNamespace
    html = '<div class="gs_r gs_or gs_scl"><h3 class="gs_rt"><a href="https://doi.org/10.1234/example">Example skeletal editing</a></h3><div>Smith 2025</div></div>'
    class SearchBrowser(FakeBrowser):
        def snapshot(self, url):
            self.page = SimpleNamespace(content=lambda: html)
            return Page(html, url)
    service.browser_factory = SearchBrowser
    jid = service.create(mode="topic", topic="skeletal editing", inputs=[])
    result = service.run(jid)
    assert result["status"] == "awaiting_selection"
    assert not result["papers"][0]["selected"]
    assert not FakeNetwork.calls
    assert service.run(jid)["status"] == "awaiting_selection"
    service.select(jid, [result["papers"][0]["id"]])
    service.run(jid)
    assert FakeNetwork.calls


def test_budget_stop_in_search_is_persisted(service, monkeypatch):
    from precision_molecular_editing.downloads.agent import Agent
    def stop(*a):
        raise ValueError("persistent_model_call_limit")
    monkeypatch.setattr(Agent, "queries", stop)
    jid = service.create(mode="topic", topic="editing", inputs=[])
    assert service.run(jid)["status"] == "budget_stopped"


def test_title_and_author_conflicts_do_not_silently_pass(service):
    data = service.resolve({"doi": "10.1234/example", "title": "An unrelated title"}, FakeNetwork({}, lambda *a: None))
    result = identity_check(inspect_file(pdf("Example skeletal editing Smith doi:10.1234/example")), data, "paper", "direct", False)
    assert result["status"] == "conflict" and data["metadata_conflicts"][0]["input"] == "An unrelated title"
    result = identity_check(inspect_file(pdf("Example skeletal editing doi:10.1234/example")),
                            {"doi": "10.1234/example", "title": "Example skeletal editing", "authors": [{"family": "MissingAuthor"}]}, "paper", "direct", False)
    assert result["status"] != "verified" and result["first_author_match"] is False


def test_si_detection_uses_path_and_link_text_not_hostname():
    page = Page('<a href="https://s100.copyright.com/AppDispatchServlet">Reprints and permissions</a><a href="https://cdn.example/MOESM1_ESM.pdf">Supplementary Information</a>', "https://p.example/article")
    assert len(page.documents()) == 1 and page.documents()[0]["role"] == "si"


def test_default_source_order_and_oa_engines_bypass_scholar_and_fallback(cfg):
    assert DEFAULTS["source_order"] == ["publisher", "scholar", "fallback"]
    FakeNetwork.calls = []
    FakeNetwork.responses = {
        "https://api.openalex.org/works/https://doi.org/10.1234/example": json.dumps({
            "doi": "https://doi.org/10.1234/example",
            "best_oa_location": {"pdf_url": "https://oa.example/openalex-best.pdf"},
            "locations": [{"pdf_url": "https://oa.example/openalex-alt.pdf"}],
        }).encode(),
        "https://api.unpaywall.org/v2/10.1234%2Fexample?email=open-access@precision-molecular-editing.local": json.dumps({
            "doi": "10.1234/example",
            "best_oa_location": {"url_for_pdf": "https://oa.example/unpaywall.pdf"},
        }).encode(),
        "https://oa.example/openalex-best.pdf": pdf("Example skeletal editing Smith doi:10.1234/example"),
        "https://publisher.example/article": b'<meta name="citation_doi" content="10.1234/example"><p>Example skeletal editing Smith publisher article page with verified DOI information</p><a href="/si.pdf">Supporting Information</a>',
        "https://publisher.example/si.pdf": pdf("Supplementary experimental procedures"),
    }
    svc = Service(cfg, network_factory=FakeNetwork, browser_factory=FakeBrowser)
    result = svc.run(svc.create())
    assert result["status"] == "complete"
    assert "https://oa.example/openalex-best.pdf" in FakeNetwork.calls
    assert not any("public.example/paper.pdf" in c or "sci-hub.st" in c for c in FakeNetwork.calls)


def test_fallback_mirrors_failover_and_validation(cfg):
    with pytest.raises(ValueError):
        validate({"fallback_mirrors": ["https://user:pass@sci-hub.ru"]})
    cfg["fallback_mirrors"] = ["https://sci-hub.ru"]
    FakeNetwork.calls = []
    FakeNetwork.responses = {
        "https://public.example/paper.pdf": ValueError("404"),
        "https://publisher.example/article": b'<meta name="citation_doi" content="10.1234/example"><p>Example skeletal editing Smith publisher article page with verified DOI information</p><a href="/si.pdf">Supporting Information</a>',
        "https://publisher.example/si.pdf": pdf("Supplementary experimental procedures"),
        "https://sci-hub.st/10.1234/example": ValueError("503"),
        "https://sci-hub.ru/10.1234/example": b'<iframe src="https://mirror.example/real.pdf"></iframe>',
        "https://mirror.example/real.pdf": pdf("Example skeletal editing Smith doi:10.1234/example"),
    }
    svc = Service(cfg, network_factory=FakeNetwork, browser_factory=FakeBrowser)
    result = svc.run(svc.create())
    assert result["status"] == "complete"
    assert FakeNetwork.calls.index("https://sci-hub.st/10.1234/example") < FakeNetwork.calls.index("https://sci-hub.ru/10.1234/example")


def test_oa_enrich_failure_tracks_status_and_retries_only_failed_sources(service):
    calls = []
    block_openalex = True

    class FlakyOA:
        def get(self, url):
            calls.append(url)
            if "api.openalex.org" in url:
                if block_openalex:
                    raise AccessBlocked("rate_limited", url)
                return json.dumps({
                    "doi": "https://doi.org/10.1234/example",
                    "best_oa_location": {"pdf_url": "https://oa.example/recovered.pdf"},
                }).encode(), url, {}
            if "api.unpaywall.org" in url:
                return json.dumps({"doi": "10.1234/example"}).encode(), url, {}
            if "europepmc" in url:
                return json.dumps({"resultList": {"result": []}}).encode(), url, {}
            if "semanticscholar" in url:
                raise ValueError("timeout")
            raise ValueError("unexpected")

    first = service.resolve({"doi": "10.1234/example", "metadata_resolved": True}, FlakyOA())
    assert first["oa_enriched"] is False
    assert first["oa_sources"] == {
        "openalex": "blocked",
        "unpaywall": "no_oa",
        "europepmc": "no_oa",
        "semanticscholar": "failed",
    }
    assert len(calls) == 4

    # Retry: should ONLY re-query openalex and semanticscholar, NOT unpaywall or europepmc.
    calls.clear()
    block_openalex = False
    second = service.resolve(first, FlakyOA())
    assert len(calls) == 2
    assert any("api.openalex.org" in u for u in calls)
    assert any("semanticscholar" in u for u in calls)
    assert second["oa_sources"]["openalex"] == "ok"
    assert any(l["url"] == "https://oa.example/recovered.pdf" for l in second["metadata_links"])
    assert second["oa_enriched"] is False  # semanticscholar still failed

    # Legacy record migration: oa_enriched=True without oa_sources must still re-query OA engines.
    calls.clear()
    migrated = service.resolve({"doi": "10.1234/example", "metadata_resolved": True, "oa_enriched": True}, FlakyOA())
    assert len(calls) == 4
    assert migrated["oa_sources"]["openalex"] == "ok"
    assert any(l["url"] == "https://oa.example/recovered.pdf" for l in migrated["metadata_links"])
