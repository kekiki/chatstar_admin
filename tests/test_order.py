import os
import unittest
from unittest.mock import ANY, patch
from uuid import UUID

import httpx
from botocore.exceptions import ClientError
from fastapi import FastAPI
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import Base, _upgrade_package_payment_channels, _upgrade_product_channel_rewards, get_db
    from models import AppList, AppUser, ChatMessage, PayOrder, Product, Transaction
    from models.config import PackagePaymentChannels, PaymentChannelLogo
    from routers.app_config import router as config_router
    from routers.order import router
    from routers.payment_channels import router as payment_channels_router
    from routers.product import router as product_router


class OrderAdminTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.enterContext(patch('config.R2_PUBLIC_DOMAIN', 'https://cdn.example.test'))
        r2 = self.enterContext(patch('r2_client.boto3.client')).return_value
        self.r2_pages = r2.get_paginator.return_value.paginate
        self.r2_pages.return_value = [{}]
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine)

        async def session_override():
            async with self.sessions() as session:
                yield session

        app = FastAPI()
        app.include_router(router)
        app.include_router(config_router)
        app.include_router(payment_channels_router)
        app.include_router(product_router)
        app.dependency_overrides[get_db] = session_override
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
            base_url='http://testserver',
            cookies={'admin_token': create_access_token({'sub': 'test-admin'})},
        )
        self.addAsyncCleanup(self.client.aclose)
        async with self.sessions.begin() as db:
            db.add_all([
                AppList(package_name='test.package'),
                AppList(package_name='com.example.abtest'),
                AppUser(user_id=42, package_name='test.package', balance=5, total=10),
                PayOrder(id=17, package_name='test.package', user_id=42, sku='shared', type=1,
                         order_no='test-order-17', order_status=0),
            ])

    async def add_products(self, *products):
        async with self.sessions.begin() as db:
            db.add_all(products)

    async def supplement(self):
        return await self.client.post('/admin/api/supplement_order', json={'id': 17})

    async def test_sandbox_order_cannot_be_manually_fulfilled(self):
        async with self.sessions.begin() as db:
            order = await db.get(PayOrder, 17)
            order.pp_id = 2
        response = await self.supplement()
        self.assertEqual(response.status_code, 409)
        await self.assert_order_and_wallet(0, 5, 10, [])

    async def test_payment_channels_are_saved_by_package_and_can_reset(self):
        path = '/admin/payment_channels'
        saved_other_package = await self.client.post(
            path, data={'package_name': 'test.package', 'action': 'save', 'channels': ['paypal']})
        self.assertEqual(saved_other_package.status_code, 303)
        async with self.sessions() as db:
            row = await db.get(PackagePaymentChannels, 'test.package')
            self.assertEqual(row.channels, ['paypal'])
        for channels in (['paypal', 'google_play'], ['paypal'], []):
            saved = await self.client.post(path, data={'package_name': 'com.example.abtest', 'action': 'save',
                                                       'channels': channels})
            self.assertEqual(saved.status_code, 303, saved.text)
            async with self.sessions() as db:
                row = await db.get(PackagePaymentChannels, 'com.example.abtest')
                self.assertEqual(row.channels, channels)
                other = await db.get(PackagePaymentChannels, 'test.package')
                self.assertEqual(other.channels, ['paypal'])
            if len(channels) == 2:
                page = await self.client.get(path)
                self.assertEqual(page.status_code, 200)
                package_input = 'name="package_name" type="hidden" value="com.example.abtest"'
                test_form = page.text.split(package_input, 1)[1].split('</form>', 1)[0]
                self.assertLess(test_form.index('value="paypal" checked'), test_form.index('value="google_play" checked'))
        cleared = await self.client.post(path, data={'package_name': 'com.example.abtest', 'action': 'reset'})
        self.assertEqual(cleared.status_code, 303, cleared.text)
        self.assertEqual(cleared.headers['location'], path)
        app_config = await self.client.get('/admin/app_config')
        self.assertEqual(app_config.status_code, 200)
        self.assertNotIn('data-channel-logo', app_config.text)
        self.assertNotIn('data-channel-move', app_config.text)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(PackagePaymentChannels, 'com.example.abtest'))

    async def test_payment_channels_reject_invalid_or_duplicate_entries(self):
        path = '/admin/payment_channels'
        for channels in (['unknown'], ['google_play', 'google_play']):
            response = await self.client.post(path, data={'package_name': 'com.example.abtest',
                                                          'action': 'save', 'channels': channels})
            self.assertEqual(response.status_code, 422, response.text)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(PackagePaymentChannels, 'com.example.abtest'))

    async def test_channel_logo_can_be_selected_from_r2_previewed_and_cleared(self):
        path = '/admin/payment_channels/logo'
        key = 'defaults/channels/PayPal Logo.PNG'
        url = 'https://cdn.example.test/defaults/channels/PayPal%20Logo.PNG'
        self.r2_pages.return_value = [
            {'Contents': [{'Key': key}, {'Key': 'defaults/channels/'}, {'Key': 'defaults/channels/logo.svg'}]},
            {'Contents': [{'Key': 'defaults/channels/google-play.webp'}, {'Key': 'uploads/private.png'}]},
        ]
        page = await self.client.get('/admin/payment_channels')
        self.assertEqual(page.status_code, 200)
        self.r2_pages.assert_called_once_with(Bucket=ANY, Prefix='defaults/channels/')
        self.assertIn(f'value="{key}" data-icon-url="{url}"', page.text)
        self.assertIn('value="defaults/channels/google-play.webp"', page.text)
        self.assertNotIn('logo.svg', page.text)
        self.assertNotIn('uploads/private.png', page.text)
        self.assertNotIn('name="icon_url"', page.text)

        response = await self.client.post(path, data={'channel': 'paypal', 'icon_key': key})
        self.assertEqual(response.status_code, 303, response.text)
        async with self.sessions() as db:
            self.assertEqual((await db.get(PaymentChannelLogo, 'paypal')).icon_url, url)
        page = await self.client.get('/admin/payment_channels')
        self.assertIn(f'data-icon-url="{url}" selected', page.text)
        self.assertIn('data-logo-preview', page.text)

        for invalid_key in ('https://example.test/logo.png', 'uploads/private.png', 'defaults/channels/logo.svg',
                            'defaults/channels/../private.png', 'defaults/channels/deleted.png', ''):
            response = await self.client.post(path, data={'channel': 'paypal', 'icon_key': invalid_key})
            self.assertEqual(response.status_code, 422)
        async with self.sessions() as db:
            self.assertEqual((await db.get(PaymentChannelLogo, 'paypal')).icon_url, url)
        response = await self.client.post(path, data={'channel': 'paypal', 'icon_key': '__default__'})
        self.assertEqual(response.status_code, 303, response.text)
        async with self.sessions() as db:
            self.assertIsNone(await db.get(PaymentChannelLogo, 'paypal'))

    async def test_r2_list_failure_does_not_hide_channel_controls_or_discard_saved_logo(self):
        url = 'https://old-cdn.example.test/paypal.png'
        async with self.sessions.begin() as db:
            db.add(PaymentChannelLogo(channel='paypal', icon_url=url))
        self.r2_pages.side_effect = ClientError({'Error': {'Code': 'AccessDenied'}}, 'ListObjectsV2')
        page = await self.client.get('/admin/payment_channels')
        self.assertEqual(page.status_code, 200)
        self.assertIn('暂时无法读取 R2 渠道图标', page.text)
        self.assertIn('保存渠道', page.text)
        self.assertIn(f'selected disabled data-icon-url="{url}"', page.text)
        response = await self.client.post('/admin/payment_channels/logo', data={
            'channel': 'paypal', 'icon_key': 'defaults/channels/paypal.png',
        })
        self.assertEqual(response.status_code, 503)
        async with self.sessions() as db:
            self.assertEqual((await db.get(PaymentChannelLogo, 'paypal')).icon_url, url)

    async def test_product_channel_rewards_are_separate_and_can_be_cleared(self):
        data = {'package_name': 'com.example.abtest', 'sku': 'small', 'reward_diamonds': 10}
        created = await self.client.post('/admin/api/add_product', json=data | {'channel_rewards': {'paypal': 25}})
        self.assertEqual(created.status_code, 200, created.text)
        product_id = created.json()['product']['id']
        large_reward = {'paypal': 1_000_001}
        other = await self.client.post('/admin/api/add_product', json=data | {'sku': 'large', 'channel_rewards': large_reward})
        self.assertEqual(other.status_code, 200, other.text)
        self.assertEqual(other.json()['product']['channel_rewards'], large_reward)
        page = await self.client.get('/admin/product')
        self.assertEqual(page.status_code, 200)
        self.assertIn('data-reward-channel="paypal"', page.text)
        self.assertNotRegex(page.text, r'<input id="(?:add|edit)-reward-paypal"[^>]*\bmax=')
        self.assertIn('PayPal：25', page.text)
        self.assertIn('PayPal：1000001', page.text)

        path = '/admin/api/update_product'
        data |= {'id': product_id}
        kept = await self.client.put(path, json=data)
        self.assertEqual(kept.json()['product']['channel_rewards'], {'paypal': 25})
        updated = await self.client.put(path, json=data | {'channel_rewards': large_reward})
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(updated.json()['product']['channel_rewards'], large_reward)
        cleared = await self.client.put(path, json=data | {'channel_rewards': {}})
        self.assertEqual(cleared.json()['product']['channel_rewards'], {})
        self.assertEqual(cleared.json()['product']['reward_diamonds'], 10)
        async with self.sessions() as db:
            self.assertIsNone((await db.get(Product, product_id)).channel_rewards)
            self.assertEqual((await db.get(Product, other.json()['product']['id'])).channel_rewards, large_reward)

    async def test_product_channel_rewards_reject_invalid_values_and_channels(self):
        path = '/admin/api/add_product'
        data = {'package_name': 'com.example.abtest', 'sku': 'small'}
        for invalid_reward in (-1, 1.5, True, '25'):
            response = await self.client.post(path, json=data | {'channel_rewards': {'paypal': invalid_reward}})
            self.assertEqual(response.status_code, 422, response.text)
        for invalid_fields in ({'channel_rewards': {'google_play': 25}}, {'channel_rewards': {'unknown': 25}}):
            response = await self.client.post(path, json=data | invalid_fields)
            self.assertEqual(response.json()['code'], 400, response.text)

    async def test_can_configure_external_rewards_for_first_recharge_and_vip(self):
        for product_type, reward in ((1, 25), (2, 75)):
            result = await self.client.post('/admin/api/add_product', json={
                'package_name': 'com.example.abtest', 'sku': 'shared', 'type': product_type,
                'channel_rewards': {'paypal': reward},
            })
            self.assertEqual(result.json()['product']['channel_rewards'], {'paypal': reward})
        page = await self.client.get('/admin/product')
        self.assertIn('PayPal：25', page.text)
        self.assertIn('PayPal：75', page.text)

    async def test_admin_adds_product_rewards_to_existing_table(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.execute(text('CREATE TABLE app_products (id INTEGER PRIMARY KEY, reward_diamonds INTEGER)'))
            await conn.execute(text('INSERT INTO app_products VALUES (1, 15)'))
            await conn.run_sync(_upgrade_product_channel_rewards)
            await conn.run_sync(_upgrade_product_channel_rewards)
            row = (await conn.execute(text('SELECT reward_diamonds, channel_rewards FROM app_products'))).one()
            self.assertEqual(tuple(row), (15, None))

    async def test_admin_migrates_saved_channel_modes(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.execute(text('CREATE TABLE package_payment_channels (package_name TEXT PRIMARY KEY, mode TEXT NOT NULL)'))
            await conn.execute(text("INSERT INTO package_payment_channels VALUES ('com.example.abtest', 'both')"))
            await conn.run_sync(_upgrade_package_payment_channels)
        async with async_sessionmaker(engine)() as db:
            row = await db.get(PackagePaymentChannels, 'com.example.abtest')
            self.assertEqual(row.channels, ['google_play', 'paypal'])

    async def messages(self):
        async with self.sessions() as db:
            return (await db.scalars(select(ChatMessage).where(ChatMessage.receiver_id == 42))).all()

    async def assert_order_and_wallet(self, status, balance, total, diamond_entries):
        async with self.sessions() as db:
            order = await db.get(PayOrder, 17)
            user = await db.scalar(select(AppUser).where(AppUser.user_id == 42))
            amounts = (await db.scalars(select(Transaction.amount).where(Transaction.asset_type == 0))).all()
            self.assertEqual((order.order_status, user.balance, user.total), (status, balance, total))
            self.assertEqual(amounts, diamond_entries)

    async def test_shared_sku_grants_the_latest_matching_product_type_once(self):
        await self.add_products(
            Product(package_name='test.package', sku='shared', type=1, diamonds=50),
            Product(package_name='test.package', sku='shared', type=1, diamonds=100, reward_diamonds=25),
            Product(package_name='test.package', sku='shared', type=0, diamonds=300),
            Product(package_name='other.package', sku='shared', type=1, diamonds=999),
        )
        response = await self.supplement()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['code'], 200)
        await self.assert_order_and_wallet(1, 130, 135, [125])

        repeated = await self.supplement()
        self.assertEqual(repeated.status_code, 409)
        self.assertIn('已支付', repeated.json()['detail'])
        await self.assert_order_and_wallet(1, 130, 135, [125])
        message, = await self.messages()
        self.assertEqual((message.sender_id, message.receiver_id, message.msg_type), (999999, 42, 'text'))
        self.assertIn('125 diamonds', message.content)
        self.assertTrue(message.replay_on_reconnect)
        self.assertTrue(message.refresh_assets_on_delivery)
        self.assertFalse(message.is_delivered)

    async def test_supplement_uses_existing_snapshot_not_a_newer_same_sku_revision(self):
        await self.add_products(Product(package_name='test.package', sku='shared', type=1, diamonds=999))
        async with self.sessions.begin() as db:
            order = await db.get(PayOrder, 17)
            order.product_snapshot = {'product_id': 55, 'diamonds': 70, 'reward_diamonds': 5,
                                      'vip_days': 0, 'currency_price': 3.49}
        response = await self.supplement()
        self.assertEqual(response.status_code, 200, response.text)
        await self.assert_order_and_wallet(1, 80, 85, [75])

    async def test_message_insert_failure_rolls_back_payment_and_grant(self):
        await self.add_products(Product(package_name='test.package', sku='shared', type=1, diamonds=100))
        duplicate = UUID(int=1)
        async with self.sessions.begin() as db:
            db.add(ChatMessage(msg_no=duplicate.hex, receiver_id=43))

        with patch('routers.order.uuid4', return_value=duplicate):
            response = await self.supplement()

        self.assertEqual(response.status_code, 500)
        await self.assert_order_and_wallet(0, 5, 10, [])
        self.assertEqual(await self.messages(), [])

    async def test_missing_matching_product_does_not_mark_order_paid(self):
        await self.add_products(Product(package_name='test.package', sku='shared', type=0, diamonds=300))

        response = await self.supplement()

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('未找到', response.json()['detail'])
        await self.assert_order_and_wallet(0, 5, 10, [])
        self.assertEqual(await self.messages(), [])

    async def test_empty_grant_does_not_mark_order_paid(self):
        await self.add_products(Product(package_name='test.package', sku='shared', type=1))

        response = await self.supplement()

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('钻石', response.json()['detail'])
        await self.assert_order_and_wallet(0, 5, 10, [])

    async def test_user_in_another_package_still_receives_assets(self):
        await self.add_products(Product(package_name='test.package', sku='shared', type=1, diamonds=100))
        async with self.sessions.begin() as db:
            user = await db.scalar(select(AppUser).where(AppUser.user_id == 42))
            user.package_name = 'other.package'
            order = await db.get(PayOrder, 17)
            order.package_name = 'other.package'

        response = await self.supplement()

        self.assertEqual(response.status_code, 200, response.text)
        await self.assert_order_and_wallet(1, 105, 110, [100])

    async def test_search_by_order_number_and_status(self):
        response = await self.client.get('/admin/order', params={'keyword': 'test-order-17', 'status': 0})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('test-order-17', response.text)
        self.assertIn('supplementOrder(17)', response.text)

    def test_postgres_search_does_not_apply_like_to_integers(self):
        from sqlalchemy.dialects import postgresql
        from routers.order import _filter_orders

        query = _filter_orders(select(PayOrder.id), 'test-order-17', 0)
        sql = str(query.compile(dialect=postgresql.dialect()))
        self.assertIn('CAST(pay_orders.id AS VARCHAR) LIKE', sql)
        self.assertIn('CAST(pay_orders.user_id AS VARCHAR) LIKE', sql)
