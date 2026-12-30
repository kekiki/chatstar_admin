"""Shared call audit table and read-only mappings for pre-audit call history."""
from sqlalchemy import Boolean, Column, DateTime, ForeignKey, Integer, MetaData, String, Table, false
from sqlalchemy.orm import relationship

from database import Base


class CallAudit(Base):
    __tablename__ = 'call_audits'

    id = Column(Integer, primary_key=True)
    call_id = Column(Integer, unique=True)  # Optional until an RTC attempt opens a billable call.
    rtc_session_id = Column(String(32), unique=True)
    user_id = Column(Integer, nullable=False, index=True)
    anchor_id = Column(Integer, nullable=False, index=True)
    call_type = Column(String(4), nullable=False)
    is_match = Column(Boolean)
    tracks_assets = Column(Boolean, nullable=False, default=False, server_default=false())
    dialed_by = Column(String(6), nullable=False)
    dialed_at = Column(DateTime, nullable=False, index=True)  # UTC, like the RTC billing timestamps.
    ended_by = Column(String(6))
    end_reason = Column(String(64), index=True)
    ended_at = Column(DateTime)
    duration_seconds = Column(Integer)
    connection_ms = Column(Integer)  # Caller request to first visible remote video frame.


class CallAuditTransaction(Base):
    """Link the payer's actual asset ledger entries to the call, not the anchor's income."""
    __tablename__ = 'call_audit_transactions'

    transaction_id = Column(Integer, ForeignKey('app_transactions.id'), primary_key=True)
    call_audit_id = Column(Integer, ForeignKey('call_audits.id'), nullable=False, index=True)
    refunded_by = Column(String(50))  # Set only for admin-initiated refunds.

    transaction = relationship('Transaction')


# These tables belong to the API; do not create partial versions in admin startup.
legacy_metadata = MetaData()
legacy_calls = Table(
    'app_calls', legacy_metadata,
    Column('id', Integer, primary_key=True), Column('user_id', Integer), Column('anchor_id', Integer),
    Column('call_type', Integer), Column('created_time', DateTime), Column('updated_time', DateTime),
    Column('is_ended', Boolean),
)
legacy_realtime = Table(
    'realtime_call_billing', legacy_metadata,
    Column('session_id', String(32), primary_key=True), Column('call_id', Integer, unique=True),
    Column('caller_id', Integer), Column('is_match', Boolean),
    Column('billing_period', Integer), Column('applied_period', Integer),
)
legacy_simulated = Table(
    'simulated_call_billing', legacy_metadata,
    Column('call_id', Integer, primary_key=True), Column('billing_period', Integer),
    Column('free_seconds', Integer), Column('paid_until', DateTime),
)
