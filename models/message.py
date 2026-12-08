"""Shared chat_messages schema, upgraded by chatstar_api."""
from sqlalchemy import Boolean, Column, Integer, String, Text, false

from database import Base

SYSTEM_USER_ID = 999999


class ChatMessage(Base):
    __tablename__ = "chat_messages"

    id = Column(Integer, primary_key=True, index=True)
    msg_no = Column(String(64), unique=True, index=True)
    sender_id = Column(Integer, index=True)
    receiver_id = Column(Integer, index=True)
    msg_type = Column(String(16), index=True)
    content = Column(Text)
    is_delivered = Column(Boolean, default=False, index=True)
    replay_on_reconnect = Column(Boolean, nullable=False, server_default=false())
    refresh_assets_on_delivery = Column(Boolean, nullable=False, server_default=false())
    is_read = Column(Boolean, default=False, index=True)
    created_time = Column(Integer, index=True)
