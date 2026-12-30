"""還原的一致性：歷史紀錄來源不同時保留永久停用；公開相簿不會因為還原而重新公開。"""
import hashlib
import json
import zipfile

import pytest

from app import backup, config, gallery_restore, pickup_access, pickup_codes, pickup_records, site_settings
from pickup_helpers import name_of, shop, writes  # noqa: F401 — fixture 由 pytest 依名稱取用
from test_pickup_revocation import A, B, C, LEDGER, _fresh_host, _open_all, _reissue, _revoke, archived, used  # noqa: F401

D, E = name_of(20), name_of(21)
HIDDEN = config.GALLERY_HIDDEN_FILE.name


def _restore(shop, archive):  # noqa: F811
    notices = []
    backup.restore_backup(archive, config.STORAGE_DIR, notices=notices)
    site_settings.clear_cache()
    shop.restart()
    return notices


def _delete(shop, *names):  # noqa: F811
    for name in names:
        (config.INCOMING_DIR / name).unlink()
    pickup_codes.forget_codes(names)


def _save_backup(shop, name):  # noqa: F811
    backup.create_backup(shop.root / name, config.STORAGE_DIR)
    return shop.root / name


# ── 歷史紀錄來源不同 ──────────────────────────────────────

@pytest.fixture
def waiting(archived, writes):  # noqa: F811
    """主機甲：備份 older → 停用 A、補發 B（歷史紀錄寫不進去）→ 刪除 A、B → 備份 newer。甲的歷史紀錄之後不再使用。"""
    archived.older = archived.archive
    writes.broken = {LEDGER}
    _revoke(A)
    archived.new_b = _reissue(B)
    _delete(archived, A, B)
    archived.newer = _save_backup(archived, "newer.zip")
    writes.broken = set()
    archived.writes = writes
    return archived


def _other_host(shop, state, monkeypatch):  # noqa: F811
    """主機乙：已有自己的照片、歷史紀錄與停用過的碼。"""
    _fresh_host(shop)
    if state == "new":
        return []
    shop.restart()
    ended = [shop.take(D), shop.take(E)]
    if state == "waiting":
        shop.writes.broken = {LEDGER}
    elif state == "full":
        monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", pickup_access._ledger.size + 40)
    _revoke(D)
    _delete(shop, D, E)
    shop.writes.broken = set()
    ledger = shop.private / LEDGER
    if state == "damaged":
        ledger.write_bytes(ledger.read_bytes()[:50])
    elif state == "missing":
        ledger.unlink()
    return ended[:1] if state in ("complete", "waiting", "full") else []  # 其他情況證據已經不在


@pytest.mark.parametrize("state", ["new", "complete", "waiting", "full", "damaged", "missing"])
def test_revocations_waiting_in_a_backup_survive_on_any_host(waiting, monkeypatch, caplog, state):
    ended = _other_host(waiting, state, monkeypatch)
    before = pickup_access._ledger.encoded_key()
    notices = _restore(waiting, waiting.newer)
    if ended:
        assert pickup_access._ledger.encoded_key() == before  # 目前主機的歷史沒有被換掉
    for turn in range(2):  # 新舊備份交替還原，每次都全部開放並重新啟動
        assert not pickup_access.history_complete() and any("歷史取件碼紀錄不完整" in text for text in notices)
        for code in (waiting.codes[A], waiting.codes[B], *ended):
            assert pickup_access.code_used(code)
        notices = _restore(waiting, waiting.older)
        assert any("先暫停" in text for text in notices) is (turn == 0)  # C 開放過之後，還原同一張不必再確認
        _open_all()
        waiting.restart()
        assert not any(waiting.usable(code) for code in (waiting.codes[A], waiting.codes[B], waiting.new_b, *ended))
        assert waiting.usable(waiting.codes[C]) and waiting.record(A)["state"] == waiting.record(B)["state"] == "revoked"
        notices = _restore(waiting, waiting.newer)
    text = caplog.text + "".join(notices)
    assert not [code for code in (*waiting.codes.values(), waiting.new_b, *ended) if code in text]
    assert pickup_access._ledger.encoded_key() not in text


@pytest.mark.parametrize("broken", [{LEDGER}, set()])
def test_records_of_other_histories_pass_through_a_second_backup(waiting, broken):
    """乙也寫不進歷史紀錄時，甲的停用跟著乙的備份到丙；乙先刪除照片、清空並重新啟動也一樣。"""
    _fresh_host(waiting)
    waiting.restart()
    waiting.take(D)
    waiting.writes.broken = broken
    _restore(waiting, waiting.newer)
    waiting.restart()
    second = _save_backup(waiting, "second.zip")
    if not broken:
        waiting.writes.broken = set()
        _delete(waiting, C)
        pickup_access.clear()
    else:
        waiting.writes.broken = set()
        _fresh_host(waiting)
        _restore(waiting, second)
    waiting.restart()
    _restore(waiting, waiting.older)
    _open_all()
    waiting.restart()
    assert not waiting.usable(waiting.codes[A]) and not waiting.usable(waiting.codes[B]) and waiting.usable(waiting.codes[C])


def test_clearing_with_a_full_history_keeps_records_of_other_histories(waiting, monkeypatch):
    _fresh_host(waiting)
    waiting.restart()
    waiting.take(D)
    monkeypatch.setattr(config, "PICKUP_LEDGER_MAX_BYTES", pickup_access._ledger.size + 60)
    _restore(waiting, waiting.newer)
    assert pickup_access._data.other_records
    for path in config.INCOMING_DIR.iterdir():
        path.unlink()
    pickup_access.clear()
    waiting.restart()
    assert pickup_access.code_used(waiting.codes[A])
    _restore(waiting, waiting.older)
    _open_all()
    waiting.restart()
    assert not waiting.usable(waiting.codes[A]) and waiting.usable(waiting.codes[C])


def test_history_is_not_reported_complete_after_waiting_records_were_lost(archived, writes):  # noqa: F811
    """歷史紀錄寫不進去，停用只在授權檔；授權檔之後又損壞：不能說歷史是完整的，其餘先暫停。"""
    writes.broken = {LEDGER}
    _revoke(A)
    writes.broken = set()
    config.PICKUP_ACCESS_FILE.write_text("{", encoding="utf-8")
    archived.restart()
    assert not pickup_access.history_complete() and not any(archived.usable(code) for code in archived.codes.values())


def test_complete_history_stays_complete_on_the_same_host(archived):
    _revoke(A)
    _delete(archived, A)
    assert not any("不完整" in text for text in _restore(archived, archived.archive))
    assert pickup_access.history_complete() and archived.record(A)["state"] == "revoked"
    archived.restart()
    assert pickup_access.history_complete() and not archived.usable(archived.codes[A])


@pytest.mark.parametrize("others", [{"bad": {}}, {"QQ==": {}}, [], {"A" * 43 + "=": {"f": ["x", None, None]}}])
def test_malformed_records_of_other_histories_are_damage(others):
    with pytest.raises(ValueError):
        pickup_records.check_others(others)


# ── 公開相簿 ───────────────────────────────────────────────

def _gallery(enabled):
    config.GALLERY_CONFIG_FILE.write_text(json.dumps({"enabled": enabled, "watermark_text": "x"}), encoding="utf-8")
    site_settings.clear_cache()


@pytest.fixture
def album(used):  # noqa: F811
    """A、B 公開，C 在備份時就已隱藏；公開相簿開啟中。"""
    _gallery(True)
    site_settings.set_gallery_hidden(C, True)
    used.archive = _save_backup(used, "album.zip")
    used.photos = {name: (config.INCOMING_DIR / name).read_bytes() for name in (A, B, C)}
    return used


def _hidden():
    site_settings.clear_cache()
    return set(site_settings.load_gallery_hidden())


def test_photo_hidden_after_the_backup_stays_hidden_on_the_same_host(album):
    _revoke(A)
    site_settings.hide_from_gallery([A])
    for _ in range(2):
        notices = _restore(album, album.archive)
        assert _hidden() == {A, C}  # B 沒有改變，仍然公開
        assert site_settings.load_gallery_config()["enabled"] is True
    assert any("1 張照片在備份之後才隱藏" in text for text in notices)
    assert album.photos == {name: (config.INCOMING_DIR / name).read_bytes() for name in (A, B, C)}


def test_usable_pickup_or_a_new_code_does_not_publish_the_photo(album):
    site_settings.hide_from_gallery([A, B])
    _restore(album, album.archive)
    assert album.usable(album.codes[A]) and _hidden() == {A, B, C}
    _reissue(A)
    album.restart()
    assert _hidden() == {A, B, C}


@pytest.mark.parametrize("gone", ["deleted", "replaced", "cleared", "other-host"])
def test_photos_that_cannot_be_matched_are_hidden(album, gone):
    if gone == "deleted":
        _revoke(A)
        site_settings.hide_from_gallery([A])
        _delete(album, A)
        site_settings.forget_gallery_hidden([A])
    elif gone == "replaced":
        album.overwrite(A, b"another photo")
    elif gone == "cleared":
        for path in config.INCOMING_DIR.iterdir():
            path.unlink()
        pickup_access.clear()
        config.GALLERY_HIDDEN_FILE.unlink()
    else:
        _fresh_host(album)
    notices = _restore(album, album.archive)
    assert _hidden() == ({A, C} if gone in ("deleted", "replaced") else {A, B, C})
    assert site_settings.load_gallery_config()["enabled"] is (gone != "other-host")  # 新主機的相簿原本就是關閉的
    assert any("無法確認目前是否允許公開" in text for text in notices)
    assert album.photos == {name: (config.INCOMING_DIR / name).read_bytes() for name in (A, B, C)}
    _open_all()  # 開放取件不影響公開相簿
    assert A in _hidden()


def _without(album, *names, content=None):
    """去掉或換掉備份裡的檔案，例如舊格式的備份沒有授權檔。"""
    path = album.root / "edited.zip"
    with zipfile.ZipFile(album.archive) as source, zipfile.ZipFile(path, "w") as target:
        files = {item.filename: source.read(item) for item in source.infolist()}
        manifest_name = next(name for name in files if name.endswith("manifest.json"))
        manifest = json.loads(files[manifest_name])
        for name in names:
            files.pop(name), manifest["files"].pop(name)
        for name, data in (content or {}).items():
            files[name] = data
            manifest["files"][name] = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        files[manifest_name] = json.dumps(manifest).encode()
        for name, data in files.items():
            target.writestr(name, data)
    return path


def test_old_backups_without_records_follow_the_same_rule(album):
    legacy = _without(album, config.PICKUP_ACCESS_FILE.name, HIDDEN)
    site_settings.hide_from_gallery([A])
    _restore(album, legacy)
    assert _hidden() == {A, C}  # 目前主機的狀態；B 是同一張、目前公開
    _fresh_host(album)
    _restore(album, legacy)
    assert _hidden() == {A, B, C}


@pytest.mark.parametrize("where", ["host", "backup"])
def test_unreadable_list_hides_everything(album, where):
    archive = album.archive
    if where == "host":
        config.GALLERY_HIDDEN_FILE.write_text("{", encoding="utf-8")
    else:
        archive = _without(album, content={HIDDEN: b"{"})
    _restore(album, archive)
    assert _hidden() == {A, B, C}


def test_closed_gallery_stays_closed(album):
    _gallery(False)
    notices = _restore(album, album.archive)
    assert site_settings.load_gallery_config() == {"enabled": False, "watermark_text": "x"}
    assert any("維持關閉" in text for text in notices)


@pytest.mark.parametrize("fails", ["gallery", "swap"])
def test_failed_restore_changes_neither_the_gallery_nor_the_pickups(album, monkeypatch, fails):
    _revoke(A)
    site_settings.hide_from_gallery([A])
    files = (config.GALLERY_HIDDEN_FILE, config.GALLERY_CONFIG_FILE, config.PICKUP_ACCESS_FILE)
    before = [path.read_bytes() for path in files]

    def fail(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(*((gallery_restore.persistence, "atomic_write_json") if fails == "gallery" else (backup, "_swap_with_journal")), fail)
        with pytest.raises((OSError, ValueError)):
            backup.restore_backup(album.archive, config.STORAGE_DIR)
    assert [path.read_bytes() for path in files] == before
    album.restart()
    assert _hidden() == {A, C} and not album.usable(album.codes[A]) and album.usable(album.codes[B])
