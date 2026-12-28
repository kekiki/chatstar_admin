import json
import os
import re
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
    from models import AppConfig, AppList

PAGE = '/admin/discovery_operations'
PACKAGE = 'com.chatstar.kekiki'


class DiscoveryOperationsAdminTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as connection:
            await connection.run_sync(AppList.__table__.create)
            await connection.run_sync(AppConfig.__table__.create)
        self.sessions = async_sessionmaker(engine)
        async with self.sessions.begin() as db:
            db.add_all([AppList(package_name=PACKAGE, app_name='Chatstar'),
                        AppList(package_name='test.other', app_name='Other')])

        async def database():
            async with self.sessions() as session:
                yield session

        overrides = patch.dict(app.dependency_overrides, {get_db: database})
        overrides.start()
        self.addCleanup(overrides.stop)
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)

    async def form(self):
        self.client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))
        page = await self.client.get(PAGE)
        self.assertEqual(page.status_code, 200, page.text)
        self.assertIn('nilingqi623@gmail.com', page.text)
        return {'package_name': PACKAGE,
                'csrf_token': re.search(r'name="csrf_token" value="([a-f0-9]+)"', page.text).group(1)}

    async def test_authentication_csrf_and_contact_validation(self):
        self.assertEqual((await self.client.get(PAGE)).status_code, 302)
        anonymous_post = await self.client.post(PAGE, data={
            'package_name': PACKAGE, 'csrf_token': 'bad'})
        self.assertEqual(anonymous_post.status_code, 302)
        self.assertEqual(anonymous_post.headers['location'], '/login')
        form = await self.form()
        self.assertEqual((await self.client.post(PAGE, data={**form, 'csrf_token': 'bad'})).status_code, 403)
        self.assertEqual((await self.client.post(PAGE, data={**form, 'package_name': 'bad.app'})).status_code, 404)
        for inputs in [{'email_value': 'mailto:redirect@example.test', 'email_enabled': '1', 'email_order': '1'},
                       {'telegram_enabled': '1', 'telegram_order': '2'},
                       {'email_value': 'name@example.test', 'email_order': '1',
                        'whatsapp_value': '+14155552671', 'whatsapp_order': '1'}]:
            result = await self.client.post(PAGE, data={**form, **inputs})
            self.assertEqual(result.status_code, 422, result.text)

    async def test_save_order_and_disable_routing_without_publishing_inventory(self):
        form = await self.form()
        result = await self.client.post(PAGE, data={**form,
            'booking_enabled': '1', 'recruitment_enabled': '1',
            'email_value': 'host@example.test', 'email_order': '2',
            'telegram_value': '@ChatstarOfficial', 'telegram_enabled': '1', 'telegram_order': '1',
        })
        self.assertEqual(result.status_code, 303, result.text)
        page = await self.client.get(result.headers['location'])
        self.assertIn('ChatstarOfficial', page.text)
        self.assertNotIn('nilingqi623@gmail.com', page.text)
        self.assertIn('没有班次', page.text)
        async with self.sessions() as db:
            row = await db.scalar(select(AppConfig))
            self.assertEqual(row.package_name, PACKAGE)
            self.assertEqual(row.key, 'discovery_operations_v2')
            self.assertEqual(json.loads(row.value), {'booking_enabled': True, 'recruitment_enabled': True,
                'contacts': [{'kind': 'telegram', 'value': 'ChatstarOfficial', 'enabled': True},
                             {'kind': 'email', 'value': 'host@example.test', 'enabled': False}]})
        self.assertEqual((await self.client.post(PAGE, data=form)).status_code, 303)
        async with self.sessions() as db:
            rows = (await db.scalars(select(AppConfig))).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0].value), {'booking_enabled': False, 'recruitment_enabled': False, 'contacts': []})
        other = await self.client.get(PAGE, params={'package_name': 'test.other'})
        self.assertNotIn('nilingqi623@gmail.com', other.text)
