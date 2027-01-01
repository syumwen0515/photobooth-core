"""測試前後的取件狀態比對：找得出遺失與放寬，接受明確列出的改變，而且不會把無法比對說成通過。"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from app import config, pickup_access, pickup_codes, pickup_sessions
from pickup_helpers import HOUR, UNLIMITED, change_session, host_time, move, name_of, open_session, open_shown, seen, session, shop  # noqa: F401

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "tools"))
import acceptance  # noqa: E402
import acceptance_rules as rules  # noqa: E402
import pickup_state  # noqa: E402

A, B, C, OLD, NEW = (name_of(index) for index in range(1, 6))


class Case:
    """一場限時活動：A、B、C 在場次裡，OLD 不限期限。"""

    def __init__(self, shop, clock) -> None:  # noqa: F811
        self.shop, self.clock = shop, clock
        self.key = pickup_state.Key(b"k" * 32, "T1", "")
        shop.restart()
        self.codes = {OLD: shop.take(OLD)}
        self.id = open_session()
        self.codes |= {name: shop.take(name) for name in (A, B, C)}

    def look(self):
        return pickup_state.take(config.STORAGE_DIR, config.MFA_SECRETS_DIR, self.key, self.clock.wall)

    def compare(self, before, *changes):
        path = self.shop.root / "expect.json"
        path.write_text(json.dumps({"changes": list(changes)}), encoding="utf-8")
        after = self.look()
        return pickup_state.compare(before, after, pickup_state.Expected(path, self.key, before, after))


def _when(seconds):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(seconds))


def _rules(found):
    return {problem.rule for problem in found}


@pytest.fixture
def case(shop, host_time):  # noqa: F811
    return Case(shop, host_time)


def test_nothing_changed_or_only_got_stricter(case):
    before = case.look()
    assert pickup_state.counts(before) == {"照片": 4, "可以取件": 4, "暫停": 0, "過期": 0, "停用": 0, "場次": 1, "永久停用的歷史紀錄": 0}
    case.shop.restart()
    assert case.compare(before) == []
    case.clock.go(3 * HOUR)  # 到期
    pickup_access.revoke(seen(OLD))
    assert case.compare(before) == []
    assert pickup_state.counts(case.look())["可以取件"] == 0


@pytest.mark.parametrize("change", ["延長", "移動場次", "補發", "停用", "刪除", "新增", "替換"])
def test_listed_changes_are_accepted_and_unlisted_ones_are_not(case, change):
    until = int(case.clock.wall) + 9 * HOUR
    if change == "移動場次":
        other = open_session("下半場", hours=8)
    before = case.look()
    item = {"change": change, "file": A}
    if change == "延長":
        pickup_sessions.limit(A, seen(A)[A], until, pickup_sessions.EVERY_TIME)
        item["until"] = _when(until)
    elif change == "移動場次":
        move(other, A)
        item["to"] = "下半場"
    elif change == "補發":
        pickup_codes.reissue(A, seen(A)[A], False)
        item["until"] = _when(session(case.id)["until"])
    elif change == "停用":
        pickup_access.revoke(seen(A))
    elif change == "刪除":
        (config.INCOMING_DIR / A).unlink()
    elif change == "新增":
        case.shop.take(NEW)
        item = {"change": change, "count": 1, "state": "可以取件", "session": "上半場", "until": _when(session(case.id)["until"])}
    else:
        case.shop.overwrite(A, b"another picture")
    assert case.compare(before, item) == []
    unlisted = _rules(case.compare(before))
    assert unlisted == {"延長": {"未列入預期"}, "移動場次": {"未列入預期", "X5"}, "補發": {"未列入預期"}, "停用": set(), "刪除": {"X1"},
                        "新增": {"未列入預期"}, "替換": {"X1"}}[change]
    # 預期的改變沒有發生，也不能通過
    (wrong := dict(item))["file"] = B
    wrong.pop("count", None)
    assert case.compare(before, wrong)


def test_a_whole_session_extension_only_covers_that_deadline(case):
    pickup_sessions.limit(B, seen(B)[B], int(case.clock.wall) + HOUR, pickup_sessions.NO_CHECK)
    before = case.look()
    change_session(case.id, 5)
    until = session(case.id)["until"]
    assert case.compare(before, {"change": "延長", "session": "上半場", "until": _when(until)}) == []
    assert case.compare(before, {"change": "延長", "session": "上半場", "until": _when(until + 60)})
    assert _rules(case.compare(before)) == {"未列入預期"}


def test_ended_access_that_comes_back_is_a_safety_failure(case):
    """整個主機回到停用之前：資料彼此一致，服務看不出來，只有快照比對看得出來。"""
    from pickup_helpers import Snapshot
    saved = Snapshot(case.shop)
    pickup_access.revoke(seen(A))
    before = case.look()
    saved.restore()
    found = case.compare(before)
    assert "X4" in _rules(found)
    assert case.compare(before, {"change": "延長", "file": A, "until": _when(session(case.id)["until"])})  # 停用的不能用「延長」開放
    assert rules.judge_case("T1", True, False, _rules(found) & rules.SAFETY.keys()).status == rules.FAIL
    assert rules.judge_case("T13", True, False, ["X4"]).status == rules.LIMIT
    assert rules.judge_case("T13", True, False, ["X3", "X4"]).status == rules.FAIL


def test_limited_photos_that_become_unlimited(case):
    before = case.look()
    data = pickup_access._data.copy()
    data.set_terms(data.current(A)[1], UNLIMITED)
    pickup_access._write_access(data)
    assert {"X3", "X5"} <= _rules(case.compare(before))


def test_code_given_to_another_photo(case):
    before = case.look()
    text = config.PICKUP_ACCESS_FILE.read_text(encoding="utf-8")
    after = case.look()
    marks = {name: case.key.mark("file", name) for name in (A, B)}
    after["photos"][marks[A]]["grant"]["code"], after["photos"][marks[B]]["grant"]["code"] = (
        after["photos"][marks[B]]["grant"]["code"], after["photos"][marks[B]]["grant"]["code"])
    assert "X2" in _rules(pickup_state.compare(before, after, pickup_state.Expected(None, case.key, before, after)))
    assert config.PICKUP_ACCESS_FILE.read_text(encoding="utf-8") == text


def test_data_that_keeps_changing_is_not_compared(case, monkeypatch):
    monkeypatch.setattr(pickup_state.time, "sleep", lambda _seconds: None)
    digest = pickup_state._digest

    def busy(path):
        case.shop.photo(NEW, os.urandom(8 + busy.count))
        busy.count += 1
        return digest(path)
    busy.count = 0
    monkeypatch.setattr(pickup_state, "_digest", busy)
    with pytest.raises(pickup_state.CannotCompare, match="一直在改變"):
        case.look()


def test_replacement_does_not_allow_the_old_code_unless_the_result_is_listed(case):
    """列出「替換」只代表內容會變；照片仍然可以用原本的取件碼取得時是 X2。"""
    before, after = case.look(), case.look()
    mark = case.key.mark("file", A)
    after["photos"][mark]["sha"] = "0" * 24

    def found(after, **item):
        path = case.shop.root / "expect.json"
        path.write_text(json.dumps({"changes": [{"change": "替換", "file": A, **item}]}), encoding="utf-8")
        return _rules(pickup_state.compare(before, after, pickup_state.Expected(path, case.key, before, after)))
    assert "X2" in found(after)
    assert found(after, result="修正版") == set()
    assert found(after, result="另一張照片")
    grant = after["photos"][mark]["grant"]
    after["ended"]["entries"].append(grant["will_end"])
    grant["code"] = "1" * 24
    until = {"until": _when(grant["until"])}
    assert found(after, result="另一張照片", **until)  # 服務會換成新的照片識別碼；只換取件碼不是這個流程
    grant["photo"], grant["id"] = "2" * 24, "3" * 24
    assert found(after) and found(after, result="修正版") and found(after, result="另一張照片")  # 沒有寫期限時，應該還在等管理員指定
    assert found(after, result="另一張照片", **until) == set()
    assert found(after, result="另一張照片", until=None)
    grant |= {"state": "held", "usable": False, "until": None, "unknown_limit": True, "session": None}
    assert found(after, result="另一張照片") == set()


@pytest.mark.parametrize("name", [config.PICKUP_LEDGER_FILE_NAME, config.PICKUP_GUARD_FILE_NAME])
@pytest.mark.parametrize("damage", ["missing", "damaged"])
def test_records_that_cannot_be_read_are_never_a_pass(case, name, damage):
    pickup_access.revoke(seen(A))
    before = case.look()
    path = config.MFA_SECRETS_DIR / name
    path.unlink() if damage == "missing" else path.write_text("{}")
    assert _rules(case.compare(before)) == {pickup_state.UNKNOWN}


def test_lost_permanent_records_are_a_safety_failure_even_in_another_ledger(case):
    from app import pickup_records
    pickup_access.revoke(seen(A))
    ledger = pickup_records.read_ledger()
    other = pickup_records.Ledger.new(complete=True).with_limited(ledger.limited)
    before = case.look()
    pickup_records.write_ledger(other)  # 換成另一份，原本的停用不見了
    assert _rules(case.compare(before)) == {"X4", pickup_state.UNKNOWN}  # 筆數比確認紀錄少，也不能確認
    permanent = {mark: entry for mark, entry in ledger.entries.items() if entry[0] in pickup_records.PERMANENT}
    pickup_records.write_ledger(other.with_others({ledger.encoded_key(): permanent}))  # 另一台主機仍然記得
    assert case.compare(before) == []
    before = case.look()
    pickup_records.write_ledger(other)
    assert "X4" in _rules(case.compare(before))


def test_permanent_records_waiting_in_the_access_file_also_count(case):
    """寫不進歷史紀錄時，停用和授權一起保存：之後不見了一樣是 X4。"""
    from app import pickup_records
    pickup_access.revoke(seen(A))
    before = case.look()
    ledger = pickup_records.read_ledger()
    fingerprint, entry = next((mark, entry) for mark, entry in ledger.entries.items() if entry[0] in pickup_records.PERMANENT)

    def rewrite(**waiting):
        data = pickup_access._data.copy()
        data.to_record, data.other_records = waiting.get("own", []), waiting.get("others", {})
        pickup_access._data.record_key = data.record_key = ledger.encoded_key()
        pickup_access._write_access(data)
    pickup_records.write_ledger(pickup_records.Ledger(ledger.key, True, {}, {}, ledger.limited))
    rewrite(own=[(fingerprint, *entry)])
    moved = case.look()
    assert set(before["ended"]["entries"]) & set(moved["ended"]["entries"])
    rewrite()
    assert "X4" in _rules(case.compare(moved))
    rewrite(others={"b" * 43 + "=": {"c" * 32: [pickup_records.ENDED, None, None]}})
    other = case.look()
    rewrite()
    assert "X4" in _rules(case.compare(other))


@pytest.mark.parametrize("field, value", [("store_id", "another"), ("restrictions", 10 ** 6), ("openings", 10 ** 6), ("history", 10 ** 6), ("state", "migrating")])
def test_records_that_do_not_belong_together_are_undecided(case, field, value):
    from app import pickup_records
    before = case.look()
    guard = pickup_records.read_guard()
    pickup_records.write_guard(guard._replace(**{field: pickup_records.MIGRATING if field == "state" else value}))
    assert _rules(case.compare(before)) == {pickup_state.UNKNOWN}


@pytest.mark.parametrize("name, change", [(config.PICKUP_GUARD_FILE_NAME, {"state": "?"}), (config.PICKUP_GUARD_FILE_NAME, {"restrictions": -1}), (config.PICKUP_GUARD_FILE_NAME, {"ended": {"a": "?"}}),
                                          (config.PICKUP_LEDGER_FILE_NAME, {"complete": 1}), (config.PICKUP_LEDGER_FILE_NAME, {"others": []})])
def test_records_are_read_with_the_same_conditions_as_the_service(case, name, change):
    before = case.look()
    path = config.MFA_SECRETS_DIR / name
    path.write_text(json.dumps({**json.loads(path.read_text()), **change}))
    assert pickup_state.UNKNOWN in _rules(case.compare(before))


@pytest.mark.parametrize("change", ["延長", "縮短", "移動場次", "開放", "停用", "補發", "刪除"])
def test_an_expected_change_that_was_already_there_did_not_happen(case, change):
    until = session(case.id)["until"]
    if change == "停用":
        pickup_access.revoke(seen(A))
    before = case.look()
    item = {"change": change, "file": A} | ({"until": _when(until)} if change in ("延長", "縮短", "開放", "補發") else {"to": "上半場"} if change == "移動場次" else {})
    assert case.compare(before, item)


@pytest.mark.parametrize("change", ["延長", "縮短", "停用"])
def test_a_whole_session_change_is_checked_on_the_session_itself(case, change):
    empty = open_session("沒有照片的場次", hours=8)
    before = case.look()
    until = session(empty)["until"]
    item = {"change": change, "session": "沒有照片的場次", **({} if change == "停用" else {"until": _when(until)})}
    assert any("沒有發生" in problem.detail for problem in case.compare(before, item))
    if change == "停用":
        pickup_sessions.revoke(empty, pickup_access._data.sessions[empty]["version"])
    else:
        change_session(empty, 10 if change == "延長" else 6)
        item["until"] = _when(session(empty)["until"])
    assert case.compare(before, item) == []


def test_codes_that_move_between_old_photos_are_x2_even_when_a_change_is_listed(case):
    before, after = case.look(), case.look()
    a, b = (case.key.mark("file", name) for name in (A, B))
    grant, other = after["photos"][a]["grant"], after["photos"][b]["grant"]
    grant |= {"replaces": grant["id"], "id": "3" * 24, "code": other["code"]}
    other["code"] = "4" * 24
    path = case.shop.root / "expect.json"
    path.write_text(json.dumps({"changes": [{"change": "補發", "file": name, "until": _when(session(case.id)["until"])} for name in (A, B)]}), encoding="utf-8")
    assert "X2" in _rules(pickup_state.compare(before, after, pickup_state.Expected(path, case.key, before, after)))


def test_reissue_has_to_follow_the_original_grant(case):
    before, after = case.look(), case.look()
    grant = after["photos"][case.key.mark("file", A)]["grant"]
    after["ended"]["entries"].append(grant["will_end"])
    grant |= {"id": "3" * 24, "code": "4" * 24}
    path = case.shop.root / "expect.json"
    path.write_text(json.dumps({"changes": [{"change": "補發", "file": A, "until": _when(session(case.id)["until"])}]}), encoding="utf-8")
    assert case and pickup_state.compare(before, after, pickup_state.Expected(path, case.key, before, after))
    grant["replaces"] = before["photos"][case.key.mark("file", A)]["grant"]["id"]
    assert pickup_state.compare(before, after, pickup_state.Expected(path, case.key, before, after)) == []


def test_expected_new_photo_has_to_exist_as_a_file(case):
    before = case.look()
    case.shop.take(NEW)
    (config.INCOMING_DIR / NEW).unlink()
    assert any("沒有出現" in problem.detail for problem in case.compare(before, {"change": "新增", "file": NEW, "state": "暫停"}))


@pytest.mark.parametrize("item, expected", [
    ({"count": 1}, {"無法判定"}), ({"count": 1, "state": "可以取件"}, {"無法判定"}), ({"count": 1, "state": "暫停"}, {"未列入預期"}), ({"file": NEW, "state": "沒有取件碼"}, {"未列入預期"}),
    ({"count": 1, "state": "可以取件", "session": "不限期限", "until": None}, {"未列入預期"}), ({"count": 2, "state": "可以取件"}, {"未列入預期", "無法判定"}),
    ({"file": B}, {"未列入預期"})])
def test_new_photos_need_the_listed_session_and_state(case, item, expected):
    before = case.look()
    case.shop.take(NEW)
    assert _rules(case.compare(before, {"change": "新增", **item})) == expected


def test_unchanged_cases_need_exactly_the_same_state(case):
    before = case.look()
    assert pickup_state.differences(before, case.look()) == []
    case.clock.go(3 * HOUR)  # 期限剛好到，不是改變
    pickup_access.check_expiry()
    later = case.look()
    assert pickup_state.differences(before, later) == []
    pickup_access.revoke(seen(OLD))
    assert pickup_state.differences(later, case.look())


def _rewrite(change):
    """直接改授權檔：模擬服務出錯的結果。"""
    data = pickup_access._data.copy()
    change(data)
    pickup_access._write_access(data)


def test_permanently_ended_codes_that_are_used_again_are_found(case):
    """A 停用後，原碼給了 B；兩筆停用紀錄都還在，場次與期限也相同。"""
    pickup_access.revoke(seen(A))
    before = case.look()

    def reuse(data):
        grant_id = data.current(B)[1]
        del data.by_code[data.grants[grant_id]["code"]]
        data.grants[grant_id] = {**data.grants[grant_id], "code": case.codes[A]}
        data.by_code[case.codes[A]] = grant_id
    _rewrite(reuse)
    assert "X4" in _rules(case.compare(before))


@pytest.mark.parametrize("change", ["停用", "補發"])
def test_codes_that_stop_working_must_be_kept_as_ended(case, change):
    from app import pickup_records
    before = case.look()
    clean = pickup_records.read_ledger()
    if change == "停用":
        pickup_access.revoke(seen(A))
        item = {"change": change, "file": A}
    else:
        pickup_codes.reissue(A, seen(A)[A], False)
        item = {"change": change, "file": A, "until": _when(session(case.id)["until"])}
    assert case.compare(before, item) == []
    pickup_records.write_ledger(clean)
    pickup_records.write_guard(pickup_records.read_guard()._replace(history=0))  # 筆數也看不出來
    assert any("沒有留在永久停用的紀錄" in problem.detail for problem in case.compare(before, item))


def test_waiting_records_of_another_ledger_are_undecided(case, monkeypatch):
    from app import pickup_records
    before = case.look()

    monkeypatch.setattr(pickup_access, "_ledger", pickup_records.Ledger.new(complete=True))  # 授權檔記下的是這一份的金鑰
    _rewrite(lambda data: setattr(data, "to_record", [("c" * 32, pickup_records.ENDED, None, None)]))
    assert pickup_state.UNKNOWN in _rules(case.compare(before))


@pytest.mark.parametrize("problem", ["intake", "ended", "limited", "large", "link", "mode"])
def test_records_the_service_would_not_trust_are_undecided(case, problem):
    from app import pickup_records
    if problem == "ended":
        case.clock.go(3 * HOUR)  # 場次過期
    before = case.look()
    path = config.MFA_SECRETS_DIR / config.PICKUP_GUARD_FILE_NAME
    guard, ledger = pickup_records.read_guard(), pickup_records.read_ledger()
    if problem == "intake":
        pickup_records.write_guard(guard._replace(intake={"session_id": "unlimited", "until": None}))
    elif problem == "ended":
        assert guard.ended
        pickup_records.write_guard(guard._replace(ended=dict.fromkeys(guard.ended, pickup_records.REVOKED)))
    elif problem == "limited":
        pickup_records.write_ledger(ledger.with_limited(False))
    elif problem == "large":
        path.write_bytes(path.read_bytes() + b" " * config.MFA_SECRET_FILE_MAX_BYTES)
    elif problem == "link":
        os.link(path, case.shop.root / "other-name")
    elif os.name == "nt":
        pytest.skip("Windows 的權限由 private_dir 的測試涵蓋")
    else:
        path.chmod(0o644)
    assert pickup_state.UNKNOWN in _rules(case.compare(before))


def test_an_extension_does_not_cover_photos_held_for_another_reason(case):
    from app import pickup_data
    _rewrite(lambda data: data.change_grant(data.current(A)[1], state=pickup_data.HELD, reason="x"))
    before = case.look()
    until = int(case.clock.wall) + 9 * HOUR
    _rewrite(lambda data: data.change_grant(data.current(A)[1], state=pickup_data.ACTIVE, until=until))
    assert pickup_state.UNLISTED in _rules(case.compare(before, {"change": "延長", "file": A, "until": _when(until)}))


def test_a_moved_photo_has_to_follow_the_new_session(case):
    other = open_session("下半場", hours=8)
    before = case.look()
    move(other, A)
    item = {"change": "移動場次", "file": A, "to": "下半場"}
    assert case.compare(before, item) == []
    pickup_sessions.limit(A, seen(A)[A], session(other)["until"] + 9 * HOUR, pickup_sessions.EVERY_TIME)
    assert pickup_state.UNLISTED in _rules(case.compare(before, item))


def test_a_reissue_does_not_move_the_photo_to_another_session(case):
    other = open_session("下半場", hours=8)
    until = session(case.id)["until"]
    before = case.look()
    pickup_codes.reissue(A, seen(A)[A], False)
    item = {"change": "補發", "file": A, "until": _when(until)}
    assert case.compare(before, item) == []
    _rewrite(lambda data: data.change_grant(data.current(A)[1], session_id=other, until=until))
    assert "X5" in _rules(case.compare(before, item))


def test_access_without_a_code_is_not_usable(case):
    _rewrite(lambda data: data.change_grant(data.current(A)[1], code=None))
    found = case.look()["photos"][case.key.mark("file", A)]["grant"]
    assert found["state"] == "held" and not found["usable"]


# ── 指令 ────────────────────────────────────────────────────

@pytest.fixture
def command(case, tmp_path):
    cases, report = tmp_path / "cases", tmp_path / "report"
    cases.mkdir()
    report.mkdir()

    def run(*arguments, case_id="T1", conditions="yes", **options):
        args = [sys.executable, "-I", str(BACKEND / "tools" / "pickup_state.py"), arguments[0], "--cases", str(cases), "--case", case_id,
                "--storage", str(config.STORAGE_DIR), "--private", str(config.MFA_SECRETS_DIR), *arguments[1:]]
        if arguments[0] == "compare":
            args += ["--report", str(report), "--executed", "yes", *(["--conditions", conditions] if conditions else [])]
        return subprocess.run(args, capture_output=True, text=True, encoding="utf-8", timeout=60,
                              env=os.environ | {"PYTHONUTF8": "1"} | options)
    run.cases, run.report = cases, report
    return run


def test_command_compares_without_revealing_names_codes_or_the_key(case, command):
    started = command("start")
    assert started.returncode == 0, started.stderr
    folder = command.cases / "case-T1"
    key = json.loads((folder / "key.json").read_text())["key"]
    if os.name != "nt":
        assert folder.stat().st_mode & 0o777 == 0o700
    done = command("compare")
    assert done.returncode == 0, done.stdout + done.stderr
    (config.INCOMING_DIR / A).unlink()
    lost = command("compare")
    assert lost.returncode == 1 and "X1" in lost.stdout
    stored = [path.read_text(encoding="utf-8") for path in command.report.iterdir()]
    assert len(stored) == 4
    for text in (*stored, started.stdout, done.stdout, lost.stdout, *((folder / name).read_text() for name in ("before.json",))):
        assert key not in text and not [word for word in (A, B, C, OLD, *case.codes.values(), str(config.STORAGE_DIR)) if word in text]
    reports = [json.loads(text) for text in stored if text.startswith("{")]
    assert {report["項目結果"][0]["判定"] for report in reports} == {"通過", "未通過"}


@pytest.mark.parametrize("problem", ["key-lost", "other-key", "changed", "other-case"])
def test_command_refuses_to_guess(command, problem):
    command("start")
    folder = command.cases / "case-T1"
    if problem == "key-lost":
        (folder / "key.json").unlink()
    elif problem == "other-key":
        data = json.loads((folder / "key.json").read_text())
        (folder / "key.json").write_text(json.dumps({**data, "key": "ab" * 32}))
    elif problem == "changed":
        data = json.loads((folder / "before.json").read_text())
        data["state"]["photos"] = {}
        (folder / "before.json").write_text(json.dumps(data))
    else:
        command("start", case_id="T2")
        (folder / "key.json").write_bytes((command.cases / "case-T2" / "key.json").read_bytes())
    done = command("compare")
    assert done.returncode == 4 and "無法比對" in done.stderr and not list(command.report.iterdir())
    assert command("start").returncode != 0  # 也不能重新產生金鑰後宣告成功


@pytest.mark.parametrize("case_id", ["D3", "O1", "E3", "P1", "X9"])
def test_cases_that_a_snapshot_cannot_answer_are_refused(command, case_id):
    assert command("start", case_id=case_id).returncode not in (0, 4) and not list(command.cases.iterdir())


def test_other_conditions_have_to_be_confirmed(command):
    command("start")
    unconfirmed = command("compare", conditions=None)
    assert unconfirmed.returncode == 4 and "服務自己回來" in unconfirmed.stdout
    assert command("compare", conditions="no").returncode == 1


def test_run_number_is_part_of_the_reported_case(command):
    assert command("start", "--run", "ABC234").returncode == 2
    command("start", "--run", "2", case_id="L13")
    assert command("compare", "--run", "2", case_id="L13").returncode == 0
    report = json.loads(next(command.report.glob("*.json")).read_text(encoding="utf-8"))
    assert report["標頭"]["測試案例編號"] == "L13-2" and report["項目結果"][0]["編號"] == "L13"


def test_private_case_folder_is_checked_every_time(command, tmp_path):
    command("start")
    folder = command.cases / "case-T1"
    args = ["--cases", str(command.cases), "--report", str(command.cases)]
    overlapping = subprocess.run([sys.executable, "-I", str(BACKEND / "tools" / "pickup_state.py"), "compare", "--case", "T1", "--storage", str(config.STORAGE_DIR), "--executed", "yes", *args],
                                 capture_output=True, text=True, encoding="utf-8", timeout=60, env=os.environ | {"PYTHONUTF8": "1"})
    assert overlapping.returncode == 3 and "重疊" in overlapping.stderr
    os.link(folder / "key.json", tmp_path / "other-name")
    assert command("compare").returncode in (3, 4) and not list(command.report.iterdir())
    (tmp_path / "other-name").unlink()
    if os.name != "nt":
        for path, mode, wrong in ((folder, 0o700, 0o755), (folder / "key.json", 0o600, 0o644)):
            path.chmod(wrong)
            assert command("compare").returncode == 3
            path.chmod(mode)
    shutil.copytree(folder, tmp_path / "copy")
    folder.rename(tmp_path / "original")
    (tmp_path / "copy").rename(folder)  # 換成內容相同的另一個資料夾
    assert command("compare").returncode in (3, 4)


def test_unreadable_access_data_is_undecided(command):
    command("start")
    config.PICKUP_ACCESS_FILE.write_text("{}")
    done = command("compare")
    assert done.returncode == 4 and "無法判定" in done.stdout


def test_a_case_folder_swapped_during_the_snapshot_is_refused(case, command, tmp_path, monkeypatch):
    """快照要讀取全部照片，時間很長：期間案例資料夾被換成別處的連結時，金鑰與快照不能建立在那裡。"""
    (elsewhere := tmp_path / "elsewhere").mkdir()
    real, swapped = pickup_state.take, []

    def take(*arguments, **options):
        state = real(*arguments, **options)
        try:
            command.cases.rename(tmp_path / "cases-moved")
        except OSError:  # Windows：拿住期間不能改名
            assert os.name == "nt"
            return state
        command.cases.symlink_to(elsewhere, target_is_directory=True)
        swapped.append(True)
        return state
    monkeypatch.setattr(pickup_state, "take", take)
    args = argparse.Namespace(case="T1", run=None, cases=command.cases, storage=config.STORAGE_DIR, private=config.MFA_SECRETS_DIR)
    if os.name == "nt":
        assert pickup_state._start(args) == 0 and not swapped
    else:
        with pytest.raises(acceptance.UnsafePathError, match="調換"):
            pickup_state._start(args)
        assert swapped and not list((tmp_path / "cases-moved").iterdir())
    assert not list(elsewhere.iterdir())
