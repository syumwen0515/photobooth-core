"""損壞的設定檔：使用預設值、在總覽提醒，並在覆寫前保留原檔。"""

import json

import pytest
from fastapi.testclient import TestClient

from app import auth, backup, config, main, persistence, photo_stats, settings_files, site_settings, template_store
from app.runtime_settings import RuntimeSettings

BROKEN = '{"enabled": tru'


@pytest.fixture
def storage(tmp_path, monkeypatch):
    for name in ("TEMPLATES_META_FILE", "GALLERY_CONFIG_FILE", "GALLERY_HIDDEN_FILE", "ANNOUNCEMENT_CONFIG_FILE",
                 "SELFIE_CONFIG_FILE", "INDEX_TEXT_FILE", "FONTS_META_FILE", "NGROK_CONFIG_FILE",
                 "CLOUDFLARE_CONFIG_FILE", "LINE_CONFIG_FILE", "PHOTO_STATS_FILE", "SYSTEM_SETTINGS_FILE"):
        monkeypatch.setattr(config, name, tmp_path / getattr(config, name).name)
    persistence.clear_damaged()
    site_settings.clear_cache()
    template_store.clear_cache()
    yield tmp_path
    persistence.clear_damaged()
    site_settings.clear_cache()
    template_store.clear_cache()


def _kept(storage):
    folder = storage / "damaged"
    return {path.name.split("-")[0]: path.read_text() for path in folder.iterdir()} if folder.exists() else {}


def test_damaged_templates_are_kept_when_a_template_is_saved(storage):
    config.TEMPLATES_META_FILE.write_text(BROKEN)
    assert template_store.load_templates() == {}
    assert persistence.damaged_files() == ["templates.json"]
    assert config.TEMPLATES_META_FILE.read_text() == BROKEN  # 還沒儲存前不動原檔
    template_store.save_templates({"tpl_1": {"name": "新", "slots": []}})
    assert _kept(storage) == {"templates": BROKEN}
    assert persistence.damaged_files() == []
    template_store.clear_cache()
    assert list(template_store.load_templates()) == ["tpl_1"]


def test_every_settings_file_is_checked_at_start(storage, monkeypatch):
    monkeypatch.setattr(photo_stats, "_cache", None)
    files = [path for path in (getattr(config, name) for name in (
        "TEMPLATES_META_FILE", "GALLERY_CONFIG_FILE", "GALLERY_HIDDEN_FILE", "ANNOUNCEMENT_CONFIG_FILE",
        "SELFIE_CONFIG_FILE", "INDEX_TEXT_FILE", "FONTS_META_FILE", "NGROK_CONFIG_FILE", "CLOUDFLARE_CONFIG_FILE",
        "LINE_CONFIG_FILE", "PHOTO_STATS_FILE"))]
    for path in files:
        path.write_text("[not json")
    settings_files.check()
    assert persistence.damaged_files() == sorted(path.name for path in files)
    # 統計沒有設定頁可以重新儲存：原檔直接移走，重新計算，提醒保留到重新啟動
    assert "photo_stats" in _kept(storage)


def test_wrong_structure_counts_as_damaged(storage):
    config.TEMPLATES_META_FILE.write_text('{"tpl_1": "x"}')
    config.FONTS_META_FILE.write_text('[{"family": 1}]')
    config.ANNOUNCEMENT_CONFIG_FILE.write_text('{"enabled": "yes"}')
    assert template_store.load_templates() == {}
    assert site_settings.load_fonts_meta() == []
    assert site_settings.load_announcement_config() == config.ANNOUNCEMENT_CONFIG_DEFAULTS
    assert persistence.damaged_files() == ["announcement_config.json", "fonts_meta.json", "templates.json"]


def test_hidden_photo_list_still_fails_closed(storage):
    config.GALLERY_HIDDEN_FILE.write_text(BROKEN)
    with pytest.raises(RuntimeError):
        site_settings.load_gallery_hidden()
    assert persistence.damaged_files() == ["gallery_hidden.json"]


def test_repaired_or_deleted_file_clears_the_warning(storage):
    config.SELFIE_CONFIG_FILE.write_text(BROKEN)
    site_settings.load_selfie_config()
    config.SELFIE_CONFIG_FILE.unlink()
    assert persistence.damaged_files() == []
    config.SELFIE_CONFIG_FILE.write_text('{"enabled": true}')
    site_settings.clear_cache()
    assert site_settings.load_selfie_config()["enabled"] is True
    assert persistence.damaged_files() == []


def test_unreadable_templates_are_not_replaced_by_an_empty_list(storage, monkeypatch):
    config.TEMPLATES_META_FILE.mkdir()  # 讀取會失敗，但不是內容損壞
    with pytest.raises(OSError):
        template_store.load_templates()
    assert template_store.templates_cache is None


def test_system_settings_keep_current_limits_when_file_breaks_while_running(storage):
    specs = [spec for spec in config.SYSTEM_SETTING_SPECS if spec["key"] == "admin_allowed_networks"]
    settings = RuntimeSettings(specs, storage / "system_settings.json", environ={})
    settings.update({"admin_allowed_networks": ["192.0.2.0/24"]})
    (storage / "system_settings.json").write_text(BROKEN)
    assert settings.reload_if_changed()
    assert settings.get("admin_allowed_networks") == ["192.0.2.0/24"]
    assert not settings.reload_if_changed()
    assert persistence.damaged_files() == ["system_settings.json"]
    settings.update({"admin_allowed_networks": ["198.51.100.0/24"]})
    assert _kept(storage) == {"system_settings": BROKEN}
    assert json.loads((storage / "system_settings.json").read_text()) == {"admin_allowed_networks": ["198.51.100.0/24"]}


def test_overview_reports_names_only_and_backup_skips_kept_files(storage):
    config.NGROK_CONFIG_FILE.write_text('{"auth_token": "abc')
    settings_files.check()
    token = auth.create_session("staff")
    with_session = TestClient(main.app, cookies={config.SESSION_COOKIE_NAME: token})
    assert with_session.get("/api/admin/storage-status").json()["damaged_files"] == ["ngrok_config.json"]
    assert TestClient(main.app).get("/api/admin/storage-status").status_code == 401
    auth.destroy_session(token)
    persistence.atomic_write_json(config.NGROK_CONFIG_FILE, {})
    files, _ = backup.collect_backup_files(storage, include_sensitive=False)
    assert _kept(storage) and not [path for path in files if "damaged" in path.parts]
