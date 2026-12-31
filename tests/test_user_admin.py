import os
import re
import unittest
from html import unescape
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient
from passlib.context import CryptContext
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine


# Tests override the database dependency, so no configured database is needed.
with patch.dict(os.environ, {
    "ENV_MODE": "test",
    "DATABASE_URL": "postgresql://test:test@localhost/test",
    "SECRET_KEY": "test-key",
    **{f"R2_{name}": "test" for name in (
        "ACCESS_KEY", "SECRET_KEY", "ACCOUNT_ID", "BUCKET_NAME", "ENDPOINT", "PUBLIC_DOMAIN"
    )},
}):
    from auth import create_access_token
    from database import Base
    from models import AppList, AppUser, BlackWhiteUser, Transaction
    from models.transaction import (
        ASSET_CALL_CARD, ASSET_DIAMOND, TRANSACTION_CALL, TRANSACTION_CHAT, TRANSACTION_GIFT,
        TRANSACTION_MATCH, TRANSACTION_PURCHASE, TRANSACTION_REFUND,
    )
    from routers.anchor import router as anchor_router
    from routers.user import get_db, router


class AdminUserRoutesTest(unittest.TestCase):
    def setUp(self):
        self.user = AppUser(
            user_id=123, avatar="https://example.com/avatar.jpg", nickname="Example", country="US"
        )
        self.db = AsyncMock(spec=AsyncSession)
        self.db.execute.return_value = Mock()
        self.db.execute.return_value.scalar_one_or_none.side_effect = [self.user, None]

        app = FastAPI()
        app.include_router(router)
        app.include_router(anchor_router)
        app.dependency_overrides[get_db] = lambda: self.db

        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.client.cookies.set("admin_token", create_access_token({"sub": "test-admin"}))

    def test_setting_review_status_preserves_unsent_profile_fields(self):
        response = self.client.put("/admin/api/update_user", json={
            "user_id": self.user.user_id, "account_status": "0"
        })

        self.assertEqual(response.json()["code"], 200)
        self.assertEqual(self.user.avatar, "https://example.com/avatar.jpg")
        self.assertEqual(self.user.nickname, "Example")
        self.assertEqual(self.user.country, "US")
        entry = self.db.add.call_args.args[0]
        self.assertIsInstance(entry, BlackWhiteUser)
        self.assertEqual((entry.user_id, entry.status), (self.user.user_id, 0))
        self.db.commit.assert_awaited_once()

    def test_explicit_profile_updates_still_work(self):
        response = self.client.put("/admin/api/update_user", json={
            "user_id": self.user.user_id, "avatar": "", "nickname": "New nickname", "country": "CA"
        })

        self.assertEqual(response.json()["code"], 200)
        self.assertEqual((self.user.avatar, self.user.nickname, self.user.country), ("", "New nickname", "CA"))

    def test_user_list_shows_login_methods_without_exposing_credentials(self):
        for fields, expected in (
            ({"device_id": "device-1"}, {"游客登录"}),
            ({"google_id": "google-account-id", "device_id": "device-1"}, {"Google 登录"}),
            ({"device_id": "device-1", "password": "private-hash"}, {"游客登录", "密码登录"}),
            ({"google_id": "google-account-id", "password": "private-hash"}, {"Google 登录", "密码登录"}),
            ({}, {"未记录"}),
        ):
            with self.subTest(expected=expected):
                users_result = Mock()
                users_result.scalars.return_value.all.return_value = [AppUser(user_id=123, **fields)]
                empty_result = Mock()
                empty_result.scalars.return_value.all.return_value = []
                empty_result.all.return_value = []
                count_result = Mock()
                count_result.scalar_one.return_value = 1
                self.db.execute.side_effect = [empty_result, count_result, users_result] + [empty_result] * 3

                response = self.client.get("/admin/user")

                self.assertEqual(response.status_code, 200)
                self.assertIn(">登录方式</th>", response.text)
                cell = response.text.split('<td class="login-methods">', 1)[1].split("</td>", 1)[0]
                labels = {label for label in ("游客登录", "Google 登录", "密码登录", "未记录") if label in cell}
                self.assertEqual(labels, expected)
                self.assertNotIn("private-hash", response.text)
                self.assertNotIn("google-account-id", response.text)

    def test_user_and_anchor_lists_show_status_for_current_page(self):
        page_data = {
            'list': [AppUser(id=1, user_id=123), AppUser(id=2, user_id=456)],
            'total': 2, 'page': 1, 'total_pages': 1, 'page_size': 10,
        }
        empty = Mock()
        empty.all.return_value = empty.scalars.return_value.all.return_value = []
        self.db.execute.return_value = empty

        for kind, status in (('user', ('在线', 'success')), ('anchor', ('直播中', 'info'))):
            with (
                self.subTest(kind=kind),
                patch(f'routers.{kind}.paginate_query', return_value=page_data),
                patch(f'routers.{kind}.get_online_statuses', return_value={123: status}) as lookup,
            ):
                response = self.client.get(f'/admin/{kind}')
                lookup.assert_awaited_once_with([123, 456])
                self.assertEqual(response.status_code, 200)
                self.assertIn('>在线状态</th>', response.text)
                self.assertIn(f'text-bg-{status[1]}">{status[0]}</span>', response.text)
                self.assertIn('>未知</span>', response.text)

    def test_changed_password_is_accepted_by_app_api_hash_config(self):
        # Keep this in sync with chatstar_api/app/security/jwt.py.
        app_passwords = CryptContext(schemes=["pbkdf2_sha256", "bcrypt", "sha256_crypt"], deprecated="auto")
        self.user.password = app_passwords.hash("old password")
        new_password = "新密码 Test!"

        response = self.client.put("/admin/api/change_password", json={
            "user_id": self.user.user_id, "new_password": new_password
        })

        self.assertEqual(response.json()["code"], 200)
        self.assertEqual(app_passwords.identify(self.user.password), "pbkdf2_sha256")
        self.assertTrue(app_passwords.verify(new_password, self.user.password))
        self.assertFalse(app_passwords.verify("old password", self.user.password))
        self.db.commit.assert_awaited_once()

    def test_empty_password_is_rejected(self):
        response = self.client.put("/admin/api/change_password", json={
            "user_id": self.user.user_id, "new_password": ""
        })

        self.assertEqual(response.status_code, 422)
        self.db.commit.assert_not_awaited()


class AdminUserListTest(unittest.IsolatedAsyncioTestCase):
    async def test_review_linked_host_and_remaining_card_columns(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text('''CREATE TABLE host_applications (
                account_id INTEGER PRIMARY KEY, user_id INTEGER, host_account_id INTEGER, host_user_id INTEGER
            )'''))
            await conn.execute(text('''INSERT INTO host_applications VALUES
                (1, 1001, 11, 9001), (2, 1002, NULL, NULL), (3, 1999, 12, 9002), (4, 1004, 13, 9003)
            '''))
        async with sessions.begin() as db:
            db.add_all([
                AppUser(id=1, user_id=1001, is_review=True, created_time=4, agent='ChatStar,1.0.0,100',
                        call_card_num=7, match_card_num=3,
                        last_app_version='2.1.0', last_app_build_number='210', last_app_version_reported_at=1700000000),
                AppUser(id=2, user_id=1002, is_review=False, created_time=3, agent='ChatStar,1.1.0,110',
                        call_card_num=0, match_card_num=5),
                AppUser(id=3, user_id=1003, created_time=2),  # Stale applicant ID.
                AppUser(id=4, user_id=1004, created_time=1),  # Linked host no longer exists.
                AppUser(id=5, user_id=1005, created_time=0),  # No application.
                AppUser(id=11, user_id=9001, is_anchor=True),
                AppUser(id=12, user_id=9002, is_anchor=True),
            ])
            await db.flush()
            await db.execute(text('UPDATE app_users SET call_card_num = NULL, match_card_num = NULL WHERE id = 3'))

        async def db_override():
            async with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = db_override
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver') as client:
            client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))
            response = await client.get('/admin/user')

        self.assertEqual(response.status_code, 200)
        self.assertIn('>是否审核</th>', response.text)
        self.assertNotIn('>关联主播ID</th>', response.text)
        self.assertIn('>剩余通话卡</th>', response.text)
        self.assertIn('>剩余匹配卡</th>', response.text)
        self.assertEqual(re.findall(r'<td class="small-cell call-card-count">(\d+)</td>', response.text),
                         ['7', '0', '0', '0', '0'])
        self.assertEqual(re.findall(r'<td class="small-cell match-card-count">(\d+)</td>', response.text),
                         ['3', '5', '0', '0', '0'])
        self.assertNotIn('linked-host-id', response.text)
        self.assertEqual(re.findall(r'<td class="small-cell review-status">\s*<span[^>]*>([是否])</span>', response.text),
                         ['是', '否', '否', '否', '否'])
        versions = re.findall(r'<td class="app-version">\s*(.*?)\s*</td>', response.text, re.DOTALL)
        self.assertEqual(versions[:3], ['2.1.0 (210)', '1.1.0 <span class="text-muted">（注册版本）</span>',
                                        '<span class="text-muted">未上报</span>'])
        self.assertEqual(re.findall(r'<td class="app-version-reported-at">([^<]*)</td>', response.text),
                         ['2023-11-15 06:13:20', '-', '-', '-', '-'])


class AdminAnchorListTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        sessions = async_sessionmaker(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text('''CREATE TABLE host_earnings (
                account_id INTEGER, usd_micros BIGINT, recognized_at TIMESTAMP
            )'''))
            await conn.execute(text('''INSERT INTO host_earnings VALUES
                (3, 1550000, '2026-05-02'), (3, -250001, '2026-05-03'), (3, 9000000, NULL),
                (2, 150000, '2026-05-03'), (2, -150000, '2026-05-04'), (9003, 700000000, '2026-05-04')
            '''))
        users = [
            AppUser(id=3, user_id=9003, nickname='A&B Real New', is_anchor=True, is_real=True, created_time=3, balance=5555,
                    package_name='com.chatstar.main', last_login_time=1700000000,
                    last_app_version='2.1.0', last_app_build_number='210'),
            AppUser(id=2, user_id=9002, nickname='A&B Real Old', is_anchor=True, is_real=True, created_time=3),
            AppUser(id=4, user_id=9004, nickname='Other Real', is_anchor=True, is_real=True, created_time=2),
            AppUser(id=1, user_id=9001, nickname='A&B AI', is_anchor=True, is_real=False, created_time=1),
            AppUser(id=5, user_id=9005, nickname='A&B Ordinary', is_anchor=False, is_real=True, created_time=4),
            AppUser(id=6, user_id=9006, nickname='A&B Other Ordinary', is_anchor=False, is_real=False, created_time=4),
        ]
        transactions = [
            (9003, 3600, ASSET_DIAMOND, TRANSACTION_CALL),
            (9003, 600, ASSET_DIAMOND, TRANSACTION_MATCH),
            (9003, 500, ASSET_DIAMOND, TRANSACTION_CHAT),
            (9003, 800, ASSET_DIAMOND, TRANSACTION_GIFT),
            (9003, -100, ASSET_DIAMOND, TRANSACTION_GIFT),
            (9003, -200, ASSET_DIAMOND, TRANSACTION_REFUND),
            (9003, 900, ASSET_DIAMOND, TRANSACTION_PURCHASE),
            (9003, 1000, ASSET_CALL_CARD, TRANSACTION_CALL),
            (9004, 300, ASSET_DIAMOND, TRANSACTION_CHAT),  # Real host without confirmed USD earnings.
            (9001, 1200, ASSET_DIAMOND, TRANSACTION_GIFT),
            (9001, 600, ASSET_DIAMOND, TRANSACTION_CALL),
            (9001, 200, ASSET_DIAMOND, TRANSACTION_MATCH),
            (9001, 100, ASSET_DIAMOND, TRANSACTION_CHAT),
            (9001, -100, ASSET_DIAMOND, TRANSACTION_REFUND),
            (9001, 900, ASSET_DIAMOND, TRANSACTION_PURCHASE),
            (9001, 1000, ASSET_CALL_CARD, TRANSACTION_CALL),
            (9005, 5000, ASSET_DIAMOND, TRANSACTION_GIFT),
        ]
        async with sessions.begin() as db:
            db.add(AppList(app_name='ChatStar', package_name='com.chatstar.main'))
            db.add_all(users)
            db.add_all(Transaction(user_id=uid, amount=amount, asset_type=asset, transaction_type=kind)
                       for uid, amount, asset, kind in transactions)

        async def db_override():
            async with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(anchor_router)
        app.dependency_overrides[get_db] = db_override
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)
        self.client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))
        self.presence = self.enterContext(patch('routers.anchor.get_online_statuses', return_value={}))

    async def test_lists_types_and_keeps_cash_and_diamond_earnings_separate(self):
        response = await self.client.get('/admin/anchor')
        self.assertEqual(response.status_code, 200)
        self.assertIn('>最后登录时间</th>', response.text)
        self.assertIn('>APP</th>', response.text)
        self.assertIn('>版本</th>', response.text)
        self.assertIn('2023-11-15 06:13:20', response.text)
        self.assertIn('ChatStar', response.text)
        self.assertIn('2.1.0 (210)', response.text)
        self.presence.assert_awaited_once_with([9003, 9002, 9004, 9001])
        self.assertIn('<option value="all" selected>', response.text)
        self.assertEqual(re.findall(r'<td class="anchor-type">\s*<span[^>]*>([^<]+)', response.text),
                         ['真人主播', '真人主播', '真人主播', 'AI 主播'])
        self.assertEqual(re.findall(r'<td class="text-end diamond-earnings">([^<]+)', response.text),
                         ['—', '—', '—', '2,100'])
        self.assertEqual(re.findall(r'<td class="text-end usd-earnings">([^<]+)', response.text),
                         ['1.299999', '0.000000', '—', '—'])

    async def test_filters_by_type_and_keyword_and_preserves_them_on_next_page(self):
        first = await self.client.get('/admin/anchor', params={'anchor_type': 'real', 'keyword': 'A&B', 'page_size': 1})
        self.assertEqual(first.status_code, 200)
        self.assertIn('<option value="real" selected>', first.text)
        self.assertIn('共 2 条，第 1 / 2 页', first.text)
        self.assertEqual(re.findall(r'<td>(\d+)</td>', first.text), ['9003'])
        next_url = re.search(r'href="([^"]+)">下一页</a>', first.text).group(1)
        second = await self.client.get(unescape(next_url))
        self.assertEqual(second.status_code, 200)
        self.assertIn('共 2 条，第 2 / 2 页', second.text)
        self.assertEqual(re.findall(r'<td>(\d+)</td>', second.text), ['9002'])
        ai = await self.client.get('/admin/anchor', params={'anchor_type': 'ai'})
        self.assertEqual(ai.status_code, 200)
        self.assertIn('<option value="ai" selected>', ai.text)
        self.assertEqual(re.findall(r'<td>(\d+)</td>', ai.text), ['9001'])

    async def test_empty_and_invalid_filters(self):
        response = await self.client.get('/admin/anchor', params={'anchor_type': 'ai', 'keyword': 'Other'})
        self.assertEqual(response.status_code, 200)
        self.assertIn('暂无符合条件的主播', response.text)
        self.assertNotIn('>下一页</a>', response.text)
        self.presence.assert_awaited_once_with([])
        self.assertEqual((await self.client.get('/admin/anchor?anchor_type=unknown')).status_code, 422)


class AdminRoleChangesTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from routers.host_settlement import csrf_token

        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(text('''CREATE TABLE host_applications (
                account_id INTEGER PRIMARY KEY, user_id INTEGER, host_account_id INTEGER, host_user_id INTEGER
            )'''))
            await conn.execute(text('''CREATE TABLE realtime_call_billing (
                session_id VARCHAR PRIMARY KEY, caller_id INTEGER, callee_id INTEGER, finished BOOLEAN
            )'''))
            await conn.execute(text('INSERT INTO host_applications VALUES (2, 42, 3, 9001)'))
            await conn.execute(text("INSERT INTO realtime_call_billing VALUES ('active', 43, 9001, FALSE)"))
        async with self.sessions.begin() as db:
            db.add_all([
                AppUser(id=1, user_id=41, nickname='Original', balance=197, is_anchor=False, is_real=False),
                AppUser(id=2, user_id=42, is_anchor=False),
                AppUser(id=3, user_id=9001, is_anchor=True, is_real=True),
                AppUser(id=4, user_id=43, is_anchor=False),
                AppUser(id=5, user_id=44, is_anchor=False, is_review=True),
                AppUser(id=6, user_id=9002, is_anchor=True, is_real=True),
            ])

        async def db_override():
            async with self.sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = db_override
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://testserver')
        self.addAsyncCleanup(self.client.aclose)
        token = create_access_token({'sub': 'test-admin'})
        self.client.cookies.set('admin_token', token)
        from types import SimpleNamespace
        self.csrf = csrf_token(SimpleNamespace(cookies={'admin_token': token}))

    async def test_promote_preserves_identity_and_assets_without_managed_settlement(self):
        payload = {'user_id': 41, 'csrf': self.csrf}
        path = '/admin/api/promote_to_anchor'
        self.assertEqual((await self.client.post(path, json=payload | {'csrf': 'invalid'})).status_code, 403)
        response = await self.client.post(path, json=payload)
        self.assertEqual(response.json()['code'], 200, response.text)
        self.assertEqual((await self.client.post(path, json=payload)).status_code, 409)
        async with self.sessions() as db:
            user = await db.get(AppUser, 1)
            self.assertEqual((user.user_id, user.nickname, user.balance, user.is_anchor, user.is_real),
                             (41, 'Original', 197, True, True))
            self.assertEqual(await db.scalar(text('SELECT COUNT(*) FROM host_applications WHERE account_id=1')), 0)

    async def test_promote_blocks_existing_binding_active_call_and_review_accounts(self):
        for uid in (42, 43, 44):
            response = await self.client.post('/admin/api/promote_to_anchor', json={'user_id': uid, 'csrf': self.csrf})
            self.assertEqual(response.status_code, 409, response.text)
        async with self.sessions() as db:
            self.assertEqual(await db.scalar(text('SELECT COUNT(*) FROM app_users WHERE is_anchor=TRUE')), 2)

    async def test_password_action_targets_real_login_account_for_linked_anchor(self):
        for uid, password in ((9001, 'linked-new-password'), (9002, 'direct-new-password')):
            response = await self.client.put('/admin/api/change_password', json={'user_id': uid, 'new_password': password})
            self.assertEqual(response.json()['code'], 200, response.text)
            self.assertNotIn(password, response.text)
        passwords = CryptContext(schemes=['pbkdf2_sha256'])
        async with self.sessions() as db:
            owner, linked_anchor, direct_anchor = [await db.get(AppUser, i) for i in (2, 3, 6)]
            self.assertIsNone(linked_anchor.password)
            self.assertTrue(passwords.verify('linked-new-password', owner.password))
            self.assertTrue(passwords.verify('direct-new-password', direct_anchor.password))
