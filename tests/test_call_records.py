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
from sqlalchemy import create_engine, select, text, update
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import Base, _upgrade_call_connection_time, get_db
    from models import AppUser, CallAuditTransaction, ChatMessage, Transaction
    from models.message import SYSTEM_USER_ID
    from models.call_audit import CallAudit, legacy_calls, legacy_metadata, legacy_realtime, legacy_simulated
    from routers.auth import require_login
    from routers.call_records import _csrf_token, router


def test_call_connection_migration_is_idempotent():
    engine = create_engine('sqlite://')
    try:
        with engine.begin() as conn:
            conn.execute(text('CREATE TABLE call_audits (id INTEGER PRIMARY KEY)'))
            conn.execute(text('INSERT INTO call_audits VALUES (1)'))
            _upgrade_call_connection_time(conn)
            _upgrade_call_connection_time(conn)
            assert conn.execute(text('SELECT id, connection_ms FROM call_audits')).one() == (1, None)
    finally:
        engine.dispose()


class CallRecordsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        engine = create_async_engine(f'sqlite+aiosqlite:///{Path(directory.name) / "calls.sqlite"}')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.run_sync(legacy_metadata.create_all)
        sessions = self.sessions = async_sessionmaker(engine)

        async def db_override():
            async with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router, dependencies=[Depends(require_login)])
        app.dependency_overrides[get_db] = db_override
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)
        token = create_access_token({'sub': 'test-admin'})
        self.client.cookies.set('admin_token', token)
        self.csrf = _csrf_token(SimpleNamespace(cookies={'admin_token': token}))
        day_start = datetime(2026, 12, 9, 16)
        day_end = datetime(2026, 12, 10, 16)
        async with sessions.begin() as db:
            db.add_all([
                CallAudit(call_id=100, user_id=42, anchor_id=53, call_type='real', dialed_by='anchor',
                          dialed_at=day_start, ended_by='anchor', end_reason='anchor_manual',
                          ended_at=datetime(2026, 12, 9, 16, 2), duration_seconds=80, connection_ms=1523),
                CallAudit(user_id=42, anchor_id=53, call_type='real', dialed_by='user',
                          dialed_at=datetime(2026, 12, 10, 15, 59, 59), end_reason='heartbeat_expired',
                          ended_at=day_end, duration_seconds=0),
                CallAudit(user_id=43, anchor_id=53, call_type='ai', dialed_by='user',
                          dialed_at=day_end, end_reason='playback_failed', ended_at=day_end, duration_seconds=0),
            ])
            await db.execute(legacy_calls.insert(), [
                dict(id=100, user_id=42, anchor_id=53, call_type=4, is_ended=True,
                     created_time=day_start, updated_time=day_end),  # already audited
                dict(id=101, user_id=44, anchor_id=53, call_type=5, is_ended=True,
                     created_time=day_start, updated_time=datetime(2026, 12, 9, 16, 0, 8)),
                dict(id=102, user_id=44, anchor_id=53, call_type=3, is_ended=True,
                     created_time=day_start, updated_time=day_end),  # live preview
                dict(id=103, user_id=44, anchor_id=53, call_type=2, is_ended=False,
                     created_time=day_start, updated_time=day_start),  # never started playback
            ])
            await db.execute(legacy_realtime.insert().values(session_id='legacy-match', call_id=101, caller_id=53,
                                                                     is_match=True, billing_period=1, applied_period=1))
            await db.execute(legacy_simulated.insert().values(call_id=103, billing_period=0))

    async def test_authentication(self):
        self.client.cookies.clear()
        response = await self.client.get('/admin/call_records')
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers['location'], '/login')

    async def test_combined_filters_and_inclusive_beijing_date(self):
        response = await self.client.get('/admin/call_records', params={
            'user_id': 42, 'anchor_id': 53, 'call_type': 'real', 'end_reason': 'anchor_manual',
            'start_date': '2026-12-10', 'end_date': '2026-12-10',
        })
        self.assertEqual(response.status_code, 200, response.text)
        body = response.text.partition('<tbody>')[2].partition('</tbody>')[0]
        for value in ('42', '53', '真人', '主播手动挂断', '2026-12-10 00:00:00', '2026-12-10 00:02:00', '00:01:20'):
            self.assertIn(f'<td>{value}</td>', body)
        self.assertEqual(body.count('<td>主播</td>'), 2)
        self.assertIn('共 1 条', response.text)

    async def test_call_connection_duration_distinguishes_reported_and_missing(self):
        response = await self.client.get('/admin/call_records')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('通话连接时长', response.text)
        body = response.text.partition('<tbody>')[2].partition('</tbody>')[0]
        self.assertEqual(body.count(' 秒</td>'), 1)
        self.assertIn('<td>1.523 秒</td>\n                    <td>00:01:20</td>', body)
        self.assertIn('<td>—</td>\n                    <td>00:00:08</td>', body)  # legacy
        self.assertIn('<td>—</td>\n                    <td>00:00:00</td>', body)  # no video

    async def test_abnormal_filter_keeps_criteria_on_next_page(self):
        first = await self.client.get('/admin/call_records', params={'anchor_id': 53, 'end_reason': 'abnormal', 'page_size': 1})
        self.assertIn('共 2 条', first.text)
        self.assertIn('<td>录播播放失败</td>', first.text)
        self.assertIn('?anchor_id=53&amp;end_reason=abnormal&amp;page=2&amp;page_size=1', first.text)
        second = await self.client.get('/admin/call_records?anchor_id=53&end_reason=abnormal&page=2&page_size=1')
        self.assertIn('<td>心跳超时</td>', second.text)
        self.assertIn('<td>00:00:00</td>', second.text)
        today = await self.client.get('/admin/call_records?end_date=2026-12-10&end_reason=abnormal')
        self.assertIn('共 1 条', today.text)  # The AI attempt is at the next day's midnight.

    async def test_renewal_subscription_failure_has_its_own_reason(self):
        start = datetime(2026, 12, 10, 12)
        async with self.sessions.begin() as db:
            db.add(CallAudit(user_id=42, anchor_id=53, call_type='real', dialed_by='user',
                             dialed_at=start, ended_at=start, duration_seconds=60,
                             end_reason='renewal_subscription_missing'))
        response = await self.client.get('/admin/call_records', params={
            'end_reason': 'renewal_subscription_missing',
        })
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn('<td>续费时音视频订阅权限未恢复</td>', response.text)
        self.assertIn('共 1 条', response.text)

    async def test_legacy_history_is_not_duplicated_and_does_not_invent_a_reason(self):
        response = await self.client.get('/admin/call_records')
        self.assertIn('共 4 条', response.text)
        self.assertIn('<td>历史记录未保存原因</td>', response.text)
        self.assertIn('<td>00:00:08</td>', response.text)
        self.assertIn('<td>是</td>', response.text)
        self.assertIn('<td>—</td>', response.text)
        no_matches = await self.client.get('/admin/call_records?anchor_id=9999')
        self.assertIn('暂无符合条件的通话记录', no_matches.text)

    async def test_invalid_dates_are_rejected(self):
        response = await self.client.get('/admin/call_records?start_date=2026-12-11&end_date=2026-12-10')
        self.assertEqual(response.status_code, 422)


    async def add_charges(self, *, finished=True, tracked=True):
        async with self.sessions.begin() as db:
            audit = CallAudit(user_id=42, anchor_id=53, call_type='ai', is_match=True, tracks_assets=tracked,
                              dialed_by='user', dialed_at=datetime(2026, 12, 10, 1),
                              end_reason='user_manual' if finished else None)
            db.add_all([audit, AppUser(user_id=42, balance=200, total=500, call_card_num=0, match_card_num=0),
                        AppUser(user_id=53, balance=900)])
            await db.flush()
            for user_id, amount, asset, kind, linked in (
                (42, -1, 3, 5, True), (42, -1, 2, 4, True), (42, -600, 0, 5, True),
                (42, -300, 0, 5, True), (42, 300, 0, 8, True),  # auto-refund part of the charge
                (42, -1000, 0, 4, False),  # other call, not refundable by this operation
                (53, -900, 0, 4, True),  # a different wallet must never fund the refund
            ):
                entry = Transaction(user_id=user_id, amount=amount, asset_type=asset, transaction_type=kind)
                db.add(CallAuditTransaction(call_audit_id=audit.id, transaction=entry) if linked else entry)
            audit_id = audit.id
        return audit_id

    async def refund(self, audit_id, asset, *, csrf=None, **kwargs):
        body = {'csrf': self.csrf if csrf is None else csrf}
        if asset == 'diamond':
            body.update(amount=600, expected_available=600)
        body.update(kwargs)
        return await self.client.post(f'/admin/api/call_records/{audit_id}/refund/{asset}', json=body)

    async def test_each_asset_returns_to_payer_and_creates_its_own_refund_transaction(self):
        audit_id = await self.add_charges()
        initial = await self.client.get('/admin/call_records?user_id=42')
        for slug in ('match_card', 'call_card', 'diamond'):
            self.assertIn(f'data-asset="{slug}"', initial.text)
        self.assertIn('data-amount="600"', initial.text)
        self.assertIn('已退 300', initial.text)
        for asset, amount in (('match_card', 1), ('call_card', 1), ('diamond', 600)):
            result = await self.refund(audit_id, asset)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()['data']['amount'], amount)
            self.assertEqual((await self.refund(audit_id, asset)).status_code, 409)
        async with self.sessions() as db:
            payer, anchor = (await db.scalars(select(AppUser).order_by(AppUser.user_id))).all()
            self.assertEqual((payer.balance, payer.total, payer.match_card_num, payer.call_card_num), (800, 500, 1, 1))
            self.assertEqual(anchor.balance, 900)
            rows = (await db.execute(select(Transaction, CallAuditTransaction.refunded_by).join(CallAuditTransaction)
                                     .where(CallAuditTransaction.refunded_by.is_not(None)).order_by(Transaction.id))).all()
            self.assertEqual([(tx.user_id, tx.amount, tx.asset_type, tx.transaction_type, admin) for tx, admin in rows],
                             [(42, 1, 3, 8, 'test-admin'), (42, 1, 2, 8, 'test-admin'), (42, 600, 0, 8, 'test-admin')])
            messages = (await db.scalars(select(ChatMessage).order_by(ChatMessage.id))).all()
            self.assertEqual(len(messages), 3)
            for message, contents in zip(messages, ('1 match card', '1 call card', '600 diamonds')):
                self.assertEqual((message.sender_id, message.receiver_id, message.msg_type), (SYSTEM_USER_ID, 42, 'text'))
                self.assertIn(contents, message.content)
                self.assertTrue(message.replay_on_reconnect and message.refresh_assets_on_delivery)
                self.assertFalse(message.is_delivered)
        after = await self.client.get('/admin/call_records?user_id=42')
        self.assertNotIn('data-asset=', after.text)
        self.assertIn('已退 900', after.text)

    async def test_partial_diamond_refunds_use_entered_amount_and_update_remainder(self):
        audit_id = await self.add_charges()
        first = await self.refund(audit_id, 'diamond', amount=100)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.json()['data']['amount'], 100)
        records = await self.client.get('/admin/call_records?user_id=42')
        self.assertIn('data-amount="500"', records.text)
        self.assertIn('已退 400', records.text)

        stale = await self.refund(audit_id, 'diamond', amount=200)
        self.assertEqual(stale.status_code, 409)
        self.assertIn('可退钻石数量已变化', stale.json()['detail'])
        second = await self.refund(audit_id, 'diamond', amount=200, expected_available=500)
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(second.json()['data']['amount'], 200)
        records = await self.client.get('/admin/call_records?user_id=42')
        self.assertIn('data-amount="300"', records.text)
        self.assertIn('已退 600', records.text)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(AppUser.balance).where(AppUser.user_id == 42)), 500)
            refunds = (await db.scalars(select(Transaction).join(CallAuditTransaction).where(
                CallAuditTransaction.refunded_by.is_not(None),
            ).order_by(Transaction.id))).all()
            self.assertEqual([(tx.user_id, tx.asset_type, tx.transaction_type, tx.amount) for tx in refunds],
                             [(42, 0, 8, 100), (42, 0, 8, 200)])
            messages = (await db.scalars(select(ChatMessage).order_by(ChatMessage.id))).all()
            self.assertEqual(len(messages), 2)
            for message, amount in zip(messages, (100, 200)):
                self.assertEqual((message.sender_id, message.receiver_id), (SYSTEM_USER_ID, 42))
                self.assertIn(f'{amount} diamonds', message.content)

    async def test_simultaneous_partial_refunds_with_same_remainder_credit_only_once(self):
        audit_id = await self.add_charges()
        replies = await asyncio.gather(*(self.refund(audit_id, 'diamond', amount=100) for _ in range(2)))
        self.assertEqual(sorted(response.status_code for response in replies), [200, 409])
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(AppUser.balance).where(AppUser.user_id == 42)), 300)
            self.assertEqual(len((await db.scalars(select(ChatMessage))).all()), 1)

    async def test_invalid_or_excessive_amounts_do_not_refund(self):
        audit_id = await self.add_charges()
        for amount in (0, -1, 1.5, 1.0, True, '100', 601, 2_147_483_648):
            with self.subTest(amount=amount):
                response = await self.refund(audit_id, 'diamond', amount=amount)
                self.assertEqual(response.status_code, 422, response.text)
        for incomplete in ({}, {'amount': 100}, {'expected_available': 600}):
            response = await self.client.post(f'/admin/api/call_records/{audit_id}/refund/diamond',
                                              json={'csrf': self.csrf, **incomplete})
            self.assertEqual(response.status_code, 422, response.text)
        for slug in ('call_card', 'match_card'):
            self.assertEqual((await self.refund(audit_id, slug, amount=1)).status_code, 422)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(AppUser.balance).where(AppUser.user_id == 42)), 200)
            self.assertIsNone(await db.scalar(select(CallAuditTransaction).where(CallAuditTransaction.refunded_by.is_not(None))))
            self.assertIsNone(await db.scalar(select(ChatMessage)))

    async def test_refund_does_not_overflow_wallet_balance(self):
        audit_id = await self.add_charges()
        async with self.sessions.begin() as db:
            await db.execute(update(AppUser).where(AppUser.user_id == 42).values(balance=2_147_483_646))
        response = await self.refund(audit_id, 'diamond', amount=2)
        self.assertEqual(response.status_code, 409, response.text)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(AppUser.balance).where(AppUser.user_id == 42)), 2_147_483_646)
            self.assertIsNone(await db.scalar(select(ChatMessage)))
        self.assertEqual((await self.refund(audit_id, 'diamond', amount=1)).status_code, 200)

    async def test_a_message_insert_failure_rolls_back_the_refund_and_ledger(self):
        audit_id = await self.add_charges()
        duplicate = UUID(int=1)
        async with self.sessions.begin() as db:
            db.add(ChatMessage(msg_no=duplicate.hex, receiver_id=53))
        with patch('routers.asset_refunds.uuid4', return_value=duplicate):
            self.assertEqual((await self.refund(audit_id, 'diamond', amount=100)).status_code, 500)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(select(AppUser.balance).where(AppUser.user_id == 42)), 200)
            self.assertIsNone(await db.scalar(select(CallAuditTransaction).where(CallAuditTransaction.refunded_by.is_not(None))))
        self.assertEqual((await self.refund(audit_id, 'diamond', amount=100)).status_code, 200)

    async def test_refund_requires_auth_csrf_and_a_completed_tracked_call(self):
        audit_id = await self.add_charges(finished=False)
        self.assertEqual((await self.refund(audit_id, 'diamond', csrf='wrong')).status_code, 403)
        self.assertEqual((await self.refund(audit_id, 'diamond')).status_code, 409)
        self.assertEqual((await self.refund(1, 'diamond')).status_code, 409)  # pre-tracking record
        self.client.cookies.clear()
        self.assertEqual((await self.refund(audit_id, 'diamond')).status_code, 401)
