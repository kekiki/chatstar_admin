import hmac
from datetime import timedelta
from typing import Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import and_, case, func, literal, or_, select, union_all, update
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import Transaction
from models.call_audit import CallAudit, CallAuditTransaction, legacy_calls, legacy_realtime, legacy_simulated
from models.transaction import (
    ASSET_CALL_CARD, ASSET_DIAMOND, ASSET_MATCH_CARD, TRANSACTION_CALL, TRANSACTION_MATCH, TRANSACTION_REFUND,
)
from routers.asset_refunds import MAX_WALLET_VALUE, check_diamond_refund, create_refund, refund_csrf_token
from routers.auth import require_login
from routers.record_dates import date_range, display_time
from tools import get_page_params

router = APIRouter()
templates = Jinja2Templates(directory='templates')
CALL_TYPES = {'real': '真人', 'ai': 'AI'}
PARTIES = {'user': '用户', 'anchor': '主播'}
ASSETS = {
    'match_card': (ASSET_MATCH_CARD, 'match_card_num', '匹配卡', 'match card'),
    'call_card': (ASSET_CALL_CARD, 'call_card_num', '通话卡', 'call card'),
    'diamond': (ASSET_DIAMOND, 'balance', '钻石', 'diamond'),
}
OTHER_REASONS = {
    'user_manual': '用户手动挂断',
    'anchor_manual': '主播手动挂断',
    'playback_completed': '录播播放结束',
    'client_end_unclassified': '客户端结束（未上报具体原因）',
    'legacy_unknown': '历史记录未保存原因',
}
ABNORMAL_REASONS = {
    'timeout': '响铃超时（未接听）',
    'unavailable': '对方不可达',
    'insufficient_balance': '余额不足',
    'heartbeat_expired': '心跳超时',
    'participant_left': '参与者离开通话房间',
    'client_disconnected': '客户端断开连接',
    'client_abandoned': '客户端退出通话',
    'client_error': '客户端通话异常',
    'client_timeout': '客户端等待超时',
    'playback_failed': '录播播放失败',
    'renew_failed': '续费失败',
    'renewal_livekit_unavailable': '续费时通话服务不可用',
    'renewal_subscription_missing': '续费时音视频订阅权限未恢复',
    'renewal_tracks_missing': '续费时缺少音视频轨道',
    'enable_subscriptions': '订阅音视频失败',
    'enable_subscriptions_timeout': '订阅音视频超时',
    'verify_participants': '参与者音视频状态校验失败',
    'verify_participants_timeout': '参与者音视频状态校验超时',
    'first_debit': '首次扣费失败',
    'first_debit_timeout': '首次扣费超时',
    'confirm_media': '音视频确认失败',
    'confirm_media_timeout': '音视频确认超时',
    'publish_tracks': '音视频轨道发布失败',
    'publish_tracks_timeout': '音视频轨道发布超时',
    'payment_acknowledgement': '支付确认失败',
    'payment_acknowledgement_timeout': '支付确认超时',
    'renewal': '续费阶段异常',
    'renewal_timeout': '续费阶段超时',
    'media_failed': '音视频连接失败',
    'service_restart': '通话服务重启（结束时间未知）',
    'server_error': '通话服务异常',
}
REASONS = OTHER_REASONS | ABNORMAL_REASONS
REASON_FILTERS = {
    'user_manual': OTHER_REASONS['user_manual'],
    'anchor_manual': OTHER_REASONS['anchor_manual'],
    'abnormal': '异常挂断（全部）',
    **ABNORMAL_REASONS,
    **{code: OTHER_REASONS[code] for code in ('playback_completed', 'client_end_unclassified', 'legacy_unknown')},
    'unreported': '未记录挂断',
}


def _records():
    c, rtc, sim = legacy_calls.c, legacy_realtime.c, legacy_simulated.c
    is_real = c.call_type.in_((4, 5))
    is_match = c.call_type.in_((2, 5))
    audited = select(
        CallAudit.id, CallAudit.user_id, CallAudit.anchor_id, CallAudit.call_type, CallAudit.dialed_by,
        CallAudit.ended_by, CallAudit.end_reason, CallAudit.dialed_at, CallAudit.ended_at,
        CallAudit.duration_seconds, CallAudit.connection_ms, literal(False).label('legacy'), CallAudit.tracks_assets,
        func.coalesce(CallAudit.is_match, rtc.is_match, is_match).label('is_match'),
        literal(None, type_=sim.billing_period.type).label('billing_period'),
        literal(None, type_=sim.free_seconds.type).label('free_seconds'),
        literal(None, type_=sim.paid_until.type).label('paid_until'),
    ).outerjoin(legacy_realtime, rtc.session_id == CallAudit.rtc_session_id).outerjoin(
        legacy_calls, c.id == CallAudit.call_id,
    )
    historical = select(
        c.id, c.user_id, c.anchor_id, case((is_real, 'real'), else_='ai').label('call_type'),
        case((~is_real | (rtc.caller_id == c.user_id), 'user'),
             (rtc.caller_id == c.anchor_id, 'anchor')).label('dialed_by'),
        literal(None, type_=CallAudit.ended_by.type).label('ended_by'),
        case((c.is_ended.is_(True), 'legacy_unknown')).label('end_reason'),
        c.created_time.label('dialed_at'), case((c.is_ended.is_(True), c.updated_time)).label('ended_at'),
        literal(None, type_=CallAudit.duration_seconds.type).label('duration_seconds'),
        literal(None, type_=CallAudit.connection_ms.type).label('connection_ms'),
        literal(True).label('legacy'), literal(False).label('tracks_assets'), is_match.label('is_match'),
        sim.billing_period, sim.free_seconds, sim.paid_until,
    ).select_from(legacy_calls.outerjoin(legacy_realtime, rtc.call_id == c.id)
                  .outerjoin(legacy_simulated, sim.call_id == c.id)).where(
        c.call_type.in_((0, 1, 2, 4, 5)),
        or_(sim.billing_period.is_(None), sim.billing_period > 0),
        or_(rtc.billing_period.is_(None), rtc.billing_period != 1, rtc.applied_period == 1),
        ~select(CallAudit.id).where(CallAudit.call_id == c.id).exists(),
    )
    return union_all(audited, historical).subquery()


def _legacy_duration(row):
    if row.dialed_at is None or row.ended_at is None:
        return None
    if row.billing_period and row.paid_until:
        # Mirror the API's playback duration: exclude unpaid gaps between segments.
        first = row.free_seconds or 60
        period = first if row.billing_period == 1 else 60
        completed = 0 if row.billing_period == 1 else first + (row.billing_period - 2) * 60
        period_start = row.paid_until - timedelta(seconds=period)
        return int(completed + max(0, (min(row.ended_at, row.paid_until) - period_start).total_seconds()))
    return max(0, int((row.ended_at - row.dialed_at).total_seconds()))


def _csrf_token(request):
    return refund_csrf_token(request, 'call-refund')


def _asset_totals():
    debit = and_(Transaction.amount < 0, Transaction.transaction_type.in_((TRANSACTION_CALL, TRANSACTION_MATCH)))
    refund = and_(Transaction.amount > 0, Transaction.transaction_type == TRANSACTION_REFUND)
    return (select(CallAuditTransaction.call_audit_id, Transaction.asset_type,
                   func.sum(case((debit, -Transaction.amount), else_=0)).label('charged'),
                   func.sum(case((refund, Transaction.amount), else_=0)).label('refunded'))
            .select_from(CallAuditTransaction).join(Transaction)
            .join(CallAudit, CallAudit.id == CallAuditTransaction.call_audit_id)
            .where(Transaction.user_id == CallAudit.user_id)
            .group_by(CallAuditTransaction.call_audit_id, Transaction.asset_type))


def _format_record(row, totals):
    seconds = _legacy_duration(row) if row.legacy else row.duration_seconds
    assets = {}
    if row.tracks_assets:
        for slug, (asset_type, _, label, _) in ASSETS.items():
            charged, refunded = totals.get((row.id, asset_type), (0, 0))
            assets[slug] = {'charged': charged, 'refunded': refunded, 'label': label,
                            'available': max(0, charged - refunded) if row.end_reason else 0}
    return {
        'id': row.id, 'assets': assets, 'is_match': '—' if row.is_match is None else ('是' if row.is_match else '否'),
        'user_id': row.user_id, 'anchor_id': row.anchor_id,
        'call_type': CALL_TYPES[row.call_type], 'dialed_by': PARTIES.get(row.dialed_by, '—'),
        'ended_by': PARTIES.get(row.ended_by, '—'),
        'end_reason': REASONS.get(row.end_reason, row.end_reason or '未记录挂断'),
        'dialed_at': display_time(row.dialed_at), 'ended_at': display_time(row.ended_at),
        'connection_duration': '—' if row.connection_ms is None else f'{row.connection_ms / 1000:.3f} 秒',
        'duration': '—' if seconds is None else f'{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}',
    }


@router.get('/admin/call_records', response_class=HTMLResponse)
async def call_records(
    request: Request, db: AsyncSession = Depends(get_db),
    user_id: str = Query('', pattern=r'^[0-9]{0,10}$'),
    anchor_id: str = Query('', pattern=r'^[0-9]{0,10}$'),
    call_type: str = Query(''), end_reason: str = Query(''),
    start_date: str = Query(''), end_date: str = Query(''),
    page: int = Query(1, ge=1, le=2_147_483_647), page_size: str = Query('20'),
    custom_page_size: str | None = Query(None),
):
    page, page_size, offset = get_page_params(page, page_size, custom_page_size)
    filters = dict(user_id=user_id, anchor_id=anchor_id, call_type=call_type, end_reason=end_reason,
                   start_date=start_date, end_date=end_date)
    records = _records()
    c = records.c
    conditions = []
    for column, value in ((c.user_id, user_id), (c.anchor_id, anchor_id)):
        if value:
            if not 0 < int(value) <= 2_147_483_647:
                raise HTTPException(422, '用户 ID 和主播 ID 必须是有效的正整数')
            conditions.append(column == int(value))
    if call_type:
        if call_type not in CALL_TYPES:
            raise HTTPException(422, '无效的通话类型')
        conditions.append(c.call_type == call_type)
    if end_reason:
        if end_reason not in REASON_FILTERS:
            raise HTTPException(422, '无效的挂断原因')
        if end_reason == 'abnormal':
            conditions.append(and_(c.end_reason.is_not(None), c.end_reason.not_in(tuple(OTHER_REASONS))))
        elif end_reason == 'unreported':
            conditions.append(c.end_reason.is_(None))
        else:
            conditions.append(c.end_reason == end_reason)
    start_at, stop_at = date_range(start_date, end_date)
    if start_at:
        conditions.append(c.dialed_at >= start_at)
    if stop_at:
        conditions.append(c.dialed_at < stop_at)

    total = await db.scalar(select(func.count()).select_from(records).where(*conditions))
    total_pages = 1 if page_size is None else (total + page_size - 1) // page_size
    page = min(page, total_pages or 1)
    query = select(records).where(*conditions).order_by(c.dialed_at.desc().nulls_last(), c.legacy, c.id.desc())
    if page_size is not None:
        query = query.offset(offset).limit(page_size)
    rows = (await db.execute(query)).all()

    audit_ids = [row.id for row in rows if row.tracks_assets]
    totals = {}
    if audit_ids:
        for entry in await db.execute(_asset_totals().where(CallAuditTransaction.call_audit_id.in_(audit_ids))):
            totals[entry.call_audit_id, entry.asset_type] = (entry.charged, entry.refunded)

    def page_link(number):
        return '?' + urlencode({k: v for k, v in filters.items() if v} | {
            'page': number, 'page_size': 'all' if page_size is None else page_size,
        })

    return templates.TemplateResponse(request, 'call_records.html', {
        'active_menu': 'call_records', 'filters': filters, 'call_types': CALL_TYPES, 'reasons': REASON_FILTERS,
        'records': [_format_record(row, totals) for row in rows],
        'page_data': {
            'page': page, 'page_size': page_size,
            'page_size_value': 'all' if page_size is None else str(page_size),
            'total': total, 'total_pages': total_pages,
        },
        'asset_slugs': tuple(ASSETS), 'refund_csrf': _csrf_token(request),
        'previous_url': page_link(page - 1) if page > 1 else None,
        'next_url': page_link(page + 1) if page < total_pages else None,
    })


@router.post('/admin/api/call_records/{audit_id}/refund/{asset}')
async def refund_call_asset(
    request: Request,
    asset: Literal['match_card', 'call_card', 'diamond'],
    audit_id: int = Path(gt=0, le=2_147_483_647),
    csrf: str = Body(embed=True),
    amount: int | None = Body(None, strict=True, gt=0, le=MAX_WALLET_VALUE),
    expected_available: int | None = Body(None, strict=True, gt=0),
    db: AsyncSession = Depends(get_db),
    admin: str = Depends(require_login),
):
    if not hmac.compare_digest(_csrf_token(request).encode(), csrf.encode()):
        raise HTTPException(403, '操作校验失败，请刷新页面后重试')
    if asset == 'diamond':
        if amount is None or expected_available is None:
            raise HTTPException(422, '请输入要退还的钻石数量，并提供页面显示的可退数量')
    elif amount is not None or expected_available is not None:
        raise HTTPException(422, '匹配卡和通话卡仅支持退还全部剩余数量')
    asset_type, field, label, english_label = ASSETS[asset]
    if db.get_bind().dialect.name == 'sqlite':
        # FOR UPDATE is ignored on SQLite; acquire its writer lock before reading the balance of this call.
        await db.execute(update(CallAudit).where(CallAudit.id == audit_id).values(id=CallAudit.id))
    audit = await db.scalar(select(CallAudit).where(CallAudit.id == audit_id).with_for_update())
    if audit is None:
        raise HTTPException(404, '通话记录不存在')
    if not audit.end_reason or not audit.tracks_assets:
        raise HTTPException(409, '仅支持退还已结束且有完整扣费流水的通话')
    totals = (await db.execute(_asset_totals().where(
        CallAuditTransaction.call_audit_id == audit.id, Transaction.asset_type == asset_type,
    ))).one_or_none()
    available = totals.charged - totals.refunded if totals else 0
    if asset == 'diamond':
        check_diamond_refund(amount, expected_available, available)
    elif available <= 0:
        raise HTTPException(409, '没有可退还的资产，可能已经退还')
    refund_amount = amount if amount is not None else available
    transaction = await create_refund(db, user_id=audit.user_id, asset_type=asset_type, field=field,
                                      amount=refund_amount, label=label, english_label=english_label,
                                      reason='通话', english_reason='Call')
    db.add(CallAuditTransaction(call_audit_id=audit.id, transaction=transaction, refunded_by=admin))
    await db.commit()
    return {'code': 200, 'msg': f'已退还 {refund_amount} {label}', 'data': {'amount': refund_amount}}
