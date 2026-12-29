from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, String, Text, true
from database import Base

class Gift(Base):
    __tablename__ = "app_gifts"
    id = Column(Integer, primary_key=True)
    gift_name = Column(Text)
    gift_icon = Column(String(255))
    gift_price = Column(Integer)
    gift_animation = Column(String(255))
    enabled = Column(Boolean, nullable=False, default=True, server_default=true())


class GiftRecord(Base):
    __tablename__ = "app_gift_records"
    id = Column(Integer, primary_key=True)
    gift_id = Column(Integer, index=True)
    sender_id = Column(Integer, index=True)
    receiver_id = Column(Integer, index=True)
    created_time = Column(DateTime, index=True)


class GiftCharge(Base):
    """Purchase-time snapshot; only records with a linked debit can be refunded."""
    __tablename__ = 'app_gift_record_charges'

    gift_record_id = Column(ForeignKey('app_gift_records.id'), primary_key=True)
    debit_transaction_id = Column(ForeignKey('app_transactions.id'), nullable=False, unique=True)
    gift_name = Column(String(100))
    quantity = Column(Integer, nullable=False)
    unit_diamonds = Column(Integer, nullable=False)


class GiftRefund(Base):
    __tablename__ = 'app_gift_record_refunds'

    transaction_id = Column(ForeignKey('app_transactions.id'), primary_key=True)
    gift_record_id = Column(ForeignKey('app_gift_record_charges.gift_record_id'), nullable=False, index=True)
    refunded_by = Column(String(128), nullable=False)
