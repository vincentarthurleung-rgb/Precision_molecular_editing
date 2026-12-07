"""One Chromium profile per job, explicit snapshots and manual challenge handoff."""
from __future__ import annotations

import os
from pathlib import Path

from .net import AccessBlocked, Page, challenge, public_url
from .._vendor.io import atomic_write_json


class Browser:
    def __init__(self, root, cfg, event=lambda *a: None):
        self.root, self.cfg, self.event = Path(root), cfg, event
        self.runtime = self.context = self.page = None
        self.counter = 0

    def start(self, *, headed=False):
        if self.context:
            return
        from playwright.sync_api import sync_playwright
        from .config import PROJECT
        os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(PROJECT / "work" / "download_browser"))
        self.runtime = sync_playwright().start()
        self.root.mkdir(parents=True, exist_ok=True)
        proxy = {"server": self.cfg["proxy"]} if self.cfg.get("proxy") else None
        try:
            self.context = self.runtime.chromium.launch_persistent_context(
                str(self.root / "profile"), headless=False if headed else self.cfg["browser_headless"],
                accept_downloads=True, proxy=proxy,
            )
        except Exception:
            self.runtime.stop()
            self.runtime = None
            raise
        self.context.set_default_timeout(self.cfg["timeout_seconds"] * 1000)
        self.context.route("**/*", self._route)
        self.page = self.context.pages[0] if self.context.pages else self.context.new_page()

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
        directory.mkdir(exist_ok=True)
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
        try:
            if self.context:
                self.context.close()
        finally:
            if self.runtime:
                self.runtime.stop()
            self.context = self.runtime = self.page = None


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
        while browser.context.pages:
            browser.page.wait_for_timeout(1000)
    except Exception as exc:
        store.event(jid, "manual_browser_closed_or_failed", {"error_type": type(exc).__name__, "reason": str(exc)[:350]})
    finally:
        browser.close()
        lock.close()


if __name__ == "__main__":
    import sys
    from .config import load
    from .store import Store
    config = load(sys.argv[1])
    job = Store(config["root"]).job(sys.argv[2])
    manual(config["root"], job["id"], sys.argv[3], job["config"])
