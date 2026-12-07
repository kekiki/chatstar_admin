import asyncio
import logging

from fastapi import APIRouter, Request, Depends, Form, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool
import auth
from config import ADMIN_CLOUDFLARE_NETWORKS, ADMIN_COOKIE_SECURE, ADMIN_TRUST_FLY
from database import get_db
from login_guard import LoginGuard, client_source

router = APIRouter()
templates = Jinja2Templates(directory="templates")

logger = logging.getLogger('uvicorn.error').getChild('admin_auth')
login_guard = LoginGuard()
password_checks = asyncio.Semaphore(2)
DUMMY_HASH = '$2b$12$H2h9SiN4M/TqvcYbtJTxzOsiMWCa3k2OpD039xi/h6p1Dgv3bQsYO'


def require_login(request: Request, _db: None = Depends(lambda: None)):
    from typing import Optional
    token: Optional[str] = request.cookies.get("admin_token")
    if not token:
        if request.url.path.startswith("/admin/api/"):
            raise HTTPException(status_code=401, detail="未登录或登录已过期")
        raise HTTPException(status_code=302, headers={"location": "/login"})
    username = auth.get_current_admin(token)
    if not username:
        if request.url.path.startswith("/admin/api/"):
            raise HTTPException(status_code=401, detail="未登录或登录已过期")
        raise HTTPException(status_code=302, headers={"location": "/login"})
    return username

def render_login(request, message=None, status_code=200, headers=None):
    tpl = templates.env.get_template("login.html")
    return HTMLResponse(tpl.render(request=request, msg=message), status_code=status_code, headers=headers)


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    return render_login(request)

@router.post("/login")
async def login_submit(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: AsyncSession = Depends(get_db)
):
    import models

    source = client_source(request, ADMIN_TRUST_FLY, ADMIN_CLOUDFLARE_NETWORKS)
    username = username.strip()
    valid_input = 0 < len(username) <= 50 and 0 < len(password.encode('utf-8')) <= 72
    account = username.casefold() if len(username) <= 50 else ''
    wait = login_guard.begin(source, account)
    if wait:
        return render_login(request, '登录尝试过多，请稍后再试', 429, {'Retry-After': str(wait)})

    async with password_checks:
        admin = None
        valid_password = False
        if valid_input:
            result = await db.execute(select(models.AdminUser).where(models.AdminUser.username == username))
            admin = result.scalar_one_or_none()
            hashed = admin.password if admin and admin.password else DUMMY_HASH
            try:
                valid_password = await run_in_threadpool(auth.verify_password, password, hashed)
            except ValueError:
                pass
        if not (admin and admin.password and valid_password):
            login_guard.failed(account)
            logger.warning('Admin login failed (client=%s)', source)
            return render_login(request, '账号密码错误', 401)
        login_guard.succeeded(account)
    token = auth.create_access_token({"sub": username})
    resp = RedirectResponse(url="/admin/dashboard", status_code=302)
    resp.set_cookie(key="admin_token", value=token, httponly=True, secure=ADMIN_COOKIE_SECURE, samesite="strict")
    return resp

@router.get("/logout")
async def logout():
    resp = RedirectResponse("/login")
    resp.delete_cookie("admin_token", secure=CF_ACCESS_REQUIRED, httponly=True, samesite="lax")
    return resp
