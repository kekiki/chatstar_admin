from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from config import APP_TITLE, APP_HOST, APP_PORT
from routers import auth_router, dashboard_router, user_router, user_report_router, anchor_router, order_router, app_list_router, app_review_router, product_router, gift_router, media_router, task_router, app_config_router
from routers import black_white_router
from routers.host_settlement import router as host_settlement_router

@asynccontextmanager
async def lifespan(app: FastAPI):
    from database import init_db_tables
    await init_db_tables()
    yield

app = FastAPI(title=APP_TITLE, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 生产替换为你的前端域名
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 注册路由
app.include_router(auth_router)
app.include_router(dashboard_router)
app.include_router(user_router)
app.include_router(black_white_router)
app.include_router(user_report_router)
app.include_router(anchor_router)
app.include_router(host_settlement_router)
app.include_router(order_router)
app.include_router(app_list_router)
app.include_router(app_review_router)
app.include_router(product_router)
app.include_router(gift_router)
app.include_router(media_router)
app.include_router(task_router)
app.include_router(app_config_router)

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
