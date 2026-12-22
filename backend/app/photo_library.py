"""incoming/ 照片的共用流程：列出、發布（取件碼 + 通知後台）與刪除。

相機放入、後台上傳與客人自拍都走 publish()；單張刪除與全部清空都走 delete_photos()。
"""

from pathlib import Path
from typing import Any, Iterable, List, Tuple

from app import config, pickup_codes, realtime, thumbnails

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


async def publish(filename: str) -> Tuple[str, bool]:
    """指派取件碼並通知後台；回傳 (取件碼, 這次是否真的通知)。同一張照片重複呼叫不會重複通知。"""
    code = pickup_codes.assign_code(filename)
    return code, await realtime.photo_announcer.announce(filename, code)


def delete_photos(paths: Iterable[Path]) -> Tuple[List[str], List[str]]:
    """刪除照片與它的縮圖、取件碼；回傳 (已刪除檔名, 失敗說明)。"""
    deleted: List[str] = []
    errors: List[str] = []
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
            errors.append(f"{path.name}: {exc}")
    gallery_list_cache.clear()
    if deleted:
        pickup_codes.save_photo_codes()
    return deleted, errors
