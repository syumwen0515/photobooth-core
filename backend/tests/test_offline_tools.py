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

from app import backup, backup_outputs, clear_data, config, persistence, storage_lock
from app.backup_crypto import new_backup_key
from app.backup_keys import build_key_file, parse_key_file, save_new_key_file
from mfa_helpers import BACKEND, run_python
from test_storage_lock import (  # noqa: F401
    confirm_upgrade,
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
owner, name = {{'backup': (backup, '_write_archive'), 'clear': (clear_data, 'cancel_tunnel_approval')}}[{tool!r}]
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
    """由目前版本的服務啟動過、有帳號與主金鑰，admin 也確認過第一次升級的主機。"""
    root, env = host
    with _service(env):
        pass
    confirm_upgrade(env)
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
    # 清除時取件碼已記入歷史：照片與取件碼都回來，但取件先暫停，等 admin 確認
    old_access, new_access = (json.loads(content.pop("pickup_access.json")) for content in (before, after))
    codes = json.loads(before.pop("photo_codes.json"))
    # 清除之後無法確認照片目前是否允許公開，先從公開相簿隱藏；其他檔案都和備份時相同
    assert "gallery_hidden.json" not in before and sorted(json.loads(after.pop("gallery_hidden.json"))) == sorted(
        name.removeprefix("incoming/") for name in before if name.startswith("incoming/") and name.count("/") == 1)
    assert json.loads(after.pop("photo_codes.json")) == {} and after == before
    assert {new_access["photos"][grant["photo_id"]]["file"]: grant["code"] for grant in new_access["grants"].values()} == codes
    assert {grant["state"] for grant in old_access["grants"].values()} == {"active"}
    assert {grant["state"] for grant in new_access["grants"].values()} == {"held"}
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
    ("old.zip",), ("old.zip", "--encrypt"), ("new.pbkey", "--encrypt"), ("new.zip", "--encrypt", "--key-out", "old.zip"),
], ids=["same-pair", "other-key", "plain-over-encrypted", "existing-key", "key-is-backup", "folder",
        "plain", "encrypted-over-plain", "key-has-the-same-name", "key-over-plain"])
def test_existing_backup_and_key_are_never_overwritten(used, args):
    root, env = used
    kept = _existing(root)
    refused = _run(env, *CREATE, *(arg if arg.startswith("--") else root / "out" / arg for arg in args))
    assert refused.returncode == 1 and "錯誤" in refused.stderr
    assert _content(root / "out") == kept


# ── 輸出位置（backup_outputs.py）─────────────────────────────

def _damaged_copies(folder: Path) -> list:
    """看起來像備份、但不能還原的檔案。"""
    good = (folder / "old.zip").read_bytes()
    photo = good.index(b"photo-data") if b"photo-data" in good else 200
    contents = {
        "cut.zip": good[:-30], "changed.zip": good[:photo] + bytes([good[photo] ^ 1]) + good[photo + 1:],
        "junk-in-front.zip": b"x" * 10 + good, "empty.zip": b"",
    }
    for name, content in contents.items():
        (folder / name).write_bytes(content)
    with zipfile.ZipFile(folder / "photos.zip", "w") as archive:  # 別的程式做的 ZIP
        archive.writestr("holiday.jpg", b"mine")
    with zipfile.ZipFile(folder / "wrong-hash.zip", "w") as archive:
        archive.writestr("incoming/a.jpg", b"evil")
        archive.writestr(backup._MANIFEST_PATH, json.dumps(
            {"format_version": 1, "files": {"incoming/a.jpg": {"size": 4, "sha256": "0" * 64}}}))
    return [*contents, "photos.zip", "wrong-hash.zip"]


def test_overwrite_only_replaces_a_verified_plain_backup(used):
    root, env = used
    _existing(root)
    out = root / "out"
    names = [*_damaged_copies(out), "old.pbbak", "old.pbkey", "notes.txt", "key-copy.json"]
    (out / "notes.txt").write_text("不是備份", encoding="utf-8")
    (out / "key-copy.json").write_bytes((root / "private" / config.MFA_KEY_FILE_NAME).read_bytes())  # 另外保存的主金鑰
    kept = _content(out)
    for name in names:
        for options in ([], ["--overwrite"]):
            refused = _run(env, *CREATE, out / name, *options)
            assert refused.returncode == 1 and "不會覆蓋" in refused.stderr, (name, options, refused)
            assert _content(out) == kept
    refused = _run(env, *CREATE, out / "old.zip", "--overwrite", "--encrypt")
    assert refused.returncode == 1 and "--overwrite" in refused.stderr and _content(out) == kept
    # 完整的未加密備份可以取代，而且新的可以還原
    done = _run(env, *CREATE, out / "old.zip", "--overwrite")
    assert done.returncode == 0, done.stderr
    after = _content(out)
    assert after.pop("old.zip") != kept.pop("old.zip") and after == kept
    photo = root / "storage" / "incoming" / OLD
    content = photo.read_bytes()
    photo.unlink()
    assert _restore(env, out / "old.zip").returncode == 0 and photo.read_bytes() == content


def test_overwrite_of_a_name_that_does_not_exist_yet(used):
    """同一行排程指令，第一次執行也要能用。"""
    root, env = used
    for _ in range(2):
        assert _run(env, *CREATE, root / "daily.zip", "--overwrite").returncode == 0
        assert OLD in str(zipfile.ZipFile(root / "daily.zip").namelist())


RESERVED = {
    "protected-new": "private/new.zip", "protected-key": f"private/{config.MFA_KEY_FILE_NAME}", "protected": "private",
    "protected-lock": f"private{config.MFA_CREATION_LOCK_SUFFIX}", "logs": "logs/new.zip", "web-work": "work/new.zip",
    "password": "password.txt", "tools": "bin/new.zip", "previous": ".storage-pre-restore-1/new.zip",
    "lock": ".storage.lock", "journal": ".storage.restoring.json", "restore-work": ".storage.restore-work/a/new.zip",
    "storage": "storage/new.zip", "account": "storage/accounts.json", "dots": "out/../private/new.zip",
}


@pytest.mark.parametrize("name", list(RESERVED.values()), ids=list(RESERVED))
def test_reserved_places_are_refused_for_backup_and_key(used, name):
    root, env = used
    env = {**env, "LOG_DIR": str(root / "logs"), "BACKUP_WORK_DIR": str(root / "work"), "CLOUDFLARED_BIN_DIR": str(root / "bin"),
           "PB_INITIAL_ADMIN_PASSWORD_FILE": str(root / "password.txt")}
    (root / "out").mkdir()
    before = _content(root)
    for args in ([root / name], [root / name, "--overwrite"], [root / "out" / "n.pbbak", "--encrypt", "--key-out", root / name]):
        refused = _run(env, *CREATE, *args)
        assert refused.returncode == 1 and re.search("放在別處|storage 目錄之外", refused.stderr), refused
        assert _content(root) == before


def _link(link: Path, target: Path) -> None:
    """Windows 用 junction（不需要特別權限），其他系統用符號連結。"""
    if os.name == "nt":
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target)


def test_links_do_not_lead_around_the_rules(used):
    root, env = used
    kept = _existing(root)
    _link(root / "way", root / "private")
    _link(root / "other", root / "out")
    protected = _content(root / "private")
    for target, message in ((root / "way" / "new.zip", "MFA_SECRETS_DIR"), (root / "way", "是連結"),
                            (root / "other" / "old.zip", "不會覆蓋")):
        refused = _run(env, *CREATE, target)
        assert refused.returncode == 1 and message in refused.stderr, refused
    refused = _run(env, *CREATE, root / "out" / "x.pbbak", "--encrypt", "--key-out", root / "other" / "x.pbbak")
    assert refused.returncode == 1 and "同一路徑" in refused.stderr
    assert _content(root / "private") == protected and _content(root / "out") == kept
    assert _run(env, *CREATE, root / "other" / "new.zip").returncode == 0  # 經過連結的一般資料夾照樣可用
    assert (root / "out" / "new.zip").exists()


@posix_only
def test_a_link_as_the_file_name_is_refused(used):
    root, env = used
    kept = _existing(root)
    (root / "daily.zip").symlink_to(root / "out" / "old.zip")
    (root / "dangling.zip").symlink_to(root / "out" / "nothing.zip")
    for name in ("daily.zip", "dangling.zip"):
        refused = _run(env, *CREATE, root / name, "--overwrite")
        assert refused.returncode == 1 and "是連結" in refused.stderr
    assert _content(root / "out") == kept and (root / "daily.zip").is_symlink()


def test_hard_links_keep_their_content(used):
    """輪替時以硬連結保留舊備份：取代一個名稱，另一個名稱的內容不變。金鑰的硬連結仍然是金鑰。"""
    root, env = used
    kept = _existing(root)
    os.link(root / "out" / "old.zip", root / "out" / "yesterday.zip")
    os.link(root / "private" / config.MFA_KEY_FILE_NAME, root / "out" / "linked.zip")
    try:
        assert _run(env, *CREATE, root / "out" / "linked.zip", "--overwrite").returncode == 1
        assert os.path.samefile(root / "out" / "linked.zip", root / "private" / config.MFA_KEY_FILE_NAME)
    finally:
        (root / "out" / "linked.zip").unlink()
    assert _run(env, *CREATE, root / "out" / "old.zip", "--overwrite").returncode == 0
    assert (root / "out" / "yesterday.zip").read_bytes() == kept["old.zip"] != (root / "out" / "old.zip").read_bytes()


def test_names_that_differ_only_in_case(used):
    root, env = used
    (root / "out").mkdir()
    before = _content(root)
    for name in (".STORAGE.restoring.json", ".Storage.Restore-Work/x.zip"):  # 還不存在的位置，不分大小寫都不能用
        assert "放在別處" in _run(env, *CREATE, root / name).stderr
    refused = _run(env, *CREATE, root / "out" / "a.PBKEY", "--encrypt")
    assert refused.returncode == 1 and "同一路徑" in refused.stderr
    if (root / "PRIVATE").exists():  # 不分大小寫的磁碟
        assert "MFA_SECRETS_DIR" in _run(env, *CREATE, root / "PRIVATE" / "x.zip").stderr
    assert _content(root) == before


@pytest.mark.skipif(os.name != "nt", reason="只有 Windows 有裝置名稱與資料流")
@pytest.mark.parametrize("name", ["nul", "con.zip", "old.zip:hidden", "old.pbkey."])
def test_windows_special_names(used, name):
    root, env = used
    kept = _existing(root)
    assert _run(env, *CREATE, f"{root}\\out\\{name}").returncode == 1
    assert _content(root / "out") == kept


# 停在已經檢查過輸出位置、正要取得使用權的地方
WAITING = """
import sys
from app import backup, storage_lock
real = storage_lock._acquire
def waiting(*args):
    print('paused', flush=True)
    sys.stdin.readline()
    return real(*args)
storage_lock._acquire = waiting
sys.argv = ['backup', *{args!r}]
sys.exit(backup.main())
"""


def _fail(process) -> str:
    _, errors = process.communicate("\n", timeout=60)
    assert process.returncode == 1, errors
    return errors


@pytest.mark.parametrize("code", ["waiting", "writing"])
@pytest.mark.parametrize("change", ["new-file", "key", "replaced", "removed", "same-size"])
def test_destination_that_changes_before_the_backup_is_finished(used, code, change):
    """等待使用權，或正在寫入備份時，別人改變了目的地：別人的檔案保留，不當成成功。"""
    root, env = used
    _existing(root)
    out = root / "out"
    args = {"new-file": ["new.zip"], "key": ["new.pbbak", "--encrypt"]}.get(change, ["old.zip", "--overwrite"])
    args = ["create", str(out / args[0]), *args[1:]]
    process = run_python((WAITING if code == "waiting" else PAUSED).format(tool="backup", args=args), env)
    assert process.stdout.readline().strip() == "paused", process.communicate()
    target = {"new-file": "new.zip", "key": "new.pbkey"}.get(change, "old.zip")
    if change == "removed":
        (out / target).unlink()
    elif change == "same-size":
        content = bytearray((out / target).read_bytes())
        content[-1:] = b"x"
        content[60:64] = b"xxxx"
        (out / target).write_bytes(content)
    else:
        (out / "theirs").write_bytes(b"someone else")
        os.replace(out / "theirs", out / target)
    theirs = {name: data for name, data in _content(out).items() if not name.endswith(".tmp")}
    if change == "key" and code == "writing":  # 自己寫的金鑰已經被換掉：備份雖然完成，對方的檔案不變
        process.communicate("\n", timeout=60)
        assert (out / "new.pbkey").read_bytes() == b"someone else"
        return
    if change == "removed" and code == "waiting":  # 開始前就不在了，等於建立新的
        _finish(process)
        assert zipfile.ZipFile(out / target).testzip() is None
        return
    assert "錯誤" in _fail(process)
    assert _content(out) == theirs


def test_two_backups_to_the_same_name(used, tmp_path):
    """兩份 storage 各有自己的鎖，可以真正同時備份到同一個檔名：只有一個成功，內容完整。"""
    root, env = used
    other = tmp_path / "other"
    for name in ("storage", "private"):
        (other / name).mkdir(parents=True, mode=0o700)
    (other / "storage" / "incoming").mkdir()
    (other / "storage" / "incoming" / "other.jpg").write_bytes(b"other")
    second = {**env, "PB_TEST_STORAGE_DIR": str(other / "storage"), "MFA_SECRETS_DIR": str(tmp_path / "none")}
    for encrypt in ([], ["--encrypt"]):
        target = root / f"same{len(encrypt)}.zip"
        processes = [
            _paused(env, "backup", "create", target, *encrypt, *(["--key-out", root / "k1.pbkey"] if encrypt else [])),
            _paused(second, "backup", "create", target, *encrypt, *(["--key-out", root / "k2.pbkey"] if encrypt else [])),
        ]
        for process in processes:
            process.stdin.write("\n")
            process.stdin.flush()
        results = [process.communicate(timeout=60) for process in processes]
        codes = [process.returncode for process in processes]
        assert sorted(codes) == [0, 1], results
        winner = codes.index(0)
        photo = [OLD, "other.jpg"][winner]
        if encrypt:  # 留下的金鑰就是成功那一份的
            assert [path.name for path in root.glob("k?.pbkey")] == [f"k{winner + 1}.pbkey"]
            key = parse_key_file((root / f"k{winner + 1}.pbkey").read_bytes())[0]
            assert backup.inspect_backup(target, key, tmp_path / "w")["photo_count"] >= 1
        else:
            with zipfile.ZipFile(target) as archive:
                assert archive.testzip() is None and f"incoming/{photo}" in archive.namelist()
    assert not list(root.glob(".same*"))


@pytest.mark.parametrize("how", ["killed", "disk-full"])
def test_failed_overwrite_leaves_the_old_backup_restorable(used, how):
    root, env = used
    kept = _existing(root)
    target = root / "out" / "old.zip"
    if how == "killed":
        process = _paused(env, "backup", "create", target, "--overwrite")
        process.kill()
        process.communicate(timeout=60)
    else:
        process = run_python(DISK_FULL.format(target=str(target), options=["--overwrite"]), env)
        assert "No space left" in process.communicate(timeout=60)[1]
        assert _content(root / "out") == kept
    assert process.returncode != 0 and target.read_bytes() == kept["old.zip"]
    assert _restore(env, target).returncode == 0 and (root / "storage" / "incoming" / NEW).exists()


def test_disk_without_hard_links(tmp_path, monkeypatch):
    """exFAT 隨身碟：一樣不覆蓋，失敗時不留下占位的空檔案。"""
    def no_link(*_args, **_options):
        raise OSError(95, "Operation not supported")

    monkeypatch.setattr(os, "link", no_link)
    temporary, target = tmp_path / "t.tmp", tmp_path / "b.zip"
    temporary.write_bytes(b"new")
    backup_outputs._claim_and_replace(temporary, target)
    assert target.read_bytes() == b"new" and not temporary.exists()
    temporary.write_bytes(b"newer")
    with pytest.raises(ValueError, match="不會覆蓋"):
        backup_outputs.commit(temporary, target)
    assert target.read_bytes() == b"new"
    monkeypatch.setattr(backup_outputs.os, "replace", lambda *_a: (_ for _ in ()).throw(OSError(5, "I/O error")))
    with pytest.raises(OSError):
        backup_outputs._claim_and_replace(temporary, tmp_path / "c.zip")
    assert not (tmp_path / "c.zip").exists()


def test_cleanup_only_removes_its_own_file(tmp_path):
    (tmp_path / "a").write_bytes(b"mine")
    own = os.lstat(tmp_path / "a")
    (tmp_path / "b").write_bytes(b"theirs")
    os.replace(tmp_path / "b", tmp_path / "a")
    backup_outputs.remove_own(tmp_path / "a", own)
    assert (tmp_path / "a").read_bytes() == b"theirs"
    backup_outputs.remove_own(tmp_path / "a", os.lstat(tmp_path / "a"))
    backup_outputs.remove_own(tmp_path / "a", own)
    assert not (tmp_path / "a").exists()


def test_folder_that_is_swapped_for_a_link_while_writing(tmp_path):
    for name in ("storage/incoming", "out", "elsewhere"):
        (tmp_path / name).mkdir(parents=True)
    (tmp_path / "storage" / "incoming" / "a").write_bytes(b"photo")

    def swap(*_args):
        if not (tmp_path / "moved").exists():
            try:
                (tmp_path / "out").rename(tmp_path / "moved")
            except PermissionError:  # Windows：裡面有開啟中的檔案時不能改名，本來就換不掉
                pytest.skip("這個系統不允許在寫入途中更換資料夾")
            _link(tmp_path / "out", tmp_path / "elsewhere")

    with pytest.raises(ValueError, match="換成別的位置"):
        backup.create_backup(tmp_path / "out" / "b.zip", tmp_path / "storage", progress=swap)
    assert not list((tmp_path / "elsewhere").iterdir())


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
    failing = run_python(code.format(tool="backup", args=["create", str(root / "out" / "old.zip"), "--overwrite"]), env)
    _, errors = failing.communicate("\n", timeout=60)
    assert failing.returncode == 1 and "No space left" in errors and _content(root / "out") == kept
    assert _run(env, *CREATE, root / "out" / "old.zip", "--overwrite").returncode == 0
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
    real = backup_outputs.commit

    def commit(*args):
        real(*args)
        assert (root / "new.pbbak").exists()
        raise KeyboardInterrupt

    monkeypatch.setattr(backup_outputs, "commit", commit)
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
    assert set(storage_lock._OFFLINE) == {storage_lock.RESTORE, storage_lock.BACKUP, storage_lock.CLEAR, storage_lock.DOWNGRADE}
    assert config.STORAGE_DIR / persistence.DAMAGED_DIR_NAME in {folder for _, _, folders in clear_data._GROUPS for folder in folders}
