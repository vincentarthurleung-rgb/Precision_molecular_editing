"""Shared persistent Chrome / optional CDP-attached browser with explicit snapshots and manual handoff."""
from __future__ import annotations

import os
from pathlib import Path
import shutil

from .net import AccessBlocked, Page, challenge, public_url
from .._vendor.io import atomic_write_json


def find_system_chrome() -> str | None:
    """Prefer installed stable Google Chrome / Chromium for persistent login state compatibility."""
    override = os.environ.get("PME_DOWNLOAD_BROWSER", "").strip()
    if override:
        p = Path(override)
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        found = shutil.which(override)
        if found:
            return found
    for binary in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
        found = shutil.which(binary)
        if found:
            return found
    return None


def shared_profile_root(project_root: Path | None = None) -> Path:
    from .config import PROJECT
    base = Path(project_root or PROJECT).resolve()
    return base / "work" / "library_profile"


class Browser:
    def __init__(self, root, cfg, event=lambda *a: None):
        self.root, self.cfg, self.event = Path(root), cfg, event
        self.runtime = self.cdp_browser = self.context = self.page = None
        self.attached_cdp = False
        self.owns_page = False
        self.counter = 0

    def _profile_dir(self) -> Path:
        if self.cfg.get("browser_shared_profile", True):
            return shared_profile_root() / "profile"
        return self.root / "profile"

    def start(self, *, headed=False):
        if self.context and self.page:
            return
        from playwright.sync_api import sync_playwright
        from .config import PROJECT
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(PROJECT / "work" / "download_browser"))
        self.runtime = sync_playwright().start()
        self.root.mkdir(parents=True, exist_ok=True)
        cdp_url = (self.cfg.get("browser_cdp_url") or "").strip()
        try:
            if cdp_url and not headed:
                # Connect to user's already-running Chrome / ego-lite / BrowserOS via local CDP.
                # Reuses existing login cookies in a fresh isolated tab without disturbing user tabs.
                self.cdp_browser = self.runtime.chromium.connect_over_cdp(cdp_url)
                self.context = self.cdp_browser.contexts[0] if self.cdp_browser.contexts else self.cdp_browser.new_context(accept_downloads=True)
                self.page = self.context.new_page()
                self.attached_cdp = True
                self.owns_page = True
                self.page.set_default_timeout(self.cfg["timeout_seconds"] * 1000)
                self.page.route("**/*", self._route)
                self.event("browser_cdp_attached", {"cdp_url": cdp_url})
                return

            profile_dir = self._profile_dir()
            profile_dir.mkdir(parents=True, exist_ok=True)
            proxy = {"server": self.cfg["proxy"]} if self.cfg.get("proxy") else None
            launch_kwargs = {
                "headless": False if headed else self.cfg["browser_headless"],
                "accept_downloads": True,
                "proxy": proxy,
                "args": ["--disable-blink-features=AutomationControlled"],
            }
            system_chrome = find_system_chrome()
            if system_chrome:
                launch_kwargs["executable_path"] = system_chrome
            try:
                self.context = self.runtime.chromium.launch_persistent_context(
                    str(profile_dir), **launch_kwargs
                )
            except Exception:
                # Fallback to bundled Playwright Chromium if system Chrome fails to launch.
                if "executable_path" in launch_kwargs:
                    launch_kwargs.pop("executable_path", None)
                    self.context = self.runtime.chromium.launch_persistent_context(
                        str(profile_dir), **launch_kwargs
                    )
                else:
                    raise
            self.context.set_default_timeout(self.cfg["timeout_seconds"] * 1000)
            self.context.route("**/*", self._route)
            self.page = self.context.pages[0] if self.context.pages else self.context.new_page()
        except Exception:
            self.close()
            raise

    def _route(self, route):
        try:
            public_url(route.request.url, allow_fake_ip=self.cfg.get("allow_fake_ip_dns", False))
            route.continue_()
        except Exception:
            route.abort()

    def snapshot(self, url):
        public_url(url, allow_fake_ip=self.cfg.get("allow_fake_ip_dns", False))
        self.start()
        response = self.page.goto(url, wait_until="domcontentloaded")
        html = self.page.content()
        final = self.page.url
        self.counter += 1
        snap = Page(html, final).snapshot()
        directory = self.root / "snapshots"
        directory.mkdir(parents=True, exist_ok=True)
        from .store import now
        import hashlib
        name = now().replace(":", "-") + "_" + hashlib.sha256(final.encode()).hexdigest()[:8]
        atomic_write_json(directory / (name + ".json"), snap)
        self.event("browser_snapshot", {"url": final, "path": str(directory / (name + ".json"))})
        reason = challenge(html, final, response.status if response else 200)
        if reason:
            try:
                self.page.screenshot(path=str(directory / (name + ".png")))
            except Exception:
                pass
            raise AccessBlocked(reason, final)
        return Page(html, final)

    def fetch(self, url):
        public_url(url, allow_fake_ip=self.cfg.get("allow_fake_ip_dns", False))
        self.start()
        from .net import Network
        net = Network(self.cfg, self.event)
        try:
            # Keep authenticated downloads bounded and validate every redirect.
            for cookie in self.context.cookies(url):
                net.client.cookies.set(cookie["name"], cookie["value"], domain=cookie["domain"], path=cookie["path"])
            return net.get(url)
        finally:
            net.close()

    def close(self):
        errors = []
        try:
            if self.attached_cdp:
                # Only close the tab we created; never close the user's browser.
                if self.owns_page and self.page is not None:
                    try:
                        self.page.close()
                    except Exception as exc:
                        errors.append(f"page.close: {type(exc).__name__}: {exc}")
            elif self.context:
                try:
                    self.context.close()
                except Exception as exc:
                    errors.append(f"context.close: {type(exc).__name__}: {exc}")
        finally:
            if self.runtime:
                try:
                    self.runtime.stop()
                except Exception as exc:
                    errors.append(f"runtime.stop: {type(exc).__name__}: {exc}")
            self.cdp_browser = self.context = self.page = self.runtime = None
            self.attached_cdp = False
            self.owns_page = False
        if errors:
            raise RuntimeError("; ".join(errors))


def manual(root, jid, url, cfg):
    browser = Browser(Path(root) / "jobs" / jid / "browser", cfg)
    from .store import Store
    store = Store(root)
    import fcntl
    lock = (browser.root.parent / "worker.lock").open("a")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        public_url(url, allow_fake_ip=cfg.get("allow_fake_ip_dns", False))
        browser.start(headed=True)
        browser.page.goto(url, wait_until="domcontentloaded")
        store.event(jid, "manual_browser_opened", {"url": url})
        (browser.root / "manual_ready").touch()
        # User operates the isolated window and closes it when finished.
        while browser.context and browser.context.pages:
            browser.page.wait_for_timeout(1000)
    except Exception as exc:
        store.event(jid, "manual_browser_closed_or_failed", {"error_type": type(exc).__name__, "reason": str(exc)[:350]})
    finally:
        browser.close()
        lock.close()


def open_library_window(cfg, url: str | None = None):
    """Open a visible persistent Chrome window for one-time SHZU CARSI login / captcha completion."""
    target = url or cfg.get("library_url") or "https://lib.shzu.edu.cn/"
    public_url(target, allow_fake_ip=cfg.get("allow_fake_ip_dns", False))
    root = shared_profile_root()
    root.mkdir(parents=True, exist_ok=True)
    # Force persistent shared profile when user opens the dedicated library login window.
    local_cfg = {**cfg, "browser_shared_profile": True, "browser_cdp_url": ""}
    browser = Browser(root, local_cfg)
    try:
        browser.start(headed=True)
        browser.page.goto(target, wait_until="domcontentloaded")
        while browser.context and browser.context.pages:
            browser.page.wait_for_timeout(1000)
    finally:
        browser.close()


if __name__ == "__main__":
    import sys
    from .config import load
    config = load(sys.argv[1])
    if len(sys.argv) >= 3 and sys.argv[2] == "--library-login":
        open_library_window(config, sys.argv[3] if len(sys.argv) >= 4 else None)
    else:
        manual(config["root"], sys.argv[2], sys.argv[3], config)
