"""Standalone admin for the host USD tables migrated by chatstar_api."""
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import hmac
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from routers.auth import require_login

router = APIRouter(prefix='/admin/host-settlement')
templates = Jinja2Templates(directory='templates')
Admin = Annotated[str, Depends(require_login)]
DB = Annotated[AsyncSession, Depends(get_db)]


def usd(cents):
    return format(Decimal(cents or 0) / 100, ',.2f')


templates.env.filters['usd'] = usd


def now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def csrf_token(request):
    return hashlib.sha256(('host-settlement:' + request.cookies.get('admin_token', '')).encode()).hexdigest()


def check_csrf(request, token):
    if not request.cookies.get('admin_token') or not hmac.compare_digest(csrf_token(request), token):
        raise HTTPException(403, '操作校验失败，请刷新页面后重试')


def redirect(tab):
    return RedirectResponse(f'/admin/host-settlement?tab={tab}', status_code=303)


async def row(db, sql, **args):
    return (await db.execute(text(sql), args)).mappings().one_or_none()


def lock(db):
    return '' if db.get_bind().dialect.name == 'sqlite' else ' FOR UPDATE'


@router.get('')
async def index(request: Request, admin: Admin, db: DB,
                tab: Literal['applications', 'payouts', 'earnings'] = 'applications',
                page: int = Query(1, ge=1, le=10000), search: int | None = Query(None, ge=1)):
    config = await row(db, 'SELECT * FROM host_settlement_config WHERE id = 1')
    limit = {'offset': (page - 1) * 50, 'search': search}
    queries = {
        'applications': '''SELECT a.*, u.nickname FROM host_applications a
            LEFT JOIN app_users u ON a.account_id = u.id AND a.user_id = u.user_id
            WHERE (CAST(:search AS BIGINT) IS NULL OR a.user_id = :search)
            ORDER BY CASE WHEN a.status = 'pending' THEN 0 WHEN a.status = 'approved' THEN 1 ELSE 2 END,
                a.updated_at DESC, a.account_id DESC''',
        'payouts': '''SELECT p.*, a.user_id FROM host_payouts p JOIN host_applications a ON a.account_id = p.account_id
            WHERE (CAST(:search AS BIGINT) IS NULL OR a.user_id = :search)
            ORDER BY CASE WHEN p.status = 'paid' THEN 1 ELSE 0 END, p.month DESC, p.id DESC''',
        'earnings': '''SELECT e.*, a.user_id, reversal.id AS adjustment_id FROM host_earnings e
            JOIN host_applications a ON a.account_id = e.account_id
            LEFT JOIN host_earnings reversal ON reversal.reversal_of = e.id
            WHERE e.recognized_at IS NOT NULL AND (CAST(:search AS BIGINT) IS NULL OR a.user_id = :search)
            ORDER BY e.recognized_at DESC, e.id DESC''',
    }
    records = (await db.execute(text(queries[tab] + ' LIMIT 51 OFFSET :offset'), limit)).mappings().all()
    return templates.TemplateResponse(request, 'host_settlement.html', {
        'active_menu': 'host-settlement', 'tab': tab, 'page': page, 'search': search, 'has_more': len(records) > 50,
        'records': records[:50], 'config': config, 'csrf': csrf_token(request),
    }, headers={'Cache-Control': 'no-store'})


@router.post('/config')
async def configure(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                    recruiting: bool = Form(False), diamonds_per_usd: int | None = Form(None, ge=1, le=1_000_000_000)):
    check_csrf(request, csrf)
    await db.execute(text('''UPDATE host_settlement_config SET recruiting = :recruiting,
        diamonds_per_usd = COALESCE(:rate, diamonds_per_usd) WHERE id = 1'''),
        {'recruiting': recruiting, 'rate': diamonds_per_usd})
    await db.commit()
    return redirect('applications')


@router.post('/applications/{account_id}')
async def review(account_id: int, request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                 action: Literal['approve', 'reject', 'activate', 'pause', 'resume'] = Form(...),
                 verified: bool = Form(False), paypal_email: str | None = Form(None, max_length=254)):
    check_csrf(request, csrf)
    user = await row(db, 'SELECT id, user_id, is_anchor, is_review FROM app_users WHERE id = :id' + lock(db), id=account_id)
    app = await row(db, 'SELECT * FROM host_applications WHERE account_id = :id' + lock(db), id=account_id)
    if not app or not user or user['user_id'] != app['user_id']:
        raise HTTPException(404, '主播账号不存在')
    transitions = {'approve': ('pending', 'approved'), 'reject': ('pending', 'rejected'),
                   'activate': ('approved', 'active'), 'pause': ('active', 'paused'), 'resume': ('paused', 'active')}
    before, after = transitions[action]
    if app['status'] != before:
        raise HTTPException(409, '申请状态已变化，请刷新后重试')
    if action in ('activate', 'resume'):
        config = await row(db, 'SELECT diamonds_per_usd FROM host_settlement_config WHERE id = 1')
        if not config or not config['diamonds_per_usd']:
            raise HTTPException(409, '请先设置钻石 / USD 记账比例')
        if not verified or not app['paypal_email'] or app['paypal_email'] != paypal_email:
            raise HTTPException(409, '请核验年龄、身份、协议和当前 PayPal 收款账号后再开通')
        if user['is_review'] or (action == 'activate' and user['is_anchor']):
            raise HTTPException(409, '不能把审核账号或现有主播通过该入口首次开通')
        await db.execute(text('UPDATE app_users SET is_anchor = TRUE, is_real = TRUE WHERE id = :id'), {'id': account_id})
    await db.execute(text('''UPDATE host_applications SET status = :status, updated_at = :now,
        reviewed_by = :admin WHERE account_id = :id'''), {'status': after, 'now': now(), 'admin': admin, 'id': account_id})
    await db.commit()
    return redirect('applications')


def parse_fee(value, gross):
    if value is None or not value.strip():
        return None
    value = value.strip()
    if not re.fullmatch(r'[0-9]{1,12}(?:\.[0-9]{1,2})?', value):
        raise HTTPException(422, '手续费须为最多两位小数的 USD 金额')
    cents = int(Decimal(value) * 100)
    if cents > gross:
        raise HTTPException(422, '手续费不能超过发款金额')
    return cents


@router.post('/payouts/{payout_id}')
async def payout(payout_id: int, request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                 action: Literal['paid', 'failed', 'fee'] = Form(...), paypal_reference: str | None = Form(None),
                 fee_usd: str | None = Form(None), gross_cents: int | None = Form(None)):
    check_csrf(request, csrf)
    bill = await row(db, 'SELECT * FROM host_payouts WHERE id = :id' + lock(db), id=payout_id)
    if not bill:
        raise HTTPException(404, '账单不存在')
    if bill['status'] == 'paid' and (action != 'fee' or bill['fee_cents'] is not None):
        raise HTTPException(409, '该笔已登记付款，不可重复登记')
    if action == 'failed':
        await db.execute(text("UPDATE host_payouts SET status = 'failed', recorded_by = :admin WHERE id = :id"),
                         {'admin': admin, 'id': payout_id})
    elif action == 'fee':
        fee = parse_fee(fee_usd, bill['gross_cents'])
        if bill['status'] != 'paid' or fee is None:
            raise HTTPException(422, '只能为已付款账单补录实际手续费')
        await db.execute(text('UPDATE host_payouts SET fee_cents = :fee WHERE id = :id'), {'fee': fee, 'id': payout_id})
    else:
        ref = (paypal_reference or '').strip().upper()
        if gross_cents != bill['gross_cents'] or not re.fullmatch(r'[A-Z0-9-]{5,64}', ref):
            raise HTTPException(422, '请核对 USD 发款金额并输入有效的 PayPal 交易号')
        try:
            await db.execute(text('''UPDATE host_payouts SET status = 'paid', paypal_reference = :ref,
                fee_cents = :fee, paid_at = :now, recorded_by = :admin WHERE id = :id'''),
                {'ref': ref, 'fee': parse_fee(fee_usd, bill['gross_cents']), 'now': now(), 'admin': admin, 'id': payout_id})
            await db.commit()
        except IntegrityError:
            await db.rollback()
            raise HTTPException(409, '这个 PayPal 交易号已用于另一笔付款') from None
        return redirect('payouts')
    await db.commit()
    return redirect('payouts')


@router.post('/earnings/{earning_id}/reverse')
async def reverse(earning_id: int, request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                  refund_reference: str = Form(..., min_length=1, max_length=128)):
    check_csrf(request, csrf)
    refund_reference = refund_reference.strip()
    if not refund_reference:
        raise HTTPException(422, '请输入能核对到原消费的退款凭证')
    hit = await row(db, 'SELECT * FROM host_earnings WHERE id = :id' + lock(db), id=earning_id)
    if not hit or hit['kind'] not in ('call', 'gift') or hit['recognized_at'] is None:
        raise HTTPException(404, '找不到已确认的原消费分成')
    if db.get_bind().dialect.name != 'sqlite':
        await row(db, 'SELECT id FROM host_settlement_config WHERE id = 1 FOR SHARE')
    try:
        await db.execute(text('''INSERT INTO host_earnings (account_id, source_key, kind, diamonds,
            diamonds_per_usd, usd_micros, recognized_at, reversal_of, refund_reference)
            VALUES (:account, :key, 'refund', :diamonds, :rate, :amount, :now, :original, :ref)'''),
            {'account': hit['account_id'], 'key': f'refund:{earning_id}', 'diamonds': -hit['diamonds'],
             'rate': hit['diamonds_per_usd'], 'amount': -hit['usd_micros'], 'now': now(),
             'original': earning_id, 'ref': refund_reference})
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, '这笔消费已冲正') from None
    return redirect('earnings')
