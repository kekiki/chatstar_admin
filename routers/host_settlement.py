"""Standalone admin for the host USD tables migrated by chatstar_api."""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import hmac
import re
from typing import Annotated, Literal
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from host_signing_config import public_signing_url
from models.message import ChatMessage, SYSTEM_USER_ID
from routers.auth import require_login
from tools import get_page_params

router = APIRouter(prefix='/admin/host-settlement')
templates = Jinja2Templates(directory='templates')
Admin = Annotated[str, Depends(require_login)]
DB = Annotated[AsyncSession, Depends(get_db)]
SETTLEMENT_TZ = ZoneInfo('Asia/Shanghai')
MICROS_PER_CENT = 10_000
SHARE_PERCENT = re.compile(r'(?:[0-9]{1,3}(?:\.[0-9]{1,2})?|\.[0-9]{1,2})')
AGREEMENT_MAX_BYTES = 100_000
AGREEMENT_URL = '/admin/host-settlement/agreement'
REJECTION_REASON_MAX = 500
WEB_SIGNATURE_FILTER = """FROM host_signing_invitations s
    WHERE s.kind = 'personal' AND s.subject_id = a.account_id AND s.user_id = a.user_id
      AND s.email = a.contact_email AND s.agreement_version = g.version AND s.agreement_sha256 = g.sha256
      AND (s.consent_version = 'v2' OR s.signed_paypal_email = a.paypal_email) AND s.signed_at IS NOT NULL
    ORDER BY s.signed_at DESC, s.id DESC LIMIT 1"""
WEB_SIGNATURE_LOOKUP = f"SELECT s.id {WEB_SIGNATURE_FILTER}"
WEB_CONSENT_LOOKUP = f"SELECT s.consent_version {WEB_SIGNATURE_FILTER}"


def usd(cents):
    return format(Decimal(cents or 0) / 100, ',.2f')


def share_percent(bps):
    return format(Decimal(bps) / 100, '.2f')


templates.env.filters['usd'] = usd
templates.env.filters['share_percent'] = share_percent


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


async def ensure_card_income_column(db):
    # The normal database dependency runs migrations, but keeping this small
    # guard here also makes the standalone admin safe against an API that has
    # not restarted yet (and against old admin test databases).
    dialect = db.get_bind().dialect.name
    if dialect == 'sqlite':
        columns = {row[1] for row in (await db.execute(text('PRAGMA table_info(host_settlement_config)'))).all()}
    else:
        columns = {row[0] for row in (await db.execute(text('''
            SELECT column_name FROM information_schema.columns
            WHERE table_name = 'host_settlement_config'
        '''))).all()}
    if 'card_income_enabled' not in columns:
        guard = ' IF NOT EXISTS' if dialect == 'postgresql' else ''
        await db.execute(text(
            f'ALTER TABLE host_settlement_config ADD COLUMN{guard} '
            'card_income_enabled BOOLEAN NOT NULL DEFAULT FALSE'
        ))


async def ensure_recruitment_columns(db):
    """Keep the standalone admin compatible during the API migration rollout."""
    connection = await db.connection()
    dialect = db.get_bind().dialect.name

    async def columns(table):
        return await connection.run_sync(lambda conn: {c['name'] for c in inspect(conn).get_columns(table)})

    guard = ' IF NOT EXISTS' if dialect == 'postgresql' else ''
    config_columns = await columns('host_settlement_config')
    for name, definition in {
        'recruiting_call_share_bps': 'INTEGER NOT NULL DEFAULT 7000 CHECK (recruiting_call_share_bps BETWEEN 0 AND 10000)',
        'recruiting_gift_share_bps': 'INTEGER NOT NULL DEFAULT 7000 CHECK (recruiting_gift_share_bps BETWEEN 0 AND 10000)',
        'recruiting_days': 'INTEGER NOT NULL DEFAULT 90',
    }.items():
        if name not in config_columns:
            await db.execute(text(f'ALTER TABLE host_settlement_config ADD COLUMN{guard} {name} {definition}'))

    application_columns = await columns('host_applications')
    for name, definition in {'recruiting_started_at': 'TIMESTAMP', 'recruiting_until': 'TIMESTAMP'}.items():
        if name not in application_columns:
            await db.execute(text(f'ALTER TABLE host_applications ADD COLUMN{guard} {name} {definition}'))
    await db.execute(text('CREATE INDEX IF NOT EXISTS ix_host_applications_recruiting_until '
                          'ON host_applications (recruiting_until)'))


def lock(db):
    return '' if db.get_bind().dialect.name == 'sqlite' else ' FOR UPDATE'


async def lock_config(db):
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(text('UPDATE host_settlement_config SET recruiting = recruiting WHERE id = 1'))
    if not await row(db, 'SELECT id FROM host_settlement_config WHERE id = 1' + lock(db)):
        raise HTTPException(409, '结算配置未初始化')


async def guild_schema_ready(db):
    # Admin is independently deployed; API owns migrations for these shared tables.
    connection = await db.connection()
    return await connection.run_sync(lambda conn: inspect(conn).has_table('guild_settlement_statements'))


async def guild_member(db, host_id):
    if await guild_schema_ready(db):
        return await row(db, 'SELECT id FROM host_guild_memberships WHERE host_account_id = :id AND ended_at IS NULL',
                         id=host_id)
    return None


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
                page: int = Query(1, ge=1, le=10000), search: int | None = Query(None, ge=1),
                page_size: str = Query('50'), custom_page_size: str | None = Query(None)):
    await ensure_card_income_column(db)
    await ensure_recruitment_columns(db)
    page, page_size, offset = get_page_params(page, page_size, custom_page_size)
    config = await row(db, '''SELECT recruiting, diamonds_per_usd, call_share_bps, gift_share_bps, net_revenue_bps,
        recruiting_call_share_bps, recruiting_gift_share_bps, recruiting_days,
        card_income_enabled, agreement_version
        FROM host_settlement_config WHERE id = 1''')
    limit = {'offset': (page - 1) * 50, 'search': search}
    web_signing = bool(public_signing_url())
    h5_record = h5_consent = "NULL"
    if web_signing:
        connection = await db.connection()
        if await connection.run_sync(lambda conn: inspect(conn).has_table('host_signing_invitations')):
            h5_record = WEB_SIGNATURE_LOOKUP
            h5_consent = WEB_CONSENT_LOOKUP
    guild_labels = ("(SELECT g.name FROM host_guild_memberships m JOIN host_guilds g ON g.id = m.guild_id "
                    "WHERE m.host_account_id = COALESCE(a.host_account_id, a.account_id) AND m.ended_at IS NULL)"
                    if await guild_schema_ready(db) else 'NULL')
    queries = {
        'applications': f'''SELECT a.*, u.nickname, h.nickname AS host_nickname, {guild_labels} AS guild_name,
            accepted.version AS signed_version, accepted.accepted_at AS signed_at,
            accepted.sha256 AS signed_sha256, ({h5_record}) AS web_signature_id,
            ({h5_consent}) AS web_consent_version FROM host_applications a
            LEFT JOIN host_settlement_config c ON c.id = 1
            LEFT JOIN host_agreements g ON g.version = c.agreement_version
            LEFT JOIN host_agreement_acceptances accepted ON accepted.account_id = a.account_id
                AND accepted.user_id = a.user_id AND accepted.version = g.version AND accepted.sha256 = g.sha256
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
    total = (await db.execute(text(f'SELECT COUNT(*) FROM ({queries[tab]}) AS settlement_count'), limit)).scalar_one()
    total_pages = 1 if page_size is None else (total + page_size - 1) // page_size
    if page_size is None:
        records = (await db.execute(text(queries[tab]), limit)).mappings().all()
    else:
        limit.update(offset=(page - 1) * page_size)
        records = (await db.execute(text(queries[tab] + ' LIMIT :page_size OFFSET :offset'), {**limit, 'page_size': page_size})).mappings().all()
    return templates.TemplateResponse(request, 'host_settlement.html', {
        'active_menu': 'host-settlement', 'tab': tab, 'page': page, 'search': search,
        'records': records, 'config': config, 'csrf': csrf_token(request), 'web_signing': web_signing,
        'page_data': {'page': page, 'page_size': page_size,
                      'page_size_value': 'all' if page_size is None else str(page_size),
                      'total': total, 'total_pages': total_pages},
        'rejection_reason_max': REJECTION_REASON_MAX,
    }, headers={'Cache-Control': 'no-store'})


async def agreement_state(db):
    return await row(db, '''SELECT c.agreement_version, c.agreement_draft, g.body AS published_body,
        g.sha256 AS published_sha256, g.published_at FROM host_settlement_config c
        LEFT JOIN host_agreements g ON g.version = c.agreement_version WHERE c.id = 1''')


def agreement_digest(body):
    return hashlib.sha256(body.encode('utf-8')).hexdigest()


@router.get('/agreement')
async def agreement_editor(request: Request, admin: Admin, db: DB):
    state = await agreement_state(db)
    draft = state['agreement_draft'] if state else None
    return templates.TemplateResponse(request, 'host_agreement.html', {
        'active_menu': 'host-settlement', 'state': state,
        'csrf': csrf_token(request), 'agreement_url': AGREEMENT_URL, 'max_length': AGREEMENT_MAX_BYTES,
        'draft_digest': agreement_digest(draft) if draft is not None else None,
    }, headers={'Cache-Control': 'no-store'})


@router.post('/agreement/draft')
async def save_agreement_draft(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                               body: str = Form(..., max_length=AGREEMENT_MAX_BYTES)):
    check_csrf(request, csrf)
    body = body.replace('\r\n', '\n').replace('\r', '\n').strip()
    if not body or '\x00' in body or len(body.encode('utf-8')) > AGREEMENT_MAX_BYTES:
        raise HTTPException(422, '请输入有效的协议正文，UTF-8 大小不能超过 100 KB')
    await lock_config(db)
    await db.execute(text('UPDATE host_settlement_config SET agreement_draft = :body WHERE id = 1'), {'body': body})
    await db.commit()
    return RedirectResponse(AGREEMENT_URL + '#draft-preview', status_code=303)


@router.post('/agreement/publish')
async def publish_agreement(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                            draft_digest: str = Form(..., pattern=r'^[0-9a-f]{64}$')):
    check_csrf(request, csrf)
    # Serialize with applicant consent and admin activation, which take the same config lock.
    await lock_config(db)
    state = await agreement_state(db)
    body = state['agreement_draft']
    if body is None or not hmac.compare_digest(agreement_digest(body), draft_digest):
        raise HTTPException(409, '草稿已更新或已发布，请刷新页面并重新预览')
    if body == state['published_body']:
        raise HTTPException(409, '草稿与已发布正文一致，无需重新发布')
    current = state['agreement_version']
    # New personal agreements are explicitly namespaced. Keep accepting the
    # legacy ``vN`` value already stored in old databases, but never publish a
    # new unprefixed version.
    match = re.fullmatch(r'(?:host-)?v([1-9][0-9]{0,7})', current or '')
    if current and not match:
        raise HTTPException(409, '当前个人协议版本号无效，请先修正数据库中的版本号')
    number = int(match.group(1)) + 1 if match else 1
    if number > 99_999_999:
        raise HTTPException(409, '协议版本号已达上限')
    version = f'host-v{number}'
    # Agreement versions and acceptances are immutable audit history. The config points
    # at the new current version; existing hosts and historical signatures stay intact.
    await db.execute(text('''INSERT INTO host_agreements (version, body, sha256, published_at)
        VALUES (:version, :body, :digest, :published_at)'''),
        {'version': version, 'body': body, 'digest': draft_digest, 'published_at': now()})
    await db.execute(text('''UPDATE host_settlement_config SET agreement_version = :version, agreement_draft = NULL
        WHERE id = 1'''), {'version': version})
    await db.commit()
    return RedirectResponse(AGREEMENT_URL, status_code=303)


@router.post('/config')
async def configure(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                    recruiting: bool = Form(False), card_income_enabled: bool = Form(False),
                    recruiting_days: int = Form(90, ge=1, le=365),
                    diamonds_per_usd: int | None = Form(None, ge=1, le=1_000_000_000)):
    check_csrf(request, csrf)
    await ensure_card_income_column(db)
    await ensure_recruitment_columns(db)
    await lock_config(db)
    if recruiting and not await row(db, '''SELECT g.version FROM host_agreements g
            JOIN host_settlement_config c ON c.agreement_version = g.version WHERE c.id = 1'''):
        raise HTTPException(409, '请先发布主播合作协议，才能开放招募')
    await db.execute(text('''UPDATE host_settlement_config SET recruiting = :recruiting,
        card_income_enabled = :card_income_enabled, recruiting_days = :recruiting_days,
        diamonds_per_usd = COALESCE(:rate, diamonds_per_usd) WHERE id = 1'''),
        {'recruiting': recruiting, 'card_income_enabled': card_income_enabled,
         'recruiting_days': recruiting_days, 'rate': diamonds_per_usd})
    await db.commit()
    return redirect('applications')


def parse_share_bps(value, label='主播分成'):
    if not SHARE_PERCENT.fullmatch(value) or (bps := int(Decimal(value) * 100)) > 10_000:
        raise HTTPException(422, f'{label}须为 0–100% 的数字，最多两位小数')
    return bps


@router.post('/shares')
async def configure_shares(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                           call_share_percent: str = Form(..., max_length=6),
                           gift_share_percent: str = Form(..., max_length=6),
                           net_revenue_percent: str = Form(..., max_length=6),
                           recruiting_call_share_percent: str | None = Form(None, max_length=6),
                           recruiting_gift_share_percent: str | None = Form(None, max_length=6),
                           confirmed: bool = Form(False)):
    check_csrf(request, csrf)
    call_bps, gift_bps = parse_share_bps(call_share_percent), parse_share_bps(gift_share_percent)
    net_bps = parse_share_bps(net_revenue_percent, '渠道净收入系数')
    if not confirmed:
        raise HTTPException(422, '请先确认新比例与主播适用的合作协议一致')
    await lock_config(db)
    await ensure_recruitment_columns(db)
    current = await row(db, 'SELECT recruiting_call_share_bps, recruiting_gift_share_bps FROM host_settlement_config WHERE id = 1')
    recruitment_call = (parse_share_bps(recruiting_call_share_percent, '招募期通话分成')
                        if recruiting_call_share_percent is not None else current['recruiting_call_share_bps'])
    recruitment_gift = (parse_share_bps(recruiting_gift_share_percent, '招募期礼物分成')
                        if recruiting_gift_share_percent is not None else current['recruiting_gift_share_bps'])
    await db.execute(text('''UPDATE host_settlement_config SET call_share_bps = :call,
        gift_share_bps = :gift, net_revenue_bps = :net,
        recruiting_call_share_bps = :recruitment_call,
        recruiting_gift_share_bps = :recruitment_gift WHERE id = 1'''),
        {'call': call_bps, 'gift': gift_bps, 'net': net_bps,
         'recruitment_call': recruitment_call, 'recruitment_gift': recruitment_gift})
    await db.commit()
    return redirect('applications')


async def activate_host_account(db, account_id, user_id):
    # The caller holds the app_users row lock. RTC reservation takes the same
    # lock; do not change the role of an account in a pending or live call.
    if await row(db, '''SELECT session_id FROM realtime_call_billing
        WHERE finished = FALSE AND (caller_id = :uid OR callee_id = :uid) LIMIT 1''', uid=user_id):
        raise HTTPException(409, '用户有未结束的通话，请在通话结束后再开通')
    await db.execute(text('''UPDATE app_users SET is_anchor = TRUE, is_real = TRUE,
        call_price = CASE WHEN call_price BETWEEN 1000 AND 100000 THEN call_price ELSE 2400 END
        WHERE id = :id AND user_id = :uid'''), {'id': account_id, 'uid': user_id})


def notify_applicant(db, user_id, content):
    # The API delivers this after commit via WebSocket or replays it on reconnect.
    db.add(ChatMessage(msg_no=uuid4().hex, sender_id=SYSTEM_USER_ID, receiver_id=user_id,
                       msg_type='text', content=content, created_time=int(datetime.now(timezone.utc).timestamp()),
                       replay_on_reconnect=True))


@router.post('/applications/email')
async def record_email_application(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                                   user_id: int = Form(..., ge=1, le=2_147_483_647),
                                   country: str = Form(..., max_length=80),
                                   languages: str = Form(..., max_length=120),
                                   contact_email: str = Form(..., max_length=254)):
    check_csrf(request, csrf)
    country, languages, contact_email = country.strip(), languages.strip(), contact_email.strip()
    if any(len(value) < 2 or re.search(r'[\x00-\x1f\x7f]', value) for value in (country, languages)):
        raise HTTPException(422, '请填写有效的服务地区和语言')
    if not re.fullmatch(r'[^\s@<>\x00-\x1f\x7f]+@[^\s@<>\x00-\x1f\x7f]+\.[^\s@<>\x00-\x1f\x7f]+', contact_email):
        raise HTTPException(422, '请填写有效的联系邮箱')

    # Match App submissions and role changes: lock the user before touching
    # the application, including when it doesn't exist yet.
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(text('UPDATE app_users SET is_anchor = is_anchor WHERE user_id = :uid'), {'uid': user_id})
    user = await row(db, 'SELECT id, is_anchor, is_review FROM app_users WHERE user_id = :uid' + lock(db), uid=user_id)
    if user is None:
        raise HTTPException(404, '用户 ID 不存在，请先向申请人确认')
    account_id = user['id']
    if user['is_anchor'] or user['is_review'] or await row(db, '''SELECT id FROM app_black_white_user
            WHERE user_id = :uid AND status IN (0, 1) LIMIT 1''', uid=user_id):
        raise HTTPException(409, '不能为现有主播、审核账号或黑名单账号录入新申请')
    if await row(db, '''SELECT account_id FROM host_applications
            WHERE host_account_id = :id OR host_user_id = :uid LIMIT 1''', id=account_id, uid=user_id):
        raise HTTPException(409, '该用户已经绑定到主播入驻记录')
    previous = await row(db, '''SELECT user_id, status, host_account_id, host_user_id FROM host_applications
        WHERE account_id = :id''' + lock(db), id=account_id)
    if previous and (previous['user_id'] != user_id or previous['host_account_id'] is not None
                     or previous['host_user_id'] is not None or previous['status'] not in ('rejected', 'withdrawn')):
        raise HTTPException(409, '已有入驻记录，请在列表中处理，不能重复录入')

    values = dict(id=account_id, uid=user_id, country=country, languages=languages,
                  email=contact_email, now=now(), admin=admin)
    if previous:
        await db.execute(text('''UPDATE host_applications SET country = :country, languages = :languages,
            contact_email = :email, status = 'pending', updated_at = :now, reviewed_by = :admin,
            rejection_reason = NULL, paypal_email = NULL, paypal_agreement_version = NULL
            WHERE account_id = :id AND user_id = :uid'''), values)
    else:
        await db.execute(text('''INSERT INTO host_applications
            (account_id, user_id, country, languages, contact_email, status, updated_at, reviewed_by)
            VALUES (:id, :uid, :country, :languages, :email, 'pending', :now, :admin)'''), values)
    # Email intake never signs an agreement or records PayPal on the applicant's behalf.
    await db.commit()
    return RedirectResponse(f'/admin/host-settlement?tab=applications&search={user_id}', status_code=303)


@router.post('/applications/{account_id}')
async def review(account_id: int, request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                 action: Literal['approve', 'reject', 'activate', 'pause', 'resume'] = Form(...),
                 verified: bool = Form(False), paypal_email: str | None = Form(None, max_length=254),
                 rejection_reason: Annotated[str | None, Form(max_length=REJECTION_REASON_MAX)] = None):
    check_csrf(request, csrf)
    await ensure_recruitment_columns(db)
    reason = None
    if action == 'reject' and rejection_reason:
        reason = rejection_reason.replace('\r\n', '\n').replace('\r', '\n').strip() or None
        if reason and '\x00' in reason:
            raise HTTPException(422, '拒绝原因包含无效字符')
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(text('UPDATE app_users SET is_anchor = is_anchor WHERE id = :id'), {'id': account_id})
    user = await row(db, 'SELECT id, user_id, is_anchor, is_review, language_code FROM app_users WHERE id = :id' + lock(db), id=account_id)
    app = await row(db, 'SELECT * FROM host_applications WHERE account_id = :id' + lock(db), id=account_id)
    if not app or not user or user['user_id'] != app['user_id']:
        raise HTTPException(404, '主播账号不存在')
    transitions = {'approve': ('pending', 'approved'), 'reject': ('pending', 'rejected'),
                   'activate': ('approved', 'active'), 'pause': ('active', 'paused'), 'resume': ('paused', 'active')}
    before, after = transitions[action]
    if action in ('approve', 'activate') and app['status'] == 'active' and (user['is_anchor'] or app['host_account_id']):
        return redirect('applications')  # Idempotent after successful provisioning.
    if app['status'] != before:
        raise HTTPException(409, '申请状态已变化，请刷新后重试')
    # Email intake and legacy applications without PayPal consent require two steps.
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
    is_chinese = (user['language_code'] or '').lower().startswith('zh')
    separate_payout = False
    if provisioning or action == 'resume':
        await lock_config(db)
        config = await row(db, '''SELECT diamonds_per_usd, agreement_version, recruiting_days
            FROM host_settlement_config WHERE id = 1''')
        if not config or not config['diamonds_per_usd']:
            raise HTTPException(409, '请先设置钻石 / USD 记账比例')
        if provisioning:
            version = config['agreement_version']
            if not await row(db, '''SELECT s.version FROM host_agreement_acceptances s
                    JOIN host_agreements g ON g.version = s.version AND g.sha256 = s.sha256
                    WHERE s.account_id = :id AND s.user_id = :user_id AND s.version = :version''',
                             id=account_id, user_id=app['user_id'], version=version):
                raise HTTPException(409, '申请未签署当前版本合作协议，请联系申请人确认')
            if action == 'activate' and public_signing_url():
                connection = await db.connection()
                if not await connection.run_sync(lambda conn: inspect(conn).has_table('host_signing_invitations')):
                    raise HTTPException(503, '请先升级 API 数据库，再使用网页签约')
                signature = await row(db, f'''SELECT ({WEB_SIGNATURE_LOOKUP}) AS signature_id, ({WEB_CONSENT_LOOKUP}) AS consent_version
                        FROM host_applications a JOIN host_agreements g ON g.version = :version
                        WHERE a.account_id = :id''', version=version, id=account_id)
                if not signature or not signature['signature_id']:
                    raise HTTPException(409, '尚无适用的网页签约记录，请发送当前版本的网页签约邀请')
                separate_payout = signature['consent_version'] == 'v2'
            if not separate_payout and app['paypal_agreement_version'] != version:
                raise HTTPException(409, 'PayPal 收款确认与当前版本协议不一致，请联系申请人确认')
        guild = action == 'resume' and await guild_member(db, app['host_account_id'] or account_id)
        if action == 'resume' and not guild and await guild_schema_ready(db):
            # A host who ended a guild contract must explicitly return to personal settlement.
            blocked = await row(db, '''SELECT m.id FROM host_guild_memberships m
                WHERE m.host_account_id = :id AND m.ended_at IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM host_personal_reactivations p WHERE p.host_account_id = m.host_account_id
                        AND p.recorded_at >= m.ended_at) LIMIT 1''', id=app['host_account_id'] or account_id)
            if blocked:
                raise HTTPException(409, '请先在公会结算中核验并恢复个人合作')
        if separate_payout:
            paypal_email = (paypal_email or '').strip()
            if not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+', paypal_email):
                raise HTTPException(422, '请单独核验并录入有效的 PayPal 收款邮箱')
        if not verified or (not separate_payout and not guild and (not app['paypal_email'] or app['paypal_email'] != paypal_email)):
            raise HTTPException(409, '请核验年龄、本人身份和当前 PayPal 收款账号后再开通')
        if user['is_review'] or (provisioning and user['is_anchor']):
            raise HTTPException(409, '不能把审核账号或现有主播通过该入口首次开通')
        if provisioning:
            if app['host_account_id'] is not None:
                raise HTTPException(409, '该申请已绑定主播号')
            if separate_payout:
                await db.execute(text('UPDATE host_applications SET paypal_email = :email, '
                                      'paypal_agreement_version = NULL WHERE account_id = :id'),
                                 {'email': paypal_email, 'id': account_id})
            await activate_host_account(db, account_id, app['user_id'])
            notify_applicant(db, app['user_id'], (
                '你的主播申请已通过，原账号已变更为主播，用户 ID 不变。可在「我的」查看主播收益。'
                if is_chinese else
                'Your host application was approved. Your account is now a host with the same user ID. '
                'You can view your host income in Me.'
            ))
        elif app['host_account_id'] is None:
            await db.execute(text('UPDATE app_users SET is_anchor = TRUE, is_real = TRUE WHERE id = :id'),
                             {'id': account_id})
    if action == 'approve' and not one_step:
        if public_signing_url():
            notice = ('你的主播申请已通过初审。请留意联系邮箱，ChatStar 会发送专属签约链接。你可以在手机或电脑网页完成签署。'
                      if is_chinese else 'Your host application passed the initial review. Check your contact email '
                      'for a private ChatStar link to sign in your browser.')
        else:
            notice = ('你的主播申请已通过初审。请联系运营获取网页签约链接，再在手机或电脑网页完成签署。'
                      if is_chinese else 'Your host application passed the initial review. Contact ChatStar operations '
                      'for your private web signing link and complete signing in a browser.')
        notify_applicant(db, app['user_id'], notice)
    if action == 'reject':
        if public_signing_url():
            content = '你的主播申请未通过。' if is_chinese else 'Your host application was not approved.'
        else:
            content = ('你的主播申请未通过。' if is_chinese else
                       'Your host application was not approved.')
        if reason:
            content += ('\n\n拒绝原因：' if is_chinese else '\n\nReason: ') + reason
        notify_applicant(db, app['user_id'], content)
    activation_started = now() if provisioning else None
    activation_until = (activation_started + timedelta(days=int(config['recruiting_days'] or 90))
                        if activation_started is not None else None)
    await db.execute(text('''UPDATE host_applications SET status = :status, rejection_reason = :reason,
        updated_at = :now, reviewed_by = :admin,
        recruiting_started_at = COALESCE(:started, recruiting_started_at),
        recruiting_until = COALESCE(:until, recruiting_until)
        WHERE account_id = :id'''),
        {'status': after, 'reason': reason, 'now': now(), 'admin': admin, 'id': account_id,
         'started': activation_started, 'until': activation_until})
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
    if await guild_member(db, settlement_id):
        raise HTTPException(409, '请先结束公会合同，公会收益按原归属结算')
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
    personal = 'AND guild_membership_id IS NULL' if await guild_schema_ready(db) else ''
    amounts = await row(db, f'''SELECT
        (SELECT COUNT(*) FROM host_earnings WHERE account_id = :id AND recognized_at IS NULL) AS unsettled,
        (SELECT COALESCE(SUM(usd_micros), 0) FROM host_earnings WHERE account_id = :id AND recognized_at IS NOT NULL {personal}) AS micros,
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
    guild_ready = await guild_schema_ready(db)
    if action == 'paid' and guild_ready:
        await lock_config(db)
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
        if guild_ready and await row(db, 'SELECT id FROM guild_settlement_statements WHERE paypal_reference = :ref', ref=ref):
            raise HTTPException(409, '交易号已用于公会/分账账单')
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
    guild_id = hit.get('guild_membership_id')
    if not guild_id and app and app['status'] == 'exited':
        raise HTTPException(409, '退出结算已锁定，请先人工核对，不要改动已出账金额')
    if guild_id and not await row(db, "SELECT id FROM host_earning_allocations WHERE earning_id = :id LIMIT 1", id=earning_id):
        raise HTTPException(409, '通话尚未完成最终计费，不能冲正')
    try:
        reversed_earning = await row(db, '''INSERT INTO host_earnings (account_id, source_key, kind, diamonds,
            diamonds_per_usd, share_bps, net_revenue_bps, usd_micros, recognized_at, reversal_of, refund_reference)
            VALUES (:account, :key, 'refund', :diamonds, :rate, :share, :net, :amount, :now, :original, :ref) RETURNING id''',
            account=hit['account_id'], key=f'refund:{earning_id}', diamonds=-hit['diamonds'],
            rate=hit['diamonds_per_usd'], share=hit['share_bps'], net=hit['net_revenue_bps'],
            amount=-hit['usd_micros'], now=now(), original=earning_id, ref=refund_reference)
        if guild_id:
            await db.execute(text('UPDATE host_earnings SET guild_membership_id = :mid WHERE id = :id'),
                             dict(mid=guild_id, id=reversed_earning['id']))
            await db.execute(text('''INSERT INTO host_earning_allocations (earning_id, recipient_kind,
                recipient_id, paypal_email, usd_micros, eligible_at)
                SELECT :new_id, recipient_kind, recipient_id, paypal_email, -usd_micros, :at
                FROM host_earning_allocations WHERE earning_id = :original'''),
                dict(new_id=reversed_earning['id'], at=now(), original=earning_id))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, '这笔消费已冲正') from None
    return redirect('earnings')
