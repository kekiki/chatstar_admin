from fastapi import APIRouter, Request, Depends, Query, Body, UploadFile, File, Response, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import select, or_, cast, String
from sqlalchemy.ext.asyncio import AsyncSession
from database import get_db
from tools import get_page_params, paginate_query
import models
from datetime import datetime, timedelta, timezone
import logging
import shutil
import tempfile

from jose import JWTError, jwt
from starlette.concurrency import run_in_threadpool
import config
from r2_client import R2Client, PrivateMediaR2Client
from image_utils import compress_image
from media_playback import managed_object_key

# Optional import for video thumbnail generation
try:
    from moviepy.video.io.VideoFileClip import VideoFileClip
    MOVIEPY_AVAILABLE = True
except ImportError:
    MOVIEPY_AVAILABLE = False

logger = logging.getLogger(__name__)
router = APIRouter()
templates = Jinja2Templates(directory="templates")

def _store_media_source(media, url):
    key = managed_object_key(url) if media.uses_managed_playback else None
    media.object_key = key
    media.url = '' if key else url


def _private_upload_token(key, video_type, admin):
    return jwt.encode({
        'purpose': 'private_media_upload', 'admin': admin, 'key': key, 'video_type': video_type,
        'exp': datetime.now(timezone.utc) + timedelta(hours=1),
    }, config.SECRET_KEY, algorithm=config.ALGORITHM)


def _private_upload_key(token, video_type, admin):
    try:
        claims = jwt.decode(token, config.SECRET_KEY, algorithms=[config.ALGORITHM],
                            options={'require_exp': True})
    except JWTError:
        return None
    if (claims.get('purpose') == 'private_media_upload' and claims.get('admin') == admin
            and claims.get('video_type') == video_type):
        return claims.get('key')
    return None


def generate_video_thumbnail(video_file):
    """Copy the spooled upload in chunks so long recordings stay off the heap."""
    if not MOVIEPY_AVAILABLE:
        return None
    try:
        from io import BytesIO
        from PIL import Image

        with tempfile.NamedTemporaryFile(suffix='.mp4') as temporary:
            video_file.seek(0)
            shutil.copyfileobj(video_file, temporary, length=1024 * 1024)
            temporary.flush()
            with VideoFileClip(temporary.name, audio=False) as clip:
                frame = clip.get_frame(min(1.0, clip.duration / 2))
            output = BytesIO()
            Image.fromarray(frame).save(output, 'JPEG')
            return output.getvalue()
    except Exception as error:
        logger.warning('Could not generate media thumbnail (%s)', type(error).__name__)
        return None
    finally:
        video_file.seek(0)


@router.get("/admin/media", response_class=HTMLResponse)
async def media_list(
    request: Request,
    db: AsyncSession = Depends(get_db),
    page: int = Query(1),
    page_size: str = Query("10"),
    custom_page_size: str | None = Query(None),
    keyword: str = Query("", description="全字段模糊搜索"),
    is_video: str = Query(None, description="是否视频筛选, true/false"),
    is_vip: str = Query(None, description="是否VIP筛选, true/false"),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    page, page_size, offset = get_page_params(page, page_size, custom_page_size)
    q = select(models.Media).order_by(models.Media.created_time.desc())

    if keyword:
        q = q.where(
            or_(
                cast(models.Media.user_id, String).like(f"%{keyword}%"),
            )
        )

    # 处理 is_video 筛选
    if is_video is not None and is_video != "":
        if str(is_video).lower() in ("1", "true", "yes"):
            q = q.filter(models.Media.is_video == True)
        elif str(is_video).lower() in ("0", "false", "no"):
            q = q.filter(models.Media.is_video == False)

    # 处理 is_vip 筛选
    if is_vip is not None and is_vip != "":
        if str(is_vip).lower() in ("1", "true", "yes"):
            q = q.where(models.Media.is_vip == True)
        elif str(is_vip).lower() in ("0", "false", "no"):
            q = q.where(models.Media.is_vip == False)

    page_data = await paginate_query(db, q, offset, page_size)
    return templates.TemplateResponse(request, "media_list.html", {
        "request": request,
        "active_menu": "media",
        "page_data": page_data,
        "keyword": keyword,
        "is_video": is_video,
        "is_vip": is_vip
    })

@router.post("/admin/api/upload_media")
async def upload_media(
    request: Request,
    response: Response,
    file: UploadFile = File(...),
    video_type: int = Query(0, ge=0, le=2),
    db: AsyncSession = Depends(get_db),
):
    from routers.auth import require_login
    admin = require_login(request, db)
    response.headers['Cache-Control'] = 'private, no-store'
    content_type = file.content_type or ''
    is_video = content_type.startswith('video/')
    if not (is_video or content_type.startswith('image/')):
        return {"code": 400, "msg": "只支持图片或视频文件"}
    if video_type in (1, 2) and not is_video:
        return {"code": 400, "msg": "通话和直播素材必须使用视频文件"}

    private = is_video and video_type in (1, 2)
    filename = file.filename or 'media.bin'
    try:
        private_client = PrivateMediaR2Client() if private else None
        thumbnail = await run_in_threadpool(generate_video_thumbnail, file.file) if is_video else None
        if private_client:
            key = await run_in_threadpool(private_client.upload_video, file.file, filename, content_type)
            source = {"url": "", "upload_token": _private_upload_token(key, video_type, admin)}
        else:
            file_bytes = await file.read()
            if not is_video:
                try:
                    compressed = compress_image(file_bytes, max_width=480, quality=85)
                    file_bytes = compressed.get('bytes', file_bytes)
                    if compressed.get('ext'):
                        filename = f"{filename.rsplit('.', 1)[0]}.{compressed['ext']}"
                except Exception as error:
                    logger.warning('Could not compress media image (%s)', type(error).__name__)
            link = await R2Client().upload_and_get_link(file_bytes, filename)
            source = {"url": link['url']}
    except Exception as error:
        logger.warning('Could not upload media (private=%s, %s)', private, type(error).__name__)
        msg = "私有视频上传失败，请检查后台的 R2 私有桶配置、写入权限和网络" if private else "上传失败"
        return {"code": 500, "msg": msg}

    cover_url = ''
    if thumbnail:
        try:
            cover = await R2Client().upload_and_get_link(thumbnail, 'thumbnail.jpg')
            cover_url = cover['url']
        except Exception as error:
            logger.warning('Could not upload media thumbnail (%s)', type(error).__name__)
    return {"code": 200, "msg": "上传成功", "cover": cover_url, **source}


@router.get("/admin/api/preview_private_media")
async def preview_private_media(request: Request, id: int, db: AsyncSession = Depends(get_db)):
    from routers.auth import require_login
    require_login(request, db)
    media = (await db.execute(select(models.Media).where(models.Media.id == id))).scalar_one_or_none()
    if not media or not media.private_storage or not media.object_key:
        raise HTTPException(status_code=404, detail="私有媒体不存在")
    try:
        url = PrivateMediaR2Client().preview_url(media.object_key)
    except Exception as error:
        logger.warning('Could not sign admin media preview (%s)', type(error).__name__)
        raise HTTPException(status_code=503, detail="私有媒体预览暂不可用") from None
    return RedirectResponse(url, headers={'Cache-Control': 'private, no-store'})


@router.post("/admin/api/add_media")
async def add_media(
    request: Request,
    url: str = Body(""),
    upload_token: str = Body(None),
    cover: str = Body(""),
    user_id: int = Body(0),
    is_vip: bool = Body(False),
    is_video: bool = Body(False),
    video_type: int = Body(0, ge=0, le=2),
    db: AsyncSession = Depends(get_db),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    admin = require_login(request, db)
    new_media = models.Media(
        user_id=user_id,
        cover=cover,
        is_vip=is_vip,
        is_video=is_video,
        video_type=video_type
    )
    if video_type in (1, 2) and not is_video:
        return {"code": 400, "msg": "通话和直播素材必须使用视频文件"}
    if new_media.uses_managed_playback or upload_token:
        key = _private_upload_key(upload_token, video_type, admin) if upload_token else None
        if not new_media.uses_managed_playback or url or not key:
            return {"code": 400, "msg": "请按所选类型重新上传私有视频"}
        new_media.object_key = key
        new_media.url = ''
        new_media.private_storage = True
    else:
        _store_media_source(new_media, url)
    db.add(new_media)
    await db.commit()
    await db.refresh(new_media)
    return {
        "code": 200,
        "msg": "新增成功",
        "media": {
            "id": new_media.id,
            "user_id": new_media.user_id,
            "url": new_media.resolved_url,
            "cover": new_media.resolved_cover,
            "is_vip": new_media.is_vip,
            "is_video": new_media.is_video,
            "video_type": new_media.video_type
        }
    }

@router.put("/admin/api/update_media")
async def update_media(
    request: Request,
    id: int = Body(...),
    user_id: int = Body(None),
    url: str = Body(None),
    upload_token: str = Body(None),
    cover: str = Body(None),
    is_vip: bool = Body(None),
    is_video: bool = Body(None),
    video_type: int = Body(None, ge=0, le=2),
    db: AsyncSession = Depends(get_db),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    admin = require_login(request, db)
    stmt = select(models.Media).where(models.Media.id == id)
    result = await db.execute(stmt)
    media = result.scalar_one_or_none()
    if not media:
        return {"code": 404, "msg": "媒体不存在"}

    target_is_video = media.is_video if is_video is None else is_video
    target_type = media.video_type if video_type is None else video_type
    if target_type in (1, 2) and not target_is_video:
        return {"code": 400, "msg": "通话和直播素材必须使用视频文件"}
    if media.is_private_album and (url or upload_token or target_type != 0 or target_is_video != media.is_video):
        return {"code": 400, "msg": "私有相册素材不支持替换文件或更改类别"}
    target_private = media.is_private_album or (target_is_video and target_type in (1, 2))
    key = _private_upload_key(upload_token, target_type, admin) if upload_token else None
    if upload_token and (not target_private or url or not key):
        return {"code": 400, "msg": "请按所选类型重新上传私有视频"}
    if target_private and not media.is_private_album and not key and (url or not media.uses_managed_playback):
        return {"code": 400, "msg": "请先上传私有视频"}
    if media.private_storage and not target_private and not url:
        return {"code": 400, "msg": "请上传新文件后再更改素材类别"}
    previous_url = media.resolved_url if media.object_key else (media.url or "")
    if cover is not None and cover != "":
        media.cover = cover
    if user_id is not None:
        media.user_id = user_id
    if is_vip is not None:
        media.is_vip = is_vip
    if is_video is not None:
        media.is_video = is_video
    if video_type is not None:
        media.video_type = video_type
    if key:
        media.object_key = key
        media.url = ''
        media.private_storage = True
    elif url:
        media.private_storage = False
        _store_media_source(media, url)
    elif not media.private_storage and (not media.object_key or not media.uses_managed_playback):
        _store_media_source(media, previous_url)

    await db.commit()
    await db.refresh(media)
    return {
        "code": 200,
        "msg": "更新成功",
        "media": {
            "id": media.id,
            "user_id": media.user_id,
            "url": media.resolved_url,
            "cover": media.resolved_cover,
            "is_vip": media.is_vip,
            "is_video": media.is_video,
            "video_type": media.video_type
        }
    }

@router.delete("/admin/api/delete_media")
async def delete_media(
    request: Request,
    id: int = Query(...),
    db: AsyncSession = Depends(get_db),
    _user=Depends(lambda: None)
):
    from routers.auth import require_login
    _user = require_login(request, db)
    stmt = select(models.Media).where(models.Media.id == id)
    result = await db.execute(stmt)
    media = result.scalar_one_or_none()
    if not media:
        return {"code": 404, "msg": "媒体不存在"}
    await db.delete(media)
    await db.commit()
    return {"code": 200, "msg": "删除成功"}
