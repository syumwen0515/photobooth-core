"""incoming/ 照片的共用流程：列出、發布（取件碼 + 通知後台）與刪除。

相機放入的檔案先由 take_in() 改成不重複的檔名；相機放入、後台上傳與客人自拍都走 publish()；
後台的刪除由 photo_deletion 登記後呼叫 delete_photos()；系統重置直接呼叫。
"""

import asyncio
import logging
import re
import stat
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

from app import (
    config, errors, intake_gate, photo_metadata, photo_stats, pickup_access, pickup_codes, realtime, site_settings, thumbnails,
)

logger = logging.getLogger(__name__)

gallery_list_cache: List[Any] = []  # [monotonic 時間, 檔名列表]；空 list 表示無快取
_publishing: Set["asyncio.Task[Any]"] = set()  # 保留參照，執行到一半不會被回收


class PhotoGoneError(RuntimeError):
    """等待還原或重置的期間，照片已經被清除。"""


def scan_incoming_names() -> List[str]:
    paths = []
    for p in config.INCOMING_DIR.iterdir():
        if p.suffix.lower() in config.SUPPORTED_IMAGE_FORMATS:
            try:
                info = p.stat()
                if stat.S_ISREG(info.st_mode):
                    paths.append((p.name, info.st_mtime))
            except (FileNotFoundError, OSError):
                pass
    paths.sort(key=lambda x: x[1], reverse=True)
    return [n for n, _ in paths]


def scan_unsupported() -> List[Dict[str, str]]:
    """相機資料夾裡不能使用的照片與影片；同一張另有可用的檔案時（RAW＋JPEG）不列。"""
    paths = list(config.INCOMING_DIR.iterdir())
    usable = {
        re.sub(rf"^{config.INCOMING_NAME_PATTERN}", "", path.stem)
        for path in paths if path.suffix.lower() in config.SUPPORTED_IMAGE_FORMATS
    }
    return [
        {"filename": path.name, "reason": config.UNSUPPORTED_MEDIA_FORMATS[path.suffix.lower()]}
        for path in sorted(paths)
        if path.suffix.lower() in config.UNSUPPORTED_MEDIA_FORMATS
        and path.stem not in usable and _clean_stem(path.stem) not in usable
    ]


def _clean_stem(stem: str) -> str:
    return re.sub(r"[^\w\-]", "", stem)[:config.INCOMING_STEM_MAX_LENGTH] or "photo"


def is_system_name(filename: str) -> bool:
    """系統自己寫入或已改過名的照片。"""
    return re.match(config.INCOMING_NAME_PATTERN, filename) is not None


def received_at(path: Path) -> float:
    """系統收到照片的時間（epoch 秒）：檔名開頭的毫秒時間戳；沒有改名成功的相機檔案用修改時間。"""
    if is_system_name(path.name):
        return int(path.name[:13]) / 1000
    return path.stat().st_mtime


def new_photo_path(original_name: str) -> Path:
    """incoming/ 裡不重複的新檔名：毫秒時間戳 + 原檔名（去掉特殊字元）。"""
    original = Path(original_name)
    stem, ext = f"{int(time.time() * 1000)}_{_clean_stem(original.stem)}", original.suffix.lower()
    path = config.INCOMING_DIR / f"{stem}{ext}"
    suffix = 0
    while path.exists():
        suffix += 1
        path = config.INCOMING_DIR / f"{stem}_{suffix}{ext}"
    return path


def _has_code(filename: str) -> bool:
    return pickup_access.has_photo(filename) or filename in pickup_codes.code_by_file


def _rename_to_unique(filename: str) -> str:
    target = new_photo_path(filename)
    (config.INCOMING_DIR / filename).rename(target)
    return target.name


def _forget_replaced(filename: str) -> None:
    """相機重複使用舊檔名，舊照片已被蓋掉：舊取件碼不能領到新客人的照片。會寫檔。"""
    logger.warning("相機重複使用檔名，舊照片已被取代，原取件碼失效: %s", filename)
    try:
        pickup_codes.forget_codes([filename], pickup_access.REPLACED)
    except pickup_access.NotSavedError as exc:  # 已經停用；新照片仍要繼續收件，背景會再保存
        logger.error("✗ %s", exc)


async def take_in(filename: str) -> Optional[str]:
    """相機放入的照片改成不重複的檔名，回傳新檔名；檔案已不在時回傳 None。

    相機的編號會重來（IMG_0001.jpg），留著原檔名時後面的照片會蓋掉前面的，前一位客人的取件碼
    就會領到別人的照片。
    """
    if is_system_name(filename):
        return filename
    for attempt in range(config.INCOMING_RENAME_ATTEMPTS):
        if attempt:
            await asyncio.sleep(config.INCOMING_RENAME_RETRY_SECONDS)
        try:
            renamed = _rename_to_unique(filename)
        except FileNotFoundError:
            return None
        except OSError as exc:
            error = exc
            continue
        if _has_code(filename):
            await asyncio.get_running_loop().run_in_executor(None, _forget_replaced, filename)
            _forget([filename])
        return renamed
    logger.warning("照片無法改名，沿用相機檔名: %s（%s）", filename, error)
    return filename


async def wait_until_readable(filename: str) -> bool:
    """相機放入的照片要能完整讀取才收；傳到一半停住時多等一下，仍不完整就改成 .incomplete 並回傳 False。

    改名後會出現在總覽的「無法使用的檔案」，不會發出取件碼；之後重新傳入同一張即可正常收下。
    """
    path = config.INCOMING_DIR / filename
    loop = asyncio.get_running_loop()
    for attempt in range(config.INCOMING_READ_ATTEMPTS):
        if attempt:
            await asyncio.sleep(config.INCOMING_READ_RETRY_SECONDS)
        try:
            content = await loop.run_in_executor(None, path.read_bytes)
            await loop.run_in_executor(None, photo_metadata.validate_photo, content)
            return True
        except FileNotFoundError:
            return False
        except (OSError, ValueError) as exc:
            error = exc
    logger.warning("照片不完整或無法讀取，不發出取件碼: %s（%s）", filename, error)
    try:
        path.replace(path.with_suffix(config.INCOMPLETE_PHOTO_EXTENSION))
    except OSError as exc:
        logger.warning("不完整的照片無法改名: %s（%s）", filename, exc)
    return False


def take_in_existing() -> None:
    """啟動或還原後，處理服務停止期間放入、尚未有取件碼的照片。"""
    try:
        names = []
        for name in scan_incoming_names():
            if _has_code(name):
                continue
            if not is_system_name(name):
                try:
                    name = _rename_to_unique(name)
                except OSError as exc:
                    logger.warning("照片無法改名，沿用相機檔名: %s（%s）", name, exc)
            names.append(name)
        pickup_codes.assign_codes(names, existing=True)
        if names and pickup_access.problem() is None:  # 讀不到授權資料時先不發碼，修好後重新啟動再補
            photo_stats.record_captures(names, "camera")
            logger.info(f"✓ 已為 {len(names)} 張現有照片補發取件碼")
    except Exception as e:
        logger.error("補發取件碼失敗，停止啟動以避免取件碼遺失: %s", e)
        raise RuntimeError("無法為現有照片安全補發取件碼") from e


async def announce_unsupported(filename: str) -> None:
    await realtime.manager.broadcast({"type": config.WS_MESSAGE_TYPE_UNSUPPORTED_INCOMING, "filename": filename})


async def publish(
    filename: str, source: str = "camera", template: Optional[Dict[str, Any]] = None,
) -> Tuple[Optional[str], bool]:
    """建立取件授權、計入統計並通知後台；回傳 (取件碼, 這次是否真的通知)。同一張照片重複呼叫不會重複計算。

    照片已經存檔，所以取件碼暫時發不出來（授權資料讀不到）時是 None，取件被暫停時仍有取件碼。
    呼叫的請求中途取消也會做完，取件碼與統計才會一致。
    """
    task = asyncio.get_running_loop().create_task(_publish(filename, source, template))
    _publishing.add(task)
    task.add_done_callback(_publishing.discard)
    return await asyncio.shield(task)


async def _publish(filename: str, source: str, template: Optional[Dict[str, Any]]) -> Tuple[Optional[str], bool]:
    async with intake_gate.working() as waited:
        if waited and not (config.INCOMING_DIR / filename).exists():
            raise PhotoGoneError(f"照片已經被清除: {filename}")
        issued = await asyncio.get_running_loop().run_in_executor(None, pickup_codes.issue_code, filename)
        if issued.created:
            photo_stats.record_capture(filename, source, template)
    return issued.code, await realtime.photo_announcer.announce(filename, issued.code, pickup_access.photo_state(filename)[1])


def _delete_thumbs(filename: str) -> None:
    try:
        thumbnails.delete_photo_thumbs(filename)
    except OSError as exc:
        logger.warning("縮圖刪除失敗: %s（%s）", filename, exc)


def _forget(filenames: List[str]) -> None:
    """照片已不在：清掉縮圖、取件碼、待取件統計與公開相簿隱藏設定。"""
    for name in filenames:
        _delete_thumbs(name)
    forget_records(filenames)


def forget_records(filenames: List[str]) -> None:
    """縮圖以外的紀錄。這些資料由事件迴圈獨自修改，不可在執行緒裡呼叫。

    取件碼要寫檔：服務執行中先在執行緒裡呼叫 pickup_codes.forget_codes()，這裡就不必再寫一次。
    """
    for name in filenames:
        realtime.photo_announcer.forget(name)
    gallery_list_cache.clear()
    if filenames:
        pickup_codes.forget_codes(filenames)
        photo_stats.forget(filenames)
        site_settings.forget_gallery_hidden(filenames)


def missing_photos() -> List[str]:
    """有取件碼或授權紀錄，但檔案已經不在的照片。"""
    names = pickup_access.known_files() | set(pickup_codes.code_by_file)
    return [name for name in names if not (config.INCOMING_DIR / name).exists()]


def forget_missing() -> None:
    """清掉檔案已經不在的取件碼。"""
    _forget(missing_photos())


def delete_photos(paths: Iterable[Path], *, forget: bool = True) -> Tuple[List[str], List[str]]:
    """刪除照片與它的縮圖、取件碼；回傳 (已刪除檔名, 失敗說明)。

    forget=False 只刪除照片與縮圖，可以在執行緒裡呼叫；之後要回到事件迴圈呼叫 forget_records()。
    """
    deleted: List[str] = []
    failures: List[str] = []
    for path in paths:
        try:
            path.unlink()
        except OSError as exc:
            logger.warning("照片刪除失敗: %s（%s）", path.name, exc)
            failures.append(f"{path.name}: {errors.public_error(exc)}")
            continue
        deleted.append(path.name)
        if not forget:
            _delete_thumbs(path.name)
    if forget:
        _forget(deleted)
    return deleted, failures
