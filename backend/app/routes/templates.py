"""自拍模板管理。"""

import asyncio
import logging
import re
import secrets
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Cookie, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response

from app import config, errors, schemas, template_store, thumbnails, web
from app.services import template_service

logger = logging.getLogger(__name__)
router = APIRouter()


def _template_view(tpl: Dict[str, Any]) -> Dict[str, Any]:
    view = {k: tpl[k] for k in ("id", "name", "width", "height", "slots")}
    view["mirror_rows"] = bool(tpl.get("mirror_rows"))
    view["visible"] = tpl.get("visible", True)
    view["photo_count"] = len(template_service.photo_groups(tpl))
    view["image_version"] = int(tpl.get("image_version", 0))
    return view


_TEMPLATE_NAME_FORBIDDEN = re.compile(r"[\x00-\x1f\x7f<>\"'`\\/]")


def _clean_template_name(raw: str) -> str:
    """模板名稱可用中文、空白與一般標點；去掉控制字元與 HTML/路徑相關符號。"""
    return re.sub(r"\s+", " ", _TEMPLATE_NAME_FORBIDDEN.sub("", raw or "")).strip()


def _validated_slots(slots: List[schemas.SlotItem], width: int, height: int) -> List[Dict[str, Any]]:
    if not 1 <= len(slots) <= config.TEMPLATE_MAX_SLOTS:
        raise HTTPException(status_code=400, detail=f"相片框數量必須介於 1 到 {config.TEMPLATE_MAX_SLOTS}")
    if len({s.slot_id for s in slots}) != len(slots) or any(s.slot_id < 1 for s in slots):
        raise HTTPException(status_code=400, detail="slot_id 必須為不重複的正整數")
    for s in slots:
        if s.x < 0 or s.y < 0 or s.width < 1 or s.height < 1 \
                or s.x + s.width > width or s.y + s.height > height:
            raise HTTPException(status_code=400, detail=f"相片框 {s.slot_id} 超出模板範圍")
    photos = [s.photo for s in slots]
    if any(p is not None for p in photos):
        if any(p is None for p in photos) or sorted(set(photos)) != list(range(1, len(set(photos)) + 1)):
            raise HTTPException(status_code=400, detail="拍攝順序必須是從 1 開始的連續數字")
    return [
        s.model_dump(exclude_none=True)
        for s in sorted(slots, key=lambda s: s.slot_id)
    ]


@router.get(f"{config.API_ADMIN_PREFIX}/templates", tags=["Templates"])
async def list_templates(pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    web.require_auth(pb_session)
    return {"templates": [_template_view(t) for t in template_store.load_templates().values()]}


async def _read_template_upload(file: UploadFile) -> Tuple[bytes, int, int, List[Dict[str, int]]]:
    content = await file.read(config.TEMPLATE_MAX_BYTES + 1)
    if len(content) > config.TEMPLATE_MAX_BYTES:
        raise HTTPException(status_code=413, detail="模板檔案過大")
    loop = asyncio.get_running_loop()
    try:
        width, height, slots = await loop.run_in_executor(None, template_service.analyze_template, content)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return content, width, height, slots


def _check_detected_slots(slots: List[Dict[str, int]]) -> List[Dict[str, int]]:
    if len(slots) > config.TEMPLATE_MAX_SLOTS:
        raise HTTPException(
            status_code=400,
            detail=f"這張圖有 {len(slots)} 個透明區域，一個模板最多 {config.TEMPLATE_MAX_SLOTS} 個相片框；請把多餘的區域補滿後再上傳",
        )
    return slots


@router.post(f"{config.API_ADMIN_PREFIX}/templates", tags=["Templates"], summary="上傳模板並自動偵測透明槽位")
async def upload_template(
    file: UploadFile = File(...),
    name: str = Form(default=""),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    """沒有透明區域的 PNG 也接受（相片框數為 0），之後在編輯器自己畫框；0 個框的模板不會出現在客戶端。"""
    web.require_auth(pb_session)
    content, width, height, slots = await _read_template_upload(file)
    _check_detected_slots(slots)
    templates = template_store.load_templates()
    template_id = f"{config.TEMPLATE_ID_PREFIX}{secrets.token_hex(6)}"
    # 名稱預設取自檔名，太長時只留前面；之後可以在後台改名
    safe_name = _clean_template_name(name or Path(file.filename or "").stem)[:config.TEMPLATE_NAME_MAX_LENGTH] or "template"
    try:
        template_store.template_path(template_id).write_bytes(content)
    except Exception as e:
        logger.exception("模板儲存失敗")
        raise HTTPException(status_code=500, detail=f"儲存失敗: {errors.public_error(e)}")
    tpl = {
        "id": template_id, "name": safe_name, "width": width, "height": height, "slots": slots,
        "mirror_rows": template_service.looks_mirrored(slots) if slots else False,
    }
    template_store.save_templates({**templates, template_id: tpl})
    logger.info(f"✓ 模板已上傳: {template_id}（{len(slots)} 個槽位）")
    return _template_view(tpl)


# 要寫在 /templates/{template_id} 前面，否則 order 會被當成模板編號
@router.put(f"{config.API_ADMIN_PREFIX}/templates/order", tags=["Templates"], summary="調整模板順序")
async def reorder_templates(
    request: schemas.TemplateOrderRequest, pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, str]:
    web.require_auth(pb_session)
    template_store.reorder_templates(request.template_ids)
    return {"message": "模板順序已儲存"}


@router.put(f"{config.API_ADMIN_PREFIX}/templates/{{template_id}}", tags=["Templates"], summary="編輯模板名稱與相片框")
async def update_template(
    template_id: str,
    request: schemas.TemplateUpdateRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    web.require_auth(pb_session)
    tpl = template_store.get_template_or_404(template_id)
    updated = dict(tpl)
    if request.name is not None:
        name = _clean_template_name(request.name)
        if not name:
            raise HTTPException(status_code=400, detail="模板名稱不可空白")
        web.check_length("模板名稱", name, config.TEMPLATE_NAME_MAX_LENGTH)
        updated["name"] = name
    if request.slots is not None:
        updated["slots"] = _validated_slots(request.slots, tpl["width"], tpl["height"])
    if request.mirror_rows is not None:
        updated["mirror_rows"] = request.mirror_rows
    if request.visible is not None:
        updated["visible"] = request.visible
    template_store.save_templates({**template_store.load_templates(), template_id: updated})
    return _template_view(updated)


@router.post(f"{config.API_ADMIN_PREFIX}/templates/{{template_id}}/slots", tags=["Templates"], summary="微調模板槽位")
async def update_template_slots(
    template_id: str,
    request: schemas.TemplateSlotsRequest,
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    web.require_auth(pb_session)
    tpl = template_store.get_template_or_404(template_id)
    updated = {**tpl, "slots": _validated_slots(request.slots, tpl["width"], tpl["height"])}
    if request.mirror_rows is not None:
        updated["mirror_rows"] = request.mirror_rows
    template_store.save_templates({**template_store.load_templates(), template_id: updated})
    return _template_view(updated)


@router.post(f"{config.API_ADMIN_PREFIX}/templates/replace-image", tags=["Templates"], summary="更換模板底圖（保留相片框）")
async def replace_template_image(
    template_id: str = Form(...),
    file: UploadFile = File(...),
    pb_session: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    """換上新的 PNG；尺寸不同時相片框依比例縮放。原本沒有框的模板會改用新圖偵測到的框。"""
    web.require_auth(pb_session)
    tpl = template_store.get_template_or_404(template_id)
    content, width, height, detected = await _read_template_upload(file)
    if tpl["slots"]:
        slots = template_service.scale_slots(tpl["slots"], (tpl["width"], tpl["height"]), (width, height))
    else:
        slots = _check_detected_slots(detected)
    try:
        template_store.template_path(template_id).write_bytes(content)
    except Exception as e:
        logger.exception("模板儲存失敗")
        raise HTTPException(status_code=500, detail=f"儲存失敗: {errors.public_error(e)}")
    thumbnails.template_webp_path(template_id).unlink(missing_ok=True)
    updated = {
        **tpl, "width": width, "height": height, "slots": slots,
        # 圖片網址帶上版本號，瀏覽器才不會沿用快取裡的舊底圖
        "image_version": int(tpl.get("image_version", 0)) + 1,
    }
    template_store.save_templates({**template_store.load_templates(), template_id: updated})
    return _template_view(updated)


@router.delete(f"{config.API_ADMIN_PREFIX}/templates/{{template_id}}", tags=["Templates"])
async def delete_template(template_id: str, pb_session: Optional[str] = Cookie(default=None)) -> Dict[str, str]:
    web.require_auth(pb_session)
    template_store.get_template_or_404(template_id)
    template_store.template_path(template_id).unlink(missing_ok=True)
    thumbnails.template_webp_path(template_id).unlink(missing_ok=True)
    template_store.save_templates({k: v for k, v in template_store.load_templates().items() if k != template_id})
    return {"message": "模板已刪除"}


@router.get(f"{config.API_ADMIN_PREFIX}/templates/{{template_id}}/image", tags=["Templates"])
async def get_template_image_admin(
    template_id: str,
    request: Request,
    pb_session: Optional[str] = Cookie(default=None),
) -> Response:
    web.require_auth(pb_session)
    template_store.get_template_or_404(template_id)
    return await thumbnails.template_image_response(template_id, request)
