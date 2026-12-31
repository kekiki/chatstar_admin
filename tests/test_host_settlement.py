import asyncio
from datetime import datetime
import hashlib
import os
import re
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from routers.host_guild import router as guild_router
    from routers.host_signing import router as signing_router
    from routers.host_settlement import csrf_token, get_db, review, router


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
                    exit_requested_at TIMESTAMP, paypal_agreement_version TEXT,
                    host_account_id INTEGER UNIQUE, host_user_id INTEGER UNIQUE, rejection_reason TEXT);
                CREATE TABLE host_settlement_config (id INTEGER PRIMARY KEY, recruiting BOOLEAN, diamonds_per_usd INT,
                    agreement_version TEXT, call_share_bps INTEGER NOT NULL DEFAULT 5000,
                    gift_share_bps INTEGER NOT NULL DEFAULT 5000, agreement_draft TEXT,
                    net_revenue_bps INTEGER NOT NULL DEFAULT 10000);
                CREATE TABLE host_agreements (version TEXT PRIMARY KEY, sha256 TEXT, body TEXT, published_at TIMESTAMP);
                CREATE TABLE host_agreement_acceptances (account_id INTEGER, user_id INTEGER, version TEXT,
                    sha256 TEXT, accepted_at TIMESTAMP, PRIMARY KEY (account_id, user_id, version));
                CREATE TABLE chat_messages (id INTEGER PRIMARY KEY, msg_no TEXT UNIQUE, sender_id INTEGER,
                    receiver_id INTEGER, msg_type TEXT, content TEXT, is_delivered BOOLEAN, is_read BOOLEAN,
                    replay_on_reconnect BOOLEAN DEFAULT FALSE, refresh_assets_on_delivery BOOLEAN DEFAULT FALSE,
                    created_time INTEGER);
                CREATE TABLE app_users (id INTEGER PRIMARY KEY, user_id INTEGER, nickname TEXT, avatar TEXT,
                    is_review BOOLEAN, is_anchor BOOLEAN, is_real BOOLEAN, package_name TEXT, country TEXT,
                    created_time INTEGER, birthday INTEGER, age INTEGER, gender INTEGER, language_name TEXT,
                    language_code TEXT, balance INTEGER, total INTEGER, call_card_num INTEGER, match_card_num INTEGER,
                    chat_card_num INTEGER, follow_count INTEGER, fans_count INTEGER, like_count INTEGER,
                    call_price INTEGER, is_reward_received BOOLEAN);
                CREATE TABLE app_black_white_user (id INTEGER PRIMARY KEY, user_id INTEGER, status INTEGER);
                CREATE TABLE host_earnings (id INTEGER PRIMARY KEY, account_id INTEGER, source_key TEXT UNIQUE,
                    kind TEXT, diamonds INTEGER, diamonds_per_usd INTEGER, usd_micros INTEGER,
                    recognized_at TIMESTAMP, reversal_of INTEGER UNIQUE, refund_reference TEXT,
                    share_bps INTEGER NOT NULL DEFAULT 5000, net_revenue_bps INTEGER NOT NULL DEFAULT 10000);
                CREATE TABLE realtime_call_billing (session_id TEXT PRIMARY KEY, caller_id INTEGER, callee_id INTEGER,
                    opened BOOLEAN NOT NULL, finished BOOLEAN NOT NULL);
                INSERT INTO host_settlement_config (id, recruiting, diamonds_per_usd, agreement_version)
                    VALUES (1, 1, 1000, 'v1');
                INSERT INTO host_agreements VALUES ('v1', 'digest-v1', 'Test agreement', '2026-04-01 01:00:00');
                INSERT INTO app_users (id, user_id, nickname, avatar, is_review, is_anchor, is_real, balance, follow_count)
                    VALUES (12, 1234, 'Original User', 'uploads/original-avatar.jpg', 0, 0, 0, 500, 3);
                INSERT INTO host_applications VALUES (12, 1234, 'Philippines', 'English', 'contact@example.org',
                    'paypal@example.org', 'approved', '2026-04-01', NULL, NULL, NULL, NULL, NULL, NULL);
                INSERT INTO host_payouts VALUES (1, 12, '2026-04', '2026-05-10', 1200, 'paypal@example.org',
                    'pending', NULL, NULL, NULL, NULL, 0);
                INSERT INTO host_payouts VALUES (2, 12, '2026-05', '2026-06-10', 2000, 'paypal@example.org',
                    'pending', NULL, NULL, NULL, NULL, 0);
                INSERT INTO host_earnings VALUES
                    (1, 12, 'gift:1', 'gift', 100, 1000, 50000, '2026-05-01', NULL, NULL, 5000, 10000);''')
        engine = create_async_engine(f'sqlite+aiosqlite:///{self.path}')
        self.addCleanup(lambda: asyncio.run(engine.dispose()))
        factory = async_sessionmaker(engine)

        async def override_db():
            async with factory() as db:
                yield db

        app = FastAPI()
        app.include_router(router)
        app.include_router(guild_router)
        app.include_router(signing_router)
        app.dependency_overrides[get_db] = override_db
        self.client = TestClient(app, follow_redirects=False)
        self.addCleanup(self.client.close)
        token = create_access_token({'sub': 'test-admin'})
        self.client.cookies.set('admin_token', token)
        self.csrf = hashlib.sha256(('host-settlement:' + token).encode()).hexdigest()

    def _email_intake(self):
        return {'csrf': self.csrf, 'user_id': 5678, 'country': ' Philippines ',
                'languages': 'English, Filipino', 'contact_email': ' contact2@example.org '}

    def test_web_signing_admin_and_manual_personal_activation(self):
        url = '/admin/host-settlement/signing'
        self.assertIn('签约库尚未就绪', self.client.get(url).text)
        body = 'Fixture agreement\n<script>not markup</script>'
        digest = hashlib.sha256(body.encode()).hexdigest()
        with sqlite3.connect(self.path) as db:
            db.executescript('''CREATE TABLE guild_signing_agreements (id INTEGER PRIMARY KEY, version TEXT UNIQUE,
                body TEXT, sha256 TEXT, published_at TIMESTAMP, published_by TEXT);
                CREATE TABLE host_signing_invitations (id TEXT PRIMARY KEY, token_digest TEXT UNIQUE, kind TEXT,
                subject_id INTEGER, user_id INTEGER, party TEXT, signer_name TEXT, email TEXT,
                agreement_version TEXT, agreement_body TEXT, agreement_sha256 TEXT, created_at TIMESTAMP, created_by TEXT,
                expires_at TIMESTAMP, revoked_at TIMESTAMP, revoked_by TEXT, otp_digest TEXT, proof_digest TEXT,
                verified_at TIMESTAMP, signed_at TIMESTAMP, signed_name TEXT, signed_paypal_email TEXT,
                consent_version TEXT, consent_text TEXT);
                CREATE TABLE host_guilds (id INTEGER PRIMARY KEY, name TEXT, paypal_email TEXT, verified_at TEXT, verified_by TEXT);
                INSERT INTO host_guilds (id, name, paypal_email, verified_at, verified_by)
                    VALUES (19, 'Fixture guild', 'payout@example.org', '2026-04-01', 'admin');
                INSERT INTO app_users (id, user_id, is_review, is_anchor, is_real, balance)
                    VALUES (13, 5678, 0, 0, 0, 900);''')
            db.execute('UPDATE host_agreements SET body = ?, sha256 = ? WHERE version = ?', (body, digest, 'v1'))
        with patch.dict(os.environ, {'HOST_SIGNING_PUBLIC_URL': 'https://sign.example.org/host-signing'}):
            intake = '/admin/host-settlement/applications'
            self.assertEqual(self.client.post(intake + '/email', data=self._email_intake()).status_code, 303)
            personal = {'csrf': self.csrf, 'kind': 'personal', 'user_id': 5678, 'signer_name': 'Test Name',
                        'verified': 'true', 'email': 'ignored@example.org'}
            guild = {'csrf': self.csrf, 'kind': 'guild', 'guild_id': 19, 'signer_name': 'Test Representative',
                     'email': 'rep@example.org', 'verified': 'true'}
            issue = url + '/invitations'
            self.assertIn('尚无正式公会协议', self.client.get(url).text)
            self.assertEqual(self.client.post(issue, data=personal).status_code, 409)
            self.assertEqual(self.client.post(issue, data=guild).status_code, 409)
            self.assertEqual(self.client.post(intake + '/13', data={'csrf': self.csrf, 'action': 'approve'}).status_code, 303)
            with sqlite3.connect(self.path) as db:
                notice = db.execute('SELECT content FROM chat_messages WHERE receiver_id = 5678').fetchone()[0]
                self.assertIn('private ChatStar link', notice)
                self.assertNotIn('Become a Host', notice)
            self.assertIn('发起网页签约', self.client.get('/admin/host-settlement?search=5678').text)
            self.assertEqual(self.client.post(issue, data=personal | {'csrf': 'bad'}).status_code, 403)
            response = self.client.post(issue, data=personal)
            self.assertEqual(response.status_code, 200)
            self.assertIn('contact2@example.org', response.text)
            self.assertNotIn('ignored@example.org', response.text)
            token = re.search(r'host-signing#([A-Za-z0-9_-]{43})', response.text)[1]
            self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertEqual(self.client.post(issue, data=personal).status_code, 409)
            with sqlite3.connect(self.path) as db:
                key, stored, version, snap = db.execute('SELECT id, token_digest, agreement_version, agreement_body '
                    'FROM host_signing_invitations').fetchone()
                self.assertEqual((stored, version, snap), (hashlib.sha256(token.encode()).hexdigest(), 'v1', body))
            record = self.client.get(issue + '/' + key)
            self.assertIn('待签', record.text)
            self.assertIn('&lt;script&gt;', record.text)
            self.assertNotIn(token, record.text)
            self.assertEqual(self.client.post(issue + '/' + key + '/revoke', data={'csrf': self.csrf}).status_code, 303)
            self.assertIn('已撤销', self.client.get(issue + '/' + key).text)
            self.assertEqual(self.client.post(issue, data=personal).status_code, 200)

            version = {'csrf': self.csrf, 'version': 'guild-v1', 'body': 'Approved fixture text'}
            publish = url + '/guild-agreement'
            self.assertEqual(self.client.post(publish, data=version).status_code, 422)
            version['confirmed'] = 'true'
            self.assertEqual(self.client.post(publish, data=version).status_code, 303)
            with sqlite3.connect(self.path) as db:
                self.assertEqual(db.execute('SELECT version FROM guild_signing_agreements').fetchall(), [('agency-v1',)])
            self.assertEqual(self.client.post(publish, data=version).status_code, 409)
            self.assertEqual(self.client.post(issue, data=guild).status_code, 200)
            self.assertEqual(self.client.post(publish, data=version | {'version': 'guild-v2', 'body': 'Approved fixture text v2'}).status_code, 303)
            self.assertIn('协议已更新', self.client.get(url).text)
            with sqlite3.connect(self.path) as db:
                self.assertEqual(db.execute('SELECT version FROM guild_signing_agreements ORDER BY id').fetchall(),
                                 [('agency-v1',), ('agency-v2',)])

            with sqlite3.connect(self.path) as db:
                db.execute('INSERT INTO host_agreement_acceptances VALUES (?, ?, ?, ?, ?)', (13, 5678, 'v1', digest, '2026-04-01'))
            activate = {'csrf': self.csrf, 'action': 'activate', 'verified': 'true', 'paypal_email': 'usd@example.org'}
            self.assertEqual(self.client.post(intake + '/13', data=activate).status_code, 409)
            with sqlite3.connect(self.path) as db:
                db.execute('''UPDATE host_signing_invitations SET verified_at='2026-04-01', signed_at='2026-04-01',
                    signed_name='Test Name', consent_version='v2', consent_text='Test consent'
                    WHERE kind='personal' AND revoked_at IS NULL''')
            self.assertIn('查看网页签署记录', self.client.get('/admin/host-settlement?search=5678').text)
            self.assertIn('已单独核验的 PayPal 收款邮箱', self.client.get('/admin/host-settlement?search=5678').text)
            self.assertEqual(self.client.post(intake + '/13', data=activate | {'paypal_email': ''}).status_code, 422)
            self.assertEqual(self.client.post(intake + '/13', data=activate | {'verified': 'false'}).status_code, 409)
            self.assertEqual(self.client.post(intake + '/13', data=activate).status_code, 303)
            with sqlite3.connect(self.path) as db:
                self.assertEqual(db.execute('SELECT status, paypal_email, paypal_agreement_version FROM host_applications '
                                            'WHERE account_id=13').fetchone(), ('active', 'usd@example.org', None))
                self.assertEqual(db.execute('SELECT is_anchor, balance FROM app_users WHERE id=13').fetchone(), (1, 900))

    def test_email_intake_with_legacy_recruitment_closed_uses_existing_activation_flow(self):
        portal = '/admin/host-settlement'
        intake = portal + '/applications/email'
        form = self._email_intake()
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE host_settlement_config SET recruiting = FALSE')
            db.execute('INSERT INTO app_users (id, user_id, is_review, is_anchor, is_real, balance) '
                       'VALUES (13, 5678, 0, 0, 0, 900)')
        self.assertIn('录入邮件申请', self.client.get(portal).text)
        self.assertEqual(self.client.post(intake, data=form | {'csrf': 'bad'}).status_code, 403)
        self.assertEqual(self.client.post(intake, data=form | {'contact_email': 'not-mail'}).status_code, 422)
        self.assertEqual(self.client.post(intake, data=form | {'user_id': 999}).status_code, 404)
        self.assertEqual(self.client.post(intake, data=form | {'user_id': 1234}).status_code, 409)
        result = self.client.post(intake, data=form)
        self.assertEqual(result.status_code, 303)
        self.assertEqual(result.headers['location'], portal + '?tab=applications&search=5678')
        self.assertEqual(self.client.post(intake, data=form).status_code, 409)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT user_id, country, languages, contact_email, status, reviewed_by, '
                                        'paypal_email, paypal_agreement_version FROM host_applications WHERE account_id = 13').fetchone(),
                             (5678, 'Philippines', 'English, Filipino', 'contact2@example.org', 'pending', 'test-admin', None, None))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM host_agreement_acceptances').fetchone(), (0,))

        path = portal + '/applications/13'
        data = {'csrf': self.csrf, 'action': 'activate', 'verified': 'true', 'paypal_email': 'usd@example.org'}
        self.assertEqual(self.client.post(path, data=data).status_code, 409)
        self.assertEqual(self.client.post(path, data={'csrf': self.csrf, 'action': 'approve'}).status_code, 303)
        self.assertEqual(self.client.post(path, data=data).status_code, 409)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT is_anchor, is_real, balance FROM app_users WHERE id = 13').fetchone(), (0, 0, 900))
            self.assertEqual(db.execute('SELECT status FROM host_applications WHERE account_id = 13').fetchone(), ('approved',))
            notice, replay = db.execute('SELECT content, replay_on_reconnect FROM chat_messages WHERE receiver_id = 5678').fetchone()
            self.assertIn('Contact ChatStar operations', notice)
            self.assertEqual(replay, 1)
            db.execute("INSERT INTO host_agreement_acceptances VALUES (13, 5678, 'v1', 'digest-v1', '2026-04-01')")
            db.execute("UPDATE host_applications SET paypal_email = 'usd@example.org', paypal_agreement_version = 'v1' WHERE account_id = 13")
        self.assertEqual(self.client.post(path, data=data | {'verified': 'false'}).status_code, 409)
        self.assertEqual(self.client.post(path, data=data).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT user_id, is_anchor, is_real, balance FROM app_users WHERE id = 13').fetchone(), (5678, 1, 1, 900))
            self.assertEqual(db.execute('SELECT status, host_account_id FROM host_applications WHERE account_id = 13').fetchone(), ('active', None))

    def test_email_intake_reopens_rejected_record_without_reusing_paypal(self):
        intake = '/admin/host-settlement/applications/email'
        form = self._email_intake() | {'user_id': 1234}
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE host_applications SET status = 'rejected', rejection_reason = 'Old reason', paypal_agreement_version = 'v1'")
            db.execute('INSERT INTO app_black_white_user (user_id, status) VALUES (1234, 1)')
        self.assertEqual(self.client.post(intake, data=form).status_code, 409)
        with sqlite3.connect(self.path) as db:
            db.execute('DELETE FROM app_black_white_user')
        self.assertEqual(self.client.post(intake, data=form).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT status, rejection_reason, paypal_email, paypal_agreement_version '
                                        'FROM host_applications WHERE account_id = 12').fetchone(), ('pending', None, None, None))

    def _guild_form(self):
        with sqlite3.connect(self.path) as db:
            db.executescript('''CREATE TABLE host_guilds (id INTEGER PRIMARY KEY, name TEXT, paypal_email TEXT);
                CREATE TABLE host_guild_memberships (id INTEGER PRIMARY KEY, guild_id INTEGER,
                    host_account_id INTEGER, host_user_id INTEGER, mode TEXT, host_bps INTEGER,
                    host_paypal TEXT, guild_paypal TEXT, contract_reference TEXT, started_at TIMESTAMP,
                    started_by TEXT, ended_at TIMESTAMP, ended_by TEXT);
                CREATE TABLE guild_settlement_statements (id INTEGER PRIMARY KEY, recipient_id INTEGER,
                    recipient_kind TEXT, month TEXT, status TEXT);
                INSERT INTO host_guilds VALUES (1, 'Test Guild', 'guild@example.org');''')
        return {
            'csrf': self.csrf, 'guild_id': 1, 'user_id': 1234, 'onboarding': 'existing',
            'mode': 'guild_collect', 'contract_reference': 'SIGNED-42', 'verified': 'true',
        }

    def test_guild_collect_existing_host_does_not_require_personal_fields(self):
        path = '/admin/host-settlement/guilds'
        form = self._guild_form()
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE app_users SET is_anchor = 1, is_real = 1 WHERE id = 12')
            db.execute("UPDATE host_applications SET status = 'active' WHERE account_id = 12")
        html = self.client.get(path).text
        self.assertIn('id="member-split-fields" hidden disabled', html)
        self.assertIn('id="member-new-fields" hidden disabled', html)
        self.assertIn('公会代表的网页签约凭证不能替代主播本人的加入确认', html)
        self.assertEqual(self.client.post(path + '/members', data={**form, 'contract_reference': 'CS-' + 'A' * 32}).status_code, 422)
        self.assertEqual(self.client.post(path + '/members', data={**form, 'onboarding': 'new'}).status_code, 409)
        self.assertEqual(self.client.post(path + '/members', data={**form, 'contract_reference': '  '}).status_code, 422)
        self.assertEqual(self.client.post(path + '/members', data=form).status_code, 303)
        self.assertIn('SIGNED-42', self.client.get(path).text)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT host_account_id, host_bps, host_paypal, contract_reference '
                                        'FROM host_guild_memberships').fetchone(), (12, 0, None, 'SIGNED-42'))

    def test_guild_first_time_host_requires_new_profile_fields_and_split_details(self):
        path = '/admin/host-settlement/guilds/members'
        form = self._guild_form()
        country_and_languages = {'country': 'Philippines', 'languages': 'English'}
        self.assertEqual(self.client.post(path, data={**form, **country_and_languages}).status_code, 409)
        new_form = {**form, 'onboarding': 'new'}
        self.assertEqual(self.client.post(path, data={**new_form, 'country': 'Philippines'}).status_code, 422)
        split_form = {**new_form, **country_and_languages, 'mode': 'platform_split'}
        self.assertEqual(self.client.post(path, data={**split_form, 'host_share_percent': '80'}).status_code, 422)
        confirmed_split = {**split_form, 'host_share_percent': '80', 'host_paypal_verified': 'true'}
        self.assertEqual(self.client.post(path, data=confirmed_split).status_code, 422)
        self.assertEqual(self.client.post(path, data={**confirmed_split, 'host_paypal': 'host@example.org'}).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT host_account_id, host_user_id, country, languages, status '
                                        'FROM host_applications WHERE account_id = 12').fetchone(),
                             (None, None, 'Philippines', 'English', 'active'))
            self.assertEqual(db.execute('SELECT id, user_id, is_anchor, is_real, balance FROM app_users').fetchall(),
                             [(12, 1234, 1, 1, 500)])
            self.assertEqual(db.execute('SELECT host_account_id, host_user_id, host_bps, host_paypal '
                                        'FROM host_guild_memberships').fetchone(), (12, 1234, 8000, 'host@example.org'))

    def test_new_contract_defaults_to_independent_commission_and_preserves_old_terms(self):
        path = '/admin/host-settlement/guilds'
        form = self._guild_form()
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE app_users SET is_anchor = 1, is_real = 1 WHERE id = 12')
            db.execute("UPDATE host_applications SET status = 'active' WHERE account_id = 12")
        self.assertEqual(self.client.post(path + '/members', data=form).status_code, 303)
        with sqlite3.connect(self.path) as db:
            db.execute('ALTER TABLE host_guild_memberships ADD COLUMN guild_commission_bps INTEGER')
        html = self.client.get(path).text
        self.assertIn('公会独立佣金（不扣主播收益）', html)
        self.assertIn('name="guild_commission_percent" value="10"', html)
        self.assertIn('签到、主播在线时长等任务奖励不计佣', html)
        self.assertEqual(self.client.post(path + '/members', data=form).status_code, 422)
        new = {**form, 'mode': 'independent_commission', 'contract_reference': 'SIGNED-NEW',
               'guild_commission_percent': '10', 'host_paypal': 'host@example.org'}
        self.assertEqual(self.client.post(path + '/members', data=new).status_code, 422)
        new['host_paypal_verified'] = 'true'
        self.assertEqual(self.client.post(path + '/members', data=new).status_code, 409)
        self.assertEqual(self.client.post(path + '/members', data={**new, 'replace': 'true'}).status_code, 303)
        self.assertIn('独立佣金（10.0%）', self.client.get(path).text)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT mode, host_bps, guild_commission_bps, host_paypal, ended_at IS NULL '
                                        'FROM host_guild_memberships ORDER BY id').fetchall(), [
                ('guild_collect', 0, None, None, 0),
                ('platform_split', 10000, 1000, 'host@example.org', 1),
            ])

    def test_refund_copies_original_independent_payables_after_contract_change(self):
        self._guild_form()
        with sqlite3.connect(self.path) as db:
            db.executescript('''ALTER TABLE host_earnings ADD COLUMN guild_membership_id INTEGER;
                ALTER TABLE host_guild_memberships ADD COLUMN guild_commission_bps INTEGER;
                CREATE TABLE host_earning_allocations (
                    id INTEGER PRIMARY KEY, earning_id INTEGER, recipient_kind TEXT,
                    recipient_id INTEGER, paypal_email TEXT, usd_micros INTEGER, eligible_at TIMESTAMP);
                UPDATE host_earnings SET guild_membership_id=7 WHERE id=1;
                INSERT INTO host_earning_allocations VALUES
                    (1, 1, 'host', 12, 'old-host@example.org', 50000, '2026-05-01'),
                    (2, 1, 'guild', 1, 'old-guild@example.org', 5000, '2026-05-01');
                INSERT INTO host_guild_memberships (id, guild_id, host_account_id, host_user_id, mode, host_bps,
                    host_paypal, guild_paypal, guild_commission_bps) VALUES
                    (7, 1, 12, 1234, 'platform_split', 10000, 'new-host@example.org', 'new-guild@example.org', 1700);''')
        form = {'csrf': self.csrf, 'refund_reference': 'REF-42'}
        path = '/admin/host-settlement/earnings/1/reverse'
        self.assertEqual(self.client.post(path, data=form).status_code, 303)
        self.assertEqual(self.client.post(path, data=form).status_code, 409)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT recipient_kind, paypal_email, usd_micros FROM host_earning_allocations '
                                        'WHERE earning_id != 1 ORDER BY recipient_kind').fetchall(), [
                ('guild', 'old-guild@example.org', -5000),
                ('host', 'old-host@example.org', -50000),
            ])

    def test_configuration_form_keeps_existing_values_and_can_save(self):
        path = '/admin/host-settlement'
        html = self.client.get(path).text
        self.assertIn('入驻与结算配置', html)
        self.assertIn('value="1000"', html)
        self.assertIn('role="switch"', html)
        self.assertNotIn('name="card_income_enabled"', html)
        self.assertIn('无需单独开启', html)
        self.assertEqual(self.client.post(path + '/config', data={
            'csrf': self.csrf, 'diamonds_per_usd': 1250,
        }).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT recruiting, diamonds_per_usd FROM host_settlement_config').fetchone(),
                             (0, 1250))
            self.assertNotIn('card_income_enabled',
                             {column[1] for column in db.execute('PRAGMA table_info(host_settlement_config)')})

    def test_old_config_form_cannot_change_legacy_card_setting(self):
        with sqlite3.connect(self.path) as db:
            db.execute('ALTER TABLE host_settlement_config ADD COLUMN card_income_enabled BOOLEAN DEFAULT FALSE')
        self.assertEqual(self.client.post('/admin/host-settlement/config', data={
            'csrf': self.csrf, 'card_income_enabled': 'true',
        }).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT card_income_enabled FROM host_settlement_config').fetchone(), (0,))

    def test_share_configuration_is_independent_and_requires_confirmation(self):
        path = '/admin/host-settlement'
        endpoint = path + '/shares'
        html = self.client.get(path).text
        self.assertIn('通话分成', html)
        self.assertIn('礼物分成', html)
        self.assertIn('渠道净收入系数', html)
        self.assertIn('value="100.00"', html)
        self.assertEqual(html.count('value="50.00"'), 2)
        fields = {'csrf': self.csrf, 'call_share_percent': '32.75', 'gift_share_percent': '0', 'net_revenue_percent': '85'}
        self.assertEqual(self.client.post(endpoint, data=fields).status_code, 422)
        fields['confirmed'] = 'true'
        for field in ('gift_share_percent', 'net_revenue_percent'):
            for invalid in ('-1', '100.01', '0.001', 'NaN', '2e1', ''):
                with self.subTest(field=field, invalid=invalid):
                    self.assertEqual(self.client.post(endpoint, data={**fields, field: invalid}).status_code, 422)
        self.assertEqual(self.client.post(endpoint, data={**fields, 'csrf': 'incorrect'}).status_code, 403)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT call_share_bps, gift_share_bps, net_revenue_bps '
                                        'FROM host_settlement_config').fetchone(), (5000, 5000, 10000))

        self.assertEqual(self.client.post(endpoint, data=fields).status_code, 303)
        html = self.client.get(path).text
        self.assertIn('value="32.75"', html)
        self.assertIn('value="0.00"', html)
        self.assertIn('value="85.00"', html)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT recruiting, diamonds_per_usd, call_share_bps, gift_share_bps, '
                                        'net_revenue_bps FROM host_settlement_config').fetchone(), (1, 1000, 3275, 0, 8500))
            self.assertEqual(db.execute('SELECT share_bps, net_revenue_bps, usd_micros FROM host_earnings').fetchone(),
                             (5000, 10000, 50000))

    def test_agreement_editor_previews_then_replaces_publication_without_touching_settlement(self):
        portal = '/admin/host-settlement'
        endpoint = portal + '/agreement'
        self.assertIn('编辑与发布协议', self.client.get(portal).text)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO host_agreement_acceptances VALUES (12, 1234, 'v1', 'digest-v1', '2026-04-01')")
            db.execute('UPDATE host_settlement_config SET call_share_bps = 4500, gift_share_bps = 6000')
        editor = self.client.get(endpoint)
        self.assertEqual(editor.headers['Cache-Control'], 'no-store')
        self.assertIn('Test agreement', editor.text)
        self.assertNotIn('发布此草稿', editor.text)
        draft_form = {'csrf': self.csrf, 'body': 'Draft A'}
        self.assertEqual(self.client.post(endpoint + '/draft', data={**draft_form, 'csrf': 'wrong'}).status_code, 403)
        for invalid in ('  \n ', '\x00', '中' * 33_334):
            self.assertEqual(self.client.post(endpoint + '/draft', data={**draft_form, 'body': invalid}).status_code, 422)
        saved = self.client.post(endpoint + '/draft', data=draft_form)
        self.assertEqual((saved.status_code, saved.headers['location']), (303, endpoint + '#draft-preview'))
        first_digest = hashlib.sha256(b'Draft A').hexdigest()
        self.assertIn(first_digest, self.client.get(endpoint).text)
        second = 'Draft B\n</textarea><script>alert(1)</script>'
        self.assertEqual(self.client.post(endpoint + '/draft', data={**draft_form, 'body': second.replace('\n', '\r\n')}).status_code, 303)
        preview = self.client.get(endpoint).text
        self.assertIn('已保存的草稿预览', preview)
        self.assertIn('Draft B\n&lt;/textarea&gt;&lt;script&gt;', preview)
        self.assertNotIn('<script>alert(1)</script>', preview)
        publish_form = {'csrf': self.csrf, 'draft_digest': first_digest}
        self.assertEqual(self.client.post(endpoint + '/publish', data=publish_form).status_code, 409)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT version, body FROM host_agreements').fetchall(), [('v1', 'Test agreement')])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM host_agreement_acceptances').fetchone(), (1,))

        digest = hashlib.sha256(second.encode()).hexdigest()
        publish_form['draft_digest'] = digest
        self.assertEqual(self.client.post(endpoint + '/publish', data={**publish_form, 'csrf': 'wrong'}).status_code, 403)
        self.assertEqual(self.client.post(endpoint + '/publish', data=publish_form).status_code, 303)
        self.assertEqual(self.client.post(endpoint + '/publish', data=publish_form).status_code, 409)
        self.assertIn('查看已发布 host-v2', self.client.get(endpoint).text)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT version, body, sha256 FROM host_agreements').fetchall(), [('v1', 'Test agreement', 'digest-v1'), ('host-v2', second, digest)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM host_agreement_acceptances').fetchone(), (1,))
            self.assertEqual(db.execute('SELECT agreement_version, agreement_draft, recruiting, diamonds_per_usd, '
                                        'call_share_bps, gift_share_bps FROM host_settlement_config').fetchone(),
                             ('host-v2', None, 1, 1000, 4500, 6000))
            self.assertEqual(db.execute('SELECT status FROM host_applications').fetchone(), ('approved',))
            self.assertEqual(db.execute('SELECT usd_micros FROM host_earnings WHERE id=1').fetchone(), (50000,))

    def test_first_agreement_starts_at_v1_without_opening_recruitment(self):
        endpoint = '/admin/host-settlement/agreement'
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE host_settlement_config SET recruiting = FALSE, agreement_version = NULL')
            db.execute('DELETE FROM host_agreements')
        self.assertIn('尚未发布', self.client.get(endpoint).text)
        body = 'First host agreement'
        self.assertEqual(self.client.post(endpoint + '/draft', data={'csrf': self.csrf, 'body': body}).status_code, 303)
        digest = hashlib.sha256(body.encode()).hexdigest()
        self.assertEqual(self.client.post(endpoint + '/publish', data={
            'csrf': self.csrf, 'draft_digest': digest,
        }).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT agreement_version, recruiting FROM host_settlement_config').fetchone(), ('host-v1', 0))

    def test_earnings_tab_preserves_search_on_pagination_and_renders_reversal(self):
        path = '/admin/host-settlement'
        earnings = path + '?tab=earnings&search=1234'
        with sqlite3.connect(self.path) as db:
            db.execute('UPDATE host_settlement_config SET net_revenue_bps = 7000')
            db.execute('UPDATE host_earnings SET share_bps = 2750, net_revenue_bps = 8500, usd_micros = 23375')
        html = self.client.get(earnings).text
        self.assertIn('aria-current="page">收入与退款冲正', html)
        self.assertIn('gift:1', html)
        self.assertIn('入账比例 27.50%', html)
        self.assertIn('渠道净收入系数 85.00%', html)
        self.assertIn('登记冲正', html)

        response = self.client.post(path + '/earnings/1/reverse', data={
            'csrf': self.csrf, 'refund_reference': 'REFUND-001',
        })
        self.assertEqual(response.status_code, 303)
        html = self.client.get(earnings).text
        self.assertIn('已冲正', html)
        self.assertIn('REFUND-001', html)
        self.assertIn('-23375', html)
        self.assertNotIn('登记冲正</button>', html)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT share_bps, net_revenue_bps, usd_micros '
                                        'FROM host_earnings WHERE reversal_of = 1').fetchone(), (2750, 8500, -23375))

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
            db.execute("INSERT INTO host_agreements (version, sha256) VALUES ('host-v2', 'digest-v2')")
            db.execute("UPDATE host_settlement_config SET agreement_version = 'host-v2'")
        self.assertEqual(self.client.post(path, data=data).status_code, 409)  # Signing v1 does not authorize v2.
        self.assertIn('等待主播在网页签署 host-v2', self.client.get(portal).text)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO host_agreement_acceptances VALUES (12, 1234, 'host-v2', 'digest-v2', '2026-04-02')")
            db.execute("UPDATE host_applications SET paypal_agreement_version = 'host-v2'")
        page = self.client.get(portal).text
        self.assertIn('开通付费接单', page)
        self.assertIn('2026-04-02 08:00:00 (UTC+8)', page)
        self.assertEqual(self.client.post(path, data=data | {'verified': 'false'}).status_code, 409)
        self.assertEqual(self.client.post(path, data=data | {'paypal_email': 'stale@example.org'}).status_code, 409)
        self.assertEqual(self.client.post(path, data=data).status_code, 303)
        self.assertEqual(self.client.post(path, data=data).status_code, 303)
        with sqlite3.connect(self.path) as db:
            users = db.execute('SELECT user_id, nickname, avatar, is_anchor, is_real, balance, follow_count FROM app_users ORDER BY id').fetchall()
            self.assertEqual(users, [(1234, 'Original User', 'uploads/original-avatar.jpg', 1, 1, 500, 3)])
            self.assertEqual(db.execute('SELECT status, reviewed_by, user_id, host_account_id, host_user_id '
                                        'FROM host_applications').fetchone(), ('active', 'test-admin', 1234, None, None))

    def test_activation_waits_for_unfinished_realtime_calls(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO host_agreement_acceptances VALUES (12, 1234, 'v1', 'digest-v1', '2026-04-02')")
            db.execute("UPDATE host_applications SET paypal_agreement_version = 'v1'")
            db.execute("UPDATE app_users SET call_price = 6500 WHERE id = 12")
            db.execute("INSERT INTO realtime_call_billing VALUES ('waiting', 1234, 42, FALSE, FALSE)")
        path = '/admin/host-settlement/applications/12'
        data = {'action': 'activate', 'csrf': self.csrf, 'paypal_email': 'paypal@example.org', 'verified': 'true'}
        self.assertEqual(self.client.post(path, data=data).status_code, 409)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT is_anchor FROM app_users WHERE id = 12').fetchone(), (0,))
            self.assertEqual(db.execute('SELECT status FROM host_applications').fetchone(), ('approved',))
            db.execute("UPDATE realtime_call_billing SET finished = TRUE WHERE session_id = 'waiting'")
        self.assertEqual(self.client.post(path, data=data).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT id, user_id, is_anchor, call_price FROM app_users').fetchall(),
                             [(12, 1234, 1, 6500)])

    def test_reject_persists_reason_and_notifies_the_applicant_once(self):
        base = '/admin/host-settlement'
        endpoint = base + '/applications/12'
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE app_users SET language_code = 'zh-CN'")
            db.execute("UPDATE host_applications SET status = 'pending', paypal_agreement_version = 'v1'")
        page = self.client.get(base).text
        self.assertIn('拒绝原因（选填）', page)  # Also available for an outdated application.
        self.assertIn('maxlength="500"', page)
        data = {'action': 'reject', 'csrf': self.csrf}
        for value in ('过' * 501, 'bad\x00value'):
            self.assertEqual(self.client.post(endpoint, data=data | {'rejection_reason': value}).status_code, 422)
        reason = '请补充资料。\n<示例>'
        data['rejection_reason'] = '  请补充资料。\r\n<示例>  '
        self.assertEqual(self.client.post(endpoint, data=data).status_code, 303)
        self.assertEqual(self.client.post(endpoint, data=data).status_code, 409)
        page = self.client.get(base).text
        self.assertIn('请补充资料。\n&lt;示例&gt;', page)
        self.assertNotIn('name="rejection_reason"', page)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT status, rejection_reason FROM host_applications').fetchone(),
                             ('rejected', reason))
            self.assertEqual(db.execute('SELECT sender_id, receiver_id, msg_type, content, replay_on_reconnect, '
                                        'is_delivered FROM chat_messages').fetchall(), [
                (999999, 1234, 'text', f'你的主播申请未通过。\n\n拒绝原因：{reason}', 1, 0),
            ])

    def test_reject_without_reason_still_notifies_the_applicant(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE host_applications SET status = 'pending'")
        self.assertEqual(self.client.post('/admin/host-settlement/applications/12', data={
            'action': 'reject', 'csrf': self.csrf, 'rejection_reason': '  ',
        }).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT status, rejection_reason FROM host_applications').fetchone(),
                             ('rejected', None))
            receiver, content = db.execute('SELECT receiver_id, content FROM chat_messages').fetchone()
            self.assertEqual(receiver, 1234)
            self.assertIn('Your host application was not approved.', content)
            self.assertNotIn('Reason:', content)

    def test_one_step_approval_provisions_and_notifies_original_account_once(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE app_users SET language_code = 'zh-CN'")
            db.execute("UPDATE host_applications SET status = 'pending', paypal_agreement_version = 'v1'")
            db.execute("INSERT INTO host_agreement_acceptances VALUES (12, 1234, 'v1', 'digest-v1', '2026-04-02')")
        base = '/admin/host-settlement'
        path = base + '/applications/12'
        fields = {'action': 'approve', 'csrf': self.csrf, 'paypal_email': 'paypal@example.org', 'verified': 'true'}
        self.assertIn('通过并开通', self.client.get(base).text)
        self.assertEqual(self.client.post(path, data=fields | {'verified': 'false'}).status_code, 409)
        self.assertEqual(self.client.post(path, data=fields | {'paypal_email': 'stale@example.org'}).status_code, 409)
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO host_agreements (version, sha256) VALUES ('host-v2', 'digest-v2')")
            db.execute("UPDATE host_settlement_config SET agreement_version = 'host-v2'")
        self.assertEqual(self.client.post(path, data=fields).status_code, 409)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT status FROM host_applications').fetchall(), [('pending',)])
            self.assertEqual(db.execute('SELECT COUNT(*) FROM app_users').fetchone(), (1,))
            self.assertEqual(db.execute('SELECT COUNT(*) FROM chat_messages').fetchone(), (0,))
            db.execute("INSERT INTO host_agreement_acceptances VALUES (12, 1234, 'host-v2', 'digest-v2', '2026-04-03')")
            db.execute("UPDATE host_applications SET paypal_agreement_version = 'host-v2'")
        for _ in range(2):
            self.assertEqual(self.client.post(path, data=fields).status_code, 303)
        with sqlite3.connect(self.path) as db:
            state = db.execute('SELECT a.status, h.is_anchor, h.is_real FROM host_applications a '
                               'JOIN app_users h ON a.account_id=h.id AND a.user_id=h.user_id ').fetchall()
            self.assertEqual(state, [('active', 1, 1)])
            messages = db.execute('SELECT sender_id, receiver_id, content, replay_on_reconnect, refresh_assets_on_delivery '
                                  'FROM chat_messages').fetchall()
            self.assertEqual(len(messages), 1)
            sender, receiver, content, replay, refresh = messages[0]
            self.assertEqual((sender, receiver, replay, refresh), (999999, 1234, 1, 0))
            self.assertIn('用户 ID 不变', content)
            self.assertEqual(db.execute('SELECT id, user_id FROM app_users').fetchall(), [(12, 1234)])

    def test_initial_approval_does_not_create_a_host(self):
        with sqlite3.connect(self.path) as db:
            db.execute("UPDATE host_applications SET status = 'pending'")
        path = '/admin/host-settlement/applications/12'
        self.assertEqual(self.client.post(path, data={'action': 'approve', 'csrf': self.csrf}).status_code, 303)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT COUNT(*) FROM app_users').fetchone(), (1,))
            self.assertEqual(db.execute('SELECT status, host_account_id, host_user_id FROM host_applications').fetchone(),
                             ('approved', None, None))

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
            db.execute("INSERT INTO host_earnings VALUES (2, 12, 'gift:2', 'gift', 1200, 1000, 600000, '2026-05-02', NULL, NULL, 5000, 10000)")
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

    def test_linked_host_final_statement_does_not_use_original_user_ledger(self):
        with sqlite3.connect(self.path) as db:
            db.execute("INSERT INTO app_users (id,user_id,nickname,is_review,is_anchor,is_real) VALUES (45,100000045,'Independent',0,1,1)")
            db.execute("UPDATE host_applications SET host_account_id=45,host_user_id=100000045,status='exiting',exit_requested_at='2026-05-09'")
            db.execute("INSERT INTO host_earnings VALUES (2,45,'gift:2','gift',8000,1000,4000000,'2026-05-09',NULL,NULL,5000,10000)")
        response = self.client.post('/admin/host-settlement/applications/12/exit',
                                    data={'action':'finalize','csrf':self.csrf,'confirmed':'true'})
        self.assertEqual(response.status_code, 303, response.text)
        with sqlite3.connect(self.path) as db:
            self.assertEqual(db.execute('SELECT account_id, gross_cents FROM host_payouts WHERE is_final').fetchall(), [(45,400)])
            self.assertEqual(db.execute('SELECT is_anchor FROM app_users ORDER BY id').fetchall(), [(0,),(1,)])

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


@unittest.skipUnless(os.getenv('CHATSTAR_TEST_POSTGRES_DSN'), 'requires a dedicated PostgreSQL test database')
class HostSettlementPostgresTest(unittest.IsolatedAsyncioTestCase):
    async def test_linked_host_pause_waits_for_billing_wallet_lock(self):
        dsn = os.environ['CHATSTAR_TEST_POSTGRES_DSN'].replace('postgresql://', 'postgresql+asyncpg://', 1)
        schema = 'host_settlement_test_' + uuid4().hex
        engine = create_async_engine(dsn, connect_args={'server_settings': {'search_path': schema}})
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine)

        async def drop_schema():
            async with engine.begin() as db:
                await db.execute(text(f'DROP SCHEMA IF EXISTS {schema} CASCADE'))

        self.addAsyncCleanup(drop_schema)
        async with engine.begin() as db:
            for statement in (
                f'CREATE SCHEMA {schema}',
                'CREATE TABLE app_users (id INT PRIMARY KEY, user_id INT, is_anchor BOOL, is_review BOOL, language_code TEXT)',
                '''CREATE TABLE host_applications (account_id INT PRIMARY KEY, user_id INT, host_account_id INT,
                     host_user_id INT, status TEXT, updated_at TIMESTAMP, reviewed_by TEXT, rejection_reason TEXT)''',
                'INSERT INTO app_users VALUES (12, 1234, FALSE, FALSE, NULL), (45, 100000045, TRUE, FALSE, NULL)',
                "INSERT INTO host_applications VALUES (12, 1234, 45, 100000045, 'active', NULL, NULL, NULL)",
            ):
                await db.execute(text(statement))

        request = Request({'type': 'http', 'headers': [(b'cookie', b'admin_token=test')]})
        status = text('SELECT status FROM host_applications WHERE account_id = 12')
        async with sessions() as billing, sessions() as admin:
            billing_pid = await billing.scalar(text('SELECT pg_backend_pid()'))
            admin_pid = await admin.scalar(text('SELECT pg_backend_pid()'))
            await billing.execute(text('SELECT id FROM app_users WHERE user_id = 100000045 FOR UPDATE'))
            pause = asyncio.create_task(review(12, request, 'test-admin', admin, csrf_token(request), 'pause'))
            try:
                # Inspect the actual lock wait instead of assuming a slow pause is blocked.
                async with asyncio.timeout(5):
                    while not pause.done():
                        blockers = await billing.scalar(text('SELECT pg_blocking_pids(:pid)'), {'pid': admin_pid})
                        if billing_pid in blockers:
                            break
                        await asyncio.sleep(0.01)
                self.assertFalse(pause.done(), 'pause committed while billing still held the host row')
                self.assertEqual(await billing.scalar(status), 'active')
                await billing.commit()
                self.assertEqual((await asyncio.wait_for(pause, 5)).status_code, 303)
                self.assertEqual(await billing.scalar(status), 'paused')
            finally:
                if not pause.done():
                    pause.cancel()
                await asyncio.gather(pause, return_exceptions=True)
