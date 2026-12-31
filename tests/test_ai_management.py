import os
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    'ADMIN_PUBLIC_HOST': '', 'CF_ACCESS_REQUIRED': '0',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import get_db
    from main import app
    from models.ai_settings import AISettings

PAGE = '/admin/ai_management'
SAVE = '/admin/api/ai_management'
DEFAULTS = {
    'anchors_online': True, 'auto_reply_enabled': True, 'greetings_enabled': True,
    'greeting_first_min_seconds': 8, 'greeting_first_max_seconds': 15,
    'greeting_initial_min_seconds': 60, 'greeting_initial_max_seconds': 120,
    'greeting_growth': 2, 'greeting_max_interval_seconds': 600, 'greeting_daily_limit': 20,
}


class AIManagementTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(AISettings.__table__.create)
        self.sessions = async_sessionmaker(engine)

        async def database():
            async with self.sessions() as session:
                yield session

        overrides = patch.dict(app.dependency_overrides, {get_db: database})
        overrides.start()
        self.addCleanup(overrides.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)

    def login(self):
        self.client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))

    async def test_authentication_required(self):
        self.assertEqual((await self.client.get(PAGE)).status_code, 302)
        self.assertEqual((await self.client.put(SAVE, json=DEFAULTS)).status_code, 401)

    async def test_defaults_and_persisted_singleton(self):
        self.login()
        page = await self.client.get(PAGE)
        self.assertEqual(page.status_code, 200, page.text)
        self.assertIn('href="/admin/ai_management" class="active" aria-current="page"', page.text)
        self.assertIn('id="adminMenuSearch"', page.text)
        for key in ('anchors_online', 'auto_reply_enabled', 'greetings_enabled'):
            self.assertRegex(page.text, rf'id="{key}"\s+aria-describedby="{key}-help" checked')
        self.assertRegex(page.text, r'id="greeting_daily_limit"\s+value="20"')
        settings = DEFAULTS | {'anchors_online': False, 'auto_reply_enabled': False, 'greeting_daily_limit': 5}
        response = await self.client.put(SAVE, json=settings)
        self.assertEqual(response.status_code, 200, response.text)
        settings |= {'greetings_enabled': False, 'greeting_growth': 1.5}
        response = await self.client.put(SAVE, json=settings)
        self.assertEqual(response.status_code, 200, response.text)
        async with self.sessions() as db:
            saved, = await db.scalars(select(AISettings))
            self.assertEqual(saved.id, 1)
            self.assertEqual({key: getattr(saved, key) for key in settings}, settings)
        page = await self.client.get(PAGE)
        self.assertRegex(page.text, r'id="greeting_daily_limit"\s+value="5"')
        self.assertNotIn('aria-describedby="anchors_online-help" checked', page.text)

    async def test_admin_assets_are_served_for_login_and_authenticated_pages(self):
        login = await self.client.get('/login')
        self.assertIn('href="/static/admin-ui.css"', login.text)
        self.assertIn('autocomplete="current-password"', login.text)
        logo = '/static/chatstar-app-logo.webp'
        self.assertIn(f'class="login-orbit-logo" src="{logo}"', login.text)
        self.login()
        page = await self.client.get(PAGE)
        self.assertEqual(page.status_code, 200)
        for response in (login, page):
            self.assertIn(f'class="admin-brand-mark" src="{logo}"', response.text)
            self.assertIn(f'rel="icon" type="image/webp" href="{logo}"', response.text)
        for path, media_type in (
            ('/static/admin-ui.css', 'text/css'), ('/static/admin-ui.js', 'javascript'), (logo, 'image/webp'),
        ):
            response = await self.client.get(path)
            self.assertEqual(response.status_code, 200)
            self.assertIn(media_type, response.headers['content-type'])

    async def test_validation_does_not_replace_settings(self):
        self.login()
        self.assertEqual((await self.client.put(SAVE, json=DEFAULTS)).status_code, 200)
        for invalid in ({'greeting_first_max_seconds': 1}, {'greeting_initial_min_seconds': 150},
                        {'greeting_max_interval_seconds': 30}, {'greeting_daily_limit': 0},
                        {'greeting_growth': 0.5}, {'greeting_first_min_seconds': 1.5},
                        {'auto_reply_enabled': 'false'}, {'anchors_online': None}):
            with self.subTest(invalid=invalid):
                response = await self.client.put(SAVE, json=DEFAULTS | invalid)
                self.assertEqual(response.status_code, 422, response.text)
        async with self.sessions() as db:
            saved = await db.get(AISettings, 1)
            self.assertEqual({key: getattr(saved, key) for key in DEFAULTS}, DEFAULTS)
