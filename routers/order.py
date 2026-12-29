from fastapi import APIRouter, Request, Depends, Query, Body, HTTPException
from fastapi.responses import HTMLResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import String, cast, select, or_, case
from sqlalchemy.ext.asyncio import AsyncSession
from database import get_db
from tools import get_page_params, paginate_query
import models
import io
import time
import datetime
from urllib.parse import quote
from uuid import uuid4
from models.message import SYSTEM_USER_ID
from models.transaction import Transaction, ASSET_DIAMOND, ASSET_VIP, TRANSACTION_PURCHASE

router = APIRouter()
templates = Jinja2Templates(directory="templates")

def datetime_format(timestamp):
    if not timestamp:
        return ""
    try:
        dt = datetime.datetime.fromtimestamp(int(timestamp))
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return str(timestamp)

templates.env.filters["datetime_format"] = datetime_format

def _filter_orders(query, keyword: str, status: int):
    if keyword:
        pattern = f"%{keyword}%"
        query = query.where(or_(
            cast(models.PayOrder.id, String).like(pattern),
            cast(models.PayOrder.user_id, String).like(pattern),
            models.PayOrder.order_no.like(pattern),
            models.PayOrder.transaction_no.like(pattern),
            models.PayOrder.google_order_id.like(pattern),
        ))
    if status in (0, 1, 2, 3):
        query = query.where(models.PayOrder.order_status == status)
    return query

@router.get("/admin/order", response_class=HTMLResponse)
async def order_list(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1),
    page_size: str = Query("10"),
    custom_page_size: str | None = Query(None),
    keyword: str = Query("", description="全字段模糊搜索"),
    status: int = Query(-1),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    page, page_size, offset = get_page_params(page, page_size, custom_page_size)
    q = select(models.PayOrder).order_by(
        models.PayOrder.created_time.desc().nulls_last(),
        models.PayOrder.id.desc(),
    )

    q = _filter_orders(q, keyword, status)

    page_data = await paginate_query(db, q, offset, page_size)

    app_result = await db.execute(select(models.AppList))
    app_name_map = {
        app.package_name: app.app_name
        for app in app_result.scalars().all()
        if getattr(app, "package_name", None)
    }

    product_result = await db.scalars(select(models.Product).order_by(models.Product.id.desc()))
    products_by_key = {}
    for product in product_result:
        products_by_key.setdefault((product.package_name, product.sku, product.type), []).append(product)
    product_price_map = {}
    for order in page_data['list']:
        if order.product_snapshot is not None:
            product_price_map[order.id] = order.product_snapshot['currency_price']
            continue
        for product in products_by_key.get((order.package_name, order.sku, order.type), ()):
            if product.catalog_created_at is None or product.catalog_created_at < (order.created_time or 0):
                product_price_map[order.id] = product.currency_price
                break

    return templates.TemplateResponse(request, "order_list.html", {
        "request": request,
        "active_menu": "order",
        "page_data": page_data,
        "keyword": keyword,
        "status": status,
        "app_name_map": app_name_map,
        "product_price_map": product_price_map,
    })

@router.get("/admin/order/export")
async def export_order(
    request: Request,
    db: AsyncSession = Depends(get_db),
    keyword: str = Query(""),
    status: int = Query(-1),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    q = select(models.PayOrder)
    q = _filter_orders(q, keyword, status)
    result = await db.execute(q)
    order_list = result.scalars().all()

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "订单数据"
    header = ["订单ID", "用户ID", "订单号", "创建时间", "SKU", "商品类型", "订单状态", "货币代码", "货币价格"]
    ws.append(header)
    for od in order_list:
        status_text = {0: "待支付", 1: "支付成功", 2: "支付失败", 3: "已退单"}.get(od.order_status, "未知")
        discount_text = {0: "钻石", 1: "首充", 2: "VIP"}.get(od.type, "未知")
        row = [od.id, od.user_id, od.order_no, od.created_time, od.sku, discount_text, status_text, od.currency_code, od.currency_price]
        ws.append(row)

    stream = io.BytesIO()
    wb.save(stream)
    stream.seek(0)
    return StreamingResponse(
        io.BytesIO(stream.read()),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": (
                'attachment; filename="order_export.xlsx"; '
                f"filename*=UTF-8''{quote('订单列表.xlsx')}"
            )
        }
    )

async def _grant_order_assets(db: AsyncSession, order: models.PayOrder, now: int):
    if not order.user_id:
        raise HTTPException(409, "订单缺少用户信息，无法补单")

    if order.product_snapshot is not None:
        terms = order.product_snapshot
        product = models.Product(diamonds=terms['diamonds'], reward_diamonds=terms['reward_diamonds'],
                                 vip_days=terms['vip_days'])
    else:
        # Legacy orders may be supplemented across apps; prefer the order's
        # original package without using a revision added after it was placed.
        product = await db.scalar(
            select(models.Product)
            .where(
                models.Product.sku == order.sku,
                models.Product.type == order.type,
                or_(models.Product.catalog_created_at.is_(None),
                    models.Product.catalog_created_at < (order.created_time or 0)),
            )
            .order_by(
                case((models.Product.package_name == order.package_name, 0), else_=1),
                models.Product.id.desc(),
            )
            .limit(1)
        )
    if product is None:
        raise HTTPException(409, "未找到匹配 SKU 和类型的商品，无法补单")

    user = await db.scalar(
        select(models.AppUser)
        .where(models.AppUser.user_id == order.user_id)
        .with_for_update()
    )
    if user is None:
        raise HTTPException(409, "未找到订单对应的用户，无法补单")

    if order.type in (0, 1):
        amount = max(0, product.diamonds or 0) + max(0, product.reward_diamonds or 0)
        if amount <= 0:
            raise HTTPException(409, "商品未配置可发放的钻石，无法补单")
        user.balance = max(0, (user.balance or 0) + amount)
        user.total = max(0, (user.total or 0) + amount)
        asset_type = ASSET_DIAMOND
    elif order.type == 2:
        amount = product.vip_days or 0
        if amount <= 0:
            raise HTTPException(409, "商品未配置有效的 VIP 天数，无法补单")
        user.vip_expire_time = max(user.vip_expire_time or 0, now) + amount * 86400
        asset_type = ASSET_VIP
    else:
        raise HTTPException(409, "订单商品类型不支持补单")

    db.add(Transaction(user_id=user.user_id, amount=amount, asset_type=asset_type,
                       transaction_type=TRANSACTION_PURCHASE))
    if asset_type == ASSET_DIAMOND:
        message = f"Recharge successful! {amount} diamonds have been credited to your account."
    else:
        message = f"Recharge successful! {amount} days of VIP have been credited to your account."
    # The API delivers this row only after the grant and paid status commit.
    db.add(models.ChatMessage(
        msg_no=uuid4().hex, sender_id=SYSTEM_USER_ID, receiver_id=user.user_id,
        msg_type="text", content=message, created_time=now,
        replay_on_reconnect=True, refresh_assets_on_delivery=True,
    ))


@router.post("/admin/api/supplement_order")
async def supplement_order(
    request: Request,
    id: int = Body(..., embed=True),
    db: AsyncSession = Depends(get_db),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    # Serialize retries and concurrent Google verification on the same order.
    order = await db.scalar(select(models.PayOrder).where(models.PayOrder.id == id).with_for_update())
    if order is None:
        raise HTTPException(404, "订单不存在")
    if order.pp_id == 2:
        raise HTTPException(409, "PayPal 订单只能通过 PayPal 确认到账，不能手动补单")
    if order.order_status == 1:
        raise HTTPException(409, "订单已支付，无需补单")
    if order.order_status == 3:
        raise HTTPException(409, "订单已退单，无法补单")

    now = int(time.time())
    await _grant_order_assets(db, order, now)
    order.order_status = 1
    order.updated_time = now
    await db.commit()
    return {"code": 200, "msg": "补单成功"}
