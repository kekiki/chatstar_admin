"""Read-only reconciliation for the API-owned appointment and earnings ledgers."""
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Query, Request
from fastapi.templating import Jinja2Templates
from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from routers.record_dates import display_time

router = APIRouter()
templates = Jinja2Templates(directory='templates')

REASONS = {
    'completed': '有效通话结算', 'free_cancel': '提前取消', 'late_cancel': '临时取消（未达到扣款条件）',
    'late_cancel_forfeited': '用户在开场前不足 5 分钟主动取消，预付不退',
    'late_cancel_ready': '临时取消（主播已就绪，旧规则）', 'guest_no_show': '用户缺席，主播已等满宽限期',
    'host_no_show': '主播缺席', 'host_cancelled': '主播取消或账号不可用',
    'no_evidence': '无足够履约证据，已退款', 'media_not_connected': '没有可核验的有效通话时长',
    'host_unavailable': '主播收益账户不可结算，已退款', 'account_deleted': '用户账户已删除',
}


@router.get('/admin/booking_records')
async def booking_records(request: Request, booking_id: str = Query('', pattern=r'^(?:[a-f0-9]{32})?$'),
                          db: AsyncSession = Depends(get_db)):
    booking = None
    error = None
    if booking_id:
        connection = await db.connection()

        def has_live_schema(conn):
            inspector = inspect(conn)
            return inspector.has_table('host_appointments') and 'charged_diamonds' in {
                c['name'] for c in inspector.get_columns('host_appointments')
            }

        if not await connection.run_sync(has_live_schema):
            error = '预约结算表尚未迁移，请先升级 API。'
        else:
            result = await db.execute(text('''
                SELECT b.id, b.status, b.resolution, b.sandbox, b.starts_at, b.settled_at,
                       b.minutes, b.minute_price, b.charged_diamonds, b.rtc_session_id,
                       b.hold_transaction_id, hold.amount AS hold_amount,
                       b.refund_transaction_id, refund.amount AS refund_amount,
                       b.host_seen_at, b.host_wait_since, b.guest_seen_at, b.guest_wait_since,
                       guest.user_id AS guest_user_id, host.user_id AS host_user_id,
                       audit.id AS audit_id, audit.end_reason, audit.duration_seconds,
                       e.id AS earning_id, e.diamonds AS earning_base, e.share_bps, e.net_revenue_bps,
                       e.diamonds_per_usd, e.usd_micros, e.guild_membership_id, reversal.id AS reversal_id
                FROM host_appointments b
                LEFT JOIN app_users guest ON b.guest_id = guest.id
                LEFT JOIN app_users host ON b.host_id = host.id
                LEFT JOIN app_transactions hold ON b.hold_transaction_id = hold.id
                LEFT JOIN app_transactions refund ON b.refund_transaction_id = refund.id
                LEFT JOIN call_audits audit ON b.rtc_session_id = audit.rtc_session_id
                LEFT JOIN host_earnings e ON e.source_key = :source
                LEFT JOIN host_earnings reversal ON reversal.reversal_of = e.id
                WHERE b.id = :booking_id
            '''), {'booking_id': booking_id, 'source': f'booking:{booking_id}'})
            match = result.mappings().one_or_none()
            if match is None:
                error = '没有找到该预约单。'
            else:
                booking = dict(match)
                for name in ('starts_at', 'settled_at', 'host_seen_at', 'host_wait_since',
                             'guest_seen_at', 'guest_wait_since'):
                    value = booking[name]
                    booking[name] = display_time(datetime.fromtimestamp(value, timezone.utc)) if value else '—'
                reason = booking['resolution']
                booking['reason'] = REASONS.get(reason, reason or '尚未结算')
                booking['earning_usd'] = (f"{booking['usd_micros'] / 1_000_000:.6f}"
                                          if booking['usd_micros'] is not None else '—')
                booking['effective_share'] = (f"{booking['share_bps'] * booking['net_revenue_bps'] / 1_000_000:g}%"
                                               if booking['share_bps'] is not None else '—')
    return templates.TemplateResponse(request=request, name='booking_records.html', context={
        'active_menu': 'booking_records', 'booking_id': booking_id, 'booking': booking, 'error': error,
    })
