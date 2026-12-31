"""The internal inbox for app feedback. Not a user messaging endpoint."""
from datetime import datetime, timezone
from typing import Annotated, Literal
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import UserFeedback
from routers.auth import require_login
from routers.record_dates import display_time

router = APIRouter(prefix='/admin/user-feedback')
templates = Jinja2Templates(directory='templates')
CATEGORIES = {
    'technical': '功能异常', 'payment': '充值与收益', 'account': '账号问题',
    'suggestion': '产品建议', 'other': '其他',
}
Status = Literal['pending', 'resolved', 'all']
PAGE_SIZE = 30


@router.get('', name='user_feedback_list')
async def list_feedback(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    status: Status = 'pending',
    category: Annotated[str, Query(max_length=24)] = '',
    user_id: Annotated[str, Query(pattern=r'^(?:[1-9][0-9]{0,9})?$')] = '',
    page: Annotated[int, Query(ge=1)] = 1,
):
    if category and category not in CATEGORIES:
        raise HTTPException(422, '无效的反馈类型')
    filters = []
    if status != 'all':
        filters.append(UserFeedback.resolved_at.is_not(None) if status == 'resolved'
                       else UserFeedback.resolved_at.is_(None))
    if category:
        filters.append(UserFeedback.category == category)
    if user_id:
        if int(user_id) > 2147483647:
            raise HTTPException(422, '无效的用户 ID')
        filters.append(UserFeedback.user_id == int(user_id))

    total = await db.scalar(select(func.count()).select_from(UserFeedback).where(*filters))
    pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
    page = min(page, pages)
    rows = (await db.scalars(select(UserFeedback).where(*filters)
                             .order_by(UserFeedback.created_at.desc(), UserFeedback.id.desc())
                             .offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE))).all()
    pending_count = await db.scalar(select(func.count()).select_from(UserFeedback)
                                    .where(UserFeedback.resolved_at.is_(None)))
    params = {'status': status}
    if category:
        params['category'] = category
    if user_id:
        params['user_id'] = user_id
    return templates.TemplateResponse(request=request, name='user_feedback.html', context={
        'active_menu': 'user_feedback', 'categories': CATEGORIES, 'rows': rows,
        'status': status, 'category': category, 'user_id': user_id, 'total': total,
        'pending_count': pending_count, 'page': page, 'pages': pages,
        'query_string': urlencode(params), 'display_time': display_time,
    })


@router.get('/{feedback_id}', name='user_feedback_detail')
async def feedback_detail(request: Request, feedback_id: int, db: Annotated[AsyncSession, Depends(get_db)]):
    entry = await db.get(UserFeedback, feedback_id)
    if entry is None:
        raise HTTPException(404, '没有找到该反馈')
    return templates.TemplateResponse(request=request, name='user_feedback_detail.html', context={
        'active_menu': 'user_feedback', 'entry': entry, 'categories': CATEGORIES,
        'display_time': display_time,
    })


@router.post('/{feedback_id}/status')
async def update_feedback_status(
    feedback_id: int,
    status: Annotated[Literal['pending', 'resolved'], Form()],
    db: Annotated[AsyncSession, Depends(get_db)],
    admin: Annotated[str, Depends(require_login)],
):
    entry = await db.get(UserFeedback, feedback_id, with_for_update=True)
    if entry is None:
        raise HTTPException(404, '没有找到该反馈')
    if status == 'resolved' and entry.resolved_at is None:
        entry.resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
        entry.resolved_by = admin
    elif status == 'pending':
        entry.resolved_at = None
        entry.resolved_by = None
    await db.commit()
    return RedirectResponse(f'/admin/user-feedback/{feedback_id}', status_code=303)
