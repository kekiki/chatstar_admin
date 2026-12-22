import os
import re
import unittest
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
    from models import AppUser, BlackWhiteUser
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
            'total': 2, 'page': 1, 'total_pages': 1,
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
    async def test_review_and_linked_host_columns(self):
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
                        last_app_version='2.1.0', last_app_build_number='210', last_app_version_reported_at=1700000000),
                AppUser(id=2, user_id=1002, is_review=False, created_time=3, agent='ChatStar,1.1.0,110'),
                AppUser(id=3, user_id=1003, created_time=2),  # Stale applicant ID.
                AppUser(id=4, user_id=1004, created_time=1),  # Linked host no longer exists.
                AppUser(id=5, user_id=1005, created_time=0),  # No application.
                AppUser(id=11, user_id=9001, is_anchor=True),
                AppUser(id=12, user_id=9002, is_anchor=True),
            ])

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
        self.assertIn('>关联主播ID</th>', response.text)
        self.assertEqual(re.findall(r'<td class="linked-host-id">([^<]*)</td>', response.text), ['9001', '', '', '', ''])
        self.assertEqual(re.findall(r'<td class="small-cell review-status">\s*<span[^>]*>([是否])</span>', response.text),
                         ['是', '否', '否', '否', '否'])
        versions = re.findall(r'<td class="app-version">\s*(.*?)\s*</td>', response.text, re.DOTALL)
        self.assertEqual(versions[:3], ['2.1.0 (210)', '1.1.0 <span class="text-muted">（注册版本）</span>',
                                        '<span class="text-muted">未上报</span>'])
        self.assertEqual(re.findall(r'<td class="app-version-reported-at">([^<]*)</td>', response.text),
                         ['2023-11-15 06:13:20', '-', '-', '-', '-'])
