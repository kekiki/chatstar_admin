"""Validate Cloudflare Access assertions before serving the public admin."""
import asyncio
import re
import time

import httpx
from jose import JWTError, jwt
from starlette.datastructures import Headers
from starlette.responses import PlainTextResponse


class AccessVerifier:
    def __init__(self, team_domain: str, audience: str):
        if not re.fullmatch(r'[a-z0-9-]+\.cloudflareaccess\.com', team_domain):
            raise ValueError('CF_ACCESS_TEAM_DOMAIN must be a Cloudflare Access hostname')
        if not audience:
            raise ValueError('Cloudflare Access application audience is required')
        self.issuer = f'https://{team_domain}'
        self.audience = audience
        self.keys = {}
        self.refresh_at = 0.0
        self.lock = asyncio.Lock()

    async def _signing_key(self, kid):
        async with self.lock:
            if time.monotonic() >= self.refresh_at:
                # Rate-limit failed fetches as well as successful refreshes.
                self.keys = {}
                self.refresh_at = time.monotonic() + 15
                async with httpx.AsyncClient(timeout=5.0, trust_env=False) as client:
                    response = await client.get(f'{self.issuer}/cdn-cgi/access/certs')
                    response.raise_for_status()
                self.keys = {
                    key['kid']: key for key in response.json()['keys']
                    if key.get('kty') == 'RSA' and key.get('kid')
                }
                self.refresh_at = time.monotonic() + 300
            return self.keys.get(kid)

    async def allows(self, token: str) -> bool:
        if not token or len(token) > 8192:
            return False
        try:
            header = jwt.get_unverified_header(token)
            if header.get('alg') != 'RS256' or not isinstance(header.get('kid'), str):
                return False
            key = await self._signing_key(header['kid'])
            if not key:
                return False
            claims = jwt.decode(token, key, algorithms=['RS256'], issuer=self.issuer,
                                audience=self.audience, options={
                                    'require_exp': True, 'require_iss': True, 'require_aud': True,
                                })
            email = claims.get('email')
            # Cloudflare Access policies own the list of authorized users.
            return isinstance(email, str) and bool(email.strip())
        except (JWTError, httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError):
            return False


class CloudflareAccessMiddleware:
    def __init__(self, app, verifier: AccessVerifier, public_host: str):
        self.app = app
        self.verifier = verifier
        self.public_host = public_host

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'http' and not (scope['path'] == '/health' and scope['method'] == 'GET'):
            headers = Headers(scope=scope)
            assertions = headers.getlist('cf-access-jwt-assertion')
            if (headers.get('host', '').lower() != self.public_host or len(assertions) != 1
                    or not await self.verifier.allows(assertions[0])):
                response = PlainTextResponse('Forbidden', status_code=403, headers={'Cache-Control': 'no-store'})
                return await response(scope, receive, send)
        return await self.app(scope, receive, send)
