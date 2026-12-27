"""指令列備份與清除資料（first_run_setup.bat 使用）：以真正的多個程序檢查互斥，並比對每種失敗之後的資料內容。"""
import json
import os
import re
import signal
import subprocess
import sys
import zipfile
from pathlib import Path

import httpx2 as httpx
import pytest

from app import backup, clear_data, config, persistence, storage_lock
from app.backup_crypto import new_backup_key
from app.backup_keys import build_key_file, parse_key_file, save_new_key_file
from mfa_helpers import BACKEND, run_python
from test_storage_lock import (  # noqa: F401
    NEW, OLD, _content, _environment, _journal, _paused_restore, _refused_start, _restore, _service, host, posix_only,
)

CREATE, CLEAR = ("app.backup", "create"), ("app.clear_data", "--yes")


def _run(env, module, *args, answer=None):
    return subprocess.run(
        [sys.executable, "-m", module, *map(str, args)], cwd=BACKEND, env=env, input=answer,
        capture_output=True, text=True, encoding="utf-8", timeout=90, check=False,
    )


# 停在已經取得使用權、正要讀第一個檔案（備份）或刪除第一個項目（清除）的地方；測試送出一行後繼續
PAUSED = """
import sys
from app import backup, clear_data
owner, name = {{'backup': (backup, '_write_archive'), 'clear': (clear_data, '_cancel_tunnel_approval')}}[{tool!r}]
real = getattr(owner, name)
def paused(*args, **options):
    print('paused', flush=True)
    sys.stdin.readline()
    return real(*args, **options)
setattr(owner, name, paused)
sys.argv = ['tool', *{args!r}]
sys.exit(owner.main())
"""


def _paused(env, tool, *args):
    process = run_python(PAUSED.format(tool=tool, args=[str(arg) for arg in args]), env)
    line = process.stdout.readline().strip()
    assert line == "paused", process.communicate()
    return process


def _finish(process) -> str:
    output, errors = process.communicate("\n", timeout=60)
    assert process.returncode == 0, errors
    return output


@pytest.fixture
def used(host):  # noqa: F811
    """由目前版本的服務啟動過、有帳號與主金鑰的主機。"""
    root, env = host
    with _service(env):
        pass
    return root, env


# ── 互斥矩陣 ─────────────────────────────────────────────────

def _start(tool, root, env, name="first"):
    return {
        "restore": lambda: _paused_restore(root, env),
        "backup": lambda: _paused(env, "backup", "create", root / f"{name}.zip"),
        "clear": lambda: _paused(env, "clear", "--yes"),
    }[tool]()


def _attempt(tool, root, env):
    return {
        "restore": lambda: _restore(env, root / "b.zip"),
        "backup": lambda: _run(env, *CREATE, root / "second.pbbak", "--encrypt"),
        "clear": lambda: _run(env, *CLEAR),
    }[tool]()


ACTIONS = {"restore": "還原", "backup": "備份", "clear": "清除資料"}


@pytest.mark.parametrize("first", list(ACTIONS))
def test_everything_else_is_refused_while_a_tool_works(used, first):
    root, env = used
    before = _content(root / "storage")
    process = _start(first, root, env)
    try:
        for second in ACTIONS:
            refused = _attempt(second, root, env)
            assert refused.returncode == 1 and f"另一個{ACTIONS[first]}正在進行" in refused.stderr, (second, refused)
            assert not (root / "second.pbbak").exists() and not (root / "second.pbkey").exists()
            assert _content(root / "storage") == before
        assert f"指令列{ACTIONS[first]}正在進行" in _refused_start(env)
        assert _content(root / "storage") == before
    finally:
        _finish(process)
    with _service(env) as (_, url):  # 完成後釋放
        assert httpx.get(f"{url}/health/ready").status_code == 200


@pytest.mark.parametrize("tool", ["backup", "clear"])
def test_server_commands_do_not_write_while_a_tool_works(used, tool):
    """可以和服務同時執行的指令，也不能在備份或清除途中改變資料。"""
    root, env = used
    before = _content(root / "storage")
    process = _start(tool, root, env)
    try:
        for command in (("reset-access",), ("reset", "pickup_fail_limit"), ("repair",)):
            refused = _run(env, "app.settings_cli", *command)
            assert refused.returncode == 1, (command, refused)
            assert _content(root / "storage") == before
    finally:
        _finish(process)


def test_tools_are_refused_while_the_service_runs(host):  # noqa: F811
    root, env = host
    with _service(env):
        before, protected = _content(root / "storage"), _content(root / "private")
        for tool in ("backup", "clear"):
            refused = _attempt(tool, root, env)
            assert refused.returncode == 1 and "網站服務正在使用這份資料" in refused.stderr and "後台" in refused.stderr
        assert not list(root.glob("second*")) and _content(root / "storage") == before
        assert _content(root / "private") == protected


def test_unusable_lock_refuses_backup_and_clearing(host):  # noqa: F811
    root, env = host
    (root / ".storage.lock").mkdir()
    before = _content(root / "storage")
    for tool in ("backup", "clear"):
        refused = _attempt(tool, root, env)
        assert refused.returncode == 1 and "無法確認 storage 是否正在使用" in refused.stderr
    assert _content(root / "storage") == before and not list(root.glob("second*"))


def test_data_from_an_older_service_needs_a_confirmation(host):  # noqa: F811
    root, env = host
    (root / "storage" / "accounts.json").write_text("[]", encoding="utf-8")
    before = _content(root / "storage")
    for command in ((*CREATE, root / "x.zip"), CLEAR):
        refused = _run(env, *command)
        assert refused.returncode == 1 and "--service-stopped" in refused.stderr
    declined = _run(env, "app.clear_data", answer="Y\nN\n")
    assert declined.returncode == clear_data.CANCELLED and "舊版服務" in declined.stdout
    assert _content(root / "storage") == before and not (root / "x.zip").exists() and not (root / ".storage.lock").exists()
    assert _run(env, *CREATE, root / "x.zip", "--service-stopped").returncode == 0
    (root / ".storage.lock").unlink()
    assert _run(env, "app.clear_data", answer="Y\nY\n").returncode == 0


@pytest.mark.parametrize("tool", ["backup", "clear"])
def test_unfinished_restore(host, tool):  # noqa: F811
    """備份拒絕執行；清除先回到完整的資料。無法處理的紀錄兩者都拒絕。"""
    root, env = host
    before = _content(root / "storage")
    (root / "storage").rename(root / ".storage-pre-restore-x")
    _journal(root)
    note = root / ".storage.restoring.json"
    done = _attempt(tool, root, env)
    if tool == "backup":
        assert done.returncode == 1 and "上次還原還沒有處理完" in done.stderr
        assert not (root / "storage").exists() and note.exists() and not list(root.glob("second*"))
        return
    assert done.returncode == 0 and "已回到還原前" in done.stdout and not note.exists()
    assert not list((root / "storage" / "incoming").iterdir()) and not list(root.glob(".storage-pre-restore-*"))
    (root / "storage" / "photo_codes.json").write_bytes(before["photo_codes.json"])
    note.write_text("{", encoding="utf-8")
    refused = _attempt(tool, root, env)
    assert refused.returncode == 1 and "沒有清除任何資料" in refused.stderr and note.exists()
    assert (root / "storage" / "photo_codes.json").read_bytes() == before["photo_codes.json"]


# ── 指令列備份 ───────────────────────────────────────────────

@pytest.mark.parametrize("encrypt", [False, True])
def test_backup_can_be_restored_with_identical_content(used, encrypt):
    root, env = used
    (root / "storage" / "incoming" / "sub").mkdir()
    (root / "storage" / "incoming" / "sub" / "照片 1.jpg").write_bytes(os.urandom(3 * 1024 * 1024))
    before = {name: data for name, data in _content(root / "storage").items() if not name.startswith("thumbs/")}
    target = root / "out" / ("b.pbbak" if encrypt else "b.zip")
    done = _run(env, *CREATE, target, *(["--encrypt"] if encrypt else []))
    assert done.returncode == 0 and str(target) in done.stdout, done.stderr
    assert sorted(path.name for path in target.parent.iterdir()) == (["b.pbbak", "b.pbkey"] if encrypt else ["b.zip"])
    assert zipfile.is_zipfile(target) is not encrypt
    assert _run(env, *CLEAR).returncode == 0
    done = _restore(env, target, *(["--key", str(target.with_suffix(".pbkey"))] if encrypt else []))
    assert done.returncode == 0, done.stderr
    after = _content(root / "storage")
    old, new = (json.loads(content.pop("accounts.json"))[0] for content in (before, after))
    assert after == before
    assert new.pop("auth_version") > old.pop("auth_version") and new == old  # 還原後以前的登入失效，其他欄位相同


def _existing(root: Path) -> dict:
    """已經有的一組有效備份。"""
    key = new_backup_key()
    folder = root / "out"
    folder.mkdir()
    backup.create_backup(folder / "old.pbbak", root / "source", encryption_key=key)
    save_new_key_file(folder / "old.pbkey", build_key_file(key))
    backup.create_backup(folder / "old.zip", root / "source")
    return _content(folder)


@pytest.mark.parametrize("args", [
    ("old.pbbak", "--encrypt"), ("old.pbbak", "--encrypt", "--key-out", "other.pbkey"), ("old.pbbak",),
    ("new.pbbak", "--encrypt", "--key-out", "old.pbkey"), ("new.pbbak", "--encrypt", "--key-out", "new.pbbak"), (".",),
], ids=["same-pair", "other-key", "plain-over-encrypted", "existing-key", "key-is-backup", "folder"])
def test_existing_backup_and_key_are_never_overwritten(used, args):
    root, env = used
    kept = _existing(root)
    refused = _run(env, *CREATE, *(arg if arg.startswith("--") else root / "out" / arg for arg in args))
    assert refused.returncode == 1 and "錯誤" in refused.stderr
    assert _content(root / "out") == kept


def test_output_inside_storage_is_refused_before_anything_is_written(used):
    root, env = used
    before = _content(root / "storage")
    for args in ([root / "storage" / "x.zip"], [root / "x.pbbak", "--encrypt", "--key-out", root / "storage" / "x.pbkey"]):
        refused = _run(env, *CREATE, *args)
        assert refused.returncode == 1 and "storage 目錄之外" in refused.stderr
    assert _content(root / "storage") == before and not (root / "x.pbbak").exists()


def test_plain_backup_may_reuse_a_name_but_only_after_it_is_complete(used, monkeypatch):
    """固定檔名的排程照樣可用；失敗時舊的備份不變。"""
    root, env = used
    kept = _existing(root)
    code = PAUSED.replace("return real(*args, **options)", "raise OSError(28, 'No space left on device')")
    failing = run_python(code.format(tool="backup", args=["create", str(root / "out" / "old.zip")]), env)
    _, errors = failing.communicate("\n", timeout=60)
    assert failing.returncode == 1 and "No space left" in errors and _content(root / "out") == kept
    assert _run(env, *CREATE, root / "out" / "old.zip").returncode == 0
    with zipfile.ZipFile(root / "out" / "old.zip") as archive:
        assert f"incoming/{OLD}" in archive.namelist()


# 寫到一半磁碟滿了：第一次寫入備份暫存檔之後失敗
DISK_FULL = """
import errno, sys
from app import backup
class Full:
    def __init__(self, sink): self.sink, self.left = sink, 200
    def write(self, data):
        if len(data) > self.left:
            raise OSError(errno.ENOSPC, 'No space left on device')
        self.left -= len(data)
        return self.sink.write(data)
    def __getattr__(self, name): return getattr(self.sink, name)
real = backup._write_archive
backup._write_archive = lambda sink, *args: real(Full(sink), *args)
sys.argv = ['backup', 'create', {target!r}, *{options!r}]
sys.exit(backup.main())
"""


@pytest.mark.parametrize("options", [[], ["--encrypt"]], ids=["plain", "encrypted"])
def test_disk_full_leaves_no_half_backup_and_no_orphan_key(used, options):
    root, env = used
    kept, before = _existing(root), _content(root / "storage")
    process = run_python(DISK_FULL.format(target=str(root / "out" / "new.pbbak"), options=options), env)
    output, errors = process.communicate(timeout=60)
    assert process.returncode == 1 and "No space left" in errors and "備份完成" not in output
    assert _content(root / "out") == kept and _content(root / "storage") == before
    assert _run(env, *CREATE, root / "out" / "new.pbbak", *options).returncode == 0  # 排除後可以用同一個檔名


@posix_only
def test_real_write_error_from_the_system(used):
    """不替換任何函式：由作業系統限制檔案大小，寫入備份時真的失敗。"""
    root, env = used
    (root / "storage" / "incoming" / "big.jpg").write_bytes(os.urandom(2 * 1024 * 1024))
    kept = _existing(root)
    code = (
        "import resource, signal, sys; from app import backup\n"
        "signal.signal(signal.SIGXFSZ, signal.SIG_IGN)\n"
        "resource.setrlimit(resource.RLIMIT_FSIZE, (1024 * 1024, 1024 * 1024))\n"
        f"sys.argv = ['backup', 'create', {str(root / 'out' / 'new.pbbak')!r}, '--encrypt']\n"
        "sys.exit(backup.main())"
    )
    process = run_python(code, env)
    _, errors = process.communicate(timeout=60)
    assert process.returncode == 1 and "File too large" in errors
    assert _content(root / "out") == kept


@pytest.mark.parametrize("how", ["killed", pytest.param("terminated", marks=posix_only)])
def test_backup_that_is_stopped_midway(used, how):
    root, env = used
    kept, before = _existing(root), _content(root / "storage")
    process = _paused(env, "backup", "create", root / "out" / "new.pbbak", "--encrypt")
    assert (root / "out" / "new.pbkey").exists()
    process.kill() if how == "killed" else process.send_signal(signal.SIGTERM)
    process.communicate(timeout=60)
    assert process.returncode != 0 and not (root / "out" / "new.pbbak").exists()
    left = {name for name in _content(root / "out") if name not in kept}
    if how == "terminated":
        assert left == set()  # 排程逾時或 kill：暫存與金鑰都清掉
    else:  # 強制結束來不及清：只會有暫存檔與沒有用到的金鑰，不會有看起來完整的備份
        assert all(re.fullmatch(r"new\.pbkey|\.new\.pbbak\..*\.tmp", name) for name in left)
    assert {name: data for name, data in _content(root / "out").items() if name in kept} == kept
    assert _content(root / "storage") == before
    assert _run(env, *CREATE, root / "out" / "next.pbbak", "--encrypt").returncode == 0  # 鎖已經釋放


def test_stopped_right_after_the_final_name_removes_both_files(used, monkeypatch):
    """備份剛換上正式檔名就被中斷：不可只刪掉金鑰，留下永遠解不開的備份。"""
    root, _ = used
    monkeypatch.setattr(backup, "STORAGE_DIR", root / "storage")
    real = os.replace

    def replace(source, destination):
        real(source, destination)
        if str(destination).endswith("new.pbbak"):
            raise KeyboardInterrupt

    monkeypatch.setattr(backup.os, "replace", replace)
    with pytest.raises(KeyboardInterrupt):
        backup._create_with_new_key(root / "new.pbbak", root / "new.pbkey", True)
    assert not list(root.glob("*new.pb*"))


def test_half_written_key_file_is_not_left_behind(tmp_path, monkeypatch):
    """不支援 hard link 的磁碟改用直接寫入；寫到一半失敗時不留下看起來有效的金鑰檔。"""
    def no_link(*_args, **_options):
        raise OSError(95, "Operation not supported")

    calls = []

    def fsync(_fd):
        calls.append(1)
        if len(calls) == 2:
            raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "link", no_link)
    monkeypatch.setattr(os, "fsync", fsync)
    with pytest.raises(OSError):
        save_new_key_file(tmp_path / "k.pbkey", build_key_file(new_backup_key()))
    assert not list(tmp_path.iterdir())
    save_new_key_file(tmp_path / "k.pbkey", build_key_file(new_backup_key()))
    parse_key_file((tmp_path / "k.pbkey").read_bytes())


def test_file_that_disappears_is_only_tolerated_while_the_service_runs(tmp_path):
    (tmp_path / "storage" / "incoming").mkdir(parents=True)
    for name in "ab":
        (tmp_path / "storage" / "incoming" / name).write_bytes(b"photo")

    def remove(*_args):
        (tmp_path / "storage" / "incoming" / "b").unlink(missing_ok=True)

    with pytest.raises(ValueError, match="不見了"):
        backup.create_backup(tmp_path / "off.zip", tmp_path / "storage", progress=remove, offline=True)
    assert not list(tmp_path.glob("*off.zip*"))
    (tmp_path / "storage" / "incoming" / "b").write_bytes(b"photo")
    backup.create_backup(tmp_path / "on.zip", tmp_path / "storage", progress=remove)
    with zipfile.ZipFile(tmp_path / "on.zip") as archive:
        assert "incoming/b" not in archive.namelist()


def test_folder_that_cannot_be_read_is_an_error_not_an_empty_folder(tmp_path, monkeypatch):
    (tmp_path / "storage" / "incoming").mkdir(parents=True)
    real = os.scandir

    def scandir(path):
        if Path(path).name == "incoming":
            raise PermissionError(13, "Permission denied", str(path))
        return real(path)

    monkeypatch.setattr(os, "scandir", scandir)
    with pytest.raises(PermissionError):
        backup.create_backup(tmp_path / "b.zip", tmp_path / "storage")
    assert not (tmp_path / "b.zip").exists()


# ── 清除資料 ─────────────────────────────────────────────────

def _seed(root: Path) -> dict:
    """每個設定檔與資料夾都放一個檔案，另外放不屬於這個程式的檔案。"""
    storage = root / "storage"
    names = [path.relative_to(config.STORAGE_DIR).as_posix() for _, files, _ in clear_data._GROUPS for path in files]
    names += [f"{path.relative_to(config.STORAGE_DIR).as_posix()}/x.bin" for _, _, folders in clear_data._GROUPS for path in folders]
    for name in names:
        (storage / name).parent.mkdir(exist_ok=True)
        (storage / name).write_bytes(b"old data")
    (storage / "mine.txt").write_text("keep")
    (root / "private" / config.TUNNEL_STATE_FILE_NAME).write_text("{}")
    (root / "private" / config.TUNNEL_STATE_FILE_NAME).chmod(0o600)
    (root / ".storage-pre-restore-1").mkdir(exist_ok=True)
    (root / ".storage-pre-restore-1" / "photo.jpg").write_bytes(b"kept")
    return {name: b"old data" for name in names}


def test_clearing_removes_everything_listed_and_keeps_the_rest(used):
    root, env = used
    seeded = _seed(root)
    key, logs = (root / "private" / config.MFA_KEY_FILE_NAME).read_bytes(), _content(root / "logs")
    done = _run(env, *CLEAR)
    assert done.returncode == 0, done.stderr
    left = _content(root / "storage")
    assert left == {"photo_codes.json": b"{}", "mine.txt": b"keep"} and not set(seeded) & set(left)
    assert str((root / "storage").resolve()) in done.stdout  # 顯示服務實際使用的位置
    assert "mine.txt" in done.stdout and ".storage-pre-restore-1" in done.stdout
    # 不可復原的主金鑰、日誌與還原前的資料保留；通道的授權與確認紀錄清掉
    assert (root / "private" / config.MFA_KEY_FILE_NAME).read_bytes() == key
    assert {name: _content(root / "logs")[name] for name in logs} == logs
    assert (root / ".storage-pre-restore-1" / "photo.jpg").read_bytes() == b"kept"
    assert not (root / "private" / config.TUNNEL_STATE_FILE_NAME).exists()
    assert not (root / "private" / config.SETTINGS_RECORD_FILE_NAME).exists()
    with _service(env) as (process, url):
        assert httpx.get(f"{url}/health/ready").status_code == 200
        assert httpx.get(f"{url}/api/photo/HJKMNP").status_code == 404
    assert "系統參數設定檔不見了" not in "".join(process.lines)


@pytest.mark.parametrize("answer", ["N\n", "\n", "", "yes\n"])
def test_cancelling_changes_nothing(used, answer):
    root, env = used
    _seed(root)
    before = _content(root)
    done = _run(env, "app.clear_data", answer=answer)
    assert done.returncode == clear_data.CANCELLED and "沒有改變任何資料" in done.stdout
    assert _content(root) == before


def test_new_computer_without_any_data(tmp_path):
    env = _environment(tmp_path)
    done = _run(env, *CLEAR)
    assert done.returncode == 0, done.stderr
    assert _content(tmp_path / "storage") == {"photo_codes.json": b"{}"} and not (tmp_path / "private").exists()


def test_file_that_cannot_be_deleted_is_reported_as_a_failure(used):
    root, env = used
    _seed(root)
    stuck = root / "storage" / config.NGROK_CONFIG_FILE.name
    stuck.unlink()
    (stuck / "inside").mkdir(parents=True)  # 是資料夾，unlink 會失敗
    done = _run(env, *CLEAR)
    assert done.returncode == 1 and config.NGROK_CONFIG_FILE.name in done.stderr and "已清除" not in done.stdout
    assert not (root / "storage" / "accounts.json").exists()  # 其他項目照樣清完
    (stuck / "inside").rmdir()
    stuck.rmdir()
    assert _run(env, *CLEAR).returncode == 0


def test_clearing_killed_midway_can_be_run_again(used):
    root, env = used
    _seed(root)
    process = run_python(
        "import sys; from app import clear_data\n"
        "real = clear_data._unlink\n"
        "def unlink(path):\n"
        "    if path.name == 'accounts.json': print('paused', flush=True); sys.stdin.readline()\n"
        "    real(path)\n"
        "clear_data._unlink = unlink\n"
        "sys.exit(clear_data.main(['--yes']))", env)
    assert process.stdout.readline().strip() == "paused"
    assert "指令列清除資料正在進行" in _refused_start(env)
    process.kill()
    process.communicate()
    left = _content(root / "storage")
    # 帳號與存取限制最後才刪；通道授權與憑證已經先清掉
    assert {"accounts.json", config.SYSTEM_SETTINGS_FILE.name} <= set(left) and config.NGROK_CONFIG_FILE.name not in left
    assert not (root / "private" / config.TUNNEL_STATE_FILE_NAME).exists()
    assert _run(env, *CLEAR).returncode == 0
    assert set(_content(root / "storage")) == {"photo_codes.json", "mine.txt"}


def test_a_different_protected_folder_is_refused(used):
    root, env = used
    before = _content(root / "storage")
    refused = _run({**env, "MFA_SECRETS_DIR": str(root / "elsewhere")}, *CLEAR)
    assert refused.returncode == 1 and "MFA_SECRETS_DIR" in refused.stderr and _content(root / "storage") == before
    (root / "broken").write_text("not a folder")
    refused = _run({**env, "MFA_SECRETS_DIR": str(root / "broken")}, *CLEAR)
    assert refused.returncode == 1 and "不要刪除" in refused.stderr and _content(root / "storage") == before


@posix_only
def test_links_to_other_places_are_not_followed(used):
    root, env = used
    outside = root / "outside"
    outside.mkdir()
    (outside / "mine.jpg").write_bytes(b"keep")
    thumbs = root / "storage" / "incoming" / "link.jpg"
    thumbs.symlink_to(outside / "mine.jpg")
    assert _run(env, *CLEAR).returncode == 0  # 只刪除連結本身
    assert not thumbs.is_symlink() and (outside / "mine.jpg").read_bytes() == b"keep"
    (root / "storage" / "incoming").rmdir()
    (root / "storage" / "incoming").symlink_to(outside)
    refused = _run(env, *CLEAR)
    assert refused.returncode == 1 and "是連結" in refused.stderr and (outside / "mine.jpg").exists()


@posix_only
def test_storage_reached_through_a_link_is_the_same_storage(used):
    root, env = used
    (root / "alias").symlink_to(root / "storage")
    other = {**env, "PB_TEST_STORAGE_DIR": str(root / "alias")}
    with _service(env):
        assert "網站服務正在使用這份資料" in _run(other, *CLEAR).stderr
        assert "網站服務正在使用這份資料" in _run(other, *CREATE, root / "x.zip").stderr
    done = _run(other, *CLEAR)
    assert done.returncode == 0 and str((root / "storage").resolve()) in done.stdout
    assert set(_content(root / "storage")) == {"photo_codes.json"}


def test_every_role_has_its_own_message():
    assert set(storage_lock._OFFLINE) == {storage_lock.RESTORE, storage_lock.BACKUP, storage_lock.CLEAR}
    assert config.STORAGE_DIR / persistence.DAMAGED_DIR_NAME in {folder for _, _, folders in clear_data._GROUPS for folder in folders}
