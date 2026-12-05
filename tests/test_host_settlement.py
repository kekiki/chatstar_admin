import asyncio
import hashlib
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from routers.host_settlement import get_db, router


class HostSettlementAdminTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'admin.db'
        with sqlite3.connect(self.path) as db:
            db.executescript('''CREATE TABLE host_payouts (id INTEGER PRIMARY KEY, account_id INTEGER, month TEXT,
                    due_on TEXT, gross_cents INTEGER, paypal_email TEXT, status TEXT, fee_cents INTEGER,
                    paypal_reference TEXT UNIQUE, paid_at TIMESTAMP, recorded_by TEXT);
                CREATE TABLE host_applications (account_id INTEGER PRIMARY KEY, user_id INTEGER, country TEXT,
                    languages TEXT, contact_email TEXT, paypal_email TEXT, status TEXT, updated_at TIMESTAMP, reviewed_by TEXT);
                CREATE TABLE host_settlement_config (id INTEGER PRIMARY KEY, recruiting BOOLEAN, diamonds_per_usd INT);
                CREATE TABLE app_users (id INTEGER PRIMARY KEY, user_id INTEGER, nickname TEXT,
                    is_review BOOLEAN, is_anchor BOOLEAN, is_real BOOLEAN);
                INSERT INTO host_settlement_config VALUES (1, 1, 1000);
                INSERT INTO app_users VALUES (12, 1234, 'Host', 0, 0, 0);
                INSERT INTO host_applications VALUES (12, 1234, 'Philippines', 'English', 'contact@example.org',
                    'paypal@example.org', 'approved', '2026-04-01', NULL);
                INSERT INTO host_payouts VALUES (1, 12, '2026-04', '2026-05-10', 1200, 'paypal@example.org',
                    'pending', NULL, NULL, NULL, NULL);
                INSERT INTO host_payouts VALUES (2, 12, '2026-05', '2026-06-10', 2000, 'paypal@example.org',
                    'pending', NULL, NULL, NULL, NULL);''')
        engine = create_async_engine(f'sqlite+aiosqlite:///{self.path}')
        self.addCleanup(lambda: asyncio.run(engine.dispose()))
        factory = async_sessionmaker(engine)

        async def override_db():
            async with factory() as db:
                yield db

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = override_db
        self.client = TestClient(app, follow_redirects=False)
        self.addCleanup(self.client.close)
        token = create_access_token({'sub': 'test-admin'})
        self.client.cookies.set('admin_token', token)
        self.csrf = hashlib.sha256(('host-settlement:' + token).encode()).hexdigest()

    def test_activation_requires_verified_paypal_and_records_operator(self):
        self.assertIn('开通付费接单', self.client.get('/admin/host-settlement').text)
        data = {'action': 'activate', 'csrf': self.csrf, 'paypal_email': 'paypal@example.org'}
        path = '/admin/host-settlement/applications/12'
        self.assertEqual(self.client.post(path, data=data).status_code, 409)
        self.assertEqual(self.client.post(path, data=data | {'verified': 'true'}).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT is_anchor, is_real FROM app_users').fetchone(), (1, 1))
            self.assertEqual(db.execute('SELECT status, reviewed_by FROM host_applications').fetchone(), ('active', 'test-admin'))

    def test_manual_payment_prevents_duplicate_reference_and_does_not_subtract_fee_twice(self):
        path = '/admin/host-settlement/payouts/'
        data = {'action': 'paid', 'paypal_reference': 'ABC123456', 'gross_cents': '1200', 'fee_usd': '.80'}
        self.assertEqual(self.client.post(path + '1', data=data | {'csrf': 'invalid'}).status_code, 403)
        data |= {'csrf': self.csrf, 'fee_usd': '0.80'}
        self.assertEqual(self.client.post(path + '1', data=data).status_code, 303)
        self.assertEqual(self.client.post(path + '1', data=data).status_code, 409)
        self.assertEqual(self.client.post(path + '2', data=data | {'gross_cents': '2000'}).status_code, 409)
        html = self.client.get('/admin/host-settlement?tab=payouts&search=1234').text
        self.assertIn('净到账 $11.20', html)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT gross_cents, fee_cents, status FROM host_payouts WHERE id=1').fetchone(),
                             (1200, 80, 'paid'))
