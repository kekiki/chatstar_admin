import os
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi import Depends, FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import Base, get_db
    from models import AppList, AppUser, UserFeedback
    from routers.auth import require_login
    from routers.user_feedback import router


URL = '/admin/user-feedback'
DANGER = '<script>alert("hello")</script>'


class UserFeedbackTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.engine = create_async_engine(f'sqlite+aiosqlite:///{Path(directory.name) / "feedback.sqlite"}')
        self.addAsyncCleanup(self.engine.dispose)
        self.sessions = async_sessionmaker(self.engine)
        async with self.engine.begin() as conn:
            await conn.run_sync(lambda db: Base.metadata.create_all(db, tables=[
                AppList.__table__, AppUser.__table__, UserFeedback.__table__,
            ]))
        async with self.sessions.begin() as db:
            db.add_all([
                UserFeedback(id=1, account_id=1, user_id=42, submission_id=uuid4().hex,
                             category='technical', content=f'Broken screen!\n{DANGER}', package_name='com.example.app',
                             app_version='1.2.3', is_anchor=False, created_at=datetime(2026, 12, 20, 8)),
                UserFeedback(id=2, account_id=2, user_id=43, submission_id=uuid4().hex,
                             category='payment', content='Earnings question', is_anchor=True,
                             created_at=datetime(2026, 12, 21), resolved_at=datetime(2026, 12, 22), resolved_by='prior'),
            ])

        async def db_override():
            async with self.sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router, dependencies=[Depends(require_login)])
        app.dependency_overrides[get_db] = db_override
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://admin.test')
        self.addAsyncCleanup(self.client.aclose)

    def login(self, admin='test-admin'):
        self.client.cookies.set('admin_token', create_access_token({'sub': admin}))

    async def test_inbox_is_authenticated_and_filters_without_breaking_on_blank_fields(self):
        assert (await self.client.get(URL)).status_code == 302
        assert (await self.client.get(f'{URL}/1')).status_code == 302
        assert (await self.client.post(f'{URL}/1/status', data={'status': 'resolved'})).status_code == 302
        self.login()
        result = await self.client.get(URL, params={'status': 'pending', 'category': '', 'user_id': ''})
        assert result.status_code == 200
        for text in ('用户反馈', '1 条待处理', 'Broken screen!', '2026-12-20 16:00:00'):
            assert text in result.text
        assert 'Earnings question' not in result.text
        result = await self.client.get(URL, params={'status': 'resolved', 'category': 'payment', 'user_id': 43})
        assert 'Earnings question' in result.text and 'Broken screen!' not in result.text
        result = await self.client.get(URL, params={'status': 'all', 'user_id': 99})
        assert '没有符合条件的反馈' in result.text
        assert (await self.client.get(URL, params={'category': 'invalid'})).status_code == 422
        assert (await self.client.get(f'{URL}/99')).status_code == 404

    async def test_detail_escapes_submitted_markup_and_tracks_status_without_sending_messages(self):
        self.login()
        detail = await self.client.get(f'{URL}/1')
        assert '1.2.3' in detail.text and 'com.example.app' in detail.text
        assert DANGER not in detail.text and '&lt;script&gt;' in detail.text
        assert (await self.client.get(f'{URL}/1/status')).status_code == 405
        resolved = await self.client.post(f'{URL}/1/status', data={'status': 'resolved'})
        assert resolved.status_code == 303 and resolved.headers['Location'] == f'{URL}/1'
        self.login('second-admin')
        await self.client.post(f'{URL}/1/status', data={'status': 'resolved'})
        async with self.sessions() as db:
            row = await db.get(UserFeedback, 1)
            assert row.resolved_at is not None and row.resolved_by == 'test-admin'
            assert row.content.endswith(DANGER)
        assert 'Broken screen!' not in (await self.client.get(URL)).text
        assert 'Broken screen!' in (await self.client.get(URL, params={'status': 'resolved'})).text
        assert (await self.client.post(f'{URL}/1/status', data={'status': 'pending'})).status_code == 303
        assert 'Broken screen!' in (await self.client.get(URL)).text
        assert (await self.client.post(f'{URL}/1/status', data={'status': 'bad'})).status_code == 422

    async def test_list_pagination_keeps_filters_and_clamps_out_of_range_pages(self):
        self.login()
        async with self.sessions.begin() as db:
            db.add_all(UserFeedback(account_id=1, user_id=42, submission_id=uuid4().hex,
                                    category='technical', content=f'Feedback row {i}', is_anchor=False,
                                    created_at=datetime(2026, 12, 21)) for i in range(31))
        filters = {'status': 'pending', 'category': 'technical', 'user_id': '42'}
        first = await self.client.get(URL, params=filters)
        assert '共 32 条' in first.text and 'Feedback row 30' in first.text and 'Broken screen!' not in first.text
        assert 'category=technical&amp;user_id=42&amp;page=2' in first.text
        last = await self.client.get(URL, params={**filters, 'page': '999'})
        assert '第 2 / 2 页' in last.text and 'Broken screen!' in last.text
