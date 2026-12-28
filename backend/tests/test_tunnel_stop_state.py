"""停止通道之後說的話要和實際狀態一致：程序有沒有結束、紀錄有沒有保存，各自確認，兩項都有問題時一起說。"""
import json

import pytest

from app import config, connection_settings, leftover_process, ngrok_manager, tunnels
from app.routes import reset
from test_tunnel_policy import _no_notice, child, crash, record, recovered  # noqa: F401
from test_tunnel_records import _break_everything, _break_folder, _no_revoked_note  # noqa: F401
from test_tunnels import CF_API, NGROK_API, STATUS, admin, audits, clock, fake, write_state  # noqa: F401

# ruff: noqa: F811
PROVIDERS = [("ngrok", NGROK_API, "ngrok"), ("cloudflare", CF_API, "Cloudflare Tunnel")]
RECORDS = {"saved": lambda _patch: None, "noted": _break_folder, "nowhere": _break_everything}
MAY_RUN = "客人可能仍然連得進來"
MAY_RESTART = "可能會再次啟動"
NOT_AGAIN = "不會再自動恢復"
NOTED = "這個檔案還在時，服務重開後不會自動啟動"
SECRETS = ("ngrok-token-value", "cloudflare-token-value", "operator-password")


def _cannot_end(patch):
    patch.setattr(leftover_process, "end", lambda one: leftover_process.FAILED if one else leftover_process.GONE)
    patch.setattr(leftover_process, "is_gone", lambda _one: False)


def _check_text(text, label, process, kept):
    """每一種狀態該說的都要說，不成立的保證一句都不能出現。"""
    assert (MAY_RUN in text) is (process == "alive")
    assert (f"{label} 已停止" in text) is (process == "gone")
    assert ("在主機上結束 ngrok 或 cloudflared" in text) is (process == "alive")
    assert (NOT_AGAIN in text) is (kept == "saved")
    assert (NOTED in text) is (kept == "noted")
    assert (MAY_RESTART in text) is (kept == "nowhere")
    assert ("停用這個 Token" in text) is (kept == "nowhere")
    assert not any(secret in text for secret in SECRETS)


@pytest.mark.parametrize("kept", list(RECORDS))
@pytest.mark.parametrize("process", ["gone", "alive"])
@pytest.mark.parametrize("provider, api, label", PROVIDERS)
def test_stop_says_exactly_what_is_certain(admin, fake, clock, monkeypatch, audits, provider, api, label, process, kept):
    """API、狀態、操作紀錄說的要相同，而且和之後真的發生的事一致。活動模式中，才看得出紀錄沒有保存的後果。"""
    connection_settings.write_cloudflare_config({"mode": "quick", "token": "cloudflare-token-value", "hostname": ""})
    tunnels.start(provider, 8000, None)
    tunnels.open_event_mode(480)
    with monkeypatch.context() as patch:
        if process == "alive":
            _cannot_end(patch)
        RECORDS[kept](patch)
        for _ in range(2):  # 再按一次，狀態沒有改變就不能換一種說法
            answer = admin.post(f"{api}/stop")
            if (process, kept) == ("gone", "saved"):
                assert answer.status_code == 200 and "已關閉" in answer.json()["message"]
                break
            assert answer.status_code == 500
            _check_text(answer.json()["detail"], label, process, kept)
            assert audits[-1]["status"] == 500 and audits[-1]["detail"] == {
                "process": {"gone": "已結束", "alive": "無法確認已經結束"}[process],
                "record": {"saved": "已寫入磁碟", "noted": "已改記在日誌資料夾", "nowhere": "無法寫入磁碟"}[kept],
            }
        status = admin.get(STATUS).json()
        assert (status["state"], status["provider"]) == (("unconfirmed", provider) if process == "alive" else ("stopped", None))
        assert (status["leftover"], status["unsaved"], status["record_certain"]) == (process == "alive", kept != "saved", kept == "noted")
        assert status["event_may_return"] is (kept == "nowhere")
        assert status["auto_recover"] is False and status["mode"] == "safe"  # 啟動授權已經撤銷
        tunnels.check()
        assert len(fake.starts) == 1  # 服務執行期間不論哪一種都不會自己啟動
    crash(fake)
    tunnels.check()
    assert fake.running[provider] is (kept == "nowhere")  # 只有兩個位置都沒有保存時才會恢復：不能說「不會再自動恢復」


@pytest.mark.parametrize("kept", list(RECORDS))
@pytest.mark.parametrize("process", ["gone", "alive"])
def test_reset_says_the_same_as_stop(fake, clock, monkeypatch, process, kept):
    tunnels.start("ngrok", 8000, None)
    tunnels.open_event_mode(480)
    with monkeypatch.context() as patch:
        if process == "alive":
            _cannot_end(patch)
        RECORDS[kept](patch)
        if (process, kept) == ("gone", "saved"):
            assert reset._reset_ngrok() == "已清除"
            return
        with pytest.raises(ValueError) as refused:
            reset._reset_ngrok()
        _check_text(str(refused.value), "ngrok", process, kept)


@pytest.mark.parametrize("kept", list(RECORDS))
def test_safe_mode_is_not_promised_until_the_end_of_event_mode_is_kept(fake, clock, monkeypatch, kept):
    """提早結束活動模式而通道繼續執行：兩個位置都沒寫進去時，不能說當掉後不會自動恢復。"""
    tunnels.start("ngrok", 8000, None)
    assert tunnels.status()["event_may_return"] is False
    tunnels.open_event_mode(480)
    with monkeypatch.context() as patch:
        RECORDS[kept](patch)
        if kept == "nowhere":
            with pytest.raises(tunnels.TunnelError, match="仍可能依原本的期限自動恢復"):
                tunnels.end_event_mode()
        else:
            tunnels.end_event_mode()
        assert tunnels.status()["mode"] == "safe" and tunnels.status()["event_may_return"] is (kept == "nowhere")
    crash(fake)
    assert recovered(fake) is (kept == "nowhere")


def test_process_that_ends_later_and_disk_that_recovers_clear_the_warnings(admin, fake, clock, monkeypatch, child):
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        patch.setattr(leftover_process, "end", lambda one: leftover_process.FAILED if one else leftover_process.GONE)
        _break_everything(patch)
        assert admin.post(f"{NGROK_API}/stop").status_code == 500
    child.kill()
    child.wait()
    tunnels.check()
    status = tunnels.status()
    assert (status["state"], status["leftover"], status["unsaved"]) == ("stopped", False, False)
    assert admin.post(f"{NGROK_API}/stop").status_code == 200


def test_busy_stop_is_not_recorded_as_a_result(admin, fake, audits):
    tunnels._begin("starting", "ngrok")
    try:
        assert admin.post(f"{NGROK_API}/stop").status_code == 409
    finally:
        tunnels._end()
    assert not any(entry.get("detail") for entry in audits)


# ── 舊程序沒有確定結束時，後台也不能再啟動一個 ───────────────

@pytest.mark.parametrize("provider", ["ngrok", "cloudflare"])
@pytest.mark.parametrize("result", [leftover_process.FAILED, leftover_process.UNKNOWN])
def test_admin_cannot_start_a_second_tunnel_while_the_old_one_may_run(fake, clock, monkeypatch, result, provider):
    """換成另一種通道也一樣。結束得了就直接結束，不必 admin 處理。"""
    tunnels.start("ngrok", 8000, None)
    with monkeypatch.context() as patch:
        patch.setattr(leftover_process, "end", lambda one: result if one else leftover_process.GONE)
        patch.setattr(leftover_process, "is_gone", lambda _one: False)
        crash(fake)
        for _ in range(2):
            with pytest.raises(tunnels.TunnelError, match="不能啟動新的通道.*沒有確定結束") as refused:
                tunnels.start(provider, 8000, None)
            assert refused.value.status == 409 and len(fake.starts) == 1
        assert record()["leftovers"] and record()["approval"] is None
    tunnels.start(provider, 8000, None)
    assert fake.running[provider] and tunnels.status()["leftover"] is False


def test_retry_now_ends_the_disconnected_process_first(fake, clock, monkeypatch, child):
    """通道斷了但程序還在：按「立即重試」也要先結束它。"""
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: child.pid)
    tunnels.start("ngrok", 8000, None)
    fake.running["ngrok"] = False
    fake.on_start = lambda: ended.append(child.poll() is not None)
    ended = []
    monkeypatch.setattr(tunnels.ngrok_manager, "process_id", lambda: None)
    tunnels.start("ngrok", 8000, None)
    assert ended == [True]


def test_running_tunnel_is_not_touched_by_a_start_of_the_other_one(fake):
    tunnels.start("ngrok", 8000, None)
    with pytest.raises(tunnels.TunnelError, match="執行中，請先停止"):
        tunnels.start("cloudflare", 8000, None)
    assert fake.running["ngrok"] and tunnels.status()["auto_recover"] is True


def test_process_nobody_can_identify_is_left_to_admin(fake, clock):
    """沒有啟動時間，永遠無法確認：一直擋下來就再也不能啟動，所以 admin 可以確認風險後例外啟動。"""
    tunnels.start("ngrok", 8000, None)
    data = record()
    data["process"]["started"] = None
    write_state(json.dumps(data))
    crash(fake)
    assert tunnels.status()["leftover"] is True and not recovered(fake)
    with pytest.raises(tunnels.TunnelError, match="例外啟動") as refused:
        tunnels.start("ngrok", 8000, None)
    assert refused.value.status == 409 and not fake.running["ngrok"]
    tunnels.start("ngrok", 8000, None, tunnels.leftover_state())
    assert fake.running["ngrok"]


def test_refused_start_does_not_hide_a_process_that_may_still_run(fake, clock, monkeypatch):
    """啟動後才被拒絕，而剛啟動的程序結束不了：訊息要說可能還有通道對外開放。"""
    def refuse(_permit, action):
        if action.__name__ == "remember":
            raise tunnels.TunnelError("授權已經失效", 403)
        action()

    monkeypatch.setattr(tunnels.auth, "commit", refuse)
    with monkeypatch.context() as patch:
        _cannot_end(patch)
        with pytest.raises(tunnels.TunnelError, match="授權已經失效.*可能仍然對外開放") as refused:
            tunnels.start("ngrok", 8000, None)
    assert refused.value.status == 403 and tunnels.status()["state"] == "unconfirmed"


def test_ngrok_is_logged_as_closed_only_when_a_process_ended(monkeypatch, caplog):
    from pyngrok import ngrok, process

    monkeypatch.setattr(process, "_current_processes", {})
    monkeypatch.setattr(ngrok, "kill", lambda: None)
    monkeypatch.setattr(ngrok_manager, "_tunnel", None)
    with caplog.at_level("INFO"):
        assert ngrok_manager.stop_tunnel() is False
    assert "已關閉" not in caplog.text


def test_both_languages_have_the_same_stop_messages():
    """停止後可能顯示的文字，兩種語言都要有，而且都說明兩項風險與處理方式。"""
    text = (config.BASE_DIR / "app/templates/admin/js/i18n.js").read_text(encoding="utf-8")
    lines = {key: [line.split("': '", 1)[1] for line in text.splitlines() if line.strip().startswith(f"'{key}':")]
             for key in ("tunnel.state.unconfirmed", "tunnel.leftover", "tunnel.unsavedStopped", "tunnel.unsavedCertain")}
    assert all(len(found) == 2 for found in lines.values()), lines
    chinese, english = ({key: found[index] for key, found in lines.items()} for index in (0, 1))
    assert "可能仍然對外開放" in chinese["tunnel.leftover"] and "may still be running" in english["tunnel.leftover"]
    assert MAY_RESTART in chinese["tunnel.unsavedStopped"] and "may start again" in english["tunnel.unsavedStopped"]
    assert "停用這個 Token" in chinese["tunnel.unsavedStopped"] and "disable this token" in english["tunnel.unsavedStopped"]
    assert "不會自動啟動" in chinese["tunnel.unsavedCertain"] and "will not start again" in english["tunnel.unsavedCertain"]
