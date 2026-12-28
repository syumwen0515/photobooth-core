"""外網通道的停止與授權紀錄寫不進磁碟、損壞或讀不出來時，重開後不可誤把舊授權當成要啟動（app/tunnels.py）。"""
import errno
import json
import os

import pytest

from app import config, connection_settings, persistence, private_dir, tunnels
from app.routes import reset
from mfa_helpers import run_python
from test_tunnels import CF_API, NGROK_API, STATUS, admin, audits, clock, fake, restart_service, state_file, write_state  # noqa: F401


@pytest.fixture(autouse=True)
def _no_revoked_note():
    config.TUNNEL_REVOKED_FILE.unlink(missing_ok=True)
    yield
    config.TUNNEL_REVOKED_FILE.unlink(missing_ok=True)


def _broken(code):
    def fail(*_args, **_options):
        error = OSError(code, os.strerror(code))
        raise private_dir.PrivateDirError(f"無法寫入（{error.strerror}）") from error
    return fail


def _break_folder(patch, code=errno.EACCES):
    for name in ("delete_file", "replace_file"):
        patch.setattr(private_dir, name, _broken(code))


def _break_everything(patch, code=errno.EROFS):
    _break_folder(patch, code)

    def fail(*_args, **_options):
        raise OSError(code, os.strerror(code))

    patch.setattr(persistence, "atomic_write_json", fail)


REASONS = {errno.ENOSPC: ("disk_full", "空間不足"), errno.EROFS: ("read_only", "唯讀"),
           errno.EACCES: ("permission", "寫入權限"), errno.EIO: ("disk_error", "讀寫失敗")}


@pytest.mark.parametrize("code", list(REASONS))
def test_stop_that_reaches_only_the_backup_place_survives_a_restart(admin, fake, clock, monkeypatch, code):  # noqa: F811
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        _break_folder(patch, code)
        answer = admin.post(f"{NGROK_API}/stop")
        assert answer.status_code == 500 and not fake.running["ngrok"]
        assert REASONS[code][1] in answer.json()["detail"] and "重開後不會自動啟動" in answer.json()["detail"]
        status = admin.get(STATUS).json()
        assert (status["unsaved"], status["save_problem"], status["record_certain"]) == (True, REASONS[code][0], True)
        restart_service(fake)  # 仍然寫不進去
    assert state_file().exists()  # 舊授權還在磁碟上
    restart_service(fake)
    tunnels.check()
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "stopped"
    assert not state_file().exists() and not config.TUNNEL_REVOKED_FILE.exists()  # 恢復正常後補寫完成


def test_stop_that_cannot_be_recorded_anywhere_never_claims_to_be_final(admin, fake, clock, monkeypatch):  # noqa: F811
    tunnels.start("cloudflare", 8000, None)
    tunnels.open_event_mode(480)  # 安全模式下異常結束就不會啟動；這裡要看的是紀錄寫不進去時的檢查
    with monkeypatch.context() as patch:
        _break_everything(patch)
        for _ in range(2):
            answer = admin.post(f"{CF_API}/stop")
            assert answer.status_code == 500 and "可能會再次啟動" in answer.json()["detail"]
            assert "不會自動啟動" not in answer.json()["detail"] and not fake.running["cloudflare"]
        status = tunnels.status()
        assert status["unsaved"] and not status["record_certain"]
        # 磁碟仍是唯讀時服務重開：紀錄不能寫入就不啟動
        restart_service(fake)
        tunnels.check()
        assert len(fake.starts) == 1 and "唯讀" in tunnels.status()["last_error"]
        # 沒有寫進備用位置，畫面不可說重開後不會啟動
        assert tunnels.status()["unsaved"] and not tunnels.status()["record_certain"]


def test_known_limit_disk_that_recovers_only_after_the_restart(fake, clock, monkeypatch):  # noqa: F811
    """記錄設計限制：活動模式期限內，兩個位置都寫不進去，重開後磁碟又正常，就和「執行中斷電」無法分辨。

    安全模式下同樣的情況不會啟動，見 test_tunnel_policy.py。"""
    tunnels.start("ngrok", 8000, None)
    tunnels.open_event_mode(480)
    with monkeypatch.context() as patch:
        _break_everything(patch)
        with pytest.raises(tunnels.TunnelError):
            tunnels.stop("ngrok")
        tunnels.load()  # 斷電：沒有經過 shutdown()
    tunnels.check()
    assert fake.running["ngrok"]


def test_closing_the_service_tries_the_failed_stop_again(fake, clock, monkeypatch):  # noqa: F811
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        _break_everything(patch)
        with pytest.raises(tunnels.TunnelError):
            tunnels.stop("ngrok")
    tunnels.shutdown()
    assert not state_file().exists()


def test_new_start_is_not_held_back_by_an_old_note(fake, clock, monkeypatch):  # noqa: F811
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        _break_folder(patch)
        with pytest.raises(tunnels.TunnelError):
            tunnels.stop("ngrok")
    note = config.TUNNEL_REVOKED_FILE.read_bytes()
    tunnels.start("ngrok", 8000, None)
    config.TUNNEL_REVOKED_FILE.write_bytes(note)  # 刪不掉的舊紀錄
    restart_service(fake)
    tunnels.check()
    assert len(fake.starts) == 3 and tunnels.status()["state"] == "running"


def test_ended_approval_that_reached_only_the_backup_place_stays_ended(fake, clock, monkeypatch):  # noqa: F811
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        _break_folder(patch)
        connection_settings.save_ngrok_token("another-token-value")
        tunnels.settings_saved()
        connection_settings.save_ngrok_token("ngrok-token-value")
    restart_service_without_saving(fake)
    tunnels.check()
    status = tunnels.status()
    assert (status["state"], status["blocked"], len(fake.starts)) == ("unapproved", "settings", 1)


@pytest.mark.parametrize("note", [
    "{", "[]", '{"approvals": null, "reason": "stopped"}', '{"approvals": [], "reason": "stopped"}',
    '{"approvals": [1], "reason": "stopped"}', '{"approvals": ["short"], "reason": "stopped"}',
    '{"approvals": ["00000000000000000000000000000000"], "reason": "other"}',
])
def test_damaged_note_means_the_approval_is_not_certain(fake, clock, audits, note):  # noqa: F811
    tunnels.start("ngrok", 8000, None)
    tunnels.shutdown()
    config.TUNNEL_REVOKED_FILE.write_text(note, encoding="utf-8")
    tunnels.load()
    tunnels.check()
    status = tunnels.status()
    assert (status["state"], status["blocked"], len(fake.starts)) == ("unapproved", "unconfirmed", 1)
    assert audits[-1]["action"] == "沒有自動恢復對外通道"


@pytest.mark.parametrize("content, reason", [("{", "damaged"), ("[]", "damaged"), (None, "unreadable")])
def test_record_that_cannot_be_understood_is_reported_and_cleared_by_stop(fake, clock, audits, monkeypatch, content, reason):  # noqa: F811
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        if content is None:
            patch.setattr(private_dir, "read_file", _broken(errno.EIO))
        else:
            write_state(content)
        restart_service_without_saving(fake)
    tunnels.check()
    status = tunnels.status()
    assert (status["state"], status["blocked"], len(fake.starts)) == ("stopped", reason, 1)
    assert audits[-1]["action"] == "沒有自動恢復對外通道"
    tunnels.stop("ngrok")  # 磁碟上可能還有舊授權：按停止一定要清掉
    assert not state_file().exists() and tunnels.status()["blocked"] is None


def restart_service_without_saving(fake):  # noqa: F811
    """當掉或斷電：沒有經過 shutdown()。"""
    fake.running.update(ngrok=False, cloudflare=False)
    tunnels.load()


@pytest.mark.parametrize("how, expected", [
    ("restart", tunnels.CLEAN_RESTART), ("crash", tunnels.CRASHED), ("disconnect", tunnels.DISCONNECTED)])
def test_audit_tells_why_a_tunnel_was_restarted(fake, clock, audits, how, expected):  # noqa: F811
    tunnels.start("ngrok", 8000, None)
    tunnels.open_event_mode(480)  # 異常結束之後只有活動模式會恢復
    if how == "restart":
        restart_service(fake)
    elif how == "crash":
        restart_service_without_saving(fake)
    else:
        fake.running["ngrok"] = False
        tunnels.check()
        clock.value += tunnels.status()["retry_in"]
    tunnels.check()
    assert fake.running["ngrok"] and audits[-1]["detail"]["after"] == expected
    if how == "restart":  # 恢復之後才當掉，不可以沿用上一次的「正常關閉」
        restart_service_without_saving(fake)
        tunnels.check()
        assert audits[-1]["detail"]["after"] == tunnels.CRASHED


def test_recovery_waits_until_the_record_can_be_written(fake, clock, monkeypatch, audits):  # noqa: F811
    tunnels.start("ngrok", 8000, None)
    restart_service(fake)
    with monkeypatch.context() as patch:
        _break_folder(patch, errno.ENOSPC)
        tunnels.check()
        assert len(fake.starts) == 1 and "空間不足" in audits[-1]["detail"]["reason"]
        assert tunnels.status()["state"] == "retrying"
    clock.value += 1000
    tunnels.check()
    assert fake.running["ngrok"] and tunnels.status()["unsaved"] is False


@pytest.mark.parametrize("step, provider", [(reset._reset_ngrok, "ngrok"), (reset._reset_cloudflare, "cloudflare")])
def test_reset_does_not_report_success_while_the_record_remains(fake, clock, monkeypatch, step, provider):  # noqa: F811
    tunnels.start(provider, 8000, None)
    with monkeypatch.context() as patch:
        _break_everything(patch)
        with pytest.raises(ValueError, match="停止的紀錄無法寫入磁碟"):
            step()
        assert not fake.running[provider]
    assert step() == "已清除" and not state_file().exists()


def test_start_whose_record_may_have_been_written_is_ended_by_stop(admin, fake, clock, monkeypatch):  # noqa: F811
    """啟動的紀錄已經換好，只有最後同步失敗：磁碟上可能是新授權，停止時不可當成沒有紀錄。"""
    real = private_dir.replace_file

    def written_but_failed(*args):
        real(*args)
        _broken(errno.EIO)()

    with monkeypatch.context() as patch:
        patch.setattr(private_dir, "replace_file", written_but_failed)
        tunnels.start("ngrok", 8000, None)
        assert tunnels.status()["unsaved"] and state_file().exists()
        patch.setattr(private_dir, "delete_file", _broken(errno.EIO))
        assert "重開後不會自動啟動" in admin.post(f"{NGROK_API}/stop").json()["detail"]
        assert config.TUNNEL_REVOKED_FILE.exists() and tunnels.status()["record_certain"]
        with monkeypatch.context() as inner:  # 備用紀錄沒有確實寫進磁碟時不可說已經確定
            inner.setattr(persistence, "sync_dir", _broken_sync)
            tunnels.check()
            assert not tunnels.status()["record_certain"]
        tunnels.check()
        restart_service_without_saving(fake)
    tunnels.check()
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "stopped"


def _broken_sync(_directory):
    raise OSError(errno.EIO, "I/O error")


def test_services_sharing_a_log_folder_have_their_own_note(tmp_path):
    names = set()
    for name in ("a", "b", "a"):
        process = run_python("from app import config; print(config.TUNNEL_REVOKED_FILE)", {
            **os.environ, "LOG_DIR": str(tmp_path / "logs"), "MFA_SECRETS_DIR": str(tmp_path / name),
            "PB_TEST_STORAGE_DIR": str(tmp_path / f"storage-{name}"),
        })
        names.add(process.communicate(timeout=60)[0].strip())
    assert len(names) == 2 and all(str(tmp_path / "logs") in name for name in names)


def test_note_holds_no_credentials(fake, monkeypatch):  # noqa: F811
    tunnels.start("ngrok", 8000, None)
    digest = json.loads(state_file().read_text())["approval"]["digest"]
    with monkeypatch.context() as patch:
        _break_folder(patch)
        with pytest.raises(tunnels.TunnelError):
            tunnels.stop("ngrok")
    text = config.TUNNEL_REVOKED_FILE.read_text()
    assert "ngrok-token-value" not in text and digest not in text


@pytest.mark.skipif(os.name == "nt" or (os.name != "nt" and os.geteuid() == 0), reason="需要一般帳號的 Linux 資料夾權限")
def test_real_folder_without_write_permission(fake, clock):  # noqa: F811
    tunnels.start("ngrok", 8000, None)
    config.MFA_SECRETS_DIR.chmod(0o500)  # 受保護資料夾的權限不符，連同唯讀一起測試
    try:
        with pytest.raises(tunnels.TunnelError, match="重開後不會自動啟動"):
            tunnels.stop("ngrok")
    finally:
        config.MFA_SECRETS_DIR.chmod(0o700)
    restart_service_without_saving(fake)
    tunnels.check()
    assert len(fake.starts) == 1 and tunnels.status()["state"] == "stopped"


def test_killed_process_leaves_the_last_complete_record(fake, clock):  # noqa: F811
    """寫入途中被強制結束：重開後看到的是完整的舊紀錄，不是寫到一半的內容。"""
    tunnels.start("ngrok", 8000, None)
    tunnels.open_event_mode(480)
    before = state_file().read_bytes()
    process = run_python("""
import os
from app import config, private_dir
def halfway(source, target, **options):
    print('halfway', flush=True)
    input()
os.replace = halfway
private_dir.replace_file(config.TUNNEL_STATE_FILE_NAME, b'{"provider": null}', 'x')
""", dict(os.environ))
    assert process.stdout.readline().strip() == "halfway"
    process.kill()
    process.communicate()
    assert state_file().read_bytes() == before
    restart_service_without_saving(fake)
    tunnels.check()
    assert fake.running["ngrok"]
