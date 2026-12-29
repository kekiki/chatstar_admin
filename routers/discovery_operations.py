"""Manage generic full-width discovery banners (with legacy compatibility)."""
import hashlib
import hmac
import json
import re
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from database import get_db
from image_utils import compress_image
from models import AppConfig, AppList
from r2_client import R2Client

router = APIRouter(prefix='/admin/discovery_operations')
templates = Jinja2Templates(directory='templates')
CONFIG_KEY = 'discovery_operations_v2'
DEFAULT_PACKAGE = 'com.chatstar.kekiki'
MAX_BANNERS = 20
MAX_URL_LENGTH = 8192
MAX_TITLE_LENGTH = 120
VERSION_PATTERN = re.compile(r'^(?:0|[1-9]\d*)(?:\.(?:0|[1-9]\d*)){0,3}$')
# Keep in sync with the API and ChatstarBannerRoute.
BANNER_ROUTES = {
    '/discovery/booking': '主播预约（有可预约班次才显示）',
    '/discovery/cooperation': '主播与公会合作',
    '/storePage': '钻石充值（仅普通用户）',
    '/vipPage': 'VIP（仅普通用户）',
}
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
                'contacts': [{'kind': 'email', 'value': 'nilingqi623@gmail.com', 'enabled': True}],
                'banners': []}
    try:
        data = json.loads(row.value)
        return data if isinstance(data, dict) else {}
    except (TypeError, ValueError):
        return {}


def valid_http_url(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if len(value) > MAX_URL_LENGTH or any(char.isspace() or ord(char) < 32 for char in value):
        return None
    try:
        parsed = urlsplit(value)
        return value if parsed.scheme in {'http', 'https'} and parsed.hostname else None
    except ValueError:
        return None


def valid_version(value: object) -> str | None:
    text = str(value if value is not None else '0').strip()
    return text if VERSION_PATTERN.fullmatch(text) else None


def normalize_banners(raw: object) -> list[dict]:
    if not isinstance(raw, list):
        raise HTTPException(422, 'Banner 配置格式不正确')
    if len(raw) > MAX_BANNERS:
        raise HTTPException(422, f'最多配置 {MAX_BANNERS} 个 Banner')
    result = []
    for index, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise HTTPException(422, f'第 {index + 1} 个 Banner 格式不正确')
        title = entry.get('title')
        background_url = valid_http_url(entry.get('background_url'))
        link_url = entry.get('link_url')
        link_url = link_url.strip() if isinstance(link_url, str) else ''
        if link_url not in BANNER_ROUTES:
            link_url = valid_http_url(link_url)
        start_version = valid_version(entry.get('start_version', '0'))
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > MAX_TITLE_LENGTH:
            raise HTTPException(422, f'第 {index + 1} 个 Banner 标题不能为空且最多 {MAX_TITLE_LENGTH} 个字符')
        if background_url is None:
            raise HTTPException(422, f'第 {index + 1} 个 Banner 背景图必须是 http/https 地址')
        if link_url is None:
            raise HTTPException(422, f'第 {index + 1} 个 Banner 跳转目标须为完整的 http/https 地址或列表中的 App 路由')
        if start_version is None:
            raise HTTPException(422, f'第 {index + 1} 个 Banner 开始版本格式不正确')
        try:
            sort = int(entry.get('sort', index))
        except (TypeError, ValueError):
            raise HTTPException(422, f'第 {index + 1} 个 Banner 排序格式不正确') from None
        banner_id = str(entry.get('id') or f'banner-{index + 1}').strip()
        if len(banner_id) > 64:
            raise HTTPException(422, f'第 {index + 1} 个 Banner ID 过长')
        result.append({
            'id': banner_id,
            'sort': sort,
            'background_url': background_url,
            'title': title.strip(),
            'link_url': link_url,
            'host_visible': entry.get('host_visible') is True,
            'start_version': start_version,
            'enabled': entry.get('enabled') is True,
        })
    return sorted(result, key=lambda item: (item['sort'], item['id']))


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
    banners = settings.get('banners') if isinstance(settings.get('banners'), list) else []
    return templates.TemplateResponse(request=request, name='discovery_operations.html', context={
        'active_menu': 'discovery_operations', 'apps': apps, 'selected': selected,
        'settings': settings, 'banners': banners, 'csrf': csrf(request), 'channels': CHANNELS,
        'banner_routes': BANNER_ROUTES,
        'contacts': contacts, 'contact_order': list(dict.fromkeys([*contacts, *CHANNELS])),
    })


@router.post('/upload_banner_image')
async def upload_banner_image(request: Request, file: UploadFile = File(...),
                             db: AsyncSession = Depends(get_db)):
    from routers.auth import require_login
    require_login(request, db)
    content_type = file.content_type or ''
    if not content_type.startswith('image/'):
        return {'code': 400, 'msg': '只支持图片文件'}
    file_bytes = await file.read()
    if len(file_bytes) > 15 * 1024 * 1024:
        return {'code': 400, 'msg': '图片不能超过 15MB'}
    filename = file.filename or 'discovery-banner.jpg'
    try:
        compressed = await run_in_threadpool(compress_image, file_bytes, 1440, 88)
        file_bytes = compressed.get('bytes', file_bytes)
        if compressed.get('ext'):
            filename = f'{filename.rsplit(".", 1)[0]}.{compressed["ext"]}'
        link = await R2Client().upload_and_get_link(file_bytes, filename)
    except Exception:
        return {'code': 500, 'msg': '图片上传失败'}
    return {'code': 200, 'msg': '上传成功', 'url': link['url']}


@router.post('')
async def save_operations(request: Request, package_name: str = Form(..., max_length=100),
                          csrf_token: str = Form(...), db: AsyncSession = Depends(get_db)):
    if not hmac.compare_digest(csrf_token.encode(), csrf(request).encode()):
        raise HTTPException(403, '表单已失效，请刷新后重试')
    if not await db.scalar(select(AppList.id).where(AppList.package_name == package_name).with_for_update()):
        raise HTTPException(404, '应用不存在')
    form = await request.form()
    row = await db.scalar(config_query(package_name))

    # New generic Banner editor. The presence of this field deliberately takes
    # precedence over the legacy booking/recruitment settings below.
    if 'banners_json' in form:
        try:
            submitted = json.loads(str(form.get('banners_json') or '[]'))
        except (TypeError, ValueError):
            raise HTTPException(422, 'Banner 配置 JSON 无效') from None
        # Keep saved contacts available to the native cooperation page.
        settings = read_settings(row, package_name) if row is not None else {}
        settings['banners'] = normalize_banners(submitted)
    else:
        # Keep accepting old direct form submissions so already-open admin tabs
        # and old automation can be migrated without losing their settings.
        contacts = []
        positions = set()
        for kind, (label, pattern, _) in CHANNELS.items():
            value = str(form.get(f'{kind}_value', '')).strip()
            if kind == 'telegram':
                value = value.removeprefix('@')
            enabled = form.get(f'{kind}_enabled') == '1'
            if not value and not enabled:
                continue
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
    if row is None:
        row = AppConfig(package_name=package_name, app_version='', key=CONFIG_KEY, remark='发现页通用 Banner 配置')
        db.add(row)
    row.value = json.dumps(settings, ensure_ascii=False)
    await db.commit()
    return RedirectResponse(request.url_for('operations_page').include_query_params(package_name=package_name), status_code=303)
