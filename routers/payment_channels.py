import logging
from pathlib import PurePosixPath
from typing import Literal
from urllib.parse import urlsplit

from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import JSON, bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool
from database import get_db
from media_playback import r2_public_url
from models import AppList
from models.config import PackagePaymentChannels, PaymentChannelLogo
from r2_client import R2Client
from routers.auth import require_login

router = APIRouter(prefix='/admin/payment_channels', dependencies=[Depends(require_login)])
templates = Jinja2Templates(directory="templates")
logger = logging.getLogger(__name__)
ICON_PREFIX = 'defaults/channels/'
ICON_EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp'}
DEFAULT_ICON = '__default__'
ICON_LIST_CONFIG = Config(connect_timeout=3, read_timeout=5, retries={'total_max_attempts': 2})
PAYMENT_CHANNEL_LABELS = {'google_play': 'Google Play', 'paypal': 'PayPal'}
EXTERNAL_CHANNEL_LABELS = {channel: title for channel, title in PAYMENT_CHANNEL_LABELS.items() if channel != 'google_play'}
LEGACY_MODES = {
    frozenset({'google_play'}): 'google_play',
    frozenset({'paypal'}): 'paypal',
    frozenset({'google_play', 'paypal'}): 'both',
}


def channel_options(configured: list[str]):
    allowed = tuple(PAYMENT_CHANNEL_LABELS)
    enabled = tuple(dict.fromkeys(channel for channel in configured if channel in allowed))
    ordered = (*enabled, *(channel for channel in allowed if channel not in enabled))
    return [(channel, PAYMENT_CHANNEL_LABELS[channel], channel in enabled) for channel in ordered]


def is_channel_icon_key(key: str) -> bool:
    if not key.startswith(ICON_PREFIX) or '\\' in key or len(key) > 1024:
        return False
    name = key[len(ICON_PREFIX):]
    return (all(part not in ('', '.', '..') for part in name.split('/'))
            and not any(ord(character) < 32 or ord(character) == 127 for character in name)
            and PurePosixPath(name).suffix.lower() in ICON_EXTENSIONS)


def list_channel_icons() -> dict[str, str]:
    origin = urlsplit(r2_public_url(''))
    if origin.scheme != 'https' or not origin.hostname or origin.netloc.lower() != origin.hostname:
        raise ValueError('Channel icons require an HTTPS R2 public domain')
    client = R2Client(client_config=ICON_LIST_CONFIG)
    icons = {}
    for key in client.list_object_keys(ICON_PREFIX):
        if is_channel_icon_key(key):
            url = r2_public_url(key)
            if len(url) <= 2048:
                icons[key] = url
    return dict(sorted(icons.items(), key=lambda item: item[0].casefold()))


async def load_channel_icons() -> dict[str, str]:
    try:
        return await run_in_threadpool(list_channel_icons)
    except (BotoCoreError, ClientError, ValueError) as error:
        logger.warning('Could not list payment channel icons: %s', type(error).__name__)
        raise HTTPException(503, '暂时无法读取 R2 渠道图标，请检查 R2 配置及读取权限。') from error


@router.get('', response_class=HTMLResponse)
async def payment_channels_page(request: Request, db: AsyncSession = Depends(get_db)):
    try:
        icons = await load_channel_icons()
        icon_error = None
    except HTTPException as error:
        icons = {}
        icon_error = error.detail
    apps = (await db.scalars(select(AppList).order_by(AppList.id))).all()
    configured = {row.package_name: row.channels or [] for row in await db.scalars(select(PackagePaymentChannels))}
    logos = {row.channel: row.icon_url for row in await db.scalars(select(PaymentChannelLogo))}
    options = {app.package_name: channel_options(configured.get(app.package_name, ['google_play'])) for app in apps}
    return templates.TemplateResponse(request, 'payment_channels.html', {
        'active_menu': 'payment_channels', 'apps': apps, 'payment_channels': configured,
        'payment_options': options, 'channel_labels': PAYMENT_CHANNEL_LABELS, 'channel_logos': logos,
        'icon_options': [(key, key[len(ICON_PREFIX):], url) for key, url in icons.items()],
        'available_icon_urls': set(icons.values()), 'icon_error': icon_error, 'default_icon': DEFAULT_ICON,
    })


@router.post('/logo')
async def set_payment_channel_logo(
    channel: str = Form(...),
    icon_key: str = Form(..., max_length=1024),
    db: AsyncSession = Depends(get_db),
):
    if channel not in PAYMENT_CHANNEL_LABELS:
        raise HTTPException(422, '支付渠道无效')
    if icon_key == DEFAULT_ICON:
        logo = await db.get(PaymentChannelLogo, channel)
        if logo is not None:
            await db.delete(logo)
    else:
        if not is_channel_icon_key(icon_key):
            raise HTTPException(422, '请选择 R2 渠道目录内的图片。')
        icon_url = (await load_channel_icons()).get(icon_key)
        if icon_url is None:
            raise HTTPException(422, '选中的渠道图标已不存在，请刷新页面重新选择。')
        await db.execute(text('''INSERT INTO payment_channel_logos (channel, icon_url) VALUES (:channel, :icon_url)
                                 ON CONFLICT (channel) DO UPDATE SET icon_url = excluded.icon_url'''),
                         {'channel': channel, 'icon_url': icon_url})
    await db.commit()
    return RedirectResponse('/admin/payment_channels', status_code=303)


@router.post('')
async def set_payment_channels(
    package_name: str = Form(..., max_length=100),
    action: Literal['save', 'reset'] = Form(...),
    channels: list[str] | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    if not await db.scalar(select(AppList.id).where(AppList.package_name == package_name)):
        raise HTTPException(404, '应用不存在')
    if action == 'reset':
        await db.execute(text('DELETE FROM package_payment_channels WHERE package_name = :package_name'),
                         {'package_name': package_name})
    else:
        channels = channels or []
        if any(channel not in PAYMENT_CHANNEL_LABELS for channel in channels) or len(set(channels)) != len(channels):
            raise HTTPException(422, '支付渠道无效或重复')
        upsert = text('''INSERT INTO package_payment_channels (package_name, mode, channels)
                         VALUES (:package_name, :mode, :channels)
                         ON CONFLICT (package_name) DO UPDATE SET mode = excluded.mode, channels = excluded.channels''')
        await db.execute(upsert.bindparams(bindparam('channels', type_=JSON)), {
            'package_name': package_name, 'channels': channels,
            'mode': LEGACY_MODES.get(frozenset(channels), 'disabled'),
        })
    await db.commit()
    return RedirectResponse('/admin/payment_channels', status_code=303)
