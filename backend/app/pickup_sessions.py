"""限時場次：建立、結束、延長、縮短、移動照片、整場停用，以及單筆期限與主機時間的確認。

同一時間只有一種收件方式：不限期限，或一個限時場次。照片依系統收到的時間歸入當時的場次，不看拍攝時間與檔案修改時間。
每種變更都是一次寫入（規則見 pickup_access.py）：收緊立刻生效；放寬與建立全部寫入成功才生效，中斷時回到原狀。

每個操作先由 plan_*() 檢查並決定需要哪一種再次驗證，執行時在鎖裡重新檢查：畫面上的版本不同，或需要的驗證變嚴格，
就不執行。同一個要求重新送出（沒有收到回應）時認得出來，回傳成功但不改變任何資料。
"""

import logging
import time
from collections import Counter
from typing import Any, Dict, Iterable, List, NamedTuple, Optional, Tuple

from app import config, pickup_access, pickup_clock, pickup_data, pickup_records, private_dir
from app.pickup_access import ChangedError, NotSavedError
from app.pickup_data import Data

logger = logging.getLogger(__name__)

# 需要的再次驗證，數字越大越嚴格
NO_CHECK, WITHIN_SCOPE, EVERY_TIME = 0, 1, 2

_CHANGED = "場次或照片已經和畫面上不同，沒有做任何變更。請重新整理後再試一次"
_LATE = (pickup_data.LATE, pickup_data.SESSION_REVOKED)  # 只因為收到得太晚而暫停


class Plan(NamedTuple):
    check: int             # 執行前需要的再次驗證
    done: bool = False     # 同一個要求已經完成過，不再執行
    now: float = 0.0       # 判斷時採用的現在時間；執行時沿用同一個，不會和判斷的結果不同


class WouldExpireError(ChangedError):
    """縮短之後會立刻過期：admin 要先看到張數並確認。token 代表是哪些照片，確認時帶回。"""

    def __init__(self, message: str, token: str) -> None:
        super().__init__(message)
        self.token = token


def _session(data: Data, session_id: str) -> Dict[str, Any]:
    session = data.sessions.get(session_id)
    if session is None or session_id == pickup_data.UNLIMITED:
        raise ChangedError("找不到這個場次，沒有做任何變更。請重新整理後再試一次")
    return session


def _require_same_check(plan: Plan, allowed: int) -> None:
    if plan.check > allowed:
        raise ChangedError("狀態剛剛改變，這個操作需要重新驗證。沒有做任何變更，請再試一次")


def _following(data: Data, session_id: str) -> List[str]:
    """跟著這個場次期限的授權；有自己期限的，或期限不明的不算。"""
    return [grant_id for grant_id in data.grant_of.values()
            if (grant := data.grants[grant_id])["session_id"] == session_id and grant["until"] is None and not grant.get("unproven")]


def _files(data: Data, grant_ids: Iterable[str]) -> List[str]:
    return [data.photos[data.grants[grant_id]["photo_id"]]["file"] for grant_id in grant_ids]


def _save_tighter(data: Data, entries: List[pickup_records.Entry], removed: List[str], done: str) -> None:
    """收緊已經生效但沒有保存時，說明是哪一件事。"""
    try:
        pickup_access._save_tighter(data, entries, removed)
    except NotSavedError as exc:
        raise NotSavedError(f"{done}，但無法保存到磁碟；系統會自動再試，保存之前重新啟動可能恢復。請檢查磁碟空間") from exc


def _require_saved() -> None:
    """重送的要求：上一次還沒有保存時，不能說已經完成。"""
    if not pickup_access.retry_save():
        raise NotSavedError("變更已經生效，但仍然無法保存到磁碟；系統會自動再試，保存之前重新啟動可能恢復")


# ── 建立場次 ────────────────────────────────────────────────

def _check_times(starts_at: int, ends_at: int, grace: int, now: float) -> None:
    if not 0 <= grace <= config.PICKUP_GRACE_HOURS_MAX * 3600:
        raise ChangedError("寬限期最長 30 天，沒有做任何變更")
    if ends_at > pickup_access.latest_end(now):
        raise ChangedError("場次結束時間最晚是一年後，沒有做任何變更")
    if ends_at < starts_at:
        raise ChangedError("場次結束時間不能早於開始時間，沒有做任何變更")


def plan_create(name: str, ends_at: int, grace: int, request: str, seen: str) -> Plan:
    """seen 是畫面上看到的收件方式；request 由畫面產生，重送時相同。"""
    pickup_access._require_available()
    data = pickup_access._data
    for session in data.sessions.values():
        if session.get("request") == request:
            if (session["name"], session["ends_at"], session["grace"]) != (name, ends_at, grace) or session["version"] != 1:
                raise ChangedError("這個場次已經建立過，之後又有變更。沒有建立新的場次，請重新整理")
            return Plan(NO_CHECK, True)
    if pickup_access.intake_version(data) != seen:
        raise ChangedError("收件方式已經和畫面上不同，沒有建立場次。請重新整理後再試一次")
    now = pickup_access._require_clock()
    _check_times(int(now), ends_at, grace, now)
    if ends_at <= now:
        raise ChangedError("場次結束時間必須晚於現在，沒有建立場次")
    unknown = data.intake is None or data.intake["session_id"] not in data.sessions
    return Plan(EVERY_TIME if unknown else NO_CHECK, now=now)


def create(name: str, ends_at: int, grace: int, request: str, seen: str, allowed: int) -> bool:
    """建立限時場次並改為目前的收件方式；原本的場次停止收件，已經收到的照片期限不變。回傳是否真的執行。"""
    with pickup_access._lock:
        plan = plan_create(name, ends_at, grace, request, seen)
        if plan.done:
            _require_saved()
            return False
        _require_same_check(plan, allowed)
        data = pickup_access._data.copy()
        session_id = pickup_data.new_id()
        data.set_session(session_id, **pickup_data.new_session(name, int(plan.now), ends_at, grace, request))
        data.set_intake(session_id)
        pickup_access._save_looser(data, [], [], keep_terms=True)
        return True


# ── 延長、縮短與結束 ────────────────────────────────────────

def plan_change(session_id: str, seen: int, ends_at: int, grace: int, expire: Optional[str]) -> Plan:
    """seen 是畫面上看到的場次版本。expire：admin 確認過會立刻過期的照片（WouldExpireError.token）；之後又有不同就再問一次。"""
    pickup_access._require_available()
    data = pickup_access._data
    session = _session(data, session_id)
    if session["version"] == seen + 1 and (session["ends_at"], session["grace"]) == (ends_at, grace) and not session["revoked"]:
        return Plan(NO_CHECK, True)
    if session["version"] != seen:
        raise ChangedError(_CHANGED)
    if session["revoked"]:
        raise ChangedError("這個場次已經整場停用，不能再改變期限")
    now, until = pickup_access._require_clock(), ends_at + grace
    _check_times(session["starts_at"], ends_at, grace, now)
    if until == session["until"] and ends_at == session["ends_at"]:
        raise ChangedError("場次時間沒有改變")
    if session["expired"] or now >= session["until"]:
        if until <= now:
            raise ChangedError("這個場次的取件期限已過，新的期限必須晚於現在")
        return Plan(EVERY_TIME, now=now)
    if until <= now:
        expiring = [grant_id for grant_id in _following(data, session_id) if data.grants[grant_id]["state"] == pickup_data.ACTIVE]
        if expire != (token := pickup_access._open_token(data, expiring)):
            raise WouldExpireError(f"這樣縮短之後，取件期限會早於現在，{len(expiring)} 張照片會立刻過期。沒有做任何變更，請確認後再執行", token)
    return Plan(WITHIN_SCOPE if until > session["until"] else NO_CHECK, now=now)


def change(session_id: str, seen: int, ends_at: int, grace: int, expire: Optional[str], allowed: int) -> int:
    """改變場次的結束時間與寬限期；取件期限跟著改變，有自己期限的照片不變。回傳恢復或過期的張數。

    延長已過期的場次時，因場次到期而過期的照片恢復取件；已停用、暫停中的不變，超過期限才收到的要另外處理。
    """
    with pickup_access._lock:
        plan = plan_change(session_id, seen, ends_at, grace, expire)
        if plan.done:
            _require_saved()
            return 0
        _require_same_check(plan, allowed)
        data, until = pickup_access._data.copy(), ends_at + grace
        looser = plan.check != NO_CHECK  # 包含重新開放：主機時間校正過時，新的期限可以比原本的早
        data.set_session(session_id, ends_at=ends_at, grace=grace, until=until, expired=not looser and until <= plan.now)
        following = _following(data, session_id)
        if looser:
            opened = [grant_id for grant_id in following if data.grants[grant_id]["state"] == pickup_data.EXPIRED and data.grants[grant_id]["code"]]
            for grant_id in opened:
                data.change_grant(grant_id, state=pickup_data.ACTIVE, reason=None)
            pickup_access._save_looser(data, opened, [], keep_terms=True)
            return len(opened)
        expired = [grant_id for grant_id in following if data.grants[grant_id]["state"] == pickup_data.ACTIVE] \
            if data.sessions[session_id]["expired"] else []
        data.expire([], expired)
        _save_tighter(data, [], _files(data, expired), "場次期限已經縮短")
        return len(expired)


# ── 整場停用 ────────────────────────────────────────────────

def plan_revoke(session_id: str, seen: int) -> Plan:
    pickup_access._require_available()
    session = _session(pickup_access._data, session_id)
    if session["revoked"] and seen in (session["version"], session["version"] - 1):
        return Plan(NO_CHECK, True)
    if session["version"] != seen:
        raise ChangedError(_CHANGED)
    return Plan(EVERY_TIME)


def revoke(session_id: str, seen: int) -> int:
    """整場永久停用，包含這個場次裡有自己期限的照片；之後不能延長，只能逐張補發並另外指定期限。回傳停用的張數。

    只寫入一次，不會只停用一部分。照片檔案、公開相簿與對外通道都不變。
    """
    with pickup_access._lock:
        if plan_revoke(session_id, seen).done:
            _require_saved()
            return 0
        data = pickup_access._data.copy()
        grant_ids = [grant_id for grant_id in data.grant_of.values()
                     if data.grants[grant_id]["session_id"] == session_id and data.grants[grant_id]["state"] != pickup_data.REVOKED]
        entries: List[pickup_records.Entry] = [pickup_access._ledger.session_entry(session_id)]
        for grant_id in grant_ids:
            entries += pickup_access._end_code(data, grant_id, pickup_data.MANUAL)
        data.set_session(session_id, revoked=True)
        _save_tighter(data, entries, _files(data, grant_ids), "整場取件已經停用")
        return len(grant_ids)


# ── 移動照片與單筆期限 ───────────────────────────────────────

class _Target(NamedTuple):
    session_id: Optional[str]  # None：留在原本的場次，只改這一筆自己的期限
    until: Optional[int]       # 這一筆自己的期限


def _target(data: Data, session_id: str, seen: int) -> _Target:
    if session_id == pickup_data.UNLIMITED:
        return _Target(session_id, None)
    now, session = pickup_access._require_clock(), _session(data, session_id)
    if session["version"] != seen:
        raise ChangedError(_CHANGED)
    if session["revoked"] or session["expired"] or now >= session["until"]:
        raise ChangedError("目標場次已經停用或超過取件期限，沒有移動任何照片。請先延長場次，或選擇其他場次")
    return _Target(session_id, None)


def _plan_terms(data: Data, targets: Dict[str, str], target: _Target) -> Tuple[Plan, List[str]]:
    """每一張照片要不要改、需要哪一種驗證。任何一張和畫面上不同就全部不執行；一次包含多種時採用最嚴格的。"""
    now, check, chosen, repeated = pickup_clock.read().now, NO_CHECK, [], False
    limit = target.until if target.session_id is None else data.sessions[target.session_id]["until"]
    for name, seen in targets.items():
        known = data.current(name)
        grant = data.grants[known[1]] if known else None
        if grant is None:
            raise ChangedError(_CHANGED)
        there = grant["until"] == target.until and target.session_id in (None, grant["session_id"])
        if there and pickup_access._token([(known[1], grant["version"] - 1)]) == seen:
            repeated = True
            continue
        if pickup_access._open_token(data, [known[1]]) != seen:
            raise ChangedError(_CHANGED)
        if grant["state"] == pickup_data.REVOKED:
            raise ChangedError("選取的照片裡有已經停用取件的，只能逐張補發。沒有做任何變更")
        if data.photos[known[0]].get("changed"):
            raise ChangedError("選取的照片裡有檔案被換掉的，請先確認照片。沒有做任何變更")
        chosen.append(known[1])
        if data.over(grant, now) or data.session_revoked(grant) or grant["reason"] in _LATE \
                or grant["session_id"] not in data.sessions or data.needs_terms(grant):
            check = EVERY_TIME  # 重新開放，或不知道原本的期限
            continue
        old = data.deadline(grant)
        if old is not None and (limit is None or limit > old):
            check = max(check, EVERY_TIME if target.session_id else WITHIN_SCOPE)
    if repeated and chosen:
        raise ChangedError(_CHANGED)
    return Plan(check, repeated), chosen


def _set_terms(data: Data, chosen: List[str], target: _Target, looser: bool) -> None:
    opened = []
    for grant_id in chosen:
        grant = data.grants[grant_id]
        changes: Dict[str, Any] = {}
        if grant["state"] == pickup_data.EXPIRED or grant["reason"] in _LATE:
            # 過期前因為其他原因暫停的，回到暫停：那個原因要另外確認
            paused = grant["reason"] not in (None, *_LATE)
            changes = {"state": pickup_data.HELD if paused else pickup_data.ACTIVE, "reason": grant["reason"] if paused else None}
            if not paused and grant["code"]:
                opened.append(grant_id)
        if target.session_id is None:
            data.set_terms(grant_id, {"until": target.until}, **changes)
        else:
            data.change_grant(grant_id, session_id=target.session_id, until=None, unproven=False, **changes)
    if looser:
        pickup_access._save_looser(data, opened, pickup_access._reopened(data, opened), keep_terms=True)
    else:
        try:
            pickup_access._start_limits(data)
        except (OSError, private_dir.PrivateDirError) as exc:
            raise OSError(f"無法保存，沒有改變任何期限（{exc}）") from exc
        _save_tighter(data, [], [], "取件期限已經改變")


def plan_move(targets: Dict[str, str], session_id: str, session_seen: int) -> Plan:
    """targets：檔名 → 畫面上看到的版本（photo_state 的 pickup_version）。"""
    pickup_access._require_available()
    data = pickup_access._data
    return _plan_terms(data, targets, _target(data, session_id, session_seen))[0]


def move(targets: Dict[str, str], session_id: str, session_seen: int, allowed: int) -> int:
    """把照片移到另一個場次或不限期限，跟隨新場次的期限並清除單筆期限；取件碼不變，已停用的不會恢復。回傳張數。"""
    with pickup_access._lock:
        data = pickup_access._data.copy()
        target = _target(data, session_id, session_seen)
        plan, chosen = _plan_terms(data, targets, target)
        if plan.done:
            _require_saved()
            return 0
        _require_same_check(plan, allowed)
        _set_terms(data, chosen, target, plan.check != NO_CHECK)
        return len(chosen)


def plan_limit(filename: str, seen: str, until: int) -> Plan:
    pickup_access._require_available()
    pickup_access.check_terms({"until": until})
    return _plan_terms(pickup_access._data, {filename: seen}, _Target(None, until))[0]


def limit(filename: str, seen: str, until: int, allowed: int) -> bool:
    """指定一張照片自己的取件期限，不影響場次與其他照片。"""
    with pickup_access._lock:
        plan = plan_limit(filename, seen, until)
        if plan.done:
            _require_saved()
            return False
        _require_same_check(plan, allowed)
        data = pickup_access._data.copy()
        _set_terms(data, [data.current(filename)[1]], _Target(None, until), plan.check != NO_CHECK)
        return True


# ── 主機時間 ────────────────────────────────────────────────

def _expired_by_confirming(data: Data) -> Tuple[List[str], List[str]]:
    """確認之後，曾經到過的時間仍然算數：期限早於它的一律記為過期，不因為主機時間改回較早而恢復。"""
    return data.due(pickup_clock.read().now)


def check_clock(problem: str, expiring: int, offset: int) -> float:
    """problem、expiring、offset 是畫面上看到的異常、會因此過期的張數與當時的主機時間（pickup_clock.offset()）。回傳現在的主機時間。"""
    pickup_access._require_available()
    if pickup_clock.doubt() != problem:
        raise ChangedError("主機時間的狀態已經和畫面上不同，沒有做任何變更。請重新整理後再試一次")
    count = len(_expired_by_confirming(pickup_access._data)[1])
    if count != expiring:
        raise ChangedError(f"確認之後會有 {count} 張照片過期，和畫面上不同。沒有做任何變更，請重新整理後再確認一次")
    if (now := pickup_clock.same_wall(offset)) is None:
        raise ChangedError("主機時間在看過之後又改變了，沒有做任何變更。請重新整理後再確認一次")
    return now


def confirm_clock(problem: str, expiring: int, offset: int) -> int:
    """admin 確認目前的主機時間正確。不會恢復任何已過期的照片；回傳因此過期的張數。"""
    with pickup_access._lock:
        check_clock(problem, expiring, offset)
        data = pickup_access._data.copy()
        sessions, grants = _expired_by_confirming(data)
        if sessions or grants:  # 先記為過期，才接受比較早的時間
            data.expire(sessions, grants)
            _save_tighter(data, [], _files(data, grants), "到期的取件已經停止，主機時間還沒有確認")
        elif not pickup_access.retry_save():
            raise OSError("先前的變更還沒有保存到磁碟，沒有確認主機時間。請檢查磁碟空間後再試一次")
        if (now := pickup_clock.same_wall(offset)) is None:  # 寫入期間又改變了
            raise ChangedError("主機時間剛剛又改變了，沒有確認。請重新整理後再確認一次")
        try:
            pickup_clock.confirm(now)
        except private_dir.PrivateDirError as exc:
            raise OSError(f"主機時間的紀錄無法保存，沒有確認：{exc}") from exc
        logger.warning("✓ admin 已確認主機時間；%d 張照片因此過期", len(grants))
        return len(grants)


# ── 狀態 ───────────────────────────────────────────────────

def describe(session_id: str) -> Optional[Dict[str, Any]]:
    """操作紀錄用的場次名稱與目前的期限；不存在時是 None。"""
    return pickup_access._data.sessions.get(session_id) if session_id != pickup_data.UNLIMITED else None


def overview() -> Dict[str, Any]:
    """後台場次頁用；不含取件碼與授權識別碼。"""
    data, clock = pickup_access._data, pickup_clock.read()
    counts: Dict[Optional[str], Counter] = {}
    for grant_id in data.grant_of.values():
        grant = data.grants[grant_id]
        found = counts.setdefault(grant["session_id"], Counter())
        found["total"] += 1
        found["unlimited"] += grant["until"] is None and not data.needs_terms(grant)
        found[data.refusal(grant_id, clock) or pickup_data.ACTIVE] += 1
        found["own_limit"] += grant["until"] is not None and grant["state"] != pickup_data.REVOKED
        found["late"] += grant["state"] == pickup_data.HELD and grant["reason"] in _LATE
    intake = (data.intake or {}).get("session_id")
    sessions = [
        {"id": session_id, **{name: session.get(name) for name in ("name", "starts_at", "ends_at", "grace", "until", "version")},
         "state": _state(data, session_id, clock), "receiving": session_id == intake,
         "counts": {name: counts.get(session_id, Counter())[name] for name in (
             "total", "active", "expired", "held", "revoked", "missing", "clock", "own_limit", "late")}}
        for session_id, session in data.sessions.items() if session_id != pickup_data.UNLIMITED
    ]
    return {
        "problem": pickup_access.problem(),
        "now": int(time.time()),
        "latest_end": pickup_access.latest_end(clock.now),
        "intake": {"id": intake if intake in data.sessions else None, "version": pickup_access.intake_version(data),
                   "unlimited": intake == pickup_data.UNLIMITED},
        "clock": {"problem": pickup_clock.doubt(), "expiring": len(_expired_by_confirming(data)[1]) if pickup_clock.doubt() else 0,
                  "offset": pickup_clock.offset()},
        "unlimited_photos": counts.get(pickup_data.UNLIMITED, Counter())["unlimited"],
        "sessions": sorted(sessions, key=lambda session: session["starts_at"] or 0, reverse=True),
    }


def _state(data: Data, session_id: str, clock: pickup_clock.Reading) -> str:
    """open 收件中；grace 已結束但還能取件；expired 超過取件期限；revoked 整場停用；clock 主機時間異常，無法確認。"""
    session = data.sessions[session_id]
    if session.get("revoked"):
        return "revoked"
    if session.get("expired"):
        return "expired"
    if refusal := pickup_data.refuse_by_time(session["until"], clock):
        return refusal
    receiving = data.intake is not None and data.intake["session_id"] == session_id
    return "open" if receiving and clock.now < (session.get("ends_at") or session["until"]) else "grace"
