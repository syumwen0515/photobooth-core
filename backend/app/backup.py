import argparse
import hashlib
import json
import os
import secrets
import shutil
import stat
import tempfile
import zipfile
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from app.config import STORAGE_DIR

_MANIFEST_PATH = ".photobooth-backup/manifest.json"
_FORMAT_VERSION = 1
_CHUNK_SIZE = 1024 * 1024
_MAX_MANIFEST_BYTES = 4 * 1024 * 1024
_RESTORE_SPACE_MARGIN_BYTES = 64 * 1024 * 1024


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


def create_backup(destination: Path, storage_dir: Path = STORAGE_DIR) -> Path:
    storage_dir = storage_dir.resolve()
    destination = destination.resolve()
    if not storage_dir.is_dir():
        raise ValueError("找不到 storage 資料目錄")
    if _is_within(destination, storage_dir):
        raise ValueError("備份檔必須儲存在 storage 目錄之外")

    paths = list(storage_dir.rglob("*"))
    if any(path.is_symlink() for path in paths):
        raise ValueError("storage 含有 symbolic link，請先檢查後再備份")
    files = sorted(
        path for path in paths
        if path.is_file()
        and "thumbs" not in path.relative_to(storage_dir).parts
        and path.relative_to(storage_dir).as_posix() != _MANIFEST_PATH
        and path.suffix != ".tmp"
    )
    manifest: dict[str, Any] = {
        "format_version": _FORMAT_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "files": {
            path.relative_to(storage_dir).as_posix(): {
                "size": path.stat().st_size,
                "sha256": _sha256_file(path),
            }
            for path in files
        },
    }
    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    if len(manifest_bytes) > _MAX_MANIFEST_BYTES:
        raise ValueError("備份驗證清單過大")
    for path in files:
        _validate_member(zipfile.ZipInfo(path.relative_to(storage_dir).as_posix()))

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
        with zipfile.ZipFile(temporary_path, "w", compression=zipfile.ZIP_STORED) as archive:
            for path in files:
                archive.write(path, path.relative_to(storage_dir).as_posix())
            archive.writestr(
                _MANIFEST_PATH,
                manifest_bytes,
            )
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


def restore_backup(archive_path: Path, storage_dir: Path = STORAGE_DIR) -> Path | None:
    storage_dir = storage_dir.resolve()
    archive_path = archive_path.resolve()
    if _is_within(archive_path, storage_dir):
        raise ValueError("備份檔必須位於 storage 目錄之外")
    if not archive_path.is_file():
        raise ValueError("找不到備份檔")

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


def main() -> int:
    parser = argparse.ArgumentParser(description="安全備份或還原拍貼機 storage 資料")
    subparsers = parser.add_subparsers(dest="command", required=True)
    create_parser = subparsers.add_parser("create", help="建立備份")
    create_parser.add_argument("destination", type=Path, help="備份 ZIP 輸出路徑（必須在 storage 外）")
    restore_parser = subparsers.add_parser("restore", help="還原備份")
    restore_parser.add_argument("archive", type=Path, help="已驗證的備份 ZIP")
    args = parser.parse_args()

    try:
        if args.command == "create":
            result = create_backup(args.destination)
            print(f"備份完成: {result}")
        else:
            previous = restore_backup(args.archive)
            print("還原完成。")
            if previous:
                print(f"原 storage 已保留於: {previous}")
                print("確認服務正常後，請自行安全移除這份舊資料。")
    except (OSError, ValueError, zipfile.BadZipFile) as exc:
        parser.exit(1, f"錯誤: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
