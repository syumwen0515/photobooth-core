"""寫入失敗的組合：執行、判定與統計。pytest 與 failure_report.py 都使用這裡的規則，報告和測試不會各說各話。

每一列分開記錄：記憶體中的授權、磁碟上已經保存的授權（重新啟動會採用的）、還沒有保存的操作、重新啟動後的實際狀態，
以及後台有沒有提示。judge() 依操作種類、保存結果與階段各自算出應有的狀態，不使用一份共用的允許名單。
"""
from collections import Counter
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Set

from app import config, pickup_access, pickup_data, pickup_recovery, pickup_records, private_dir
from pickup_helpers import HOUR, session
from test_replace_and_reopen import ACTIVE, EXPIRED, FILES, HELD, NEW, OPEN, OPERATIONS, REVOKED, TARGET, UNLIMITED, WRITTEN

NAMES = {ACTIVE: "可取件", TARGET: "操作對象", REVOKED: "已停用", HELD: "暫停", EXPIRED: "已過期", UNLIMITED: "不限期限", NEW: "新照片"}
CLOSED = {NAMES[name] for name in (REVOKED, HELD, EXPIRED)}  # 操作之前就不能取件，任何階段都不能開放
BEFORE = {NAMES[name] for name in OPEN}
EVERY_FILE = "全部"

NOT_HIT, DONE, UNSAVED, REFUSED = "未觸發目標故障", "操作完成", "已生效但尚未保存", "未完成，沒有改變"
MEMORY, DISK, RETRIED, FAULTY, AFTER, CLEARED = (
    "操作後的記憶體", "操作後的磁碟", "背景重試後的記憶體", "故障中重新啟動後", "重新啟動後", "故障解除並重試後")
RESTARTS = (FAULTY, AFTER)
SCENARIOS = {
    "A": "持續故障，沒有背景重試就重新啟動；啟動時故障已經解除",
    "B": "背景重試仍然失敗後重新啟動；啟動時故障已經解除",
    "C": "重新啟動期間故障仍然存在",
    "D": "重新啟動後才解除故障，背景重試，再重新啟動一次",
    "E": "對照組：故障解除，背景保存成功後才重新啟動",
}


class State(NamedTuple):
    """能不能取件由這三項決定。until：場次的取件期限，和操作之前比較。"""

    open: Set[str]
    until: str = "原本"   # 延長、原本、縮短
    intake: str = "原本"  # 新照片歸到哪一個場次


NO_SERVICE = State(set(), "服務沒有啟動", "服務沒有啟動")
_LATER = {"縮短": 0, "原本": 1, "延長": 2}


def _expire(event) -> None:
    """場次的取件期限過了，由背景檢查寫成已過期。"""
    event.clock.go(8 * HOUR, check=False)
    pickup_access.check_expiry()


EXPIRE = "照片到期"
ACTIONS = {name: act for name, (act, _) in OPERATIONS.items()} | {EXPIRE: _expire}
COMPLETED = {
    "接收新照片": State(BEFORE | {NAMES[NEW]}),
    "單張停用": State(BEFORE - {NAMES[TARGET]}),
    "整場延長": State(BEFORE, "延長"),
    "整場縮短": State(BEFORE, "縮短"),
    "整場停用": State({NAMES[UNLIMITED]}),
    "建立並切換場次": State(BEFORE, intake="新場次"),
    "背景時間紀錄": State(BEFORE),
    EXPIRE: State({NAMES[UNLIMITED]}),
}


# ── 執行 ──

def names_of(file: str) -> Set[str]:
    paths = {"access": config.PICKUP_ACCESS_FILE.name, "codes": config.PHOTO_CODES_FILE.name}
    return {paths.get(one) or getattr(config, FILES[one]) for one in (WRITTEN if file == EVERY_FILE else (file,))}


class _Before(NamedTuple):
    session_id: str
    until: int


def _look(before: _Before, data: pickup_data.Data) -> State:
    clock = pickup_access.pickup_clock.read()
    opened = {label for name, label in NAMES.items()
              if (known := data.current(name)) and data.refusal(known[1], clock) is None and not data.photos[known[0]].get("changed")}
    until = data.sessions.get(before.session_id, {}).get("until", 0)
    until = "縮短" if until < before.until else "延長" if until > before.until else "原本"
    return State(opened, until, "原本" if (data.intake or {}).get("session_id") == before.session_id else "新場次")


def _in_memory(event, before: _Before) -> State:
    """用正式的取件判斷核對每一個取件碼，不只看紀錄。"""
    state = _look(before, pickup_access._data)
    assert {NAMES[name] for name in event.open()} == state.open & {NAMES[name] for name in event.codes}
    return state


def _on_disk(before: _Before) -> Optional[State]:
    """現在磁碟上的檔案，重新啟動時會判斷成什麼；只讀取，不修改。"""
    files = pickup_access.read_files(config.PICKUP_ACCESS_FILE, config.PHOTO_CODES_FILE)
    return _look(before, pickup_recovery.resolve(files, pickup_access._file_info).data)


def _prompts() -> List[str]:
    """後台總覽現在會看到的提示。"""
    status = pickup_access.status()
    return [text for key, text in (("unsaved", "有授權沒有保存"), ("clock_unsaved", "時間紀錄沒有保存"), ("problem", "授權資料讀不到")) if status[key]]


def _restart(event, before: _Before) -> State:
    try:
        event.shop.restart()
    except RuntimeError as exc:  # lifecycle 也不攔截：服務停止啟動，沒有任何照片可以取件
        if "安全補發取件碼" not in str(exc):
            raise
        return NO_SERVICE
    return _in_memory(event, before)


def run_case(event, disk, operation: str, file: str, times: Optional[int], scenario: str) -> Dict[str, Any]:
    """在 file 替換失敗 times 次（None 是一直失敗）時執行 operation，再依 scenario 重新啟動。"""
    before = _Before(event.id, session(event.id)["until"])
    states: Dict[str, State] = {}
    disk.fail(times, names=names_of(file))
    message = None
    try:
        result = ACTIONS[operation](event)
        message, result = getattr(result, "problem", None), "完成"
    except (OSError, private_dir.PrivateDirError, pickup_records.LedgerFullError) as exc:
        message, result = str(exc), type(exc).__name__
    row = {"操作": operation, "檔案": file, "失敗次數": times or "持續", "情境": scenario, "拒絕": len(disk.raised), "替換": len(disk.tries),
           "等待": round(sum(disk.waits), 3), "結果": result, "訊息": message, "後台提示": _prompts()}
    states[MEMORY], states[DISK] = _in_memory(event, before), _on_disk(before)
    if scenario == "E":
        disk.times = 0
    if scenario in "BE":
        pickup_access.retry_save()
        pickup_access.check_expiry()
        states[RETRIED] = _in_memory(event, before)
        row["背景重試後的提示"] = _prompts()
    if scenario in "AB":
        disk.times = 0
    if scenario in "CD":
        states[FAULTY] = _restart(event, before)
        row["重新啟動後的提示"] = ["服務沒有啟動"] if states[FAULTY] == NO_SERVICE else _prompts()
    if scenario == "D":
        disk.times = 0
        if states[FAULTY] != NO_SERVICE:
            pickup_access.retry_save()
            pickup_access.check_expiry()
            states[CLEARED] = _in_memory(event, before)
    if scenario != "C":
        states[AFTER] = _restart(event, before)
        row["重新啟動後的提示"] = _prompts()
    return row | {"狀態": states}


# ── 判定：只看記錄下來的內容，不使用正式程式 ──

def outcome(row: Dict[str, Any]) -> str:
    if not row["拒絕"]:
        return NOT_HIT
    if row["後台提示"]:
        return UNSAVED
    return DONE if row["結果"] == "完成" else REFUSED


def expected(row: Dict[str, Any], phase: str) -> Optional[State]:
    """這個階段應有的狀態。已經生效的操作（不論有沒有保存）之後都應該維持；沒有完成的不能改變任何授權。磁碟在保存之前沒有應有的狀態。"""
    result = outcome(row)
    if phase == DISK and result == UNSAVED:
        return None
    return State(BEFORE) if result == REFUSED else COMPLETED[row["操作"]]


class Problem(NamedTuple):
    phase: str
    kind: str    # 差異、既有限制、違規
    detail: str


DIFFERENT, LIMIT, VIOLATION = "差異（沒有放寬）", "授權異常：既有限制", "授權異常：違規"


def judge(row: Dict[str, Any]) -> List[Problem]:
    """找出每個階段和應有狀態不同的地方。

    多開放了照片，或期限比應有的晚，就是授權異常。其中只有「還沒保存、後台當時也提示了，重新啟動後恢復成操作之前」是文件寫明的既有限制，
    仍然列為授權異常，不算通過；其餘都是違規。
    """
    found = []
    for phase, state in row["狀態"].items():
        want = expected(row, phase)
        if want is None or state == want:
            continue
        if state == NO_SERVICE:
            found.append(Problem(phase, DIFFERENT, "服務沒有啟動，全部不能取件"))
            continue
        more, less = state.open - want.open, want.open - state.open
        looser = more or _LATER[state.until] > _LATER[want.until]
        undone = phase in (*RESTARTS, CLEARED) and outcome(row) == UNSAVED and state == State(BEFORE) and not more & CLOSED
        detail = "；".join(text for text in (
            more and f"多開放 {'、'.join(sorted(more))}", less and f"少開放 {'、'.join(sorted(less))}",
            state.until != want.until and f"期限是{state.until}，應該是{want.until}",
            state.intake != want.intake and f"收件場次是{state.intake}，應該是{want.intake}") if text)
        found.append(Problem(phase, (LIMIT if undone else VIOLATION) if looser else DIFFERENT, detail))
    return found


def restart_changed(row: Dict[str, Any]) -> bool:
    """重新啟動前後，實際的授權狀態有沒有不同。"""
    states = row["狀態"]
    last = states.get(RETRIED, states[MEMORY])
    return any(states[phase] != last for phase in RESTARTS if phase in states)


def summary(rows: Iterable[Dict[str, Any]]) -> Dict[str, int]:
    rows = list(rows)
    results, kinds = Counter(outcome(row) for row in rows), Counter()
    for row in rows:
        kinds.update({problem.kind for problem in judge(row)})
    retried = [row for row in rows if outcome(row) == UNSAVED and "背景重試後的提示" in row]
    return {
        "總測試組合數": len(rows),
        "實際觸發故障數": len(rows) - results[NOT_HIT],
        "未觸發目標故障數": results[NOT_HIT],
        "操作完成數（有觸發故障）": results[DONE],
        "尚未保存數": results[UNSAVED],
        "未完成數（沒有改變）": results[REFUSED],
        "背景重試完成數": sum(not row["背景重試後的提示"] for row in retried),
        "背景重試仍失敗數": sum(bool(row["背景重試後的提示"]) for row in retried),
        "重啟後狀態差異數": sum(map(restart_changed, rows)),
        "服務沒有啟動數": sum(NO_SERVICE in row["狀態"].values() for row in rows),
        "授權異常數": sum(any(problem.kind in (LIMIT, VIOLATION) for problem in judge(row)) for row in rows),
        "授權異常：既有限制": kinds[LIMIT],
        "授權異常：違規": kinds[VIOLATION],
    }
