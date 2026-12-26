"""日誌與操作紀錄只讀新增的內容：結果必須與全部重讀相同。"""

import json
import os

import pytest

from app import append_log
from app.audit_log import AuditLog
from app.log_store import LogStore, Redactor


def _line(second, text):
    return f"[2026-12-26 10:00:{second:02d},000] INFO: {text}\n"


@pytest.fixture
def parsed(monkeypatch):
    """記錄每次實際解析的內容。"""
    chunks = []
    original = append_log.AppendOnlyFiles.__init__

    def init(self, parse):
        original(self, lambda chunk, items: (chunks.append(chunk), parse(chunk, items)))

    monkeypatch.setattr(append_log.AppendOnlyFiles, "__init__", init)
    return chunks


def _store(tmp_path, secrets=lambda: []):
    return LogStore(tmp_path, "photobooth.log", 1024, 2, "%(message)s", Redactor((), secrets))


def _texts(store, **kwargs):
    return [entry["text"].split("INFO: ")[-1] for entry in store.read(**kwargs)["entries"]]


def test_only_new_lines_are_parsed(tmp_path, parsed):
    store = _store(tmp_path)
    path = tmp_path / "photobooth.log"
    path.write_text(_line(1, "one"))
    assert _texts(store) == ["one"]
    assert _texts(store) == ["one"]
    with path.open("a") as fh:
        fh.write(_line(2, "two"))
    assert _texts(store) == ["one", "two"]
    # Windows 的文字檔換行是 CRLF
    assert [chunk.replace(b"\r\n", b"\n") for chunk in parsed] == [_line(1, "one").encode(), _line(2, "two").encode()]


def test_unfinished_line_and_continuation_are_joined_later(tmp_path):
    store = _store(tmp_path)
    path = tmp_path / "photobooth.log"
    path.write_text(_line(1, "one") + "[2026-12-26 10:00:02,000] INFO: tw")
    assert _texts(store) == ["one"]
    with path.open("a") as fh:
        fh.write("o\n")
    assert _texts(store) == ["one", "two"]
    with path.open("a") as fh:
        fh.write("    traceback\n")
    assert _texts(store) == ["one", "two\n    traceback"]


def test_rotation_keeps_already_read_files(tmp_path, parsed):
    store = _store(tmp_path)
    path = tmp_path / "photobooth.log"
    path.write_text(_line(1, "one"))
    store.read()
    os.replace(path, tmp_path / "photobooth.log.1")
    path.write_text(_line(2, "two"))
    assert _texts(store) == ["one", "two"]
    assert len(parsed) == 2
    # 最舊的一份被刪除後不再出現
    (tmp_path / "photobooth.log.1").unlink()
    assert _texts(store) == ["two"]


def test_replaced_file_is_read_again(tmp_path):
    store = _store(tmp_path)
    path = tmp_path / "photobooth.log"
    path.write_text(_line(1, "one"))
    store.read()
    path.write_text(_line(1, "other text that is longer") + _line(2, "two"))  # 同一個檔案編號、不同內容
    assert _texts(store) == ["other text that is longer", "two"]
    path.write_text(_line(3, "x"))
    assert _texts(store) == ["x"]


def test_new_secret_hides_text_that_was_already_read(tmp_path):
    secrets = []
    store = _store(tmp_path, lambda: secrets)
    (tmp_path / "photobooth.log").write_text(_line(1, "value topsecret1 from 203.0.113.9"))
    assert _texts(store) == ["value topsecret1 from 203.0.x.x"]
    assert _texts(store, hide_ips=False) == ["value topsecret1 from 203.0.113.9"]
    secrets.append("topsecret1")
    store.redactor.invalidate_secrets()
    assert _texts(store) == ["value *** from 203.0.x.x"]
    assert "topsecret1" not in store.export()


def test_paging_covers_every_record_once(tmp_path):
    store = _store(tmp_path)
    # 同一個時間戳有好幾筆，而且夾著被等級篩掉的紀錄
    lines = [f"[2026-12-26 10:00:{i // 7:02d},000] {'INFO' if i % 3 else 'DEBUG'}: n{i}\n" for i in range(60)]
    (tmp_path / "photobooth.log").write_text("".join(lines))
    seen, cursor = [], {}
    while True:
        page = store.read(min_level="INFO", limit=4, **cursor)
        seen = [entry["text"].split(": ")[-1] for entry in page["entries"]] + seen
        if not page["has_more"]:
            break
        cursor = page["cursor"]
    assert seen == [f"n{i}" for i in range(60) if i % 3]


def test_memory_is_released_when_nobody_is_viewing(tmp_path, parsed):
    store = _store(tmp_path)
    (tmp_path / "photobooth.log").write_text(_line(1, "one"))
    store.read()
    store.release_idle(3600)
    store.read()
    assert len(parsed) == 1
    store.release_idle(0)
    assert _texts(store) == ["one"]
    assert len(parsed) == 2


def test_audit_log_reads_only_new_entries_and_adds_english_names(tmp_path, parsed):
    names = {("POST", "/api/admin/reset"): "Reset system"}
    store = AuditLog(tmp_path, "audit.log", 1024 * 1024, 2, names)
    entry = {"actor": "admin", "ip": "", "method": "POST", "path": "/", "action": "系統重置", "status": 200}
    store.record(route="/api/admin/reset", **entry)
    store.record(route="/unknown", **entry)
    assert [e["action_en"] for e in store.read()["entries"]] == ["系統重置", "Reset system"]
    store.record(route="/api/admin/reset", **entry)
    assert [e["id"] for e in store.read(query="reset system")["entries"]] == [3, 1]
    assert [json.loads(chunk.splitlines()[0])["id"] for chunk in parsed] == [1, 3]
    # 檔案裡只存中文名稱：英文名稱改了也不必動舊紀錄
    assert "action_en" not in (tmp_path / "audit.log").read_text(encoding="utf-8")
