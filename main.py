from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Request
from fastapi.responses import PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pathlib import Path
from urllib.parse import urlsplit
from cloudflare_access import AccessVerifier, CloudflareAccessMiddleware
from config import ADMIN_PUBLIC_HOST, APP_TITLE, APP_HOST, APP_PORT, CF_ACCESS_REQUIRED, get_env
from routers import auth_router, dashboard_router, user_router, user_report_router, anchor_router, order_router, app_list_router, app_review_router, product_router, gift_router, media_router, task_router, app_config_router
from routers import black_white_router
from routers.auth import require_login
from routers.avatar_moderation import router as avatar_moderation_router
from routers.call_records import router as call_records_router
from routers.gift_records import router as gift_records_router
from routers.host_settlement import router as host_settlement_router
from routers.host_guild import router as host_guild_router
from routers.host_signing import router as host_signing_router
from routers.payment_channels import router as payment_channels_router
from routers.new_user_rewards import router as new_user_rewards_router
from routers.discovery_operations import router as discovery_operations_router
from routers.booking_records import router as booking_records_router
from routers.user_feedback import router as user_feedback_router
from routers.ai_management import router as ai_management_router
from routers.party_management import router as party_management_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    from database import init_db_tables
    await init_db_tables()
    yield

app = FastAPI(title=APP_TITLE, lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.mount('/static', StaticFiles(directory=Path(__file__).resolve().parent / 'static'), name='static')


@app.middleware('http')
async def secure_admin_requests(request: Request, call_next):
    if ADMIN_PUBLIC_HOST and not (request.method == 'GET' and request.url.path == '/health'):
        if request.headers.getlist('host') != [ADMIN_PUBLIC_HOST]:
            return PlainTextResponse('Forbidden', 403, headers={'Cache-Control': 'no-store'})
        if request.method not in {'GET', 'HEAD', 'OPTIONS'}:
            try:
                source = urlsplit(request.headers.get('origin') or request.headers.get('referer', ''))
                valid_origin = source.scheme == 'https' and source.netloc == ADMIN_PUBLIC_HOST
            except ValueError:
                valid_origin = False
            if not valid_origin:
                return PlainTextResponse('Forbidden', 403, headers={'Cache-Control': 'no-store'})
    response = await call_next(request)
    response.headers['Cache-Control'] = 'no-store'
    return response


if CF_ACCESS_REQUIRED:
    verifier = AccessVerifier(get_env('CF_ACCESS_TEAM_DOMAIN'), get_env('CF_ACCESS_AUD'))
    app.add_middleware(CloudflareAccessMiddleware, verifier=verifier, public_host=ADMIN_PUBLIC_HOST)


@app.get('/health', include_in_schema=False)
async def health():
    return PlainTextResponse('ok')


app.include_router(auth_router)
for route_group in (
    dashboard_router, user_router, user_report_router, avatar_moderation_router, anchor_router, host_settlement_router, host_guild_router,
    call_records_router, gift_records_router, order_router, app_list_router, app_review_router, product_router, gift_router, media_router,
    task_router, app_config_router, payment_channels_router, new_user_rewards_router, black_white_router,
    discovery_operations_router, booking_records_router, ai_management_router, party_management_router, host_signing_router, user_feedback_router,
):
    app.include_router(route_group, dependencies=[Depends(require_login)])

# 首页自动跳转看板
@app.get("/admin")
async def admin_index():
    return RedirectResponse("/admin/dashboard")

@app.get("/")
async def home():
    return RedirectResponse("/admin/dashboard")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host=APP_HOST, port=APP_PORT, reload=True)
