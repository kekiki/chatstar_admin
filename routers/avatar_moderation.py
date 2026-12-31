"""Version-checked avatar takedowns and review of the next upload."""
import hashlib
import io
import logging
import time
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4

from botocore.exceptions import ClientError
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import exists, select
from sqlalchemy.orm import aliased
from starlette.concurrency import run_in_threadpool

import config
from database import get_db
from media_playback import managed_object_key, r2_public_url
from models import AppUser, AvatarModerationEvent, AvatarReportSnapshot, ChatMessage, UserReport, UserUpload
from models.message import SYSTEM_USER_ID
from r2_client import R2Client
from routers.auth import require_login
from routers.host_settlement import check_csrf, csrf_token

router = APIRouter(dependencies=[Depends(require_login)])
templates = Jinja2Templates(directory='templates')
templates.env.filters['datetime_format'] = lambda value: datetime.fromtimestamp(value, timezone.utc).strftime('%Y-%m-%d %H:%M:%S UTC')
logger = logging.getLogger(__name__)
DEFAULT_KEY = 'defaults/avatars/1_m.jpg'
MAX_BYTES = 8 * 1024 * 1024
REASONS = {
    'sexual_content': ('露骨色情内容', 'sexually explicit content'),
    'impersonation': ('冒充他人', 'impersonation'),
    'harassment': ('骚扰或仇恨内容', 'harassment or hateful content'),
    'other': ('其他违反社区规则的内容', 'content that violates our community rules'),
}
STATE_LABELS = {
    'removed': '已下架 · 等待重传', 'review_required': '等待重传', 'submitted': '待审核',
    'rejected': '复审不通过 · 等待重传', 'approved': '已通过', 'cleared': '已解除复审',
}


def avatar_fingerprint(url):
    if not url:
        return None
    key = managed_object_key(url)
    return hashlib.sha256((f'key:{key}' if key else f'url:{url}').encode()).hexdigest()


async def _account(db, user_id, *, lock=False):
    stmt = select(AppUser).where(AppUser.user_id == user_id)
    if lock:
        stmt = stmt.with_for_update()
    user = await db.scalar(stmt)
    if user is None:
        raise HTTPException(404, '用户不存在')
    return user


async def _history(db, account_id, limit=1):
    return (await db.scalars(select(AvatarModerationEvent).where(
        AvatarModerationEvent.account_id == account_id,
    ).order_by(AvatarModerationEvent.id.desc()).limit(limit))).all()


async def _report_version(db, user_id, report_id):
    return await db.scalar(select(AvatarReportSnapshot.fingerprint).join(
        UserReport, UserReport.id == AvatarReportSnapshot.report_id,
    ).where(UserReport.id == report_id, UserReport.report_user_id == user_id))


def _notice(db, user, action, reason=None, days=0):
    zh = (user.language_code or '').startswith('zh')
    appeal = '如有异议，请联系 ChatStar 客服。' if zh else ' If you think this was a mistake, contact ChatStar Support.'
    if action in ('removed', 'rejected'):
        cn_reason, en_reason = REASONS[reason]
        if zh:
            start = f'你的头像因「{cn_reason}」已下架。' if action == 'removed' else f'你提交的新头像因「{cn_reason}」未通过审核。'
            next_step = f'你暂时不能更换头像，请在 {days} 天后重新提交。' if days else '请重新提交合规头像，审核期间显示默认头像。'
        else:
            start = f'Your profile photo was {"removed" if action == "removed" else "not approved"} for {en_reason}. '
            next_step = (f'You can submit a new photo in {days} day(s).' if days else
                         'Submit a new photo that meets our community rules. The default photo stays visible until approval.')
        content = start + next_step + appeal
    elif action == 'approved':
        content = '你的新头像已审核通过。' if zh else 'Your new profile photo has been approved.'
    else:
        content = '你的头像复审限制已解除。你现在可以在资料页更换头像。' if zh else 'Your photo review restriction has been lifted. You can now change your photo in your profile.'
    db.add(ChatMessage(msg_no=uuid4().hex, sender_id=SYSTEM_USER_ID, receiver_id=user.user_id,
                       msg_type='text', content=content, is_read=False, is_delivered=False,
                       replay_on_reconnect=True, created_time=int(time.time())))


async def _queue_delete(db, user, key):
    # Only remove verified account-owned objects, never shared defaults or external URLs.
    if not key or not key.startswith(('users/', 'approved-avatars/')):
        return None
    upload = await db.get(UserUpload, (config.R2_BUCKET_NAME, key), with_for_update=True)
    if upload is None or upload.owner_account_id != user.id or upload.private_storage:
        return None
    # Keep the deletion job until the presigned PUT is no longer replayable.
    upload.owner_account_id = None
    return key


async def _remove_from_origin(key):
    if key:
        try:
            await run_in_threadpool(lambda: R2Client().delete_file(key))
        except Exception as error:
            # The API's durable queue retries using its bucket credentials.
            logger.warning('Avatar origin deletion queued for retry (%s)', type(error).__name__)


def _checked_image(key, etag):
    client = R2Client()
    try:
        obj = client.r2_client.get_object(Bucket=client.bucket_name, Key=key, IfMatch=etag)
        with obj['Body'] as body:
            if obj.get('ETag') != etag or not 0 < obj.get('ContentLength', 0) <= MAX_BYTES:
                raise HTTPException(409, '待审核文件已变更或过大，请驳回并让用户重新上传')
            data = body.read(MAX_BYTES + 1)
    except ClientError as error:
        if error.response.get('ResponseMetadata', {}).get('HTTPStatusCode') in (404, 412):
            raise HTTPException(409, '待审核文件不存在或已变更，请驳回并让用户重新上传') from None
        raise HTTPException(503, '头像存储暂不可用') from None
    if len(data) > MAX_BYTES:
        raise HTTPException(422, '头像文件过大')
    # Never serve arbitrary user bytes from the admin origin. Preview and publish use the same pixels.
    try:
        with Image.open(io.BytesIO(data), formats=('JPEG', 'PNG', 'WEBP')) as original:
            if original.width * original.height > 12_000_000 or getattr(original, 'is_animated', False):
                raise HTTPException(422, '头像必须为单张图片，且不能超过 1200 万像素')
            image = ImageOps.exif_transpose(original).convert('RGB')
            image.thumbnail((1024, 1024))
            output = io.BytesIO()
            image.save(output, 'JPEG', quality=90)
            return output.getvalue()
    except (UnidentifiedImageError, Image.DecompressionBombError, OSError, ValueError):
        raise HTTPException(422, '待审核文件不是受支持的头像图片') from None


def _publish_image(source_key, etag):
    image = _checked_image(source_key, etag)
    key = f'approved-avatars/{uuid4().hex}.jpg'
    client = R2Client()
    try:
        client.r2_client.put_object(Bucket=client.bucket_name, Key=key, Body=image, ContentType='image/jpeg')
    except ClientError:
        raise HTTPException(503, '发布头像失败，请稍后重试') from None
    return key


@router.get('/admin/avatar-moderation', response_class=HTMLResponse)
async def queue(request: Request, db=Depends(get_db)):
    later = aliased(AvatarModerationEvent)
    event = AvatarModerationEvent
    pending = (await db.execute(select(AppUser.user_id, event.created_at).join(
        event, event.account_id == AppUser.id,
    ).where(event.action == 'submitted', ~exists().where(later.account_id == event.account_id, later.id > event.id))
        .order_by(event.id).limit(100))).all()
    return templates.TemplateResponse(request, 'avatar_moderation.html', {
        'active_menu': 'avatar_moderation', 'pending': pending,
    })


@router.get('/admin/avatar-moderation/{user_id}', response_class=HTMLResponse)
async def detail(request: Request, user_id: int, report_id: int | None = None, db=Depends(get_db)):
    user = await _account(db, user_id)
    history = await _history(db, user.id, 25)
    version = avatar_fingerprint(user.avatar)
    report_version = await _report_version(db, user_id, report_id) if report_id else None
    stored_key = managed_object_key(user.avatar)
    return templates.TemplateResponse(request, 'avatar_moderation.html', {
        'active_menu': 'avatar_moderation', 'user': user, 'history': history,
        'current_avatar': user.resolved_avatar if stored_key else None,
        'version': version, 'is_default': stored_key == DEFAULT_KEY, 'report_id': report_id,
        'can_remove': version and stored_key != DEFAULT_KEY and (not report_id or report_version == version),
        'report_version_matches': report_version is not None and report_version == version,
        'csrf': csrf_token(request), 'states': STATE_LABELS, 'reasons': REASONS,
    })


@router.get('/admin/avatar-moderation/{user_id}/preview/{event_id}')
async def preview(user_id: int, event_id: int, db=Depends(get_db)):
    user = await _account(db, user_id)
    history = await _history(db, user.id)
    if not history or history[0].id != event_id or history[0].action != 'submitted':
        raise HTTPException(404, '待审核头像不存在')
    event = history[0]
    image = await run_in_threadpool(_checked_image, event.candidate_key, event.candidate_etag)
    return Response(image, media_type='image/jpeg', headers={'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})


@router.post('/admin/avatar-moderation/{user_id}')
async def decide(request: Request, user_id: int, action: Literal['remove', 'approve', 'reject', 'clear', 'require_review'] = Form(...),
                 csrf: str = Form(...), version: str = Form(''), event_id: int | None = Form(None),
                 report_id: int | None = Form(None), reason: str = Form(''), days: Literal['0', '1', '7'] = Form('0'),
                 operator: str = Depends(require_login), db=Depends(get_db)):
    check_csrf(request, csrf)
    user = await _account(db, user_id, lock=True)
    history = await _history(db, user.id)
    previous = history[0] if history else None
    if (previous.id if previous else None) != event_id:
        raise HTTPException(409, '审核状态已变更，请刷新后重试')
    fingerprint = avatar_fingerprint(user.avatar)
    if (fingerprint or '') != version:
        raise HTTPException(409, '用户头像已变更，请刷新后重新核实')
    if report_id and (action != 'remove' or not fingerprint or await _report_version(db, user_id, report_id) != fingerprint):
        raise HTTPException(409, '举报时的头像与当前头像不一致，不能按本举报下架')
    if action in ('remove', 'reject') and reason not in REASONS:
        raise HTTPException(422, '请选择违规原因')

    now = int(time.time())
    event = AvatarModerationEvent(account_id=user.id, created_at=now, operator=operator, report_id=report_id)
    key = None
    if action == 'remove':
        if not fingerprint or managed_object_key(user.avatar) == DEFAULT_KEY:
            raise HTTPException(409, '当前没有可下架的头像')
        key = await _queue_delete(db, user, managed_object_key(user.avatar))
        user.avatar = r2_public_url(DEFAULT_KEY)
        event.action, event.fingerprint, event.reason = 'removed', fingerprint, reason
    elif action == 'require_review':
        if (fingerprint and managed_object_key(user.avatar) != DEFAULT_KEY) or (previous and previous.action not in ('approved', 'cleared')):
            raise HTTPException(409, '只有无头像或已重置为默认头像的账户才能补记复审')
        event.action = 'review_required'
    elif action == 'clear':
        if not previous or previous.action in ('approved', 'cleared'):
            raise HTTPException(409, '没有可解除的复审限制')
        event.action = 'cleared'
    else:
        if not previous or previous.action != 'submitted':
            raise HTTPException(409, '没有待审核头像')
        if action == 'approve':
            approved_key = await run_in_threadpool(_publish_image, previous.candidate_key, previous.candidate_etag)
            user.avatar = r2_public_url(approved_key)
            db.add(UserUpload(bucket=config.R2_BUCKET_NAME, object_key=approved_key, owner_account_id=user.id,
                              private_storage=False, delete_after=0))
            event.action = 'approved'
        else:
            key = await _queue_delete(db, user, previous.candidate_key)
            event.action, event.fingerprint, event.reason = 'rejected', previous.fingerprint, reason
    if previous and previous.action == 'submitted':
        previous.candidate_key = previous.candidate_etag = None
    if event.action in ('removed', 'rejected') and days != '0':
        event.blocked_until = now + int(days) * 86400
    db.add(event)
    if action != 'require_review':
        _notice(db, user, event.action, reason, int(days))
    await db.commit()
    await _remove_from_origin(key)
    return RedirectResponse(f'/admin/avatar-moderation/{user_id}', status_code=303)
