"""Remote authentication is tested with local signing keys, never Cloudflare credentials."""
import json
import time
from pathlib import Path
from types import SimpleNamespace

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from precision_molecular_editing.downloads.access import AccessGate


ENV = {'PME_PUBLIC_ORIGIN': 'https://research.example.com',
       'CF_ACCESS_TEAM_DOMAIN': 'https://test-team.cloudflareaccess.com',
       'CF_ACCESS_AUD': 'test-application', 'PME_ALLOWED_EMAILS': 'owner@example.com'}


def claims():
    return {'iss': ENV['CF_ACCESS_TEAM_DOMAIN'], 'aud': ENV['CF_ACCESS_AUD'], 'iat': int(time.time()),
            'exp': int(time.time()) + 300, 'sub': 'test-user', 'email': 'owner@example.com', 'type': 'app'}


def test_remote_configuration_fails_closed():
    assert AccessGate({}).host is None
    with pytest.raises(ValueError):
        AccessGate({'PME_PUBLIC_ORIGIN': 'https://research.example.com'})
    with pytest.raises(ValueError):
        AccessGate({**ENV, 'CF_ACCESS_TEAM_DOMAIN': 'https://attacker.example.com'})
    with pytest.raises(ValueError):
        AccessGate({**ENV, 'PME_PUBLIC_ORIGIN': 'http://research.example.com'})
    with pytest.raises(ValueError):
        AccessGate({**ENV, 'PME_PUBLIC_ORIGIN': 'https://testserver'})


@pytest.mark.parametrize('change', [None, 'email', 'aud', 'iss', 'exp', 'signature', 'missing_exp'])
def test_cloudflare_token_signature_identity_and_expiry(change):
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    gate = AccessGate(ENV)
    gate.jwks = SimpleNamespace(get_signing_key_from_jwt=lambda token: SimpleNamespace(key=private.public_key()))
    payload = claims()
    if change in ('email', 'aud', 'iss'):
        payload[change] = 'wrong-value'
    if change == 'exp':
        payload['exp'] = int(time.time()) - 1
    if change == 'missing_exp':
        payload.pop('exp')
    signing_key = rsa.generate_private_key(public_exponent=65537, key_size=2048) if change == 'signature' else private
    token = jwt.encode(payload, signing_key, algorithm='RS256', headers={'kid': 'test-key'})
    assert gate.verify(token) is (change is None)
    assert not gate.verify('')


def test_remote_middleware_rejects_unauthenticated_and_cross_origin(tmp_path, monkeypatch):
    from precision_molecular_editing.downloads import web
    from precision_molecular_editing.downloads.config import DEFAULTS
    for key, value in ENV.items():
        monkeypatch.setenv(key, value)
    cfg = {**DEFAULTS, 'root': str(tmp_path/'downloads'), 'env_file': str(tmp_path/'absent.env')}
    monkeypatch.setattr(web, 'load', lambda p: cfg)
    private = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    monkeypatch.setattr(jwt.PyJWKClient, 'get_signing_key_from_jwt', lambda self, token: SimpleNamespace(key=private.public_key()))
    app = web.create_app(tmp_path/'config.json')
    token = jwt.encode(claims(), private, algorithm='RS256')
    with TestClient(app, base_url='https://research.example.com') as c:
        assert c.get('/api/library').status_code == 401
        headers = {'Cf-Access-Jwt-Assertion': token}
        assert c.get('/api/library', headers=headers).status_code == 200
        # SSO navigation arrives cross-site; safe authenticated GET must work.
        assert c.get('/', headers={**headers, 'Sec-Fetch-Site': 'cross-site'}).status_code == 200
        assert c.post('/api/jobs', headers={**headers, 'Origin': 'https://evil.example.com'}, json={}).status_code == 403
        assert c.get('/healthz', headers=headers).json()['status'] == 'ok'
    with TestClient(app, base_url='http://localhost') as c:
        assert c.get('/healthz').status_code == 200
    with TestClient(app, base_url='https://unconfigured.example.com') as c:
        assert c.get('/').status_code == 403


def test_bundled_chemir_has_real_schema_and_rejects_invalid_record():
    from precision_molecular_editing.upstream import ChemIR
    native = ChemIR()
    assert native.schema['properties']['record_type']['const'] == 'reaction_instance'
    assert native.validate({})
    assert len(native.fingerprint) == 6
