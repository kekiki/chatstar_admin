"""
Media database model.
"""
from sqlalchemy import Column, Integer, String, Boolean, DateTime, false
from database import Base
import datetime
from media_playback import playback_url, public_asset_url

class Media(Base):
    """Media model for SQLAlchemy ORM."""
    __tablename__ = "app_medias"
    
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True)
    cover = Column(String, default="")
    url = Column(String, default="")
    object_key = Column(String, nullable=True)
    private_storage = Column(Boolean, nullable=False, default=False, server_default=false())
    is_vip = Column(Boolean, default=False)
    is_video = Column(Boolean, default=False)
    video_type = Column(Integer, index=True, default=0) # 0: 普通视频, 1: 通话视频, 2: 直播视频
    album_position = Column(Integer, nullable=True)  # NULL: append after explicitly sorted items
    created_time = Column(DateTime, default=lambda: datetime.datetime.now())

    @property
    def is_private_album(self):
        return self.private_storage and (self.object_key or '').startswith('profile-album/')

    @property
    def uses_managed_playback(self):
        return self.is_video and self.video_type in (1, 2)

    @property
    def resolved_url(self):
        if self.private_storage:
            return ""
        if self.object_key or self.uses_managed_playback:
            return playback_url(self.object_key, self.url, allow_legacy_rewrite=True)
        return public_asset_url(self.url) or ''

    @property
    def resolved_cover(self):
        return public_asset_url(self.cover)
