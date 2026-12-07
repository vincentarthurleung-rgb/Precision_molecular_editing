"""Fail-closed Cloudflare Access validation; local-only remains the default."""
from __future__ import annotations

import os
import re
from urllib.parse import urlsplit


class AccessGate:
    def __init__(self, environ=None):
        env = os.environ if environ is None else environ
        self.origin = env.get("PME_PUBLIC_ORIGIN", "").rstrip("/")
        self.issuer = env.get("CF_ACCESS_TEAM_DOMAIN", "").rstrip("/")
        self.audience = env.get("CF_ACCESS_AUD", "")
        self.emails = {s.strip().casefold() for s in env.get("PME_ALLOWED_EMAILS", "").split(",") if s.strip()}
        self.host = None
        self.jwks = None
        if not self.origin:
            return
        url = urlsplit(self.origin)
        if url.scheme != "https" or not url.hostname or url.username or url.password or url.path or url.query or url.fragment or url.port:
            raise ValueError("PME_PUBLIC_ORIGIN 必须为不带路径或端口的 HTTPS 站点地址")
        if not re.fullmatch(r"(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}", url.hostname):
            raise ValueError("远程地址必须使用有效的公开DNS域名")
        if not re.fullmatch(r"https://[a-z0-9-]+\.cloudflareaccess\.com", self.issuer):
            raise ValueError("需要配置有效的 CF_ACCESS_TEAM_DOMAIN")
        if not self.audience or not self.emails or not all(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", e) for e in self.emails):
            raise ValueError("远程模式必须配置 CF_ACCESS_AUD 和 PME_ALLOWED_EMAILS")
        self.host = url.hostname
        import jwt
        self.jwks = jwt.PyJWKClient(self.issuer + "/cdn-cgi/access/certs", cache_keys=False, lifespan=300, timeout=10)

    def verify(self, token):
        if not token or not self.jwks:
            return False
        import jwt
        try:
            key = self.jwks.get_signing_key_from_jwt(token)
            claims = jwt.decode(token, key.key, algorithms=["RS256"], audience=self.audience,
                                issuer=self.issuer, options={"require": ["exp", "iat", "iss", "aud", "sub"]})
            return claims.get("type") == "app" and str(claims.get("email", "")).casefold() in self.emails
        except (jwt.PyJWTError, ValueError, KeyError):
            return False
