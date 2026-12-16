"""Standalone admin for the host USD tables migrated by chatstar_api."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import re
from secrets import randbelow
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.message import ChatMessage, SYSTEM_USER_ID
from routers.auth import require_login

router = APIRouter(prefix='/admin/host-settlement')
templates = Jinja2Templates(directory='templates')
Admin = Annotated[str, Depends(require_login)]
DB = Annotated[AsyncSession, Depends(get_db)]
SETTLEMENT_TZ = ZoneInfo('Asia/Shanghai')
MICROS_PER_CENT = 10_000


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


async def lock_config(db):
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(text('UPDATE host_settlement_config SET recruiting = recruiting WHERE id = 1'))
    if not await row(db, 'SELECT id FROM host_settlement_config WHERE id = 1' + lock(db)):
        raise HTTPException(409, '结算配置未初始化')


def final_due_on(requested_at):
    # Shared timestamps are naive UTC. The next monthly payment date is in UTC+8.
    if isinstance(requested_at, str):  # SQLite text queries return strings for TIMESTAMP.
        requested_at = datetime.fromisoformat(requested_at)
    local = requested_at.replace(tzinfo=timezone.utc).astimezone(SETTLEMENT_TZ).date()
    next_month = (local.replace(day=1) + timedelta(days=32)).replace(day=1)
    return next_month.replace(day=10).isoformat()


def signed_time(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    return value.replace(tzinfo=timezone.utc).astimezone(SETTLEMENT_TZ).strftime('%Y-%m-%d %H:%M:%S')


templates.env.filters['signed_time'] = signed_time


@router.get('')
async def index(request: Request, admin: Admin, db: DB,
                tab: Literal['applications', 'payouts', 'earnings'] = 'applications',
                page: int = Query(1, ge=1, le=10000), search: int | None = Query(None, ge=1)):
    config = await row(db, 'SELECT * FROM host_settlement_config WHERE id = 1')
    limit = {'offset': (page - 1) * 50, 'search': search}
    queries = {
        'applications': '''SELECT a.*, u.nickname, h.nickname AS host_nickname,
            accepted.version AS signed_version, accepted.accepted_at AS signed_at,
            accepted.sha256 AS signed_sha256 FROM host_applications a
            LEFT JOIN host_agreement_acceptances accepted ON accepted.account_id = a.account_id
                AND accepted.user_id = a.user_id AND accepted.version = (
                    SELECT record.version FROM host_agreement_acceptances record
                    JOIN host_agreements g ON g.version = record.version AND g.sha256 = record.sha256
                    WHERE record.account_id = a.account_id AND record.user_id = a.user_id
                    ORDER BY record.accepted_at DESC LIMIT 1
                )
            LEFT JOIN app_users u ON a.account_id = u.id AND a.user_id = u.user_id
            LEFT JOIN app_users h ON h.id = a.host_account_id AND h.user_id = a.host_user_id
            WHERE (CAST(:search AS BIGINT) IS NULL OR a.user_id = :search OR a.host_user_id = :search)
            ORDER BY CASE WHEN a.status = 'exiting' THEN 0 WHEN a.status = 'pending' THEN 1 WHEN a.status = 'approved' THEN 2 ELSE 3 END,
                a.updated_at DESC, a.account_id DESC''',
        'payouts': '''SELECT p.*, COALESCE(a.host_user_id, a.user_id) AS user_id FROM host_payouts p
            JOIN host_applications a ON COALESCE(a.host_account_id, a.account_id) = p.account_id
            WHERE (CAST(:search AS BIGINT) IS NULL OR a.user_id = :search OR a.host_user_id = :search)
            ORDER BY CASE WHEN p.status = 'paid' THEN 1 ELSE 0 END, p.is_final DESC, p.month DESC, p.id DESC''',
        'earnings': '''SELECT e.*, COALESCE(a.host_user_id, a.user_id) AS user_id, a.status AS host_status, reversal.id AS adjustment_id FROM host_earnings e
            JOIN host_applications a ON COALESCE(a.host_account_id, a.account_id) = e.account_id
            LEFT JOIN host_earnings reversal ON reversal.reversal_of = e.id
            WHERE e.recognized_at IS NOT NULL AND (CAST(:search AS BIGINT) IS NULL OR a.user_id = :search OR a.host_user_id = :search)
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
    await lock_config(db)
    if recruiting and not await row(db, '''SELECT g.version FROM host_agreements g
            JOIN host_settlement_config c ON c.agreement_version = g.version WHERE c.id = 1'''):
        raise HTTPException(409, '请先发布主播合作协议，才能开放招募')
    await db.execute(text('''UPDATE host_settlement_config SET recruiting = :recruiting,
        diamonds_per_usd = COALESCE(:rate, diamonds_per_usd) WHERE id = 1'''),
        {'recruiting': recruiting, 'rate': diamonds_per_usd})
    await db.commit()
    return redirect('applications')


async def new_host_identity(db, account_id, app):
    # review() holds the settlement config lock, serializing allocations in the
    # nine-digit range. Legacy app_users tables lack a unique user_id constraint.
    # No login credentials, original nickname/avatar, wallet, or social history are copied.
    for _ in range(12):
        uid = 100_000_000 + randbelow(900_000_000)
        created = await row(db, '''INSERT INTO app_users (user_id, package_name, nickname, country, created_time,
            birthday, age, gender, language_name, language_code, is_anchor, is_real, is_review,
            balance, total, call_card_num, match_card_num, chat_card_num, follow_count, fans_count, like_count,
            call_price, is_reward_received)
            SELECT :uid, package_name, :nickname, :country, :created, birthday, age, gender, language_name,
            language_code, TRUE, TRUE, FALSE, 0, 0, 0, 0, 0, 0, 0, 0, 3600, TRUE
            FROM app_users WHERE id = :id
                AND NOT EXISTS (SELECT 1 FROM app_users WHERE user_id = :uid)
                AND NOT EXISTS (SELECT 1 FROM host_applications WHERE host_user_id = :uid)
            RETURNING id''',
                            uid=uid, nickname=f'Host {uid}', country=app['country'][:64],
                            created=int(datetime.now(timezone.utc).timestamp()), id=account_id)
        if created:
            return created['id'], uid
    raise HTTPException(503, '暂时无法分配主播号，请重试')


@router.post('/applications/{account_id}')
async def review(account_id: int, request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                 action: Literal['approve', 'reject', 'activate', 'pause', 'resume'] = Form(...),
                 verified: bool = Form(False), paypal_email: str | None = Form(None, max_length=254)):
    check_csrf(request, csrf)
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(text('UPDATE app_users SET is_anchor = is_anchor WHERE id = :id'), {'id': account_id})
    user = await row(db, 'SELECT id, user_id, is_anchor, is_review, language_code FROM app_users WHERE id = :id' + lock(db), id=account_id)
    app = await row(db, 'SELECT * FROM host_applications WHERE account_id = :id' + lock(db), id=account_id)
    if not app or not user or user['user_id'] != app['user_id']:
        raise HTTPException(404, '主播账号不存在')
    transitions = {'approve': ('pending', 'approved'), 'reject': ('pending', 'rejected'),
                   'activate': ('approved', 'active'), 'pause': ('active', 'paused'), 'resume': ('paused', 'active')}
    before, after = transitions[action]
    if action in ('approve', 'activate') and app['status'] == 'active' and app['host_account_id']:
        return redirect('applications')  # Idempotent after successful provisioning.
    if app['status'] != before:
        raise HTTPException(409, '申请状态已变化，请刷新后重试')
    # Only applications submitted by the old form go through legacy pre-approval.
    one_step = action == 'approve' and app['paypal_agreement_version'] is not None
    provisioning = one_step or action == 'activate'
    if provisioning:
        after = 'active'
    if action in ('pause', 'resume') and app['host_account_id'] is not None:
        # Gift and RTC billing lock the hosted profile, not the credential owner.
        # Hold that same lock until the status change commits.
        host = await row(db, 'SELECT is_anchor FROM app_users WHERE id = :id AND user_id = :uid' + lock(db),
                         id=app['host_account_id'], uid=app['host_user_id'])
        if action == 'resume' and (not host or not host['is_anchor']):
            raise HTTPException(409, '独立主播号不存在')
    if provisioning or action == 'resume':
        await lock_config(db)
        config = await row(db, 'SELECT diamonds_per_usd, agreement_version FROM host_settlement_config WHERE id = 1')
        if not config or not config['diamonds_per_usd']:
            raise HTTPException(409, '请先设置钻石 / USD 记账比例')
        if provisioning:
            version = config['agreement_version']
            if not await row(db, '''SELECT s.version FROM host_agreement_acceptances s
                    JOIN host_agreements g ON g.version = s.version AND g.sha256 = s.sha256
                    WHERE s.account_id = :id AND s.user_id = :user_id AND s.version = :version''',
                             id=account_id, user_id=app['user_id'], version=version):
                raise HTTPException(409, '申请未签署当前版本合作协议，请联系申请人确认')
            if app['paypal_agreement_version'] != version:
                raise HTTPException(409, 'PayPal 收款确认与当前版本协议不一致，请联系申请人确认')
        if not verified or not app['paypal_email'] or app['paypal_email'] != paypal_email:
            raise HTTPException(409, '请核验年龄、本人身份和当前 PayPal 收款账号后再开通')
        if user['is_review'] or (provisioning and user['is_anchor']):
            raise HTTPException(409, '不能把审核账号或现有主播通过该入口首次开通')
        if provisioning:
            if app['host_account_id'] is not None:
                raise HTTPException(409, '该申请已绑定主播号')
            host_id, host_uid = await new_host_identity(db, account_id, app)
            await db.execute(text('''UPDATE host_applications SET host_account_id = :host_id,
                host_user_id = :host_uid WHERE account_id = :id'''),
                {'id': account_id, 'host_id': host_id, 'host_uid': host_uid})
            # Write the inbox message in the same transaction as activation. The
            # API worker delivers it after commit, including on a later reconnect.
            content = (
                '你的主播申请已通过，主播号已开通。可在「我的」切换主播身份，或打开「成为主播」查看结果。'
                if (user['language_code'] or '').lower().startswith('zh') else
                'Your host application was approved and your host profile is active. '
                'Go to Me to switch profiles or open Become a Host to view the result.'
            )
            db.add(ChatMessage(msg_no=uuid4().hex, sender_id=SYSTEM_USER_ID, receiver_id=app['user_id'],
                               msg_type='text', content=content, created_time=int(datetime.now(timezone.utc).timestamp()),
                               replay_on_reconnect=True))
        elif app['host_account_id'] is None:
            await db.execute(text('UPDATE app_users SET is_anchor = TRUE, is_real = TRUE WHERE id = :id'),
                             {'id': account_id})
    await db.execute(text('''UPDATE host_applications SET status = :status, updated_at = :now,
        reviewed_by = :admin WHERE account_id = :id'''), {'status': after, 'now': now(), 'admin': admin, 'id': account_id})
    await db.commit()
    return redirect('applications')


@router.post('/applications/{account_id}/exit')
async def exit_host(account_id: int, request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                    action: Literal['stop', 'finalize'] = Form(...), confirmed: bool = Form(...)):
    check_csrf(request, csrf)
    if not confirmed:
        raise HTTPException(422, '请先确认退出操作')
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(text('UPDATE app_users SET is_anchor = is_anchor WHERE id = :id'), {'id': account_id})
    user = await row(db, 'SELECT user_id FROM app_users WHERE id = :id' + lock(db), id=account_id)
    app = await row(db, 'SELECT * FROM host_applications WHERE account_id = :id' + lock(db), id=account_id)
    if not app or (user and user['user_id'] != app['user_id']):
        raise HTTPException(404, '主播记录不存在')
    settlement_id = app['host_account_id'] if app['host_account_id'] is not None else account_id
    settlement_uid = app['host_user_id'] if app['host_user_id'] is not None else app['user_id']
    if settlement_id != account_id:
        await row(db, 'SELECT id FROM app_users WHERE id = :id AND user_id = :uid' + lock(db),
                  id=settlement_id, uid=settlement_uid)
    if app['status'] == 'exited':
        return redirect('payouts')
    if action == 'stop' and app['status'] == 'exiting':
        return redirect('applications')
    expected = ('active', 'paused', 'closed') if action == 'stop' else ('exiting',)
    if app['status'] not in expected:
        raise HTTPException(409, '当前状态不能执行此操作')
    await lock_config(db)
    if action == 'stop':
        await db.execute(text('''UPDATE host_applications SET status = 'exiting', exit_requested_at = :at,
            updated_at = :at, reviewed_by = :admin WHERE account_id = :id'''),
            {'id': account_id, 'at': now(), 'admin': admin})
        await db.commit()
        return redirect('applications')

    # Lock the account before checking the meter: a new call cannot open or debit
    # concurrently. Do not lock a meter row (RTC acquires it before user locks).
    inflight = await row(db, '''SELECT session_id FROM realtime_call_billing
        WHERE opened = TRUE AND finished = FALSE AND (caller_id = :user_id OR callee_id = :user_id)
        LIMIT 1''', user_id=settlement_uid)
    amounts = await row(db, '''SELECT
        (SELECT COUNT(*) FROM host_earnings WHERE account_id = :id AND recognized_at IS NULL) AS unsettled,
        (SELECT COALESCE(SUM(usd_micros), 0) FROM host_earnings WHERE account_id = :id AND recognized_at IS NOT NULL) AS micros,
        (SELECT COALESCE(SUM(gross_cents), 0) FROM host_payouts WHERE account_id = :id) AS billed''', id=settlement_id)
    if inflight or amounts['unsettled']:
        raise HTTPException(409, '还有通话未结束或收入待确认，请等通话结算后再出账')
    remainder_micros = int(amounts['micros']) - int(amounts['billed']) * MICROS_PER_CENT
    cents = remainder_micros // MICROS_PER_CENT
    if 0 < remainder_micros < MICROS_PER_CENT:
        raise HTTPException(409, '应付金额不足 1 美分，请先人工核对；余额不会清零')
    if cents > 0:
        if not app['paypal_email']:
            raise HTTPException(409, '缺少 PayPal 收款邮箱，请先联系主播核实')
        # The final statement is not a monthly statement. Use a reserved key so
        # the existing (account_id, month) uniqueness also forbids another final.
        await db.execute(text('''INSERT INTO host_payouts (account_id, month, gross_cents, paypal_email,
            due_on, status, is_final, recorded_by) VALUES (:id, 'final', :cents, :email, :due, 'pending', TRUE, :admin)'''),
            {'id': settlement_id, 'cents': cents, 'email': app['paypal_email'],
             'due': final_due_on(app['exit_requested_at']), 'admin': admin})
    await db.execute(text('''UPDATE host_applications SET status = 'exited', updated_at = :at, reviewed_by = :admin
        WHERE account_id = :id'''), {'id': account_id, 'at': now(), 'admin': admin})
    if user and app['host_account_id'] is None:
        await db.execute(text('UPDATE app_users SET is_anchor = FALSE WHERE id = :id'), {'id': account_id})
    await db.commit()
    return redirect('payouts' if cents > 0 else 'applications')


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
                 action: Literal['paid', 'failed', 'held', 'fee'] = Form(...), paypal_reference: str | None = Form(None),
                 fee_usd: str | None = Form(None), gross_cents: int | None = Form(None)):
    check_csrf(request, csrf)
    bill = await row(db, 'SELECT * FROM host_payouts WHERE id = :id' + lock(db), id=payout_id)
    if not bill:
        raise HTTPException(404, '账单不存在')
    if bill['status'] == 'paid' and (action != 'fee' or bill['fee_cents'] is not None):
        raise HTTPException(409, '该笔已登记付款，不可重复登记')
    if action in ('failed', 'held'):
        if action == 'held' and not bill['is_final']:
            raise HTTPException(409, '只有退出结算单可以标记待处理')
        await db.execute(text('UPDATE host_payouts SET status = :status, recorded_by = :admin WHERE id = :id'),
                         {'status': action, 'admin': admin, 'id': payout_id})
    elif action == 'fee':
        fee = parse_fee(fee_usd, bill['gross_cents'])
        if bill['status'] != 'paid' or fee is None:
            raise HTTPException(422, '只能为已付款账单补录实际手续费')
        await db.execute(text('UPDATE host_payouts SET fee_cents = :fee WHERE id = :id'), {'fee': fee, 'id': payout_id})
    else:
        ref = (paypal_reference or '').strip().upper()
        if gross_cents != bill['gross_cents'] or not re.fullmatch(r'[A-Z0-9-]{5,64}', ref):
            raise HTTPException(422, '请核对 USD 发款金额并输入有效的 PayPal 交易号')
        fee = parse_fee(fee_usd, bill['gross_cents'])
        if bill['is_final'] and fee == bill['gross_cents']:
            raise HTTPException(422, '手续费等于全部余额，请联系主播并标记待处理')
        try:
            await db.execute(text('''UPDATE host_payouts SET status = 'paid', paypal_reference = :ref,
                fee_cents = :fee, paid_at = :now, recorded_by = :admin WHERE id = :id'''),
                {'ref': ref, 'fee': fee, 'now': now(), 'admin': admin, 'id': payout_id})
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
    await lock_config(db)
    hit = await row(db, 'SELECT * FROM host_earnings WHERE id = :id' + lock(db), id=earning_id)
    if not hit or hit['kind'] not in ('call', 'gift') or hit['recognized_at'] is None:
        raise HTTPException(404, '找不到已确认的原消费分成')
    app = await row(db, 'SELECT status FROM host_applications WHERE COALESCE(host_account_id, account_id) = :id', id=hit['account_id'])
    if app and app['status'] == 'exited':
        raise HTTPException(409, '退出结算已锁定，请先人工核对，不要改动已出账金额')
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
