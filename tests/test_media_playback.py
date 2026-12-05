import os
import unittest
from unittest.mock import AsyncMock, Mock, patch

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
    from r2_client import PrivateMediaR2Client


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
            return row.url, row.object_key, row.private_storage

    def upload_private(self, video_type, key):
        client = Mock()
        client.upload_video.return_value = key
        with patch.object(media, 'PrivateMediaR2Client', return_value=client), \
                patch.object(media, 'R2Client') as public, \
                patch.object(media, 'generate_video_thumbnail', return_value=b'cover'):
            public.return_value.upload_and_get_link = AsyncMock(return_value={'url': 'https://upload.example.test/cover.jpg'})
            response = self.client.post(f'/admin/api/upload_media?video_type={video_type}',
                                        files={'file': ('video.mp4', b'video', 'video/mp4')})
        client.upload_video.assert_called_once()
        public.return_value.upload_and_get_link.assert_awaited_once_with(b'cover', 'thumbnail.jpg')
        self.assertEqual(response.headers['cache-control'], 'private, no-store')
        data = response.json()
        self.assertEqual(data['url'], '')
        return data['upload_token']

    def test_private_upload_preview_and_admin_writes(self):
        token = self.upload_private(1, 'uploads/new.mp4')
        payload = {'is_video': True, 'video_type': 1, 'user_id': 18}
        for changes in ({'url': 'https://upload.example.test/uploads/new.mp4'},
                        {'object_key': 'uploads/new.mp4', 'private_storage': True},
                        {'upload_token': token + 'forged'}, {'upload_token': token, 'video_type': 2},
                        {'upload_token': token, 'video_type': 0}):
            self.assertEqual(self.client.post('/admin/api/add_media', json=payload | changes).json()['code'], 400)
        self.client.cookies.set('admin_token', create_access_token({'sub': 'other-admin'}))
        self.assertEqual(self.client.post('/admin/api/add_media', json=payload | {'upload_token': token}).json()['code'], 400)
        self.client.cookies.set('admin_token', create_access_token({'sub': 'test-admin'}))
        created = self.client.post('/admin/api/add_media', json=payload | {'upload_token': token}).json()['media']
        media_id = created['id']
        self.assertEqual(created['url'], '')
        self.assertEqual(self.stored(media_id), ('', 'uploads/new.mp4', True))

        for changes, expected in (({'is_vip': True}, 200), ({'video_type': 2}, 200), ({'video_type': 0}, 400),
                                  ({'url': 'https://example.test/bypass.mp4'}, 400)):
            resp = self.client.put('/admin/api/update_media', json={'id': media_id} | changes)
            self.assertEqual(resp.json()['code'], expected)
            self.assertEqual(self.stored(media_id), ('', 'uploads/new.mp4', True))

        replacement = self.upload_private(2, 'uploads/replacement.mp4')
        response = self.client.put('/admin/api/update_media', json={'id': media_id, 'upload_token': replacement})
        self.assertEqual(response.json()['media']['url'], '')
        self.assertEqual(self.stored(media_id), ('', 'uploads/replacement.mp4', True))
        with patch.object(media, 'PrivateMediaR2Client') as private:
            private.return_value.preview_url.return_value = 'https://private.example.test/signed'
            route = f'/admin/api/preview_private_media?id={media_id}'
            preview = self.client.get(route, follow_redirects=False)
            self.assertEqual(preview.status_code, 307)
            self.assertEqual(preview.headers['Cache-Control'], 'private, no-store')
            private.return_value.preview_url.assert_called_once_with('uploads/replacement.mp4')
            self.client.cookies.clear()
            self.assertEqual(self.client.get(route).status_code, 401)

    def test_private_upload_failure_cannot_fall_back_to_public(self):
        with patch.object(media, 'PrivateMediaR2Client', side_effect=ValueError), patch.object(media, 'R2Client') as public:
            response = self.client.post('/admin/api/upload_media?video_type=2',
                                        files={'file': ('live.mp4', b'video', 'video/mp4')})
            self.assertEqual(response.json()['code'], 500)
            self.assertNotIn('upload_token', response.json())
            public.assert_not_called()

    def test_private_r2_client_uploads_to_the_private_bucket(self):
        from io import BytesIO

        with patch.multiple(config, PRIVATE_UPLOAD_R2_BUCKET='chatstar-private',
                            PRIVATE_UPLOAD_R2_ACCESS_KEY='private-access', PRIVATE_UPLOAD_R2_SECRET_KEY='private-secret',
                            R2_ENDPOINT='https://account.r2.cloudflarestorage.com'), \
                patch('r2_client.boto3.client') as client:
            stream = BytesIO(b'video')
            key = PrivateMediaR2Client().upload_video(stream, 'Freya.MP4', 'video/mp4')
        self.assertRegex(key, r'^uploads/[a-f0-9-]+\.mp4$')
        self.assertEqual(client.call_args.kwargs['aws_access_key_id'], 'private-access')
        client.return_value.upload_fileobj.assert_called_once_with(stream, 'chatstar-private', key,
                                                                  ExtraArgs={'ContentType': 'video/mp4'})

    def test_normal_video_remains_public(self):
        public = AsyncMock()
        url = 'https://upload.example.test/uploads/public.mp4'
        public.upload_and_get_link.return_value = {'url': url}
        with patch.object(media, 'R2Client', return_value=public), \
                patch.object(media, 'PrivateMediaR2Client') as private, \
                patch.object(media, 'generate_video_thumbnail', return_value=None):
            data = self.client.post('/admin/api/upload_media?video_type=0',
                                    files={'file': ('public.mp4', b'video', 'video/mp4')}).json()
        private.assert_not_called()
        self.assertEqual(data['url'], url)
        self.assertNotIn('upload_token', data)
        created = self.client.post('/admin/api/add_media', json={'url': url, 'is_video': True}).json()['media']
        self.assertEqual(self.stored(created['id']), (url, None, False))
        self.assertEqual(self.client.put('/admin/api/update_media', json={
            'id': created['id'], 'video_type': 1,
        }).json()['code'], 400)

    def test_legacy_edit_normalizes_only_call_and_live_videos(self):
        old_url = 'https://old.example.test/uploads/video.mp4'
        with Session(self.engine) as db:
            db.add_all([Media(id=1, url=old_url, is_video=True, video_type=2),
                        Media(id=2, url=old_url, is_video=True, video_type=0),
                        Media(id=3, url=old_url, is_video=True, video_type=1)])
            db.commit()
        for media_id in (1, 2):
            self.assertEqual(self.client.put('/admin/api/update_media', json={'id': media_id}).json()['code'], 200)
        self.assertEqual(self.stored(1), ('', 'uploads/video.mp4', False))
        self.assertEqual(self.stored(2), (old_url, None, False))
        self.client.put('/admin/api/update_media', json={'id': 3, 'video_type': 0})
        self.assertEqual(self.stored(3), (old_url, None, False))
