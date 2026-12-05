import os
import unittest
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool


with patch.dict(os.environ, {
    'ENV_MODE': 'test', 'DATABASE_URL': 'postgresql://test:test@localhost/test',
    'SECRET_KEY': 'test-key',
    **{f'R2_{name}': 'test' for name in (
        'ACCESS_KEY', 'SECRET_KEY', 'ACCOUNT_ID', 'BUCKET_NAME', 'ENDPOINT', 'PUBLIC_DOMAIN'
    )},
}):
    import config
    from auth import create_access_token
    from models import Media
    from routers import media


class MediaPlaybackTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine('sqlite://', connect_args={'check_same_thread': False}, poolclass=StaticPool)
        self.addCleanup(engine.dispose)
        self.engine = engine
        Media.__table__.create(engine)
        self.enterContext(patch.multiple(
            config,
            R2_PUBLIC_DOMAIN='https://upload.example.test',
            MEDIA_PLAYBACK_BASE_URL='https://new.example.test/playback',
            MEDIA_LEGACY_BASE_URLS=('https://old.example.test',),
        ))

        async def test_db():
            with Session(engine) as session:
                db = AsyncMock()
                db.add = session.add
                db.execute.side_effect = session.execute
                db.commit.side_effect = session.commit
                db.refresh.side_effect = session.refresh
                yield db

        app = FastAPI()
        app.include_router(media.router)
        app.dependency_overrides[media.get_db] = test_db
        self.client = self.enterContext(TestClient(app))
        self.client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))

    def stored(self, media_id):
        with Session(self.engine) as db:
            row = db.get(Media, media_id)
            return row.url, row.object_key

    def test_managed_upload_preview_and_admin_writes(self):
        r2 = AsyncMock()
        r2.upload_and_get_link.return_value = {
            'object_key': 'uploads/video.mp4', 'url': 'https://upload.example.test/uploads/video.mp4',
        }
        with patch.object(media, 'R2Client', return_value=r2), patch.object(media, 'generate_video_thumbnail', return_value=None):
            response = self.client.post('/admin/api/upload_media?video_type=1',
                                        files={'file': ('video.mp4', b'mock video', 'video/mp4')}).json()
        expected_url = 'https://new.example.test/playback/uploads/video.mp4'
        self.assertEqual(response['url'], expected_url)
        created = self.client.post('/admin/api/add_media', json={
            'is_video': True, 'video_type': 1, 'user_id': 18, 'url': response['url'],
        }).json()['media']
        self.assertEqual(created['url'], expected_url)
        self.assertEqual(self.stored(created['id']), ('', 'uploads/video.mp4'))

        # A metadata-only edit must not replace a key with the URL shown by the browser.
        updated = self.client.put('/admin/api/update_media', json={'id': created['id'], 'is_vip': True}).json()['media']
        self.assertEqual(updated['url'], expected_url)
        self.assertEqual(self.stored(created['id']), ('', 'uploads/video.mp4'))
        external = 'https://example.test/video.mp4'
        updated = self.client.put('/admin/api/update_media', json={'id': created['id'], 'url': external}).json()['media']
        self.assertEqual(updated['url'], external)
        self.assertEqual(self.stored(created['id']), (external, None))

    def test_legacy_edit_normalizes_only_call_and_live_videos(self):
        old_url = 'https://old.example.test/uploads/video.mp4'
        with Session(self.engine) as db:
            db.add_all([Media(id=1, url=old_url, is_video=True, video_type=2),
                        Media(id=2, url=old_url, is_video=True, video_type=0),
                        Media(id=3, url=old_url, is_video=True, video_type=1)])
            db.commit()
        for media_id in (1, 2):
            self.assertEqual(self.client.put('/admin/api/update_media', json={'id': media_id}).json()['code'], 200)
        self.assertEqual(self.stored(1), ('', 'uploads/video.mp4'))
        self.assertEqual(self.stored(2), (old_url, None))
        self.client.put('/admin/api/update_media', json={'id': 3, 'video_type': 0})
        self.assertEqual(self.stored(3), (old_url, None))
