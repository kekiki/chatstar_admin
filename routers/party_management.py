import json
from typing import Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import AppConfig, AppList, Media, AppUser
from party_settings import DEFAULT_PACKAGE, PARTY_CONFIG_KEY

router = APIRouter(prefix='/admin')
templates = Jinja2Templates(directory='templates')


class VideoPricing(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    media_id: int = Field(ge=1)
    mode: Literal['paid', 'free', 'vip_free']
    free_seconds: int = Field(ge=0, le=3600)
    price_multiplier_bps: int = Field(ge=0, le=500000)


class PartySettingsForm(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    package_name: str = Field(min_length=1, max_length=100)
    enabled: bool
    show_real_online: bool
    show_recorded: bool
    default_mode: Literal['paid', 'free', 'vip_free']
    default_free_seconds: int = Field(ge=0, le=3600)
    default_price_multiplier_bps: int = Field(ge=0, le=500000)
    videos: list[VideoPricing] = Field(default_factory=list, max_length=5000)


def _parse(raw: str | None) -> dict:
    try:
        value = json.loads(raw or '')
    except (TypeError, ValueError):
        value = {}
    if not isinstance(value, dict):
        value = {}
    default = value.get('recorded_default') if isinstance(value.get('recorded_default'), dict) else {}
    return {
        'enabled': value.get('enabled', True) is True,
        'show_real_online': value.get('show_real_online', True) is True,
        'show_recorded': value.get('show_recorded', True) is True,
        'default_mode': default.get('mode', value.get('recorded_pricing_mode', 'paid'))
            if default.get('mode', value.get('recorded_pricing_mode', 'paid')) in {'paid', 'free', 'vip_free'} else 'paid',
        'default_free_seconds': int(default.get('free_seconds', value.get('free_seconds', 30)) or 0),
        'default_price_multiplier_bps': int(default.get('price_multiplier_bps', value.get('price_multiplier_bps', 12000)) or 0),
        'videos': value.get('recorded_videos', {}) if isinstance(value.get('recorded_videos'), dict) else {},
    }


async def _config(db: AsyncSession, package_name: str):
    return await db.scalar(select(AppConfig).where(
        AppConfig.package_name == package_name, AppConfig.key == PARTY_CONFIG_KEY,
    ).order_by(AppConfig.id.desc()).limit(1))


@router.get('/party', response_class=HTMLResponse)
async def party_page(request: Request, db: AsyncSession = Depends(get_db),
                     package_name: str = Query(DEFAULT_PACKAGE)):
    from routers.auth import require_login
    require_login(request, db)
    apps = list(await db.scalars(select(AppList).order_by(AppList.id)))
    if apps and package_name not in {app.package_name for app in apps}:
        package_name = apps[0].package_name
    config = await _config(db, package_name)
    settings = _parse(config.value if config else None)
    media_rows = list(await db.scalars(select(Media).where(
        Media.is_video.is_(True), Media.video_type != 0,
    ).order_by(Media.created_time.desc(), Media.id.desc())))
    users = {user.user_id: user.nickname for user in await db.scalars(select(AppUser).where(
        AppUser.user_id.in_({row.user_id for row in media_rows})
    ))} if media_rows else {}
    return templates.TemplateResponse(request, 'party_management.html', {
        'request': request, 'active_menu': 'party_management', 'apps': apps,
        'selected_package': package_name, 'settings': settings,
        'media_rows': media_rows, 'user_names': users,
    })


@router.put('/api/party')
async def save_party_settings(data: PartySettingsForm, db: AsyncSession = Depends(get_db)):
    media_ids = {media_id for media_id in await db.scalars(select(Media.id).where(
        Media.id.in_([item.media_id for item in data.videos]),
        Media.is_video.is_(True), Media.video_type != 0,
    ))}
    overrides = {
        str(item.media_id): {
            'mode': item.mode,
            'free_seconds': item.free_seconds,
            'price_multiplier_bps': item.price_multiplier_bps,
        }
        for item in data.videos if item.media_id in media_ids
    }
    payload = {
        'enabled': data.enabled,
        'show_real_online': data.show_real_online,
        'show_recorded': data.show_recorded,
        'recorded_default': {
            'mode': data.default_mode,
            'free_seconds': data.default_free_seconds,
            'price_multiplier_bps': data.default_price_multiplier_bps,
        },
        'recorded_videos': overrides,
    }
    config = await _config(db, data.package_name)
    if config is None:
        config = AppConfig(package_name=data.package_name, app_version='', key=PARTY_CONFIG_KEY)
        db.add(config)
    config.value = json.dumps(payload, ensure_ascii=False, separators=(',', ':'))
    config.remark = 'Party Tab、真实在线主播与预录视频计费配置'
    await db.commit()
    return {'code': 200, 'msg': 'Party 设置已保存'}
