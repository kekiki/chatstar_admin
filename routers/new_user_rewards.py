from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models import AppList, AppNewUserReward
from tools import get_page_params

router = APIRouter(prefix='/admin')
templates = Jinja2Templates(directory='templates')
MAX_AMOUNT = 2_147_483_647  # Asset balances and ledger amounts are PostgreSQL INTEGERs.
Amount = Annotated[int, Field(strict=True, ge=0, le=MAX_AMOUNT)]


class RewardSettings(BaseModel):
    model_config = ConfigDict(extra='forbid')

    enabled: Annotated[bool, Field(strict=True)]
    diamonds: Amount
    call_cards: Amount
    match_cards: Amount
    chat_cards: Amount


class NewRewardSettings(RewardSettings):
    package_name: str = Field(min_length=1, max_length=100)


@router.get('/new_user_rewards', response_class=HTMLResponse)
async def new_user_rewards_page(request: Request, package_name: str = '', page: int = Query(1),
                                page_size: str = Query('10'), custom_page_size: str | None = Query(None),
                                db: AsyncSession = Depends(get_db)):
    apps = (await db.scalars(select(AppList).order_by(AppList.app_name, AppList.package_name))).all()
    rewards = {reward.package_name: reward for reward in await db.scalars(select(AppNewUserReward))}
    rows = [(app, rewards[app.package_name]) for app in apps
            if app.package_name in rewards and (not package_name or app.package_name == package_name)]
    page, page_size, offset = get_page_params(page, page_size, custom_page_size)
    total = len(rows)
    total_pages = 1 if page_size is None else (total + page_size - 1) // page_size
    page = min(page, total_pages or 1)
    visible_rows = rows if page_size is None else rows[offset:offset + page_size]
    return templates.TemplateResponse(request, 'new_user_rewards.html', {
        'active_menu': 'new_user_rewards',
        'apps': apps,
        'unconfigured_apps': [app for app in apps if app.package_name and app.package_name not in rewards],
        'rows': visible_rows,
        'page_data': {'page': page, 'page_size': page_size,
                      'page_size_value': 'all' if page_size is None else str(page_size),
                      'total': total, 'total_pages': total_pages},
        'selected_package': package_name,
        'max_amount': MAX_AMOUNT,
    })


@router.post('/api/new_user_rewards')
async def create_new_user_reward(data: NewRewardSettings, db: AsyncSession = Depends(get_db)):
    if await db.scalar(select(AppList.id).where(AppList.package_name == data.package_name)) is None:
        raise HTTPException(404, 'APP 不存在')

    db.add(AppNewUserReward(**data.model_dump()))
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        raise HTTPException(409, '该 APP 已有奖励配置，或 APP 已被删除，请刷新后重试') from exc
    return {'code': 200, 'msg': '新增成功'}


@router.put('/api/new_user_rewards/{package_name}')
async def update_new_user_reward(package_name: str, data: RewardSettings, db: AsyncSession = Depends(get_db)):
    saved = await db.scalar(update(AppNewUserReward).where(AppNewUserReward.package_name == package_name)
                            .values(**data.model_dump()).returning(AppNewUserReward.package_name))
    if saved is None:
        raise HTTPException(404, '奖励配置不存在')
    await db.commit()
    return {'code': 200, 'msg': '保存成功'}


@router.delete('/api/new_user_rewards/{package_name}')
async def delete_new_user_reward(package_name: str, db: AsyncSession = Depends(get_db)):
    removed = await db.scalar(delete(AppNewUserReward).where(AppNewUserReward.package_name == package_name)
                              .returning(AppNewUserReward.package_name))
    if removed is None:
        raise HTTPException(404, '奖励配置不存在')
    await db.commit()
    return {'code': 200, 'msg': '删除成功'}
