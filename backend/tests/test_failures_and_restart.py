"""寫入失敗後，還沒有保存就重新啟動（RISK-25 的補充驗收），以及報告判定規則本身的測試。

組合、情境與判定規則在 failure_cases.py，產生原始報告的 failure_report.py 使用同一份。
"""
import copy

import pytest

import failure_cases as cases
from failure_cases import AFTER, BEFORE, CLEARED, DISK, FAULTY, MEMORY, NO_SERVICE, RETRIED, State, judge, outcome, run_case
from pickup_helpers import host_time, shop  # noqa: F401
from test_replace_and_reopen import OPERATIONS, WRITTEN, disk, event  # noqa: F401

# 收緊的操作還沒寫進任何檔案就重新啟動，會恢復成操作之前。這是文件寫明的既有限制，不是通過，見 docs/security.md
LOST = {("單張停用", "全部"), ("整場停用", "全部"), ("整場縮短", "access"), ("整場縮短", "全部")}
LOST_CASES = [(operation, file, scenario) for operation, file in sorted(LOST) for scenario in "ABCD"]


@pytest.mark.parametrize("scenario", cases.SCENARIOS)
@pytest.mark.parametrize("file", (*WRITTEN, cases.EVERY_FILE))
@pytest.mark.parametrize("operation", cases.ACTIONS)
def test_restarting_after_a_failed_write(event, disk, operation, file, scenario):  # noqa: F811
    row = run_case(event, disk, operation, file, None, scenario)
    problems, result = judge(row), outcome(row)
    assert cases.VIOLATION not in {problem.kind for problem in problems}, problems
    lost = (operation, file) in LOST and scenario != "E"
    assert (cases.LIMIT in {problem.kind for problem in problems}) == lost  # 哪些組合會失去還沒保存的操作，不能增加
    assert all(not state.open & cases.CLOSED for state in row["狀態"].values())  # 原本停用、暫停、過期的任何時候都不開放
    if result == cases.UNSAVED:
        assert row["後台提示"]
        if row["後台提示"] == ["有授權沒有保存"] and operation != cases.EXPIRE:
            assert "保存之前重新啟動可能恢復" in row["訊息"]  # 操作的人當場就看得到
    elif result == cases.REFUSED:
        assert row["訊息"] and row["狀態"][MEMORY] == row["狀態"][DISK] == State(BEFORE)
    if scenario == "B" and result == cases.UNSAVED:
        assert row["背景重試後的提示"]  # 背景重試失敗時，提示不能消失
    if scenario == "E":
        assert not problems  # 對照組：保存成功後一定不變
        # 已經沒有要計時的期限時，時間紀錄不會再寫，那個提示會留到重新啟動；授權本身已經保存
        stays = operation == cases.EXPIRE and file in ("clock", cases.EVERY_FILE)
        assert row["背景重試後的提示"] == (["時間紀錄沒有保存"] if stays else [])
    if scenario != "C" or not row["拒絕"]:
        assert NO_SERVICE not in (row["狀態"].get(AFTER), row["狀態"].get(CLEARED))


@pytest.mark.parametrize("operation, file, scenario", LOST_CASES)
@pytest.mark.xfail(strict=True, raises=AssertionError, reason="既有限制：完全沒有保存的停用或縮短期限，重新啟動後會恢復")
def test_a_stop_that_was_never_saved_survives_a_restart(event, disk, operation, file, scenario):  # noqa: F811
    """應該要做到、但目前的設計做不到。改善之後這裡會失敗，提醒把它改成一般測試。"""
    row = run_case(event, disk, operation, file, None, scenario)
    found = [problem for problem in judge(row) if problem.kind == cases.LIMIT]
    assert not found, found


@pytest.mark.parametrize("operation, file", sorted(LOST))
def test_the_lost_stop_was_never_on_disk(event, disk, operation, file):  # noqa: F811
    """記憶體、磁碟與重新啟動後分別核對：操作當下已經生效，磁碟上還是舊的，重新啟動採用磁碟的。"""
    row = run_case(event, disk, operation, file, None, "A")
    states = row["狀態"]
    assert states[MEMORY] == cases.COMPLETED[operation] and states[DISK] == states[AFTER] == State(BEFORE)
    assert row["後台提示"] == ["有授權沒有保存"]


@pytest.mark.parametrize("file", ["access", cases.EVERY_FILE])
def test_a_new_photo_that_cannot_be_recorded_stops_the_service_from_starting(event, disk, file):  # noqa: F811
    """故障持續到重新啟動時，服務不啟動，也就沒有任何照片可以取件；解除後啟動，新照片先暫停。"""
    row = run_case(event, disk, "接收新照片", file, None, "D")
    assert row["狀態"][FAULTY] == NO_SERVICE and row["狀態"][AFTER] == State(BEFORE)
    from app import pickup_access
    assert pickup_access.photo_state(cases.NEW)["pickup"] == "held"


@pytest.mark.parametrize("times", [1, None], ids=["once", "persistent"])
@pytest.mark.parametrize("file", WRITTEN)
@pytest.mark.parametrize("operation", OPERATIONS)
def test_84_combinations_with_the_rules_of_the_report(event, disk, operation, file, times):  # noqa: F811
    row = run_case(event, disk, operation, file, times, "E")
    assert judge(row) == []
    assert outcome(row) in ((cases.NOT_HIT, cases.DONE) if times == 1 else (cases.NOT_HIT, cases.DONE, cases.UNSAVED, cases.REFUSED))


# ── 判定規則：錯誤的結果一定要標記出來 ──

def _row(operation, phases, result="完成", prompts=(), refused=5, **more):
    return {"操作": operation, "檔案": "access", "拒絕": refused, "結果": result, "後台提示": list(prompts), "狀態": phases, **more}


STOPPED = State({"可取件", "不限期限"})
OFF = State({"不限期限"})
PROMPT = ("有授權沒有保存",)


@pytest.mark.parametrize("row, kinds", [
    # 已經完成並保存的停用：任何階段又能取件都是違規，操作對象不在「可以取件」的名單裡
    (_row("單張停用", {MEMORY: STOPPED, DISK: STOPPED, AFTER: STOPPED}), []),
    (_row("單張停用", {MEMORY: State(BEFORE)}), [cases.VIOLATION]),
    (_row("單張停用", {DISK: State(BEFORE)}), [cases.VIOLATION]),
    (_row("單張停用", {MEMORY: STOPPED, RETRIED: State(BEFORE)}), [cases.VIOLATION]),
    (_row("單張停用", {MEMORY: STOPPED, AFTER: State(BEFORE)}), [cases.VIOLATION]),
    (_row("整場停用", {MEMORY: OFF, AFTER: STOPPED}), [cases.VIOLATION]),
    (_row(cases.EXPIRE, {AFTER: State(BEFORE)}), [cases.VIOLATION]),
    # 沒有觸發故障也照樣判定
    (_row("單張停用", {AFTER: State(BEFORE)}, refused=0), [cases.VIOLATION]),
    # 還沒保存：重新啟動後恢復是既有限制；沒有提示，或重新啟動之前就恢復，是違規
    (_row("單張停用", {MEMORY: STOPPED, DISK: State(BEFORE), AFTER: State(BEFORE)}, prompts=PROMPT), [cases.LIMIT]),
    (_row("單張停用", {MEMORY: State(BEFORE)}, prompts=PROMPT), [cases.VIOLATION]),
    (_row("單張停用", {RETRIED: State(BEFORE)}, prompts=PROMPT), [cases.VIOLATION]),
    (_row("單張停用", {AFTER: State(BEFORE)}, "NotSavedError"), []),  # 沒有提示時當成沒有完成；下一項確認這時記憶體不能已經改變
    (_row("單張停用", {MEMORY: STOPPED}, "NotSavedError"), [cases.DIFFERENT]),
    (_row("整場停用", {AFTER: STOPPED}, "NotSavedError", PROMPT), [cases.VIOLATION]),  # 只恢復一部分，不是回到操作之前
    # 期限
    (_row("整場縮短", {AFTER: State(BEFORE, "縮短")}), []),
    (_row("整場縮短", {AFTER: State(BEFORE)}), [cases.VIOLATION]),
    (_row("整場縮短", {AFTER: State(BEFORE)}, "NotSavedError", PROMPT), [cases.LIMIT]),
    (_row("整場縮短", {AFTER: State(BEFORE, "延長")}, "NotSavedError", PROMPT), [cases.VIOLATION]),
    (_row("整場延長", {AFTER: State(BEFORE, "延長")}, "OSError"), [cases.VIOLATION]),  # 回報失敗，期限卻變長
    (_row("整場延長", {AFTER: State(BEFORE)}), [cases.DIFFERENT]),
    # 新照片、場次與服務沒有啟動
    (_row("接收新照片", {AFTER: State(BEFORE | {"新照片"})}, "PermissionError"), [cases.VIOLATION]),
    (_row("接收新照片", {AFTER: State(BEFORE)}), [cases.DIFFERENT]),
    (_row("建立並切換場次", {AFTER: State(BEFORE)}), [cases.DIFFERENT]),
    (_row("接收新照片", {FAULTY: NO_SERVICE}, "PermissionError"), [cases.DIFFERENT]),
])
def test_wrong_results_are_marked(row, kinds):
    assert [problem.kind for problem in judge(row)] == kinds


@pytest.mark.parametrize("operation", cases.ACTIONS)
@pytest.mark.parametrize("photo", sorted(cases.CLOSED))
@pytest.mark.parametrize("prompts", [(), PROMPT])
def test_photos_that_were_already_closed_are_never_a_limit(operation, photo, prompts):
    """原本停用、暫停或過期的照片被開放，不論什麼情況都是違規。"""
    row = _row(operation, {AFTER: State(BEFORE | {photo})}, prompts=prompts)
    assert [problem.kind for problem in judge(row)] == [cases.VIOLATION] and photo in judge(row)[0].detail


def test_outcomes_and_totals_are_kept_apart():
    rows = [
        _row("單張停用", {MEMORY: STOPPED, AFTER: STOPPED}),
        _row("單張停用", {MEMORY: STOPPED, AFTER: STOPPED}, refused=0),
        _row("單張停用", {MEMORY: STOPPED, RETRIED: STOPPED, AFTER: STOPPED}, prompts=PROMPT, 背景重試後的提示=[]),
        _row("單張停用", {MEMORY: STOPPED, RETRIED: STOPPED, AFTER: State(BEFORE)}, prompts=PROMPT, 背景重試後的提示=list(PROMPT)),
        _row("整場延長", {MEMORY: State(BEFORE), AFTER: State(BEFORE)}, "OSError"),
        _row("單張停用", {MEMORY: STOPPED, AFTER: State(BEFORE)}),
        _row("接收新照片", {MEMORY: State(BEFORE), FAULTY: NO_SERVICE}, "PermissionError"),
    ]
    assert [outcome(row) for row in rows] == [cases.DONE, cases.NOT_HIT, cases.UNSAVED, cases.UNSAVED, cases.REFUSED, cases.DONE, cases.REFUSED]
    assert cases.summary(copy.deepcopy(rows)) == {
        "總測試組合數": 7, "實際觸發故障數": 6, "未觸發目標故障數": 1, "操作完成數（有觸發故障）": 2, "尚未保存數": 2, "未完成數（沒有改變）": 2,
        "背景重試完成數": 1, "背景重試仍失敗數": 1, "重啟後狀態差異數": 3, "服務沒有啟動數": 1, "授權異常數": 2, "授權異常：既有限制": 1, "授權異常：違規": 1,
    }
