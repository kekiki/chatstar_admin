"""
Product database model.
"""
from sqlalchemy import BigInteger, Boolean, Column, Float, Integer, JSON, String, true
from database import Base


class Product(Base):
    """Product model for SQLAlchemy ORM."""
    __tablename__ = "app_products"
    
    id = Column(Integer, primary_key=True, index=True)
    package_name = Column(String(100), index=True)
    sku = Column(String, index=True)
    enabled = Column(Boolean, nullable=False, default=True, server_default=true())
    start_version = Column(String(32), nullable=False, default="0", server_default="0")
    end_version = Column(String(32), nullable=False, default="0", server_default="0")
    # NULL for products that predate versioned SKU revisions.
    catalog_created_at = Column(BigInteger, nullable=True)
    diamonds = Column(Integer, default=0)
    vip_days = Column(Integer, default=0)
    reward_diamonds = Column(Integer, default=0)
    channel_rewards = Column(JSON(none_as_null=True))
    type = Column(Integer, default=0) # 0钻石 1首充 2VIP
    discount = Column(Integer, default=100) # 折扣, 如75代表七五折
    currency_code = Column(String, default="USD")
    currency_price = Column(Float, default=0)
    call_card_num = Column(Integer, default=0)
    match_card_num = Column(Integer, default=0)
    chat_card_num = Column(Integer, default=0)
