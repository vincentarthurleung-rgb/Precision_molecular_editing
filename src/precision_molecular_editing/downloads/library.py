"""Tier-4 institutional library fallback via Shihezi University CARSI / SSO."""
from __future__ import annotations

import os
from pathlib import Path
import re
import shlex
from urllib.parse import quote, urlsplit

from .net import AccessBlocked, Page, challenge, public_url

ENV_USERNAME = "SHZU_LIBRARY_USERNAME"
ENV_PASSWORD = "SHZU_LIBRARY_PASSWORD"

TRUSTED_LIBRARY_ORIGINS = frozenset({"https://lib.shzu.edu.cn"})
TRUSTED_CARSI_ORIGINS = frozenset({"https://ds.carsi.edu.cn"})
TRUSTED_SSO_ORIGINS = frozenset({"https://authserver.shzu.edu.cn"})


def _exact_https_origin(url: str | None) -> str:
    parsed = urlsplit((url or "").strip())
    if parsed.scheme != "https" or not parsed.hostname or parsed.username is not None or parsed.password is not None:
        return ""
    if parsed.port not in (None, 443):
        return ""
    return f"https://{parsed.hostname.lower()}"

_INSTITUTIONAL_LINK_RE = re.compile(
    r"(institutional\s*(access|login|sign\s*in)|access\s*through\s*your\s*institution|"
    r"shibboleth|carsi|athens|sign\s*in\s*via\s*(institution|organization)|"
    r"log\s*in\s*via\s*institution|机构登录|校外访问)",
    re.I,
)


def mask_username(value: str | None) -> str:
    text = (value or "").strip()
    if not text:
        return ""
    if len(text) <= 4:
        return "*" * len(text)
    return text[:2] + "****" + text[-2:]


def library_credentials_status() -> dict:
    user = (os.getenv(ENV_USERNAME) or "").strip()
    pwd = (os.getenv(ENV_PASSWORD) or "").strip()
    return {
        "configured": bool(user and pwd),
        "username_masked": mask_username(user),
    }


def _format_env_value(value: str) -> str:
    return shlex.quote(value)


def save_library_credentials(env_path: Path, username: str, password: str) -> dict:
    """Persist library credentials strictly in local .env (0600); never store in JSON configs."""
    env_file = Path(env_path).resolve()
    user = (username or "").strip()
    pwd = (password or "").strip()
    for field_name, val in (("账号", user), ("密码", pwd)):
        if any(ch in val for ch in ("\n", "\r", "\x00")):
            raise ValueError(f"图书馆{field_name}不能包含换行或非法控制字符")
        if len(val) > 256:
            raise ValueError(f"图书馆{field_name}长度过长")

    existing_user = (os.getenv(ENV_USERNAME) or "").strip()
    existing_pwd = (os.getenv(ENV_PASSWORD) or "").strip()
    if not user and not pwd:
        # Explicit clear
        final_user, final_pwd = "", ""
    else:
        final_user = user or existing_user
        final_pwd = pwd or existing_pwd
        if not final_user or not final_pwd:
            raise ValueError("首次保存请同时填写图书馆账号和密码")

    lines = env_file.read_text(encoding="utf-8").splitlines() if env_file.is_file() else []
    updates = {
        ENV_USERNAME: final_user,
        ENV_PASSWORD: final_pwd,
    }
    seen: set[str] = set()
    new_lines: list[str] = []
    for line in lines:
        stripped = line.strip()
        matched_key = None
        if stripped and not stripped.startswith("#") and "=" in stripped:
            raw_key = stripped.removeprefix("export ").split("=", 1)[0].strip()
            if raw_key in updates:
                matched_key = raw_key
        if matched_key is not None:
            seen.add(matched_key)
            val = updates[matched_key]
            new_lines.append(f"{matched_key}={_format_env_value(val) if val else ''}")
        else:
            new_lines.append(line)
    for k, val in updates.items():
        if k not in seen:
            new_lines.append(f"{k}={_format_env_value(val) if val else ''}")

    env_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_file.with_suffix(".env.tmp")
    payload = ("\n".join(new_lines) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        tmp.replace(env_file)
        os.chmod(env_file, 0o600)
    except Exception:
        tmp.unlink(missing_ok=True)
        raise

    if final_user:
        os.environ[ENV_USERNAME] = final_user
    else:
        os.environ.pop(ENV_USERNAME, None)
    if final_pwd:
        os.environ[ENV_PASSWORD] = final_pwd
    else:
        os.environ.pop(ENV_PASSWORD, None)
    return library_credentials_status()


def _slider_captcha_active(page) -> bool:
    """Detect whether SHZU SSO has triggered its dynamic slider/image captcha."""
    try:
        slider = page.locator("#sliderCaptchaDiv")
        if slider.count() > 0:
            if slider.first.is_visible():
                inner = (slider.first.inner_html() or "").strip()
                if inner:
                    return True
    except Exception:
        pass
    try:
        captcha = page.locator("#captchaDiv, #captchaImg, input[name='captchaResponse']")
        if captcha.count() > 0 and captcha.first.is_visible():
            return True
    except Exception:
        pass
    return False


def _require_trusted_sso_origin(page) -> str:
    current = getattr(page, "url", "") or ""
    if _exact_https_origin(current) not in TRUSTED_SSO_ORIGINS:
        raise AccessBlocked("login_required", current)
    return current


def authenticate_shzu_carsi(page, cfg, event=lambda *a: None) -> bool:
    """Drive SHZU CARSI Discovery + authserver.shzu.edu.cn SSO with strict HTTPS origin pinning."""
    url = getattr(page, "url", "") or ""
    origin = _exact_https_origin(url)

    # Step 1: Library portal -> click 校外访问
    if origin in TRUSTED_LIBRARY_ORIGINS:
        event("library_portal_open", {"url": url})
        try:
            trigger = page.locator("text=校外访问").first
            if trigger.count() > 0:
                trigger.click()
                page.wait_for_timeout(1500)
                url = page.url
                origin = _exact_https_origin(url)
        except Exception as exc:
            event("library_portal_click_failed", {"url": url, "reason": str(exc)[:200]})

    # Step 2: CARSI Discovery Service -> select Shihezi University
    if origin in TRUSTED_CARSI_ORIGINS:
        institution = cfg.get("library_institution") or "Shihezi University"
        event("library_carsi_discovery", {"url": url, "institution": institution})
        try:
            search_box = page.locator("input[type='text'], input[type='search']").first
            if search_box.count() > 0 and search_box.is_visible():
                search_box.fill("石河子大学")
                page.wait_for_timeout(600)
            option = page.locator("text=石河子大学").first
            if option.count() > 0:
                option.click()
                page.wait_for_timeout(400)
            submit = page.locator("button:has-text('登录'), a:has-text('登录'), input[type='submit']").first
            if submit.count() > 0:
                submit.click()
                page.wait_for_timeout(1500)
                url = page.url
                origin = _exact_https_origin(url)
        except Exception as exc:
            event("library_carsi_select_failed", {"url": url, "reason": str(exc)[:200]})

    # Step 3: SHZU Unified Identity Authentication (exact https://authserver.shzu.edu.cn only)
    if origin in TRUSTED_SSO_ORIGINS:
        if _slider_captcha_active(page):
            raise AccessBlocked("captcha", url)
        user = (os.getenv(ENV_USERNAME) or "").strip()
        pwd = (os.getenv(ENV_PASSWORD) or "").strip()
        if not user or not pwd:
            raise AccessBlocked("login_required", url)
        event("library_sso_login", {"url": url})
        _require_trusted_sso_origin(page)
        page.locator("#username").fill(user)
        _require_trusted_sso_origin(page)
        page.locator("#password").fill(pwd)
        try:
            remember = page.locator("#rememberMe")
            if remember.count() > 0 and not remember.is_checked():
                remember.check()
        except Exception:
            pass
        # Re-verify exact trusted origin and captcha state immediately before submitting credentials.
        page.wait_for_timeout(400)
        _require_trusted_sso_origin(page)
        if _slider_captcha_active(page):
            raise AccessBlocked("captcha", page.url)
        page.locator("#login_submit").click()
        try:
            page.wait_for_load_state("domcontentloaded", timeout=15000)
        except Exception:
            pass
        page.wait_for_timeout(800)
        if _slider_captcha_active(page):
            raise AccessBlocked("captcha", page.url)
        if _exact_https_origin(page.url) in TRUSTED_SSO_ORIGINS:
            raise AccessBlocked("login_required", page.url)
        return True
    return False


def fetch_via_library(paper_data: dict, landing_urls: list[str], cfg: dict, browser, event=lambda *a: None) -> list[dict]:
    """Tier-4 fallback: open DOI/publisher pages under persistent CARSI Chrome session and harvest docs."""
    targets: list[str] = []
    doi = (paper_data.get("doi") or "").strip()
    if doi:
        targets.append(f"https://doi.org/{quote(doi, safe='/')}")
    for u in landing_urls:
        if u and u not in targets:
            targets.append(u)
    if not targets:
        return []

    browser.start()
    page = browser.page
    allow_fake = cfg.get("allow_fake_ip_dns", False)
    harvested: list[dict] = []
    seen_urls: set[str] = set()

    for target in targets[:3]:
        try:
            public_url(target, allow_fake_ip=allow_fake)
        except Exception:
            continue
        event("library_attempt", {"url": target})
        response = page.goto(target, wait_until="domcontentloaded")
        authenticate_shzu_carsi(page, cfg, event)
        html = page.content()
        final_url = page.url
        parsed = Page(html, final_url)
        docs = parsed.documents()

        # If publisher page has no direct PDF yet, look for Institutional / CARSI / Shibboleth login link.
        if not docs:
            inst_links = [
                link["url"] for link in parsed.links
                if link.get("url", "").startswith("http") and _INSTITUTIONAL_LINK_RE.search(link.get("text", "") + " " + link.get("url", ""))
            ]
            for inst_url in inst_links[:1]:
                try:
                    public_url(inst_url, allow_fake_ip=allow_fake)
                except Exception:
                    continue
                event("library_institutional_login_follow", {"url": inst_url})
                page.goto(inst_url, wait_until="domcontentloaded")
                authenticate_shzu_carsi(page, cfg, event)
                # After SSO, revisit target paper if we landed on a portal instead of the article.
                if doi and doi.lower() not in page.url.lower():
                    page.goto(target, wait_until="domcontentloaded")
                    authenticate_shzu_carsi(page, cfg, event)
                html = page.content()
                final_url = page.url
                parsed = Page(html, final_url)
                docs = parsed.documents()

        reason = challenge(html, final_url, response.status if response else 200)
        if reason and not docs:
            raise AccessBlocked(reason, final_url)

        for item in docs[:16]:
            u = item.get("url")
            if u and u not in seen_urls:
                seen_urls.add(u)
                harvested.append({**item, "discovery_url": final_url, "binding": "library_carsi"})
        if any(item.get("role") == "paper" for item in harvested):
            break
    return harvested
