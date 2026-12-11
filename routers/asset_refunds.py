"""Atomic wallet credit, client ledger entry and system notification for admin refunds."""
import hashlib
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import func, select, update

from models import AppUser, ChatMessage, Transaction
from models.message import SYSTEM_USER_ID
from models.transaction import TRANSACTION_REFUND

MAX_WALLET_VALUE = 2_147_483_647  # PostgreSQL Integer on wallet and ledger columns


def refund_csrf_token(request, scope):
    return hashlib.sha256((scope + ':' + request.cookies.get('admin_token', '')).encode()).hexdigest()


def check_diamond_refund(amount, expected_available, available):
    if expected_available != available:
        # Under the record lock, a replay cannot credit twice: a successful refund
        # strictly decreases the amount available for subsequent requests.
        raise HTTPException(409, '可退钻石数量已变化，请刷新页面后重新确认')
    if amount > available:
        raise HTTPException(422, f'最多可退还 {available} 钻石')


async def create_refund(db, *, user_id, asset_type, field, amount, label, english_label, reason, english_reason):
    """Stage a credit, ledger row and chat message. Caller links the row and commits."""
    if amount > MAX_WALLET_VALUE:
        raise HTTPException(409, '退还数量超出钱包上限')
    # Add to the current wallet without overwriting concurrent credits or debits.
    balance = func.coalesce(getattr(AppUser, field), 0)
    credited = (await db.execute(update(AppUser).where(
        AppUser.user_id == user_id, balance <= MAX_WALLET_VALUE - amount,
    ).values({field: balance + amount}).returning(AppUser.user_id, AppUser.language_code))).one_or_none()
    if credited is None:
        if await db.scalar(select(AppUser.user_id).where(AppUser.user_id == user_id)) is None:
            raise HTTPException(409, '原扣费用户不存在，无法退还')
        raise HTTPException(409, '退还后将超出用户钱包上限，无法退还')

    now = datetime.now(timezone.utc)
    transaction = Transaction(user_id=credited.user_id, asset_type=asset_type, amount=amount,
                              transaction_type=TRANSACTION_REFUND, created_time=now.replace(tzinfo=None))
    if (credited.language_code or '').lower().startswith('zh'):
        content = f'{reason}退款已到账：已退还 {amount} {label}。可在交易流水中查看。'
    else:
        unit = english_label if amount == 1 else f'{english_label}s'
        content = f'{english_reason} refund: {amount} {unit} returned to your account. Check your transaction history for details.'
    # The API delivers the message and refreshed wallet only after commit.
    db.add_all([transaction, ChatMessage(
        msg_no=uuid4().hex, sender_id=SYSTEM_USER_ID, receiver_id=credited.user_id,
        msg_type='text', content=content, created_time=int(now.timestamp()),
        replay_on_reconnect=True, refresh_assets_on_delivery=True,
    )])
    return transaction
