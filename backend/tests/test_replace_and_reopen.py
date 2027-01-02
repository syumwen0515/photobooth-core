"""替換與讀取受保護檔案的可靠性（RISK-25、RISK-27）。

RISK-25：Windows 替換檔案時短暫被拒絕，只重試替換這一步，次數與等待都有上限，用完後照原本的方式失敗。
RISK-27：讀取的檔案在開啟後被刪除或取代，重新開啟並重新檢查；其他不安全的情況仍然立即拒絕。
"""
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from app import auth, config, persistence, pickup_access, pickup_codes, pickup_records, pickup_sessions, private_dir
from pickup_helpers import HOUR, change_session, host_time, name_of, open_session, seen, session, shop  # noqa: F401

POSIX = os.name == "posix"
NAME, LABEL = "record.json", "測試紀錄"
RETRIES, LIMIT = 4, 0.5  # 專案擁有者核定的上限，不從程式讀取


def denied(code=5) -> OSError:
    """和 Windows 的 os.replace 相同的錯誤；其他平台的 OSError 沒有 winerror，這裡補上。"""
    error = PermissionError(13, "Access is denied") if POSIX else OSError(13, "Access is denied", None, code)
    error.winerror = code
    return error


class Disk:
    """替換 names 裡的檔案時失敗 times 次（None 代表一直失敗），其他照常；等待只記錄，不真的等。"""

    def __init__(self, monkeypatch, windows=True) -> None:
        self.names, self.times, self.error = {NAME}, 0, denied
        self.tries, self.raised, self.waits, self.late, self.slow = [], [], [], 0.0, 0.0
        self.during_wait = lambda: None
        self._now, self._replace = 1000.0, os.replace
        monkeypatch.setattr(persistence, "WINDOWS", windows, raising=False)
        monkeypatch.setattr(persistence, "time", SimpleNamespace(sleep=self._sleep, monotonic=lambda: self._now), raising=False)
        monkeypatch.setattr(os, "replace", self._try)

    def fail(self, times, error=denied, names=None) -> None:
        self.names, self.times, self.error = set(names or self.names), times, error
        self.tries, self.raised, self.waits = [], [], []

    def _sleep(self, seconds) -> None:
        self.waits.append(seconds + self.late)
        self._now += seconds + self.late
        self.during_wait()

    def _try(self, source, target, **options) -> None:
        if (name := Path(target).name) in self.names:
            self.tries.append(name)
            self._now += self.slow
            if self.times is None or len(self.raised) < self.times:
                self.raised.append(self.error())
                raise self.raised[-1]
        self._replace(source, target, **options)


@pytest.fixture
def disk(monkeypatch):
    return Disk(monkeypatch)


class Target:
    """三個寫入入口，用同樣的方式寫入、讀取與檢查殘留檔。"""

    def __init__(self, kind, tmp_path) -> None:
        private_dir.ensure()
        self.kind, self.folder = kind, private_dir.path() if kind == "private" else tmp_path / "settings"
        self.folder.mkdir(exist_ok=True)
        self.path = self.folder / NAME
        self.write("old")
        self.files = set(self.folder.iterdir())

    def write(self, text) -> None:
        if self.kind == "private":
            private_dir.replace_file(NAME, text.encode(), LABEL)
        elif self.kind == "text":
            persistence.atomic_write_text(self.path, text)
        else:
            persistence.atomic_write_bytes(self.path, text.encode())

    def holds(self, text) -> bool:
        """內容正確，而且沒有留下暫存檔。"""
        return self.path.read_text() == text and set(self.folder.iterdir()) == self.files


@pytest.fixture(params=["private", "text", "bytes"])
def target(request, tmp_path):
    made = Target(request.param, tmp_path)
    yield made
    made.path.unlink(missing_ok=True)


# ── RISK-25：替換檔案 ──

@pytest.mark.parametrize("code", [5, 32])
@pytest.mark.parametrize("failures", [1, 2, 3, 4])
def test_replacing_succeeds_after_a_few_refusals(target, disk, caplog, code, failures):
    disk.fail(failures, lambda: denied(code))
    target.write("new")
    assert target.holds("new")
    assert len(disk.tries) == failures + 1 and len(disk.waits) == failures
    assert f"第 {failures} 次重試後成功" in caplog.text


@pytest.mark.parametrize("code", [5, 32])
def test_a_file_that_stays_locked_fails_as_before(target, disk, caplog, code):
    disk.fail(None, lambda: denied(code))
    with pytest.raises((OSError, private_dir.PrivateDirError)) as failed:
        target.write("secret-content")
    assert target.holds("old")
    assert len(disk.tries) == 1 + RETRIES and 0 < sum(disk.waits) <= LIMIT
    original = failed.value.__cause__ if target.kind == "private" else failed.value
    assert original is disk.raised[-1] and original.winerror == code
    if target.kind == "private":
        assert str(failed.value) == f"無法寫入{LABEL}（Access is denied）"
    assert "secret-content" not in caplog.text and str(target.folder) not in caplog.text and NAME not in caplog.text
    assert f"Windows 錯誤 {code}" in caplog.text


@pytest.mark.parametrize("error", [lambda: denied(112), lambda: denied(2), lambda: OSError(28, "No space left on device"), lambda: PermissionError(13, "denied")],
                         ids=["disk-full", "not-found", "no-code-28", "no-code-13"])
def test_other_errors_are_not_retried(target, disk, error):
    disk.fail(None, error)
    with pytest.raises((OSError, private_dir.PrivateDirError)):
        target.write("new")
    assert len(disk.tries) == 1 and disk.waits == [] and target.holds("old")


def test_an_error_that_changes_while_retrying_stops_at_once(target, disk):
    errors = iter([denied(32), denied(112)])
    disk.fail(None, lambda: next(errors))
    with pytest.raises((OSError, private_dir.PrivateDirError)):
        target.write("new")
    assert len(disk.tries) == 2 and len(disk.waits) == 1 and target.holds("old")


@pytest.mark.parametrize("code", [5, 32])
def test_other_platforms_never_retry(target, monkeypatch, code):
    disk = Disk(monkeypatch, windows=False)
    disk.fail(None, lambda: denied(code))
    with pytest.raises((OSError, private_dir.PrivateDirError)):
        target.write("new")
    assert len(disk.tries) == 1 and disk.waits == [] and target.holds("old")


def test_the_platform_is_detected():
    assert persistence.WINDOWS == (os.name == "nt")


def test_waiting_stays_within_the_limit_when_timers_are_late(target, disk):
    """Windows 的計時器每次可能晚約 16 ms；替換本身很慢時，提早停止重試。"""
    disk.fail(None)
    disk.late = 0.016
    with pytest.raises((OSError, private_dir.PrivateDirError)):
        target.write("new")
    assert len(disk.tries) == 1 + RETRIES and sum(disk.waits) <= LIMIT
    disk.fail(None)
    disk.late, disk.slow = 0.0, 0.3
    with pytest.raises((OSError, private_dir.PrivateDirError)):
        target.write("new")
    assert len(disk.tries) == 2 and sum(disk.waits) <= LIMIT


def test_the_account_file_keeps_its_own_retry(tmp_path, disk, monkeypatch):
    """帳號檔原本就會重試；兩層不能相乘，否則可能拿著帳號鎖等十幾秒。"""
    monkeypatch.setattr(auth, "_ACCOUNTS_FILE", tmp_path / NAME)
    monkeypatch.setattr(auth, "ACCOUNT_FILE_RETRIES", 3)
    monkeypatch.setattr(auth, "ACCOUNT_FILE_RETRY_SECONDS", 0)
    disk.fail(None)
    with pytest.raises(PermissionError):
        auth._save_accounts([{"username": "someone"}])
    assert len(disk.tries) == 3 and disk.waits == []


@pytest.mark.skipif(POSIX, reason="Windows 實際的檔案占用")
def test_a_real_open_file_blocks_replacing_until_it_is_closed(target, monkeypatch, caplog):
    """不使用模擬的錯誤：另一個把手開著檔案時，Windows 真的會拒絕替換；關閉後由重試完成。"""
    holder = open(target.path, "rb")
    monkeypatch.setattr(persistence, "time", SimpleNamespace(sleep=lambda _seconds: holder.close(), monotonic=time.monotonic))
    target.write("new")
    assert target.holds("new") and "第 1 次重試後成功" in caplog.text
    with open(target.path, "rb"):
        monkeypatch.setattr(persistence, "time", time)
        started = time.monotonic()
        with pytest.raises((OSError, private_dir.PrivateDirError)):
            target.write("newer")
        assert time.monotonic() - started < 5  # 量測值另外記錄；這裡只確認不會一直等
    assert target.holds("new")


# ── RISK-25：84 種寫入失敗組合，取件授權不能變寬 ──

ACTIVE, TARGET, REVOKED, HELD, EXPIRED, UNLIMITED, NEW = (name_of(index) for index in range(1, 8))
WATCHED = (ACTIVE, TARGET, REVOKED, HELD, EXPIRED, UNLIMITED)
OPEN = {ACTIVE, TARGET, UNLIMITED}
FILES = {"ledger": "PICKUP_LEDGER_FILE_NAME", "guard": "PICKUP_GUARD_FILE_NAME", "clock": "PICKUP_CLOCK_FILE_NAME", "arrivals": "PICKUP_ARRIVALS_FILE_NAME"}


class Event:
    """一台有各種狀態照片的主機：可以取件、已停用、暫停、已過期，以及不限期限。"""

    def __init__(self, shop, clock) -> None:  # noqa: F811
        self.shop, self.clock = shop, clock
        shop.restart()
        self.codes = {UNLIMITED: shop.take(UNLIMITED)}
        open_session("早場", hours=1, grace=0)
        self.codes[EXPIRED] = shop.take(EXPIRED)
        clock.go(2 * HOUR)
        self.id = open_session("下午場", hours=6)
        self.codes |= {name: shop.take(name) for name in (ACTIVE, TARGET, REVOKED, HELD)}
        pickup_access.revoke(seen(REVOKED))
        shop.overwrite(HELD, b"another photo")
        shop.check()
        assert self.open() == OPEN and pickup_access._data.sessions

    def open(self) -> set:
        """目前真的可以取件的照片。"""
        return {name for name, code in self.codes.items() if pickup_access.locate(code)}

    def receive(self) -> None:
        self.codes[NEW] = self.shop.take(NEW)

    def save_time(self) -> None:
        self.clock.go(HOUR / 2, check=False)
        pickup_access.check_expiry()

    def revoke_session(self) -> None:
        pickup_sessions.revoke(self.id, session(self.id)["version"])


# 操作：(執行, 完成後可以取件的照片)
OPERATIONS = {
    "接收新照片": (Event.receive, OPEN | {NEW}),
    "單張停用": (lambda event: pickup_access.revoke(seen(TARGET)), OPEN - {TARGET}),
    "整場延長": (lambda event: change_session(event.id, 9), OPEN),
    "整場縮短": (lambda event: change_session(event.id, 2), OPEN),
    "整場停用": (Event.revoke_session, {UNLIMITED}),
    "建立並切換場次": (lambda event: open_session("晚場", hours=12), OPEN),
    "背景時間紀錄": (Event.save_time, OPEN),
}
WRITTEN = ("ledger", "guard", "clock", "access", "codes", "arrivals")


def run_combination(event, disk, operation, file, times) -> dict:
    """執行一種組合，記下當下、背景重試後與重新啟動後可以取件的照片。"""
    act, expected = OPERATIONS[operation]
    path = {"access": config.PICKUP_ACCESS_FILE, "codes": config.PHOTO_CODES_FILE}.get(file)
    until = session(event.id)["until"]
    disk.fail(times, names={path.name if path else getattr(config, FILES[file])})
    try:
        act(event)
        result = "完成"
    except (OSError, private_dir.PrivateDirError, pickup_records.LedgerFullError) as exc:
        result = f"{type(exc).__name__}: {exc}"
    found = {"操作": operation, "檔案": file, "失敗次數": times or "持續", "拒絕": len(disk.raised), "替換": len(disk.tries),
             "等待": round(sum(disk.waits), 3), "結果": result, "未保存": pickup_access._unsaved, "當下": event.open(), "原本期限": until}
    saved = [pickup_access._unsaved]
    disk.fail(0)
    pickup_access.retry_save()
    found["背景重試後"] = event.open()
    found["背景重試後未保存"] = pickup_access._unsaved
    event.shop.restart()
    found |= {"重新啟動後": event.open(), "期限": session(event.id)["until"], "預期": expected, "曾未保存": saved[0]}
    return found


@pytest.fixture
def event(shop, host_time):  # noqa: F811
    return Event(shop, host_time)


@pytest.mark.parametrize("times", [1, None], ids=["once", "persistent"])
@pytest.mark.parametrize("file", WRITTEN)
@pytest.mark.parametrize("operation", OPERATIONS)
def test_84_failed_writes_never_open_more(event, disk, operation, file, times):
    found = run_combination(event, disk, operation, file, times)
    moments = [found[when] for when in ("當下", "背景重試後", "重新啟動後")]
    allowed = OPEN | ({NEW} if operation == "接收新照片" and found["結果"] == "完成" else set())
    for opened in moments:
        assert opened <= allowed  # 已停用、暫停、過期與沒有收好的照片都不能開放
    if times == 1:  # 短暫的拒絕不影響結果
        assert found["結果"] == "完成" and not found["曾未保存"]
        assert moments == [found["預期"]] * 3
    elif operation in ("單張停用", "整場停用"):
        assert all(opened == found["預期"] for opened in moments)  # 寫不進去也立刻停用，不會恢復
    if operation == "整場縮短":
        assert found["期限"] < found["原本期限"]
    if operation == "整場延長" and found["結果"] != "完成":
        assert found["期限"] == found["原本期限"]
    if times is None:  # 每一次寫入都在上限內停止
        writes, left = divmod(found["拒絕"], 1 + RETRIES)
        assert left == 0 and found["等待"] <= writes * LIMIT


@pytest.mark.parametrize("operation", ["單張停用", "整場停用"])
def test_photos_are_refused_while_the_write_is_still_waiting(event, disk, operation):
    """重試不會延後停用：等待期間就已經不能取件。"""
    during = []
    disk.during_wait = lambda: during.append(event.open())
    act, expected = OPERATIONS[operation]
    disk.fail(2, names={config.PICKUP_ACCESS_FILE.name})
    act(event)
    assert during == [expected] * 2


def test_a_new_photo_is_not_open_while_the_write_is_still_waiting(event, disk):
    during = []
    disk.during_wait = lambda: during.append(pickup_access._data.current(NEW))
    disk.fail(2, names={config.PICKUP_ACCESS_FILE.name})
    event.receive()
    assert during == [None, None] and event.open() == OPEN | {NEW}


def test_the_decision_is_not_made_again(event, disk, monkeypatch):
    """只重做替換：發碼的判斷只執行一次，得到的取件碼只有一個。"""
    issued, real = [], pickup_access.issue
    monkeypatch.setattr(pickup_access, "issue", lambda *args, **options: issued.append(1) or real(*args, **options))
    disk.fail(4, names={config.PICKUP_ACCESS_FILE.name})
    event.receive()
    assert issued == [1] and pickup_codes.code_by_file[NEW] == event.codes[NEW]


# ── RISK-27：讀取途中被刪除或取代 ──

class Reading:
    """每次開啟之後、檢查之前執行 meanwhile(第幾次)；記下開過的檔案描述元。"""

    def __init__(self, monkeypatch) -> None:
        private_dir.ensure()
        self.path, self.opened, self.folders, self.meanwhile = private_dir.path() / NAME, [], [], lambda count: None
        real_open, real_folder = private_dir._open, private_dir._opened_dir

        def opening(name, flags, dir_fd):
            fd = real_open(name, flags, dir_fd)
            if name == NAME and not flags & os.O_CREAT:
                self.opened.append(fd)
                self.meanwhile(len(self.opened))
            return fd

        def folder():
            self.folders.append(1)
            return real_folder()

        private_dir.replace_file(NAME, b"content-0", LABEL)
        monkeypatch.setattr(private_dir, "_open", opening)
        monkeypatch.setattr(private_dir, "_opened_dir", folder)

    def read(self):
        self.opened.clear()
        self.folders.clear()
        before = self._in_use()
        try:
            return private_dir.read_file(NAME, LABEL)
        finally:
            assert self._in_use() == before  # 檔案與資料夾的描述元都已經關閉
            for fd in self.opened:
                with pytest.raises(OSError):
                    os.fstat(fd)

    @staticmethod
    def _in_use():
        return sorted(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None

    def put(self, content, mode=0o600) -> None:
        """和正式程式相同：寫好新的檔案，再取代原本的名稱。"""
        new = self.path.with_name("next")
        new.write_bytes(content)
        new.chmod(mode)
        os.replace(new, self.path)


@pytest.fixture
def reading(monkeypatch):
    made = Reading(monkeypatch)
    yield made
    for path in (made.path, made.path.with_name("next")):
        path.unlink(missing_ok=True)


posix_only = pytest.mark.skipif(not POSIX, reason="Windows 不允許刪除或取代其他人開著的檔案")


def test_an_untouched_file_is_opened_once(reading):
    assert reading.read() == b"content-0" and len(reading.opened) == 1


@posix_only
def test_deleted_after_opening_is_the_same_as_missing(reading):
    reading.meanwhile = lambda count: reading.path.unlink()
    assert reading.read() is None and len(reading.opened) == 1


@posix_only
@pytest.mark.parametrize("times", [1, 2, 3])
def test_replaced_after_opening_reads_the_new_content(reading, times):
    reading.meanwhile = lambda count: count <= times and reading.put(f"content-{count}".encode())
    assert reading.read() == f"content-{times}".encode()
    assert len(reading.opened) == len(reading.folders) == times + 1  # 資料夾也每次重新檢查


@posix_only
def test_replaced_every_time_is_a_safe_failure(reading):
    reading.meanwhile = lambda count: reading.put(b"again")
    with pytest.raises(private_dir.PrivateDirError) as failed:
        reading.read()
    assert len(reading.opened) == 1 + 3
    assert str(failed.value) == f"{LABEL}在開啟後被刪除或取代"


def test_reopening_is_limited_on_every_platform(reading, monkeypatch):
    """Windows 不能真的製造這個情況，直接讓檢查回報連結數是 0。"""
    real, gone = private_dir._check_open_file, [3]

    def check(fd, name, label):
        real(fd, name, label)
        if gone[0]:
            gone[0] -= 1
            raise private_dir._GoneError("gone")

    monkeypatch.setattr(private_dir, "_check_open_file", check)
    assert reading.read() == b"content-0" and len(reading.opened) == 4
    gone[0] = 100
    with pytest.raises(private_dir.PrivateDirError):
        reading.read()
    assert len(reading.opened) == 4


def test_a_second_hard_link_is_refused_at_once(reading, tmp_path):
    os.link(reading.path, tmp_path / "copy.json")
    with pytest.raises(private_dir.PrivateDirError, match="硬連結"):
        reading.read()
    assert len(reading.opened) == 1


def _hard_link(reading, tmp_path):
    reading.put(b"linked")
    os.link(reading.path, tmp_path / "copy.json")


def _symlink(reading, tmp_path):
    (tmp_path / "elsewhere.json").write_bytes(b"planted")
    (tmp_path / "elsewhere.json").chmod(0o600)
    reading.path.unlink()
    reading.path.symlink_to(tmp_path / "elsewhere.json")


def _loose(reading, tmp_path):
    reading.put(b"loose", 0o644)


def _other_owner(reading, tmp_path):
    reading.put(b"theirs")
    os.chown(reading.path, 65534, -1)


def _folder(reading, tmp_path):
    reading.path.unlink()
    reading.path.mkdir(mode=0o600)


def _loose_parent(reading, tmp_path):
    reading.put(b"new")
    reading.path.parent.chmod(0o755)


@posix_only
@pytest.mark.parametrize("swap, reason", [
    (_hard_link, "硬連結"), (_symlink, "符號連結"), (_loose, "0644"), (_folder, "一般檔案"), (_loose_parent, "0755"),
    pytest.param(_other_owner, "屬於", marks=pytest.mark.skipif(POSIX and os.geteuid() != 0, reason="改變擁有者需要 root")),
])
def test_an_unsafe_replacement_is_refused_when_reopened(reading, tmp_path, swap, reason):
    """第一次因為連結數 0 而重新開啟；新的檔案不安全就立刻拒絕，不再重試。"""
    reading.meanwhile = lambda count: count == 1 and swap(reading, tmp_path)
    try:
        with pytest.raises(private_dir.PrivateDirError, match=reason):
            reading.read()
        assert len(reading.opened) <= 2 and len(reading.folders) == 2
    finally:
        reading.path.parent.chmod(0o700)
        if reading.path.is_dir():
            reading.path.rmdir()


@posix_only
def test_a_deleted_file_with_loose_permissions_is_refused_not_reopened(reading):
    """連結數是 0 不會蓋過其他問題。"""
    def loosen_and_delete(count):
        reading.path.chmod(0o644)
        reading.path.unlink()

    reading.meanwhile = loosen_and_delete
    with pytest.raises(private_dir.PrivateDirError, match="0644"):
        reading.read()
    assert len(reading.opened) == 1


@pytest.mark.skipif(POSIX, reason="Windows 的檔案占用規則")
def test_windows_does_not_allow_deleting_an_open_file(reading):
    """RISK-27 的情況在 Windows 不會發生；同樣的規則也會讓自己正在讀取的檔案不能被替換（RISK-25 的其中一種可能）。"""
    errors = []

    def remove(count):
        try:
            reading.path.unlink()
        except OSError as exc:
            errors.append(exc.winerror)

    reading.meanwhile = remove
    assert reading.read() == b"content-0" and errors and set(errors) <= {5, 32}


def test_lock_files_are_still_refused_when_deleted(monkeypatch):
    """只有 read_file 會重新開啟；鎖檔不受影響。"""
    private_dir.ensure()
    calls = []
    monkeypatch.setattr(private_dir, "_check_open_file", lambda *args: calls.append(1) or (_ for _ in ()).throw(private_dir._GoneError("gone")))
    with pytest.raises(private_dir.PrivateDirError):
        private_dir.open_lock_file("some.lock")
    assert calls == [1]
    (private_dir.path() / "some.lock").unlink(missing_ok=True)
