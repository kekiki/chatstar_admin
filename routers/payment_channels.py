import re
from typing import Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import JSON, bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from database import get_db
from models import AppList
from models.config import PackagePaymentChannels, PaymentChannelLogo
from routers.auth import require_login

router = APIRouter(prefix='/admin/payment_channels', dependencies=[Depends(require_login)])
templates = Jinja2Templates(directory="templates")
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


@router.get('', response_class=HTMLResponse)
async def payment_channels_page(request: Request, db: AsyncSession = Depends(get_db)):
    apps = (await db.scalars(select(AppList).order_by(AppList.id))).all()
    configured = {row.package_name: row.channels or [] for row in await db.scalars(select(PackagePaymentChannels))}
    logos = {row.channel: row.icon_url for row in await db.scalars(select(PaymentChannelLogo))}
    options = {app.package_name: channel_options(configured.get(app.package_name, ['google_play'])) for app in apps}
    return templates.TemplateResponse(request, 'payment_channels.html', {
        'active_menu': 'payment_channels', 'apps': apps, 'payment_channels': configured,
        'payment_options': options, 'channel_labels': PAYMENT_CHANNEL_LABELS, 'channel_logos': logos,
    })


@router.post('/logo')
async def set_payment_channel_logo(
    channel: str = Form(...),
    icon_url: str = Form('', max_length=2048),
    db: AsyncSession = Depends(get_db),
):
    if channel not in PAYMENT_CHANNEL_LABELS:
        raise HTTPException(422, '支付渠道无效')
    icon_url = icon_url.strip()
    if icon_url:
        try:
            parts = urlsplit(icon_url)
            valid = (parts.scheme == 'https' and parts.hostname and parts.netloc.lower() == parts.hostname
                     and not re.search(r'[\s\\\x00-\x1f\x7f]', icon_url))
        except ValueError:
            valid = False
        if not valid:
            raise HTTPException(422, 'Logo URL 必须是无账号和端口的 HTTPS 图片地址')
        await db.execute(text('''INSERT INTO payment_channel_logos (channel, icon_url) VALUES (:channel, :icon_url)
                                 ON CONFLICT (channel) DO UPDATE SET icon_url = excluded.icon_url'''),
                         {'channel': channel, 'icon_url': icon_url})
    else:
        logo = await db.get(PaymentChannelLogo, channel)
        if logo is not None:
            await db.delete(logo)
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
