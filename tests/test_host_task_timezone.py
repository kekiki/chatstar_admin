import asyncio
import os
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{key}': 'test' for key in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import Base, _upgrade_host_task_timezone, get_db
    from models import AppUser
    from routers.anchor import router


def test_admin_shows_saved_or_pending_task_timezone_without_a_manual_setting(tmp_path, monkeypatch):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "host-timezone.sqlite"}')
    sessions = async_sessionmaker(engine)

    async def prepare():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            # Legacy schema without the two optional host clock fields.
            await conn.execute(text('ALTER TABLE app_users DROP COLUMN host_task_timezone'))
            await conn.execute(text('ALTER TABLE app_users DROP COLUMN host_task_timezone_set_at_ms'))
            await conn.run_sync(_upgrade_host_task_timezone)
            await conn.run_sync(_upgrade_host_task_timezone)
        async with sessions.begin() as db:
            db.add_all([AppUser(user_id=42, is_anchor=True, is_real=True, country='US',
                                host_task_timezone='America/New_York', host_task_timezone_set_at_ms=100),
                        AppUser(user_id=43, is_anchor=True, is_real=False),
                        AppUser(user_id=44, is_anchor=True, is_real=True, country='')])

    async def db_session():
        async with sessions() as db:
            yield db

    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = db_session
    monkeypatch.setattr('routers.anchor.get_online_statuses', AsyncMock(return_value={}))
    monkeypatch.setattr('routers.anchor._page_earnings', AsyncMock(return_value=({}, {})))
    asyncio.run(prepare())
    try:
        with TestClient(app) as client:
            client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))
            response = client.get('/admin/anchor')
            assert response.status_code == 200
            assert '<code>America/New_York</code>' in response.text
            assert response.text.count('待自动设置') == 1  # Not shown for the AI host.
            assert '设置时区' not in response.text and 'taskTimezoneModal' not in response.text
            assert client.post('/admin/api/anchor/task-timezone', json={}).status_code == 404
    finally:
        asyncio.run(engine.dispose())
