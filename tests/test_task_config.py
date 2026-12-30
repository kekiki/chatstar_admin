import asyncio
import os
from unittest.mock import patch

import pytest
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


@pytest.fixture
def task_client(tmp_path):
    engine = create_async_engine(f'sqlite+aiosqlite:///{tmp_path / "tasks.sqlite"}')
    sessions = async_sessionmaker(engine)

    async def prepare():
        async with engine.begin() as conn:
            await conn.execute(text('''CREATE TABLE app_tasks (id INTEGER PRIMARY KEY, name TEXT, "desc" TEXT, icon TEXT,
                num INTEGER, category INTEGER, type TEXT, reward_diamonds INTEGER, call_card_num INTEGER,
                match_card_num INTEGER, chat_card_num INTEGER, sort INTEGER, status INTEGER)'''))
            await conn.execute(text("INSERT INTO app_tasks (name, category, chat_card_num) VALUES ('Legacy task', 1, 2)"))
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
            yield client
    finally:
        asyncio.run(engine.dispose())


def test_legacy_task_migration_and_multiple_online_targets(task_client):
    client = task_client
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


def test_task_icon_picker_shows_unique_icons_independent_of_filters(task_client):
    client = task_client
    empty = client.get('/admin/task')
    assert empty.status_code == 200
    assert '暂无可复用的任务图标' in empty.text

    user_icon = 'https://icons.example/online.png?v=1&size=80'
    host_icon = 'https://icons.example/host.png'
    for payload in (
        {'name': 'Offline source', 'icon': user_icon, 'status': 0},
        {'name': 'Duplicate', 'icon': user_icon, 'category': 2},
        {'name': 'No icon', 'icon': '   '},
        {'name': 'Host task', 'icon': host_icon, 'category': 1, 'audience': 'host', 'reward_diamonds': 1000},
    ):
        assert client.post('/admin/api/add_task', json=payload).json()['code'] == 200

    result = client.get('/admin/task?audience=host&category=1&page_size=1')
    assert result.status_code == 200
    table, picker = result.text.split('<template id="taskIconOptions">', 1)
    assert 'Offline source' not in table and 'Duplicate' not in table
    assert picker.count('data-task-icon=') == 2  # Excludes blank/null and de-duplicates URLs.
    assert picker.count('data-task-icon="https://icons.example/online.png?v=1&amp;size=80"') == 1
    assert f'data-task-icon="{host_icon}"' in picker
    assert result.text.count('选择已有图标') == 2
    assert result.text.count('name="icon_file"') == 2


def test_add_and_edit_tasks_can_share_an_icon_without_uploading_again(task_client):
    client = task_client
    url = 'https://icons.example/online.png'
    with patch('routers.task.R2Client') as storage:
        for name in ('Source task', 'New shared task'):
            assert client.post('/admin/api/add_task', json={'name': name, 'icon': url}).json()['code'] == 200
        assert client.put('/admin/api/update_task', json={'id': 1, 'icon': url}).json()['code'] == 200
        assert client.delete('/admin/api/delete_task?id=2').json()['code'] == 200
        storage.assert_not_called()
    result = client.get('/admin/task')
    assert 'Source task' not in result.text
    assert result.text.count(f'data-icon="{url}"') == 2
    assert result.text.count(f'data-task-icon="{url}"') == 1


def test_chat_cards_are_not_a_new_task_reward_but_legacy_can_be_reduced(task_client):
    client = task_client
    def add(count):
        return client.post('/admin/api/add_task', json={'name': 'New task', 'chat_card_num': count}).json()['code']
    def update(count):
        return client.put('/admin/api/update_task', json={'id': 1, 'chat_card_num': count}).json()['code']
    assert add(1) == add(-1) == 400
    assert add(0) == 200
    assert update(3) == 400
    assert update(2) == update(1) == 200
    assert update(2) == 400
