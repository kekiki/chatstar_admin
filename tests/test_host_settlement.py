import asyncio
from datetime import datetime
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
                    paypal_reference TEXT UNIQUE, paid_at TIMESTAMP, recorded_by TEXT, is_final BOOLEAN NOT NULL DEFAULT 0,
                    UNIQUE (account_id, month));
                CREATE TABLE host_applications (account_id INTEGER PRIMARY KEY, user_id INTEGER, country TEXT,
                    languages TEXT, contact_email TEXT, paypal_email TEXT, status TEXT, updated_at TIMESTAMP, reviewed_by TEXT,
                    exit_requested_at TIMESTAMP, paypal_agreement_version TEXT);
                CREATE TABLE host_settlement_config (id INTEGER PRIMARY KEY, recruiting BOOLEAN, diamonds_per_usd INT,
                    agreement_version TEXT);
                CREATE TABLE host_agreements (version TEXT PRIMARY KEY, sha256 TEXT);
                CREATE TABLE host_agreement_acceptances (account_id INTEGER, user_id INTEGER, version TEXT,
                    sha256 TEXT, accepted_at TIMESTAMP, PRIMARY KEY (account_id, user_id, version));
                CREATE TABLE app_users (id INTEGER PRIMARY KEY, user_id INTEGER, nickname TEXT,
                    is_review BOOLEAN, is_anchor BOOLEAN, is_real BOOLEAN);
                CREATE TABLE host_earnings (id INTEGER PRIMARY KEY, account_id INTEGER, source_key TEXT UNIQUE,
                    kind TEXT, diamonds INTEGER, diamonds_per_usd INTEGER, usd_micros INTEGER,
                    recognized_at TIMESTAMP, reversal_of INTEGER UNIQUE, refund_reference TEXT);
                CREATE TABLE realtime_call_billing (session_id TEXT PRIMARY KEY, caller_id INTEGER, callee_id INTEGER,
                    opened BOOLEAN NOT NULL, finished BOOLEAN NOT NULL);
                INSERT INTO host_settlement_config VALUES (1, 1, 1000, 'v1');
                INSERT INTO host_agreements VALUES ('v1', 'digest-v1');
                INSERT INTO app_users VALUES (12, 1234, 'Host', 0, 0, 0);
                INSERT INTO host_applications VALUES (12, 1234, 'Philippines', 'English', 'contact@example.org',
                    'paypal@example.org', 'approved', '2026-04-01', NULL, NULL, NULL);
                INSERT INTO host_payouts VALUES (1, 12, '2026-04', '2026-05-10', 1200, 'paypal@example.org',
                    'pending', NULL, NULL, NULL, NULL, 0);
                INSERT INTO host_payouts VALUES (2, 12, '2026-05', '2026-06-10', 2000, 'paypal@example.org',
                    'pending', NULL, NULL, NULL, NULL, 0);
                INSERT INTO host_earnings VALUES
                    (1, 12, 'gift:1', 'gift', 100, 1000, 50000, '2026-05-01', NULL, NULL);''')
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

    def test_configuration_form_keeps_existing_values_and_can_save(self):
        path = '/admin/host-settlement'
        html = self.client.get(path).text
        self.assertIn('招募与结算配置', html)
        self.assertIn('value="1000"', html)
        self.assertIn('role="switch"', html)
        self.assertEqual(self.client.post(path + '/config', data={
            'csrf': self.csrf, 'diamonds_per_usd': 1250,
        }).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT recruiting, diamonds_per_usd FROM host_settlement_config').fetchone(),
                             (0, 1250))

    def test_earnings_tab_preserves_search_on_pagination_and_renders_reversal(self):
        path = '/admin/host-settlement'
        earnings = path + '?tab=earnings&search=1234'
        html = self.client.get(earnings).text
        self.assertIn('aria-current="page">收入与退款冲正', html)
        self.assertIn('gift:1', html)
        self.assertIn('登记冲正', html)

        response = self.client.post(path + '/earnings/1/reverse', data={
            'csrf': self.csrf, 'refund_reference': 'REFUND-001',
        })
        self.assertEqual(response.status_code, 303)
        html = self.client.get(earnings).text
        self.assertIn('已冲正', html)
        self.assertIn('REFUND-001', html)
        self.assertIn('-50000', html)
        self.assertNotIn('登记冲正</button>', html)

        html = self.client.get(earnings + '&page=2').text
        self.assertIn('?tab=earnings&amp;search=1234&amp;page=1', html)
        self.assertIn('未找到匹配记录', self.client.get(path + '?tab=earnings&search=4321').text)

    def test_activation_requires_current_host_acceptance_and_verified_paypal(self):
        portal = '/admin/host-settlement'
        self.assertIn('待主播签署', self.client.get(portal).text)
        data = {'action': 'activate', 'csrf': self.csrf, 'paypal_email': 'paypal@example.org', 'verified': 'true'}
        path = portal + '/applications/12'
        self.assertEqual(self.client.post(path, data=data).status_code, 409)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO host_agreement_acceptances VALUES (12, 5678, 'v1', 'digest-v1', '2026-04-01')")
        self.assertEqual(self.client.post(path, data=data).status_code, 409)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO host_agreement_acceptances VALUES (12, 1234, 'v1', 'wrong', '2026-04-01')")
        self.assertEqual(self.client.post(path, data=data).status_code, 409)
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE host_agreement_acceptances SET sha256 = 'digest-v1' WHERE user_id = 1234")
        self.assertEqual(self.client.post(path, data=data).status_code, 409)  # PayPal not confirmed after signing.
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE host_applications SET paypal_agreement_version = 'v1'")
            db.execute("INSERT INTO host_agreements VALUES ('v2', 'digest-v2')")
            db.execute("UPDATE host_settlement_config SET agreement_version = 'v2'")
        self.assertEqual(self.client.post(path, data=data).status_code, 409)  # Signing v1 does not authorize v2.
        self.assertIn('等待主播在 App 签署 v2', self.client.get(portal).text)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO host_agreement_acceptances VALUES (12, 1234, 'v2', 'digest-v2', '2026-04-02')")
            db.execute("UPDATE host_applications SET paypal_agreement_version = 'v2'")
        page = self.client.get(portal).text
        self.assertIn('开通付费接单', page)
        self.assertIn('2026-04-02 08:00:00 (UTC+8)', page)
        self.assertEqual(self.client.post(path, data=data | {'verified': 'false'}).status_code, 409)
        self.assertEqual(self.client.post(path, data=data | {'paypal_email': 'stale@example.org'}).status_code, 409)
        self.assertEqual(self.client.post(path, data=data).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT is_anchor, is_real FROM app_users').fetchone(), (1, 1))
            self.assertEqual(db.execute('SELECT status, reviewed_by FROM host_applications').fetchone(), ('active', 'test-admin'))

    def test_unpublished_agreement_blocks_recruitment_but_not_legacy_resume(self):
        path = '/admin/host-settlement'
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE host_settlement_config SET agreement_version = NULL, recruiting = FALSE')
            db.execute("UPDATE host_applications SET status = 'paused'")
        self.assertIn('尚未发布合作协议', self.client.get(path).text)
        self.assertEqual(self.client.post(path + '/config', data={'csrf': self.csrf, 'recruiting': 'true'}).status_code, 409)
        self.assertEqual(self.client.post(path + '/applications/12', data={'csrf': self.csrf, 'action': 'resume',
            'paypal_email': 'paypal@example.org', 'verified': 'true'}).status_code, 303)

    def test_final_statement_waits_for_calls_and_excludes_old_bills(self):
        path = '/admin/host-settlement'
        endpoint = path + '/applications/12/exit'
        fields = {'csrf': self.csrf, 'confirmed': 'true'}
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE host_applications SET status = 'active'")
            db.execute('UPDATE app_users SET is_anchor = TRUE, is_real = TRUE')
            db.execute("UPDATE host_payouts SET status = 'failed' WHERE id = 2")
            db.execute('UPDATE host_earnings SET usd_micros = 38400000')
            db.execute("INSERT INTO host_earnings VALUES (2, 12, 'gift:2', 'gift', 1200, 1000, 600000, '2026-05-02', NULL, NULL)")
            db.execute("INSERT INTO realtime_call_billing VALUES ('live', 222, 1234, TRUE, FALSE)")

        with patch('routers.host_settlement.now', return_value=datetime(2026, 5, 31, 16)):
            response = self.client.post(endpoint, data=fields | {'action': 'stop'})
            self.assertEqual(response.status_code, 303)
        self.assertIn('确认最终结算', self.client.get(path).text)
        self.assertEqual(self.client.post(endpoint, data=fields | {'action': 'finalize'}).status_code, 409)
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE realtime_call_billing SET finished = TRUE')
        self.assertEqual(self.client.post(path + '/earnings/2/reverse', data={
            'csrf': self.csrf, 'refund_reference': 'REFUND-001',
        }).status_code, 303)
        for _ in range(2):
            self.assertEqual(self.client.post(endpoint, data=fields | {'action': 'finalize'}).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT gross_cents, status FROM host_payouts WHERE is_final = FALSE ORDER BY id').fetchall(),
                             [(1200, 'pending'), (2000, 'failed')])
            self.assertEqual(db.execute('SELECT gross_cents, status, due_on FROM host_payouts WHERE is_final = TRUE').fetchall(),
                             [(640, 'pending', '2026-07-10')])
            self.assertEqual(db.execute('SELECT status FROM host_applications').fetchone(), ('exited',))
            self.assertEqual(db.execute('SELECT is_anchor, is_real FROM app_users').fetchone(), (0, 1))
        payout = path + '/payouts/3'
        self.assertEqual(self.client.post(payout, data=fields | {
            'action': 'paid', 'paypal_reference': 'PAYPAL-001', 'fee_usd': '6.40', 'gross_cents': '640',
        }).status_code, 422)
        self.assertEqual(self.client.post(payout, data=fields | {'action': 'held'}).status_code, 303)
        html = self.client.get(path + '?tab=payouts').text
        self.assertIn('退出结算单', html)
        self.assertIn('待处理', html)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT gross_cents, status, paypal_reference FROM host_payouts WHERE id = 3').fetchone(),
                             (640, 'held', None))
        self.assertEqual(self.client.post(path + '/earnings/1/reverse', data={
            'csrf': self.csrf, 'refund_reference': 'AFTER-FINAL',
        }).status_code, 409)

    def test_final_exit_without_positive_new_balance_creates_no_statement(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE host_applications SET status = 'exiting', exit_requested_at = '2026-06-01'")
        endpoint = '/admin/host-settlement/applications/12/exit'
        self.assertEqual(self.client.post(endpoint, data={
            'csrf': self.csrf, 'confirmed': 'true', 'action': 'finalize',
        }).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM host_payouts').fetchone(), (2,))
            self.assertEqual(db.execute('SELECT status FROM host_applications').fetchone(), ('exited',))

    def test_subcent_final_balance_is_retained_for_review(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE host_applications SET status = 'exiting', exit_requested_at = '2026-06-01'")
            db.execute('UPDATE host_earnings SET usd_micros = 32005000')
        response = self.client.post('/admin/host-settlement/applications/12/exit', data={
            'csrf': self.csrf, 'confirmed': 'true', 'action': 'finalize',
        })
        self.assertEqual(response.status_code, 409)
        self.assertIn('不足 1 美分', response.json()['detail'])
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM host_payouts').fetchone(), (2,))
            self.assertEqual(db.execute('SELECT status FROM host_applications').fetchone(), ('exiting',))

    def test_manual_payment_prevents_duplicate_reference_and_does_not_subtract_fee_twice(self):
        path = '/admin/host-settlement/payouts/'
        data = {'action': 'paid', 'paypal_reference': 'ABC123456', 'gross_cents': '1200', 'fee_usd': '.80'}
        self.assertEqual(self.client.post(path + '1', data=data | {'csrf': 'invalid'}).status_code, 403)
        data |= {'csrf': self.csrf, 'fee_usd': '0.80'}
        self.assertEqual(self.client.post(path + '1', data=data).status_code, 303)
        self.assertEqual(self.client.post(path + '1', data=data).status_code, 409)
        self.assertEqual(self.client.post(path + '2', data=data | {'gross_cents': '2000'}).status_code, 409)
        html = self.client.get('/admin/host-settlement?tab=payouts&search=1234').text
        self.assertIn('付款截止日为每月 10 日（UTC+8）', html)
        self.assertIn('2026-05-10 (UTC+8)', html)
        self.assertIn('净到账 $11.20', html)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT gross_cents, fee_cents, status FROM host_payouts WHERE id=1').fetchone(),
                             (1200, 80, 'paid'))
