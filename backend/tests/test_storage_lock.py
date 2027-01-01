"""storage 使用權：以真正的多個程序測試服務、指令列還原與重複啟動的互斥，以及還原被強制結束後的恢復。"""
import io
import json
import os
import socket
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import httpx2 as httpx
import pytest
from PIL import Image

from app import app_state, auth, backup, config, lifecycle, master_key, persistence, restore_flow, storage_lock
from app.backup_crypto import new_backup_key
from app.backup_keys import build_key_file
from mfa_helpers import BACKEND, enable, fresh_totp, run_cli, run_python

ADMIN = "admin-password-1"
posix_only = pytest.mark.skipif(os.name == "nt", reason="只適用 Linux／macOS 的檔案權限或符號連結")
windows_only = pytest.mark.skipif(os.name != "nt", reason="只有 Windows 會因為檔案開啟中而不能改名")


def _environment(root: Path) -> dict:
    env = {
        **os.environ, "PB_TEST_STORAGE_DIR": str(root / "storage"), "MFA_SECRETS_DIR": str(root / "private"),
        "LOG_DIR": str(root / "logs"), "BACKUP_WORK_DIR": str(root / "backup_work"), "PB_INITIAL_ADMIN_PASSWORD": ADMIN,
        "SECURE_COOKIES": "false", "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1",
    }
    env.pop("WEB_CONCURRENCY", None)
    return env


def _photo(color: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (64, 48), color).save(buffer, "JPEG")
    return buffer.getvalue()


def _fill(storage: Path, name: str, code: str) -> None:
    (storage / "incoming").mkdir(parents=True, exist_ok=True)
    (storage / "incoming" / name).write_bytes(_photo("teal"))
    (storage / "photo_codes.json").write_text(json.dumps({name: code}), encoding="utf-8")
    (storage / "index_text.json").write_text(json.dumps({"title": code}), encoding="utf-8")


def _content(storage: Path) -> dict:
    return {path.relative_to(storage).as_posix(): path.read_bytes() for path in storage.rglob("*") if path.is_file()}


OLD, NEW = "1700000000000_old.jpg", "1700000000001_backup.jpg"


def restored_but_held(storage: Path) -> bool:
    """備份裡的照片與取件碼都回來了；這台主機沒有它的授權紀錄，所以取件先暫停，等 admin 確認。"""
    access = json.loads((storage / "pickup_access.json").read_text(encoding="utf-8"))
    (photo,), (grant,) = access["photos"].values(), access["grants"].values()
    return (photo["file"], grant["code"], grant["state"]) == (NEW, "BACKUP", "held") and (storage / "incoming" / NEW).is_file()


CONFIRM_UPGRADE = """
from app import app_state
from app import master_key, pickup_access, pickup_codes
pickup_access.before_private_dir()
master_key.prepare()
pickup_codes.load_photo_codes()
pickup_access.confirm_upgrade(pickup_access.status()["upgrade"]["token"], {"until": None})
"""


def confirm_upgrade(env: dict) -> None:
    """服務停止時代替 admin 確認第一次升級；網頁上的確認另見 test_web_restore_on_a_real_server。"""
    process = run_python(CONFIRM_UPGRADE, env)
    _, errors = process.communicate(timeout=60)
    assert process.returncode == 0, errors


@pytest.fixture
def host(tmp_path):
    """目前的 storage 有一張照片，備份裡是另一張；回傳 (資料夾, 環境變數)。"""
    _fill(tmp_path / "source", NEW, "BACKUP")
    backup.create_backup(tmp_path / "b.zip", tmp_path / "source")
    _fill(tmp_path / "storage", OLD, "HJKMNP")
    return tmp_path, _environment(tmp_path)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _launch(env: dict, *options: str, app: str = "app.main:app") -> tuple:
    port = _free_port()
    process = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", app, "--no-proxy-headers", "--host", "127.0.0.1", "--port", str(port), *options],
        cwd=BACKEND, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, encoding="utf-8", errors="replace",
        # Windows：uvicorn 用 Ctrl+Break 結束多餘的 worker，會送到同一個主控台的所有程序，連 pytest 一起中斷；給它自己的主控台
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    process.lines = []
    process.reader = threading.Thread(target=lambda: process.lines.extend(process.stdout), daemon=True)
    process.reader.start()
    return process, f"http://127.0.0.1:{port}"


def _output(process) -> str:
    process.reader.join(20)
    return "".join(process.lines)


def _wait_until_live(process, url: str) -> bool:
    """等到開始服務（True）或程序結束（False）。"""
    deadline = time.monotonic() + 60
    while process.poll() is None:
        try:
            return httpx.get(f"{url}/health/live", timeout=2).status_code == 200
        except httpx.TransportError:
            assert time.monotonic() < deadline, "".join(process.lines)
            time.sleep(0.05)
    return False


@contextmanager
def _service(env: dict, *options: str):
    process, url = _launch(env, *options)
    try:
        assert _wait_until_live(process, url), _output(process)
        yield process, url
    finally:
        process.terminate()
        process.wait(30)


def _refused_start(env: dict, *options: str) -> str:
    process, url = _launch(env, *options)
    try:
        assert not _wait_until_live(process, url), "不應該開始服務"
        return _output(process)
    finally:
        if process.poll() is None:
            process.kill()


def _restore(env: dict, archive: Path, *options: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "app.backup", "restore", str(archive), *options], cwd=BACKEND, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=90, check=False,
    )


# 指令列還原停在指定的地方：第 {nth} 次改名之前；測試送出一行後繼續
PAUSED_RESTORE = """
import os, sys
from app import backup
real, count = backup._replace_with_retry, [0]
def replace(source, destination):
    count[0] += 1
    if {by_entries} and count[0] == 1:
        raise PermissionError(13, 'in use')
    if count[0] == {nth}:
        print('paused', flush=True)
        sys.stdin.readline()
    real(source, destination)
backup._replace_with_retry = replace
sys.argv = ['backup', 'restore', {archive!r}]
sys.exit(backup.main())
"""


def _paused_restore(root: Path, env: dict, nth: int = 1, by_entries: bool = False) -> subprocess.Popen:
    process = run_python(PAUSED_RESTORE.format(archive=str(root / "b.zip"), nth=nth, by_entries=by_entries), env)
    line = process.stdout.readline().strip()
    assert line == "paused", process.communicate()
    return process


# ── 服務與還原互斥 ───────────────────────────────────────────

def test_restore_is_refused_while_the_service_runs(host):
    root, env = host
    with _service(env):
        before = _content(root / "storage")
        refused = _restore(env, root / "b.zip")
        assert refused.returncode == 1 and "網站服務正在使用這份資料" in refused.stderr
        assert _content(root / "storage") == before
        assert not list(root.glob(".storage-*restore-*"))
        # 核定可以和服務同時執行的指令不受影響（reset-mfa、mfa-setup-code 另見 test_mfa_processes.py）
        assert run_cli("mfa-check", env=env).returncode == 0
        assert run_cli("mfa-setup-code", env=env).returncode == 0
        assert run_cli("reset-access", env=env).returncode == 0
    done = _restore(env, root / "b.zip")
    assert done.returncode == 0, done.stderr
    assert restored_but_held(root / "storage")
    assert json.loads((root / "storage" / "photo_codes.json").read_text()) == {}  # 只放目前可以取件的碼


@pytest.mark.parametrize("nth", [1, 2], ids=["before-the-swap", "while-storage-is-missing"])
def test_service_does_not_start_during_a_restore(host, nth):
    root, env = host
    restore = _paused_restore(root, env, nth)
    try:
        assert (root / "storage").exists() == (nth == 1)
        output = _refused_start(env)
        assert "指令列還原正在進行" in output
        assert (root / "storage").exists() == (nth == 1)  # 沒有建立新的空資料夾擋住還原
        assert not (root / "private").exists()
        code = "from app import settings_cli\nimport sys\nsys.exit(settings_cli.main(['show']))"
        assert run_python(code, env).wait(60) == 0
        assert (root / "storage").exists() == (nth == 1)
    finally:
        output, errors = restore.communicate("\n", timeout=60)
    assert restore.returncode == 0, errors
    assert set(_content(root / "storage")) == {
        f"incoming/{NEW}", "photo_codes.json", "pickup_access.json", "index_text.json", "gallery_hidden.json"}
    assert json.loads((root / "storage" / "gallery_hidden.json").read_text(encoding="utf-8")) == [NEW]  # 目前主機沒有這張，先隱藏
    with _service(env) as (_, url):
        assert restored_but_held(root / "storage") and httpx.get(f"{url}/api/photo/BACKUP").status_code == 404
        assert httpx.get(f"{url}/api/photo/HJKMNP").status_code == 404


def test_only_one_of_two_restores_runs(host):
    root, env = host
    first = _paused_restore(root, env)
    second = _restore(env, root / "b.zip")
    assert second.returncode == 1 and "另一個還原正在進行" in second.stderr
    output, errors = first.communicate("\n", timeout=60)
    assert first.returncode == 0, errors
    assert len(list(root.glob(".storage-pre-restore-*"))) == 1


def test_data_only_used_by_an_older_service_needs_an_explicit_confirmation(host):
    root, env = host
    (root / "storage" / "accounts.json").write_text("[]", encoding="utf-8")
    refused = _restore(env, root / "b.zip")
    assert refused.returncode == 1 and "--service-stopped" in refused.stderr
    assert not (root / ".storage.lock").exists()  # 拒絕之後再試一次也不會放行
    assert _restore(env, root / "b.zip").returncode == 1
    confirmed = _restore(env, root / "b.zip", "--service-stopped")
    assert confirmed.returncode == 0, confirmed.stderr


# ── 重複啟動與多 worker ──────────────────────────────────────

def test_only_one_of_two_services_starting_together_runs(host):
    root, env = host
    services = [_launch(env) for _ in range(2)]
    try:
        live = [_wait_until_live(*service) for service in services]
        assert sorted(live) == [False, True]
        loser = services[live.index(False)][0]
        assert "已經有網站服務在執行" in _output(loser) and loser.returncode == 3
        winner = services[live.index(True)]
        assert httpx.get(f"{winner[1]}/health/ready").status_code == 200
        # 持有的程序被強制結束後，不必清除任何檔案就能再啟動
        winner[0].kill()
        winner[0].wait(20)
        with _service(env):
            pass
    finally:
        for process, _ in services:
            if process.poll() is None:
                process.kill()


def test_services_with_their_own_storage_run_side_by_side(tmp_path):
    with _service(_environment(tmp_path / "a")), _service(_environment(tmp_path / "b")) as (_, url):
        assert httpx.get(f"{url}/health/ready").status_code == 200


@posix_only
def test_another_path_to_the_same_storage_is_the_same_storage(host):
    root, env = host
    (root / "alias").symlink_to(root / "storage")
    with _service(env):
        assert "已經有網站服務在執行" in _refused_start(
            {**env, "PB_TEST_STORAGE_DIR": str(root / "alias"), "MFA_SECRETS_DIR": str(root / "other")})


@pytest.mark.parametrize("options, variables", [
    (("--workers", "2"), {}), ((), {"WEB_CONCURRENCY": "3"}),
    ((), {"WEB_CONCURRENCY": "2", "PRODUCTION_MODE": "true", "SECURE_COOKIES": "true", "PUBLIC_BASE_URL": "https://a.example.com"}),
], ids=["option", "environment", "production"])
def test_no_worker_serves_when_more_than_one_is_requested(host, options, variables):
    root, env = host
    before = _content(root / "storage")
    process, url = _launch({**env, **variables}, *options)
    try:
        process.wait(60)  # 整個服務會自己結束，不會一直重新建立 worker
    finally:
        process.kill()
    output = _output(process)
    assert "worker" in output and "只支援" in output and "Application startup complete" not in output
    assert output.count("Started server process") <= 3
    assert _content(root / "storage") == before and not (root / "private").exists()


def test_a_single_worker_still_works(host):
    _, env = host
    with _service(env, "--workers", "1") as (_, url):
        assert httpx.get(f"{url}/health/ready").status_code == 200


# ── 還原被強制結束 ───────────────────────────────────────────

# 一次改名：第 1、2 次。逐項搬移（Windows 有檔案開啟中）：第 1 次失敗，舊資料 3 項、新資料 3 項
@pytest.mark.parametrize("by_entries, nth", [(False, 1), (False, 2), *((True, nth) for nth in range(2, 8))])
def test_killed_restore_goes_back_to_the_data_before_it(host, by_entries, nth):
    root, env = host
    before = _content(root / "storage")
    restore = _paused_restore(root, env, nth, by_entries)
    (root / ".storage.restore-work" / "0123.zip").write_bytes(b"decrypted")
    mine = root / ".storage-restore-mine"  # 名稱相近，但不是這個程式建立的
    mine.mkdir()
    (mine / "keep.txt").write_text("keep")
    restore.kill()
    restore.communicate()
    assert (root / ".storage.restoring.json").exists()
    with _service(env) as (_, url):  # 鎖已經釋放；服務啟動時先回到還原前
        assert httpx.get(f"{url}/api/photo/HJKMNP").status_code == 404  # 沒有授權紀錄的既有照片，等 admin 確認
        assert httpx.get(f"{url}/api/photo/BACKUP").status_code == 404
    after = _content(root / "storage")
    before["photo_codes.json"] += config.PICKUP_CODES_MARK.encode()  # 服務啟動時建立授權紀錄，只多了這個記號
    assert {name: after[name] for name in before} == before
    confirm_upgrade(env)
    with _service(env) as (_, url):
        assert httpx.get(f"{url}/api/photo/HJKMNP").status_code == 200
        assert httpx.get(f"{url}/api/photo/BACKUP").status_code == 404
    # 紀錄、解壓到一半與解密後的暫存都清掉了
    assert list(root.glob(".storage*restor*")) == [mine] and (mine / "keep.txt").exists()


@pytest.mark.parametrize("settled", [False, True], ids=["before-the-note", "after-the-note"])
@pytest.mark.parametrize("by_entries", [False, True])
def test_restore_killed_right_after_the_swap_keeps_the_restored_data(host, monkeypatch, by_entries, settled):
    root, _ = host
    storage = root / "storage"
    new_dir = root / ".storage.restore-work" / "x"
    new_dir.parent.mkdir()
    (root / "source").rename(new_dir)
    expected = _content(new_dir)
    if by_entries:
        monkeypatch.setattr(backup, "_swap_storage", lambda *paths: backup._swap_entries(*paths) or True)

    def killed(self, **_options):
        raise SystemExit

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", killed)

        def write(path, data):  # atomic_write_* 會清除自己的暫存檔，這裡只模擬註明完成之前，或刪除紀錄之前結束
            if "settled" in data and not settled:
                raise SystemExit
            path.write_text(json.dumps(data), encoding="utf-8")

        patch.setattr(backup, "atomic_write_json", write)
        with pytest.raises(SystemExit):
            backup._swap_with_journal(storage, new_dir, root / ".storage-pre-restore-x")
    assert storage_lock.restore_unfinished(storage) is not settled
    notice = backup.recover_interrupted_restore(storage)
    assert notice is None if settled else "已經是還原後的內容" in notice
    assert not storage_lock.restore_journal(storage).exists()
    assert _content(storage) == expected and not new_dir.parent.exists()
    assert backup.recover_interrupted_restore(storage) is None


def test_going_back_can_itself_be_interrupted(host, monkeypatch):
    root, env = host
    before = _content(root / "storage")
    restore = _paused_restore(root, env, 6, by_entries=True)
    restore.kill()
    restore.communicate()
    real = backup._replace_with_retry
    for allowed in (0, 1, 2, 3):
        left = [allowed]

        def limited(source, destination):
            if not left[0]:
                raise PermissionError(13, "in use")
            left[0] -= 1
            real(source, destination)

        monkeypatch.setattr(backup, "_replace_with_retry", limited)
        try:
            backup.recover_interrupted_restore(root / "storage")
            break
        except backup.InterruptedRestoreError as exc:
            assert "請先不要刪除" in str(exc)
    monkeypatch.setattr(backup, "_replace_with_retry", real)
    backup.recover_interrupted_restore(root / "storage")
    assert _content(root / "storage") == before


@pytest.mark.parametrize("content", ["{", "[]", '{"new": "../x", "previous": "y", "entries": [], "old": []}'])
def test_service_does_not_start_on_a_restore_it_cannot_understand(host, content):
    root, env = host
    before = _content(root / "storage")
    (root / ".storage.restoring.json").write_text(content, encoding="utf-8")
    assert "無法自動回到還原前" in _refused_start(env)
    assert _content(root / "storage") == before and (root / ".storage.restoring.json").exists()


def test_failed_swap_goes_back_at_once(host, monkeypatch):
    root, _ = host
    before = _content(root / "storage")
    real = backup._replace_with_retry

    def interrupted(source, destination):
        if destination == root / "storage" and source.parent.name == ".storage.restore-work":
            raise KeyboardInterrupt  # 替換到一半按下 Ctrl+C
        real(source, destination)

    monkeypatch.setattr(backup, "_replace_with_retry", interrupted)
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", root / "private")
    with pytest.raises(KeyboardInterrupt):
        backup.restore_backup(root / "b.zip", root / "storage")
    assert _content(root / "storage") == before and not list(root.glob(".storage*restor*"))


def _locked_journal(patch):
    """替換成功，但紀錄刪不掉（檔案被占用、權限或磁碟錯誤）。"""
    real = Path.unlink

    def unlink(self, *args, **options):
        if self.name == ".storage.restoring.json":
            raise PermissionError(13, "in use")
        real(self, *args, **options)

    patch.setattr(Path, "unlink", unlink)


@pytest.mark.parametrize("by_entries", [False, True])
def test_cleanup_that_fails_after_the_swap_is_only_a_warning(host, monkeypatch, by_entries):
    root, _ = host
    storage = root / "storage"
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", root / "private")
    if by_entries:
        monkeypatch.setattr(backup, "_swap_storage", lambda *paths: backup._swap_entries(*paths) or True)
    with monkeypatch.context() as patch:
        _locked_journal(patch)
        previous = backup.restore_backup(root / "b.zip", storage)
        assert previous.is_dir() and "無法刪除" in backup.journal_problem(storage)
        # 紀錄留著的期間照常使用，之後刪除了還原的檔案，重開時不可當成替換到一半
        (storage / "index_text.json").unlink()
        restored = _content(storage)
        assert f"incoming/{NEW}" in restored and not storage_lock.restore_unfinished(storage)
        assert backup.recover_interrupted_restore(storage) is None  # 仍然刪不掉也能啟動
    assert backup.recover_interrupted_restore(storage) is None
    assert _content(storage) == restored and backup.journal_problem(storage) is None
    assert not (root / ".storage.restore-work").exists()


@pytest.mark.parametrize("problem", ["note", "sync", "lock"])
def test_error_after_the_swap_is_never_reported_as_not_restored(host, monkeypatch, problem):
    """資料已經替換，之後才發生的錯誤：後台還原靠這個例外維持維護模式。"""
    root, _ = host
    storage = root / "storage"
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", root / "private")
    swapped = lambda: (storage / "incoming" / NEW).exists()  # noqa: E731

    def failing(real, error=OSError(5, "I/O error")):
        def call(*args, **options):
            if swapped():
                raise error
            return real(*args, **options)
        return call

    with monkeypatch.context() as patch:
        if problem == "note":
            _locked_journal(patch)
            patch.setattr(backup, "atomic_write_json", failing(backup.atomic_write_json))
        elif problem == "sync":
            patch.setattr(persistence, "sync_dir", failing(persistence.sync_dir))
        else:
            real_lock = backup._accounts_locked

            @contextmanager
            def lock(path):
                with real_lock(path):
                    yield
                raise OSError(5, "I/O error")

            patch.setattr(backup, "_accounts_locked", lock)
        with pytest.raises(backup.InterruptedRestoreError):
            backup.restore_backup(root / "b.zip", storage)
    restored = _content(storage)
    assert f"incoming/{NEW}" in restored
    backup.recover_interrupted_restore(storage)
    assert _content(storage) == restored and not storage_lock.restore_journal(storage).exists()


def test_decrypted_copy_that_cannot_be_deleted_does_not_turn_success_into_failure(host, monkeypatch, caplog):
    root, _ = host
    key = new_backup_key()
    backup.create_backup(root / "b.pbbak", root / "source", encryption_key=key)
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", root / "private")
    real = Path.unlink

    def unlink(self, *args, **options):
        if self.parent.name == ".storage.restore-work":
            raise PermissionError(13, "in use")
        real(self, *args, **options)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        assert backup.restore_backup(root / "b.pbbak", root / "storage", encryption_key=key).is_dir()
    assert "請手動刪除" in caplog.text and list((root / ".storage.restore-work").iterdir())
    backup.recover_interrupted_restore(root / "storage")
    assert not (root / ".storage.restore-work").exists() and (root / "storage" / "incoming" / NEW).exists()


def _journal(root: Path, **changes) -> None:
    record = {"new": "x", "previous": ".storage-pre-restore-x", "entries": ["incoming"], "old": ["incoming", "index_text.json"]}
    (root / ".storage.restoring.json").write_text(json.dumps({**record, **changes}), encoding="utf-8")


@pytest.mark.parametrize("empty_folder_left", [False, True])
def test_lost_new_data_with_storage_moved_away_goes_back(host, empty_folder_left):
    """storage 已經移走，備份解出來的資料夾卻不見了：回到還原前，不可當成已完成而建立空的 storage。"""
    root, _ = host
    before = _content(root / "storage")
    (root / "storage").rename(root / ".storage-pre-restore-x")
    if empty_folder_left:
        (root / ".storage.restore-work" / "x").mkdir(parents=True)
    _journal(root)
    assert "已回到還原前" in backup.recover_interrupted_restore(root / "storage")
    assert _content(root / "storage") == before


@pytest.mark.parametrize("case", [
    "nothing-left", "new-data-lost", "old-data-split", "only-new-data-left", "owner-unclear", "old-item-lost", "both-copies-lost",
])
def test_unknown_state_is_left_alone(host, case):
    root, env = host
    previous = root / ".storage-pre-restore-x"
    new_dir = root / ".storage.restore-work" / "x"
    if case in ("nothing-left", "only-new-data-left"):
        (root / "storage").rename(root / "elsewhere")
        if case == "only-new-data-left":
            (new_dir / "incoming").mkdir(parents=True)
            (new_dir / "incoming" / NEW).write_bytes(b"new")
    elif case == "owner-unclear":  # incoming 是舊的還是備份的？兩個資料夾都沒有另一份
        new_dir.mkdir(parents=True)
        (new_dir / "photo_codes.json").write_text("{}")
        previous.mkdir()
        (root / "storage" / "index_text.json").rename(previous / "index_text.json")
    elif case == "old-item-lost":
        (root / "storage").rename(previous)
        (previous / "index_text.json").rename(root / "elsewhere")
        new_dir.mkdir(parents=True)
    elif case == "both-copies-lost":  # storage 只剩和備份同名的項目，兩個暫存資料夾都不見了
        (root / "storage" / "index_text.json").rename(root / "elsewhere")
    elif case == "new-data-lost":
        (root / "storage" / "incoming").rename(root / "elsewhere")
    else:  # 逐項搬移到一半，備份解出來的資料夾被刪除
        previous.mkdir()
        (root / "storage" / "index_text.json").rename(previous / "index_text.json")
    _journal(root)
    before = _content(root)
    assert "無法自動回到還原前" in _refused_start(env)
    after = _content(root)
    assert {name: after[name] for name in before} == before and (root / "storage").exists() == (
        case not in ("nothing-left", "only-new-data-left", "old-item-lost"))


@pytest.mark.parametrize("name", [".storage.lock", ".storage.restoring.json", ".storage.restore-work/b.zip"])
def test_system_files_are_not_used_as_backups(host, name):
    root, env = host
    reserved = root / name
    reserved.parent.mkdir(exist_ok=True)
    reserved.write_bytes(b"kept")
    for target in (["restore", str(reserved)], ["create", str(reserved)], ["create", str(root / "c"), "--encrypt", "--key-out", str(reserved)]):
        result = subprocess.run(
            [sys.executable, "-m", "app.backup", *target], cwd=BACKEND, env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
        )
        assert result.returncode == 1 and "放在別處" in result.stderr
    assert reserved.read_bytes() == b"kept" and not (root / "c").exists()


@pytest.mark.parametrize("inside", ["archive", "key"])
def test_files_inside_the_work_folder_are_refused_before_it_is_cleared(host, inside):
    root, env = host
    work = root / ".storage.restore-work"
    work.mkdir()
    key = new_backup_key()
    archive = (work if inside == "archive" else root) / "b.pbbak"
    key_file = (work if inside == "key" else root) / "b.pbkey"
    # 直接建立在暫存資料夾裡會被拒絕，所以先建立再搬進去
    backup.create_backup(root / "made.pbbak", root / "source", encryption_key=key)
    (root / "made.pbbak").rename(archive)
    key_file.write_bytes(build_key_file(key))
    kept = archive.read_bytes(), key_file.read_bytes()
    result = _restore(env, archive, "--key", str(key_file))
    assert result.returncode == 1 and "暫存資料夾" in result.stderr
    assert (archive.read_bytes(), key_file.read_bytes()) == kept and (root / "storage" / "incoming" / OLD).exists()


def test_backup_is_not_written_into_the_work_folder(host):
    root, env = host
    work = root / ".storage.restore-work"
    for options in ([str(work / "b.zip")], [str(root / "c.pbbak"), "--encrypt", "--key-out", str(work / "c.pbkey")]):
        result = subprocess.run(
            [sys.executable, "-m", "app.backup", "create", *options], cwd=BACKEND, env=env,
            capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
        )
        assert result.returncode == 1 and "暫存資料夾" in result.stderr
    assert not work.exists() and not (root / "c.pbbak").exists()


@pytest.mark.parametrize("private", ["healthy", "missing", "broken"])
def test_settings_command_does_not_write_into_an_unfinished_restore(host, private):
    root, env = host
    if private == "healthy":
        with _service(env):
            pass
    elif private == "broken":
        (root / "private").write_text("not a folder")
    (root / "storage").rename(root / ".storage-pre-restore-x")
    _journal(root)
    result = run_cli("reset-access", env=env)
    assert result.returncode == 1 and "上次還原還沒有處理完" in result.stderr
    assert not (root / "storage").exists()
    backup_note = root / ".storage.restoring.json"
    backup_note.unlink()
    (root / ".storage-pre-restore-x").rename(root / "storage")
    assert run_cli("reset-access", env=env).returncode == 0  # 平時不受影響


def test_reset_mfa_checks_for_an_unfinished_restore_inside_the_account_lock(host, monkeypatch):
    """檢查和寫入在同一個鎖裡：等待鎖的期間才開始、又中斷的還原也要擋下。"""
    root, env = host
    with _service(env):
        pass
    accounts = root / "storage" / config.ACCOUNTS_FILE.name
    before = accounts.read_bytes()
    monkeypatch.setattr(config, "STORAGE_DIR", root / "storage")
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", root / "private")
    waiting = run_python(
        "import sys; from app import account_lock, settings_cli\n"
        "real = account_lock.acquire\n"
        "def acquire(*args):\n"
        "    print('waiting', flush=True); sys.stdin.readline(); return real(*args)\n"
        "account_lock.acquire = acquire\n"
        "sys.exit(settings_cli.main(['reset-mfa', 'admin']))", env)
    assert waiting.stdout.readline().strip() == "waiting"
    _journal(root)
    _, stderr = waiting.communicate("\n", timeout=60)
    assert waiting.returncode == 1 and "上次還原還沒有處理完" in stderr and accounts.read_bytes() == before


def test_settings_command_waits_for_a_restore_on_a_new_host(host):
    """受保護資料夾還不存在時，設定指令與還原也不可同時進行。"""
    root, env = host
    restore = _paused_restore(root, env, 2)
    try:
        result = run_cli("reset-access", env=env)
        assert result.returncode == 1 and "沒有執行" in result.stderr and not (root / "storage").exists()
    finally:
        restore.communicate("\n", timeout=60)
    assert restore.returncode == 0 and (root / "storage" / "incoming" / NEW).exists()


@windows_only
def test_file_in_use_on_windows_leaves_everything_as_it_was(host):
    root, env = host
    before = _content(root / "storage")
    holder = run_python(f"source = open({str(root / 'storage' / 'incoming' / OLD)!r}, 'rb')\nprint('open', flush=True)\ninput()", env)
    assert holder.stdout.readline().strip() == "open"
    refused = _restore(env, root / "b.zip")
    holder.communicate("\n", timeout=30)
    assert refused.returncode == 1 and _content(root / "storage") == before
    assert not list(root.glob(".storage*restor*"))
    assert _restore(env, root / "b.zip").returncode == 0


# ── 鎖本身無法使用 ───────────────────────────────────────────

def test_unusable_lock_refuses_both_sides(host):
    root, env = host
    before = _content(root / "storage")
    (root / ".storage.lock").mkdir()
    assert "無法確認 storage 是否正在使用" in _refused_start(env)
    refused = _restore(env, root / "b.zip")
    assert refused.returncode == 1 and "無法確認 storage 是否正在使用" in refused.stderr
    assert _content(root / "storage") == before


@posix_only
@pytest.mark.skipif(os.name != "nt" and os.geteuid() == 0, reason="root 不受資料夾權限限制")
def test_folder_that_cannot_be_written_refuses_with_the_reason(host):
    root, _ = host
    root.chmod(0o500)
    try:
        with pytest.raises(storage_lock.StorageLockError, match="鎖檔位置"), storage_lock.hold(root / "storage", storage_lock.SERVICE):
            pass
    finally:
        root.chmod(0o700)


def test_missing_folder_refuses(tmp_path):
    with pytest.raises(storage_lock.StorageLockError, match="無法開啟鎖檔"):
        with storage_lock.hold(tmp_path / "missing" / "storage", storage_lock.RESTORE):
            pass


@posix_only
def test_lock_file_may_not_be_a_link(tmp_path):
    (tmp_path / "elsewhere").write_text("keep")
    (tmp_path / ".storage.lock").symlink_to(tmp_path / "elsewhere")
    with pytest.raises(storage_lock.StorageLockError), storage_lock.hold(tmp_path / "storage", storage_lock.SERVICE):
        pass
    assert (tmp_path / "elsewhere").read_text() == "keep"


def test_lock_file_that_cannot_be_checked_does_not_stop_the_session_watch(tmp_path, monkeypatch, caplog):
    import asyncio

    checks = []

    async def disconnect():
        checks.append(1)
        if len(checks) == 3:
            raise asyncio.CancelledError

    def unreadable(*_args):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(lifecycle.realtime.manager, "disconnect_revoked", disconnect)
    monkeypatch.setattr(lifecycle.mfa_accounts, "report_server_changes", lambda: None)
    monkeypatch.setattr(config, "SESSION_CHECK_INTERVAL_SECONDS", 0)
    monkeypatch.setattr(storage_lock, "_service_fd", 0)
    monkeypatch.setattr(storage_lock, "_service_file", tmp_path / "x")
    monkeypatch.setattr(storage_lock, "_still_in_place", unreadable)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(lifecycle._session_watch_task())
    assert len(checks) == 3 and caplog.text.count("無法確認 storage 的鎖檔") == 1


@posix_only
def test_running_service_notices_that_the_lock_file_is_gone(tmp_path, monkeypatch):
    for name, value in (("_service_fd", None), ("_service_file", None), ("_serving", False)):
        monkeypatch.setattr(storage_lock, name, value)
    with storage_lock.hold_for_service(tmp_path / "storage"):
        assert storage_lock.service_problem() is None
        with pytest.raises(storage_lock.StorageLockError), storage_lock.hold_for_service(tmp_path / "storage"):
            pass
        (tmp_path / ".storage.lock").unlink()
        assert "重新啟動服務" in storage_lock.service_problem()
    os.close(storage_lock._service_fd)


def test_worker_count_comes_from_the_server_not_the_command_line(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["uvicorn", "app.main:app", "--workers", "4"])
    lifecycle._require_single_worker()  # 只有文字不算
    settings = lifecycle.UvicornConfig("app.main:app", workers=2, log_config=None)
    with pytest.raises(RuntimeError, match="2 個 worker"):
        lifecycle._require_single_worker()
    settings.reload = True  # uvicorn 重新載入模式會忽略 workers
    lifecycle._require_single_worker()


# ── 後台還原 ─────────────────────────────────────────────────

def _post(client, path, **options):
    response = client.post(path, headers={"X-CSRF-Token": client.get("/api/auth/csrf").json()["token"]}, **options)
    assert response.status_code == 200, response.text
    return response.json()


def test_web_restore_on_a_real_server_keeps_the_lock_and_the_accounts(host, monkeypatch):
    root, env = host
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", root / "private")
    monkeypatch.setattr(config, "ACCOUNTS_FILE", root / "storage" / "accounts.json")
    monkeypatch.setattr(auth, "_ACCOUNTS_FILE", root / "storage" / "accounts.json")
    master_key.prepare()
    auth.add_account("admin", ADMIN)
    secret, recovery = enable("admin")
    key = new_backup_key()
    backup.create_backup(root / "b.pbbak", root / "source", encryption_key=key, include_sensitive=False)
    with _service(env) as (_, url), httpx.Client(base_url=url, timeout=30) as admin:
        def log_in():
            _post(admin, "/api/auth/login", json={"username": "admin", "password": ADMIN})
            _post(admin, "/api/auth/mfa/verify", json={"code": fresh_totp("admin", secret)})

        assert admin.get("/api/photo/HJKMNP").status_code == 404  # 取件暫停中，登入與設定照常
        log_in()
        waiting = admin.get(f"{config.API_ADMIN_PICKUP_ROUTE}/status").json()["upgrade"]
        assert waiting["count"] == 1
        _post(admin, f"{config.API_ADMIN_PICKUP_ROUTE}/upgrade",
              json={"token": waiting["token"], "terms": {"unlimited": True}, "password": ADMIN, "code": fresh_totp("admin", secret)})
        assert admin.get("/api/photo/HJKMNP").status_code == 200
        pending = _post(admin, config.API_ADMIN_RESTORE_UPLOAD_ROUTE, content=(root / "b.pbbak").read_bytes())["pending"]
        restore = f"{config.API_ADMIN_RESTORE_ROUTE}/{pending['id']}"
        _post(admin, f"{restore}/key", json={"content": build_key_file(key).decode()})

        def wait_for(ready):
            deadline = time.monotonic() + 30
            while True:
                status = admin.get(config.API_ADMIN_RESTORE_STATUS_ROUTE)
                if ready(status):
                    return
                assert time.monotonic() < deadline, status.text
                time.sleep(0.1)

        wait_for(lambda status: status.json()["pending"]["state"] == "verified")
        _post(admin, f"{restore}/confirm", json={"password": ADMIN, "code": fresh_totp("admin", secret)})
        deadline = time.monotonic() + 30
        while admin.get("/api/photo/HJKMNP").status_code != 404:  # 還原期間是 503
            assert time.monotonic() < deadline
            time.sleep(0.1)
        assert restored_but_held(root / "storage") and admin.get("/api/photo/BACKUP").status_code == 404
        # 服務仍持有使用權：替換 storage 不影響
        assert _restore(env, root / "b.zip").returncode == 1
        assert "已經有網站服務在執行" in _refused_start(env)
        assert admin.get("/api/admin/incoming").status_code == 401  # 還原後要重新登入，兩步驟驗證照舊
        log_in()
        assert [(photo["code"], photo["pickup"]) for photo in admin.get("/api/admin/incoming").json()["photos"]] == [("BACKUP", "held")]
    assert len(auth.find_account("admin")["mfa"]["recovery"]) == len(recovery)
    assert len(list(root.glob(".storage-pre-restore-*"))) == 1 and not (root / ".storage.restoring.json").exists()


def _fails(*_args, **_options):
    raise RuntimeError("讀不出來")


@pytest.mark.parametrize("step", ["restore", "accounts", "settings-damaged", "settings-unreadable", "codes"])
def test_restore_that_cannot_go_back_stays_in_maintenance(monkeypatch, tmp_path, step):
    """無法回到還原前，或已經替換卻不能重新載入時，不可重新開放網站，也不可建立空的資料夾。"""
    import asyncio
    from types import SimpleNamespace

    def broken(*_args, **_options):
        raise backup.InterruptedRestoreError("上次還原在替換資料時中斷")

    created, results = [], []
    monkeypatch.setattr(app_state, "maintenance_active", False)
    if step == "restore":
        monkeypatch.setattr(backup, "restore_backup", broken)
    else:
        monkeypatch.setattr(backup, "restore_backup", lambda *_args, **_options: tmp_path)
        monkeypatch.setattr(auth, "init", _fails if step == "accounts" else lambda _path: None)
        if step.startswith("settings"):  # 從實際的檔案讀取注入錯誤；路徑是資料夾時讀取會失敗
            settings = tmp_path / "system_settings.json"
            settings.write_text("{") if step == "settings-damaged" else settings.mkdir()
            monkeypatch.setattr(app_state.runtime_settings, "_path", settings)
        monkeypatch.setattr(restore_flow.pickup_codes, "load_photo_codes", _fails)
    monkeypatch.setattr(config, "create_storage_dirs", lambda: created.append(1) if step in ("restore", "accounts") else None)
    monkeypatch.setattr(lifecycle, "start_incoming_watcher", lambda loop: created.append(2))
    monkeypatch.setattr(app_state.restore_jobs, "finish", lambda _pending, result: results.append(result))
    asyncio.run(restore_flow.run_restore(SimpleNamespace(path=tmp_path / "x", filename="x"), b"", "admin"))
    assert app_state.maintenance_active is True and created == []
    assert results[0]["state"] != "done" and "維護模式" in results[0]["error"]
    persistence.clear_damaged()


def test_cancelled_restore_waits_for_the_swap_and_stays_in_maintenance(monkeypatch, tmp_path):
    """服務關閉時取消還原：替換資料的執行緒還沒結束之前，不可解除維護模式、重啟監聽或宣告結束。"""
    import asyncio
    from types import SimpleNamespace

    started, release = threading.Event(), threading.Event()
    events = []

    def replacing(*_args, **_options):
        started.set()
        assert release.wait(20)
        events.append("replaced")
        return tmp_path

    async def scenario():
        loop = asyncio.get_running_loop()
        task = loop.create_task(restore_flow.run_restore(SimpleNamespace(path=tmp_path / "x", filename="x"), b"", "admin"))
        assert await loop.run_in_executor(None, started.wait, 20)
        for _ in range(2):  # 重複取消也一樣
            task.cancel()
            await asyncio.sleep(0.05)
        assert not task.done() and events == [] and app_state.maintenance_active
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task

    monkeypatch.setattr(app_state, "maintenance_active", False)
    monkeypatch.setattr(backup, "restore_backup", replacing)
    monkeypatch.setattr(config, "create_storage_dirs", lambda: events.append("dirs"))
    monkeypatch.setattr(lifecycle, "start_incoming_watcher", lambda _loop: events.append("watcher"))
    monkeypatch.setattr(app_state.restore_jobs, "finish", lambda _pending, _result: events.append("settled"))
    asyncio.run(scenario())
    assert events == ["replaced", "settled"] and app_state.maintenance_active is True
