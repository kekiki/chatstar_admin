import os
import unittest
from unittest.mock import patch
from uuid import UUID

import httpx
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import Base, get_db
    from models import AppList, AppUser, ChatMessage, PayOrder, Product, Transaction
    from routers.order import router


class OrderAdminTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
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
                AppUser(user_id=42, package_name='test.package', balance=5, total=10),
                PayOrder(id=17, package_name='test.package', user_id=42, sku='shared', type=1,
                         order_no='test-order-17', order_status=0),
            ])

    async def add_products(self, *products):
        async with self.sessions.begin() as db:
            db.add_all(products)

    async def supplement(self):
        return await self.client.post('/admin/api/supplement_order', json={'id': 17})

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

    async def test_user_in_another_package_does_not_receive_assets(self):
        await self.add_products(Product(package_name='test.package', sku='shared', type=1, diamonds=100))
        async with self.sessions.begin() as db:
            user = await db.scalar(select(AppUser).where(AppUser.user_id == 42))
            user.package_name = 'other.package'

        response = await self.supplement()

        self.assertEqual(response.status_code, 409, response.text)
        self.assertIn('用户', response.json()['detail'])
        await self.assert_order_and_wallet(0, 5, 10, [])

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
