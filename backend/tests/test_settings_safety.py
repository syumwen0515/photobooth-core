"""系統參數設定檔不能採用時：不放寬原有的限制，客人的拍照與取件照常。啟動、執行中、後台還原與指令列還原都一樣。"""
import json
import os
import time
from pathlib import Path

import httpx2 as httpx
import pytest

from app import app_state, backup, config, persistence, private_dir, request_security, settings_record, tunnels
from app.backup_crypto import new_backup_key
from app.config import SYSTEM_SETTING_SPECS
from app.runtime_settings import RuntimeSettings, SettingsValidationError
from mfa_helpers import run_cli
from test_storage_lock import NEW, _content, _environment, _fill, restored_but_held, _output, _restore, _service, confirm_upgrade, host  # noqa: F401

LIMITS = {"admin_allowed_networks": ["203.0.113.0/24"], "pickup_fail_limit": 3, "log_level": "WARNING"}
DEFAULTS = {spec["key"]: spec["default"] for spec in SYSTEM_SETTING_SPECS}
NAME = config.SYSTEM_SETTINGS_FILE.name
needs_permissions = pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="root 與 Windows 不受檔案權限位元限制")


@pytest.fixture
def private(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "private")
    private_dir.ensure()
    persistence.clear_damaged()
    yield tmp_path / "private"
    persistence.clear_damaged()


@pytest.fixture
def make(tmp_path, private):
    def new(environ=None):
        return RuntimeSettings(SYSTEM_SETTING_SPECS, tmp_path / NAME, environ=environ or {}, record=settings_record)
    return new


def _confirmed(make, values=LIMITS):
    settings = make()
    settings.update(values)
    settings.save_record()
    return settings


def _break(path: Path, how: str) -> None:
    if how == "damaged":
        path.write_text('{"admin_allowed_networks": ["203.0', encoding="utf-8")
    elif how == "wrong-type":
        path.write_text("[]", encoding="utf-8")
    elif how == "unreadable":  # 讀取會失敗，但不是內容損壞
        path.unlink()
        path.mkdir()
    elif how == "missing":
        path.unlink()
    elif how == "invalid":
        path.write_text(json.dumps({"admin_allowed_networks": ["oops"], "pickup_fail_limit": 50}), encoding="utf-8")
    elif how == "one-invalid":  # 其他項目有效，而且比原本寬鬆
        path.write_text(json.dumps({"admin_allowed_networks": [], "pickup_fail_limit": 0}), encoding="utf-8")


BROKEN = {"damaged": "damaged", "wrong-type": "damaged", "unreadable": "unreadable", "missing": "missing", "invalid": "invalid",
          "one-invalid": "invalid"}


# ── 首次安裝與舊版設定 ───────────────────────────────────────

def test_first_install_uses_defaults_without_a_warning(make, private):
    settings = make()
    settings.save_record()
    assert settings.problem is None and settings.get("admin_allowed_networks") == []
    assert make().problem is None
    settings.update({"selfie_rate_limit": 9})
    assert settings.problem is None


def test_first_install_without_the_protected_folder(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "MFA_SECRETS_DIR", tmp_path / "private")
    settings = RuntimeSettings(SYSTEM_SETTING_SPECS, tmp_path / NAME, environ={}, record=settings_record)
    settings.save_record()  # 資料夾由服務啟動時建立，這裡不可建立
    assert settings.problem is None and not (tmp_path / "private").exists()


def test_settings_from_an_older_version_are_confirmed_at_the_first_start(make, tmp_path):
    (tmp_path / NAME).write_text(json.dumps({**LIMITS, "removed_in_this_version": 1, "low_storage_warning_bytes": -5}))
    settings = make()
    assert settings.problem is None and settings.get("pickup_fail_limit") == 3  # 不認得的與無效的維運參數只忽略
    settings.save_record()
    assert settings_record.read() == LIMITS


def test_environment_variables_still_win(make, tmp_path):
    (tmp_path / NAME).write_text(json.dumps({"admin_allowed_networks": ["oops"], "pickup_fail_limit": 4}))
    settings = make({"ADMIN_ALLOWED_NETWORKS": "10.0.0.0/8"})
    assert settings.problem is None and settings.get("pickup_fail_limit") == 4  # 被鎖定的項目不看檔案
    (tmp_path / NAME).write_text("{")
    settings = make({spec["env"]: "1" for spec in SYSTEM_SETTING_SPECS})
    assert settings.problem.reason == "damaged" and not settings.restricted


# ── 設定檔不能採用 ───────────────────────────────────────────

@pytest.mark.parametrize("running", [False, True], ids=["restart", "running"])
@pytest.mark.parametrize("how", list(BROKEN))
def test_last_confirmed_limits_stay_in_force(make, tmp_path, how, running):
    settings = _confirmed(make)
    _break(tmp_path / NAME, how)
    if running:
        assert settings.reload_if_changed()
        assert not settings.reload_if_changed()  # 同一個問題不重複回報
    else:
        settings = make()
    assert settings.problem.reason == BROKEN[how] and settings.problem.certain and not settings.restricted
    assert {key: settings.get(key) for key in LIMITS} == LIMITS
    settings.save_record()
    assert settings_record.read() == LIMITS  # 有問題的內容不會變成「確認過」的
    if how != "unreadable":
        settings.update({"pickup_fail_limit": 5})
        assert settings.problem is None and make().get("admin_allowed_networks") == ["203.0.113.0/24"]


@pytest.mark.parametrize("how", ["damaged", "unreadable", "invalid"])
def test_nothing_to_fall_back_to_is_restricted_until_repaired(make, tmp_path, how):
    _break_new = tmp_path / NAME
    _break_new.write_text("{}")
    _break(_break_new, how)
    settings = make()
    assert settings.restricted and settings.is_unknown("admin_allowed_networks")
    assert settings.get("pickup_fail_limit") == (50 if how == "invalid" else DEFAULTS["pickup_fail_limit"])
    for change in ({"pickup_fail_limit": 5}, {"admin_allowed_networks": []}):
        with pytest.raises(SettingsValidationError, match="repair"):
            settings.update(change)
    settings.save_record()
    assert settings_record.read() is None
    if how == "unreadable":
        return
    unknown = settings.repair()
    assert "admin_allowed_networks" in unknown and ("pickup_fail_limit" in unknown) == (how == "damaged")
    assert settings.problem is None and make().problem is None


def test_an_invalid_protection_setting_does_not_close_the_admin_pages(make, tmp_path):
    (tmp_path / NAME).write_text(json.dumps({"pickup_fail_limit": 0}))
    settings = make()
    assert settings.restricted and not settings.is_unknown("admin_allowed_networks")


def test_unreadable_record_is_not_taken_for_a_first_install(make, private):
    (private / config.SETTINGS_RECORD_FILE_NAME).mkdir()
    settings = make()
    assert settings.problem.reason == "unknown" and settings.restricted


@pytest.mark.parametrize("content", ["{", "[]", '{"admin_allowed_networks": ["oops"]}'])
def test_damaged_record_is_not_used(make, private, tmp_path, content):
    _confirmed(make)
    (private / config.SETTINGS_RECORD_FILE_NAME).write_text(content)
    assert make().problem is None  # 設定檔本身正常時不受影響
    (tmp_path / NAME).write_text("{")
    assert make().restricted


@needs_permissions
def test_permission_is_checked_again_after_it_is_fixed(make, tmp_path):
    _confirmed(make)
    (tmp_path / NAME).chmod(0)
    settings = make()
    assert settings.problem.reason == "unreadable" and settings.get("pickup_fail_limit") == 3
    (tmp_path / NAME).chmod(0o600)  # 不改變修改時間與大小
    assert settings.reload_if_changed() and settings.problem is None


def test_record_that_cannot_be_written_is_tried_again(make, monkeypatch):
    settings = make()
    settings.update(LIMITS)
    with monkeypatch.context() as patch:
        patch.setattr(private_dir, "replace_file", lambda *_a: (_ for _ in ()).throw(private_dir.PrivateDirError("x")))
        settings.save_record()
    assert settings_record.read() is None
    settings.save_record()
    assert settings_record.read() == LIMITS


def test_reset_is_not_mistaken_for_a_lost_file(make):
    settings = _confirmed(make)
    settings.reset()
    settings.save_record()
    assert make().problem is None and make().get("admin_allowed_networks") == []


# ── 對後台與對外通道的影響 ───────────────────────────────────

class _Request:
    def __init__(self, host, name="photo.example.com"):
        self.client = type("Client", (), {"host": host})
        self.url = type("Url", (), {"hostname": name})
        self.headers = httpx.Headers()


def test_unknown_allowlist_only_leaves_the_local_way_in(make, tmp_path, monkeypatch):
    (tmp_path / NAME).write_text("{")
    settings = make()
    monkeypatch.setattr(app_state, "runtime_settings", settings)
    assert not request_security.admin_ip_allowed(_Request("198.51.100.7"))
    assert not request_security.admin_ip_allowed(_Request("127.0.0.1"))  # 經本機代理轉送
    assert request_security.admin_ip_allowed(_Request("127.0.0.1", "localhost"))
    with pytest.raises(tunnels.TunnelError, match="不能啟動對外通道"):
        tunnels.start("ngrok", 8000, None)
    settings.repair()
    assert request_security.admin_ip_allowed(_Request("198.51.100.7"))


def test_tunnel_is_not_restarted_on_its_own_while_settings_need_attention(make, tmp_path, monkeypatch):
    settings = _confirmed(make)
    _break(tmp_path / NAME, "invalid")
    settings.reload_if_changed()
    monkeypatch.setattr(app_state, "runtime_settings", settings)
    assert "系統參數設定檔有無效的安全設定（管理員 IP 白名單）" == tunnels._unsafe_reason(8000)


# ── 真正的服務與指令 ─────────────────────────────────────────

@pytest.fixture
def limited(host):  # noqa: F811
    """已經由服務確認過白名單的主機；回傳 (資料夾, 環境變數, 設定檔)。"""
    root, env = host
    path = root / "storage" / NAME
    path.write_text(json.dumps(LIMITS), encoding="utf-8")
    with _service(env):
        pass
    confirm_upgrade(env)  # 之後的測試要看客人能不能照常取件
    assert json.loads((root / "private" / config.SETTINGS_RECORD_FILE_NAME).read_text()) == LIMITS
    return root, env, path


def _shown(env) -> dict:
    lines = run_cli("show", env=env).stdout.splitlines()
    return {line.split(" = ")[0]: json.loads(line.split(" = ", 1)[1].rsplit("  [", 1)[0]) for line in lines if " = " in line}


def _outside_admin(url) -> int:
    """別的來源開啟登入頁：以轉送標頭模擬，不符合「在本機直接開啟」。"""
    return httpx.get(f"{url}/login", headers={"X-Forwarded-For": "198.51.100.7"}).status_code


@pytest.mark.parametrize("how", ["damaged", "invalid", "missing"])
def test_service_restarts_with_the_confirmed_limits(limited, how):
    root, env, path = limited
    _break(path, how)
    with _service(env) as (process, url):
        assert _outside_admin(url) == 403
        assert httpx.get(f"{url}/api/photo/HJKMNP").status_code == 200  # 客人照常取件
        assert httpx.get(f"{url}/health/ready").status_code == 200
        assert run_cli("repair", env=env).returncode == 0
    assert "沿用上次確認過的設定" in _output(process)
    assert json.loads(path.read_text()) == LIMITS


def test_service_without_a_confirmed_copy_only_opens_admin_locally(host):  # noqa: F811
    root, env = host
    confirm_upgrade(env)
    path = root / "storage" / NAME
    path.write_text("{")
    with _service(env) as (process, url):
        assert _outside_admin(url) == 403 and httpx.get(f"{url}/login").status_code == 200
        assert httpx.get(f"{url}/api/photo/HJKMNP").status_code == 200
        refused = run_cli("reset", "log_level", env=env)
        assert refused.returncode == 1 and "repair" in refused.stderr and path.read_text() == "{"
        done = run_cli("reset-access", env=env)  # 救援指令照樣可用，並說明哪些項目變成預設值
        assert done.returncode == 0 and "pickup_fail_limit" in done.stdout
        deadline = time.monotonic() + 30
        while _outside_admin(url) == 403:  # 執行中的服務自動套用
            assert time.monotonic() < deadline
            time.sleep(0.2)


def test_running_service_keeps_its_limits_when_the_file_breaks(limited):
    root, env, path = limited
    with _service(env) as (process, url):
        _break(path, "one-invalid")
        deadline = time.monotonic() + 30
        while "沿用上次確認過的設定" not in "".join(process.lines):
            assert time.monotonic() < deadline
            time.sleep(0.1)
        assert _outside_admin(url) == 403


@pytest.mark.parametrize("content, kept", [
    ('{"admin_allowed_networks": ["oops"]}', True), ("{", True), (None, False),
    ('{"admin_allowed_networks": ["192.0.2.0/24"]}', False)], ids=["invalid", "damaged", "none", "valid"])
def test_restart_after_a_command_line_restore(limited, content, kept):
    root, env, path = limited
    if content is not None:
        (root / "source" / NAME).write_text(content)
    backup.create_backup(root / "r.zip", root / "source")
    done = _restore(env, root / "r.zip")
    assert done.returncode == 0 and ("備份裡的系統參數設定檔" in done.stderr) == kept, done.stderr
    with _service(env) as (_, url):
        assert restored_but_held(root / "storage")
        assert _outside_admin(url) == (200 if content is None else 403)
    expected = LIMITS["admin_allowed_networks"] if kept else ["192.0.2.0/24"] if content else []
    assert _shown(env)["admin_allowed_networks"] == expected


@pytest.mark.parametrize("content", ['{"admin_allowed_networks": ["oops"]}', '{"pickup_fail_limit": 0, "selfie_rate_limit": 9}', "{"])
def test_web_restore_refuses_invalid_settings_before_replacing_anything(tmp_path, private, content):
    _fill(tmp_path / "source", NEW, "BACKUP")
    (tmp_path / "source" / NAME).write_text(content)
    _fill(tmp_path / "storage", "old.jpg", "HJKMNP")
    key = new_backup_key()
    backup.create_backup(tmp_path / "b.pbbak", tmp_path / "source", encryption_key=key)
    before = _content(tmp_path / "storage")
    with pytest.raises(ValueError, match="沒有還原"):
        backup.restore_backup(tmp_path / "b.pbbak", tmp_path / "storage", encryption_key=key, require_encrypted=True)
    assert _content(tmp_path / "storage") == before
    assert not list(tmp_path.glob(".storage*restor*"))


def test_reload_after_a_web_restore_does_not_accept_invalid_settings(make, tmp_path):
    """替換之前已經檢查過；萬一替換後仍讀到無效的內容，還原流程會停在維護模式（見 test_storage_lock.py）。"""
    settings = _confirmed(make)
    for how in ("invalid", "damaged"):
        _break(tmp_path / NAME, how)
        with pytest.raises(ValueError):
            settings.load(strict=True)
        assert settings.get("admin_allowed_networks") == LIMITS["admin_allowed_networks"]
    (tmp_path / NAME).unlink()
    settings.load(strict=True)  # 備份裡沒有設定檔不是遺失
    assert settings.problem is None and settings.get("admin_allowed_networks") == []
