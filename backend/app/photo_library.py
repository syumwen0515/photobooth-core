"""incoming/ 照片的共用流程：列出、發布（取件碼 + 通知後台）與刪除。

相機放入的檔案先由 take_in() 改成不重複的檔名；相機放入走 receive()，後台上傳與客人自拍走 save_and_publish()；
後台的刪除由 photo_deletion 登記後呼叫 delete_photos()；系統重置直接呼叫。
"""

import asyncio
import functools
import hashlib
import logging
import re
import stat
import threading
import time
from pathlib import Path
from typing import Any, Callable, Coroutine, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple, TypeVar

from app import (
    config, errors, intake_gate, photo_metadata, photo_stats, pickup_access, pickup_codes, realtime, site_settings, thumbnails, watcher,
)

logger = logging.getLogger(__name__)

gallery_list_cache: List[Any] = []  # [monotonic 時間, 檔名列表]；空 list 表示無快取
_working: Set["asyncio.Task[Any]"] = set()  # 保留參照，執行到一半不會被回收
_naming = threading.Lock()  # 選檔名到建立檔案之間，同名的上傳與相機照片不可互相覆蓋
_T = TypeVar("_T")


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


def save_new_photo(original_name: str, content: bytes) -> str:
    """寫入後台上傳或自拍合成的照片，回傳新檔名。同時上傳同名的照片也不會寫到同一個檔案。"""
    with _naming:
        path = new_photo_path(original_name)
        path.touch(exist_ok=False)
    path.write_bytes(content)
    return path.name


def _has_code(filename: str) -> bool:
    return pickup_access.has_photo(filename) or filename in pickup_codes.code_by_file


def _rename_to_unique(filename: str) -> str:
    with _naming:
        target = new_photo_path(filename)
        pickup_access.rename_photo(config.INCOMING_DIR / filename, target)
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
            forget_records([filename])
        return renamed
    logger.warning("照片無法改名，沿用相機檔名: %s（%s）", filename, error)
    return filename


async def wait_until_readable(filename: str) -> bool:
    """相機放入的照片要能完整讀取才收；傳到一半停住時多等一下，仍不完整就改成 .incomplete 並回傳 False。

    改名後會出現在總覽的「無法使用的檔案」，不會發出取件碼；之後重新傳入同一張即可正常收下。
    """
    path = config.INCOMING_DIR / filename
    loop, generation = asyncio.get_running_loop(), intake_gate.generation()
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
    async with intake_gate.working():
        if generation == intake_gate.generation():
            _mark_incomplete(filename, error)
            return False
    return await wait_until_readable(filename)  # 剛還原或重置完，同一個檔名可能已經是另一個檔案


class _Verified(NamedTuple):
    """確認可以完整讀取的那一份內容；發碼之前再比對一次，之後變過的不算。"""
    sha256: str
    info: Any  # pickup_access 判斷檔案有沒有變過的檔案資訊


def _verify(filename: str) -> Tuple[Optional[_Verified], Any]:
    """(完整讀取的結果, 當時的檔案資訊)；不完整、讀不到或讀取途中有變動時，結果是 None。"""
    before = pickup_access._file_info(filename)
    try:
        content = (config.INCOMING_DIR / filename).read_bytes()
        photo_metadata.validate_photo(content)
    except (OSError, ValueError):
        return None, before
    if before is None or before != pickup_access._file_info(filename):
        return None, before
    return _Verified(hashlib.sha256(content).hexdigest(), before), before


def _still_verified(filename: str, seen: _Verified) -> bool:
    if pickup_access._file_info(filename) != seen.info:
        return False
    if pickup_access._change_time:
        return True
    try:  # 沒有可靠的改變時間：大小與修改時間相同不足以證明內容沒變
        return pickup_access._hash_file(config.INCOMING_DIR / filename) == seen
    except OSError:
        return False


def _mark_incomplete(filename: str, error: Any) -> None:
    logger.warning("照片不完整或無法讀取，不發出取件碼: %s（%s）", filename, error)
    path = config.INCOMING_DIR / filename
    try:
        path.replace(path.with_suffix(config.INCOMPLETE_PHOTO_EXTENSION))
    except OSError as exc:
        logger.warning("不完整的照片無法改名: %s（%s）", filename, exc)


def _issue_existing(verified: Dict[str, _Verified], *, serving: bool) -> Tuple[List[str], List[str]]:
    """為資料夾裡原有、已經確認完整的照片改名並發出取件碼。會寫檔。serving：客人現在可以取件（不是啟動途中或還原的維護模式）。

    回傳 (改名後的檔名, 確認之後又變過、要重新確認的檔名)。沒有紀錄的照片要先暫停時（剛重建或還原），
    有一張變過就整批都不發：這個標記在發碼後就清除，分兩次發的話，後一批就不會暫停。

    取件碼可以使用之前，授權記下的內容雜湊一定等於確認完整時的雜湊：
    - 客人可以取件時逐張發碼，直接記下確認過的雜湊與檔案資訊；之後再變過就不能取件，由取件授權既有的核對處理。
    - 其他情況（還沒開始服務，或整批都先暫停）只寫入一次，發碼後再核對，這段期間沒有人能取件。
    """
    hold = pickup_access._data.hold_unrecorded
    changed = [name for name, seen in verified.items() if not _still_verified(name, seen)]
    if changed and hold:
        return [], list(verified)
    names = {}
    for original, seen in verified.items():
        if original in changed:
            continue
        name = original
        if not is_system_name(name):
            try:
                name = _rename_to_unique(name)
            except OSError as exc:
                logger.warning("照片無法改名，沿用相機檔名: %s（%s）", name, exc)
        if serving and not hold:
            if (proof := _proof(name, seen) or _verify(name)[0]) is None:
                _mark_incomplete(name, "發出取件碼之前檔案又改變了")
                if not (config.INCOMING_DIR / name).exists():
                    continue
                proof = _Verified(seen.sha256, (0, 0, 0))  # 改不了名：不符合任何檔案，核對內容相同之前不能取件
            pickup_access.issue([name], pickup_codes._unused_code, existing=True, confirmed=proof)
        names[name] = seen
    if serving and not hold:
        return list(names), changed
    try:
        pickup_access.issue(names, pickup_codes._unused_code, existing=True, with_hash=True)
    except OSError:  # 照片暫時讀不到時不擋住啟動，由 _issued_for() 核對；寫不進授權檔時會再次失敗
        pickup_codes.assign_codes(names, existing=True)
    return [name for name, seen in names.items() if _issued_for(name, seen)], changed


def _proof(filename: str, seen: _Verified) -> Optional[_Verified]:
    """改名之後的檔案仍然是確認過的那一份時，回傳授權要記下的雜湊與現在的檔案資訊。"""
    try:
        hashed = pickup_access._hash_file(config.INCOMING_DIR / filename)
    except OSError:
        return None
    return _Verified(*hashed) if hashed and hashed[0] == seen.sha256 else None


def _issued_for(filename: str, seen: _Verified) -> bool:
    """授權對應的內容就是確認完整的那一份。不是的話重新確認一次，仍然不能證明就收回取件碼並標成無法使用。"""
    known = pickup_access._data.current(filename)
    if known is None:
        return False
    photo = pickup_access._data.photos[known[0]]
    sha256 = photo["sha256"]
    if sha256 is None:  # 發碼時讀不到內容：現在補核對，而且檔案要和授權記下的是同一個
        proof = _proof(filename, seen)
        sha256 = proof.sha256 if proof and pickup_access._unchanged(photo, proof.info) else None
    if sha256 == seen.sha256:
        return True
    again, _ = _verify(filename)
    if again and again.sha256 == photo["sha256"]:
        return True
    pickup_codes.forget_codes([filename], pickup_access.REPLACED)
    _mark_incomplete(filename, "發出取件碼時檔案又改變了")
    return False


def take_in_existing() -> List[str]:
    """啟動或還原後，處理服務停止期間放入、尚未有取件碼的照片。

    還不能完整讀取的照片可能還在傳：不改名也不發碼，回傳檔名，恢復收件之後由 take_in_unfinished() 處理。
    """
    if pickup_access.problem() is not None:
        return []  # 讀不到授權資料，分不出哪些照片已經有紀錄：不改名也不發碼，修好後重新啟動再處理
    try:
        found = [name for name in scan_incoming_names() if not _has_code(name)]
        verified = {name: seen for name in found if (seen := _verify(name)[0])}
        if len(verified) < len(found) and pickup_access._data.hold_unrecorded:
            return found  # 整批一起等，原因見 _issue_existing()
        names, changed = _issue_existing(verified, serving=False)
        if names:
            photo_stats.record_captures(names, "camera")
            logger.info(f"✓ 已為 {len(names)} 張現有照片補發取件碼")
        return sorted({*found} - {*verified} | {*changed})
    except Exception as e:
        logger.error("補發取件碼失敗，停止啟動以避免取件碼遺失: %s", e)
        raise RuntimeError("無法為現有照片安全補發取件碼") from e


async def _wait_until_verified(filename: str) -> Optional[_Verified]:
    """等寫入完成並完整讀取。還在寫入時回傳 None，由呼叫端再等；已經不再變動卻一直不完整時改成 .incomplete。"""
    if not await watcher._wait_for_stable_file(config.INCOMING_DIR / filename):
        logger.warning("照片還沒寫入完成或已經不在，先不發出取件碼: %s", filename)
        return None
    loop, generation, last = asyncio.get_running_loop(), intake_gate.generation(), None
    for attempt in range(config.INCOMING_READ_ATTEMPTS):
        if attempt:
            await asyncio.sleep(config.INCOMING_READ_RETRY_SECONDS)
        seen, info = await loop.run_in_executor(None, _verify, filename)
        if seen:
            return seen
        if info is None or attempt and info != last:
            return None  # 又在寫入，或檔案已經不在
        last = info
    async with intake_gate.working():
        if generation == intake_gate.generation() and filename not in watcher.receiving() and pickup_access._file_info(filename) == last:
            _mark_incomplete(filename, "檔案不再變動，仍然不能完整讀取")
    return None


async def take_in_unfinished(filenames: List[str]) -> List[str]:
    """take_in_existing() 留下的照片：等寫入完成並完整讀取才發碼，仍不完整就改成 .incomplete。回傳已經發碼的檔名。

    授權仍然照 take_in_existing() 的規則，不會當成服務啟動後才到達的新照片。
    """
    generation = intake_gate.generation()

    def pending(names: Iterable[str]) -> List[str]:
        """還要處理的照片。同名的檔案又送來時由資料夾監聽處理；已經刪除的不發碼。"""
        return [name for name in names if name not in watcher.receiving() and not _has_code(name) and (config.INCOMING_DIR / name).exists()]

    async def issue(verified: Dict[str, _Verified]) -> Tuple[List[str], List[str]]:
        async with intake_gate.working():
            if generation != intake_gate.generation():
                return [], []
            left = {name: verified[name] for name in pending(verified)}
            names, changed = await asyncio.get_running_loop().run_in_executor(None, functools.partial(_issue_existing, left, serving=True))
            if names:
                photo_stats.record_captures(names, "camera")
        for name in names:
            await _announce(name, pickup_codes.code_by_file.get(name))
        return names, changed

    issued: List[str] = []
    verified: Dict[str, _Verified] = {}
    waiting = list(filenames)
    while waiting:
        results = await asyncio.gather(*(_wait_until_verified(name) for name in waiting))
        if generation != intake_gate.generation():
            break  # 還原或重置時已經重新處理過整個資料夾
        verified |= {name: seen for name, seen in zip(waiting, results) if seen}
        waiting = pending(name for name, seen in zip(waiting, results) if not seen)
        if waiting and pickup_access._data.hold_unrecorded:
            continue  # 整批一起等，原因見 _issue_existing()；改不了名的不完整檔案也要等
        names, changed = await _finish(issue(verified))
        issued += names
        waiting += changed
        verified = {}
    return issued


async def announce_unsupported(filename: str) -> None:
    await realtime.manager.broadcast({"type": config.WS_MESSAGE_TYPE_UNSUPPORTED_INCOMING, "filename": filename})


async def _finish(work: Coroutine[Any, Any, _T]) -> _T:
    """呼叫的請求中途取消也會做完，檔案、取件碼與統計才會一致。"""
    task = asyncio.get_running_loop().create_task(work)
    _working.add(task)
    task.add_done_callback(_working.discard)
    return await asyncio.shield(task)


async def _record(filename: str, source: str, template: Optional[Dict[str, Any]] = None,
                  arrived: Optional[pickup_access.Arrival] = None) -> Optional[str]:
    """建立取件授權並計入統計；arrived 見 pickup_access.issue()；在 intake_gate.working() 裡呼叫。"""
    def issue() -> pickup_access.Issued:  # 先記下到達紀錄：發碼失敗後再試，或服務在這裡中斷，仍然歸入原本的場次
        return pickup_codes.issue_code(filename, pickup_access.note_arrival(filename, arrived))

    issued = await asyncio.get_running_loop().run_in_executor(None, issue)
    if issued.created:
        photo_stats.record_capture(filename, source, template)
    return issued.code


async def _announce(filename: str, code: Optional[str]) -> bool:
    return await realtime.photo_announcer.announce(filename, code, pickup_access.photo_state(filename))


async def publish(filename: str, source: str = "camera") -> Tuple[Optional[str], bool]:
    """為已經在資料夾裡的照片建立取件授權並通知後台；回傳 (取件碼, 這次是否真的通知)。同一張照片重複呼叫不會重複計算。

    取件碼暫時發不出來（授權資料讀不到）時是 None；取件被暫停時仍有取件碼。
    """
    async def work() -> Tuple[Optional[str], bool]:
        async with intake_gate.working():
            code = await _record(filename, source)
        return code, await _announce(filename, code)

    return await _finish(work())


async def save_and_publish(save: Callable[[], str], source: str, template: Optional[Dict[str, Any]] = None) -> Tuple[str, Optional[str]]:
    """後台上傳與客人自拍：寫入照片與建立取件授權是同一件工作，還原或重置不會插在中間。回傳 (檔名, 取件碼)。

    save 在執行緒裡把照片寫進資料夾並回傳檔名。
    """
    async def work() -> Tuple[str, Optional[str]]:
        async with intake_gate.working():
            arrived = pickup_access.arrival()
            filename = await asyncio.get_running_loop().run_in_executor(None, save)
            code = await _record(filename, source, template, arrived)
        await _announce(filename, code)
        return filename, code

    return await _finish(work())


async def receive(original_name: str, generation: int, arrived: Callable[[], Optional[pickup_access.Arrival]] = lambda: None) -> Optional[Tuple[str, bool]]:
    """相機放入的照片：改名與建立取件授權是同一件工作。回傳 (檔名, 這次是否真的通知)；檔案已不在時是 None。

    generation 是發現照片當時的 intake_gate.generation()；arrived 回傳到達當時的 pickup_access.arrival()：
    改名之後才讀取，處理期間同名的檔案又出現過時才看得出來。
    """
    async def work() -> Optional[Tuple[str, bool]]:
        async with intake_gate.working():  # 還原或重置期間照片留在資料夾，結束後再處理
            if generation != intake_gate.generation() and _has_code(original_name):
                return None  # 還原後同一個檔名已經是備份裡的照片，授權也以還原的結果為準，不可當成新照片
            filename = await take_in(original_name)
            if filename is None or not (config.INCOMING_DIR / filename).exists():
                return None
            code = await _record(filename, "camera", arrived=arrived())
        return filename, await _announce(filename, code)

    return await _finish(work())


def _delete_thumbs(filename: str) -> None:
    try:
        thumbnails.delete_photo_thumbs(filename)
    except OSError as exc:
        logger.warning("縮圖刪除失敗: %s（%s）", filename, exc)


def _forget(filenames: List[str]) -> None:
    pickup_codes.forget_codes(filenames)
    forget_records(filenames)


def forget_records(filenames: List[str]) -> None:
    """照片已不在：清掉通知、統計與公開相簿隱藏設定。這些資料由事件迴圈獨自修改，不可在執行緒裡呼叫。

    取件碼要寫授權檔，先在執行緒裡呼叫 pickup_codes.forget_codes()。
    """
    for name in filenames:
        realtime.photo_announcer.forget(name)
    gallery_list_cache.clear()
    if filenames:
        photo_stats.forget(filenames)
        site_settings.forget_gallery_hidden(filenames)


def missing_photos() -> List[str]:
    """有取件碼或授權紀錄，但檔案已經不在的照片。"""
    names = pickup_access.known_files() | set(pickup_codes.code_by_file)
    return [name for name in names if not (config.INCOMING_DIR / name).exists()]


def delete_photos(paths: Iterable[Path], *, forget: bool = True) -> Tuple[List[str], List[str]]:
    """刪除照片與它的縮圖、取件碼；回傳 (已刪除檔名, 失敗說明)。

    forget=False 只刪除照片與縮圖，可以在執行緒裡呼叫；之後要呼叫 pickup_codes.forget_codes()（執行緒）與 forget_records()（事件迴圈）。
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
        _delete_thumbs(path.name)
    if forget:
        _forget(deleted)
    return deleted, failures
