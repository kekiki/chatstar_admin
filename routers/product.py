import re
import time
from typing import Annotated

from fastapi import APIRouter, Request, Depends, Query, Body, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import Field
from sqlalchemy import select, or_, cast, String, text
from sqlalchemy.ext.asyncio import AsyncSession
from database import get_db
from tools import get_page_params, paginate_query
import models
from routers.payment_channels import EXTERNAL_CHANNEL_LABELS

router = APIRouter()
templates = Jinja2Templates(directory="templates")
ChannelReward = Annotated[int, Field(strict=True, ge=0)]


def channel_rewards_error(rewards: dict[str, int] | None) -> str | None:
    if not rewards:
        return None
    if rewards.keys() - EXTERNAL_CHANNEL_LABELS.keys():
        return "奖励钻石包含无效的第三方支付渠道"


def normalize_product_version(value: str) -> str:
    version = value.strip()
    if not version:
        return '0'
    if len(version) > 32 or not re.fullmatch(r'[0-9]+(?:\.[0-9]+){0,3}', version):
        raise HTTPException(422, '版本格式不正确，请填写 2.1.0 或留空')
    parts = [int(part) for part in version.split('.')]
    return '.'.join(map(str, parts)) if any(parts) else '0'


def version_key(version: str) -> tuple[int, ...]:
    parts = tuple(int(part) for part in version.split('.'))
    return parts + (0,) * (4 - len(parts))


def check_product_version_range(start: str, end: str):
    if end != '0' and version_key(end) <= version_key(start):
        raise HTTPException(422, '结束版本必须大于起始版本')


async def lock_product_writes(db: AsyncSession):
    # Admin writes are infrequent. Serialize validation and writes so concurrent
    # saves cannot both pass the overlap check. Catalog reads remain unlocked.
    dialect = db.get_bind().dialect.name
    if dialect == 'postgresql':
        await db.execute(text('LOCK TABLE app_products IN SHARE ROW EXCLUSIVE MODE'))
    elif dialect == 'sqlite':
        await db.execute(text('UPDATE app_products SET id = id WHERE 1 = 0'))


async def check_version_overlap(db: AsyncSession, package_name: str, sku: str, type_: int,
                                start: str, end: str, exclude_id: int | None = None):
    query = select(models.Product.id, models.Product.start_version, models.Product.end_version).where(
        models.Product.package_name == package_name, models.Product.sku == sku, models.Product.type == type_,
    )
    if exclude_id is not None:
        query = query.where(models.Product.id != exclude_id)
    for product_id, other_start, other_end in (await db.execute(query)).all():
        if (end == '0' or version_key(other_start) < version_key(end)) and (
            other_end == '0' or version_key(start) < version_key(other_end)
        ):
            raise HTTPException(409, f'版本范围与同 SKU、同类型商品 #{product_id} 重叠，请调整起始或结束版本')


@router.get("/admin/product", response_class=HTMLResponse)
async def product_list(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1),
    page_size: str = Query("10"),
    custom_page_size: str | None = Query(None),
    keyword: str = Query("", description="全字段模糊搜索"),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    apps_stmt = select(models.AppList)
    apps_result = await db.execute(apps_stmt)
    apps = apps_result.scalars().all()
    page, page_size, offset = get_page_params(page, page_size, custom_page_size)
    q = select(models.Product).order_by(models.Product.package_name).order_by(models.Product.type).order_by(models.Product.currency_price)

    if keyword:
        q = q.where(
            or_(
                cast(models.Product.id, String).like(f"%{keyword}%"),
                models.Product.package_name.like(f"%{keyword}%"),
                models.Product.sku.like(f"%{keyword}%"),
                models.Product.currency_code.like(f"%{keyword}%")
            )
        )

    page_data = await paginate_query(db, q, offset, page_size)
    return templates.TemplateResponse(request, "product_list.html", {
        "request": request,
        "active_menu": "product",
        "apps": apps,
        "page_data": page_data,
        "external_channels": EXTERNAL_CHANNEL_LABELS,
        "keyword": keyword
    })

@router.post("/admin/api/add_product")
async def add_product(
    request: Request,
    package_name: str = Body(""),
    sku: str = Body(""),
    diamonds: int = Body(0),
    vip_days: int = Body(0),
    reward_diamonds: int = Body(0),
    channel_rewards: dict[str, ChannelReward] | None = Body(None),
    type: int = Body(0),
    discount: int = Body(100),
    currency_code: str = Body("USD"),
    currency_price: float = Body(0),
    call_card_num: int = Body(0),
    match_card_num: int = Body(0),
    chat_card_num: int = Body(0),
    enabled: bool = Body(True),
    start_version: str = Body("0"),
    end_version: str = Body("0"),
    db: AsyncSession = Depends(get_db),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    
    if not package_name:
        return {"code": 400, "msg": "请填写应用包名"}
    if not sku:
        return {"code": 400, "msg": "请填写SKU"}
    if error := channel_rewards_error(channel_rewards):
        return {"code": 400, "msg": error}
    
    min_version = normalize_product_version(start_version)
    max_version = normalize_product_version(end_version)
    check_product_version_range(min_version, max_version)
    await lock_product_writes(db)
    await check_version_overlap(db, package_name, sku, type, min_version, max_version)
    new_product = models.Product(
        package_name=package_name,
        sku=sku,
        diamonds=diamonds,
        vip_days=vip_days,
        reward_diamonds=reward_diamonds,
        channel_rewards=channel_rewards or None,
        type=type,
        discount=discount,
        currency_code=currency_code,
        currency_price=currency_price,
        call_card_num=call_card_num,
        match_card_num=match_card_num,
        chat_card_num=chat_card_num,
        enabled=enabled,
        start_version=min_version,
        end_version=max_version,
        catalog_created_at=int(time.time()),
    )
    db.add(new_product)
    await db.commit()
    await db.refresh(new_product)
    return {
        "code": 200,
        "msg": "新增成功",
        "product": {
            "id": new_product.id,
            "package_name": new_product.package_name,
            "sku": new_product.sku,
            "diamonds": new_product.diamonds,
            "vip_days": new_product.vip_days,
            "reward_diamonds": new_product.reward_diamonds,
            "channel_rewards": new_product.channel_rewards or {},
            "type": new_product.type,
            "discount": new_product.discount,
            "currency_code": new_product.currency_code,
            "currency_price": new_product.currency_price,
            "call_card_num": new_product.call_card_num,
            "match_card_num": new_product.match_card_num,
            "chat_card_num": new_product.chat_card_num,
            "enabled": new_product.enabled,
            "start_version": new_product.start_version,
            "end_version": new_product.end_version,
        }
    }

@router.put("/admin/api/update_product")
async def update_product(
    request: Request,
    id: int = Body(...),
    package_name: str = Body(""),
    sku: str = Body(""),
    diamonds: int | None = Body(None),
    vip_days: int | None = Body(None),
    reward_diamonds: int | None = Body(None),
    channel_rewards: dict[str, ChannelReward] | None = Body(None),
    type: int | None = Body(None),
    discount: int | None = Body(None),
    currency_code: str | None = Body(None),
    currency_price: float | None = Body(None),
    call_card_num: int | None = Body(None),
    match_card_num: int | None = Body(None),
    chat_card_num: int | None = Body(None),
    enabled: bool | None = Body(None),
    start_version: str | None = Body(None),
    end_version: str | None = Body(None),
    db: AsyncSession = Depends(get_db),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    await lock_product_writes(db)
    stmt = select(models.Product).where(models.Product.id == id)
    result = await db.execute(stmt)
    product = result.scalar_one_or_none()
    if not product:
        return {"code": 404, "msg": "商品不存在"}
    if error := channel_rewards_error(channel_rewards):
        return {"code": 400, "msg": error}
    
    min_version = normalize_product_version(start_version) if start_version is not None else product.start_version
    max_version = normalize_product_version(end_version) if end_version is not None else product.end_version
    check_product_version_range(min_version, max_version)
    target = (package_name or product.package_name, sku or product.sku, product.type if type is None else type)
    if (*target, version_key(min_version), version_key(max_version)) != (
        product.package_name, product.sku, product.type, version_key(product.start_version), version_key(product.end_version)
    ):
        await check_version_overlap(db, *target, min_version, max_version, exclude_id=product.id)
    if package_name:
        product.package_name = package_name
    if sku:
        product.sku = sku
    if diamonds is not None:
        product.diamonds = diamonds
    if vip_days is not None:
        product.vip_days = vip_days
    if reward_diamonds is not None:
        product.reward_diamonds = reward_diamonds
    if type is not None:
        product.type = type
    if channel_rewards is not None:
        product.channel_rewards = channel_rewards or None
    if discount is not None:
        product.discount = discount
    if currency_code:
        product.currency_code = currency_code
    if currency_price is not None:
        product.currency_price = currency_price
    if call_card_num is not None:
        product.call_card_num = call_card_num
    if match_card_num is not None:
        product.match_card_num = match_card_num
    if chat_card_num is not None:
        product.chat_card_num = chat_card_num
    
    if enabled is not None:
        product.enabled = enabled
    if start_version is not None:
        product.start_version = min_version
    if end_version is not None:
        product.end_version = max_version

    await db.commit()
    await db.refresh(product)
    return {
        "code": 200,
        "msg": "更新成功",
        "product": {
            "id": product.id,
            "package_name": product.package_name,
            "sku": product.sku,
            "diamonds": product.diamonds,
            "vip_days": product.vip_days,
            "reward_diamonds": product.reward_diamonds,
            "channel_rewards": product.channel_rewards or {},
            "type": product.type,
            "discount": product.discount,
            "currency_code": product.currency_code,
            "currency_price": product.currency_price,
            "call_card_num": product.call_card_num,
            "match_card_num": product.match_card_num,
            "chat_card_num": product.chat_card_num,
            "enabled": product.enabled,
            "start_version": product.start_version,
            "end_version": product.end_version,
        }
    }

@router.delete("/admin/api/delete_product")
async def delete_product(
    request: Request,
    id: int = Query(...),
    db: AsyncSession = Depends(get_db),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    stmt = select(models.Product).where(models.Product.id == id)
    result = await db.execute(stmt)
    product = result.scalar_one_or_none()
    if not product:
        return {"code": 404, "msg": "商品不存在"}
    db.delete(product)
    await db.commit()
    return {"code": 200, "msg": "删除成功"}
