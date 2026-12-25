import asyncio
import os
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    from auth import create_access_token
    from database import _upgrade_task_audience, get_db
    from routers.task import router


def test_legacy_task_migration_and_multiple_online_targets(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "tasks.sqlite"}')
    sessions = async_sessionmaker(engine)

    async def prepare():
        async with engine.begin() as conn:
            await conn.execute(text('''CREATE TABLE app_tasks (id INTEGER PRIMARY KEY, name TEXT, "desc" TEXT, icon TEXT,
                num INTEGER, category INTEGER, type TEXT, reward_diamonds INTEGER, call_card_num INTEGER,
                match_card_num INTEGER, chat_card_num INTEGER, sort INTEGER, status INTEGER)'''))
            await conn.execute(text("INSERT INTO app_tasks (name, category) VALUES ('Legacy task', 1)"))
            await conn.run_sync(_upgrade_task_audience)
            await conn.run_sync(_upgrade_task_audience)

    async def db_session():
        async with sessions() as db:
            yield db

    asyncio.run(prepare())
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[get_db] = db_session
    try:
        with TestClient(app) as client:
            client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))
            defaults = dict(category=1, type='online_duration', audience='host')
            for minutes, diamonds in ((30, 1000), (60, 2000)):
                result = client.post('/admin/api/add_task', json={
                    **defaults, 'name': f'Host {minutes}', 'num': minutes, 'reward_diamonds': diamonds,
                })
                assert result.json()['code'] == 200, result.text
            for invalid in (dict(num=0), dict(num=1441), dict(category=2), dict(audience='invalid'),
                            dict(call_card_num=1), dict(reward_diamonds=0)):
                result = client.post('/admin/api/add_task', json={
                    **defaults, 'name': 'Invalid', 'num': 30, 'reward_diamonds': 1000, **invalid,
                })
                assert result.json()['code'] == 400
            assert client.put('/admin/api/update_task', json={
                **defaults, 'id': 2, 'name': 'Host 30', 'num': 45, 'reward_diamonds': 1000,
            }).json()['code'] == 200
            host_page = client.get('/admin/task?audience=host&category=1').text
            assert 'Legacy task' not in host_page and '45 分钟' in host_page and '60 分钟' in host_page
            user_page = client.get('/admin/task?audience=user').text
            assert 'Legacy task' in user_page and 'Host 30' not in user_page
    finally:
        asyncio.run(engine.dispose())
