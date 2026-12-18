import os
import unittest
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import get_db
    from models import AppList, AppReview
    from routers.app_review import router


class AppReviewAdminTest(unittest.IsolatedAsyncioTestCase):
    async def test_deleted_review_stays_absent_after_reloading_list(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        async with engine.begin() as conn:
            await conn.run_sync(AppList.__table__.create)
            await conn.run_sync(AppReview.__table__.create)

        sessions = async_sessionmaker(engine)

        async def session_override():
            async with sessions() as db:
                yield db

        app = FastAPI()
        app.include_router(router)
        app.dependency_overrides[get_db] = session_override
        async with sessions.begin() as db:
            db.add_all([
                AppReview(id=17, package_name='test.package', app_version='1.2.3'),
                AppReview(id=18, package_name='test.package', app_version='1.2.4'),
            ])

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url='http://testserver',
            cookies={'admin_token': create_access_token({'sub': 'test-admin'})},
        ) as client:
            before = await client.get('/admin/app_review')
            self.assertEqual(before.status_code, 200, before.text)
            self.assertIn('delete-review-btn" data-id="17"', before.text)

            response = await client.delete('/admin/api/delete_app_review', params={'id': 17})
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()['code'], 200)

            after = await client.get('/admin/app_review')
            self.assertEqual(after.status_code, 200, after.text)
            self.assertNotIn('delete-review-btn" data-id="17"', after.text)
            self.assertIn('delete-review-btn" data-id="18"', after.text)
