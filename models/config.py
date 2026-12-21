from sqlalchemy import JSON, Column, Integer, String, DateTime
from database import Base
import datetime

class AppConfig(Base):
    __tablename__ = "app_config"
    id = Column(Integer, primary_key=True)
    package_name = Column(String(100), index=True)
    app_version = Column(String(16), index=True)
    key = Column(String(64), index=True)
    value = Column(String)
    remark = Column(String)
    created_time = Column(DateTime, default=lambda: datetime.datetime.now())


class PackagePaymentChannels(Base):
    __tablename__ = 'package_payment_channels'

    package_name = Column(String(100), primary_key=True)
    mode = Column(String(16), nullable=False)
    channels = Column(JSON(none_as_null=True))
    channel_rewards = Column(JSON(none_as_null=True))


class PaymentChannelLogo(Base):
    __tablename__ = 'payment_channel_logos'

    channel = Column(String(64), primary_key=True)
    icon_url = Column(String(2048), nullable=False)

