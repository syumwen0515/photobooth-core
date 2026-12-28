"""外網通道（ngrok／Cloudflare Tunnel）的啟動、停止、狀態與自動恢復。

admin 按下啟動後，記住「這個通道應該執行」以及核准當時的設定（TUNNEL_STATE_FILE_NAME）；按停止才取消。
服務重開或通道意外結束時，由 lifecycle 的背景工作定時呼叫 check()，依 TUNNEL_RETRY_DELAYS_SECONDS 重新啟動，
全部失敗後停止並在總覽警告。程序還在但連線中斷時，ngrok 與 cloudflared 會自己重連，這裡只回報狀態，
不重啟程序（重啟會換掉臨時網址）。

異常結束（當掉、被強制結束、斷電）之後是否恢復，看當時的模式（event_mode.py 是紀錄的格式）：
- 安全模式（預設）：不恢復，由 admin 重新啟動。服務正常關閉的紀錄只能用一次，有它才恢復。
- 活動模式：admin 開啟後最長 24 小時，期限內會恢復。到期不影響執行中的通道。
服務還在執行、只有通道程序結束時，授權還在記憶體裡，兩種模式都會重新啟動。

自動恢復沒有人在場，所以只在下列條件都成立時才啟動：核准的紀錄還在；憑證、網域、埠與後台存取限制和核准時
相同（改過就失效，改回來也要重新按啟動）；帳號、兩步驟驗證與設定檔正常；本機服務有回應。
每次自動恢復的結果都寫進操作紀錄。

停止必須改掉磁碟上的紀錄，重開後才不會再啟動：先寫入「已經停止」（仍記著通道程序），程序結束後才刪除，
所以中途當掉時，下次啟動仍找得到並結束它（leftover_process.py）。寫不進去時依序補救：在另一個資料夾註明這次授權已經結束
（TUNNEL_REVOKED_FILE）、每 5 秒再試、關閉服務時再試、自動恢復前先確認紀錄可以寫入。全部都失敗，而磁碟又在
重開後恢復正常時，無法分辨「執行中斷電」和「停止後重開」：安全模式不會啟動，活動模式的期限內仍可能啟動；
這時不會說已經停止成功，後台持續警告。
"""

import errno
import hashlib
import hmac
import http.client
import json
import logging
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, FrozenSet, List, Optional

from app import (
    app_state, auth, cloudflared_manager, config, connection_settings, errors, event_mode, leftover_process, mfa_accounts,
    ngrok_manager, ngrok_policy, persistence, private_dir,
)

logger = logging.getLogger(__name__)

NGROK = "ngrok"
CLOUDFLARE = "cloudflare"
LABELS = {NGROK: "ngrok", CLOUDFLARE: "Cloudflare Tunnel"}
_APPROVAL_FORMAT = {"salt": re.compile(r"[0-9a-f]{32}"), "digest": re.compile(r"[0-9a-f]{64}")}
_NOTICE_LABEL = "通道恢復政策的提醒紀錄"


_UNKNOWN = "*"
_DISK_PROBLEMS = {
    "disk_full": "磁碟空間不足", "read_only": "檔案系統是唯讀的", "permission": "沒有寫入權限",
    "folder": "受保護資料夾有問題", "disk_error": "磁碟讀寫失敗",
}
# 啟動服務時就知道不能自動恢復的原因（settings 是執行中設定改變，紀錄會保留這個原因）
_BLOCKED = {
    "damaged": "執行紀錄的內容損壞", "unreadable": "執行紀錄無法讀取", "unconfirmed": "無法確認啟動授權是否已經結束",
    "settings": "設定在啟動之後改變", "no_approval": "沒有 admin 的啟動授權",
    "crashed": "上次沒有正常結束，安全模式不自動恢復", "upgraded": "更新版本後需要 admin 重新啟動一次",
    "reused": "無法註銷上次正常結束的紀錄", "leftover": "上次留下的通道程序還沒有確定結束",
    "exception": "舊程序沒有確認結束時例外啟動的，沒有自動恢復的授權",
}
_KEPT_REASONS = ("settings", "crashed", "upgraded", "reused", "leftover", "unconfirmed", "exception")  # 授權已經結束，寫進紀錄讓下次啟動仍說得出原因
_CONSUMED = "consumed"  # 備用紀錄：授權還有效，但上次正常結束的紀錄已經用過
_EVENT_OVER = "event_over"  # 備用紀錄：授權還有效，但磁碟上的活動模式已經結束；同時代表正常結束的紀錄不可採用
_EVENT_ENDED = {
    "expired": "到期", "ended": "提早結束", "stopped": "停止通道", "settings": "設定改變", "restarted": "以不同的設定重新啟動通道",
    "restored": "還原備份", "clock": "系統時間往回調", "unsaved": "授權紀錄無法寫入磁碟",
    "unconfirmed": "授權紀錄損壞，或不屬於這台主機與這份資料", "leftover": "上次留下的通道程序還沒有確定結束",
}
SAFE, EVENT = "safe", "event"
_MODE_TEXT = {SAFE: "安全模式", EVENT: "活動模式"}
CLEAN_RESTART, CRASHED, DISCONNECTED = "服務重新啟動", "服務或主機異常終止", "通道中斷"


class TunnelError(RuntimeError):
    """訊息可直接顯示在後台；status 是對應的 HTTP 狀態碼。"""

    def __init__(self, message: str, status: int = 500):
        super().__init__(message)
        self.status = status


# 啟動或停止進行中時不接受另一個操作（後台與自動恢復共用）
_operation_lock = threading.Lock()
_operation: Optional[str] = None       # "starting" | "stopping"
_operation_provider: Optional[str] = None
_approval_lock = threading.RLock()      # 更換、結束與儲存啟動授權；在 auth.revocations 之內取得
_settings_version = 0                   # 通道或存取設定每儲存一次加一：啟動途中改過就不算核准
_compare_failed = False                 # 無法和核准時的設定比對；只記一次日誌
_unsaved = False                        # 執行紀錄沒有寫進磁碟，check() 會再試
_save_problem: Optional[str] = None     # 寫不進去的原因，見 _DISK_PROBLEMS
_on_disk: FrozenSet[str] = frozenset()  # 磁碟上可能是哪幾次授權（salt）：寫入失敗時新舊都有可能；讀不出來時是 _UNKNOWN
_revoked = False                        # 磁碟上的舊授權已經在 TUNNEL_REVOKED_FILE 註明結束
_blocked: Optional[str] = None          # 不自動恢復的原因，見 _BLOCKED
_closing = False                        # 服務正在關閉：不再啟動任何通道
_closed = False                         # 通道都已經停止，可以寫下正常結束的紀錄；沒有它就是當掉、被強制結束或斷電
_down_because = ""                      # 這次為什麼需要恢復：決定安全模式能不能恢復，也寫進操作紀錄；恢復後清空
_event: Optional[event_mode.Event] = None  # 進行中的活動模式；和 _approval 一起結束
_event_deadline = 0.0                   # time.monotonic()；系統時間被往回調時仍會準時到期
_event_clock = (0.0, 0.0)               # 開啟或載入當時的 (time.monotonic(), time.time())：兩者差太多代表時鐘被調過
_event_saved_at = 0.0                   # time.monotonic()；上次寫入成功
_event_on_disk = False                  # 磁碟上的這次授權可能帶有活動模式
_event_noted = False                    # 已經在 TUNNEL_REVOKED_FILE 註明那個活動模式結束
_event_ended: Optional[str] = None      # 上一次活動模式結束的原因，見 _EVENT_ENDED
_notice = False                         # admin 還沒有確認恢復政策的提醒
_generation = 0                         # 重置或關閉服務時加一：進行中的啟動完成後要自己收掉

_wanted: Optional[str] = None           # 應該執行的通道
_approval: Optional[Dict[str, str]] = None  # admin 核准啟動時的設定指紋；None 代表不可自動啟動
_process: Optional[Dict[str, Any]] = None   # 通道程序的編號與啟動時間：服務當掉後用來結束留下的程序
_leftovers: List[Dict[str, Any]] = []   # 還沒有確定結束的舊程序，可能還對外開放；確定結束前不自動恢復
_leftover_key = secrets.token_bytes(32)  # leftover_state() 用；服務重開或用過一次之後更換，之前的確認全部失效
_processes_on_disk: Optional[List[Dict[str, Any]]] = None  # 已經寫進磁碟的 _leftovers 與 _process；和現在不同時代表還沒有寫入
_launched: Optional[Dict[str, Any]] = None  # 執行中的通道啟動時使用的連線設定
_port: Optional[int] = None
_last_url: Optional[str] = None
_url_changed = False                    # 自動恢復後網址換了：之前給客人的 QR code 已失效

_attempts = 0
_next_retry_at: Optional[float] = None  # time.monotonic()
_gave_up = False
_last_error: Optional[str] = None
_up_since: Optional[float] = None


# ── 記住應該執行的通道 ──────────────────────────────────────

def load() -> None:
    """服務啟動時讀取：上次停止服務時通道正在執行，就安排立刻恢復。無法確認授權仍然有效時不恢復。"""
    global _wanted, _port, _last_url, _url_changed, _next_retry_at, _approval, _unsaved, _save_problem
    global _on_disk, _revoked, _blocked, _closing, _closed, _down_because, _event, _event_deadline, _event_saved_at, _event_ended
    global _process, _leftovers, _event_on_disk, _event_noted, _event_clock, _processes_on_disk
    _reset_retry()
    _load_notice()
    _event = _event_ended = None
    _unsaved = _revoked = _closing = _closed = _url_changed = _event_on_disk = _event_noted = False
    _wanted = _port = _last_url = _approval = _save_problem = _blocked = None
    _on_disk = frozenset()
    _down_because = ""
    _process, _leftovers, _processes_on_disk = None, [], None
    _end_leftovers(NGROK, leftover_process.noted())
    try:
        raw = private_dir.read_file(config.TUNNEL_STATE_FILE_NAME, config.TUNNEL_STATE_LABEL)
        legacy = raw is None and config.TUNNEL_STATE_LEGACY_FILE.exists()
        if legacy:
            raw = config.TUNNEL_STATE_LEGACY_FILE.read_bytes()
    except (OSError, private_dir.PrivateDirError) as exc:
        _on_disk = frozenset([_UNKNOWN])
        _write_note(_on_disk, "unconfirmed")  # 之後又讀得出來時，也不能依這次之前的紀錄恢復
        _block("unreadable", errors.public_error(exc))
        return
    if raw is None:
        return
    try:
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("provider") not in list(LABELS):  # list：內容可能是任何型別
            raise ValueError("內容格式不正確")
    except (ValueError, RecursionError) as exc:
        _on_disk = frozenset([_UNKNOWN])
        _block("damaged", errors.public_error(exc))
        return
    if not legacy:
        _end_leftovers(data["provider"], leftover_process.recorded(data))
    if not legacy and data.get("approval") is None and data.get("ended") == "stopped":
        save()  # 按下停止之後、程序結束之前當掉：上面已經處理完，刪除紀錄
        return
    approval = None if legacy else data.get("approval")
    if isinstance(approval, dict) and all(
        isinstance(approval.get(key), str) and pattern.fullmatch(approval[key]) for key, pattern in _APPROVAL_FORMAT.items()
    ):
        approval = {key: approval[key] for key in _APPROVAL_FORMAT}
        _on_disk = frozenset([approval["salt"]])
        ended = _ended_elsewhere(approval["salt"])
        if ended == "stopped":
            logger.warning("⚠ %s 上次已經停止，但當時紀錄無法更新；依備用紀錄維持停止", LABELS[data["provider"]])
            save()
            return
        if ended and ended not in (_CONSUMED, _EVENT_OVER):
            approval = None
    else:
        approval = ended = None
    _wanted, _approval = data["provider"], approval
    port, url = data.get("port"), data.get("url")
    _port = _startup_port() or (port if isinstance(port, int) else None)
    _last_url = url if isinstance(url, str) else None
    _url_changed = data.get("url_changed") is True
    if _approval is None:
        if ended:  # 磁碟上還帶著授權：現在就撤銷，之後備用紀錄又讀得出來或不見時，也不能再採用
            _blocked = ended
            save()
        _block(ended or (data["ended"] if data.get("ended") in _KEPT_REASONS else "no_approval"))
        return
    now = time.time()
    _event_on_disk = data.get("event") is not None
    stored = None if ended == _EVENT_OVER else data.get("event")  # 結束的當下已經記過操作紀錄
    _event, event_problem = event_mode.read(stored, _approval, now)
    if _event:
        _event_saved_at = time.monotonic()
        _event_deadline = _event_saved_at + min(_event.expires_at - now, _event.left)
        _event_clock = (_event_saved_at, now)
    if event_problem:
        _event_ended = event_problem
        _audit_event_end()
    clean = ended is None and event_mode.ended_cleanly(data.get("closed"), _approval)
    _down_because = CLEAN_RESTART if clean else CRASHED
    if not clean and _event is None:
        # 舊版的正常結束紀錄是 True／False，沒有註銷過，不能確定是這一次的
        _refuse("upgraded" if isinstance(data.get("closed"), bool) else "crashed")
        return
    if _leftovers:
        _refuse("leftover")
        return
    salt = _approval["salt"]
    save()  # 註銷正常結束的紀錄：這次如果異常結束，下次不可再拿它當依據
    if clean and _unsaved and not _event_noted and not _write_note(frozenset([salt]), _CONSUMED):
        _refuse("reused")
        return
    _next_retry_at = time.monotonic()
    logger.info(f"上次停止服務時 {LABELS[_wanted]} 正在執行，將自動恢復（{_down_because}）")


def _end_leftovers(provider: str, records: List[Any]) -> None:
    """不論之後能不能恢復，上次留下的通道都要先結束：否則安全模式下客人仍然連得進來，恢復時也會有兩個。"""
    for record in records:
        result = leftover_process.end_ours(record)
        if result == leftover_process.GONE:
            continue
        known = record if isinstance(record, dict) else {}
        name = known["provider"] if known.get("provider") in list(LABELS) else provider
        label = LABELS[name]
        if result == leftover_process.ENDED:
            logger.warning("⚠ 上次異常結束時留下的 %s 還在執行，已經結束", label)
        else:
            entry = {"provider": name, "owner": known.get("owner"), "pid": known.get("pid"), "started": known.get("started")}
            if entry in _leftovers:
                continue
            _leftovers.append(entry)
            logger.error("✗ 上次留下的 %s（程序編號 %s）%s，可能還對外開放；請在主機上確認並結束它", label, known.get("pid"),
                         "無法結束" if result == leftover_process.FAILED else "無法確認是否還在執行")
        _audit("tunnel/leftover", 200 if result == leftover_process.ENDED else 500, provider=label)


def _remember_process(provider: str) -> None:
    """在 _approval_lock 裡呼叫，之後由呼叫端 save()。"""
    global _process
    try:
        pid = ngrok_manager.process_id() if provider == NGROK else cloudflared_manager.process_id()
    except Exception:  # noqa: BLE001 — 只影響當掉之後的清理，不可讓啟動失敗
        logger.exception("無法取得通道程序的編號")
        pid = None
    current = {"provider": provider, "owner": event_mode.installation(), **leftover_process.identify(pid)}
    if current["started"] is None:
        logger.warning("⚠ 無法辨認 %s 的程序；服務當掉後要由 admin 確認它是否還在執行", LABELS[provider])
    if current == _process:
        return
    if _process and _process["started"] and not leftover_process.is_gone(_process):
        _leftovers.append(_process)
    _process = current


def _settle_process(provider: str, exited: bool = False) -> Optional[bool]:
    """通道停止後，確認這個通道的程序（包含以前留下的）真的結束，還沒有的話留在紀錄裡。

    exited 是管理程式確認自己啟動的程序已經結束：無法辨認身分的程序只能靠它。
    回傳是否都已經結束；原本沒有記住程序時是 None，否則由呼叫端 save()。
    """
    global _process, _leftovers
    current = _process if _process and _process["provider"] == provider else None
    older = [known for known in _leftovers if known["provider"] == provider]
    if current is None and not older:
        return None
    records = [*older, *([current] if current and (current["started"] or not exited) else [])]
    remaining = [known for known in records if leftover_process.end_ours(known) in (leftover_process.FAILED, leftover_process.UNKNOWN)]
    with _approval_lock:
        if _process is current:
            _process = None
        _leftovers = [known for known in _leftovers if known not in older] + remaining
    for known in remaining:
        logger.error("✗ %s 的程序（編號 %s）沒有確定結束，可能還對外開放；請在主機上結束它", LABELS[provider], known["pid"])
    return not remaining


def leftover_problem(provider: Optional[str] = None) -> Optional[str]:
    """還有程序沒有確定結束時的說明；provider 是只看其中一種通道。"""
    return leftover_process.WARNING if any(provider in (None, known["provider"]) for known in _leftovers) else None


def _unverified() -> List[Dict[str, Any]]:
    """認不出身分，或屬於別份安裝的舊程序：不能由這裡結束，要由 admin 到主機上確認。"""
    ours = event_mode.installation()
    return [known for known in _leftovers if not leftover_process.identified(known) or known["owner"] is None or known["owner"] != ours]


def leftover_kinds() -> Dict[str, int]:
    unverified = _unverified()
    unidentified = sum(not leftover_process.identified(known) or known["owner"] is None for known in unverified)
    return {"unidentified": unidentified, "foreign": len(unverified) - unidentified, "own": len(_leftovers) - len(unverified)}


def leftover_state() -> Optional[str]:
    """admin 看到的是哪一些舊程序；確認風險時要帶回同一個值，之後有任何改變就要重新確認。沒有需要確認的時是 None。"""
    with _approval_lock:
        if not _unverified():
            return None
        content = json.dumps([_generation, sorted(json.dumps(known, sort_keys=True) for known in _leftovers)])
    return hmac.new(_leftover_key, content.encode("utf-8"), hashlib.sha256).hexdigest()


def require_leftover_state(confirmed: str) -> None:
    current = leftover_state()
    if current is None:
        raise TunnelError("沒有需要確認的舊通道程序，請重新整理後再操作", 409)
    if not hmac.compare_digest(current, confirmed):
        raise TunnelError("舊通道程序的狀態已經改變，請重新確認後再操作", 409)


def require_exception_start(confirmed: str) -> None:
    """例外啟動只適用於無法辨認或屬於別份安裝的舊程序；這份安裝自己的還沒結束時，一律不能啟動。"""
    if leftover_kinds()["own"]:
        raise TunnelError(f"不能啟動新的通道。{leftover_process.WARNING}", 409)
    require_leftover_state(confirmed)


def dismiss_leftovers(confirmed: str, permit: Optional[auth.Permit]) -> bool:
    """admin 到主機上確認過之後解除警告：只刪除紀錄，不結束任何程序。回傳紀錄是否已經寫入磁碟。"""
    saved = False

    def forget_records() -> None:
        global _leftovers, _leftover_key
        nonlocal saved
        with _approval_lock:
            require_leftover_state(confirmed)
            unverified = _unverified()
            _leftovers = [known for known in _leftovers if known not in unverified]
            _leftover_key = secrets.token_bytes(32)
            saved = save()

    auth.commit(permit, forget_records)
    logger.warning("⚠ admin 已確認並解除無法辨認或屬於另一份安裝的舊通道程序警告")
    return saved


def _end_before_start(confirmed: Optional[str]) -> None:
    """後台按下啟動時，再試一次結束以前的程序；確定結束不了或無法確認時，不可同時有兩個通道。

    認不出身分的（永遠無法確認）與別份安裝的不能由這裡結束：admin 要另外確認風險（confirmed），一般的啟動不算同意。
    """
    settled = [_settle_process(provider, _stop_if_needed(provider)) for provider in LABELS if not _running(provider)]
    if any(result is not None for result in settled):
        save()
    if leftover_kinds()["own"]:
        raise TunnelError("不能啟動新的通道", 409)  # start() 會附上原因
    if confirmed is not None:
        require_leftover_state(confirmed)
    elif _unverified():
        raise TunnelError(_NEEDS_EXCEPTION, 409)


_NEEDS_EXCEPTION = "有無法辨認，或屬於另一份安裝的舊通道程序，要由 admin 在後台確認風險後例外啟動，或先解除警告"


def _prune_leftovers() -> None:
    """在主機上結束了留下的程序之後，警告就要消失。"""
    global _leftovers
    if not _leftovers:
        return
    gone = [known for known in _leftovers if leftover_process.is_gone(known)]
    if gone:
        with _approval_lock:
            _leftovers = [known for known in _leftovers if known not in gone]
            save()


def _refuse(reason: str) -> None:
    """啟動服務時決定不恢復：同時結束授權，之後正常重開也不會恢復。"""
    global _approval, _blocked
    if _finish_event("leftover" if reason == "leftover" else "unsaved"):
        _audit_event_end()
    _approval, _blocked = None, reason
    save()
    _block(reason, ended_now=True)


def _block(reason: str, detail: str = "", ended_now: bool = False) -> None:
    """服務啟動時發現不能自動恢復：總覽顯示原因，無法確認授權的情況也寫入操作紀錄。"""
    global _blocked
    _blocked = reason
    text = _BLOCKED[reason] + (f"：{detail}" if detail else "")
    label = LABELS.get(_wanted or "", "外網通道")
    logger.warning("⚠ %s 不會自動恢復（%s）；需要時請由 admin 重新啟動", label, text)
    if ended_now or reason in ("damaged", "unreadable", "unconfirmed"):  # 其他原因在授權結束的當下已經記過
        _audit("tunnel/blocked", 200, provider=label, reason=text)


def _ended_elsewhere(salt: str) -> Optional[str]:
    """這次授權是否已經在備用紀錄註明結束；備用紀錄讀不出來時不當成有效。"""
    try:
        data = json.loads(config.TUNNEL_REVOKED_FILE.read_bytes())
        approvals, reason = data["approvals"], data["reason"]
        if reason not in ("stopped", _CONSUMED, _EVENT_OVER, *_KEPT_REASONS) or not isinstance(approvals, list) or not approvals or not all(
            item == _UNKNOWN or _APPROVAL_FORMAT["salt"].fullmatch(item) for item in approvals
        ):
            return "unconfirmed"
        return reason if salt in approvals or _UNKNOWN in approvals else None
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return "unconfirmed"


def save() -> bool:
    """寫入執行紀錄，回傳是否已寫入原本的位置。失敗時磁碟上還是舊的紀錄，後台持續警告，check() 會再試到成功。"""
    global _unsaved, _save_problem, _on_disk, _revoked, _event, _event_saved_at, _event_on_disk, _event_noted, _processes_on_disk
    try:
        config.TUNNEL_STATE_LEGACY_FILE.unlink(missing_ok=True)  # 含還原舊備份帶回來的；留著也不會據此啟動
    except OSError as exc:
        logger.warning("⚠ 舊版的外網通道紀錄無法刪除：%s", exc)
    with _approval_lock:
        current = _approval["salt"] if _approval else None
        if _event:
            seen = max(_event.seen_at, int(time.time()), int(_event_expected_now()))
            left = max(0, int(_event_deadline - time.monotonic()))
            _event = _event._replace(seen_at=min(seen, _event.expires_at), left=min(_event.left, left))
        left_running = [*_leftovers, *([_process] if _process else [])]
        try:
            if _wanted is None and not left_running:
                private_dir.delete_file(config.TUNNEL_STATE_FILE_NAME)
            else:
                private_dir.replace_file(config.TUNNEL_STATE_FILE_NAME, json.dumps({
                    "provider": _wanted or left_running[0]["provider"], "port": _port, "url": _last_url,
                    "url_changed": _url_changed, "approval": _approval, "ended": _blocked if _wanted else "stopped",
                    "event": event_mode.record(_event, _approval) if _event and _approval else None,
                    "process": _process, "leftovers": _leftovers,
                    # 異常結束之後還沒有恢復過，就不能因為這次正常關閉而變成可以恢復
                    "closed": event_mode.clean_proof(_approval) if _closed and _approval and _down_because != CRASHED else None,
                }).encode("utf-8"), config.TUNNEL_STATE_LABEL)
        except (OSError, private_dir.PrivateDirError) as exc:
            if not _unsaved:
                logger.warning("⚠ 外網通道的執行紀錄無法儲存，服務重開後的自動恢復可能不正確：%s", exc)
            _unsaved, _save_problem = True, _disk_problem(exc)
            if current:  # 可能已經換成新的，只是最後一步失敗
                _on_disk |= {current}
            ended = _on_disk - {current}
            _event_on_disk = _event_on_disk or _event is not None
            if left_running and left_running != _processes_on_disk and _write_beside(config.TUNNEL_PROCESS_FILE, left_running):
                _processes_on_disk = left_running
            if _wanted is None and not ended:  # 磁碟上沒有任何授權，沒有要改掉的紀錄
                _unsaved, _save_problem, _revoked = False, None, False
                return False
            if current and _event is None and _event_on_disk:  # 分不出磁碟上是新的還是舊的授權：兩個都註明
                _event_noted = _write_note(ended | {current}, _EVENT_OVER)
                _revoked = bool(ended) and _event_noted
            else:
                _event_noted = False
                _revoked = bool(ended) and _write_note(ended, "stopped" if _wanted is None else _blocked or "settings")
            return False
        else:
            _unsaved, _save_problem, _on_disk, _revoked = False, None, frozenset([current] if current else []), False
            _event_saved_at, _event_on_disk, _event_noted = time.monotonic(), _event is not None, False
            _processes_on_disk = left_running
            for note in (config.TUNNEL_REVOKED_FILE, config.TUNNEL_PROCESS_FILE):
                try:
                    note.unlink(missing_ok=True)
                except OSError as exc:  # 註明的是舊授權與舊程序，留著不影響新的
                    logger.warning("⚠ 外網通道的備用紀錄無法刪除：%s", exc)
            return True


def _process_recorded() -> bool:
    """執行中的通道程序已經記在磁碟上；沒有的話，服務當掉後找不到它，會繼續對外開放。"""
    return _process is None or (_processes_on_disk is not None and _process in _processes_on_disk)


_NOT_RECORDED = "通道的程序編號無法寫入磁碟，服務當掉後會無法結束它，所以不能啟動通道。請檢查受保護資料夾、日誌資料夾與磁碟空間"


def _write_beside(path: Path, content: Any) -> bool:
    try:
        persistence.atomic_write_json(path, content)
        persistence.sync_dir(path.parent)
        return True
    except OSError:
        return False


def _write_note(approvals: FrozenSet[str], reason: str) -> bool:
    try:
        persistence.atomic_write_json(config.TUNNEL_REVOKED_FILE, {"approvals": sorted(approvals), "reason": reason})
        persistence.sync_dir(config.TUNNEL_REVOKED_FILE.parent)
        return True
    except OSError as exc:
        if not _revoked and not _event_noted:
            logger.error("✗ 外網通道的紀錄在兩個位置都無法寫入，服務重開後可能會依舊的紀錄啟動：%s", exc)
        return False


def _disk_problem(exc: BaseException) -> str:
    cause: Optional[BaseException] = exc
    while cause is not None and not isinstance(cause, OSError):
        cause = cause.__cause__
    if cause is None:
        return "folder"
    if cause.errno in (errno.ENOSPC, errno.EDQUOT):
        return "disk_full"
    if cause.errno == errno.EROFS or getattr(cause, "winerror", None) == 19:  # ERROR_WRITE_PROTECT
        return "read_only"
    return "permission" if cause.errno in (errno.EACCES, errno.EPERM) else "disk_error"


def record_problem() -> Optional[str]:
    """停止後紀錄仍沒有寫進磁碟時的說明；已經寫入時回傳 None。"""
    if not _unsaved:
        return None
    reason = f"停止的紀錄無法寫入磁碟（{_DISK_PROBLEMS[_save_problem or 'disk_error']}）"
    if _stop_is_certain():
        return f"{reason}，已改記在日誌資料夾的 {config.TUNNEL_REVOKED_FILE.name}；這個檔案還在時，服務重開後不會自動啟動。請檢查受保護資料夾與磁碟"
    return (
        f"{reason}；在恢復正常之前，服務或主機重開後可能會再次啟動。系統會繼續重試，請檢查受保護資料夾與磁碟空間。"
        "必須立刻重開時，請先到 ngrok 或 Cloudflare 的網站停用這個 Token"
    )


def stop_problem(provider: str) -> Optional[str]:
    """停止之後還不能說成功的原因；程序確定結束、紀錄也已經寫入磁碟時回傳 None。

    程序有沒有結束和紀錄有沒有保存是兩回事，兩項都有問題時要一起說。紀錄保存了，才能說不會再自動恢復。
    """
    label, record = LABELS[provider], record_problem()
    if not leftover_problem(provider):
        return f"{label} 已停止，但{record}" if record else None
    process = f"無法確認 {label} 已經停止，客人可能仍然連得進來。請再按一次停止，或在主機上結束 ngrok 或 cloudflared"
    return f"{process}。另外，{record}" if record else f"{process}。停止的紀錄已經寫入磁碟，不會再自動恢復"


def stop_facts(provider: str) -> Dict[str, str]:
    """停止沒有完全成功時寫進操作紀錄的內容。"""
    return {
        "process": "無法確認已經結束" if leftover_problem(provider) else "已結束",
        "record": "已寫入磁碟" if not _unsaved else "已改記在日誌資料夾" if _stop_is_certain() else "無法寫入磁碟",
    }


def _stop_is_certain() -> bool:
    """寫不進原本的位置，但已經確實寫進備用位置。通道執行中時不算：這時要提醒的是它可能不會自動恢復。"""
    return _revoked and _approval is None


def _startup_port() -> Optional[int]:
    """這次服務監聽的埠；還沒有人連進來時只能從啟動參數或 PORT 得知。"""
    args = sys.argv[1:]
    values = [arg.split("=", 1)[1] for arg in args if arg.startswith("--port=")]
    values += [args[i + 1] for i, arg in enumerate(args[:-1]) if arg == "--port"]
    for value in (*values, os.getenv("PORT", "")):
        if value.isdigit():
            return int(value)
    return None


# ── 啟動授權 ────────────────────────────────────────────────

def _connection(provider: str, port: Optional[int]) -> Dict[str, Any]:
    """決定通道連到哪裡、用誰的身分連線的設定。"""
    if provider == NGROK:
        return {"provider": provider, "port": port, "token": connection_settings.load_ngrok_token(),
                "domain": connection_settings.load_ngrok_domain()}
    mode, token, hostname = connection_settings.cloudflare_settings()
    return {"provider": provider, "port": port, "mode": mode, "token": token, "hostname": hostname}


def _digest(salt: str, provider: str, port: Optional[int]) -> str:
    """核准的內容：連線設定，加上決定誰能從外面進入後台的設定。只留指紋，不保存 Token。"""
    content = {
        "connection": _connection(provider, port),
        "policy": ngrok_policy.load_policy_text(config.NGROK_TRAFFIC_POLICY_FILE) if provider == NGROK else "",
        "access": {key: app_state.setting(key) for key in config.SYSTEM_ACCESS_SETTING_KEYS},
        "deployment": [config.PRODUCTION_MODE, config.SECURE_COOKIES, sorted(map(str, config.TRUSTED_PROXY_IPS))],
    }
    return hmac.new(salt.encode("ascii"), json.dumps(content, sort_keys=True, default=str).encode("utf-8"), hashlib.sha256).hexdigest()


def _approve(provider: str, port: int) -> Dict[str, str]:
    salt = secrets.token_hex(16)
    return {"salt": salt, "digest": _digest(salt, provider, port)}


def _still_approved(approval: Optional[Dict[str, str]], provider: str, port: Optional[int]) -> bool:
    return approval is not None and hmac.compare_digest(approval["digest"], _digest(approval["salt"], provider, port))


def _audit(route: str, status: int, **detail: Any) -> None:
    app_state.audit_log.record(
        actor="(系統)", ip="", method="AUTO", path="", route=route, action=config.AUDIT_ACTION_LABELS[("AUTO", route)][0],
        status=status, detail=detail,
    )


def _end_approval(provider: str, ended: Dict[str, str], reason: str = "settings") -> None:
    """設定和核准時不同，或安全模式遇到異常結束：不再自動啟動，要由 admin 重新確認。執行中的通道不中斷。"""
    global _approval, _blocked
    with _approval_lock:
        if _approval is not ended:  # 檢查期間 admin 剛好重新確認，或已經按了停止
            return
        _reset_retry()
        # 恢復途中到期等原因結束時，記下活動模式真正的結束原因；沒有授權就不可留著活動模式
        event_ended = _finish_event(reason if reason in _EVENT_ENDED else _event_problem() or "expired")
        _approval, _blocked = None, reason
        save()
    if event_ended:
        _audit_event_end()
    if reason == "crashed":
        _block(reason, ended_now=True)
        return
    logger.warning("⚠ %s 的憑證、網域、埠或後台存取設定在啟動之後改變，不會再自動恢復；請由 admin 重新確認", LABELS[provider])
    _audit("tunnel/approval", 200, provider=LABELS[provider], reason="設定改變")


def settings_saved() -> None:
    """通道或存取設定寫入後，在同一個提交點呼叫：和核准時不同就立刻失效。

    只靠 check() 定時比對的話，兩次檢查之間改掉又改回來不會被發現。主機上的指令改設定仍由 check() 處理。
    """
    global _settings_version
    with _approval_lock:
        _settings_version += 1
        provider, approval = _wanted, _approval
        if provider is None or approval is None:
            return
        try:
            approved = _still_approved(approval, provider, _port)
        except Exception:  # noqa: BLE001 — 無法確認就當作改變了
            logger.exception("外網通道的設定無法和核准時比對")
            approved = False
        if not approved:
            _end_approval(provider, approval)


def _unsafe_reason(port: int) -> Optional[str]:
    """沒有人在場時不可對外開放的狀況；訊息會顯示在後台，不含秘密。"""
    damaged = set(persistence.damaged_files()) & {
        path.name for path in (config.SYSTEM_SETTINGS_FILE, config.NGROK_CONFIG_FILE, config.CLOUDFLARE_CONFIG_FILE)
    }
    if damaged:
        return f"設定檔損壞（{'、'.join(sorted(damaged))}），存取限制可能沒有生效"
    if app_state.runtime_settings.problem is not None:
        return app_state.runtime_settings.problem_text()
    try:
        if not mfa_accounts.is_enabled(config.SUPER_ADMIN_USERNAME):
            return "admin 還沒有開啟兩步驟驗證"
    except auth.AccountsUnavailableError:
        return "帳號資料無法讀取"
    if mfa_accounts.storage_problem() or mfa_accounts.key_problem():
        return "兩步驟驗證的主金鑰無法使用"
    if not _service_responds(port):
        return f"本機服務沒有在埠 {port} 回應"
    return None


def _service_responds(port: int) -> bool:
    """通道會把流量轉到這個埠；確認在聽的是這個服務，不是別的程式。"""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=config.TUNNEL_PROBE_TIMEOUT_SECONDS)
    try:
        connection.request("GET", config.HEALTH_LIVE_ROUTE)
        response = connection.getresponse()
        return response.status == 200 and json.loads(response.read(1024)) == {"status": "live"}
    except (OSError, http.client.HTTPException, ValueError):
        return False
    finally:
        connection.close()


def _reset_retry() -> None:
    global _attempts, _next_retry_at, _gave_up, _last_error, _up_since
    _attempts, _next_retry_at, _gave_up, _last_error, _up_since = 0, None, False, None, None


# ── 活動模式 ────────────────────────────────────────────────

def _event_problem() -> Optional[str]:
    """活動模式現在不能採用的原因；None 代表有效。每次用到時都重新判斷，不等定時檢查。"""
    if _event is None or _approval is None:
        return "none"
    if time.monotonic() >= _event_deadline:
        return "expired"
    now = time.time()
    if now < _event_expected_now() - config.TUNNEL_EVENT_CLOCK_TOLERANCE_SECONDS:
        return "clock"
    return event_mode.problem(_event, now)


def _event_expected_now() -> float:
    """依經過的時間推算現在應該是幾點；系統時間比它早，代表時鐘被往回調。"""
    started, wall = _event_clock
    return wall + time.monotonic() - started


def _mode() -> str:
    return SAFE if _event_problem() else EVENT


def _finish_event(reason: str) -> bool:
    """在 _approval_lock 裡呼叫，之後由呼叫端 save()；原本就沒有開啟時回傳 False。"""
    global _event, _event_ended
    if _event is None:
        return False
    _event, _event_ended = None, reason
    return True


def _audit_event_end() -> None:
    text = _EVENT_ENDED[_event_ended or "unconfirmed"]
    logger.warning("⚠ 活動模式結束（%s），已回到安全模式", text)
    _audit("tunnel/event-mode", 200, provider=LABELS.get(_wanted or "", "外網通道"), reason=text)


def event_mode_unavailable() -> Optional[str]:
    """現在不能開啟或延長活動模式的原因代碼；None 代表可以。"""
    if _approval is None:
        return "exception" if _wanted and _blocked == "exception" else "no_tunnel"
    if _unsaved:
        return "unsaved"
    return "host" if event_mode.place() is None else None


_UNAVAILABLE = {
    "no_tunnel": "請先由 admin 啟動對外通道，再開啟活動模式",
    "exception": "這個通道是在舊程序沒有確認結束時例外啟動的，不能開啟活動模式。請先解除舊程序的警告，再恢復自動重新連線",
    "unsaved": "對外通道的紀錄無法寫入磁碟，不能開啟活動模式。請檢查受保護資料夾與磁碟空間",
    "host": "無法辨識這台主機，不能開啟活動模式",
}


def _event_may_return() -> bool:
    """活動模式已經結束，但結束的紀錄在兩個位置都沒有寫進去：服務異常結束後，仍可能依原本的期限恢復。"""
    return _unsaved and _event is None and _event_on_disk and not (_event_noted or _stop_is_certain())


def require_event_mode_available() -> Dict[str, str]:
    """回傳現在的啟動授權：再次驗證之後交給 open_event_mode()，確認還是同一個通道。"""
    approval, reason = _approval, event_mode_unavailable()
    if reason or approval is None:
        raise TunnelError(_UNAVAILABLE[reason or "no_tunnel"], 409)
    return approval


def open_event_mode(minutes: int, approval: Optional[Dict[str, str]] = None) -> bool:
    """開啟或從現在起重新計算期限；呼叫端已完成再次驗證並持有寫入權。回傳是否為延長。"""
    global _event, _event_deadline, _event_ended, _event_clock
    with _approval_lock:
        current = require_event_mode_available()  # 驗證期間可能停止了通道
        if approval is not None and approval is not current:
            raise TunnelError("驗證期間通道已經重新啟動，請確認目前的通道後再試一次", 409)
        extended = _event_problem() is None
        now, started = time.time(), time.monotonic()
        opened = event_mode.opened(minutes, now)
        if opened is None:
            raise TunnelError(_UNAVAILABLE["host"], 409)
        _event, _event_deadline, _event_ended, _event_clock = opened, started + minutes * 60, None, (started, now)
        save()
        if _unsaved:
            _finish_event("unsaved")
            save()
            _audit_event_end()
            raise TunnelError(
                "活動模式的授權紀錄無法寫入磁碟，現在是安全模式。請檢查受保護資料夾與磁碟空間後再試一次"
            )
    try:
        dismiss_notice()
    except private_dir.PrivateDirError as exc:
        logger.warning("⚠ 恢復政策的提醒無法記為已確認：%s", exc)
    return extended


def end_event_mode(reason: str = "ended") -> None:
    """回到安全模式，不影響執行中的通道。紀錄在兩個位置都寫不進去時拋出 TunnelError。"""
    with _approval_lock:
        ended = _finish_event(reason)
        if ended or _unsaved:
            save()
    if ended and reason != "ended":  # admin 在後台按下結束時，操作紀錄已經有那個請求
        _audit_event_end()
    if _unsaved and not _event_noted and reason == "ended":
        raise TunnelError(
            f"已回到安全模式，但紀錄無法寫入磁碟（{_DISK_PROBLEMS[_save_problem or 'disk_error']}）；在寫入之前，"
            "服務異常結束後仍可能依原本的期限自動恢復通道。系統會繼續重試，請檢查受保護資料夾與磁碟空間"
        )


def _watch_event() -> None:
    """到期或時間異常時結束，並定時更新最後確認的時間。"""
    with _approval_lock:
        if _event is None:
            return
        since_saved = time.monotonic() - _event_saved_at
        reason = _event_problem()
        if reason is None and since_saved >= config.TUNNEL_EVENT_REFRESH_SECONDS:
            save()
            if _unsaved and since_saved >= config.TUNNEL_EVENT_WRITE_GRACE_SECONDS:
                reason = "unsaved"
        if reason is None:
            return
        _finish_event(reason)
        save()
    _audit_event_end()


def prepare_restore() -> None:
    """後台還原在替換資料之前呼叫：結束活動模式，並取消進行中的自動恢復（完成後會自己收掉，還原後再試）。

    磁碟上的活動模式清不掉時拋出 PrivateDirError，由呼叫端取消還原。
    """
    global _generation
    with _approval_lock:
        _generation += 1
        ended = _finish_event("restored")
        if ended or _event_on_disk:
            save()
        kept = _event_on_disk
    if ended:
        _audit_event_end()
    if kept:
        raise private_dir.PrivateDirError("活動模式的授權紀錄無法從磁碟上清除，請檢查受保護資料夾與磁碟空間")


def _load_notice() -> None:
    global _notice
    try:
        _notice = private_dir.read_file(config.TUNNEL_POLICY_NOTICE_FILE_NAME, _NOTICE_LABEL) is None
    except (OSError, private_dir.PrivateDirError):
        _notice = True


def dismiss_notice() -> None:
    global _notice
    if _notice:
        private_dir.replace_file(config.TUNNEL_POLICY_NOTICE_FILE_NAME, b"{}", _NOTICE_LABEL)
        _notice = False


# ── 啟動與停止 ──────────────────────────────────────────────

def _running(provider: str) -> bool:
    return ngrok_manager.is_active() if provider == NGROK else cloudflared_manager.is_running()


def _connected(provider: str) -> bool:
    return ngrok_manager.is_connected() if provider == NGROK else cloudflared_manager.is_active()


def _begin(operation: str, provider: str) -> None:
    global _operation, _operation_provider
    if not _operation_lock.acquire(blocking=False):
        raise TunnelError("外網通道正在啟動或停止，請等它完成再操作", 409)
    _operation, _operation_provider = operation, provider


def _end() -> None:
    global _operation, _operation_provider
    _operation = _operation_provider = None
    _operation_lock.release()


def _launch(provider: str, port: int, generation: int) -> Optional[str]:
    """依目前儲存的設定啟動通道，回傳公開網址（具名通道可能取不到）。已經在執行時只回傳網址。

    generation 是這次操作開始時的 _generation：之後服務關閉、系統重置或開始還原，就不可再啟動。
    """
    global _launched
    connection = _connection(provider, port)
    already_running = _running(provider)
    if already_running and _launched is not None and _launched != connection:
        raise TunnelError(f"{LABELS[provider]} 的設定已經改變，執行中的還是舊設定；請先停止再啟動", 409)
    other = CLOUDFLARE if provider == NGROK else NGROK
    if _running(other):
        raise TunnelError(f"{LABELS[other]} 執行中，請先停止再啟動 {LABELS[provider]}", 409)
    if generation != _generation or _closing:
        raise TunnelError("啟動已取消", 409)
    if provider == NGROK:
        token = connection_settings.load_ngrok_token()
        if token is None:
            raise TunnelError("請先設定 ngrok Auth Token，或透過環境變數 NGROK_AUTHTOKEN 注入", 400)
        try:
            policy = ngrok_policy.load_policy(config.NGROK_TRAFFIC_POLICY_FILE)
        except ngrok_policy.PolicyValidationError as exc:
            # 不在防護規則壞掉時默默以「沒有防護」啟動
            raise TunnelError(f"ngrok Traffic Policy 有誤，請先修正：{exc}", 400) from exc
        if already_running:  # 重新確認：先前可能只存檔、沒有套用成功，核准之前要確定執行中的是目前的規則
            try:
                ngrok_manager.update_traffic_policy(policy)
            except RuntimeError as exc:
                raise TunnelError(
                    "目前的防護規則無法套用到執行中的 ngrok，請先停止再啟動："
                    f"{app_state.log_redactor.hide_known_secrets(str(exc))}", 409) from exc
        try:
            url = ngrok_manager.start_tunnel(port, token, connection_settings.load_ngrok_domain(), policy)
        except RuntimeError as exc:
            raise TunnelError(str(exc)) from exc
    else:
        mode, token, hostname = connection_settings.cloudflare_settings()
        if mode == "token" and token is None:
            raise TunnelError("請先設定 Tunnel Token，或透過環境變數 CLOUDFLARE_TUNNEL_TOKEN 注入", 400)
        try:
            url = cloudflared_manager.start(port, mode, token, hostname, config.CLOUDFLARED_BIN_DIR)["public_url"]
        except cloudflared_manager.CloudflaredError as exc:
            raise TunnelError(str(exc)) from exc
    with _approval_lock:  # 馬上記住：之後不論哪一步被拒絕，都要確認這個程序真的結束
        _remember_process(provider)
    if generation != _generation:
        _discard_launch(provider)
        raise TunnelError("啟動已取消", 409)
    if not already_running:
        _launched = connection
    return url


def _stop_process(provider: str) -> bool:
    """回傳管理程式是否確認程序已經結束。"""
    return (ngrok_manager.stop_tunnel() if provider == NGROK else cloudflared_manager.stop()) is True


def _discard_launch(provider: str) -> None:
    """剛啟動的通道不能採用：停掉並確認程序結束，沒有確定結束時留下紀錄與警告。"""
    if _settle_process(provider, _stop_process(provider)) is not None:
        save()


def _same_as_approved(provider: str, port: int) -> bool:
    """按「立即重試」時設定和上次核准的相同：活動模式繼續，期限不變。"""
    try:
        return _still_approved(_approval, provider, port)
    except Exception:  # noqa: BLE001 — 無法確認就當作不同
        return False


def start(provider: str, port: int, permit: Optional[auth.Permit], confirmed: Optional[str] = None) -> Optional[str]:
    """後台按下啟動（同步，可能需要數十秒）；成功後記住要保持執行。

    confirmed 是例外啟動時 admin 確認的 leftover_state()，呼叫端已完成再次驗證：警告留著，而且不給自動恢復的授權。

    permit 在啟動前與啟動後各確認一次：啟動途中登出、被撤銷或授權過期時，剛啟動的通道會停掉，也不會被記住。
    """
    def remember() -> None:
        global _wanted, _port, _last_url, _url_changed, _up_since, _approval, _blocked, _down_because, _leftover_key
        with _approval_lock:
            if generation != _generation:  # 等待提交時系統重置或服務關閉
                raise TunnelError("啟動已取消", 409)
            if any(known not in accepted for known in _unverified()):
                raise TunnelError("舊通道程序的狀態在啟動期間改變，請重新確認", 409)
            event_ended = confirmed is not None and _finish_event("leftover")
            if not (version == _settings_version and _same_as_approved(provider, port)):
                event_ended = _finish_event("restarted") or event_ended
            _reset_retry()
            _wanted, _port, _last_url, _url_changed, _up_since = provider, port, url, False, time.monotonic()
            _approval = approval if version == _settings_version and confirmed is None else None
            _blocked = None if _approval else "settings" if confirmed is None else "exception"
            _down_because = ""
            if _approval is None:
                event_ended = _finish_event("settings") or event_ended
            if confirmed is not None:
                _leftover_key = secrets.token_bytes(32)
            save()
            if not _process_recorded():
                _forget_wanted(provider)
                raise TunnelError(_NOT_RECORDED)
        if event_ended:
            _audit_event_end()

    if app_state.runtime_settings.restricted:
        raise TunnelError(f"{app_state.runtime_settings.problem_text()}，無法確認後台的存取限制，不能啟動對外通道", 409)
    _begin("starting", provider)
    generation = _generation
    try:
        auth.commit(permit, lambda: None)
        already_running = _running(provider)
        if not already_running:
            _end_before_start(confirmed)
        elif confirmed is not None:
            raise TunnelError(f"{LABELS[provider]} 已經在執行，不需要例外啟動", 409)
        elif _unverified():  # 重新確認會給自動恢復的授權
            raise TunnelError("還有無法辨認，或屬於另一份安裝的舊通道程序，請先解除警告，再恢復自動重新連線", 409)
        accepted = list(_leftovers)
        version = _settings_version
        approval = _approve(provider, port)  # 啟動途中改了設定時，核准的仍是啟動前的設定
        url = _launch(provider, port, generation)
        try:
            auth.commit(permit, remember)
        except Exception:
            if not already_running:
                _discard_launch(provider)
            raise
        return url
    except TunnelError as exc:
        if problem := leftover_problem():  # 沒有啟動成功，不代表沒有通道對外開放
            raise TunnelError(f"{exc}。{problem}", exc.status) from exc
        raise
    finally:
        _end()


def stop(provider: str) -> None:
    """後台按下停止：取消啟動授權並結束程序。沒有確定結束，或紀錄寫不進磁碟時，要讓操作的人知道。"""
    _begin("stopping", provider)
    try:
        _forget_wanted(provider)
        if _settle_process(provider, _stop_process(provider)) is not None:
            save()
        if problem := stop_problem(provider):
            raise TunnelError(problem)
    finally:
        _end()


def _forget_wanted(provider: str) -> None:
    global _wanted, _last_url, _url_changed, _approval, _blocked
    with _approval_lock:
        event_ended = _wanted == provider and _finish_event("stopped")
        if _wanted in (provider, None):  # None：紀錄可能讀不出來，但磁碟上還有舊的授權，按停止就要清掉
            _wanted = _last_url = _approval = _blocked = None
            _url_changed = False
            _reset_retry()
            save()
        elif _unsaved:
            save()
    if event_ended:
        _audit_event_end()


def _stop_if_needed(provider: str) -> bool:
    remembered = _process is not None and _process["provider"] == provider
    return _stop_process(provider) if remembered or _running(provider) else False


def forget(provider: str) -> None:
    """系統重置：不等進行中的操作，直接停止並取消自動恢復。"""
    global _generation
    with _approval_lock:  # 和 remember() 互斥：進行中的啟動不可在這之後又寫回授權
        _generation += 1
        _forget_wanted(provider)
    _settle_process(provider, _stop_if_needed(provider))
    save()  # 沒有應該執行的通道時會刪除紀錄檔


def shutdown() -> None:
    """服務關閉：停掉通道，但保留紀錄，下次啟動時恢復。"""
    global _generation, _closing, _closed
    with _approval_lock:  # 和 _recover() 的最後一步互斥：進行中的恢復完成後會自己收掉
        _generation += 1
        _closing = True
    settled = False
    for provider in LABELS:
        settled = _settle_process(provider, _stop_if_needed(provider)) is not None or settled
    with _approval_lock:
        if _wanted is not None or _unsaved or settled:  # 註明是正常關閉；之前沒有寫成功的停止紀錄也再試一次
            _closed = True
            save()
        _closing = False


def in_use(provider: str) -> bool:
    """正在執行、啟動中或等待自動恢復；這時不能清除它的憑證。"""
    return _wanted == provider or _operation_provider == provider or _running(provider)


# ── 自動恢復 ────────────────────────────────────────────────

def check() -> None:
    """背景工作定時呼叫（同步）：確認應該執行的通道還在，不在就依間隔重新啟動。"""
    global _next_retry_at, _attempts, _up_since, _last_error, _compare_failed, _down_because
    generation = _generation  # 檢查途中服務關閉、系統重置或開始還原，就不可再啟動
    if _closing or _closed:
        return
    _prune_leftovers()
    if _unsaved:
        save()
    _watch_event()
    provider = _wanted
    if provider is None or _operation_lock.locked():
        return
    approval = _approval
    try:
        if approval is not None and not _still_approved(approval, provider, _port):
            _end_approval(provider, approval)
        _compare_failed = False
    except Exception:  # noqa: BLE001 — 中斷時由 _recover() 計入失敗次數；執行中的不受影響
        if not _compare_failed:
            logger.exception("✗ 無法確認 %s 的設定是否和啟動時相同，確認之前不會自動恢復", LABELS[provider])
        _compare_failed = True
    now = time.monotonic()
    if _running(provider):
        if provider == CLOUDFLARE:
            cloudflared_manager.refresh_connection()
        if _up_since is None:
            _up_since = now
        elif _attempts and now - _up_since >= config.TUNNEL_STABLE_SECONDS:
            _attempts = 0
        return
    _up_since = None
    approval = _approval
    if approval is None:
        return
    if _down_because == CRASHED and _event_problem():  # 還沒恢復，活動模式就到期或被結束
        _end_approval(provider, approval, "crashed")
        return
    if _gave_up:
        return
    if _next_retry_at is None:
        delay = config.TUNNEL_RETRY_DELAYS_SECONDS[min(_attempts, len(config.TUNNEL_RETRY_DELAYS_SECONDS) - 1)]
        _next_retry_at, _down_because = now + delay, DISCONNECTED
        if provider == CLOUDFLARE:
            _last_error = cloudflared_manager.status()["last_error"]
        logger.warning(f"⚠ {LABELS[provider]} 意外中斷，{delay} 秒後自動重新啟動")
        return
    if now >= _next_retry_at:
        _recover(provider, generation, approval)


def _recover(provider: str, generation: int, approval: Dict[str, str]) -> None:
    global _attempts, _next_retry_at, _gave_up, _last_error, _last_url, _url_changed, _up_since, _down_because
    try:
        _begin("starting", provider)
    except TunnelError:
        return
    try:
        port = _port or config.NGROK_DEFAULT_PORT
        # 取得操作權之前，admin 可能剛好自己啟動或停止了：不可再動它
        due = _next_retry_at is not None and time.monotonic() >= _next_retry_at
        if _wanted != provider or _approval is not approval or generation != _generation or not due or _running(provider):
            return
        _attempts += 1

        def refusal() -> Optional[str]:
            if _approval is not approval or not _still_approved(approval, provider, _port):
                return "settings"  # 改掉又改回來時指紋相同，但授權已經換掉或結束
            return "crashed" if _down_because == CRASHED and _event_problem() else None

        try:
            if reason := _unsafe_reason(port):
                raise TunnelError(f"啟動前的檢查沒有通過：{reason}")
            _settle_process(provider, _stop_if_needed(provider))  # 連線已經中斷但程序還在時，先結束它，不可同時有兩個
            if _leftovers:
                raise TunnelError(f"啟動前的檢查沒有通過：{leftover_problem()}")
            save()  # 紀錄不能寫入時，之前的停止可能也沒有寫進去；而且啟動後按停止也留不下紀錄
            if _unsaved:
                raise TunnelError(f"啟動前的檢查沒有通過：執行紀錄無法寫入（{_DISK_PROBLEMS[_save_problem or 'disk_error']}）")
            if refused := refusal():  # 檢查途中改了設定，或活動模式結束
                _end_approval(provider, approval, refused)
                return
            url = _launch(provider, port, generation)
            recovered = False
            try:
                refused = refusal()  # 啟動途中改變
                if not refused:
                    with _approval_lock:  # 提早結束、手動停止、還原與關閉服務都要取得這個鎖：在裡面再確認一次才算數
                        if generation != _generation:
                            raise TunnelError("啟動已取消", 409)
                        refused = refusal()
                        if not refused:
                            changed = bool(url and _last_url and url != _last_url)
                            _last_url, _url_changed = url or _last_url, _url_changed or changed
                            save()
                            if not _process_recorded():
                                raise TunnelError(_NOT_RECORDED)
                            after, mode, _down_because = _down_because, _mode(), ""
                            _next_retry_at, _last_error, _up_since = None, None, time.monotonic()
                            recovered = True
            finally:
                if not recovered:  # 包含無法確認而拋出例外
                    _discard_launch(provider)
            if refused:
                _end_approval(provider, approval, refused)
                return
        except Exception as error:  # noqa: BLE001 — 任何失敗都要計入重試次數並留下紀錄
            if not isinstance(error, TunnelError):
                logger.exception("✗ %s 自動恢復時發生錯誤", LABELS[provider])
            if _wanted != provider:
                return
            if generation != _generation or _closing:  # 服務關閉或開始還原：不算失敗，還需要時之後再試
                _attempts -= 1
                return
            exc = str(error) if isinstance(error, TunnelError) else errors.public_error(error)
            _last_error = exc
            _audit("tunnel/recover", 500, provider=LABELS[provider], attempt=_attempts, after=_down_because, mode=_MODE_TEXT[_mode()],
                   reason=app_state.log_redactor.hide_known_secrets(exc))
            if _attempts >= len(config.TUNNEL_RETRY_DELAYS_SECONDS):
                _gave_up, _next_retry_at = True, None
                logger.error(f"✗ {LABELS[provider]} 自動重試 {_attempts} 次都失敗，已停止重試：{exc}")
                return
            delay = config.TUNNEL_RETRY_DELAYS_SECONDS[_attempts]
            _next_retry_at = time.monotonic() + delay
            logger.warning(f"⚠ {LABELS[provider]} 第 {_attempts} 次自動重試失敗，{delay} 秒後再試：{exc}")
            return
        if changed:
            logger.warning(f"⚠ {LABELS[provider]} 恢復後網址改變，之前的 QR code 與 LINE Webhook 網址已失效")
        logger.info(f"✓ {LABELS[provider]} 已自動恢復")
        _audit("tunnel/recover", 200, provider=LABELS[provider], attempt=_attempts, after=after, mode=_MODE_TEXT[mode], url_changed=_url_changed)
    finally:
        _end()


# ── 狀態 ────────────────────────────────────────────────────

def _is_temporary(provider: str) -> bool:
    """沒有固定網域：重新啟動後網址可能改變。"""
    if provider == NGROK:
        return connection_settings.load_ngrok_domain() is None
    return connection_settings.cloudflare_settings()[0] == "quick"


def status() -> Dict[str, Any]:
    """後台定時查詢用；只讀記憶體與設定檔，不連網。"""
    running = next((provider for provider in LABELS if _running(provider)), None)
    operation, operation_provider = _operation, _operation_provider
    unconfirmed = next((known["provider"] for known in _leftovers), None)
    provider = operation_provider or running or _wanted or unconfirmed
    if operation:
        state = operation
    elif running:
        state = "running" if _connected(running) else "reconnecting"
    elif _wanted is None:
        state = "unconfirmed" if unconfirmed else "stopped"  # 可能還有通道對外開放，不能說已經停止
    elif _approval is None:
        state = "unapproved"
    else:
        state = "failed" if _gave_up else "retrying"
    next_retry_at = _next_retry_at
    with _approval_lock:  # 模式和期限要是同一刻的
        event = _event if _mode() == EVENT else None
        remaining = min(_event_deadline - time.monotonic(), event.expires_at - time.time()) if event else None
    return {
        "provider": provider,
        "state": state,
        "public_url": connection_settings.active_tunnel_url() if state in ("running", "reconnecting") else None,
        "public_base_url": connection_settings.get_public_base_url(),
        "temporary": state in ("running", "reconnecting") and _is_temporary(provider),
        "url_changed": _url_changed,
        "unsaved": _unsaved,
        "save_problem": _save_problem,
        "record_certain": _stop_is_certain(),
        "blocked": _blocked,
        "auto_recover": _wanted is not None and _approval is not None,
        "attempt": _attempts,
        "max_attempts": len(config.TUNNEL_RETRY_DELAYS_SECONDS),
        "retry_in": max(0, round(next_retry_at - time.monotonic())) if state == "retrying" and next_retry_at else None,
        "last_error": app_state.log_redactor.hide_known_secrets(_last_error) if _last_error else None,
        "checked_at": time.time(),
        "mode": EVENT if event else SAFE,
        "event_expires_at": event.expires_at if event else None,
        "event_remaining": max(0, round(remaining)) if remaining is not None else None,
        "event_ended": _event_ended,
        "event_may_return": _event_may_return(),
        "event_unavailable": event_mode_unavailable(),
        "policy_notice": _notice,
        "leftover": bool(_leftovers),
        "leftover_kinds": leftover_kinds(),
        "leftover_state": leftover_state(),
    }
