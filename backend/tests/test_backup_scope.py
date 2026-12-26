"""備份範圍：後來新增的功能資料都要進備份，還原後也要真正生效。"""
import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest
from starlette.requests import Request

from app import app_state, config, connection_settings, ngrok_manager, restore_flow
from app.backup import collect_backup_files, create_backup, restore_backup
from app.config import BACKUP_SENSITIVE_FILES, STORAGE_DIR, SYSTEM_SETTING_SPECS
from app.runtime_settings import RuntimeSettings

POLICY_YAML = "on_http_request:\n  - actions:\n      - type: deny\n"


def _storage_paths():
    """config 中所有位於 storage 內的檔案／目錄（每個功能的資料位置）。"""
    paths = {}
    for name, value in vars(config).items():
        if name.isupper() and isinstance(value, Path) and value != STORAGE_DIR:
            try:
                paths[name] = value.relative_to(STORAGE_DIR)
            except ValueError:
                continue
    return paths


def test_every_storage_feature_file_is_backed_up(tmp_path):
    storage = tmp_path / "storage"
    expected = set()
    for name, relative in _storage_paths().items():
        target = storage / relative
        if name.endswith("_DIR"):
            target = target / "sample.bin"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"x")
        if relative.parts[0] != "thumbs":
            expected.add(target.relative_to(storage).as_posix())
    # 確認新功能的資料檔都在 config 內有登記（有人改路徑時這裡會失敗）
    for name in ("system_settings.json", "ngrok_traffic_policy.yml", "templates.json", "photo_codes.json",
                 "index_text.json", "announcement_config.json", "favicon.ico", "selfie_config.json"):
        assert name in expected

    files, excluded = collect_backup_files(storage, include_sensitive=True)
    names = {path.relative_to(storage).as_posix() for path in files}
    assert names == expected
    assert excluded == []
    # 縮圖可重建，不進備份
    assert not any(name.startswith("thumbs/") for name in names)


def test_logs_and_work_dirs_stay_outside_storage():
    """日誌、操作紀錄、初始密碼檔與備份工作目錄刻意放在 storage 外：不進備份、不被還原覆蓋。"""
    for path in (config.LOG_DIR, config.BACKUP_WORK_DIR, config.INITIAL_ADMIN_PASSWORD_FILE):
        with pytest.raises(ValueError):
            path.resolve().relative_to(STORAGE_DIR.resolve())


def test_sensitive_names_point_at_real_storage_files():
    paths = {path.as_posix() for path in _storage_paths().values()}
    assert set(BACKUP_SENSITIVE_FILES) <= paths
    assert "ngrok_traffic_policy.yml" in BACKUP_SENSITIVE_FILES


def test_backup_without_sensitive_keeps_current_traffic_policy(tmp_path):
    storage = tmp_path / "storage"
    (storage / "incoming").mkdir(parents=True)
    (storage / "incoming" / "a.jpg").write_bytes(b"jpeg")
    (storage / "ngrok_traffic_policy.yml").write_text("# rules at backup time (with basic-auth)\n")
    (storage / "system_settings.json").write_text("{}")
    backup = create_backup(tmp_path / "b.zip", storage, include_sensitive=False)

    (storage / "ngrok_traffic_policy.yml").write_text(POLICY_YAML)
    restore_backup(backup, storage)
    assert (storage / "ngrok_traffic_policy.yml").read_text() == POLICY_YAML
    assert (storage / "system_settings.json").exists()


def _request(ip="203.0.113.5"):
    return Request({
        "type": "http", "method": "POST", "path": "/", "headers": [],
        "client": (ip, 1234), "server": ("photobooth.example", 443), "scheme": "https",
    })


@pytest.fixture
def settings(tmp_path):
    runtime = RuntimeSettings(SYSTEM_SETTING_SPECS, tmp_path / "system_settings.json", environ={})
    with patch.object(app_state, "runtime_settings", runtime):
        yield runtime


def test_restored_allowlist_that_locks_out_admin_is_reverted(settings):
    settings.update({"admin_allowed_networks": ["203.0.113.0/24"]})
    previous = restore_flow._current_access_settings()
    # 備份來自活動現場網路：白名單不含目前管理員的 IP
    settings._path.write_text(json.dumps({"admin_allowed_networks": ["10.0.0.0/8"], "login_rate_limit": 20}))
    settings.load()

    warnings = restore_flow._keep_access_if_restore_locks_out(_request(), previous)
    assert len(warnings) == 1 and "保留了還原前的存取限制" in warnings[0]
    assert settings.get("admin_allowed_networks") == ["203.0.113.0/24"]
    # 其他參數仍照備份
    assert settings.get("login_rate_limit") == 20
    assert json.loads(settings._path.read_text())["admin_allowed_networks"] == ["203.0.113.0/24"]


def test_restored_allowlist_that_still_allows_admin_is_kept(settings):
    previous = restore_flow._current_access_settings()
    settings._path.write_text(json.dumps({"admin_allowed_networks": ["203.0.113.0/24"]}))
    settings.load()
    assert restore_flow._keep_access_if_restore_locks_out(_request(), previous) == []
    assert settings.get("admin_allowed_networks") == ["203.0.113.0/24"]
    assert restore_flow._keep_access_if_restore_locks_out(None, previous) == []


def _reapply(tmp_path, *, active=True, update=None, before=("a.ngrok.app", "tok"), after=("a.ngrok.app", "tok"),
             policy=POLICY_YAML):
    policy_file = tmp_path / "ngrok_traffic_policy.yml"
    policy_file.write_text(policy)
    calls = []

    def fake_update(value):
        calls.append(value)
        if update:
            raise update

    with patch.object(ngrok_manager, "is_active", lambda: active), \
         patch.object(ngrok_manager, "update_traffic_policy", fake_update), \
         patch.object(config, "NGROK_TRAFFIC_POLICY_FILE", policy_file), \
         patch.object(connection_settings, "load_ngrok_domain", lambda: after[0]), \
         patch.object(connection_settings, "load_ngrok_token", lambda: after[1]):
        warnings = asyncio.run(restore_flow._reapply_ngrok_after_restore(before))
    return warnings, calls


def test_running_ngrok_gets_restored_traffic_policy(tmp_path):
    warnings, calls = _reapply(tmp_path)
    assert warnings == []
    assert calls[0]["on_http_request"][0]["actions"][0]["type"] == "deny"


def test_restored_policy_cleared_is_applied_too(tmp_path):
    warnings, calls = _reapply(tmp_path, policy="")
    assert warnings == [] and calls == [None]


def test_ngrok_not_running_needs_nothing(tmp_path):
    assert _reapply(tmp_path, active=False) == ([], [])


def test_ngrok_reapply_failures_and_domain_change_are_reported(tmp_path):
    warnings, _ = _reapply(tmp_path, update=RuntimeError("agent down"))
    assert len(warnings) == 1 and "agent down" in warnings[0]
    warnings, calls = _reapply(tmp_path, policy="on_http_request: {}\n")
    assert calls == [] and "Traffic Policy 有誤" in warnings[0]
    warnings, _ = _reapply(tmp_path, after=("b.ngrok.app", "tok"))
    assert warnings == ["ngrok 網域或 Token 已換成備份中的設定，請停止後重新啟動 ngrok 才會生效"]
