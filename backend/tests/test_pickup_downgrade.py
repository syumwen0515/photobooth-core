"""退回不支援取件授權的舊版之前的準備指令：舊版啟動後沒有任何原本的取件碼可以使用，回到新版也不會恢復已停用的。"""
import json

import pytest

from app import backup, config, pickup_access, pickup_cli, pickup_codes, pickup_data, private_dir
from mfa_helpers import run_python
from pickup_helpers import Crash, Snapshot, host_time, name_of, open_shown, shop, writes  # noqa: F401 — fixture 由 pytest 依名稱取用
from test_offline_tools import _content, _finish, _run, used  # noqa: F401
from test_storage_lock import OLD, _refused_start, _service, host  # noqa: F401

PREPARE = ("app.pickup_cli", "prepare-downgrade")
STATES = ("active", "limited", "held", "revoked", "reissued", "expired", "missing")
GUARD, LEDGER = "pickup-guard.json", "pickup-ledger.json"


class OldVersion:
    """348003c 的取件行為：只看 photo_codes.json，替沒有取件碼的照片補發，並用自己的格式寫回。"""

    def __init__(self) -> None:
        self.codes = json.loads(config.PHOTO_CODES_FILE.read_text(encoding="utf-8"))
        assert isinstance(self.codes, dict) and len(set(self.codes.values())) == len(self.codes)
        self.issued = {}
        for path in sorted(config.INCOMING_DIR.iterdir()):
            self.take(path.name)

    def take(self, name: str) -> None:
        if name not in self.codes:
            self.codes[name] = self.issued[name] = pickup_codes._generate_code()
            config.PHOTO_CODES_FILE.write_text(json.dumps(self.codes), encoding="utf-8")

    def usable(self, code: str) -> bool:
        return any(known == code and (config.INCOMING_DIR / name).is_file() for name, known in self.codes.items())


@pytest.fixture
def busy(shop):  # noqa: F811
    """每一種狀態各一張。"""
    shop.restart()
    shop.names = {state: name_of(index) for index, state in enumerate(STATES)}
    shop.codes = {state: shop.take(shop.names[state]) for state in STATES}
    data = pickup_access._data.copy()
    data.change_grant(data.current(shop.names["limited"])[1], until=4_000_000_000)
    data.hold(data.current(shop.names["held"])[1], "restored")
    data.change_grant(data.current(shop.names["expired"])[1], until=1)
    pickup_access._save_tighter(data, [], [shop.names["held"], shop.names["expired"]])
    _version = {state: pickup_access.photo_state(shop.names[state])["pickup_version"] for state in STATES}
    pickup_access.revoke({shop.names["revoked"]: _version["revoked"]})
    shop.new = pickup_codes.reissue(shop.names["reissued"], _version["reissued"], False)["code"]
    (config.INCOMING_DIR / shop.names["missing"]).unlink()
    return shop


def _photos():
    return {path.name: path.read_bytes() for path in config.INCOMING_DIR.iterdir()}


def test_preview_counts_everything_and_changes_nothing(busy):
    before = _content(busy.root)
    assert pickup_access.downgrade_preview() == {
        "photos": 7, "grants": 8, "active": 4, "held": 1, "revoked": 1, "expired": 1, "limited": 1, "missing": 1}
    assert _content(busy.root) == before


def test_old_version_can_use_none_of_the_codes_and_nothing_is_lost(busy):
    photos, before = _photos(), pickup_access._data.copy()
    assert pickup_access.prepare_downgrade() == 4
    old = OldVersion()
    assert not any(old.usable(code) for code in (*busy.codes.values(), busy.new))
    assert _photos() == photos
    after = busy.access()
    assert set(after["photos"]) == set(before.photos) and set(after["grants"]) == set(before.grants)
    assert all(after["grants"][grant_id]["code"] == grant["code"] for grant_id, grant in before.grants.items())


def test_returning_to_this_version_reopens_only_what_admin_confirms(busy):
    pickup_access.prepare_downgrade()
    old = OldVersion()
    during = name_of(50)
    busy.photo(during)
    old.take(during)
    busy.restart()
    everything = (*busy.codes.values(), busy.new, *old.issued.values())
    assert not any(busy.usable(code) for code in everything)
    status = pickup_access.status()
    assert status["reasons"] == {"prepared": 4, "restored": 1, "downgrade": 1} and status["upgrade"] is None
    state = busy.state()
    busy.restart()
    assert busy.state() == state
    open_shown()
    busy.restart()
    usable = {code for code in everything if busy.usable(code)}
    assert usable == {busy.codes["active"], busy.codes["limited"], busy.codes["held"], busy.new, old.issued[during]}
    limited = pickup_access._data
    assert limited.deadline(limited.grants[limited.current(busy.names["limited"])[1]]) == 4_000_000_000  # 期限不變
    assert all(pickup_access.code_used(code) for name, code in old.issued.items() if name != during)  # 舊版補發的不採用


def test_backup_restored_by_the_old_version_does_not_revive_a_revoked_code(busy):
    """舊版還原升級前的備份：檔案裡又有原本的取件碼。"""
    pickup_access.prepare_downgrade()
    config.PHOTO_CODES_FILE.write_text(json.dumps({busy.names[state]: busy.codes[state] for state in ("active", "revoked", "reissued", "expired")}),
                                       encoding="utf-8")
    config.PICKUP_ACCESS_FILE.unlink()
    busy.restart()
    if pickup_access.status()["openable"]:
        open_shown()
    assert not any(busy.usable(busy.codes[state]) for state in ("revoked", "reissued"))


def test_preparing_twice_is_the_same(host_time, busy):  # noqa: F811
    """主機時間由測試控制：兩次之間沒有經過時間，所有檔案都要逐位元組相同。"""
    pickup_access.prepare_downgrade()
    first = _content(busy.root)
    assert pickup_access.prepare_downgrade() == 0
    assert _content(busy.root) == first and pickup_access.downgrade_preview()["active"] == 0


@pytest.mark.parametrize("seconds", [1, 90])
def test_preparing_again_later_only_moves_the_confirmed_time(host_time, busy, seconds):  # noqa: F811
    """真的跨過時間時，只有最後確認的時間往後，而且剛好是經過的秒數；其他檔案逐位元組相同。"""
    pickup_access.prepare_downgrade()
    first = _content(busy.root)
    host_time.go(seconds, check=False)
    assert pickup_access.prepare_downgrade() == 0
    second = _content(busy.root)
    assert first.keys() == second.keys()
    changed = [name for name in first if first[name] != second[name]]
    assert [name.rsplit("/", 1)[-1] for name in changed] == [config.PICKUP_CLOCK_FILE_NAME]
    before, after = json.loads(first[changed[0]]), json.loads(second[changed[0]])
    assert after == before | {"seen_at": before["seen_at"] + seconds}


def test_interrupted_at_every_write_never_opens_more(busy, writes):  # noqa: F811
    start = Snapshot(busy)
    pickup_access.prepare_downgrade()
    steps = list(writes.log)
    assert steps[-1] == config.PHOTO_CODES_FILE.name
    for step in range(1, len(steps) + 1):
        for when in ("before", "after"):
            start.restore()
            busy.forget_memory()
            writes.start((step, when))
            with pytest.raises(Crash):
                pickup_access.prepare_downgrade()
            writes.start()
            busy.restart()
            assert not any(busy.usable(busy.codes[state]) for state in ("held", "revoked", "reissued", "expired"))
            busy.forget_memory()
            pickup_access.prepare_downgrade()
            assert json.loads(config.PHOTO_CODES_FILE.read_text(encoding="utf-8")) == {}
            assert pickup_access.downgrade_preview()["active"] == 0


@pytest.mark.parametrize("broken", ["pickup_access.json", GUARD, "photo_codes.json"])
def test_not_saved_is_reported_as_unfinished(busy, writes, broken):  # noqa: F811
    writes.broken = {broken}
    with pytest.raises(OSError):
        pickup_access.prepare_downgrade()
    writes.broken = set()
    pickup_access.prepare_downgrade()
    assert not any(OldVersion().usable(code) for code in (*busy.codes.values(), busy.new))


def test_photos_waiting_for_the_first_upgrade_check_also_stop(shop):  # noqa: F811
    """升級後還沒確認就要退回：平常副本會留著原本的取件碼，這裡一起停止；回到新版後逐張或一次開放。"""
    codes = {name_of(0): "ABC234", name_of(1): "DEF567"}
    shop.upgrade_from(codes)
    shop.restart()
    pickup_access.prepare_downgrade()
    old = OldVersion()
    assert not any(old.usable(code) for code in codes.values())
    shop.restart()
    assert not any(shop.usable(code) for code in (*codes.values(), *old.issued.values()))
    if pickup_access.status()["upgrade"]:
        shop.confirm_upgrade()
    else:
        open_shown()
    assert all(shop.usable(code) for code in codes.values()) and not any(shop.usable(code) for code in old.issued.values())


def test_data_without_records_is_refused(shop):  # noqa: F811
    shop.upgrade_from({name_of(0): "ABC234"})
    before = _content(shop.root)
    with pytest.raises(OSError, match="還沒有建立取件授權"):
        pickup_access.downgrade_preview()
    assert _content(shop.root) == before


def test_every_hold_before_a_downgrade_is_counted_as_prepared(busy):
    pickup_access.prepare_downgrade()
    reasons = [busy.record(busy.names[state])["reason"] for state in ("active", "limited", "missing", "held", "revoked")]
    assert reasons == [pickup_data.PREPARED] * 3 + ["restored", pickup_data.MANUAL]


# ── 真正的指令與服務 ─────────────────────────────────────────

def test_command_is_refused_while_the_service_runs_and_the_other_way_round(used):  # noqa: F811
    root, env = used
    with _service(env):
        before = _content(root / "storage")
        refused = _run(env, *PREPARE, "--yes")
        assert refused.returncode == 1 and "網站服務正在使用這份資料" in refused.stderr and "沒有改變任何資料" in refused.stderr
        assert _content(root / "storage") == before
    code = ("import sys\nfrom app import clear_data, pickup_cli\nreal = clear_data.cancel_tunnel_approval\n"
            "def paused():\n    print('paused', flush=True)\n    sys.stdin.readline()\n    real()\n"
            "clear_data.cancel_tunnel_approval = paused\nsys.exit(pickup_cli.main(['prepare-downgrade', '--yes']))")
    process = run_python(code, env)
    while (line := process.stdout.readline().strip()) != "paused":
        assert process.poll() is None or line, process.communicate()
    assert "指令列退版準備正在進行" in _refused_start(env)
    assert _run(env, "app.clear_data", "--yes").returncode == 1
    _finish(process)
    with _service(env):  # 完成後釋放
        pass


def test_command_asks_shows_the_effect_and_stops_the_tunnel(used):  # noqa: F811
    root, env = used
    storage, private = root / "storage", root / "private"
    code = json.loads((storage / "photo_codes.json").read_text(encoding="utf-8"))[OLD]
    (storage / "tunnel_state.json").write_text("{}", encoding="utf-8")
    config_dir = run_python("from app import config, private_dir\n"
                            "private_dir.replace_file(config.TUNNEL_STATE_FILE_NAME, b'{\"wanted\": \"ngrok\"}', 'x')", env)
    assert config_dir.wait(30) == 0
    before = _content(storage), _content(private)
    for answer in ("N\n", ""):
        cancelled = _run(env, *PREPARE, answer=answer)
        assert cancelled.returncode == 3 and "照片 1 張，取件授權 1 筆" in cancelled.stdout and "目前可以取件，會改為暫停：1 張" in cancelled.stdout
        assert (_content(storage), _content(private)) == before
    done = _run(env, *PREPARE, answer="Y\n")
    assert done.returncode == 0, done.stderr
    assert "不要在舊版開啟 ngrok" in done.stdout and code not in done.stdout + done.stderr
    assert json.loads((storage / "photo_codes.json").read_text(encoding="utf-8")) == {}
    assert not (private / "tunnel-state.json").exists() and not (storage / "tunnel_state.json").exists()
    assert (storage / "incoming" / OLD).read_bytes() == before[0][f"incoming/{OLD}"]
    assert {GUARD, LEDGER} <= {path.name for path in private.iterdir()}
    assert _run(env, *PREPARE, "--yes").returncode == 0


def test_command_with_the_wrong_private_folder_changes_nothing(used, tmp_path):  # noqa: F811
    root, env = used
    before = _content(root / "storage")
    refused = _run(env | {"MFA_SECRETS_DIR": str(tmp_path / "other")}, *PREPARE, "--yes")
    assert refused.returncode == 1 and "MFA_SECRETS_DIR" in refused.stderr
    assert _content(root / "storage") == before


def test_command_that_cannot_finish_says_so(busy, monkeypatch, capsys):
    monkeypatch.setattr(pickup_cli.clear_data, "refuse_unusable_private_dir", lambda: None)
    monkeypatch.setattr(pickup_cli.storage_lock, "require_known_service", lambda *_args: None)

    def fail(*_args, **_options):
        raise OSError(28, "No space left on device")

    with monkeypatch.context() as patched:
        patched.setattr(pickup_access, "_write_access", fail)
        assert pickup_cli.main(["prepare-downgrade", "--yes"]) == 1
    errors = capsys.readouterr().err
    assert "退版準備沒有完成" in errors and "再執行一次" in errors
    assert pickup_cli.main(["prepare-downgrade", "--yes"]) == 0
    assert private_dir.exists() and not any(OldVersion().usable(code) for code in busy.codes.values())


def test_backup_made_after_preparing_keeps_everything_paused(busy):
    pickup_access.prepare_downgrade()
    backup.create_backup(busy.root / "b.zip", config.STORAGE_DIR)
    backup.restore_backup(busy.root / "b.zip", config.STORAGE_DIR)
    busy.restart()
    assert not any(busy.usable(code) for code in (*busy.codes.values(), busy.new))
