import argparse
import contextlib
import hashlib
import json
import logging
import os
import secrets
import shutil
import signal
import stat
import tempfile
import time
import zipfile
import zlib
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Callable, Collection, Iterator, Optional

from app import (
    account_lock, auth, backup_outputs, config, event_mode, mfa_accounts, persistence, pickup_access, private_dir, settings_record,
    storage_lock,
)
from app.backup_crypto import (
    BackupKeyError,
    EncryptingWriter,
    decrypt_file,
    is_encrypted_file,
    new_backup_key,
)
from app.config import BACKUP_KEY_FILE_EXTENSION, BACKUP_SENSITIVE_FILES, STORAGE_DIR
from app.persistence import DAMAGED_DIR_NAME, atomic_write_json
from app.runtime_settings import REPAIR_HINT, RuntimeSettings

logger = logging.getLogger(__name__)

_MANIFEST_PATH = ".photobooth-backup/manifest.json"
_FORMAT_VERSION = 1
_CHUNK_SIZE = 1024 * 1024
# 每個檔案約 150～200 bytes，足夠十幾萬個檔案；建立時先檢查，還原時用來擋下異常的清單
_MAX_MANIFEST_BYTES = 32 * 1024 * 1024
_RESTORE_SPACE_MARGIN_BYTES = 64 * 1024 * 1024
_ZIP64_THRESHOLD_BYTES = 1024 * 1024 * 1024
_SWAP_RETRIES = 5
_SWAP_RETRY_DELAY_SECONDS = 0.5


def restore_location_problem(storage_dir: Path = STORAGE_DIR) -> str | None:
    """還原需要在 storage 的上一層建立暫存並把 storage 整個換掉；做不到時回傳原因，可以時回傳 None。"""
    storage_dir = storage_dir.resolve()
    parent = storage_dir.parent
    if storage_dir.exists() and os.path.ismount(storage_dir):
        return (
            f"{storage_dir} 是掛載點，無法整個替換，還原會失敗。"
            "請改為掛載上一層目錄，再讓 storage 指向其中的子目錄（見 deploy/README.md 2.3 節）"
        )
    if not parent.is_dir() or not os.access(parent, os.W_OK | os.X_OK):
        return (
            f"服務帳號無法寫入 storage 的上一層目錄 {parent}，備份還原會失敗。"
            "請把 storage 放在服務帳號可寫的目錄中（見 deploy/README.md 2.3 節）"
        )
    return None


def format_size(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024:
            break
        value /= 1024
    else:
        unit = "TB"
    return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"


def space_problem(directory: Path, required: int, action: str) -> str | None:
    """空間不足時回傳寫明需要與剩餘容量的說明。"""
    free = shutil.disk_usage(directory).free
    if free >= required:
        return None
    return f"磁碟空間不足，{action}：需要約 {format_size(required)}，目前剩下 {format_size(free)}"


def restore_space_needed(archive_size: int, content_size: int) -> int:
    """還原時還要多少空間：解密後的 ZIP 與解壓後的檔案會同時存在。

    上傳的備份檔與目前的 storage（還原後只是改名保留）已經佔用空間，不需要再計算。
    """
    return archive_size + content_size + _RESTORE_SPACE_MARGIN_BYTES


def upload_space_problem(archive_size: int, work_dir: Path, storage_dir: Path, margin: int) -> str | None:
    """上傳前檢查：備份檔、驗證與還原時的解密檔、解壓後的檔案，大小都和備份檔差不多。"""
    storage_parent = storage_dir.resolve().parent
    if os.stat(work_dir).st_dev == os.stat(storage_parent).st_dev:
        return space_problem(storage_parent, archive_size * 3 + margin, "無法還原這份備份")
    return (
        space_problem(work_dir, archive_size * 2 + margin, "無法上傳這份備份")
        or space_problem(storage_parent, archive_size * 2 + margin, "無法還原這份備份")
    )


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


ProgressCallback = Callable[[int, int], None]


def _all_paths(directory: Path) -> list[Path]:
    """讀不進去的資料夾要拋出例外：Path.rglob 會直接略過，備份就會少了檔案卻顯示成功。"""
    def failed(exc: OSError) -> None:
        if not isinstance(exc, FileNotFoundError):  # 列出途中剛被刪除
            raise exc

    return [Path(parent, name) for parent, folders, files in os.walk(directory, onerror=failed) for name in (*folders, *files)]


def collect_backup_files(storage_dir: Path = STORAGE_DIR, include_sensitive: bool = True) -> tuple[list[Path], list[str]]:
    """列出要備份的檔案，回傳 (檔案清單, 因不含敏感資料而排除的相對路徑)。"""
    storage_dir = storage_dir.resolve()
    if not storage_dir.is_dir():
        raise ValueError("找不到 storage 資料目錄")
    paths = _all_paths(storage_dir)
    if any(path.is_symlink() for path in paths):
        raise ValueError("storage 含有 symbolic link，請先檢查後再備份")
    files = []
    excluded = []
    for path in sorted(paths):
        if not path.is_file():
            continue
        relative = path.relative_to(storage_dir)
        name = relative.as_posix()
        if "thumbs" in relative.parts or relative.parts[0] == DAMAGED_DIR_NAME or name == _MANIFEST_PATH or path.suffix == ".tmp":
            continue
        if not include_sensitive and name in BACKUP_SENSITIVE_FILES:
            excluded.append(name)
            continue
        _validate_member(zipfile.ZipInfo(name))
        files.append(path)
    return files, excluded


def _total_size(files: list[Path]) -> int:
    total = 0
    for path in files:
        try:
            total += path.stat().st_size
        except FileNotFoundError:
            pass
    return total


def _encode_manifest(records: dict[str, Any], excluded: list[str], include_sensitive: bool) -> tuple[dict[str, Any], bytes]:
    manifest: dict[str, Any] = {
        "format_version": _FORMAT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "includes_sensitive": include_sensitive,
        "excluded_sensitive": excluded,
        "files": records,
    }
    return manifest, json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")


def _check_file_count(storage_dir: Path, files: list[Path], excluded: list[str], include_sensitive: bool) -> None:
    """驗證清單太大時無法還原：開始寫入前就先用同樣長度的內容算出大小。"""
    record = {"size": 10 ** 12, "sha256": "0" * 64}
    records = {path.relative_to(storage_dir).as_posix(): record for path in files}
    if len(_encode_manifest(records, excluded, include_sensitive)[1]) > _MAX_MANIFEST_BYTES:
        raise ValueError(f"檔案太多（{len(files)} 個），超過一份備份的上限；請先把部分照片移到其他地方或刪除，再建立備份")


def _write_archive(
    sink: BinaryIO,
    storage_dir: Path,
    files: list[Path],
    excluded: list[str],
    include_sensitive: bool,
    progress: Optional[ProgressCallback] = None,
    offline: bool = False,
) -> dict[str, Any]:
    """以單次讀取同時寫入 ZIP 與計算 SHA-256，避免檔案在兩次讀取間改變造成清單不符。"""
    total = _total_size(files)
    done = 0
    records: dict[str, Any] = {}
    with zipfile.ZipFile(sink, "w", compression=zipfile.ZIP_STORED) as archive:
        for path in files:
            name = path.relative_to(storage_dir).as_posix()
            try:
                source = path.open("rb")
            except FileNotFoundError:
                if offline:  # 服務已經停止，不應該有檔案消失
                    raise ValueError(f"{name} 在備份途中不見了，沒有建立備份。請確認服務與其他程式都沒有在使用這份資料") from None
                continue  # 後台備份時服務仍在執行，途中被刪除的照片直接略過
            with source:
                stat_result = os.fstat(source.fileno())
                info = zipfile.ZipInfo(
                    name, date_time=time.localtime(stat_result.st_mtime)[:6],
                )
                info.compress_type = zipfile.ZIP_STORED
                digest = hashlib.sha256()
                size = 0
                with archive.open(info, "w", force_zip64=stat_result.st_size > _ZIP64_THRESHOLD_BYTES) as output:
                    while chunk := source.read(_CHUNK_SIZE):
                        output.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                        done += len(chunk)
                        if progress:
                            progress(done, max(total, done))
            records[name] = {"size": size, "sha256": digest.hexdigest()}
        manifest, manifest_bytes = _encode_manifest(records, excluded, include_sensitive)
        archive.writestr(_MANIFEST_PATH, manifest_bytes)
    return manifest


def create_backup(
    destination: Path,
    storage_dir: Path = STORAGE_DIR,
    *,
    encryption_key: Optional[bytes] = None,
    include_sensitive: bool = True,
    progress: Optional[ProgressCallback] = None,
    offline: bool = False,
    overwrite: bool = False,
) -> Path:
    """建立備份。提供 encryption_key 時輸出 AES-256-GCM 串流加密檔，明文不落盤。

    offline：服務已經停止，檔案不可以在途中消失。
    overwrite：可以取代同名的未加密備份，但要先完整驗證過；預設不取代任何既有的檔案。
    """
    storage_dir = storage_dir.resolve()
    destination = destination.resolve()
    if not storage_dir.is_dir():
        raise ValueError("找不到 storage 資料目錄")
    if backup_outputs.is_inside(destination, storage_dir):
        raise ValueError("備份檔必須儲存在 storage 目錄之外")
    _refuse_reserved(storage_dir, destination)
    replaceable = None
    if os.path.lexists(destination):
        if not overwrite:
            raise ValueError(f"{destination} 已經存在，不會覆蓋")
        replaceable = _verify_replaceable(destination)
    files, excluded = collect_backup_files(storage_dir, include_sensitive)
    _check_file_count(storage_dir, files, excluded, include_sensitive)

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = written = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
            os.chmod(temporary_path, 0o600)
            if encryption_key is None:
                _write_archive(temporary_file, storage_dir, files, excluded, include_sensitive, progress, offline)
            else:
                with EncryptingWriter(temporary_file, encryption_key) as writer:
                    _write_archive(writer, storage_dir, files, excluded, include_sensitive, progress, offline)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
            written = os.fstat(temporary_file.fileno())
        backup_outputs.commit(temporary_path, destination, replaceable)
    except BaseException:
        if replaceable is None:  # 剛放上正式檔名就被中斷；取代既有備份時舊的已經不在，保留完整的新備份
            backup_outputs.remove_own(destination, written)
        raise
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return destination


def _verify_replaceable(path: Path) -> backup_outputs.Fingerprint:
    """確認既有的檔案是完整的未加密備份（逐一比對 SHA-256），回傳它的識別資料；其他任何檔案都拋出 ValueError。"""
    # 識別資料一律用路徑取得：Windows 上從已開啟的檔案與從路徑查到的時間可能不同，混用會誤判成被改過
    listed = os.lstat(path)
    if not stat.S_ISREG(listed.st_mode):
        raise ValueError(f"{path} 不是一般檔案，不會覆蓋")
    if is_encrypted_file(path):  # 取代後，原本的金鑰檔就沒有對應的備份
        raise ValueError(f"{path} 是加密備份，不會覆蓋")
    try:
        with path.open("rb") as source:
            if not os.path.samestat(os.fstat(source.fileno()), listed):
                raise ValueError("驗證前被換成別的檔案")
            if source.read(4) != b"PK\x03\x04":
                raise ValueError("不是備份檔")
            with zipfile.ZipFile(source) as archive:
                members, manifest, archive_files = _validate_archive(archive)
                for name in archive_files:
                    digest = hashlib.sha256()
                    with archive.open(members[name]) as content:
                        while chunk := content.read(_CHUNK_SIZE):
                            digest.update(chunk)
                    if digest.hexdigest() != manifest["files"][name]["sha256"]:
                        raise ValueError(f"備份檔案驗證失敗: {name}")
    except (ValueError, RuntimeError, EOFError, zipfile.BadZipFile, zlib.error) as exc:
        raise ValueError(f"{path} 不是完整的未加密備份，不會覆蓋（{exc}）") from exc
    return backup_outputs.fingerprint(listed)


# Windows 上「\\」是路徑分隔、「:」代表磁碟機或資料流；在 Linux 是合法檔名（例如相機的 IMG 12:30.jpg）
_RESERVED_NAME_CHARS = "\\:" if os.name == "nt" else ""


def _validate_member(info: zipfile.ZipInfo) -> PurePosixPath:
    name = info.filename
    path = PurePosixPath(name)
    raw_parts = name.split("/")
    mode = info.external_attr >> 16
    if (
        info.is_dir()
        or not name
        or any(char in name for char in _RESERVED_NAME_CHARS)
        or "\x00" in name
        or path.is_absolute()
        or any(part in ("", ".", "..") for part in raw_parts)
        or (mode and stat.S_ISLNK(mode))
    ):
        raise ValueError(f"備份包含不安全的路徑: {name!r}")
    return path


def _read_manifest(archive: zipfile.ZipFile) -> dict[str, Any]:
    try:
        info = archive.getinfo(_MANIFEST_PATH)
    except KeyError as exc:
        raise ValueError("備份缺少驗證清單") from exc
    if info.file_size > _MAX_MANIFEST_BYTES:
        raise ValueError("備份驗證清單過大")
    try:
        manifest = json.loads(archive.read(info).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, OSError) as exc:
        raise ValueError("備份驗證清單格式錯誤") from exc
    if (
        not isinstance(manifest, dict)
        or manifest.get("format_version") != _FORMAT_VERSION
        or not isinstance(manifest.get("files"), dict)
    ):
        raise ValueError("不支援的備份格式")
    return manifest


def restore_backup(
    archive_path: Path,
    storage_dir: Path = STORAGE_DIR,
    *,
    encryption_key: Optional[bytes] = None,
    require_encrypted: bool = False,
    end_event_mode: Callable[[], None] = event_mode.drop_from_record,
    notices: list[str] | None = None,
) -> Path | None:
    """驗證並還原備份；加密備份會先完整解密驗證，任何修改都會在替換 storage 前被拒絕。

    require_encrypted：後台還原使用。只接受加密備份，也不接受系統參數不能採用的備份（見 _check_restored_settings）。
    end_event_mode：替換資料之前結束對外通道的活動模式，不能確定時拋出 PrivateDirError；服務執行中要用 tunnels 的。
    notices：加入還原後要告訴管理員的事（取件與公開相簿怎麼處理）。
    """
    storage_dir = storage_dir.resolve()
    archive_path = archive_path.resolve()
    if backup_outputs.is_inside(archive_path, storage_dir):
        raise ValueError("備份檔必須位於 storage 目錄之外")
    _refuse_reserved(storage_dir, archive_path)
    if not archive_path.is_file():
        raise ValueError("找不到備份檔")
    if not is_encrypted_file(archive_path):
        if require_encrypted:
            raise ValueError("只接受由後台或 --encrypt 建立的加密備份（.pbbak）")
        return _restore_archive(archive_path, storage_dir, end_event_mode, notices=notices)
    if encryption_key is None:
        raise BackupKeyError("這是加密備份，需要提供建立備份時一起產生的金鑰檔")
    if problem := restore_location_problem(storage_dir):
        raise ValueError(problem)

    storage_dir.parent.mkdir(parents=True, exist_ok=True)
    encrypted_size = archive_path.stat().st_size
    if problem := space_problem(storage_dir.parent, restore_space_needed(encrypted_size, encrypted_size), "無法安全還原"):
        raise ValueError(problem)
    decrypted = _make_work_dir(storage_dir) / f"{secrets.token_hex(8)}.zip"
    try:
        decrypt_file(archive_path, decrypted, encryption_key)
        return _restore_archive(decrypted, storage_dir, end_event_mode, refuse_invalid_settings=require_encrypted, notices=notices)
    finally:
        _discard(decrypted)


def _validate_archive(archive: zipfile.ZipFile) -> tuple[dict[str, zipfile.ZipInfo], dict[str, Any], set[str]]:
    """檢查路徑安全、重複項目與驗證清單一致性（不解壓縮）。"""
    members: dict[str, zipfile.ZipInfo] = {}
    for info in archive.infolist():
        _validate_member(info)
        if info.filename in members:
            raise ValueError(f"備份包含重複檔案: {info.filename}")
        members[info.filename] = info
    manifest = _read_manifest(archive)
    expected_files = manifest["files"]
    archive_files = set(members) - {_MANIFEST_PATH}
    if archive_files != set(expected_files):
        raise ValueError("備份檔案清單與驗證清單不符")
    for name in archive_files:
        record = expected_files[name]
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("size"), int)
            or record["size"] != members[name].file_size
            or not isinstance(record.get("sha256"), str)
        ):
            raise ValueError(f"備份檔案中繼資料錯誤: {name}")
    return members, manifest, archive_files


def summarize_manifest(manifest: dict[str, Any]) -> dict[str, Any]:
    files = manifest["files"]
    photos = [name for name in files if name.startswith("incoming/")]
    return {
        "created_at": manifest.get("created_at") if isinstance(manifest.get("created_at"), str) else None,
        "file_count": len(files),
        "photo_count": len(photos),
        "total_bytes": sum(record["size"] for record in files.values()),
        "includes_sensitive": manifest.get("includes_sensitive") is not False,
        "sensitive_files": sorted(name for name in files if name in BACKUP_SENSITIVE_FILES),
    }


def inspect_backup(archive_path: Path, encryption_key: bytes, work_dir: Path) -> dict[str, Any]:
    """完整解密並驗證加密備份，回傳摘要；不改動 storage。只接受加密備份。"""
    archive_path = archive_path.resolve()
    if not is_encrypted_file(archive_path):
        raise ValueError("只接受由後台或 --encrypt 建立的加密備份（.pbbak）")
    work_dir.mkdir(parents=True, exist_ok=True)
    if problem := space_problem(work_dir, archive_path.stat().st_size + _RESTORE_SPACE_MARGIN_BYTES, "無法驗證備份"):
        raise ValueError(problem)
    decrypted = work_dir / f".inspect-{secrets.token_hex(8)}.zip"
    try:
        decrypt_file(archive_path, decrypted, encryption_key)
        try:
            with zipfile.ZipFile(decrypted, "r") as archive:
                _, manifest, _ = _validate_archive(archive)
        except zipfile.BadZipFile as exc:
            raise ValueError("備份內容格式錯誤") from exc
        return summarize_manifest(manifest)
    finally:
        decrypted.unlink(missing_ok=True)


def _replace_with_retry(source: Path, destination: Path) -> None:
    # Windows 上防毒軟體或剛關閉的檔案控制代碼可能短暫鎖住目錄
    for attempt in range(_SWAP_RETRIES):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if attempt == _SWAP_RETRIES - 1:
                raise
            time.sleep(_SWAP_RETRY_DELAY_SECONDS)


def _swap_entries(storage_dir: Path, new_dir: Path, previous_dir: Path) -> None:
    """逐項搬移：整個 storage 目錄無法改名時（Windows 上仍有開啟的檔案）使用，失敗時復原。"""
    previous_dir.mkdir()
    moved_out: list[str] = []
    moved_in: list[str] = []
    try:
        for entry in sorted(storage_dir.iterdir()):
            _replace_with_retry(entry, previous_dir / entry.name)
            moved_out.append(entry.name)
        for entry in sorted(new_dir.iterdir()):
            _replace_with_retry(entry, storage_dir / entry.name)
            moved_in.append(entry.name)
    except Exception:
        for name in reversed(moved_in):
            os.replace(storage_dir / name, new_dir / name)
        for name in reversed(moved_out):
            os.replace(previous_dir / name, storage_dir / name)
        previous_dir.rmdir()
        raise


def _swap_storage(storage_dir: Path, new_dir: Path, previous_dir: Path) -> bool:
    """以 new_dir 取代 storage_dir，原資料移到 previous_dir；回傳是否有保留舊資料。"""
    if not storage_dir.exists():
        _replace_with_retry(new_dir, storage_dir)
        return False
    try:
        _replace_with_retry(storage_dir, previous_dir)
    except PermissionError:
        _swap_entries(storage_dir, new_dir, previous_dir)
        return True
    try:
        _replace_with_retry(new_dir, storage_dir)
    except Exception:
        os.replace(previous_dir, storage_dir)
        raise
    return True


# ── 替換到一半中斷 ───────────────────────────────────────────

class InterruptedRestoreError(RuntimeError):
    """上次還原在替換資料時中斷，而且無法自動回到還原前；繼續執行可能遺失資料。"""


def _work_dir(storage_dir: Path) -> Path:
    """解密與解壓的暫存都放在這個資料夾，裡面的東西只會是還原留下的。"""
    return storage_dir.with_name(f".{storage_dir.name}{config.RESTORE_WORK_DIR_SUFFIX}")


def _refuse_reserved(storage_dir: Path, *paths: Optional[Path]) -> None:
    """備份與金鑰不可使用還原的暫存資料夾（會自動清空）、鎖檔與還原紀錄。"""
    reserved = (_work_dir(storage_dir.resolve()), storage_lock.lock_file(storage_dir), storage_lock.restore_journal(storage_dir))
    for path in paths:
        if path is not None and any(backup_outputs.is_inside(Path(path).resolve(), item) for item in reserved):
            raise ValueError(f"{path} 是系統使用的鎖檔、還原紀錄或暫存資料夾，請把備份與金鑰放在別處")


def _make_work_dir(storage_dir: Path) -> Path:
    directory = _work_dir(storage_dir)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink():
        raise ValueError(f"{directory} 不可以是符號連結")
    return directory


def _discard(path: Path) -> None:
    """刪除還原的暫存。失敗只提醒：這時還原的結果已經確定，不可因此變成失敗；下次啟動服務會再刪一次。"""
    try:
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("⚠ 還原的暫存無法刪除，可能含解密後的資料，請手動刪除 %s：%s", path, exc)
    if path.parent.name.endswith(config.RESTORE_WORK_DIR_SUFFIX):
        with contextlib.suppress(OSError):  # 還有其他內容時保留
            path.parent.rmdir()


def _sync_file(path: Path) -> None:
    with path.open("rb+") as file:
        os.fsync(file.fileno())


def _sync_tree(directory: Path) -> None:
    """替換前先把解出來的內容寫進磁碟，否則斷電後可能只剩檔名。"""
    for path in directory.rglob("*"):
        persistence.sync_dir(path) if path.is_dir() else _sync_file(path)
    persistence.sync_dir(directory)


def _settle_journal(storage_dir: Path, result: str, *directories: Path) -> None:
    """改名都寫進磁碟之後，先在紀錄註明已經處理完（completed 或 undone）再刪除。

    只有刪除失敗時不影響結果：之後正常修改 storage 的內容，也不會被當成替換到一半。拋出 OSError 代表結果沒有記下。
    """
    for directory in (storage_dir, *directories, storage_dir.parent):
        if directory.is_dir():
            persistence.sync_dir(directory)
    journal = storage_lock.restore_journal(storage_dir)
    try:
        atomic_write_json(journal, {"settled": result})
        persistence.sync_dir(storage_dir.parent)
    except OSError:
        journal.unlink()
        persistence.sync_dir(storage_dir.parent)
        return
    _delete_settled_journal(storage_dir)


def _delete_settled_journal(storage_dir: Path) -> None:
    journal = storage_lock.restore_journal(storage_dir)
    try:
        journal.unlink()
        persistence.sync_dir(storage_dir.parent)
    except OSError as exc:
        logger.warning("⚠ 還原已經處理完，但紀錄 %s 無法刪除，下次啟動服務時會再試：%s", journal, exc)


def _swap_with_journal(storage_dir: Path, new_dir: Path, previous_dir: Path) -> bool:
    """替換前先記下要怎麼回復；程序在任何一步被強制結束，下次啟動服務或還原時都能處理。

    拋出例外代表 storage 是還原前的內容，InterruptedRestoreError 代表無法確定，或已經替換但結果沒有記下。
    """
    old = sorted(entry.name for entry in storage_dir.iterdir()) if storage_dir.exists() else []
    persistence.sync_dir(new_dir)  # 解壓之後又放進了帳號與憑證
    persistence.sync_dir(new_dir.parent)
    atomic_write_json(storage_lock.restore_journal(storage_dir), {
        "new": new_dir.name, "previous": previous_dir.name,
        "entries": sorted(entry.name for entry in new_dir.iterdir()), "old": old,
    })
    persistence.sync_dir(storage_dir.parent)
    try:
        moved = _swap_storage(storage_dir, new_dir, previous_dir)
    except BaseException:  # 包含 Ctrl+C
        _undo_swap(storage_dir)
        raise
    try:
        _settle_journal(storage_dir, "completed", new_dir, previous_dir)
    except OSError as exc:
        raise InterruptedRestoreError(f"資料已經替換，但無法確認已寫進磁碟（{exc}）") from exc
    return moved


def journal_problem(storage_dir: Path = STORAGE_DIR) -> str | None:
    """還原完成後紀錄仍然存在時的提醒。"""
    journal = storage_lock.restore_journal(storage_dir)
    if not os.path.lexists(journal):
        return None
    return f"還原已完成，但 storage 旁邊的 {journal.name} 無法刪除。請檢查資料夾權限與磁碟；下次啟動服務時系統會再刪一次"


def _swap_completed(storage_dir: Path, new_dir: Path, previous_dir: Path, entries: list[str], old: list[str]) -> bool:
    """依磁碟上的實際內容判斷替換是否已經完成；不屬於任何一種已知情況時拋出 ValueError。"""
    if not storage_dir.exists():
        if previous_dir.exists() or new_dir.exists():
            return False
        raise ValueError("storage 與兩個暫存資料夾都不存在")
    if new_dir.exists() and (not entries or any(new_dir.iterdir())):
        return False
    if not all(os.path.lexists(storage_dir / name) for name in entries):
        raise ValueError("備份解出來的內容不見了，storage 裡也沒有")
    if old and not previous_dir.exists():  # 只看檔名不能確定 storage 裡的是還原後的，還是還原前剩下的
        raise ValueError("還原前的資料夾不見了")
    if not all(os.path.lexists(previous_dir / name) for name in old):
        raise ValueError("還原前的內容分散在兩個資料夾，備份解出來的內容又不見了")
    return True


def _require_old_data(storage_dir: Path, new_dir: Path, previous_dir: Path, entries: list[str], old: list[str]) -> None:
    """退回之前先確認還原前的每一項都找得到，而且能分辨是舊的還是備份的；否則拋出 ValueError，不搬動任何檔案。"""
    for name in old:
        if os.path.lexists(previous_dir / name):
            continue
        if not os.path.lexists(storage_dir / name):
            raise ValueError(f"找不到還原前的 {name}")
        if previous_dir.exists() and name in entries and not os.path.lexists(new_dir / name):
            raise ValueError(f"無法分辨 storage 裡的 {name} 是還原前的還是備份的")


def _undo_swap(storage_dir: Path) -> bool:
    """依紀錄回到還原前；已經替換完成時維持完成的結果。重複執行的結果相同。回傳是否退回。"""
    try:
        record = json.loads(storage_lock.restore_journal(storage_dir).read_text(encoding="utf-8"))
        entries, old = list(record["entries"]), list(record["old"])
        for name in (record["new"], record["previous"], *entries, *old):
            if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\\" in name:
                raise ValueError("內容格式不正確")
        new_dir, previous_dir = _work_dir(storage_dir) / record["new"], storage_dir.parent / record["previous"]
        completed = _swap_completed(storage_dir, new_dir, previous_dir, entries, old)
        if not completed:
            _require_old_data(storage_dir, new_dir, previous_dir, entries, old)
        if not completed and previous_dir.exists():
            if not storage_dir.exists():
                _replace_with_retry(previous_dir, storage_dir)
            else:
                _move_entries_back(storage_dir, new_dir, previous_dir, entries)
        _settle_journal(storage_dir, "completed" if completed else "undone", new_dir, previous_dir)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise InterruptedRestoreError(
            f"上次還原在替換資料時中斷，無法自動回到還原前（{exc}）。資料都還在 {storage_dir.parent}："
            f"還原前的在 {pre_restore_prefix(storage_dir)}* 資料夾。請先不要刪除任何檔案，"
            "確認沒有程式占用後再執行一次；仍然失敗時依 docs/backup.md「還原中斷」處理"
        ) from exc
    return not completed


def _move_entries_back(storage_dir: Path, new_dir: Path, previous_dir: Path, entries: list[str]) -> None:
    for name in entries:
        if (storage_dir / name).exists() and not (new_dir / name).exists():  # 已經搬進來的新資料
            _replace_with_retry(storage_dir / name, new_dir / name)
    for entry in sorted(previous_dir.iterdir()):
        if os.path.lexists(storage_dir / entry.name):
            raise FileExistsError(f"{entry.name} 在兩個資料夾都有")
        _replace_with_retry(entry, storage_dir / entry.name)
    previous_dir.rmdir()


def recover_interrupted_restore(storage_dir: Path = STORAGE_DIR) -> str | None:
    """處理上次被強制結束的還原，並刪除它留下的暫存（可能含解密後的備份）。必須持有 storage 使用權。"""
    storage_dir = storage_dir.resolve()
    notice = None
    if storage_lock.restore_unfinished(storage_dir):
        try:
            with account_lock.hold_if_usable():  # 伺服器指令也會寫入 storage
                undone = _undo_swap(storage_dir)
        except (private_dir.PrivateDirError, account_lock.AccountLockError) as exc:
            raise InterruptedRestoreError(f"上次還原在替換資料時中斷，現在還不能處理：{exc}") from exc
        notice = (
            "上次還原在替換資料時中斷，已回到還原前的資料；需要時請重新還原" if undone
            else "上次還原在完成時中斷；資料已經是還原後的內容"
        )
    elif storage_lock.restore_journal(storage_dir).exists():
        _delete_settled_journal(storage_dir)
    work_dir = _work_dir(storage_dir)
    if work_dir.is_dir() and not work_dir.is_symlink():
        _discard(work_dir)
    # 舊版的暫存直接放在這裡；光看名稱不能確定不是別人放的，所以不刪除
    if leftovers := sorted(entry.name for entry in storage_dir.parent.glob(f".{storage_dir.name}-restore-*")):
        logger.warning("⚠ %s 有舊版還原可能留下的暫存，可能含解密後的資料，確認不需要後請手動刪除：%s",
                       storage_dir.parent, "、".join(leftovers))
    return notice


def pre_restore_prefix(storage_dir: Path = STORAGE_DIR) -> str:
    return f".{storage_dir.resolve().name}-pre-restore-"


def list_pre_restore_dirs(storage_dir: Path = STORAGE_DIR) -> list[dict[str, Any]]:
    storage_dir = storage_dir.resolve()
    prefix = pre_restore_prefix(storage_dir)
    results = []
    if not storage_dir.parent.is_dir():
        return results
    for entry in sorted(storage_dir.parent.iterdir()):
        if not entry.name.startswith(prefix) or entry.is_symlink() or not entry.is_dir():
            continue
        size = 0
        files = 0
        for path in entry.rglob("*"):
            if path.is_file() and not path.is_symlink():
                files += 1
                size += path.stat().st_size
        results.append({
            "name": entry.name,
            "modified_at": entry.stat().st_mtime,
            "file_count": files,
            "total_bytes": size,
        })
    return results


def delete_pre_restore_dir(name: str, storage_dir: Path = STORAGE_DIR) -> None:
    storage_dir = storage_dir.resolve()
    prefix = pre_restore_prefix(storage_dir)
    if (
        not name.startswith(prefix)
        or any(character in name for character in ("/", "\\", "\x00"))
        or name in (".", "..")
    ):
        raise ValueError("無效的還原前資料名稱")
    target = storage_dir.parent / name
    if target.is_symlink() or not target.is_dir() or target.resolve().parent != storage_dir.parent:
        raise ValueError("找不到還原前資料")
    shutil.rmtree(target)


def _keep_current_sensitive_files(storage_dir: Path, temporary_dir: Path, archive_files: Collection[str]) -> None:
    """備份不含帳號與憑證：沿用目前伺服器上的版本，避免還原後無法登入。

    必須持有帳號鎖：改帳號與後台儲存憑證都在同一個鎖內，複製到替換完成之間才不會漏掉別人剛寫入的內容。
    """
    for name in BACKUP_SENSITIVE_FILES:
        current = storage_dir / name
        if name not in archive_files and current.is_file() and not current.is_symlink():
            shutil.copy2(current, temporary_dir / name)
            os.chmod(temporary_dir / name, 0o600)
            _sync_file(temporary_dir / name)


@contextlib.contextmanager
def _accounts_locked(storage_dir: Path) -> Iterator[None]:
    """讀取目前的帳號到替換完成之間，不可有其他程序改帳號；取不到鎖就不還原。

    受保護資料夾還不存在時（在新主機上先還原、再啟動服務）沒有帳號鎖可用，改為擋住服務建立這個資料夾。
    """
    if not private_dir.exists():
        with account_lock.hold_creation():
            if not private_dir.exists():
                _require_unused_accounts(storage_dir / config.ACCOUNTS_FILE.name)
                yield
                return
    with account_lock.hold():
        yield


def _require_unused_accounts(accounts_file: Path) -> None:
    """帳號已由有鎖的版本使用過，卻找不到資料夾：多半是指令沒有帶上服務的 MFA_SECRETS_DIR，服務用的是另一個鎖。"""
    try:
        used = any(account.get("user_id") for account in auth.parse_accounts(accounts_file.read_bytes()))
    except FileNotFoundError:
        return
    except (OSError, auth.AccountsUnavailableError):
        used = True  # 無法判斷時不當成新主機
    if used:
        raise private_dir.PrivateDirError(
            "找不到受保護資料夾，但這台主機已經有帳號資料。請確認指令與服務使用相同的 MFA_SECRETS_DIR；"
            "資料夾確實已遺失時，先啟動一次服務讓它重新建立，停止服務後再還原"
        )


def _merge_accounts(current_file: Path, restored_file: Path) -> None:
    """還原舊備份不能關閉現在的 MFA，也不能讓以前的登入或設定授權碼重新生效。"""
    if private_dir.exists():
        mfa_accounts.delete_setup_code()
    if not restored_file.is_file():
        return
    try:
        restored = auth.parse_accounts(restored_file.read_bytes())
    except auth.AccountsUnavailableError:
        return  # 原樣放回，之後載入時會拒絕登入並說明原因
    try:
        current = auth.parse_accounts(current_file.read_bytes())
    except (OSError, auth.AccountsUnavailableError):
        current = []  # 目前的帳號檔遺失或損壞，正是需要還原的情況
    atomic_write_json(restored_file, auth.merge_restored_accounts(current, restored))


def _check_restored_settings(directory: Path, refuse: bool) -> None:
    """備份裡的系統參數不能採用時，後台還原在替換之前就拒絕：替換後服務只能停在維護模式。

    指令列還原仍可執行（可能是唯一的一份備份）；下次啟動時沿用這台主機上次確認過的設定。
    """
    problem = RuntimeSettings(config.SYSTEM_SETTING_SPECS, directory / config.SYSTEM_SETTINGS_FILE.name).problem_text()
    if problem and refuse:
        raise ValueError(f"備份裡的{problem}，沒有還原。需要這份備份時，請停止服務後用指令列還原")
    if problem:
        logger.warning("⚠ 備份裡的%s。啟動服務後會沿用這台主機上次確認過的設定；%s", problem, REPAIR_HINT)


def _forget_verified_settings(archive_files: Collection[str]) -> None:
    """備份裡沒有系統參數設定檔：之後找不到它是正常的，不可當成遺失。"""
    if config.SYSTEM_SETTINGS_FILE.name in archive_files:
        return
    try:
        settings_record.clear()
    except (OSError, private_dir.PrivateDirError) as exc:
        logger.warning("⚠ 上次確認過的系統參數無法清除，啟動後可能仍沿用它們：%s", exc)


def _restore_archive(
    archive_path: Path, storage_dir: Path, end_event_mode: Callable[[], None], refuse_invalid_settings: bool = False,
    notices: list[str] | None = None,
) -> Path | None:
    storage_dir.parent.mkdir(parents=True, exist_ok=True)
    if problem := restore_location_problem(storage_dir):
        raise ValueError(problem)
    temporary_dir = Path(tempfile.mkdtemp(dir=_make_work_dir(storage_dir)))
    previous_dir = storage_dir.parent / (
        f".{storage_dir.name}-pre-restore-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    )
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            members, manifest, archive_files = _validate_archive(archive)
            expected_files = manifest["files"]
            total_size = sum(members[name].file_size for name in archive_files)
            if problem := space_problem(storage_dir.parent, total_size + _RESTORE_SPACE_MARGIN_BYTES, "無法安全還原"):
                raise ValueError(problem)

            for name in sorted(archive_files):
                record = expected_files[name]
                info = members[name]
                destination = temporary_dir.joinpath(*PurePosixPath(name).parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with archive.open(info, "r") as source, destination.open("xb") as output:
                    size = 0
                    while chunk := source.read(_CHUNK_SIZE):
                        size += len(chunk)
                        if size > record["size"]:
                            # 實際內容比清單宣告的大（例如壓縮炸彈）：立即中止，不再寫入
                            raise ValueError(f"備份檔案大小不符: {name}")
                        output.write(chunk)
                        digest.update(chunk)
                os.chmod(destination, 0o600)
                if size != record["size"] or digest.hexdigest() != record["sha256"]:
                    raise ValueError(f"備份檔案驗證失敗: {name}")

        _check_restored_settings(temporary_dir, refuse_invalid_settings)
        merge_pickup_access = pickup_access.prepare_restore(storage_dir, temporary_dir, expected_files)
        _sync_tree(temporary_dir)
        swapped = False
        try:
            with _accounts_locked(storage_dir):
                if manifest.get("includes_sensitive") is False:
                    _keep_current_sensitive_files(storage_dir, temporary_dir, archive_files)
                _merge_accounts(storage_dir / config.ACCOUNTS_FILE.name, temporary_dir / config.ACCOUNTS_FILE.name)
                found = merge_pickup_access()
                if notices is not None:
                    notices += found
                end_event_mode()
                old_moved = _swap_with_journal(storage_dir, temporary_dir, previous_dir)
                swapped = True
                _forget_verified_settings(archive_files)
        except InterruptedRestoreError:
            raise
        except Exception as exc:
            if swapped:  # 例如鎖無法釋放：不可當成沒有還原，服務的記憶體裡還是舊資料
                raise InterruptedRestoreError(f"資料已經還原，但收尾時發生錯誤（{exc}）") from exc
            if not isinstance(exc, (private_dir.PrivateDirError, account_lock.AccountLockError)):
                raise
            raise ValueError(f"無法安全更新受保護的資料，沒有還原：{exc}") from exc
        return previous_dir if old_moved else None
    finally:
        # 沒有退回成功時保留：下次啟動要靠它判斷替換到哪一步
        if not storage_lock.restore_unfinished(storage_dir):
            _discard(temporary_dir)


def load_key_file(path: Path) -> bytes:
    from app.backup_keys import parse_key_file

    try:
        content = Path(path).read_bytes()
    except OSError as exc:
        raise BackupKeyError(f"無法讀取金鑰檔: {exc}") from exc
    return parse_key_file(content)[0]


def default_key_path(destination: Path) -> Path:
    return Path(destination).with_suffix(BACKUP_KEY_FILE_EXTENSION)


@contextlib.contextmanager
def _offline(role: str, service_stopped: bool, action: str) -> Iterator[None]:
    """指令列備份與還原：在寫入任何檔案之前取得 storage 使用權，服務或其他指令正在使用時拒絕。"""
    storage_lock.require_known_service(STORAGE_DIR, service_stopped, action)
    with storage_lock.hold(STORAGE_DIR, role):
        yield


def _restore_from_cli(archive: Path, key_file: Optional[Path], service_stopped: bool, notices: list[str]) -> Path | None:
    """後台還原由服務執行，不經過這裡。"""
    _refuse_reserved(STORAGE_DIR, archive, key_file)  # 要在清除上次的暫存之前
    key = load_key_file(key_file) if key_file else None
    with _offline(storage_lock.RESTORE, service_stopped, "還原"):
        if notice := recover_interrupted_restore(STORAGE_DIR):
            print(notice)
        return restore_backup(archive, STORAGE_DIR, encryption_key=key, notices=notices)


def _create_from_cli(
    destination: Path, *, encrypt: bool, key_out: Optional[Path], include_sensitive: bool, service_stopped: bool,
    overwrite: bool = False,
) -> tuple[Path, Optional[Path]]:
    """離線建立備份，回傳 (備份檔, 金鑰檔)。後台備份在服務裡執行，不經過這裡。"""
    if encrypt and overwrite:
        raise ValueError("加密備份每次都有新的金鑰，不能使用 --overwrite；請指定新的檔名")
    checked = _check_outputs(destination, encrypt, key_out, overwrite)
    with _offline(storage_lock.BACKUP, service_stopped, "建立備份"):
        # 等待使用權時可能改變：另一個備份剛寫好同名的檔案，或資料夾被換成連結
        if _check_outputs(destination, encrypt, key_out, overwrite) != checked:
            raise ValueError(f"{destination} 的位置在等待時改變了，沒有建立備份")
        destination, key_path = checked
        if storage_lock.restore_unfinished(STORAGE_DIR):
            raise ValueError("上次還原還沒有處理完，storage 可能不完整，所以沒有建立備份。請先啟動一次服務，讓它回到完整的資料")
        with account_lock.hold_if_usable():  # 伺服器指令也會寫入 storage
            if key_path is None:
                return create_backup(
                    destination, STORAGE_DIR, include_sensitive=include_sensitive, offline=True, overwrite=overwrite,
                ), None
            return _create_with_new_key(destination, key_path, include_sensitive), key_path


def _check_outputs(
    destination: Path, encrypt: bool, key_out: Optional[Path], overwrite: bool,
) -> tuple[Path, Optional[Path]]:
    """回傳備份與金鑰的實際位置；不能使用時拋出 ValueError。只檢查，不寫入。"""
    storage_dir = STORAGE_DIR.resolve()

    def checked(path: Path) -> Path:
        return backup_outputs.resolve(Path(path), storage_dir, _work_dir(storage_dir), pre_restore_prefix(storage_dir))

    destination = checked(destination)
    key_path = checked(key_out or default_key_path(destination)) if encrypt else None
    if key_path is not None and backup_outputs.same_place(destination, key_path):
        raise ValueError("金鑰檔不可與備份檔同一路徑")
    for path in (destination, key_path):
        if path is not None and os.path.lexists(path) and not (overwrite and path == destination):
            raise ValueError(f"{path} 已經存在，不會覆蓋" + ("" if encrypt else "；要重複使用同一個檔名，請加上 --overwrite"))
    return destination, key_path


def _create_with_new_key(destination: Path, key_path: Path, include_sensitive: bool) -> Path:
    from app.backup_keys import build_key_file, save_new_key_file

    key = new_backup_key()
    # 先寫金鑰檔（拒絕覆蓋），避免產生無法還原的備份
    save_new_key_file(key_path, build_key_file(key, backup_file=destination.name))
    saved = os.lstat(key_path)
    try:
        return create_backup(destination, STORAGE_DIR, encryption_key=key, include_sensitive=include_sensitive, offline=True)
    except BaseException:  # 沒有完成時 create_backup 不留下備份檔；只刪除自己寫的金鑰
        backup_outputs.remove_own(key_path, saved)
        raise


def _stop_cleanly_on_sigterm() -> None:
    """排程逾時或 kill 時照樣刪除寫到一半的備份（未加密時是照片原檔）與金鑰；預設會直接結束，什麼都不清。"""
    def stop(*_args: Any) -> None:
        raise SystemExit(128 + signal.SIGTERM)

    signal.signal(signal.SIGTERM, stop)


def main() -> int:
    parser = argparse.ArgumentParser(description="安全備份或還原拍貼機 storage 資料")
    subparsers = parser.add_subparsers(dest="command", required=True)
    create_parser = subparsers.add_parser("create", help="建立備份（必須先停止服務；服務執行中請改用後台）")
    create_parser.add_argument("destination", type=Path, help="備份輸出路徑（必須在 storage 外）")
    create_parser.add_argument(
        "--encrypt", action="store_true",
        help="以這份備份專屬的新金鑰加密（AES-256-GCM），金鑰另存為 .pbkey 金鑰檔",
    )
    create_parser.add_argument(
        "--key-out", type=Path, default=None,
        help="金鑰檔輸出路徑（預設為備份檔同名的 .pbkey）；請與備份檔分開保存",
    )
    create_parser.add_argument(
        "--overwrite", action="store_true",
        help="可以取代同名的未加密備份（先完整驗證，新的寫完才取代）；加密備份、金鑰與其他檔案一律不取代",
    )
    create_parser.add_argument(
        "--exclude-sensitive", action="store_true",
        help="不包含帳號密碼雜湊、LINE 憑證、ngrok 設定（含 Traffic Policy）與 Cloudflare Tunnel Token",
    )
    restore_parser = subparsers.add_parser("restore", help="還原備份（自動辨識加密備份）")
    restore_parser.add_argument("archive", type=Path, help="備份 ZIP 或 .pbbak 加密備份")
    restore_parser.add_argument("--key", type=Path, default=None, help="加密備份的 .pbkey 金鑰檔")
    for command in (create_parser, restore_parser):
        command.add_argument(
            "--service-stopped", action="store_true",
            help="這份資料只由舊版服務使用過時需要：表示已經自行確認舊版服務停止",
        )
    args = parser.parse_args()

    try:
        if args.command == "create":
            _stop_cleanly_on_sigterm()
            result, key_path = _create_from_cli(
                args.destination, encrypt=args.encrypt, key_out=args.key_out,
                include_sensitive=not args.exclude_sensitive, service_stopped=args.service_stopped,
                overwrite=args.overwrite,
            )
            print(f"備份完成: {result}")
            if key_path is not None:
                print(f"金鑰檔: {key_path}（請與備份檔分開保存，遺失就無法還原這份備份）")
        else:
            notices: list[str] = []
            previous = _restore_from_cli(args.archive, args.key, args.service_stopped, notices)
            print("還原完成。")
            for notice in notices:
                print(f"注意：{notice}")
            if previous:
                print(f"原 storage 已保留於: {previous}")
                print("確認服務正常後，請自行安全移除這份舊資料。")
    except (OSError, ValueError, zipfile.BadZipFile, storage_lock.StorageLockError, InterruptedRestoreError,
            private_dir.PrivateDirError, account_lock.AccountLockError) as exc:
        parser.exit(1, f"錯誤: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
