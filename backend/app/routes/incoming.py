"""拍攝照片的列表、上傳與刪除。"""

import asyncio
import logging
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Cookie, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import Response

from app import (
    app_state, auth, config, errors, photo_deletion, photo_library, photo_metadata, pickup_access, pickup_codes, realtime, request_security, schemas,
    site_settings, step_up, storage_jobs, thumbnails, web,
)

logger = logging.getLogger(__name__)
router = APIRouter()


def _filter_incoming_names(names: List[str], query: str) -> List[str]:
    """依取件碼（忽略大小寫、空白與連字號）或檔名片段篩選。"""
    needle = query.strip().lower()
    if not needle:
        return names
    code_needle = re.sub(r"[\s\-]", "", needle).upper()
    result = []
    for name in names:
        code = _pickup(name)["code"] or ""
        if (code_needle and code_needle in code) or needle in name.lower():
            result.append(name)
    return result


def _pickup(filename: str) -> Dict[str, Optional[str]]:
    """照片卡片上的取件碼與取件狀態。暫停中也顯示取件碼，現場人員才能確認客人拿的是哪一張。"""
    code, state = pickup_access.photo_state(filename)
    return {"code": code or pickup_codes.code_by_file.get(filename), "pickup": state}


def _photo_path(filename: str) -> Path:
    """incoming/ 裡的一張照片；檔名不安全 → 400，找不到 → 404。"""
    if not web.validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    path = config.INCOMING_DIR / filename
    if not path.exists():
        raise HTTPException(status_code=404, detail=f"找不到照片: {filename}")
    try:
        path.resolve().relative_to(config.INCOMING_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=400, detail="檔案路徑驗證失敗")
    return path


@router.get(f"{config.API_ADMIN_PREFIX}/incoming", tags=["Incoming"])
async def list_incoming(
    page: int = Query(1, ge=1, le=1_000_000),
    page_size: int = Query(config.INCOMING_PAGE_SIZE_DEFAULT, ge=1, le=config.INCOMING_PAGE_SIZE_MAX),
    q: str = Query("", max_length=64),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    """分頁列出照片（新到舊）。count = 符合條件的總數，total = 全部照片數。"""
    web.require_auth(pb_session)
    loop = asyncio.get_running_loop()
    try:
        names = await loop.run_in_executor(None, photo_library.scan_incoming_names)
        unsupported = await loop.run_in_executor(None, photo_library.scan_unsupported)
    except Exception as e:
        logger.exception("無法取得照片列表")
        raise HTTPException(status_code=500, detail=f"無法取得照片列表: {errors.public_error(e)}")
    total = len(names)
    matched = _filter_incoming_names(names, q)
    count = len(matched)
    pages = max(1, -(-count // page_size))
    page = min(page, pages)
    start = (page - 1) * page_size
    try:
        hidden = site_settings.load_gallery_hidden()
    except (OSError, ValueError, RuntimeError):
        logger.exception("公開相簿隱藏清單無法讀取")
        hidden = frozenset()  # 照片管理仍要能用；公開相簿則會停止提供
    photos = [
        {"filename": n, **_pickup(n), "gallery_hidden": n in hidden}
        for n in matched[start:start + page_size]
    ]
    return {
        "photos": photos,
        "count": count,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": pages,
        "unsupported": {"count": len(unsupported), "files": unsupported[:config.UNSUPPORTED_LIST_LIMIT]},
    }


@router.get(f"{config.API_ADMIN_PREFIX}/incoming/thumb/{{filename}}", tags=["Incoming"])
async def get_incoming_thumb(
    filename: str,
    request: Request,
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    web.require_auth(pb_session)
    src_path = _photo_path(filename)

    fmt = config.WEBP_FORMAT if config.WEBP_MEDIA_TYPE in request.headers.get("accept", "") else config.JPEG_FORMAT
    extension = config.WEBP_EXTENSION if fmt == config.WEBP_FORMAT else config.JPEG_EXTENSION
    thumb_path = config.THUMB_DIR / f"{filename}.thumb{extension}"
    if not thumb_path.exists():
        try:
            await thumbnails.ensure_thumb(thumb_path, thumbnails.generate_thumbnail, src_path, thumb_path, fmt)
        except Exception as e:
            logger.error(f"縮圖生成失敗 {filename}: {e}")
            raise HTTPException(status_code=500, detail="縮圖生成失敗")

    return thumbnails.cached_file_response(
        thumb_path,
        request,
        config.WEBP_MEDIA_TYPE if fmt == config.WEBP_FORMAT else config.JPEG_MEDIA_TYPE,
        config.THUMB_CACHE_CONTROL,
    )


@router.get(f"{config.API_ADMIN_PREFIX}/incoming/{{filename}}/info", tags=["Incoming"])
async def get_photo_info(filename: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    """看大圖時才讀取的資料：尺寸、檔案大小、相機記錄的拍攝時間與系統收到的時間。"""
    web.require_auth(pb_session)
    path = _photo_path(filename)
    try:
        info = await asyncio.get_running_loop().run_in_executor(None, photo_metadata.read_photo_info, path)
    except Exception as e:  # 損壞的照片仍要能看到收到的時間
        logger.warning("照片資料讀取失敗 %s: %s", filename, e)
        info = {"width": None, "height": None, "taken_at": None}
    return {**info, "size": path.stat().st_size, "received_at": photo_library.received_at(path)}


@router.put(f"{config.API_ADMIN_PREFIX}/incoming/{{filename}}/gallery", tags=["Incoming"])
async def set_photo_gallery_visibility(
    filename: str,
    request: schemas.PhotoGalleryRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    """設定單張照片要不要出現在公開相簿；不影響取件。"""
    web.require_auth(pb_session)
    if not web.validate_filename_safety(filename):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    if filename not in await asyncio.get_running_loop().run_in_executor(None, photo_library.scan_incoming_names):
        raise HTTPException(status_code=404, detail=f"找不到照片: {filename}")
    site_settings.set_gallery_hidden(filename, request.hidden)
    app_state.audit_note(hidden=request.hidden)
    return {"filename": filename, "gallery_hidden": request.hidden}


def _refuse(exc: photo_deletion.DeletionRefused) -> HTTPException:
    app_state.audit_note(reason=str(exc))
    return HTTPException(status_code=403, detail=str(exc))


async def _approve_deletion(
    request: Request, permit: auth.Permit, wanted: Optional[List[str]],
) -> photo_deletion.Deletion:
    """提交點：登入仍有效、沒有剛開始的備份、還原或重置，而且沒有超過子帳號的限制，才登記刪除。wanted=None 代表全部。"""
    try:
        async with web.sensitive_change(permit):
            storage_jobs.refuse_started_job(request)
            if wanted is None:
                # 不能使用的格式（HEIC 等）也是客人的照片，一起刪除
                formats = (*config.SUPPORTED_IMAGE_FORMATS, *config.UNSUPPORTED_MEDIA_FORMATS)
                wanted = [path.name for path in config.INCOMING_DIR.iterdir() if path.suffix.lower() in formats]
            deletion = photo_deletion.reserve(permit.identity, wanted)
            storage_jobs.stop_confirmed_backup(request)  # 確定要刪除了，才停止確認過的備份
            return deletion
    except photo_deletion.DeletionRefused as exc:
        raise _refuse(exc) from exc


@router.delete(f"{config.API_ADMIN_PREFIX}/incoming/{{filename}}", tags=["Incoming"])
async def delete_incoming(
    filename: str, request: Request, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    web.require_auth(pb_session)
    permit = auth.SessionPermit(pb_session)
    _photo_path(filename)
    deletion = await _approve_deletion(request, permit, [filename])
    deleted, failed = await photo_deletion.carry_out(deletion)
    if not deleted and not failed:  # 別人剛刪掉
        raise HTTPException(status_code=404, detail=f"找不到照片: {filename}")
    if failed:
        raise HTTPException(status_code=500, detail=f"刪除失敗: {failed[0]}")
    await realtime.announce_deleted(1)
    return {"message": f"已刪除 {filename}", "filename": filename}


@router.post(f"{config.API_ADMIN_PREFIX}/incoming/delete", tags=["Incoming"])
async def delete_selected_incoming(
    request: schemas.PhotosDeleteRequest, http_request: Request, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    """刪除選取的照片，每次再次驗證；已經被別人刪掉的略過。超過子帳號的限制時一張都不刪。"""
    username = web.require_auth(pb_session)
    if not all(web.validate_filename_safety(name) for name in request.filenames):
        raise HTTPException(status_code=400, detail="無效的檔案名稱")
    existing = set(await asyncio.get_running_loop().run_in_executor(None, photo_library.scan_incoming_names))
    names = [name for name in dict.fromkeys(request.filenames) if name in existing]
    try:
        photo_deletion.check(verification.identity, names)
    except photo_deletion.DeletionRefused as exc:
        raise _refuse(exc) from exc
    permit = await verification.confirm(request.password, request.code)
    deletion = await _approve_deletion(http_request, permit, names)
    deleted, failed = await photo_deletion.carry_out(deletion)
    app_state.audit_note(count=len(deleted))
    logger.warning("⚠ %s 批次刪除了 %d 張照片", username, len(deleted))
    await realtime.announce_deleted(len(deleted))
    return {"deleted": deleted, "errors": failed, "count": len(deleted)}


@router.delete(f"{config.API_ADMIN_PREFIX}/incoming", tags=["Incoming"])
async def clear_incoming(
    request: Request, body: Optional[schemas.PasswordConfirmRequest] = None, pb_session: Optional[str] = Cookie(default=None),
    verification: step_up.Confirmation = Depends(step_up.every_time),
) -> Dict[str, Any]:
    # 一次刪除所有照片與取件碼且無法復原：與備份還原一樣每次再次驗證
    username = web.require_super_admin(pb_session, "僅 admin 可清空所有照片")
    permit = await verification.confirm(body.password if body else None, body.code if body else "")
    deletion = await _approve_deletion(request, permit, None)
    deleted, failed = await photo_deletion.carry_out(deletion)
    app_state.audit_note(count=len(deleted))
    logger.warning("⚠ %s 清空了所有照片（%d 張）", username, len(deleted))
    await realtime.announce_deleted(len(deleted))
    return {"deleted": deleted, "errors": failed, "count": len(deleted)}


@router.post(f"{config.API_ADMIN_PREFIX}/upload-incoming", tags=["Incoming"])
async def upload_incoming(
    file: UploadFile = File(...),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    web.require_auth(pb_session)
    if not file.filename:
        raise HTTPException(status_code=400, detail="檔案名稱為空")
    ext = Path(file.filename).suffix.lower()
    if ext not in config.SUPPORTED_IMAGE_FORMATS:
        raise HTTPException(status_code=400, detail=f"不支援的格式（{ext}）")
    content = await web.read_upload_limited(file, config.MAX_FILE_SIZE_BYTES, "檔案超過 50MB 限制")
    loop = asyncio.get_running_loop()
    try:
        await loop.run_in_executor(None, photo_metadata.validate_photo, content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    dest = photo_library.new_photo_path(file.filename)
    safe_name = dest.name
    try:
        await loop.run_in_executor(None, dest.write_bytes, content)
    except Exception as e:
        logger.exception("照片儲存失敗")
        raise HTTPException(status_code=500, detail=f"儲存失敗: {errors.public_error(e)}")
    try:
        await photo_library.publish(safe_name, source="upload")
    except photo_library.PhotoGoneError:
        raise HTTPException(status_code=409, detail="上傳期間系統剛好重置，照片已被清除，請重新上傳")
    logger.info(f"✓ 管理員上傳照片: {safe_name}")
    return {"filename": safe_name, **_pickup(safe_name)}


@router.post(f"{config.API_ADMIN_PREFIX}/open-incoming-folder", tags=["Incoming"])
async def open_incoming_folder(request: Request, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    # 反向代理與通道也是從 loopback 連進來，不能只看 TCP 來源
    if not request_security.is_direct_local_request(request):
        raise HTTPException(status_code=403, detail="此功能僅限本機存取")
    folder = config.INCOMING_DIR.resolve()
    try:
        if sys.platform == "win32":
            subprocess.Popen(["explorer", str(folder)])
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(folder)])
        else:
            subprocess.Popen(["xdg-open", str(folder)])
        return {"message": "已開啟資料夾"}
    except Exception as e:
        logger.exception("無法開啟資料夾")
        raise HTTPException(status_code=500, detail=errors.public_error(e))
