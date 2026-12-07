import os
from ipaddress import ip_network
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{k}': 'test' for k in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from login_guard import LoginGuard, client_source
    from routers import auth as auth_routes
    from main import app, secure_admin_requests


def test_login_cooldown_and_secure_cookie(monkeypatch, caplog):
    now = [0.0]
    monkeypatch.setattr(auth_routes, 'login_guard', LoginGuard(clock=lambda: now[0]))
    monkeypatch.setattr(auth_routes, 'ADMIN_COOKIE_SECURE', True)
    monkeypatch.setattr(auth_routes.auth, 'verify_password', lambda supplied, hashed: supplied == hashed)
    test_app = FastAPI()
    test_app.include_router(auth_routes.router)
    user = SimpleNamespace(username='admin', password='correct-test-password')
    db = SimpleNamespace(execute=AsyncMock(return_value=SimpleNamespace(scalar_one_or_none=lambda: user)))
    test_app.dependency_overrides[auth_routes.get_db] = lambda: db
    with TestClient(test_app, base_url='https://admin.chatstarapp.xyz', follow_redirects=False) as client:
        for _ in range(5):
            assert client.post('/login', data={'username': 'admin', 'password': 'wrong-secret'}).status_code == 401
        limit = client.post('/login', data={'username': 'admin', 'password': user.password})
        assert limit.status_code == 429
        assert limit.headers['retry-after'] == '300'
        assert db.execute.await_count == 5
        assert 'Admin login failed' in caplog.text
        assert 'wrong-secret' not in caplog.text
        now[0] = 301.0
        success = client.post('/login', data={'username': 'admin', 'password': user.password})
        assert success.status_code == 302
        assert success.headers['location'] == '/admin/dashboard'
        cookie = success.headers['set-cookie'].lower()
        assert all(flag in cookie for flag in ('secure', 'httponly', 'samesite=strict'))


def test_rate_limits_source_and_whole_worker():
    limiter = LoginGuard(clock=lambda: 0.0)
    for address in ('one', 'two', 'three'):
        for i in range(20):
            assert limiter.begin(address, f'{address}-{i}') == 0
        assert limiter.begin(address, 'unused') == 60
    assert limiter.begin('another', 'unused') == 60


def test_client_ip_only_uses_cf_header_for_trusted_peers():
    def request(peer):
        return Request({'type': 'http', 'headers': [(b'fly-client-ip', peer), (b'cf-connecting-ip', b'203.0.113.8')]})
    cf = (ip_network('192.0.2.0/24'),)
    assert client_source(request(b'198.51.100.10'), True, cf) == '198.51.100.10'
    assert client_source(request(b'192.0.2.10'), True, cf) == '203.0.113.8'


def test_public_middleware_restricts_host_and_cross_origin_writes(monkeypatch):
    monkeypatch.setitem(secure_admin_requests.__globals__, 'ADMIN_PUBLIC_HOST', 'admin.chatstarapp.xyz')
    probe = FastAPI()
    probe.middleware('http')(secure_admin_requests)

    @probe.post('/login')
    async def endpoint():
        return 'passed'

    with TestClient(probe, base_url='https://admin.chatstarapp.xyz') as client:
        assert client.post('/login', headers={'Origin': 'https://wrong.example.org'}).status_code == 403
        assert client.post('/login', headers={'Host': 'chatstar-admin.fly.dev'}).status_code == 403
        assert client.post('/login', headers={'Origin': 'https://admin.chatstarapp.xyz'}).status_code == 200


def test_public_app_rejects_unauthenticated_admin_without_db():
    client = TestClient(app, base_url='https://admin.chatstarapp.xyz', follow_redirects=False)
    assert client.get('/admin/dashboard').headers['location'] == '/login'
    assert client.get('/admin/api/preview_private_media?id=1').status_code == 401
    assert client.get('/docs').status_code == 404
