import hashlib
import io
import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

import httpx
from fastapi import FastAPI
from PIL import Image
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test', 'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in ('ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN')},
}):
    import config
    from auth import create_access_token
    from database import Base, get_db
    from models import AppUser, AvatarModerationEvent, AvatarReportSnapshot, ChatMessage, UserReport, UserUpload
    from routers import avatar_moderation as moderation


class AvatarModerationTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        engine = create_async_engine('sqlite+aiosqlite://')
        self.addAsyncCleanup(engine.dispose)
        self.sessions = async_sessionmaker(engine)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        setting = patch.object(config, 'R2_PUBLIC_DOMAIN', 'https://cdn.example.test')
        setting.start()
        self.addCleanup(setting.stop)
        self.origin = AsyncMock()
        setting = patch.object(moderation, '_remove_from_origin', self.origin)
        setting.start()
        self.addCleanup(setting.stop)
        self.current = 'https://cdn.example.test/users/old.jpg'
        async with self.sessions.begin() as db:
            db.add_all([
                AppUser(id=1, user_id=123, avatar=self.current, language_code='zh'),
                UserUpload(bucket=config.R2_BUCKET_NAME, object_key='users/old.jpg',
                           owner_account_id=1, private_storage=False, delete_after=99999),
                UserReport(id=77, user_id=456, report_user_id=123),
                AvatarReportSnapshot(report_id=77, fingerprint=moderation.avatar_fingerprint('https://cdn.example.test/users/earlier.jpg')),
            ])
        app = FastAPI()
        app.include_router(moderation.router)

        async def db_override():
            async with self.sessions() as db:
                yield db
        app.dependency_overrides[get_db] = db_override
        self.client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url='http://admin.test')
        self.addAsyncCleanup(self.client.aclose)
        self.url = '/admin/avatar-moderation/123'

    def login(self):
        token = create_access_token({'sub': 'ops'})
        self.client.cookies.set('admin_token', token)
        self.csrf = hashlib.sha256(('host-settlement:' + token).encode()).hexdigest()

    async def test_manual_removal_rejects_stale_version_and_stale_report_not_just_unauthed(self):
        assert (await self.client.get(self.url)).status_code == 302
        self.login()
        form = {'action': 'remove', 'csrf': self.csrf, 'version': moderation.avatar_fingerprint(self.current),
                'reason': 'sexual_content'}
        assert (await self.client.post(self.url, data=form | {'csrf': 'invalid'})).status_code == 403
        assert (await self.client.post(self.url, data=form | {'version': 'old'})).status_code == 409
        assert (await self.client.post(self.url, data=form | {'report_id': '77'})).status_code == 409
        assert '不能按这条举报下架' in (await self.client.get(self.url + '?report_id=77')).text
        assert (await self.client.get(self.url)).status_code == 200
        assert (await self.client.post(self.url, data=form)).status_code == 303
        self.origin.assert_awaited_once_with('users/old.jpg')
        async with self.sessions() as db:
            user = await db.get(AppUser, 1)
            assert user.avatar == 'https://cdn.example.test/' + moderation.DEFAULT_KEY
            event = await db.scalar(select(AvatarModerationEvent))
            assert (event.action, event.operator, event.reason, event.report_id) == ('removed', 'ops', 'sexual_content', None)
            upload = await db.get(UserUpload, (config.R2_BUCKET_NAME, 'users/old.jpg'))
            assert upload.owner_account_id is None and upload.delete_after == 99999
            message = await db.scalar(select(ChatMessage))
            assert message.receiver_id == 123 and message.replay_on_reconnect and '露骨色情内容' in message.content
        assert (await self.client.post(self.url, data=form)).status_code == 409

    async def test_pending_photo_must_be_current_and_publishes_to_an_immutable_key(self):
        self.login()
        async with self.sessions.begin() as db:
            user = await db.get(AppUser, 1)
            user.avatar = moderation.r2_public_url(moderation.DEFAULT_KEY)
            db.add(AvatarModerationEvent(id=8, account_id=1, action='submitted', created_at=2,
                                         candidate_key='users/candidate.jpg', candidate_etag='"photo-v1"'))
        assert self.url in (await self.client.get('/admin/avatar-moderation')).text
        assert '/preview/8' in (await self.client.get(self.url)).text
        assert (await self.client.get(self.url + '/preview/7')).status_code == 404
        form = {'action': 'approve', 'csrf': self.csrf, 'event_id': '8',
                'version': moderation.avatar_fingerprint(moderation.r2_public_url(moderation.DEFAULT_KEY))}
        with patch.object(moderation, '_publish_image', return_value='approved-avatars/frozen.jpg') as publish:
            assert (await self.client.post(self.url, data=form | {'event_id': '7'})).status_code == 409
            assert (await self.client.post(self.url, data=form)).status_code == 303
        publish.assert_called_once_with('users/candidate.jpg', '"photo-v1"')
        async with self.sessions() as db:
            assert (await db.get(AppUser, 1)).avatar == 'https://cdn.example.test/approved-avatars/frozen.jpg'
            assert (await db.get(AvatarModerationEvent, 8)).candidate_key is None
            assert (await db.get(UserUpload, (config.R2_BUCKET_NAME, 'approved-avatars/frozen.jpg'))).owner_account_id == 1
        assert (await self.client.get(self.url + '/preview/8')).status_code == 404

    def test_candidate_reader_requires_exact_etag_and_reencodes(self):
        buf = io.BytesIO()
        Image.new('RGB', (32, 32)).save(buf, 'PNG')
        data = buf.getvalue()
        storage = Mock()
        storage.r2_client.get_object.return_value = {'ETag': '"new"', 'ContentLength': len(data), 'Body': io.BytesIO(data)}
        with patch.object(moderation, 'R2Client', return_value=storage):
            with self.assertRaises(moderation.HTTPException) as ctx:
                moderation._checked_image('users/test.png', '"old"')
            assert ctx.exception.status_code == 409
            storage.r2_client.get_object.return_value = {'ETag': '"old"', 'ContentLength': len(data), 'Body': io.BytesIO(data)}
            photo = moderation._checked_image('users/test.png', '"old"')
            assert Image.open(io.BytesIO(photo)).format == 'JPEG'
        assert storage.r2_client.get_object.call_args.kwargs['IfMatch'] == '"old"'

    async def test_rejection_does_not_publish_and_records_timed_restriction(self):
        self.login()
        default = moderation.r2_public_url(moderation.DEFAULT_KEY)
        async with self.sessions.begin() as db:
            user = await db.get(AppUser, 1)
            user.avatar = default
            db.add(AvatarModerationEvent(id=8, account_id=1, action='submitted', created_at=2,
                                         fingerprint='candidate-version', candidate_key='users/candidate.jpg',
                                         candidate_etag='"photo-v1"'))
            db.add(UserUpload(bucket=config.R2_BUCKET_NAME, object_key='users/candidate.jpg',
                              owner_account_id=1, private_storage=False, delete_after=200000))
        form = {'action': 'reject', 'csrf': self.csrf, 'event_id': '8', 'version': moderation.avatar_fingerprint(default),
                'reason': 'sexual_content', 'days': '7'}
        assert (await self.client.post(self.url, data=form)).status_code == 303
        self.origin.assert_awaited_once_with('users/candidate.jpg')
        async with self.sessions() as db:
            event = await db.get(AvatarModerationEvent, 9)
            assert (event.action, event.fingerprint) == ('rejected', 'candidate-version')
            assert event.blocked_until - event.created_at == 7 * 86400
            assert (await db.get(AppUser, 1)).avatar == default
            assert (await db.get(UserUpload, (config.R2_BUCKET_NAME, 'users/candidate.jpg'))).owner_account_id is None
