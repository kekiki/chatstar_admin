import time

import pytest
import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jose import jwt
from jose.utils import base64url_encode, long_to_bytes

from cloudflare_access import AccessVerifier, CloudflareAccessMiddleware

HOST = 'admin.chatstarapp.xyz'
TEAM = 'example.cloudflareaccess.com'
EMAIL = 'owner@example.com'
AUD = 'example-audience'


@pytest.fixture(scope='module')
def keys():
    return rsa.newkeys(2048)


@pytest.fixture
def access(keys):
    public, private = keys
    verifier = AccessVerifier(TEAM, AUD)
    verifier.keys = {'example-key': {
        'kty': 'RSA', 'alg': 'RS256', 'kid': 'example-key',
        'n': base64url_encode(long_to_bytes(public.n)).decode(),
        'e': base64url_encode(long_to_bytes(public.e)).decode(),
    }}
    verifier.refresh_at = time.monotonic() + 300

    def issue(**overrides):
        claims = {'email': EMAIL, 'iss': f'https://{TEAM}', 'aud': [AUD], 'exp': int(time.time()) + 120}
        return jwt.encode(claims | overrides, private.save_pkcs1(), algorithm='RS256', headers={'kid': 'example-key'})

    app = FastAPI()
    app.add_middleware(CloudflareAccessMiddleware, verifier=verifier, public_host=HOST)

    @app.get('/login')
    def login():
        return 'login form'

    @app.get('/health')
    def health():
        return 'ok'

    with TestClient(app, base_url=f'https://{HOST}') as client:
        yield client, issue


def test_access_requires_assertion_even_on_login(access):
    client, issue = access
    assert client.get('/login').status_code == 403
    assert client.get('/login', headers={'cf-access-jwt-assertion': issue()}).status_code == 200
    assert client.get('/login', headers={
        'host': 'chatstar-admin.fly.dev', 'cf-access-jwt-assertion': issue(),
    }).status_code == 403
    assert client.get('/health').status_code == 200


def test_access_accepts_multiple_identities_authorized_by_cloudflare(access):
    client, issue = access
    for email in (EMAIL, 'second-operator@example.com'):
        assert client.get('/login', headers={'cf-access-jwt-assertion': issue(email=email)}).status_code == 200


@pytest.mark.parametrize('claims', [
    {'email': ''}, {'email': None}, {'aud': ['other']},
    {'iss': 'https://other.cloudflareaccess.com'}, {'exp': 1},
])
def test_access_rejects_missing_identity_or_invalid_claims(access, claims):
    client, issue = access
    assert client.get('/login', headers={'cf-access-jwt-assertion': issue(**claims)}).status_code == 403
