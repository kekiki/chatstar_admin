"""Platform-operated guild onboarding and reconciliation (no guild admin access)."""
import csv
import io
import re
from datetime import timedelta
from typing import Literal

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from host_signing_config import public_signing_url
from routers.host_settlement import (Admin, DB, WEB_SIGNATURE_LOOKUP, check_csrf, csrf_token, guild_schema_ready, lock, lock_config,
                                     activate_host_account, notify_applicant, now, parse_fee, parse_share_bps,
                                     row, templates)
from tools import get_page_params

URL = '/admin/host-settlement/guilds'
router = APIRouter(prefix=URL)


def back():
    return RedirectResponse(URL, status_code=303)


def paypal(value):
    value = (value or '').strip()
    if not re.fullmatch(r'[^\s@<>]+@[^\s@<>]+\.[^\s@<>]+', value):
        raise HTTPException(422, '请输入有效的 PayPal 邮箱')
    return value


async def require_schema(db):
    if not await guild_schema_ready(db):
        raise HTTPException(503, '请先部署 API 完成公会结算数据库升级')


async def commission_schema_ready(db):
    connection = await db.connection()
    return await connection.run_sync(lambda conn: any(
        col['name'] == 'guild_commission_bps' for col in inspect(conn).get_columns('host_guild_memberships')
    ))


async def rows(db, sql, **params):
    return (await db.execute(text(sql), params)).mappings().all()


@router.get('')
async def guild_index(request: Request, admin: Admin, db: DB, page: int = Query(1, ge=1, le=10000),
                      page_size: str = Query('50'), custom_page_size: str | None = Query(None)):
    page, page_size, offset = get_page_params(page, page_size, custom_page_size)
    ready = await guild_schema_ready(db)
    commission_ready = ready and await commission_schema_ready(db)
    guilds = await rows(db, 'SELECT * FROM host_guilds ORDER BY name') if ready else []
    member_count = await db.scalar(text('SELECT COUNT(*) FROM host_guild_memberships')) if ready else 0
    bill_count = await db.scalar(text('SELECT COUNT(*) FROM guild_settlement_statements')) if ready else 0
    total = max(member_count or 0, bill_count or 0)
    total_pages = 1 if page_size is None else (total + page_size - 1) // page_size
    page = min(page, total_pages or 1)
    paging = '' if page_size is None else ' LIMIT :page_size OFFSET :offset'
    params = {'offset': (page - 1) * page_size if page_size is not None else 0, 'page_size': page_size or 0}
    members = await rows(db, """SELECT m.*, g.name AS guild_name, COALESCE(u.nickname, '') AS nickname
        FROM host_guild_memberships m JOIN host_guilds g ON g.id = m.guild_id
        LEFT JOIN app_users u ON u.id = m.host_account_id AND u.user_id = m.host_user_id
        ORDER BY CASE WHEN m.ended_at IS NULL THEN 0 ELSE 1 END, m.id DESC""" + paging, **params) if ready else []
    bills = await rows(db, """SELECT b.*, g.name AS guild_name,
        (SELECT MAX(m.host_user_id) FROM host_guild_memberships m WHERE m.host_account_id = b.recipient_id
            AND b.recipient_kind = 'host') AS host_uid
        FROM guild_settlement_statements b LEFT JOIN host_guilds g ON b.recipient_kind = 'guild' AND g.id = b.recipient_id
        ORDER BY CASE WHEN b.status = 'paid' THEN 1 ELSE 0 END, b.month DESC, b.id DESC""" + paging, **params) if ready else []
    return templates.TemplateResponse(request, 'host_guild.html', dict(
        active_menu='host-guilds', url=URL, ready=ready, commission_ready=commission_ready, guilds=guilds, members=members, bills=bills,
        csrf=csrf_token(request), page_data={'page': page, 'page_size': page_size,
        'page_size_value': 'all' if page_size is None else str(page_size), 'total': total,
        'total_pages': total_pages}),
        headers={'Cache-Control': 'no-store'})


@router.post('')
async def create_guild(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                       name: str = Form(..., min_length=1, max_length=120),
                       paypal_email: str = Form(..., max_length=254), verified: bool = Form(False)):
    check_csrf(request, csrf)
    await require_schema(db)
    if not verified or not name.strip():
        raise HTTPException(422, '请确认已核验公会主体与 PayPal 收款账号')
    try:
        await db.execute(text('''INSERT INTO host_guilds (name, paypal_email, verified_by, verified_at)
            VALUES (:name, :email, :admin, :at)'''),
            dict(name=name.strip(), email=paypal(paypal_email), admin=admin, at=now()))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, '公会名称已存在') from None
    return back()


async def lock_profile(db, account_id):
    if db.get_bind().dialect.name == 'sqlite':
        await db.execute(text('UPDATE app_users SET is_anchor = is_anchor WHERE id = :id'), {'id': account_id})
    return await row(db, 'SELECT * FROM app_users WHERE id = :id' + lock(db), id=account_id)


async def host_application(db, profile):
    return await row(db, '''SELECT * FROM host_applications
        WHERE (host_account_id = :id AND host_user_id = :uid) OR (account_id = :id AND user_id = :uid)''',
        id=profile['id'], uid=profile['user_id'])


@router.post('/members')
async def start_membership(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                           guild_id: int = Form(..., gt=0), user_id: int = Form(..., gt=0),
                           mode: Literal['guild_collect', 'platform_split', 'independent_commission'] = Form(...),
                           onboarding: Literal['existing', 'new'] = Form(...),
                           contract_reference: str = Form(..., min_length=1, max_length=128),
                           host_share_percent: str | None = Form(None, max_length=6),
                           guild_commission_percent: str | None = Form(None, max_length=6),
                           host_paypal: str | None = Form(None, max_length=254),
                           verified: bool = Form(False), host_paypal_verified: bool = Form(False),
                           replace: bool = Form(False),
                           country: str | None = Form(None, max_length=80), languages: str | None = Form(None, max_length=120)):
    check_csrf(request, csrf)
    await require_schema(db)
    reference = contract_reference.strip()
    if not verified or not reference:
        raise HTTPException(422, '请核验主播本人、成年资格及主播同意，并填写可查证的已签合同编号或签署凭证编号')
    if re.fullmatch(r'CS-[0-9A-F]{32}', reference, flags=re.IGNORECASE):
        raise HTTPException(422, '个人主播或公会代表的网页签约凭证不能替代主播加入公会的凭证')
    commission_ready = await commission_schema_ready(db)
    commission_bps = None
    host_bps, host_email = 0, None
    if mode == 'independent_commission':
        if not commission_ready:
            raise HTTPException(503, '请先部署 API 完成公会独立佣金升级')
        commission_bps = parse_share_bps(guild_commission_percent or '', '公会佣金比例')
        if commission_bps <= 0 or not host_paypal_verified:
            raise HTTPException(422, '公会佣金必须大于 0%，并核验主播 PayPal')
        host_bps, host_email = 10_000, paypal(host_paypal)
        mode = 'platform_split'  # Keep the older App payout UX compatible.
    elif commission_ready:
        raise HTTPException(422, '新签或换签合同仅支持独立佣金；旧合同和历史流水不变')
    elif mode == 'platform_split':
        host_bps = parse_share_bps(host_share_percent or '', '主播分账比例')
        if not 0 < host_bps < 10000 or not host_paypal_verified:
            raise HTTPException(422, '分账须核验主播 PayPal，且主播比例必须大于 0%、小于 100%')
        host_email = paypal(host_paypal)
    profile = await row(db, 'SELECT id, user_id FROM app_users WHERE user_id = :uid', uid=user_id)
    if not profile:
        raise HTTPException(404, '用户不存在')
    original = await host_application(db, profile)
    owner_id = original['account_id'] if original else profile['id']
    owner = await lock_profile(db, owner_id)
    if not owner or owner['is_review']:
        raise HTTPException(409, '原登录账号不存在或为审核账号')
    app = await row(db, 'SELECT * FROM host_applications WHERE account_id = :id' + lock(db), id=owner_id)
    if app and app['user_id'] != owner['user_id']:
        raise HTTPException(409, '原登录账号已变化，请刷新重试')
    host_id = app['host_account_id'] if app and app['host_account_id'] else owner_id
    host = owner if host_id == owner_id else await lock_profile(db, host_id)
    if not host or host['is_review'] or (app and app['host_user_id'] and app['host_user_id'] != host['user_id']):
        raise HTTPException(409, '主播身份无效')
    await lock_config(db)
    config = await row(db, 'SELECT diamonds_per_usd FROM host_settlement_config WHERE id = 1')
    if not config['diamonds_per_usd'] or config['diamonds_per_usd'] <= 0:
        raise HTTPException(409, '请先配置钻石 / USD 记账比例')
    guild = await row(db, 'SELECT * FROM host_guilds WHERE id = :id', id=guild_id)
    if not guild:
        raise HTTPException(404, '公会不存在')
    at = now()
    if app and app['status'] in ('exiting', 'exited', 'closed'):
        raise HTTPException(409, '退出或关闭中的主播不能直接加入公会')
    if onboarding == 'new' and (host['is_anchor'] or (app and app['host_account_id'])):
        raise HTTPException(409, '该账号已有主播身份，请选择「绑定现有主播」')
    if onboarding == 'existing' and not host['is_anchor']:
        raise HTTPException(409, '该账号尚未开通主播身份，请选择「将普通用户转为主播」')
    recruitment_days = None
    if public_signing_url():
        signed_guild = await row(db, '''SELECT s.id FROM host_signing_invitations s
            JOIN guild_signing_agreements g ON s.agreement_version = g.version AND s.agreement_sha256 = g.sha256
            WHERE s.kind = 'guild' AND s.subject_id = :id AND s.signed_at IS NOT NULL
              AND s.party = :party AND g.id = (SELECT MAX(id) FROM guild_signing_agreements)
            LIMIT 1''', id=guild_id, party=guild['name'])
        if not signed_guild or commission_bps != 1000:
            raise HTTPException(409, '请先完成公会网页签约，新版协议的公会佣金为 10%')
        if onboarding == 'new':
            terms = await row(db, f'''SELECT c.recruiting_days, ({WEB_SIGNATURE_LOOKUP}) AS signature_id
                FROM host_applications a JOIN host_settlement_config c ON c.id = 1
                JOIN host_agreements g ON g.version = c.agreement_version
                JOIN host_agreement_acceptances ac ON ac.account_id = a.account_id AND ac.user_id = a.user_id
                     AND ac.version = g.version AND ac.sha256 = g.sha256
                WHERE a.account_id = :id AND a.status = 'approved' ''', id=owner_id)
            if not terms or not terms['signature_id']:
                raise HTTPException(409, '请先通过主播初审并完成个人网页签约，再开通为公会主播')
            recruitment_days = terms['recruiting_days']
    if onboarding == 'new':
        country, languages = (country or '').strip(), (languages or '').strip()
        if not country or not languages:
            raise HTTPException(422, '首次开通主播须填写工作所在国家或地区，以及主播会使用的语言')
        uid = owner['user_id']
        await activate_host_account(db, owner_id, uid)
        if app:
            await db.execute(text('''UPDATE host_applications SET country = :country, languages = :languages,
                paypal_email = NULL, paypal_agreement_version = NULL, rejection_reason = NULL WHERE account_id = :id'''),
                dict(country=country, languages=languages, id=owner_id))
        else:
            await db.execute(text('''INSERT INTO host_applications (account_id, user_id,
                country, languages, status, updated_at, reviewed_by)
                VALUES (:id, :uid, :country, :languages, 'active', :at, :admin)'''),
                dict(id=owner_id, uid=uid, country=country, languages=languages, at=at, admin=admin))
        if recruitment_days is not None:
            await db.execute(text('UPDATE host_applications SET recruiting_started_at = :at, '
                                  'recruiting_until = :until WHERE account_id = :id'),
                             dict(at=at, until=at + timedelta(days=recruitment_days), id=owner_id))
        notify_applicant(db, uid, '原账号已变更为公会主播，用户 ID 不变。' if owner['language_code'] == 'zh'
                         else 'Your account is now a guild host with the same user ID.')
    elif not host['is_real'] or not app or app['status'] not in ('active', 'paused'):
        # Old diamond-wallet calls use a different billing path; do not convert them implicitly.
        raise HTTPException(409, '仅已纳入美元结算的真人主播可转入公会；旧钻石主播需单独迁移')
    else:
        uid = host['user_id']
    current = await row(db, '''SELECT * FROM host_guild_memberships
        WHERE host_account_id = :id AND ended_at IS NULL''', id=host_id)
    if current:
        if not replace:
            raise HTTPException(409, '主播已有生效合同，变更请明确确认替换')
        await db.execute(text('UPDATE host_guild_memberships SET ended_at = :at, ended_by = :admin WHERE id = :id'),
                         dict(at=at, admin=admin, id=current['id']))
    try:
        commission_column = ', guild_commission_bps' if commission_ready else ''
        commission_value = ', :commission' if commission_ready else ''
        await db.execute(text(f'''INSERT INTO host_guild_memberships (guild_id, host_account_id, host_user_id, mode,
            host_bps, host_paypal, guild_paypal, contract_reference, started_at, started_by{commission_column})
            VALUES (:guild, :host, :uid, :mode, :bps, :host_email, :guild_email, :ref, :at, :admin{commission_value})'''),
            dict(guild=guild_id, host=host_id, uid=uid, mode=mode, bps=host_bps, host_email=host_email,
                 guild_email=guild['paypal_email'], ref=reference, at=at, admin=admin, commission=commission_bps))
        # Do not unpause an existing host: a pause may be unrelated to the contract.
        await db.execute(text("UPDATE host_applications SET status = CASE WHEN status = 'paused' AND :is_existing "
                              "THEN status ELSE 'active' END, updated_at = :at, reviewed_by = :admin WHERE account_id = :id"),
                         dict(is_existing=bool(host['is_anchor']), at=at, admin=admin, id=owner_id))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, '主播归属已变化，请刷新重试') from None
    return back()


@router.post('/members/{membership_id}/end')
async def end_membership(membership_id: int, request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                         confirmed: bool = Form(False)):
    check_csrf(request, csrf)
    await require_schema(db)
    if not confirmed:
        raise HTTPException(422, '请确认结束公会合同；主播将暂停，直到平台核验下一份合同')
    member = await row(db, 'SELECT * FROM host_guild_memberships WHERE id = :id', id=membership_id)
    if not member:
        raise HTTPException(404, '合同不存在')
    app = await row(db, 'SELECT * FROM host_applications WHERE COALESCE(host_account_id, account_id) = :id',
                    id=member['host_account_id'])
    if app:
        await lock_profile(db, app['account_id'])
        await row(db, 'SELECT account_id FROM host_applications WHERE account_id = :id' + lock(db), id=app['account_id'])
    await lock_profile(db, member['host_account_id'])
    await lock_config(db)
    member = await row(db, 'SELECT * FROM host_guild_memberships WHERE id = :id' + lock(db), id=membership_id)
    if member['ended_at'] is not None:
        return back()
    if await row(db, '''SELECT session_id FROM realtime_call_billing WHERE opened = TRUE AND finished = FALSE
        AND (caller_id = :uid OR callee_id = :uid) LIMIT 1''', uid=member['host_user_id']):
        raise HTTPException(409, '请等待主播通话结束后再结束合作')
    at = now()
    await db.execute(text('UPDATE host_guild_memberships SET ended_at = :at, ended_by = :admin WHERE id = :id'),
                     dict(at=at, admin=admin, id=membership_id))
    if app:
        await db.execute(text("UPDATE host_applications SET status = 'paused', updated_at = :at, reviewed_by = :admin "
                              "WHERE account_id = :id AND status = 'active'"),
                         dict(at=at, admin=admin, id=app['account_id']))
    await db.commit()
    return back()


@router.get('/statements/{bill_id}.csv')
async def statement_csv(bill_id: int, admin: Admin, db: DB):
    await require_schema(db)
    bill = await row(db, 'SELECT * FROM guild_settlement_statements WHERE id = :id', id=bill_id)
    if not bill:
        raise HTTPException(404, '账单不存在')
    commission_column = 'm.guild_commission_bps' if await commission_schema_ready(db) else 'NULL'
    entries = await rows(db, f'''SELECT m.guild_id, m.host_user_id, m.mode, e.source_key, e.kind,
        a.eligible_at, a.usd_micros, {commission_column} AS guild_commission_bps FROM host_earning_allocations a
        JOIN host_earnings e ON e.id = a.earning_id JOIN host_guild_memberships m ON m.id = e.guild_membership_id
        WHERE a.statement_id = :id ORDER BY a.id''', id=bill_id)
    output = io.StringIO()
    writer = csv.writer(output)
    keys = ('id', 'month', 'recipient_kind', 'recipient_id', 'gross_cents', 'carry_in_micros', 'carry_out_micros')
    writer.writerow(keys)
    writer.writerow([bill[key] for key in keys])
    keys = ('guild_id', 'host_user_id', 'mode', 'source_key', 'kind', 'eligible_at', 'usd_micros', 'guild_commission_bps')
    writer.writerow(keys)
    writer.writerows([entry[key] for key in keys] for entry in entries)
    return Response(output.getvalue(), media_type='text/csv', headers={
        'Content-Disposition': f'attachment; filename="guild-statement-{bill_id}.csv"', 'Cache-Control': 'no-store'})


@router.post('/statements/{bill_id}')
async def mark_statement(bill_id: int, request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                         action: Literal['paid', 'failed', 'fee'] = Form(...), paypal_reference: str | None = Form(None),
                         gross_cents: int | None = Form(None), fee_usd: str | None = Form(None)):
    check_csrf(request, csrf)
    await require_schema(db)
    # Also serializes PayPal-reference validation against personal payout writes.
    await lock_config(db)
    bill = await row(db, 'SELECT * FROM guild_settlement_statements WHERE id = :id' + lock(db), id=bill_id)
    if not bill:
        raise HTTPException(404, '账单不存在')
    if bill['status'] == 'paid' and (action != 'fee' or bill['fee_cents'] is not None):
        raise HTTPException(409, '已登记付款')
    if action == 'failed':
        await db.execute(text("UPDATE guild_settlement_statements SET status = 'failed', recorded_by = :admin WHERE id = :id"),
                         dict(admin=admin, id=bill_id))
    elif action == 'fee':
        fee = parse_fee(fee_usd, bill['gross_cents'])
        if bill['status'] != 'paid' or fee is None:
            raise HTTPException(422, '只能为已付款账单补录实际手续费')
        await db.execute(text('UPDATE guild_settlement_statements SET fee_cents = :fee WHERE id = :id'), dict(fee=fee, id=bill_id))
    else:
        ref = (paypal_reference or '').strip().upper()
        if gross_cents != bill['gross_cents'] or not re.fullmatch(r'[A-Z0-9-]{5,64}', ref):
            raise HTTPException(422, '请核对 USD 发款金额和 PayPal 交易号')
        if await row(db, 'SELECT id FROM host_payouts WHERE paypal_reference = :ref', ref=ref):
            raise HTTPException(409, '交易号已用于个人账单')
        fee = parse_fee(fee_usd, bill['gross_cents'])
        try:
            await db.execute(text("UPDATE guild_settlement_statements SET status = 'paid', paypal_reference = :ref, "
                                  "fee_cents = :fee, paid_at = :at, recorded_by = :admin WHERE id = :id"),
                             dict(ref=ref, fee=fee, at=now(), admin=admin, id=bill_id))
        except IntegrityError:
            await db.rollback()
            raise HTTPException(409, '交易号已用于其他账单') from None
    await db.commit()
    return back()


@router.post('/personal')
async def restore_personal(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                           user_id: int = Form(..., gt=0), contract_reference: str = Form(..., max_length=128),
                           paypal_email: str = Form(..., max_length=254), verified: bool = Form(False)):
    check_csrf(request, csrf)
    await require_schema(db)
    if not verified or not contract_reference.strip():
        raise HTTPException(422, '请核验个人协议和 PayPal，并填写签署凭证编号')
    profile = await row(db, 'SELECT id, user_id FROM app_users WHERE user_id = :uid AND is_anchor = TRUE', uid=user_id)
    app = await host_application(db, profile) if profile else None
    if not app:
        raise HTTPException(404, '主播不存在')
    await lock_profile(db, app['account_id'])
    app = await row(db, 'SELECT * FROM host_applications WHERE account_id = :id' + lock(db), id=app['account_id'])
    host = await lock_profile(db, profile['id'])
    if not host or host['user_id'] != user_id or not host['is_real'] or host['is_review'] or app['status'] != 'paused':
        raise HTTPException(409, '只有已暂停的真人主播可以恢复个人结算')
    await lock_config(db)
    config = await row(db, 'SELECT diamonds_per_usd, agreement_version FROM host_settlement_config WHERE id = 1')
    if not config['diamonds_per_usd'] or not config['agreement_version']:
        raise HTTPException(409, '请先设置美元费率和当前个人合作协议')
    latest = await row(db, 'SELECT ended_at FROM host_guild_memberships WHERE host_account_id = :id ORDER BY id DESC LIMIT 1',
                       id=profile['id'])
    if not latest or latest['ended_at'] is None:
        raise HTTPException(409, '请先结束现有公会合同')
    args = dict(id=profile['id'], owner=app['account_id'], at=now(), admin=admin,
                ref=contract_reference.strip(), email=paypal(paypal_email), version=config['agreement_version'])
    await db.execute(text('''INSERT INTO host_personal_reactivations
        (host_account_id, contract_reference, paypal_email, recorded_by, recorded_at)
        VALUES (:id, :ref, :email, :admin, :at)'''), args)
    await db.execute(text("UPDATE host_applications SET status = 'active', paypal_email = :email, "
                          "paypal_agreement_version = :version, updated_at = :at, reviewed_by = :admin WHERE account_id = :owner"), args)
    await db.commit()
    return back()
