"""incoming/ 照片的共用流程：列出、發布（取件碼 + 通知後台）與刪除。

相機放入、後台上傳與客人自拍都走 publish()；單張刪除與全部清空都走 delete_photos()。
"""

import logging
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from app import config, errors, photo_stats, pickup_codes, realtime, site_settings, thumbnails

logger = logging.getLogger(__name__)

gallery_list_cache: List[Any] = []  # [monotonic 時間, 檔名列表]；空 list 表示無快取


def scan_incoming_names() -> List[str]:
    paths = []
    for p in config.INCOMING_DIR.iterdir():
        if p.suffix.lower() in config.SUPPORTED_IMAGE_FORMATS:
            try:
                paths.append((p.name, p.stat().st_mtime))
            except (FileNotFoundError, OSError):
                pass
    paths.sort(key=lambda x: x[1], reverse=True)
    return [n for n, _ in paths]


async def publish(
    filename: str, source: str = "camera", template: Optional[Dict[str, Any]] = None,
) -> Tuple[str, bool]:
    """指派取件碼、計入統計並通知後台；回傳 (取件碼, 這次是否真的通知)。同一張照片重複呼叫不會重複計算。"""
    is_new = filename not in pickup_codes.code_by_file
    code = pickup_codes.assign_code(filename)
    if is_new:
        photo_stats.record_capture(filename, source, template)
    return code, await realtime.photo_announcer.announce(filename, code)


def delete_photos(paths: Iterable[Path]) -> Tuple[List[str], List[str]]:
    """刪除照片與它的縮圖、取件碼；回傳 (已刪除檔名, 失敗說明)。"""
    deleted: List[str] = []
    failures: List[str] = []
    for path in paths:
        try:
            path.unlink()
            deleted.append(path.name)
            realtime.photo_announcer.forget(path.name)
            code = pickup_codes.code_by_file.pop(path.name, None)
            if code:
                pickup_codes.code_to_file.pop(code, None)
            thumbnails.delete_photo_thumbs(path.name)
        except OSError as exc:
            logger.warning("照片刪除失敗: %s（%s）", path.name, exc)
            failures.append(f"{path.name}: {errors.public_error(exc)}")
    gallery_list_cache.clear()
    if deleted:
        pickup_codes.save_photo_codes()
        photo_stats.forget(deleted)
        site_settings.forget_gallery_hidden(deleted)
    return deleted, failures
