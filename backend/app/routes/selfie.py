"""自拍活動開關與客人端的版型、合成。"""

import asyncio
import json
import logging
import time
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Cookie, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response

from app import (
    config, photo_library, rate_limits, request_security, schemas, site_settings, template_store,
    thumbnails, web,
)
from app.services import composite_service, template_service

logger = logging.getLogger(__name__)
router = APIRouter()

_composite_semaphore = asyncio.Semaphore(config.COMPOSITE_MAX_CONCURRENCY)


def _customer_template_view(tpl: Dict[str, Any]) -> Dict[str, Any]:
    """客戶端只看到「每張照片」一個代表槽位（共用照片的槽位只算一張），依拍攝順序排列。"""
    view = {k: tpl[k] for k in ("id", "name", "width", "height")}
    view["image_version"] = int(tpl.get("image_version", 0))
    view["slots"] = [
        {k: group[0][k] for k in ("slot_id", "x", "y", "width", "height")}
        for group in template_service.photo_groups(tpl)
    ]
    return view


@router.get(f"{config.API_ADMIN_PREFIX}/selfie-settings", tags=["Selfie"])
async def get_selfie_settings(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    return site_settings.load_selfie_config()


@router.post(f"{config.API_ADMIN_PREFIX}/selfie-settings", tags=["Selfie"])
async def update_selfie_settings(
    request: schemas.SelfieSettingsRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    web.require_auth(pb_session)
    data = {**site_settings.load_selfie_config(), "enabled": request.enabled}
    if request.kiosk_idle_seconds is not None:
        data["kiosk_idle_seconds"] = request.kiosk_idle_seconds
    if request.privacy_notice is not None:
        data["privacy_notice"] = request.privacy_notice.strip()
    site_settings.save_selfie_config(data)
    return {"message": "自拍活動設定已儲存"}


@router.get(f"{config.API_CUSTOMER_PREFIX}/templates", tags=["Selfie"], summary="客戶端：可用模板列表")
async def customer_list_templates(request: Request) -> Dict[str, Any]:
    if not rate_limits.check_template_rate_limit(request_security.get_client_ip(request)):
        raise HTTPException(status_code=429, detail="請求過於頻繁，請稍後再試")
    selfie_config = site_settings.load_selfie_config()
    if not selfie_config["enabled"]:
        return {"enabled": False, "templates": []}
    return {
        "enabled": True,
        "kiosk_idle_seconds": selfie_config["kiosk_idle_seconds"],
        "privacy_notice": selfie_config["privacy_notice"],
        "gallery_public": bool(site_settings.load_gallery_config().get("enabled", False)),
        "templates": [_customer_template_view(t) for t in template_store.load_templates().values() if template_store.is_visible(t)],
    }


@router.get(f"{config.API_CUSTOMER_PREFIX}/templates/{{template_id}}/image", tags=["Selfie"])
async def customer_template_image(template_id: str, request: Request) -> Response:
    if not rate_limits.check_template_rate_limit(request_security.get_client_ip(request)):
        raise HTTPException(status_code=429, detail="請求過於頻繁，請稍後再試")
    if not site_settings.load_selfie_config()["enabled"]:
        raise HTTPException(status_code=403, detail="自拍活動尚未開放")
    template_store.get_template_or_404(template_id)
    return await thumbnails.template_image_response(template_id, request)


def _parse_positions(raw: str, count: int) -> List[Tuple[float, float]]:
    """客人拖曳相簿照片後的裁切位置：每張照片一組 [x, y]，0～1；沒有帶時全部置中。"""
    if not raw:
        return [config.COMPOSITE_DEFAULT_POSITION] * count
    try:
        positions = [(float(x), float(y)) for x, y in json.loads(raw)]
    except (TypeError, ValueError, OverflowError, RecursionError):
        positions = []
    # 範圍比較同時排除 NaN 與無限大
    if len(positions) != count or not all(0 <= value <= 1 for position in positions for value in position):
        raise HTTPException(status_code=422, detail="照片位置格式錯誤")
    return positions


def _composite_job(
    template_id: str,
    groups: List[List[Dict[str, int]]],
    raw_photos: List[bytes],
    positions: List[Tuple[float, float]],
) -> str:
    """同步合成並寫入 incoming/，回傳檔名；供 run_in_executor 呼叫。"""
    if sum(composite_service.photo_pixels(data) for data in raw_photos) > config.COMPOSITE_MAX_REQUEST_PIXELS:
        raise ValueError("照片像素總和過大")
    template = template_service.open_template(template_store.template_path(template_id).read_bytes())
    photos, slot_positions = {}, {}
    for group, data, position in zip(groups, raw_photos, positions):
        # 一次只解碼一張，而且解碼時就縮到槽位大小（的 COMPOSITE_SLOT_OVERSAMPLE 倍），不保留原尺寸影像
        cover = (
            max(slot["width"] for slot in group) * config.COMPOSITE_SLOT_OVERSAMPLE,
            max(slot["height"] for slot in group) * config.COMPOSITE_SLOT_OVERSAMPLE,
        )
        photo = composite_service.decode_photo(data, cover=cover)
        for slot in group:
            photos[slot["slot_id"]] = photo
            slot_positions[slot["slot_id"]] = position
    slots = [slot for group in groups for slot in group]
    jpeg = composite_service.encode_jpeg(composite_service.compose(template, slots, photos, slot_positions))
    ts = int(time.time() * 1000)
    suffix = 0
    while True:
        name = f"{ts}_selfie{f'_{suffix}' if suffix else ''}.jpg"
        try:
            with open(config.INCOMING_DIR / name, "xb") as f:
                f.write(jpeg)
            return name
        except FileExistsError:
            suffix += 1


@router.post(f"{config.API_CUSTOMER_PREFIX}/composite", tags=["Selfie"], summary="客戶端：自拍合成")
async def customer_composite(
    template_id: str = Form(...),
    files: List[UploadFile] = File(...),
    positions: str = Form(default=""),
) -> Dict[str, Any]:
    # 開放狀態、速率限制與磁碟空間已在 gate_customer_composite 於讀取上傳前檢查；
    # 這裡再確認一次開關，避免上傳途中管理員剛好關閉自拍
    if not site_settings.load_selfie_config()["enabled"]:
        raise HTTPException(status_code=403, detail="自拍活動尚未開放")
    tpl = template_store.get_template_or_404(template_id)
    groups = template_service.photo_groups(tpl)
    if len(files) != len(groups):
        # 409：客人拍到一半時後台改了張數；自拍頁據此保留照片並說明要補拍或拿掉幾張
        raise HTTPException(status_code=409, detail=f"此模板需要 {len(groups)} 張照片")
    crop_positions = _parse_positions(positions, len(files))
    loop = asyncio.get_running_loop()
    try:
        async with _composite_semaphore:
            raw_photos = [
                await web.read_upload_limited(f, config.COMPOSITE_MAX_UPLOAD_BYTES, "照片檔案過大")
                for f in files
            ]
            filename = await loop.run_in_executor(None, _composite_job, template_id, groups, raw_photos, crop_positions)
    except ValueError:
        raise HTTPException(status_code=400, detail="照片格式不支援或尺寸過大")
    except FileNotFoundError:  # 合成途中模板剛好被刪除
        raise HTTPException(status_code=404, detail="找不到模板")
    try:
        code, _ = await photo_library.publish(filename, source="selfie", template=tpl)
    except photo_library.PhotoGoneError:
        raise HTTPException(status_code=503, detail=config.PICKUP_UNAVAILABLE_DETAIL)
    logger.info(f"✓ 客戶自拍合成: {filename}")
    return {"code": code, "download_url": f"/download/{code}"}
