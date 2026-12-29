import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi import Depends, FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import get_db
    from routers.auth import require_login
    from routers.booking_records import router


BOOKING_ID = '0123456789abcdef0123456789abcdef'


class BookingRecordsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.engine = create_async_engine(f'sqlite+aiosqlite:///{Path(directory.name) / "bookings.sqlite"}')
        self.addAsyncCleanup(self.engine.dispose)
        sessions = async_sessionmaker(self.engine)

        async def db_override():
            async with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router, dependencies=[Depends(require_login)])
        app.dependency_overrides[get_db] = db_override
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://admin.test')
        self.addAsyncCleanup(self.client.aclose)
        self.url = '/admin/booking_records?booking_id=' + BOOKING_ID

    def login(self):
        self.client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))

    async def test_login_required_and_allows_schema_to_lag(self):
        assert (await self.client.get(self.url)).status_code == 302
        self.login()
        result = await self.client.get(self.url)
        assert result.status_code == 200 and '尚未迁移' in result.text
        assert (await self.client.get('/admin/booking_records?booking_id=not-an-id')).status_code == 422

    async def test_settlement_links_the_wallet_rtc_and_separate_earnings(self):
        async with self.engine.begin() as conn:
            for sql in (
                '''CREATE TABLE host_appointments (id TEXT, status TEXT, resolution TEXT, sandbox BOOLEAN,
                      starts_at INTEGER, settled_at INTEGER, minutes INTEGER, minute_price INTEGER,
                      charged_diamonds INTEGER, rtc_session_id TEXT, hold_transaction_id INTEGER,
                      refund_transaction_id INTEGER, host_seen_at INTEGER, host_wait_since INTEGER,
                      guest_seen_at INTEGER, guest_wait_since INTEGER, guest_id INTEGER, host_id INTEGER)''',
                'CREATE TABLE app_users (id INTEGER, user_id INTEGER)',
                'CREATE TABLE app_transactions (id INTEGER, amount INTEGER)',
                'CREATE TABLE call_audits (id INTEGER, rtc_session_id TEXT, end_reason TEXT, duration_seconds INTEGER)',
                '''CREATE TABLE host_earnings (id INTEGER, source_key TEXT, diamonds INTEGER, share_bps INTEGER,
                       net_revenue_bps INTEGER, diamonds_per_usd INTEGER, usd_micros INTEGER,
                       guild_membership_id INTEGER, reversal_of INTEGER)''',
                'INSERT INTO app_users VALUES (1, 104), (2, 108)',
                'INSERT INTO app_transactions VALUES (3, -7200), (4, 4120)',
                "INSERT INTO call_audits VALUES (5, 'rtc', 'user_manual', 77)",
            ):
                await conn.execute(text(sql))
            await conn.execute(text('''INSERT INTO host_appointments VALUES (:id, 'released', 'completed', false,
                1798100000, 1798100077, 3, 2400, 3080, 'rtc', 3, 4, 1798100000, 1798100000,
                1798100000, 1798100000, 1, 2)'''), {'id': BOOKING_ID})
            await conn.execute(text('INSERT INTO host_earnings VALUES (6, :source, 3080, 7000, 8500, 5000, 366520, 2, NULL)'),
                               {'source': f'booking:{BOOKING_ID}'})
        self.login()
        missing = await self.client.get('/admin/booking_records?booking_id=' + 'a' * 32)
        assert missing.status_code == 200 and '没有找到该预约单' in missing.text
        result = await self.client.get(self.url)
        assert result.status_code == 200
        for value in ('-7200', '3080', '4120', '77 秒', '104 / 108', '59.5%',
                      '0.366520', '公会分账前', '有效通话结算'):
            assert value in result.text
        assert (await self.client.post(self.url)).status_code == 405
