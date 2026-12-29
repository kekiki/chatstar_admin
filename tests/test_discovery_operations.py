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
SCHEDULE = '/admin/booking_schedule'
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
        self.assertIn('合作联系方式', page.text)
        async with self.sessions() as db:
            row = await db.scalar(select(AppConfig))
            self.assertEqual(row.package_name, PACKAGE)
            self.assertEqual(row.key, 'discovery_operations_v2')
            self.assertEqual(json.loads(row.value), {'recruitment_enabled': True,
                'contacts': [{'kind': 'telegram', 'value': 'ChatstarOfficial', 'enabled': True},
                             {'kind': 'email', 'value': 'host@example.test', 'enabled': False}]})
        self.assertEqual((await self.client.post(PAGE, data=form)).status_code, 303)
        async with self.sessions() as db:
            rows = (await db.scalars(select(AppConfig))).all()
            self.assertEqual(len(rows), 1)
            self.assertEqual(json.loads(rows[0].value), {'recruitment_enabled': False, 'contacts': []})
        other = await self.client.get(PAGE, params={'package_name': 'test.other'})
        self.assertNotIn('nilingqi623@gmail.com', other.text)


    async def test_banner_image_upload_rejects_non_images(self):
        await self.form()
        result = await self.client.post('/admin/discovery_operations/upload_banner_image',
                                       files={'file': ('not-image.txt', b'hello', 'text/plain')})
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.json()['code'], 400)

    async def test_save_generic_banners_and_validate_long_http_links(self):
        form = await self.form()
        banners = [{
            'id': 'recruitment', 'sort': 1,
            'background_url': 'https://cdn.example/banner.webp',
            'title': '主播招募与公会合作',
            'link_url': 'https://example.test/cooperation?' + 'x=' + ('a' * 500),
            'host_visible': False, 'start_version': '1.0.2', 'enabled': True,
        }]
        result = await self.client.post(PAGE, data={**form, 'banners_json': json.dumps(banners)})
        self.assertEqual(result.status_code, 303, result.text)
        async with self.sessions() as db:
            row = await db.scalar(select(AppConfig))
            self.assertEqual(json.loads(row.value), {'banners': banners})
        page = await self.client.get(result.headers['location'])
        self.assertIn('banner.webp', page.text)
        invalid = [{**banners[0], 'link_url': 'javascript:alert(1)'}]
        result = await self.client.post(PAGE, data={**form, 'banners_json': json.dumps(invalid)})
        self.assertEqual(result.status_code, 422, result.text)

    async def test_save_native_destinations_and_keep_cooperation_contacts(self):
        form = await self.form()
        result = await self.client.post(PAGE, data={**form, 'email_value': 'ops@example.test',
                                                 'email_enabled': '1', 'email_order': '1'})
        self.assertEqual(result.status_code, 303, result.text)
        page = await self.client.get(PAGE)
        for route in ('/discovery/booking', '/discovery/cooperation', '/storePage', '/vipPage'):
            self.assertIn(f'<option value="{route}">', page.text)
            banner = {'title': 'Native', 'background_url': 'https://cdn.example/banner.webp',
                      'link_url': route, 'start_version': '1.0.3', 'enabled': True}
            result = await self.client.post(PAGE, data={**form, 'banners_json': json.dumps([banner])})
            self.assertEqual(result.status_code, 303, result.text)
        async with self.sessions() as db:
            saved = json.loads((await db.scalar(select(AppConfig))).value)
            self.assertEqual(saved['banners'][0]['link_url'], '/vipPage')
            self.assertEqual(saved['contacts'][0]['value'], 'ops@example.test')
        for invalid in ('/callGoing', '/vipPage?arg=1', '//example.test/path', 'https://[bad'):
            result = await self.client.post(PAGE, data={**form, 'banners_json': json.dumps([
                {**banner, 'link_url': invalid},
            ])})
            self.assertEqual(result.status_code, 422, result.text)

    async def test_old_booking_admin_routes_are_removed(self):
        await self.form()
        page = await self.client.get(PAGE)
        self.assertNotIn('旧版预约', page.text)
        self.assertNotIn(SCHEDULE, page.text)
        self.assertIn('/admin/booking_records', page.text)
        self.assertEqual((await self.client.get(SCHEDULE)).status_code, 404)
        self.assertEqual((await self.client.post(SCHEDULE)).status_code, 404)
        self.assertEqual((await self.client.post(f'{SCHEDULE}/{"3" * 32}/close')).status_code, 404)

    async def test_banner_accepts_eleven_languages_longer_than_old_limit(self):
        form = await self.form()
        title = '|'.join(['Long announcement for this language ' + str(index) for index in range(10)] + ['中文标题'])
        banner = {'title': title, 'background_url': 'https://cdn.example/banner.webp',
                  'link_url': 'https://example.test', 'enabled': True}
        result = await self.client.post(PAGE, data={**form, 'banners_json': json.dumps([banner])})
        self.assertEqual(result.status_code, 303, result.text)
        async with self.sessions() as db:
            row = await db.scalar(select(AppConfig))
            self.assertEqual(json.loads(row.value)['banners'][0]['title'], title)
        for invalid in ('English|中文', ('x' * 121) + '|' * 10, '|' * 10):
            result = await self.client.post(PAGE, data={**form, 'banners_json': json.dumps([banner | {'title': invalid}])})
            self.assertEqual(result.status_code, 422, result.text)
