import asyncio
import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

import httpx
from fastapi import Depends, FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import Base, get_db
    from models import AppUser, ChatMessage, Gift, GiftCharge, GiftRecord, GiftRefund, Transaction
    from models.message import SYSTEM_USER_ID
    from routers.auth import require_login
    from routers.gift_records import _csrf_token, router


class GiftRecordsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        engine = create_async_engine(f'sqlite+aiosqlite:///{Path(directory.name) / "gifts.sqlite"}')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        self.sessions = async_sessionmaker(engine)

        async def db_override():
            async with self.sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router, dependencies=[Depends(require_login)])
        app.dependency_overrides[get_db] = db_override
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                        base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)
        token = create_access_token({'sub': 'test-admin'})
        self.client.cookies.set('admin_token', token)
        self.csrf = _csrf_token(SimpleNamespace(cookies={'admin_token': token}))
        async with self.sessions.begin() as db:
            db.add_all([
                AppUser(user_id=42, balance=200, language_code='zh-CN'), AppUser(user_id=53, balance=400),
                Gift(id=5, gift_name='改名后的礼物', gift_price=999),
                GiftRecord(id=1, gift_id=5, sender_id=42, receiver_id=53, created_time=datetime(2026, 12, 9, 16)),
                GiftRecord(id=2, gift_id=5, sender_id=42, receiver_id=53, created_time=datetime(2026, 12, 10, 16)),
                GiftRecord(id=3, gift_id=8, sender_id=43, receiver_id=54, created_time=datetime(2026, 12, 9, 17)),
                GiftRecord(id=4, gift_id=5, sender_id=42, receiver_id=54, created_time=datetime(2026, 12, 8, 17)),
                Transaction(id=1, user_id=42, asset_type=0, transaction_type=1, amount=-100),
                Transaction(id=2, user_id=53, asset_type=0, transaction_type=1, amount=-100),
                Transaction(id=3, user_id=42, asset_type=0, transaction_type=1, amount=-100),  # unlinked, not refundable
                Transaction(id=4, user_id=42, asset_type=0, transaction_type=1, amount=0),
            ])
            await db.flush()
            db.add_all([
                GiftCharge(gift_record_id=1, debit_transaction_id=1, gift_name='原始礼物', quantity=2, unit_diamonds=50),
                GiftCharge(gift_record_id=3, debit_transaction_id=2, gift_name='扣费归属不符', quantity=2, unit_diamonds=50),
                GiftCharge(gift_record_id=4, debit_transaction_id=4, gift_name='免费礼物', quantity=1, unit_diamonds=0),
            ])

    async def refund(self, record_id=1, **changes):
        return await self.client.post(f'/admin/api/gift_records/{record_id}/refund',
                                      json={'amount': 30, 'expected_available': 100, 'csrf': self.csrf} | changes)

    async def test_list_filters_pagination_snapshot_and_legacy(self):
        response = await self.client.get('/admin/gift_records', params={
            'sender_id': 42, 'receiver_id': 53, 'gift_id': 5, 'start_date': '2026-12-10', 'end_date': '2026-12-10',
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('共 1 条', response.text)
        self.assertIn('原始礼物', response.text)
        self.assertIn('<td>50</td>', response.text)
        self.assertIn('<td>100</td>', response.text)
        self.assertIn('2026-12-10 00:00:00', response.text)
        self.assertNotIn('改名后的礼物', response.text)
        self.assertIn('data-refund-url="/admin/api/gift_records/1/refund"', response.text)

        legacy = await self.client.get('/admin/gift_records?receiver_id=53&refund_status=untracked')
        self.assertIn('共 1 条', legacy.text)
        self.assertIn('改名后的礼物', legacy.text)
        self.assertNotIn('data-asset=', legacy.text)
        free = await self.client.get('/admin/gift_records?refund_status=free')
        self.assertIn('共 1 条', free.text)
        self.assertIn('免费礼物', free.text)
        self.assertNotIn('data-asset=', free.text)
        paged = await self.client.get('/admin/gift_records?sender_id=42&receiver_id=53&page_size=1')
        self.assertIn('第 1 / 2 页', paged.text)
        self.assertIn('sender_id=42&amp;receiver_id=53&amp;page=2&amp;page_size=1', paged.text)
        self.assertEqual((await self.client.get('/admin/gift_records?start_date=2026-12-11&end_date=2026-12-10')).status_code, 422)

    async def test_partial_then_full_refund_credits_only_sender_and_writes_ledger_and_system_notice(self):
        first = await self.refund()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()['data']['amount'], 30)
        partial = await self.client.get('/admin/gift_records?refund_status=partial')
        self.assertIn('共 1 条', partial.text)
        self.assertIn('data-amount="70"', partial.text)
        self.assertEqual((await self.refund()).status_code, 409)
        second = await self.refund(amount=70, expected_available=70)
        self.assertEqual(second.status_code, 200, second.text)
        full = await self.client.get('/admin/gift_records?refund_status=refunded')
        self.assertIn('共 1 条', full.text)
        self.assertNotIn('data-asset=', full.text)
        async with self.sessions() as db:
            self.assertEqual((await db.scalars(select(AppUser.balance).order_by(AppUser.user_id))).all(), [300, 400])
            refunds = (await db.execute(select(
                GiftRefund.gift_record_id, GiftRefund.refunded_by, Transaction.user_id, Transaction.amount,
                Transaction.asset_type, Transaction.transaction_type,
            ).select_from(GiftRefund).join(Transaction).order_by(Transaction.id))).all()
            self.assertEqual(refunds, [(1, 'test-admin', 42, 30, 0, 8), (1, 'test-admin', 42, 70, 0, 8)])
            messages = (await db.scalars(select(ChatMessage).order_by(ChatMessage.id))).all()
            self.assertEqual(len(messages), 2)
            for message, amount in zip(messages, (30, 70)):
                self.assertEqual((message.sender_id, message.receiver_id), (SYSTEM_USER_ID, 42))
                self.assertIn(f'已退还 {amount} 钻石', message.content)
                self.assertTrue(message.replay_on_reconnect and message.refresh_assets_on_delivery)
                self.assertFalse(message.is_delivered)

    async def test_rejects_untracked_invalid_and_unauthorized_refunds(self):
        for record_id in (2, 3, 4):
            self.assertEqual((await self.refund(record_id)).status_code, 409)
        self.assertEqual((await self.refund(999)).status_code, 404)
        for amount in (0, -1, True, 2.5, '10', 101):
            reply = await self.refund(amount=amount)
            self.assertEqual(reply.status_code, 422, reply.text)
        self.assertEqual((await self.refund(csrf='wrong')).status_code, 403)
        self.client.cookies.clear()
        self.assertEqual((await self.refund()).status_code, 401)
        async with self.sessions() as db:
            self.assertIsNone(await db.scalar(select(GiftRefund)))
            self.assertIsNone(await db.scalar(select(ChatMessage)))

    async def test_simultaneous_refunds_using_same_snapshot_only_credit_once(self):
        replies = await asyncio.gather(self.refund(), self.refund())
        self.assertEqual(sorted(reply.status_code for reply in replies), [200, 409])
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(AppUser.balance).where(AppUser.user_id == 42)), 230)
            self.assertEqual(len((await db.scalars(select(GiftRefund))).all()), 1)

    async def test_message_failure_rolls_back_credit_and_refund(self):
        duplicate = UUID(int=1)
        async with self.sessions.begin() as db:
            db.add(ChatMessage(msg_no=duplicate.hex, receiver_id=53))
        with patch('routers.asset_refunds.uuid4', return_value=duplicate):
            self.assertEqual((await self.refund()).status_code, 500)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(AppUser.balance).where(AppUser.user_id == 42)), 200)
            self.assertIsNone(await db.scalar(select(GiftRefund)))
            self.assertIsNone(await db.scalar(select(Transaction).where(Transaction.transaction_type == 8)))
        self.assertEqual((await self.refund()).status_code, 200)
