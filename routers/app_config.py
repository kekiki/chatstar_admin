from typing import Literal

from fastapi import APIRouter, Request, Depends, Body, Form, HTTPException, Query
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import JSON, bindparam, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from database import get_db
import models
from models.config import PackagePaymentChannels
from routers.auth import require_login

router = APIRouter()
templates = Jinja2Templates(directory="templates")
PAYMENT_CHANNEL_LABELS = {'google_play': 'Google Play', 'paypal': 'PayPal'}
LEGACY_MODES = {
    frozenset({'google_play'}): 'google_play',
    frozenset({'paypal'}): 'paypal',
    frozenset({'google_play', 'paypal'}): 'both',
}


def channel_options(package_name: str, configured: list[str]):
    allowed = tuple(PAYMENT_CHANNEL_LABELS)
    enabled = tuple(dict.fromkeys(channel for channel in configured if channel in allowed))
    ordered = (*enabled, *(channel for channel in allowed if channel not in enabled))
    return [(channel, PAYMENT_CHANNEL_LABELS[channel], channel in enabled) for channel in ordered]


@router.get("/admin/app_config", response_class=HTMLResponse)
async def app_config_list(request: Request, db: AsyncSession = Depends(get_db), _user=Depends(lambda: None)):
    from routers.auth import require_login
    _user = require_login(request, db)
    stmt = select(models.AppConfig).order_by(models.AppConfig.id.desc())
    result = await db.execute(stmt)
    configs = result.scalars().all()
    app_stmt = select(models.AppList).order_by(models.AppList.id)
    app_result = await db.execute(app_stmt)
    apps = app_result.scalars().all()
    channel_rows = (await db.scalars(select(PackagePaymentChannels))).all()
    configured = {row.package_name: row.channels or [] for row in channel_rows}
    payment_options = {app.package_name: channel_options(app.package_name, configured.get(app.package_name, ['google_play']))
                       for app in apps}
    tpl = templates.env.get_template("app_config_list.html")
    content = tpl.render({"request": request, "active_menu": "app_config", "configs": configs, "apps": apps,
                          "payment_channels": configured, "payment_options": payment_options})
    return HTMLResponse(content)


@router.post('/admin/app_config/payment_channels', dependencies=[Depends(require_login)])
async def set_payment_channels(
    package_name: str = Form(..., max_length=100),
    action: Literal['save', 'reset'] = Form(...),
    channels: list[str] | None = Form(None),
    db: AsyncSession = Depends(get_db),
):
    if not await db.scalar(select(models.AppList.id).where(models.AppList.package_name == package_name)):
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
    return RedirectResponse('/admin/app_config', status_code=303)

@router.post("/admin/api/add_app_config")
async def add_app_config(
    request: Request,
    package_name: str = Body(...),
    app_version: str = Body(""),
    key: str = Body(...),
    value: str = Body(""),
    remark: str = Body(""),
    db: AsyncSession = Depends(get_db),
    _user = Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    stmt = select(models.AppConfig).where(models.AppConfig.package_name == package_name, models.AppConfig.key == key)
    result = await db.execute(stmt)
    exist = result.scalar_one_or_none()
    if exist:
        return {"code": 400, "msg": "该包名下已存在相同key的配置"}
    new_config = models.AppConfig(
        package_name=package_name,
        app_version=app_version,
        key=key,
        value=value,
        remark=remark
    )
    db.add(new_config)
    await db.commit()
    await db.refresh(new_config)
    return {
        "code": 200,
        "msg": "新增成功",
        "config": {
            "id": new_config.id,
            "package_name": new_config.package_name,
            "app_version": new_config.app_version,
            "key": new_config.key,
            "value": new_config.value,
            "remark": new_config.remark,
        }
    }

@router.put("/admin/api/update_app_config")
async def update_app_config(
    request: Request,
    id: int = Body(...),
    package_name: str = Body(...),
    app_version: str = Body(""),
    key: str = Body(...),
    value: str = Body(""),
    remark: str = Body(""),
    db: AsyncSession = Depends(get_db),
    _user = Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    stmt = select(models.AppConfig).where(models.AppConfig.id == id)
    result = await db.execute(stmt)
    config_item = result.scalar_one_or_none()
    if not config_item:
        return {"code": 404, "msg": "配置不存在"}
    duplicate_stmt = select(models.AppConfig).where(models.AppConfig.package_name == package_name, models.AppConfig.key == key, models.AppConfig.id != id)
    duplicate_result = await db.execute(duplicate_stmt)
    duplicate = duplicate_result.scalar_one_or_none()
    if duplicate:
        return {"code": 400, "msg": "该包名下已存在相同key的配置"}
    config_item.package_name = package_name
    config_item.app_version = app_version
    config_item.key = key
    config_item.value = value
    config_item.remark = remark
    await db.commit()
    await db.refresh(config_item)
    return {
        "code": 200,
        "msg": "更新成功",
        "config": {
            "id": config_item.id,
            "package_name": config_item.package_name,
            "app_version": config_item.app_version,
            "key": config_item.key,
            "value": config_item.value,
            "remark": config_item.remark,
        }
    }

@router.delete("/admin/api/delete_app_config")
async def delete_app_config(
    request: Request,
    id: int = Query(...),
    db: AsyncSession = Depends(get_db),
    _user = Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    stmt = select(models.AppConfig).where(models.AppConfig.id == id)
    result = await db.execute(stmt)
    config_item = result.scalar_one_or_none()
    if not config_item:
        return {"code": 404, "msg": "配置不存在"}
    db.delete(config_item)
    await db.commit()
    return {"code": 200, "msg": "删除成功"}
