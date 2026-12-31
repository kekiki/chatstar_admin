"""Issue and audit private host or guild signing invitations (API owns the schema)."""
from datetime import timedelta
from hashlib import sha256
import re
import secrets
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import inspect, text

from host_signing_config import public_signing_url
from routers.host_settlement import (AGREEMENT_MAX_BYTES, Admin, DB, agreement_digest, agreement_state,
                                     check_csrf, csrf_token, lock, lock_config, now, row, templates)

URL = '/admin/host-settlement/signing'
AGREEMENT_VERSION = r'agency-v([1-9][0-9]{0,7})'
EMAIL_PATTERN = r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,63}"
RECORD_HEADERS = {
    'Cache-Control': 'no-store',
    'Content-Security-Policy': "default-src 'none'; style-src 'self'; base-uri 'none'; frame-ancestors 'none'",
    'Referrer-Policy': 'no-referrer',
    'X-Robots-Tag': 'noindex, nofollow',
}
SIGNING_STATUS = """CASE WHEN signed_at IS NOT NULL THEN 'signed'
                WHEN revoked_at IS NOT NULL THEN 'revoked' WHEN expires_at <= :at THEN 'expired'
                WHEN kind = 'guild' AND agreement_version <> (SELECT version FROM guild_signing_agreements
                    ORDER BY id DESC LIMIT 1) THEN 'superseded'
                WHEN kind = 'personal' AND agreement_version <> (SELECT agreement_version FROM host_settlement_config
                    WHERE id = 1) THEN 'superseded'
                ELSE 'pending' END"""
router = APIRouter(prefix=URL)


async def ready(db):
    conn = await db.connection()
    return await conn.run_sync(lambda sync: all(inspect(sync).has_table(table) for table in
                                                ('host_signing_invitations', 'guild_signing_agreements')))


async def ensure_schema(db):
    if not await ready(db):
        raise HTTPException(503, '请先升级 API 数据库，再使用网页签约')


def digest(value):
    return sha256(value.encode()).hexdigest()


def go_back():
    return RedirectResponse(URL, status_code=303)


async def rows(db, query, **values):
    return (await db.execute(text(query), values)).mappings().all()


@router.get('')
async def index(request: Request, admin: Admin, db: DB,
                user_id: int | None = Query(None, gt=0), cursor: int = Query(0, ge=0, le=100_000)):
    installed = await ready(db)
    guild_template = guilds = records = None
    personal_state = await agreement_state(db) if installed else None
    personal_draft_digest = (agreement_digest(personal_state['agreement_draft'])
                             if personal_state and personal_state['agreement_draft'] is not None else None)
    if installed:
        guild_template = await row(db, '''SELECT version, published_at, published_by FROM guild_signing_agreements
                                          ORDER BY id DESC LIMIT 1''')
        guilds = await rows(db, 'SELECT id, name FROM host_guilds ORDER BY name')
        records = await rows(db, f'''SELECT id, kind, user_id, party, signer_name, agreement_version, email, created_at,
            expires_at, signed_at, revoked_at, {SIGNING_STATUS} AS status
            FROM host_signing_invitations ORDER BY created_at DESC, id DESC LIMIT 51 OFFSET :offset''', at=now(), offset=cursor)
    return templates.TemplateResponse(request, 'host_signing.html', dict(
        active_menu='host-signing', csrf=csrf_token(request), url=URL, installed=installed, enabled=bool(public_signing_url()),
        user_id=user_id, personal_state=personal_state, personal_draft_digest=personal_draft_digest,
        guild_template=guild_template, guilds=guilds or [], records=(records or [])[:50],
        cursor=cursor, next_cursor=cursor + 50 if records and len(records) > 50 else None,
    ), headers={'Cache-Control': 'no-store'})


@router.post('/guild-agreement')
async def publish_guild_agreement(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                                  body: str = Form(..., max_length=AGREEMENT_MAX_BYTES),
                                  confirmed: bool = Form(False)):
    check_csrf(request, csrf)
    await ensure_schema(db)
    body = body.replace('\r\n', '\n').replace('\r', '\n').strip()
    if (not confirmed or not body or '\x00' in body
            or len(body.encode()) > AGREEMENT_MAX_BYTES):
        raise HTTPException(422, '请填写正式协议正文，并确认内容已经审核定稿')
    await lock_config(db)
    latest = await row(db, 'SELECT body FROM guild_signing_agreements ORDER BY id DESC LIMIT 1')
    if latest and latest['body'] == body:
        raise HTTPException(409, '协议正文与当前版本一致，无需重复发布')
    published = await rows(db, 'SELECT version FROM guild_signing_agreements')
    numbers = []
    for item in published:
        match = re.fullmatch(AGREEMENT_VERSION, item['version'])
        if match:
            numbers.append(int(match.group(1)))
    number = max(numbers, default=0) + 1
    if number > 99_999_999:
        raise HTTPException(409, '公会协议版本号已达上限')
    version = f'agency-v{number}'
    await db.execute(text('''INSERT INTO guild_signing_agreements (version, body, sha256, published_at, published_by)
        VALUES (:version, :body, :sha, :at, :admin)'''),
        dict(version=version, body=body, sha=digest(body), at=now(), admin=admin))
    await db.commit()
    return go_back()


@router.post('/invitations')
async def issue(request: Request, admin: Admin, db: DB, csrf: str = Form(...),
                kind: Literal['personal', 'guild'] = Form(...), user_id: str = Form('', max_length=12),
                guild_id: str = Form('', max_length=12), signer_name: str = Form(..., max_length=120),
                email: str = Form('', max_length=254), verified: bool = Form(False)):
    check_csrf(request, csrf)
    await ensure_schema(db)
    public_url = public_signing_url()
    if not public_url:
        raise HTTPException(503, '网页签约未启用，请先配置 API 和后台的签约网址')
    name = signer_name.strip()
    if not verified or not name or not name.isprintable():
        raise HTTPException(422, '请先核验签署人身份、联系邮箱和对应的账号／公会，再填写姓名')
    bound_user_id = None
    if kind == 'personal':
        if not re.fullmatch(r'[1-9][0-9]{0,9}', user_id) or int(user_id) > 2_147_483_647:
            raise HTTPException(422, '请输入已通过初审的用户 ID')
        bound_user_id = int(user_id)
        if db.get_bind().dialect.name == 'sqlite':
            await db.execute(text('UPDATE app_users SET is_anchor = is_anchor WHERE user_id = :user_id'),
                             {'user_id': bound_user_id})
        user = await row(db, 'SELECT id, is_review, is_anchor FROM app_users WHERE user_id = :uid' + lock(db),
                         uid=bound_user_id)
        if not user or user['is_review'] or user['is_anchor']:
            raise HTTPException(409, '用户不存在，或者已开通主播或属于审核账号')
        subject_id = user['id']
        applicant = await row(db, 'SELECT * FROM host_applications WHERE account_id = :id' + lock(db), id=subject_id)
        if (not applicant or applicant['user_id'] != bound_user_id or applicant['status'] != 'approved'
                or applicant['host_account_id'] is not None):
            raise HTTPException(409, '个人主播必须先通过初审，且尚未开通')
        email = (applicant['contact_email'] or '').strip()
        party = name
        await lock_config(db)
        agreement = await row(db, '''SELECT a.version, a.body, a.sha256 FROM host_agreements a
            JOIN host_settlement_config c ON c.agreement_version = a.version WHERE c.id = 1''')
    else:
        if not re.fullmatch(r'[1-9][0-9]{0,9}', guild_id) or int(guild_id) > 2_147_483_647:
            raise HTTPException(422, '请选择已核验并录入的公会')
        subject_id = int(guild_id)
        await lock_config(db)
        guild = await row(db, 'SELECT name FROM host_guilds WHERE id = :id', id=subject_id)
        if not guild:
            raise HTTPException(404, '公会不存在')
        party = guild['name']
        email = email.strip()
        agreement = await row(db, 'SELECT version, body, sha256 FROM guild_signing_agreements ORDER BY id DESC LIMIT 1')
    if not agreement or digest(agreement['body']) != agreement['sha256']:
        raise HTTPException(409, '没有可用的正式协议。请先发布并核对协议正文')
    if not re.fullmatch(EMAIL_PATTERN, email):
        raise HTTPException(422, '请核对签署人的有效联系邮箱，不是 PayPal 收款邮箱')
    at = now()
    if await row(db, '''SELECT id FROM host_signing_invitations WHERE kind = :kind AND subject_id = :subject_id
            AND agreement_version = :version AND revoked_at IS NULL AND signed_at IS NULL AND expires_at > :at LIMIT 1''',
                 kind=kind, subject_id=subject_id, at=at, version=agreement['version']):
        raise HTTPException(409, '已有有效邀请。请先撤销旧邀请再重新生成')
    secret = secrets.token_urlsafe(32)
    invitation_id = uuid4().hex
    expires = at + timedelta(days=7)
    await db.execute(text('''INSERT INTO host_signing_invitations
        (id, token_digest, kind, subject_id, user_id, party, signer_name, email, agreement_version,
         agreement_body, agreement_sha256, created_at, created_by, expires_at)
        VALUES (:id, :token, :kind, :subject, :user_id, :party, :name, :email, :version, :body, :sha, :at, :admin, :expires)'''),
        dict(id=invitation_id, token=digest(secret), kind=kind, subject=subject_id, user_id=bound_user_id,
             party=party, name=name, email=email, version=agreement['version'], body=agreement['body'],
             sha=agreement['sha256'], at=at, admin=admin, expires=expires))
    await db.commit()
    return templates.TemplateResponse(request, 'host_signing_record.html', dict(
        url=URL, link=f'{public_url}#{secret}', email=email, expires=expires, reference='CS-' + invitation_id.upper(),
    ), headers=RECORD_HEADERS)


@router.get('/invitations/{invitation_id}')
async def detail(invitation_id: str, request: Request, admin: Admin, db: DB):
    await ensure_schema(db)
    record = await row(db, f'''SELECT kind, user_id, party, signer_name, email, agreement_version, agreement_body,
        agreement_sha256, created_at, created_by, expires_at, revoked_at, revoked_by, verified_at,
        signed_at, signed_name, signed_paypal_email, consent_version, consent_text, {SIGNING_STATUS} AS status
        FROM host_signing_invitations WHERE id = :id''', id=invitation_id, at=now())
    if not record:
        raise HTTPException(404, '签约记录不存在')
    return templates.TemplateResponse(request, 'host_signing_record.html', dict(
        url=URL, reference='CS-' + invitation_id.upper(), record=record,
    ), headers=RECORD_HEADERS)


@router.post('/invitations/{invitation_id}/revoke')
async def revoke(invitation_id: str, request: Request, admin: Admin, db: DB, csrf: str = Form(...)):
    check_csrf(request, csrf)
    await ensure_schema(db)
    result = await db.execute(text('''UPDATE host_signing_invitations SET revoked_at = :at, revoked_by = :admin,
        otp_digest = NULL, proof_digest = NULL WHERE id = :id AND signed_at IS NULL AND revoked_at IS NULL AND expires_at > :at'''),
        dict(id=invitation_id, at=now(), admin=admin))
    if not result.rowcount:
        raise HTTPException(409, '邀请已签、已撤销、已过期或不存在')
    await db.commit()
    return go_back()
