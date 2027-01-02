"""取件授權測試共用：獨立的 storage 與受保護資料夾、模擬重新啟動，以及在每一個寫入點中斷。"""
import io
import json
import os
import secrets
import shutil
import time
from pathlib import Path

import pytest
from PIL import Image

from app import config, master_key, persistence, photo_library, pickup_access, pickup_arrivals, pickup_clock, pickup_codes, pickup_data, pickup_records, pickup_sessions, private_dir
from app import site_settings

LOCATE = pickup_access.locate  # conftest 會換成替舊測試補授權的版本；這裡要直接測正式的判斷
T0 = 1_700_000_000_000


def _smallest_photo() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (8, 8)).save(buffer, "JPEG")
    return buffer.getvalue()


_PHOTO = _smallest_photo()


def photo_of(content: bytes) -> bytes:
    """可以完整讀取、內容各不相同的照片：啟動時只有完整的照片會發出取件碼。"""
    return _PHOTO + content


def name_of(index: int, label: str = "p") -> str:
    return f"{T0 + index:013d}_{label}{index}.jpg"


UNLIMITED = {"until": None}  # admin 明確選擇不限期限


def open_shown(names=None, terms=UNLIMITED) -> int:
    """admin 依畫面上目前看到的開放：names 是單張卡片，省略代表全部。terms 只套用在畫面要求指定期限的照片。"""
    return pickup_access.open_held(names, pickup_access.photo_state(names[0])["pickup_token"] if names else pickup_access.status()["open_token"], terms)


class Crash(BaseException):
    """程序在這裡被結束：正式程式的 except Exception 都接不到。"""


class Shop:
    """一台主機。restart() 之後，正式程式只剩磁碟上的檔案可以依據。"""

    def __init__(self, root: Path) -> None:
        self.root = root

    @property
    def private(self) -> Path:
        return config.MFA_SECRETS_DIR

    def photo(self, name: str, content: bytes = b"") -> str:
        (config.INCOMING_DIR / name).write_bytes(content or photo_of(name.encode()))
        return name

    def upgrade_from(self, codes: dict) -> None:
        """舊版留下的資料：只有照片與 photo_codes.json。"""
        for name in codes:
            self.photo(name)
        config.PHOTO_CODES_FILE.write_text(json.dumps(codes), encoding="utf-8")

    def confirm_upgrade(self) -> int:
        return pickup_access.confirm_upgrade(pickup_access.status()["upgrade"]["token"], UNLIMITED)

    def upgraded_from(self, codes: dict) -> None:
        """從舊版升級，admin 也已經確認是第一次升級。"""
        self.upgrade_from(codes)
        self.restart()
        self.confirm_upgrade()

    def forget_memory(self) -> None:
        pickup_access._data = pickup_data.Data()
        pickup_access._guard, pickup_access._ledger = None, pickup_records.Ledger.new(complete=False)
        pickup_access._checked_at.clear()
        pickup_arrivals._waiting.clear()
        pickup_clock._base = pickup_clock._saved = pickup_clock._saved_at = None
        pickup_access._problem, pickup_access._unsaved, pickup_access._private_dir_lost = None, False, False
        pickup_codes.code_by_file, pickup_codes.code_to_file = {}, {}

    def restart(self) -> None:
        """和 lifecycle 的順序相同。"""
        self.forget_memory()
        pickup_access.before_private_dir()
        master_key.prepare()
        pickup_codes.load_photo_codes()
        photo_library.take_in_existing()

    def take(self, name: str, content: bytes = b"") -> str:
        """收到一張照片，回傳取件碼。"""
        self.photo(name, content)
        return pickup_codes.issue_code(name).code

    def usable(self, code: str) -> bool:
        path = pickup_access.locate(code)
        assert (path is not None) == (code in {c for c, _ in _usable_with_file()})
        return path is not None

    def codes_file(self) -> dict:
        return json.loads(config.PHOTO_CODES_FILE.read_text(encoding="utf-8")) if config.PHOTO_CODES_FILE.exists() else {}

    def access(self) -> dict:
        return json.loads(config.PICKUP_ACCESS_FILE.read_text(encoding="utf-8"))

    def record(self, name: str) -> dict:
        photo_id, grant_id = pickup_access._data.current(name)
        return {"photo_id": photo_id, "grant_id": grant_id, "photo": pickup_access._data.photos[photo_id],
                **pickup_access._data.grants[grant_id]}

    def state(self) -> dict:
        """重複復原時應該完全相同的內容。"""
        data = pickup_access._data
        return {
            "photos": data.photos, "grants": data.grants, "intake": data.intake, "store": data.store_id,
            "ledger": pickup_access._ledger.entries, "complete": pickup_access.history_complete(),
            "codes": pickup_codes.code_by_file,
        }

    def overwrite(self, name: str, content: bytes) -> None:
        """外部程式直接覆蓋檔案；修改時間一定不同。"""
        path = config.INCOMING_DIR / name
        before = path.stat().st_mtime_ns
        path.write_bytes(content)
        os.utime(path, ns=(before + 5_000_000_000, before + 5_000_000_000))

    def swap_quietly(self, name: str, content: bytes) -> None:
        """換成大小與修改時間都相同的另一個檔案：只有檔案系統的改變時間看得出來。"""
        path = config.INCOMING_DIR / name
        before = path.stat()
        assert len(content) == before.st_size
        time.sleep(0.03)  # 檔案系統的改變時間有刻度
        path.write_bytes(content)
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        assert (path.stat().st_size, path.stat().st_mtime_ns) == (before.st_size, before.st_mtime_ns)

    def check(self) -> bool:
        return pickup_access.check_photos(lambda: False)

    def set_session(self, session_id: str, until: int) -> None:
        """限時場次的資料模型（建立場次的功能在之後的 PR）：直接寫進目前的資料。"""
        data = pickup_access._data.copy()
        data.sessions[session_id] = {"until": until, "version": 1}
        data.intake = {"session_id": session_id, "until": until}
        data.restrictions += 1
        pickup_access._write_access(data)
        pickup_access._write_guard(data)
        pickup_access._data = data


def _usable_with_file():
    for name, code in pickup_access._data.usable():
        photo = pickup_access._data.photos[pickup_access._data.by_file[name]]
        info = pickup_access._file_info(name)
        if info and (photo["size"], photo["mtime_ns"], photo["changed_ns"]) == info:
            yield code, name


@pytest.fixture
def shop(tmp_path, monkeypatch):
    storage, old_root = tmp_path / "storage", config.STORAGE_DIR
    for name, value in vars(config).copy().items():
        if name.isupper() and isinstance(value, Path) and value.is_relative_to(old_root):
            monkeypatch.setattr(config, name, storage / value.relative_to(old_root))
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "private")
    monkeypatch.setattr(config, "PICKUP_CHECK_PAUSE_SECONDS", 0)
    for folder in (storage, config.INCOMING_DIR, config.THUMB_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(pickup_access, "locate", LOCATE)
    monkeypatch.setattr(pickup_access, "_change_time", True)  # 服務啟動時檢查一次的結果
    monkeypatch.setattr(pickup_codes, "code_by_file", {})
    monkeypatch.setattr(pickup_codes, "code_to_file", {})
    site_settings.clear_cache()
    shop = Shop(tmp_path)
    shop.forget_memory()
    yield shop
    shop.forget_memory()
    site_settings.clear_cache()


class HostTime:
    """主機時間與不受校時影響的計時器，各自可以改變。"""

    def __init__(self, monkeypatch) -> None:
        self.wall, self.timer = float(int(time.time())), 5_000.0
        monkeypatch.setattr(time, "time", lambda: self.wall)
        monkeypatch.setattr(pickup_clock, "_timer", lambda: self.timer)

    def go(self, seconds: float, check: bool = True) -> None:
        """時間正常經過；check：背景檢查也執行過。"""
        self.wall += seconds
        self.timer += seconds
        if check:
            pickup_access.check_expiry()

    def adjust(self, seconds: float) -> None:
        """只有主機時間改變：校時、手動調整，或計時器沒有計入的睡眠。"""
        self.wall += seconds

    def boot(self, shop: Shop, off: float = 0, error: float = 0) -> None:
        """關機 off 秒後重新開機，主機時間差 error 秒；計時器從頭開始。"""
        self.wall += off + error
        self.timer = 30.0
        shop.restart()


@pytest.fixture
def host_time(shop, monkeypatch):
    return HostTime(monkeypatch)


HOUR = 3600


def open_session(name="上半場", hours: float = 2, grace: int = 1, request=None) -> str:
    """admin 依目前畫面建立限時場次，回傳場次識別碼。"""
    pickup_sessions.create(name, int(time.time() + hours * HOUR), grace * HOUR, request or secrets.token_hex(16),
                           pickup_access.intake_version(), pickup_sessions.EVERY_TIME)
    return pickup_access._data.intake["session_id"]


def session(session_id: str) -> dict:
    return pickup_access._data.sessions[session_id]


def change_session(session_id: str, hours: float, grace: int = 1, expire=False, allowed=pickup_sessions.EVERY_TIME) -> int:
    """結束時間改為從現在起 hours 小時。expire：看過會立刻過期的照片並確認。"""
    args = (session_id, session(session_id)["version"], int(time.time() + hours * HOUR), grace * HOUR)
    try:
        return pickup_sessions.change(*args, None, allowed)
    except pickup_sessions.WouldExpireError as exc:
        if not expire:
            raise
        return pickup_sessions.change(*args, exc.token, allowed)


def write_access(content: dict, *, sealed: bool = True) -> None:
    """直接改寫授權檔。sealed：連檢查碼一起更新，像是由程式寫入的；否則是磁碟上的內容自己變了。"""
    content = {name: value for name, value in content.items() if name != "sha256" or not sealed}
    text = json.dumps(content)
    config.PICKUP_ACCESS_FILE.write_text(pickup_data.seal(text) if sealed else text, encoding="utf-8")


def seen(*names: str) -> dict:
    return {name: pickup_access.photo_state(name)["pickup_version"] for name in names}


def move(session_id: str, *names: str, allowed=pickup_sessions.EVERY_TIME) -> int:
    return pickup_sessions.move(seen(*names), session_id, session(session_id)["version"], allowed)


class Snapshot:
    """還原到操作之前的磁碟內容，讓每一個中斷點都從同樣的狀態開始。"""

    def __init__(self, shop: Shop) -> None:
        self.shop, self.saved = shop, shop.root / "saved"
        for name in ("storage", "private"):
            if (shop.root / name).exists():
                shutil.copytree(shop.root / name, self.saved / name)

    def restore(self) -> None:
        shutil.rmtree(self.shop.root / "private", ignore_errors=True)
        self._restore_storage()
        if (self.saved / "private").exists():
            private_dir.ensure()  # Windows 的 copytree 不會帶著資料夾的權限，服務會拒絕使用
            shutil.copytree(self.saved / "private", self.shop.private, copy_function=shutil.copyfile, dirs_exist_ok=True)
            for path in self.shop.private.iterdir():
                path.chmod(0o600)

    def _restore_storage(self) -> None:
        """沒有改變的檔案不動：重新複製會更新改變時間，正式程式會當成照片被換過。"""
        old, now = self.saved / "storage", self.shop.root / "storage"
        for path in sorted(now.rglob("*"), reverse=True):
            source = old / path.relative_to(now)
            if path.is_file() and not (source.is_file() and source.stat().st_mtime_ns == path.stat().st_mtime_ns
                                       and source.read_bytes() == path.read_bytes()):
                path.unlink()
            elif path.is_dir() and not source.is_dir():
                path.rmdir()
        for source in sorted(old.rglob("*")):
            path = now / source.relative_to(old)
            if source.is_dir():
                path.mkdir(exist_ok=True)
            elif not path.exists():
                shutil.copy2(source, path)


class Writes:
    """攔截所有寫入磁碟的地方。stop_at=(第幾次, "before" 或 "after")：在那一次寫入之前或之後中斷。"""

    def __init__(self, monkeypatch, error=Crash) -> None:
        self.log, self.stop_at, self.error, self.broken = [], None, error, set()
        real_text, real_private, real_unlink = persistence.atomic_write_text, private_dir.replace_file, Path.unlink

        def text(path, content):
            self._step(Path(path).name, lambda: real_text(path, content))

        def private(name, content, label):
            self._step(name, lambda: real_private(name, content, label))

        def unlink(path, missing_ok=False):
            if path == config.PICKUP_ACCESS_FILE:
                return self._step(f"刪除 {path.name}", lambda: real_unlink(path, missing_ok=missing_ok))
            return real_unlink(path, missing_ok=missing_ok)

        monkeypatch.setattr(persistence, "atomic_write_text", text)
        monkeypatch.setattr(pickup_codes, "atomic_write_json", lambda path, value, indent=2, end="": text(path, json.dumps(value) + end))
        monkeypatch.setattr(private_dir, "replace_file", private)
        monkeypatch.setattr(Path, "unlink", unlink)

    def _step(self, name, write) -> None:
        self.log.append(name)
        if name in self.broken:
            raise private_dir.PrivateDirError(f"寫不進去 {name}") if name.startswith("pickup-") else OSError(28, "No space left on device")
        at = self.stop_at and self.stop_at[0] == len(self.log) and self.stop_at[1]
        if at == "before":
            raise self.error(name)
        write()
        if at == "after":
            raise self.error(name)

    def start(self, stop_at=None) -> None:
        self.log, self.stop_at = [], stop_at


@pytest.fixture
def writes(shop, monkeypatch):
    writes = Writes(monkeypatch)
    yield writes
    writes.start()  # 測試失敗時不要在收尾的寫入點又中斷一次
    writes.broken = set()
