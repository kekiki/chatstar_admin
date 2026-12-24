import os
import unittest
from unittest.mock import patch

import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    'ADMIN_PUBLIC_HOST': '', 'CF_ACCESS_REQUIRED': '0',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import get_db
    from main import app
    from models import AppList, AppNewUserReward

PAGE = '/admin/new_user_rewards'
API = '/admin/api/new_user_rewards'
PACKAGE = 'com.example.first'
OTHER_PACKAGE = 'com.example.second'
SETTINGS = {'enabled': False, 'diamonds': 30, 'call_cards': 1, 'match_cards': 2, 'chat_cards': 0}


class NewUserRewardAdminTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(AppList.__table__.create)
            await conn.run_sync(AppNewUserReward.__table__.create)
        self.sessions = async_sessionmaker(engine)
        async with self.sessions.begin() as db:
            db.add_all([AppList(package_name=PACKAGE, app_name='First App'),
                        AppList(package_name=OTHER_PACKAGE, app_name='Second App')])

        async def override():
            async with self.sessions() as db:
                yield db

        overrides = patch.dict(app.dependency_overrides, {get_db: override})
        overrides.start()
        self.addCleanup(overrides.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)

    def login(self):
        self.client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))

    async def test_login_is_required_for_page_and_all_mutations(self):
        page = await self.client.get(PAGE)
        self.assertEqual(page.status_code, 302)
        self.assertEqual(page.headers['location'], '/login')
        for method, url in [('POST', API), ('PUT', f'{API}/{PACKAGE}'), ('DELETE', f'{API}/{PACKAGE}')]:
            response = await self.client.request(method, url, json={'package_name': PACKAGE, **SETTINGS})
            self.assertEqual(response.status_code, 401)

    async def test_create_filter_update_and_delete_one_config_per_app(self):
        self.login()
        empty = await self.client.get(PAGE)
        self.assertEqual(empty.status_code, 200, empty.text)
        self.assertIn('暂无新用户奖励配置', empty.text)

        result = await self.client.post(API, json={'package_name': PACKAGE, **SETTINGS})
        self.assertEqual(result.status_code, 200, result.text)
        duplicate = await self.client.post(API, json={'package_name': PACKAGE, **SETTINGS, 'diamonds': 999})
        self.assertEqual(duplicate.status_code, 409, duplicate.text)
        second = await self.client.post(API, json={'package_name': OTHER_PACKAGE, **SETTINGS, 'diamonds': 40})
        self.assertEqual(second.status_code, 200, second.text)

        filtered = await self.client.get(PAGE, params={'package_name': PACKAGE})
        self.assertIn(f'data-package="{PACKAGE}" data-enabled="false"', filtered.text)
        self.assertNotIn(f'data-package="{OTHER_PACKAGE}"', filtered.text)
        self.assertIn('data-diamonds="30"', filtered.text)

        updated = await self.client.put(f'{API}/{PACKAGE}', json={**SETTINGS, 'enabled': True, 'diamonds': 25})
        self.assertEqual(updated.status_code, 200, updated.text)
        page = await self.client.get(PAGE)
        self.assertIn(f'data-package="{PACKAGE}" data-enabled="true"', page.text)
        self.assertIn('data-diamonds="25"', page.text)
        self.assertIn('data-diamonds="40"', page.text)

        removed = await self.client.delete(f'{API}/{PACKAGE}')
        self.assertEqual(removed.status_code, 200, removed.text)
        page = await self.client.get(PAGE)
        self.assertNotIn(f'data-package="{PACKAGE}"', page.text)
        self.assertIn(f'data-package="{OTHER_PACKAGE}"', page.text)
        self.assertEqual((await self.client.delete(f'{API}/{PACKAGE}')).status_code, 404)
        self.assertEqual((await self.client.put(f'{API}/{PACKAGE}', json=SETTINGS)).status_code, 404)

    async def test_unknown_apps_and_invalid_quantities_are_rejected(self):
        self.login()
        response = await self.client.post(API, json={'package_name': 'com.example.invalid', **SETTINGS})
        self.assertEqual(response.status_code, 404)
        for value in [-1, 1.5, True, '3', 2_147_483_648]:
            response = await self.client.post(API, json={'package_name': PACKAGE, **SETTINGS, 'chat_cards': value})
            self.assertEqual(response.status_code, 422, response.text)
        created = await self.client.post(API, json={'package_name': PACKAGE, **SETTINGS})
        self.assertEqual(created.status_code, 200, created.text)
        invalid_update = await self.client.put(f'{API}/{PACKAGE}', json={**SETTINGS, 'match_cards': -1})
        self.assertEqual(invalid_update.status_code, 422)
        async with self.sessions() as db:
            row = await db.get(AppNewUserReward, PACKAGE)
            self.assertEqual(row.match_cards, SETTINGS['match_cards'])
