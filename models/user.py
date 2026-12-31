from sqlalchemy import BigInteger, Column, Integer, ForeignKey, Boolean, String, false
from database import Base
import datetime
from media_playback import public_asset_url

class AppUser(Base):
    __tablename__ = "app_users"
    id = Column(Integer, primary_key=True, index=True)
    user_id = Column(Integer, index=True, unique=True)
    device_id = Column(String(64), index=True)
    package_name = Column(String(100), ForeignKey("app_list.package_name"), index=True)
    created_time = Column(Integer, default=lambda: int(datetime.datetime.now().timestamp()))
    country = Column(String(64), default="US")
    ip = Column(String(64))
    nickname = Column(String(64))
    avatar = Column(String)
    email = Column(String(128), index=True)
    google_id = Column(String(128), index=True)
    balance = Column(Integer, default=0)
    vip_expire_time = Column(Integer)
    language_name = Column(String(64), default="English")
    language_code = Column(String(16), default="en")
    is_review = Column(Boolean, default=False)
    agent = Column(String(255), default="")
    last_app_version = Column(String(64))
    last_app_build_number = Column(String(64))
    last_app_version_reported_at = Column(BigInteger)
    # Unix timestamp of the most recent successful login.  Keep this separate
    # from the app-version report time because an app can report its version
    # again while reopening an existing session.
    last_login_time = Column(BigInteger)
    birthday = Column(Integer, default=lambda: int(datetime.datetime.now().timestamp() - 86400 * 365 * 25))
    password = Column(String(255))
    total = Column(Integer, default=0)
    firebase_token = Column(String(255))
    is_reward_received = Column(Boolean, default=False)

    gender = Column(Integer, default=0)
    call_card_num = Column(Integer, default=0)
    match_card_num = Column(Integer, default=0)
    chat_card_num = Column(Integer, default=0)
    is_anchor = Column(Boolean, default=False, index=True)
    is_real = Column(Boolean, nullable=False, default=False, server_default=false())
    host_task_timezone = Column(String(64))
    host_task_timezone_set_at_ms = Column(BigInteger)
    age = Column(Integer, default=20)
    follow_count = Column(Integer, default=0)
    fans_count = Column(Integer, default=0)
    like_count = Column(Integer, default=0)
    call_price = Column(Integer, default=2400)
    tags = Column(String)
    info = Column(String)

    install_referrer = Column(String(255))
    referrer_click_timestamp_seconds = Column(Integer)
    install_begin_timestamp_seconds = Column(Integer)
    referrer_click_timestamp_server_seconds = Column(Integer)
    install_begin_timestamp_server_seconds = Column(Integer)
    install_version = Column(String(64))
    google_play_instant = Column(Boolean, default=False)

    @property
    def registration_app_version(self):
        version_and_build = (self.agent or '').partition(',')[2]
        return version_and_build.partition(',')[0].strip()

    @property
    def resolved_avatar(self):
        return public_asset_url(self.avatar)
