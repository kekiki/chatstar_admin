"""Manage the two typed discovery cards and public cooperation contacts."""
import hashlib
import hmac
import json
import re

from fastapi import APIRouter, Depends, Form, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import AppConfig, AppList

router = APIRouter(prefix='/admin/discovery_operations')
templates = Jinja2Templates(directory='templates')
CONFIG_KEY = 'discovery_operations_v2'
DEFAULT_PACKAGE = 'com.chatstar.kekiki'
CHANNELS = {
    'email': ('邮箱', re.compile(r'[A-Za-z0-9._+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}'), 'name@example.com'),
    'whatsapp': ('WhatsApp', re.compile(r'\+[1-9][0-9]{7,14}'), '+1234567890'),
    'telegram': ('Telegram', re.compile(r'[A-Za-z][A-Za-z0-9_]{4,31}'), '@username'),
}


def csrf(request):
    return hashlib.sha256(('discovery-operations:' + request.cookies.get('admin_token', '')).encode()).hexdigest()


def config_query(package_name):
    return select(AppConfig).where(AppConfig.package_name == package_name, AppConfig.key == CONFIG_KEY).order_by(AppConfig.id.desc()).limit(1)


def read_settings(row, package_name):
    if row is None:
        if package_name != DEFAULT_PACKAGE:
            return {}
        return {'recruitment_enabled': True, 'booking_enabled': True,
                'contacts': [{'kind': 'email', 'value': 'nilingqi623@gmail.com', 'enabled': True}]}
    try:
        data = json.loads(row.value)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


@router.get('')
async def operations_page(request: Request, package_name: str | None = Query(None, max_length=100),
                          db: AsyncSession = Depends(get_db)):
    apps = (await db.scalars(select(AppList).order_by(AppList.id))).all()
    names = {app.package_name for app in apps}
    if package_name and package_name not in names:
        raise HTTPException(404, '应用不存在')
    selected = package_name or (DEFAULT_PACKAGE if DEFAULT_PACKAGE in names
                               else (apps[0].package_name if apps else None))
    settings = read_settings(await db.scalar(config_query(selected)), selected) if selected else {}
    raw_contacts = settings.get('contacts')
    contacts = {entry['kind']: entry for entry in raw_contacts
                if isinstance(entry, dict) and isinstance(entry.get('kind'), str) and entry['kind'] in CHANNELS
                } if isinstance(raw_contacts, list) else {}
    return templates.TemplateResponse(request=request, name='discovery_operations.html', context={
        'active_menu': 'discovery_operations', 'apps': apps, 'selected': selected,
        'settings': settings, 'csrf': csrf(request), 'channels': CHANNELS,
        'contacts': contacts, 'contact_order': list(dict.fromkeys([*contacts, *CHANNELS])),
    })


@router.post('')
async def save_operations(request: Request, package_name: str = Form(..., max_length=100),
                          csrf_token: str = Form(...), db: AsyncSession = Depends(get_db)):
    if not hmac.compare_digest(csrf_token.encode(), csrf(request).encode()):
        raise HTTPException(403, '表单已失效，请刷新后重试')
    # Lock the owning app while creating/updating its single configuration row.
    if not await db.scalar(select(AppList.id).where(AppList.package_name == package_name).with_for_update()):
        raise HTTPException(404, '应用不存在')
    form = await request.form()
    contacts = []
    positions = set()
    for kind, (label, pattern, _) in CHANNELS.items():
        value = str(form.get(f'{kind}_value', '')).strip()
        if kind == 'telegram':
            value = value.removeprefix('@')
        enabled = form.get(f'{kind}_enabled') == '1'
        if not value and not enabled:
            continue  # Clearing and disabling a channel deletes its saved value.
        order = form.get(f'{kind}_order')
        if order not in {'1', '2', '3'} or order in positions:
            raise HTTPException(422, '已配置渠道的展示顺序须为不重复的 1、2、3')
        if len(value) > 254 or not pattern.fullmatch(value):
            raise HTTPException(422, f'{label}联系方式格式不正确')
        positions.add(order)
        contacts.append((order, {'kind': kind, 'value': value, 'enabled': enabled}))
    settings = {
        'recruitment_enabled': form.get('recruitment_enabled') == '1',
        'booking_enabled': form.get('booking_enabled') == '1',
        'contacts': [channel for _, channel in sorted(contacts)],
    }
    row = await db.scalar(config_query(package_name))
    if row is None:
        row = AppConfig(package_name=package_name, app_version='', key=CONFIG_KEY, remark='发现页运营位 V2')
        db.add(row)
    row.value = json.dumps(settings, ensure_ascii=False)
    await db.commit()
    return RedirectResponse(request.url_for('operations_page').include_query_params(package_name=package_name), status_code=303)
