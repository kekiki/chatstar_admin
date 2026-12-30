from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.ai_settings import AISettings, default_ai_settings

router = APIRouter(prefix='/admin')
templates = Jinja2Templates(directory='templates')
MAX_SECONDS = 86_400
MAX_DAILY_LIMIT = 1_000
MAX_GROWTH = 10
Seconds = Annotated[int, Field(ge=1, le=MAX_SECONDS)]


class AISettingsForm(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')

    anchors_online: bool
    auto_reply_enabled: bool
    greetings_enabled: bool
    greeting_first_min_seconds: Seconds
    greeting_first_max_seconds: Seconds
    greeting_initial_min_seconds: Seconds
    greeting_initial_max_seconds: Seconds
    greeting_growth: Annotated[float, Field(ge=1, le=MAX_GROWTH, allow_inf_nan=False)]
    greeting_max_interval_seconds: Seconds
    greeting_daily_limit: Annotated[int, Field(ge=1, le=MAX_DAILY_LIMIT)]

    @model_validator(mode='after')
    def validate_ranges(self):
        if self.greeting_first_min_seconds > self.greeting_first_max_seconds:
            raise ValueError('首条消息最短延迟不能大于最长延迟')
        if self.greeting_initial_min_seconds > self.greeting_initial_max_seconds:
            raise ValueError('初始最短间隔不能大于初始最长间隔')
        if self.greeting_initial_max_seconds > self.greeting_max_interval_seconds:
            raise ValueError('最大基准间隔不能小于初始最长间隔')
        return self


@router.get('/ai_management', response_class=HTMLResponse)
async def ai_management_page(request: Request, db: AsyncSession = Depends(get_db)):
    settings = await db.get(AISettings, 1) or default_ai_settings()
    return templates.TemplateResponse(request, 'ai_management.html', {
        'active_menu': 'ai_management', 'settings': settings,
        'max_seconds': MAX_SECONDS, 'max_daily_limit': MAX_DAILY_LIMIT, 'max_growth': MAX_GROWTH,
    })


@router.put('/api/ai_management')
async def save_ai_settings(data: AISettingsForm, db: AsyncSession = Depends(get_db)):
    values = data.model_dump()
    insert = sqlite_insert if db.get_bind().dialect.name == 'sqlite' else postgres_insert
    await db.execute(insert(AISettings).values(id=1, **values)
                     .on_conflict_do_update(index_elements=[AISettings.id], set_=values))
    await db.commit()
    return {'code': 200, 'msg': 'AI 设置已保存'}
