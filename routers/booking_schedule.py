"""Operator interface for the same schedule managed inside the host app."""
import hmac
import re

import httpx
from fastapi import APIRouter, Depends, Form, HTTPException, Path, Query, Request
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import BOOKING_SCHEDULE_API_BASE_URL, BOOKING_SCHEDULE_ADMIN_TOKEN
from database import get_db
from models import AppList
from routers.discovery_operations import csrf, templates

router = APIRouter(prefix='/admin/booking_schedule')
ERRORS = {
    'slot_overlap': '所选时段与已有时段或本次提交的其他时段重叠。',
    'slot_time_out_of_range': '时段须精确到分钟，开始时间须在 1 小时后至 30 天内。',
    'slot_limit': '该主播的可管理时段已达 100 条上限。',
    'slot_not_editable': '已预约、已开始或已关闭的时段不能在此操作。',
    'slot_not_found': '未找到该主播的时段。',
    'host_not_found': '未找到该应用下可排班的真人主播，请检查主播 ID。',
    'schedule_disabled': '排班预览目前未启用。',
}
LINE = re.compile(r'(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2}))\s*,\s*(3|5|10)')


def parse_batch(text):
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not 1 <= len(lines) <= 50:
        raise HTTPException(422, '每次录入 1–50 个时段。')
    slots = []
    for index, line in enumerate(lines, 1):
        match = LINE.fullmatch(line)
        if not match:
            raise HTTPException(422, f'第 {index} 个时段格式错误，须填写含时区的开始时间及 3、5 或 10 分钟。')
        starts_at, minutes = match.groups()
        slots.append({'starts_at': starts_at, 'minutes': int(minutes)})
    return {'slots': slots}


async def schedule_request(method, package, user_id, *, slot_id=None, payload=None):
    if not BOOKING_SCHEDULE_API_BASE_URL or not BOOKING_SCHEDULE_ADMIN_TOKEN:
        raise HTTPException(503, '管理后台尚未连接排班 API。')
    path = f'/internal/host-booking-schedule/{user_id}'
    if slot_id:
        path += f'/{slot_id}'
    try:
        async with httpx.AsyncClient(timeout=5, trust_env=False) as client:
            response = await client.request(method, BOOKING_SCHEDULE_API_BASE_URL + path,
                params={'package': package}, headers={'X-Booking-Schedule-Token': BOOKING_SCHEDULE_ADMIN_TOKEN},
                json=payload)
        body = response.json()
    except (httpx.HTTPError, httpx.InvalidURL, ValueError):
        raise HTTPException(502, '暂时无法连接排班 API，请刷新后重试。') from None
    if response.status_code == 200 and isinstance(body, dict) and isinstance(body.get('data'), dict):
        return body['data']
    detail = body.get('detail') if isinstance(body, dict) else None
    if isinstance(detail, str) and detail in ERRORS:
        raise HTTPException(response.status_code, ERRORS[detail])
    if response.status_code == 422:
        raise HTTPException(422, '时段数据无效，请检查日期、时区和时长。')
    raise HTTPException(502, '排班 API 暂不可用，请检查环境配置。')


async def apps_for(db):
    return list(await db.scalars(select(AppList).order_by(AppList.id)))


def verify_package(apps, package):
    if package not in {app.package_name for app in apps}:
        raise HTTPException(404, '应用不存在。')


def verify_form(request, token):
    if not hmac.compare_digest(token.encode(), csrf(request).encode()):
        raise HTTPException(403, '表单已失效，请刷新后重试。')


def page(request, apps, package, user_id, *, data=None, error=None, batch='', status_code=200):
    return templates.TemplateResponse(request=request, name='booking_schedule.html', status_code=status_code,
        context={'active_menu': 'discovery_operations', 'apps': apps, 'selected': package, 'user_id': user_id,
                 'schedule': data, 'error': error, 'batch': batch, 'csrf': csrf(request)})


@router.get('')
async def booking_schedule_page(request: Request, package: str = Query('', max_length=100),
                                user_id: int | None = Query(None, gt=0, le=2_147_483_647),
                                db: AsyncSession = Depends(get_db)):
    apps = await apps_for(db)
    package = package or (apps[0].package_name if apps else '')
    if not package:
        return page(request, apps, package, user_id)
    verify_package(apps, package)
    if user_id is None:
        return page(request, apps, package, user_id)
    try:
        data = await schedule_request('GET', package, user_id)
    except HTTPException as exc:
        return page(request, apps, package, user_id, error=exc.detail, status_code=exc.status_code)
    return page(request, apps, package, user_id, data=data)


def return_to_schedule(request, package, user_id):
    return RedirectResponse(request.url_for('booking_schedule_page').include_query_params(
        package=package, user_id=user_id), status_code=303)


@router.post('')
async def add_booking_slots(request: Request, package: str = Form(..., max_length=100),
                            user_id: int = Form(..., gt=0, le=2_147_483_647),
                            csrf_token: str = Form(..., max_length=256), batch: str = Form(..., max_length=4000),
                            db: AsyncSession = Depends(get_db)):
    verify_form(request, csrf_token)
    apps = await apps_for(db)
    verify_package(apps, package)
    try:
        await schedule_request('POST', package, user_id, payload=parse_batch(batch))
    except HTTPException as exc:
        return page(request, apps, package, user_id, error=exc.detail, batch=batch, status_code=exc.status_code)
    return return_to_schedule(request, package, user_id)


@router.post('/{slot_id}/close')
async def close_booking_slot(request: Request, slot_id: str = Path(pattern=r'^[0-9a-f]{32}$'),
                             package: str = Form(..., max_length=100),
                             user_id: int = Form(..., gt=0, le=2_147_483_647),
                             csrf_token: str = Form(..., max_length=256), db: AsyncSession = Depends(get_db)):
    verify_form(request, csrf_token)
    apps = await apps_for(db)
    verify_package(apps, package)
    try:
        await schedule_request('DELETE', package, user_id, slot_id=slot_id)
    except HTTPException as exc:
        return page(request, apps, package, user_id, error=exc.detail, status_code=exc.status_code)
    return return_to_schedule(request, package, user_id)
