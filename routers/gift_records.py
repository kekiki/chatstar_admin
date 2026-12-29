from hmac import compare_digest
from urllib.parse import urlencode

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import Gift, GiftCharge, GiftRecord, GiftRefund, Transaction
from models.transaction import ASSET_DIAMOND, TRANSACTION_GIFT, TRANSACTION_REFUND
from routers.asset_refunds import MAX_WALLET_VALUE, check_diamond_refund, create_refund, refund_csrf_token
from routers.auth import require_login
from routers.record_dates import date_range, display_time
from tools import get_page_params

router = APIRouter()
templates = Jinja2Templates(directory='templates')
REFUND_STATES = {
    'unrefunded': '未退还', 'partial': '部分退还', 'refunded': '已退完',
    'free': '未扣费', 'untracked': '无关联流水',
}


def _csrf_token(request):
    return refund_csrf_token(request, 'gift-refund')


def _original_debit():
    return and_(Transaction.id == GiftCharge.debit_transaction_id, Transaction.user_id == GiftRecord.sender_id,
                Transaction.asset_type == ASSET_DIAMOND, Transaction.transaction_type == TRANSACTION_GIFT,
                Transaction.amount <= 0)


def _refunded_amount():
    return (select(func.coalesce(func.sum(Transaction.amount), 0)).select_from(GiftRefund)
            .join(Transaction, Transaction.id == GiftRefund.transaction_id)
            .where(GiftRefund.gift_record_id == GiftRecord.id, Transaction.user_id == GiftRecord.sender_id,
                   Transaction.asset_type == ASSET_DIAMOND, Transaction.transaction_type == TRANSACTION_REFUND,
                   Transaction.amount > 0)
            .correlate(GiftRecord).scalar_subquery())


def _format_record(row):
    charged, refunded = row.charged, row.refunded
    if charged is None:
        state = 'untracked'
    elif charged == 0:
        state = 'free'
    elif refunded >= charged:
        state = 'refunded'
    else:
        state = 'partial' if refunded else 'unrefunded'
    return dict(row._mapping, sent_at=display_time(row.created_time), state=REFUND_STATES[state],
                available=max(0, charged - refunded) if charged is not None else 0)


@router.get('/admin/gift_records', response_class=HTMLResponse)
async def gift_records(
    request: Request, db: AsyncSession = Depends(get_db),
    sender_id: str = Query('', pattern=r'^[0-9]{0,10}$'),
    receiver_id: str = Query('', pattern=r'^[0-9]{0,10}$'),
    gift_id: str = Query('', pattern=r'^[0-9]{0,10}$'),
    refund_status: str = Query(''), start_date: str = Query(''), end_date: str = Query(''),
    page: int = Query(1, ge=1, le=2_147_483_647), page_size: str = Query('20'),
    custom_page_size: str | None = Query(None),
):
    page, page_size, offset = get_page_params(page, page_size, custom_page_size)
    filters = dict(sender_id=sender_id, receiver_id=receiver_id, gift_id=gift_id,
                   refund_status=refund_status, start_date=start_date, end_date=end_date)
    charged, refunded = -Transaction.amount, _refunded_amount()
    conditions = []
    for column, value in ((GiftRecord.sender_id, sender_id), (GiftRecord.receiver_id, receiver_id),
                          (GiftRecord.gift_id, gift_id)):
        if value:
            if not 0 < int(value) <= 2_147_483_647:
                raise HTTPException(422, '送礼方、收礼方和礼物 ID 必须是有效的正整数')
            conditions.append(column == int(value))
    if refund_status:
        status_filters = {
            'unrefunded': and_(charged > 0, refunded == 0),
            'partial': and_(refunded > 0, refunded < charged),
            'refunded': and_(charged > 0, refunded >= charged),
            'free': charged == 0,
            'untracked': charged.is_(None),
        }
        if refund_status not in status_filters:
            raise HTTPException(422, '无效的退款状态')
        conditions.append(status_filters[refund_status])
    start_at, stop_at = date_range(start_date, end_date)
    if start_at:
        conditions.append(GiftRecord.created_time >= start_at)
    if stop_at:
        conditions.append(GiftRecord.created_time < stop_at)

    def with_debit(query):
        return (query.select_from(GiftRecord).outerjoin(GiftCharge, GiftCharge.gift_record_id == GiftRecord.id)
                .outerjoin(Transaction, _original_debit()))

    count = select(func.count()).select_from(GiftRecord)
    if refund_status:
        count = with_debit(count)
    total = await db.scalar(count.where(*conditions))
    total_pages = 1 if page_size is None else (total + page_size - 1) // page_size
    page = min(page, total_pages or 1)
    query = with_debit(select(
        GiftRecord.id, GiftRecord.sender_id, GiftRecord.receiver_id, GiftRecord.gift_id, GiftRecord.created_time,
        GiftCharge.gift_name, Gift.gift_name.label('catalog_name'), GiftCharge.quantity, GiftCharge.unit_diamonds,
        charged.label('charged'), refunded.label('refunded'),
    )).outerjoin(Gift, Gift.id == GiftRecord.gift_id)
    query = query.where(*conditions).order_by(GiftRecord.created_time.desc().nulls_last(), GiftRecord.id.desc())
    if page_size is not None:
        query = query.offset(offset).limit(page_size)
    rows = (await db.execute(query)).all()

    def page_link(number):
        return '?' + urlencode({k: v for k, v in filters.items() if v} | {
            'page': number, 'page_size': 'all' if page_size is None else page_size,
        })

    return templates.TemplateResponse(request, 'gift_records.html', {
        'active_menu': 'gift_records', 'filters': filters, 'refund_states': REFUND_STATES,
        'records': [_format_record(row) for row in rows],
        'page_data': {
            'page': page, 'page_size': page_size,
            'page_size_value': 'all' if page_size is None else str(page_size),
            'total': total, 'total_pages': total_pages,
        },
        'refund_csrf': _csrf_token(request),
        'previous_url': page_link(page - 1) if page > 1 else None,
        'next_url': page_link(page + 1) if page < total_pages else None,
    })


@router.post('/admin/api/gift_records/{record_id}/refund')
async def refund_gift(
    request: Request, record_id: int = Path(gt=0, le=2_147_483_647),
    csrf: str = Body(), amount: int = Body(strict=True, gt=0, le=MAX_WALLET_VALUE),
    expected_available: int = Body(strict=True, gt=0),
    db: AsyncSession = Depends(get_db), admin: str = Depends(require_login),
):
    if not compare_digest(_csrf_token(request).encode(), csrf.encode()):
        raise HTTPException(403, '操作校验失败，请刷新页面后重试')
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(update(GiftRecord).where(GiftRecord.id == record_id).values(id=GiftRecord.id))
    record = await db.scalar(select(GiftRecord).where(GiftRecord.id == record_id).with_for_update())
    if record is None:
        raise HTTPException(404, '送礼记录不存在')
    totals = (await db.execute(select((-Transaction.amount).label('charged'), _refunded_amount().label('refunded'))
                               .select_from(GiftRecord).join(GiftCharge, GiftCharge.gift_record_id == GiftRecord.id)
                               .join(Transaction, _original_debit()).where(GiftRecord.id == record_id))).one_or_none()
    if totals is None or totals.charged <= 0:
        raise HTTPException(409, '这笔送礼没有可退还的扣费流水')
    check_diamond_refund(amount, expected_available, totals.charged - totals.refunded)
    transaction = await create_refund(db, user_id=record.sender_id, asset_type=ASSET_DIAMOND, field='balance',
                                      amount=amount, label='钻石', english_label='diamond',
                                      reason='送礼', english_reason='Gift')
    await db.flush()
    db.add(GiftRefund(gift_record_id=record.id, transaction_id=transaction.id, refunded_by=admin))
    await db.commit()
    return {'code': 200, 'msg': f'已退还 {amount} 钻石', 'data': {'amount': amount}}
