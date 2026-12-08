import argparse
import hashlib
import json
import os
import secrets
import shutil
import stat
import sys
import tempfile
import time
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Callable, Optional

from app.backup_crypto import (
    BackupKeyError,
    EncryptingWriter,
    decrypt_file,
    generate_key,
    is_encrypted_file,
    parse_key,
)
from app.config import BACKUP_ENCRYPTION_KEY, BACKUP_SENSITIVE_FILES, STORAGE_DIR

_MANIFEST_PATH = ".photobooth-backup/manifest.json"
_FORMAT_VERSION = 1
_CHUNK_SIZE = 1024 * 1024
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024
_RESTORE_SPACE_MARGIN_BYTES = 64 * 1024 * 1024
_ZIP64_THRESHOLD_BYTES = 1024 * 1024 * 1024


def _is_within(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


ProgressCallback = Callable[[int, int], None]


def collect_backup_files(storage_dir: Path = STORAGE_DIR, include_sensitive: bool = True) -> tuple[list[Path], list[str]]:
    """列出要備份的檔案，回傳 (檔案清單, 因不含敏感資料而排除的相對路徑)。"""
    storage_dir = storage_dir.resolve()
    if not storage_dir.is_dir():
        raise ValueError("找不到 storage 資料目錄")
    paths = list(storage_dir.rglob("*"))
    if any(path.is_symlink() for path in paths):
        raise ValueError("storage 含有 symbolic link，請先檢查後再備份")
    files = []
    excluded = []
    for path in sorted(paths):
        if not path.is_file():
            continue
        relative = path.relative_to(storage_dir)
        name = relative.as_posix()
        if "thumbs" in relative.parts or name == _MANIFEST_PATH or path.suffix == ".tmp":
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


def _write_archive(
    sink: BinaryIO,
    storage_dir: Path,
    files: list[Path],
    excluded: list[str],
    include_sensitive: bool,
    progress: Optional[ProgressCallback] = None,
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
                continue  # 備份期間被刪除的照片直接略過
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
        manifest: dict[str, Any] = {
            "format_version": _FORMAT_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "includes_sensitive": include_sensitive,
            "excluded_sensitive": excluded,
            "files": records,
        }
        manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
        if len(manifest_bytes) > _MAX_MANIFEST_BYTES:
            raise ValueError("備份驗證清單過大")
        archive.writestr(_MANIFEST_PATH, manifest_bytes)
    return manifest


def create_backup(
    destination: Path,
    storage_dir: Path = STORAGE_DIR,
    *,
    encryption_key: Optional[bytes] = None,
    include_sensitive: bool = True,
    progress: Optional[ProgressCallback] = None,
) -> Path:
    """建立備份。提供 encryption_key 時輸出 AES-256-GCM 串流加密檔，明文不落盤。"""
    storage_dir = storage_dir.resolve()
    destination = destination.resolve()
    if not storage_dir.is_dir():
        raise ValueError("找不到 storage 資料目錄")
    if _is_within(destination, storage_dir):
        raise ValueError("備份檔必須儲存在 storage 目錄之外")
    files, excluded = collect_backup_files(storage_dir, include_sensitive)

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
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
                _write_archive(temporary_file, storage_dir, files, excluded, include_sensitive, progress)
            else:
                with EncryptingWriter(temporary_file, encryption_key) as writer:
                    _write_archive(writer, storage_dir, files, excluded, include_sensitive, progress)
            temporary_file.flush()
            os.fsync(temporary_file.fileno())
        os.replace(temporary_path, destination)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return destination


def _validate_member(info: zipfile.ZipInfo) -> PurePosixPath:
    name = info.filename
    path = PurePosixPath(name)
    raw_parts = name.split("/")
    mode = info.external_attr >> 16
    if (
        info.is_dir()
        or not name
        or "\\" in name
        or "\x00" in name
        or ":" in name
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
) -> Path | None:
    """驗證並還原備份；加密備份會先完整解密驗證，任何修改都會在替換 storage 前被拒絕。"""
    storage_dir = storage_dir.resolve()
    archive_path = archive_path.resolve()
    if _is_within(archive_path, storage_dir):
        raise ValueError("備份檔必須位於 storage 目錄之外")
    if not archive_path.is_file():
        raise ValueError("找不到備份檔")
    if not is_encrypted_file(archive_path):
        return _restore_archive(archive_path, storage_dir)
    if encryption_key is None:
        raise BackupKeyError("這是加密備份，需要設定 BACKUP_ENCRYPTION_KEY 才能還原")

    storage_dir.parent.mkdir(parents=True, exist_ok=True)
    encrypted_size = archive_path.stat().st_size
    # 解密後的 ZIP 與解壓後的檔案同時存在，需要約兩倍空間
    if shutil.disk_usage(storage_dir.parent).free < encrypted_size * 2 + _RESTORE_SPACE_MARGIN_BYTES:
        raise ValueError("磁碟空間不足，無法安全還原")
    decrypted = storage_dir.parent / f".{storage_dir.name}-restore-{secrets.token_hex(8)}.zip"
    try:
        decrypt_file(archive_path, decrypted, encryption_key)
        return _restore_archive(decrypted, storage_dir)
    finally:
        decrypted.unlink(missing_ok=True)


def _restore_archive(archive_path: Path, storage_dir: Path) -> Path | None:
    storage_dir.parent.mkdir(parents=True, exist_ok=True)
    temporary_dir = Path(tempfile.mkdtemp(prefix=f".{storage_dir.name}-restore-", dir=storage_dir.parent))
    previous_dir = storage_dir.parent / (
        f".{storage_dir.name}-pre-restore-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(4)}"
    )
    old_moved = False
    try:
        with zipfile.ZipFile(archive_path, "r") as archive:
            infos = archive.infolist()
            members = {}
            for info in infos:
                path = _validate_member(info)
                if info.filename in members:
                    raise ValueError(f"備份包含重複檔案: {info.filename}")
                members[info.filename] = info
            manifest = _read_manifest(archive)
            expected_files = manifest["files"]
            archive_files = set(members) - {_MANIFEST_PATH}
            if archive_files != set(expected_files):
                raise ValueError("備份檔案清單與驗證清單不符")
            total_size = sum(members[name].file_size for name in archive_files)
            if shutil.disk_usage(storage_dir.parent).free < total_size + _RESTORE_SPACE_MARGIN_BYTES:
                raise ValueError("磁碟空間不足，無法安全還原")

            for name in sorted(archive_files):
                record = expected_files[name]
                info = members[name]
                if (
                    not isinstance(record, dict)
                    or not isinstance(record.get("size"), int)
                    or record["size"] != info.file_size
                    or not isinstance(record.get("sha256"), str)
                ):
                    raise ValueError(f"備份檔案中繼資料錯誤: {name}")
                destination = temporary_dir.joinpath(*PurePosixPath(name).parts)
                destination.parent.mkdir(parents=True, exist_ok=True)
                digest = hashlib.sha256()
                with archive.open(info, "r") as source, destination.open("xb") as output:
                    size = 0
                    while chunk := source.read(_CHUNK_SIZE):
                        output.write(chunk)
                        digest.update(chunk)
                        size += len(chunk)
                os.chmod(destination, 0o600)
                if size != record["size"] or digest.hexdigest() != record["sha256"]:
                    raise ValueError(f"備份檔案驗證失敗: {name}")

        if manifest.get("includes_sensitive") is False:
            # 備份不含帳號與憑證：沿用目前伺服器上的版本，避免還原後無法登入
            for name in BACKUP_SENSITIVE_FILES:
                if name in archive_files:
                    continue
                current = storage_dir / name
                if current.is_file() and not current.is_symlink():
                    shutil.copy2(current, temporary_dir / name)
                    os.chmod(temporary_dir / name, 0o600)

        if storage_dir.exists():
            os.replace(storage_dir, previous_dir)
            old_moved = True
        try:
            os.replace(temporary_dir, storage_dir)
        except Exception:
            if old_moved:
                os.replace(previous_dir, storage_dir)
                old_moved = False
            raise
        return previous_dir if old_moved else None
    finally:
        if temporary_dir.exists():
            shutil.rmtree(temporary_dir)


def load_configured_key(required: bool = False) -> Optional[bytes]:
    if not BACKUP_ENCRYPTION_KEY:
        if required:
            raise BackupKeyError("尚未設定 BACKUP_ENCRYPTION_KEY")
        return None
    return parse_key(BACKUP_ENCRYPTION_KEY)


def main() -> int:
    parser = argparse.ArgumentParser(description="安全備份或還原拍貼機 storage 資料")
    subparsers = parser.add_subparsers(dest="command", required=True)
    create_parser = subparsers.add_parser("create", help="建立備份")
    create_parser.add_argument("destination", type=Path, help="備份輸出路徑（必須在 storage 外）")
    create_parser.add_argument(
        "--encrypt", action="store_true",
        help="以 BACKUP_ENCRYPTION_KEY 加密（AES-256-GCM），任何修改都會使還原失敗",
    )
    create_parser.add_argument(
        "--exclude-sensitive", action="store_true",
        help="不包含帳號密碼雜湊、LINE 憑證與 ngrok 設定",
    )
    restore_parser = subparsers.add_parser("restore", help="還原備份（自動辨識加密備份）")
    restore_parser.add_argument("archive", type=Path, help="備份 ZIP 或 .pbbak 加密備份")
    subparsers.add_parser("keygen", help="產生新的 BACKUP_ENCRYPTION_KEY")
    args = parser.parse_args()

    try:
        if args.command == "keygen":
            print(generate_key())
            print("請將上面這把金鑰設定為環境變數 BACKUP_ENCRYPTION_KEY，並另外安全保存。", file=sys.stderr)
            print("遺失金鑰就無法還原任何加密備份；搬到新伺服器時也必須設定同一把金鑰。", file=sys.stderr)
        elif args.command == "create":
            key = load_configured_key(required=True) if args.encrypt else None
            result = create_backup(
                args.destination, encryption_key=key, include_sensitive=not args.exclude_sensitive,
            )
            print(f"備份完成: {result}")
        else:
            previous = restore_backup(args.archive, encryption_key=load_configured_key())
            print("還原完成。")
            if previous:
                print(f"原 storage 已保留於: {previous}")
                print("確認服務正常後，請自行安全移除這份舊資料。")
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"錯誤: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
