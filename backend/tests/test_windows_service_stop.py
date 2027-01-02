"""正式服務停止驗證的判斷（.github/scripts/service_stop.py）。實際的服務只在 Windows service stop 流程執行。"""

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "service_stop", Path(__file__).resolve().parents[2] / ".github" / "scripts" / "service_stop.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

DONE = "INFO:     Application shutdown complete.\nINFO:     Finished server process [1]\n"


@pytest.mark.parametrize("exited, code, log, result", [
    (True, 0, DONE, check.NORMAL),
    (False, None, DONE, check.TIMED_OUT),
    (True, 0, "INFO:     Shutting down\n", check.FORCED),  # 強制結束時代碼也可能是 0
    (True, 0, "INFO:     Application shutdown complete.\n", check.FORCED),
    (True, 1, "", check.FORCED),
    (True, 0xC000013A, "", check.FORCED),
    (True, 0xC000013A, DONE, check.FORCED),  # 停止流程走完，但程序結束之前就等不及了
    (True, 0xC0000005, DONE, check.CRASHED),  # 紀錄完整也不能忽略非零代碼
    (True, 1, DONE, check.CRASHED),
])
def test_only_a_finished_stop_counts_as_normal(exited, code, log, result):
    assert check.classify(exited, code, log) == result


@pytest.mark.parametrize("code, log, result", [
    (-15, DONE, check.NORMAL),  # Linux：走完停止流程後，uvicorn 以收到的 SIGTERM 結束自己
    (-15, "INFO:     Shutting down\n", check.FORCED),
    (-9, "", check.FORCED),
    (-11, "", check.CRASHED),
    (0, DONE, check.CRASHED),
])
def test_linux_stops_by_the_signal_it_received(code, log, result):
    assert check.classify(True, code, log, normal=-15) == result


def _photo(name: str, number: int = 1, **changes) -> dict:
    return {"grant": f"g{number}", "photo": f"p{number}", "file": name, "recorded": f"h{number}", "state": "active", "reason": "", "code": f"c{number}"} | changes


ONE, TWO = "1700000000001_a.jpg", "1700000000002_b.jpg"


def _problems(grants: list, files: dict, broken: set = frozenset(), known: "list | None" = None) -> str:
    known = [_photo(ONE)] if known is None else known
    return "；".join(check.data_problems(
        {"grants": grants, "files": files}, {grant["file"]: grant for grant in known}, {"a.jpg": "h1", "b.jpg": "h2"}, broken, {ONE}))


def test_complete_data_has_no_problems():
    assert not _problems([_photo(ONE), _photo(TWO, 2)], {ONE: "h1", TWO: "h2"})


@pytest.mark.parametrize("grants, files, broken, expected", [
    ([_photo(ONE)], {ONE: "h1"}, set(), "照片遺失或重複：b.jpg"),
    ([_photo(ONE)], {ONE: "h1", TWO: "h2", "1700000000003_b.jpg": "h2"}, set(), "照片遺失或重複：b.jpg"),
    ([_photo(ONE)], {ONE: "h1", TWO: "other"}, set(), f"照片內容改變：{TWO}"),
    ([_photo(TWO, 2)], {ONE: "h1", TWO: "h2"}, set(), f"已完成的照片失去授權：{ONE}"),
    ([_photo(ONE, code="c9")], {ONE: "h1", TWO: "h2"}, set(), f"已完成的授權改變：{ONE}"),
    ([_photo(ONE), _photo(TWO, 2, code="c1")], {ONE: "h1", TWO: "h2"}, set(), "授權重複：code"),
    ([_photo(ONE), _photo(TWO, 2, recorded="h1")], {ONE: "h1", TWO: "h2"}, set(), f"授權和照片不符：{TWO}"),
    ([_photo(ONE), _photo(TWO, 2)], {ONE: "h1", TWO: "h2"}, {"b.jpg"}, f"不完整的照片可以取件：{TWO}"),
])
def test_every_kind_of_damage_is_reported(grants, files, broken, expected):
    assert expected in _problems(grants, files, broken)  # 總數相同也要發現對應錯誤
