from hashlib import sha256
import os
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{key}': 'test' for key in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import Base, _upgrade_catalog_availability, _upgrade_order_product_snapshot, get_db
    from routers.gift import router as gift_router
    from routers.product import router as product_router


class CatalogSettingsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = sessions = async_sessionmaker(engine)

        async def override():
            async with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(gift_router)
        app.include_router(product_router)
        app.dependency_overrides[get_db] = override
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)
        self.client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))

    async def test_product_can_roll_out_by_client_version(self):
        body = {'package_name': 'com.example.abtest', 'sku': 'small', 'currency_price': 4.99}
        created = await self.client.post('/admin/api/add_product', json=body)
        row = created.json()['product']
        self.assertTrue(row['enabled'])
        self.assertEqual(row['start_version'], '0')
        self.assertEqual(row['end_version'], '0')

        # Equal endpoints are disjoint; extending either range across the boundary is not.
        duplicate = await self.client.post('/admin/api/add_product', json=body | {'start_version': '2.10.0'})
        self.assertEqual(duplicate.status_code, 409)
        old_update = await self.client.put('/admin/api/update_product', json={'id': row['id'], 'end_version': '2.10'})
        self.assertEqual(old_update.json()['product']['end_version'], '2.10')
        self.assertEqual(old_update.json()['product']['start_version'], '0')
        new = await self.client.post('/admin/api/add_product', json=body | {'start_version': '2.10.0', 'diamonds': 300})
        self.assertEqual(new.status_code, 200, new.text)
        new_id = new.json()['product']['id']
        overlapping = await self.client.put('/admin/api/update_product', json={'id': row['id'], 'end_version': '2.10.1'})
        self.assertEqual(overlapping.status_code, 409)
        overlapping = await self.client.put('/admin/api/update_product', json={'id': new_id, 'start_version': '2.9.99'})
        self.assertEqual(overlapping.status_code, 409)
        for invalid_end in ('2.10', '2.9.99', '2-beta'):
            invalid_range = await self.client.put('/admin/api/update_product', json={'id': new_id, 'end_version': invalid_end})
            self.assertEqual(invalid_range.status_code, 422)

        payload = {'id': new_id, 'enabled': False, 'start_version': ' 2.11.0 '}
        updated = await self.client.put('/admin/api/update_product', json=payload)
        self.assertEqual(updated.json()['product']['start_version'], '2.11.0')
        self.assertEqual(updated.json()['product']['currency_price'], body['currency_price'])
        invalid = await self.client.put('/admin/api/update_product', json=payload | {'start_version': 'v2-beta'})
        self.assertEqual(invalid.status_code, 422)
        page = await self.client.get('/admin/product')
        self.assertIn('起始版本', page.text)
        self.assertIn('结束版本（不含）', page.text)
        self.assertIn('data-end-version="2.10"', page.text)
        self.assertIn('已关闭', page.text)
        self.assertIn('data-start-version="2.11.0"', page.text)
        self.assertIn('data-start-version="0"', page.text)
        cleared = await self.client.put('/admin/api/update_product', json={'id': new_id, 'sku': 'large', 'start_version': ''})
        self.assertEqual(cleared.json()['product']['start_version'], '0')
        self.assertFalse(cleared.json()['product']['enabled'])

    async def seed_launch_economy(self):
        async with self.sessions.begin() as db:
            await db.execute(text("INSERT INTO app_list (id, package_name) VALUES (1, 'prod'), (2, 'dev')"))
            await db.execute(text('CREATE TABLE host_settlement_config (id INTEGER, diamonds_per_usd INTEGER, net_revenue_bps INTEGER)'))
            await db.execute(text('INSERT INTO host_settlement_config VALUES (1, 1000, 8500)'))
            await db.execute(text("""INSERT INTO app_products
                (id, package_name, sku, type, enabled, start_version, end_version, currency_code, currency_price, diamonds, vip_days, match_card_num)
                VALUES (1, 'prod', 'existing-store-sku', 0, TRUE, '1.2', '2', 'USD', 5.49, 9999, 0, 2),
                       (2, 'prod', 'off', 0, FALSE, '0', '0', 'USD', 0.99, 10, 0, 0),
                       (3, 'dev', 'dev-only', 0, TRUE, '0', '0', 'USD', 4.99, 50000, 0, 0),
                       (4, 'prod', 'vip7', 2, TRUE, '0', '0', 'USD', 2.49, 100, 7, 3)"""))
        csrf = sha256(('host-settlement:' + self.client.cookies.get('admin_token')).encode()).hexdigest()
        return {'package_name': 'prod', 'products': {'499': 1, 'vip7': 4}, 'csrf': csrf}

    async def test_launch_economy_only_changes_explicit_skus_and_rewards(self):
        data = await self.seed_launch_economy()
        preview = await self.client.get('/admin/api/launch_economy_plan?package_name=prod')
        self.assertEqual([p['id'] for p in preview.json()['plan']['products']], [2, 1, 4])
        self.assertEqual(preview.json()['plan']['products'][0]['eligible'], [])
        endpoint = '/admin/api/apply_launch_economy'
        self.assertEqual((await self.client.post(endpoint, json=data | {'csrf': '0' * 64})).status_code, 403)
        self.assertEqual((await self.client.post(endpoint, json=data | {'products': {'499': 3}})).status_code, 409)
        self.assertEqual((await self.client.post(endpoint, json=data | {'products': {'099': 2}})).status_code, 409)
        payload = data | {'welcome': True, 'global_tasks': True}
        applied = await self.client.post(endpoint, json=payload)
        self.assertEqual(applied.status_code, 200, applied.text)
        again = await self.client.post(endpoint, json=payload)
        self.assertEqual(again.json()['data']['products_changed'], 0)
        async with self.sessions() as db:
            query = 'SELECT sku, currency_price, diamonds, vip_days, match_card_num, start_version, end_version FROM app_products ORDER BY id'
            self.assertEqual((await db.execute(text(query))).all(), [
                ('existing-store-sku', 4.99, 3600, 0, 0, '1.2', '2'), ('off', 0.99, 10, 0, 0, '0', '0'),
                ('dev-only', 4.99, 50000, 0, 0, '0', '0'), ('vip7', 2.49, 0, 7, 0, '0', '0')])
            self.assertEqual((await db.execute(text('SELECT package_name, diamonds, match_cards FROM app_new_user_rewards'))).all(),
                             [('prod', 150, 1)])
            self.assertEqual((await db.execute(text('SELECT count(*), sum(reward_diamonds) FROM app_tasks'))).one(), (15, 510))

    async def test_launch_economy_refuses_low_margin_and_legacy_orders(self):
        data = await self.seed_launch_economy()
        endpoint = '/admin/api/apply_launch_economy'
        async with self.sessions.begin() as db:
            await db.execute(text('UPDATE host_settlement_config SET diamonds_per_usd=500'))
        response = await self.client.post(endpoint, json=data | {'welcome': True})
        self.assertEqual(response.status_code, 409)
        self.assertIn('留存门槛', response.text)
        async with self.sessions.begin() as db:
            await db.execute(text('UPDATE host_settlement_config SET diamonds_per_usd=1000'))
            await db.execute(text("INSERT INTO pay_orders (id, package_name, sku, type, order_status) "
                                  "VALUES (1, 'prod', 'existing-store-sku', 0, 0)"))
        response = await self.client.post(endpoint, json=data | {'welcome': True})
        self.assertEqual(response.status_code, 409)
        self.assertIn('旧订单', response.text)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(text('SELECT currency_price FROM app_products WHERE id=1')), 5.49)
            self.assertEqual(await db.scalar(text('SELECT count(*) FROM app_new_user_rewards')), 0)

    async def test_gift_uses_only_an_enable_switch(self):
        body = {'gift_name': 'Rose', 'gift_icon': 'https://example.test/rose.png', 'gift_price': 15}
        created = await self.client.post('/admin/api/add_gift', json=body)
        row = created.json()['gift']
        self.assertTrue(row['enabled'])
        self.assertNotIn('start_version', row)
        self.assertNotIn('end_version', row)
        updated = await self.client.put('/admin/api/update_gift', json={'id': row['id'], 'enabled': False})
        self.assertFalse(updated.json()['gift']['enabled'])
        self.assertEqual(updated.json()['gift']['gift_price'], body['gift_price'])
        page = await self.client.get('/admin/gift')
        self.assertNotIn('起始版本', page.text)
        self.assertNotIn('结束版本', page.text)
        self.assertIn('已关闭', page.text)
        reenabled = await self.client.put('/admin/api/update_gift', json={'id': row['id'], 'enabled': True})
        self.assertTrue(reenabled.json()['gift']['enabled'])

    async def test_gift_name_accepts_full_translation_sequence(self):
        translations = '|'.join(['Roses for this language ' + str(index) for index in range(10)] + ['玫瑰'])
        response = await self.client.post('/admin/api/add_gift', json={'gift_name': translations,
            'gift_icon': 'https://example.test/rose.png', 'gift_price': 15})
        self.assertEqual(response.status_code, 200, response.text)
        gift = response.json()['gift']
        self.assertEqual(gift['gift_name'], translations)
        page = await self.client.get('/admin/gift')
        self.assertIn(translations, page.text)
        self.assertIn('简体中文 zh', page.text)
        bad = await self.client.put('/admin/api/update_gift', json={'id': gift['id'], 'gift_name': 'Rose|玫瑰'})
        self.assertEqual(bad.status_code, 422)

    async def test_availability_migration_is_additive_and_idempotent(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            for table in ('app_products', 'app_gifts'):
                await conn.execute(text(f'CREATE TABLE {table} (id INTEGER PRIMARY KEY)'))
                await conn.execute(text(f'INSERT INTO {table} VALUES (1)'))
            await conn.run_sync(_upgrade_catalog_availability)
            await conn.run_sync(_upgrade_catalog_availability)
            product = await conn.execute(text('SELECT id, enabled, start_version, end_version, catalog_created_at FROM app_products'))
            self.assertEqual(product.one(), (1, 1, '0', '0', None))
            gift = await conn.execute(text('SELECT id, enabled FROM app_gifts'))
            self.assertEqual(gift.one(), (1, 1))
            columns = await conn.run_sync(lambda db: [column['name'] for column in inspect(db).get_columns('app_gifts')])
            self.assertNotIn('start_version', columns)
            self.assertNotIn('end_version', columns)

            await conn.execute(text('CREATE TABLE pay_orders (id INTEGER PRIMARY KEY)'))
            await conn.execute(text('INSERT INTO pay_orders VALUES (1)'))
            await conn.run_sync(_upgrade_order_product_snapshot)
            await conn.run_sync(_upgrade_order_product_snapshot)
            orders = await conn.execute(text('SELECT id, product_snapshot FROM pay_orders'))
            self.assertEqual(orders.one(), (1, None))
