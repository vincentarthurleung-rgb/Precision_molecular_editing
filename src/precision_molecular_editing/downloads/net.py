"""Bounded HTTP, public-address validation, and auditable page parsing."""
from __future__ import annotations

import ipaddress
import re
import socket
import time
from html.parser import HTMLParser
from urllib.parse import unquote, urljoin, urlsplit

import httpx


class AccessBlocked(Exception):
    def __init__(self, reason, url):
        self.reason, self.url = reason, url
        super().__init__(reason)


def public_url(url, *, allow_fake_ip=False):
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("仅允许不含凭据的 HTTP(S) 地址")
    try:
        literal = ipaddress.ip_address(parsed.hostname)
    except ValueError:
        literal = None
    addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80), type=socket.SOCK_STREAM)
    synthetic = ipaddress.ip_network("198.18.0.0/15")
    def allowed(raw):
        address = ipaddress.ip_address(raw)
        return address.is_global or (allow_fake_ip and literal is None and address.version == 4 and address in synthetic)
    if not addresses or any(not allowed(a[4][0]) for a in addresses):
        raise ValueError("拒绝本机、内网或保留地址")
    return url


def challenge(text, url, status=200):
    text = text[:100000].lower()
    # Match challenge indicators, not a publisher's ordinary login navigation.
    if any(s in text for s in ("g-recaptcha", "hcaptcha", "cf-chl-", "verify you are human", "unusual traffic", "checking your browser", "captcha-container")):
        return "captcha"
    if status in (401, 403, 429):
        return "rate_limited" if status == 429 else "access_restricted"
    if re.search(r'<input[^>]+type=[\"\']password', text) or any(s in text for s in ("sign in to access this article", "log in to access this article")):
        return "login_required"
    return None


class Page(HTMLParser):
    def __init__(self, text, url):
        super().__init__(convert_charrefs=True)
        self.url, self.links, self.meta, self.parts, self.current = url, [], {}, [], None
        self.hidden = 0
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("script", "style"):
            self.hidden += 1
        if tag == "meta":
            key = attrs.get("name", attrs.get("property", "")).lower()
            self.meta.setdefault(key, []).append(attrs.get("content", ""))
        if tag in ("iframe", "embed", "object"):
            href = attrs.get("src", attrs.get("data"))
            if href:
                self.links.append({"url": urljoin(self.url, href), "text": "embedded document"})
        if tag == "a" and attrs.get("href"):
            self.current = {"url": urljoin(self.url, attrs["href"]), "text": ""}
            self.links.append(self.current)

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)
        if tag == "a":
            self.current = None

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)
            if self.current is not None:
                self.current["text"] += data

    def snapshot(self):
        return {"url": self.url, "meta": self.meta,
                "text": " ".join(self.parts)[:14000], "links": self.links[:120]}

    def documents(self):
        links = [{"url": urljoin(self.url, u), "text": "citation_pdf_url", "role": "paper", "binding": "publisher_metadata"}
                 for u in self.meta.get("citation_pdf_url", [])]
        for link in self.links:
            # In-page supplement anchors point to the same HTML article, not an attachment.
            if link["url"].split("#")[0] == self.url.split("#")[0]:
                continue
            # Hostnames such as s100.copyright.com are not SI compound labels.
            label = (link["text"] + " " + unquote(urlsplit(link["url"]).path)).lower()
            si = bool(re.search(r'supporting|supplement(?:ary|al)?|(?:^|[/_.-])(?:suppl|suppinfo|s\d{3})(?:[/_.-]|$)|esm\d*|\bsi\b', label))
            if si or re.search(r'\.pdf(?:[?#]|$)|\[pdf\]|download.*pdf|embedded document', label):
                links.append({**link, "role": "si" if si else "paper", "binding": "explicit_attachment_link" if si else "page_link"})
        return list({(a["url"], a["role"]): a for a in links if urlsplit(a["url"]).scheme in ("http", "https")}.values())


class Network:
    def __init__(self, cfg, event=lambda *a: None, guard=None):
        self.cfg, self.event = cfg, event
        self.guard = guard or (lambda url: public_url(url, allow_fake_ip=cfg.get("allow_fake_ip_dns", False)))
        self.last = {}
        self.client = httpx.Client(timeout=cfg["timeout_seconds"], follow_redirects=False,
                                   proxy=cfg.get("proxy") or None,
                                   headers={"User-Agent": "PrecisionMolecularEditing/0.1 (local literature acquisition)"})

    def close(self):
        self.client.close()

    def get(self, url):
        for redirect in range(8):
            self.guard(url)
            host = urlsplit(url).netloc
            delay = self.cfg["request_interval_seconds"] - (time.monotonic() - self.last.get(host, 0))
            if delay > 0:
                time.sleep(delay)
            for attempt in range(self.cfg["http_retries"] + 1):
                self.last[host] = time.monotonic()
                try:
                    with self.client.stream("GET", url) as r:
                        status, headers = r.status_code, dict(r.headers)
                        if status in (301, 302, 303, 307, 308) and headers.get("location"):
                            url = urljoin(url, headers["location"])
                            break
                        data = bytearray()
                        deadline = time.monotonic() + self.cfg["timeout_seconds"] * 3
                        for chunk in r.iter_bytes():
                            if time.monotonic() > deadline:
                                raise ValueError("传输总时长超过限制，进度可稍后重试")
                            data.extend(chunk)
                            if len(data) > self.cfg["max_file_mb"] * 1024 * 1024:
                                raise ValueError("文件超过大小限制")
                        data = bytes(data)
                    self.event("http", {"url": url, "http_status": status, "bytes": len(data), "attempt": attempt + 1})
                    reason = None if data[:1024].lstrip().startswith(b"%PDF-") else challenge(data.decode("utf-8", errors="replace"), url, status)
                    if reason:
                        raise AccessBlocked(reason, url)
                    if status >= 500 and attempt < self.cfg["http_retries"]:
                        continue
                    if status >= 400:
                        raise ValueError(f"HTTP {status}")
                    return data, url, headers
                except httpx.TransportError:
                    if attempt >= self.cfg["http_retries"]:
                        raise
            else:
                raise ValueError("请求重试已用尽")
        raise ValueError("重定向次数超限")

    def page(self, url):
        data, final, headers = self.get(url)
        if data[:1024].lstrip().startswith(b"%PDF-"):
            return None, (data, final, headers)
        return Page(data.decode("utf-8", errors="replace"), final), None
