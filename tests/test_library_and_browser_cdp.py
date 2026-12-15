"""Offline tests for shared Chrome/CDP browser config and SHZU library CARSI Tier-4 fallback."""
from __future__ import annotations

import json
import os
import stat
import pytest
from fastapi.testclient import TestClient

from precision_molecular_editing.downloads import config as dl_config
from precision_molecular_editing.downloads import library as shzu_library
from precision_molecular_editing.downloads.net import AccessBlocked
from precision_molecular_editing.downloads.web import create_app


def test_browser_cdp_url_and_library_config_validation(tmp_path, monkeypatch):
    monkeypatch.setattr(dl_config, "PROJECT", tmp_path)
    ok = dl_config.validate({
        "browser_cdp_url": "http://localhost:9222",
        "browser_shared_profile": True,
        "library_enabled": True,
        "library_url": "https://lib.shzu.edu.cn/",
        "library_institution": "Shihezi University",
    })
    assert ok["browser_cdp_url"] == "http://127.0.0.1:9222"
    assert ok["library_enabled"] is True

    with pytest.raises(ValueError):
        dl_config.validate({"browser_cdp_url": "https://remote.example.com:9222"})
    with pytest.raises(ValueError):
        dl_config.validate({"browser_cdp_url": "http://user:pass@127.0.0.1:9222"})


def test_library_credentials_saved_only_to_dotenv_and_never_exposed(tmp_path, monkeypatch):
    monkeypatch.setenv("PME_PROJECT_ROOT", str(tmp_path))
    monkeypatch.setattr("precision_molecular_editing.downloads.config.PROJECT", tmp_path)
    monkeypatch.setattr("precision_molecular_editing.downloads.web.PROJECT", tmp_path)
    monkeypatch.delenv("SHZU_LIBRARY_USERNAME", raising=False)
    monkeypatch.delenv("SHZU_LIBRARY_PASSWORD", raising=False)

    (tmp_path / "configs").mkdir()
    env_file = tmp_path / ".env"
    env_file.write_text("# existing comment\nOPENAI_API_KEY=keep-me\n", encoding="utf-8")
    cfg_path = tmp_path / "configs/downloads.json"
    cfg_path.write_text('{"root":"outputs/downloads","env_file":".env"}', encoding="utf-8")

    app = create_app(cfg_path)
    client = TestClient(app)

    res = client.put("/api/settings/library-credentials", json={
        "username": "2024010099",
        "password": "super-secret-shzu-password",
    })
    assert res.status_code == 200
    body = res.json()
    assert body["library_credentials_configured"] is True
    assert body["library_username_masked"] == "20****99"
    assert "super-secret-shzu-password" not in res.text

    # Verify .env preserved existing keys, received credentials, and has 0600 permissions.
    env_text = env_file.read_text(encoding="utf-8")
    assert "OPENAI_API_KEY=keep-me" in env_text
    assert "SHZU_LIBRARY_USERNAME=2024010099" in env_text
    assert "SHZU_LIBRARY_PASSWORD=super-secret-shzu-password" in env_text
    assert stat.S_IMODE(os.stat(env_file).st_mode) == 0o600

    # Verify configs/downloads.json and GET /api/settings never contain the password.
    assert "super-secret-shzu-password" not in cfg_path.read_text(encoding="utf-8")
    settings_resp = client.get("/api/settings")
    assert settings_resp.status_code == 200
    assert settings_resp.json()["library_credentials_configured"] is True
    assert settings_resp.json()["library_username_masked"] == "20****99"
    assert "super-secret-shzu-password" not in settings_resp.text


class _FakeLocator:
    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    @property
    def first(self):
        return self

    def count(self):
        if self.selector == "#sliderCaptchaDiv":
            return 1
        if self.selector in ("#username", "#password", "#rememberMe", "#login_submit"):
            return 1
        return 0

    def is_visible(self):
        if self.selector == "#sliderCaptchaDiv":
            return self.page.slider_visible
        return False

    def inner_html(self):
        return "<div>slider</div>" if self.page.slider_visible else ""

    def fill(self, value):
        self.page.filled[self.selector] = value

    def is_checked(self):
        return self.page.remember_checked

    def check(self):
        self.page.remember_checked = True

    def click(self):
        self.page.clicked.append(self.selector)
        if self.selector == "#login_submit" and not self.page.stay_on_login:
            self.page.url = "https://pubs.acs.org/doi/10.1021/test"


class _FakeAuthPage:
    def __init__(self, *, slider_visible=False, stay_on_login=False):
        self.url = "https://authserver.shzu.edu.cn/authserver/login?service=https://idp-lib.shzu.edu.cn"
        self.slider_visible = slider_visible
        self.stay_on_login = stay_on_login
        self.filled = {}
        self.clicked = []
        self.remember_checked = False

    def locator(self, selector):
        return _FakeLocator(self, selector)

    def wait_for_timeout(self, ms):
        return None

    def wait_for_load_state(self, state, timeout=15000):
        return None


def test_authenticate_shzu_carsi_auto_login_and_captcha_handoff(monkeypatch):
    # 1. Missing credentials -> AccessBlocked("login_required")
    monkeypatch.delenv("SHZU_LIBRARY_USERNAME", raising=False)
    monkeypatch.delenv("SHZU_LIBRARY_PASSWORD", raising=False)
    page_no_cred = _FakeAuthPage()
    with pytest.raises(AccessBlocked) as exc_info:
        shzu_library.authenticate_shzu_carsi(page_no_cred, {})
    assert exc_info.value.reason == "login_required"

    # 2. Slider captcha visible -> AccessBlocked("captcha"), never attempts bypass
    monkeypatch.setenv("SHZU_LIBRARY_USERNAME", "2024010099")
    monkeypatch.setenv("SHZU_LIBRARY_PASSWORD", "pw123456")
    page_captcha = _FakeAuthPage(slider_visible=True)
    with pytest.raises(AccessBlocked) as exc_cap:
        shzu_library.authenticate_shzu_carsi(page_captcha, {})
    assert exc_cap.value.reason == "captcha"
    assert page_captcha.filled == {}

    # 3. Clean login page -> fills #username, #password, checks #rememberMe, clicks #login_submit
    page_ok = _FakeAuthPage(slider_visible=False)
    ok = shzu_library.authenticate_shzu_carsi(page_ok, {})
    assert ok is True
    assert page_ok.filled["#username"] == "2024010099"
    assert page_ok.filled["#password"] == "pw123456"
    assert page_ok.remember_checked is True
    assert "#login_submit" in page_ok.clicked
