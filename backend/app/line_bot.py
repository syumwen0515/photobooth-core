import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional

from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiException,
    Configuration, ApiClient, MessagingApi,
    ReplyMessageRequest, TextMessage,
)
from linebot.v3.webhooks import MessageEvent

from app import pickup_access, pickup_codes
from app.config import LINE_API_TIMEOUT_SECONDS, LINE_CODE_RATE_LIMIT, LINE_CODE_RATE_WINDOW, LINE_RATE_TRACKED_USERS_MAX

logger = logging.getLogger(__name__)

HELP_TEXT = (
    "請直接傳送照片的取件碼，就能收到下載連結。\n"
    "取件碼是 6 或 8 個英文字母與數字，不分大小寫，沒有 0、O、1、I。"
)
NOT_FOUND_TEXT = "找不到照片，可能是輸入錯誤、已過期或已停用，請洽主辦單位。\n（取件碼是 6 或 8 個英文字母與數字，不分大小寫）"
UNAVAILABLE_TEXT = "目前暫時無法取件，請洽現場工作人員。"
_UNVERIFIED: Dict[str, Any] = {"state": "unverified", "name": None, "detail": None, "checked_at": None}

# 每位 LINE 使用者的查詢時間戳（防止透過 LINE 無限次猜取件碼）
_user_attempts: Dict[str, List[float]] = {}
_attempts_lock = threading.Lock()

_handler: Optional[WebhookHandler] = None
_messaging_config: Optional[Configuration] = None
_code_lookup: Optional[Callable[[str], Optional[str]]] = None
_get_base_url: Optional[Callable[[], str]] = None
_verification: Dict[str, Any] = dict(_UNVERIFIED)  # 最近一次向 LINE 確認憑證的結果
_signature_ok: Optional[bool] = None  # None：還沒收到 Webhook；收到過一次正確簽名後固定為 True


def init(
    channel_secret: str,
    channel_access_token: str,
    code_lookup: Callable[[str], Optional[str]],
    get_base_url: Callable[[], str],
) -> None:
    global _handler, _messaging_config, _code_lookup, _get_base_url, _verification, _signature_ok

    _verification, _signature_ok = dict(_UNVERIFIED), None
    _code_lookup = code_lookup
    _get_base_url = get_base_url
    _messaging_config = Configuration(access_token=channel_access_token)

    handler = WebhookHandler(channel_secret)

    handler.add(MessageEvent)(_on_message)  # 所有類型的訊息，包含貼圖與圖片
    _handler = handler
    logger.info("✓ LINE BOT 初始化完成")


def _allow_lookup(sender: str) -> bool:
    """每位使用者（或聊天室）在 LINE_CODE_RATE_WINDOW 秒內最多查詢 LINE_CODE_RATE_LIMIT 次。"""
    now = time.monotonic()
    cutoff = now - LINE_CODE_RATE_WINDOW
    with _attempts_lock:
        if len(_user_attempts) >= LINE_RATE_TRACKED_USERS_MAX:
            for key in [k for k, v in _user_attempts.items() if not v or v[-1] <= cutoff]:
                del _user_attempts[key]
        recent = [t for t in _user_attempts.get(sender, []) if t > cutoff]
        if len(recent) >= LINE_CODE_RATE_LIMIT:
            _user_attempts[sender] = recent
            return False
        recent.append(now)
        _user_attempts[sender] = recent
        return True


def _group_id(source) -> Optional[str]:
    """群組或多人聊天室的代號；一對一聊天回傳 None。"""
    return getattr(source, "group_id", None) or getattr(source, "room_id", None)


def _sender_key(source) -> str:
    """計算查詢次數的對象：LINE 沒有提供使用者代號時改用聊天室，避免互不相識的人共用次數。"""
    return getattr(source, "user_id", None) or _group_id(source) or "unknown"


def _pickup_reply(code: str, sender: str, in_group: bool) -> Optional[str]:
    if not _allow_lookup(sender):
        return None if in_group else "查詢太頻繁，請稍後再試。"
    try:
        filename = _code_lookup(code) if _code_lookup else None
    except pickup_access.UnavailableError:
        return None if in_group and code.isalpha() else UNAVAILABLE_TEXT
    if not filename:
        # 群組裡沒有數字的 6 個字母多半是聊天（例如 thanks），不是打錯的取件碼
        return None if in_group and code.isalpha() else NOT_FOUND_TEXT
    # 取件網址等於照片的下載權限，使用者 ID 是個資，兩者都不寫進日誌
    logger.info(f"✓ LINE 回覆取件: {filename}")
    base = _get_base_url() if _get_base_url else ""
    if not base:
        return f"您的照片已準備好，請到現場的取件頁輸入取件碼 {code} 下載。"
    if base.startswith("http://"):
        base = "https://" + base[7:]
    return f"您的照片已準備好，請點擊以下連結查看並下載：\n{base}/download/{code}"


def _handle_message(event: MessageEvent) -> None:
    in_group = _group_id(event.source) is not None
    code = pickup_codes.normalize_pickup_code(getattr(event.message, "text", None))  # 貼圖、圖片沒有文字
    if code:
        reply = _pickup_reply(code, _sender_key(event.source), in_group)
    else:
        reply = None if in_group else HELP_TEXT
    if reply is None:
        return
    with ApiClient(_messaging_config) as api_client:
        MessagingApi(api_client).reply_message(
            ReplyMessageRequest(reply_token=event.reply_token, messages=[TextMessage(text=reply)]),
            _request_timeout=LINE_API_TIMEOUT_SECONDS,
        )


def _on_message(event: MessageEvent) -> None:
    """一則訊息處理失敗只記錄：不影響同一批的其他訊息，也不讓 LINE 以為是這台伺服器故障。"""
    try:
        _handle_message(event)
    except ApiException as exc:
        # 例外全文含 LINE 的回應標頭，只記狀態碼
        logger.warning(f"⚠ LINE 回覆失敗（HTTP {exc.status}）")
    except Exception as exc:  # noqa: BLE001
        logger.warning(f"⚠ LINE 訊息處理失敗（{type(exc).__name__}）")


# ── 憑證驗證 ────────────────────────────────────────────────

def check_access_token(access_token: str) -> Dict[str, Any]:
    """向 LINE 查詢官方帳號資料。state：verified（有效）、invalid（LINE 不接受）、unverified（連不到 LINE）。"""
    configuration = Configuration(access_token=access_token)
    configuration.retries = 0
    try:
        with ApiClient(configuration) as api_client:
            info = MessagingApi(api_client).get_bot_info(_request_timeout=LINE_API_TIMEOUT_SECONDS)
        return {"state": "verified", "name": info.display_name, "detail": None}
    except ApiException as exc:
        if exc.status in (400, 401, 403):
            return {"state": "invalid", "name": None, "detail": "LINE 不接受這組 Channel Access Token，請重新複製或重新發行"}
        return {"state": "unverified", "name": None, "detail": f"LINE 暫時無法驗證（HTTP {exc.status}）"}
    except Exception as exc:  # noqa: BLE001 — 連線、DNS、TLS 或回應格式的問題，都代表目前無法確認
        logger.warning(f"⚠ 無法向 LINE 驗證憑證（{type(exc).__name__}）")
        return {"state": "unverified", "name": None, "detail": "連不到 LINE，請檢查伺服器的網路"}


def verification() -> Dict[str, Any]:
    return dict(_verification)


def set_verification(result: Dict[str, Any]) -> Dict[str, Any]:
    global _verification
    _verification = {**result, "checked_at": time.time()}
    return verification()


def signature_rejected() -> bool:
    """啟用後收到的 Webhook 簽名都不符：Channel Secret 可能填錯（Access Token 驗證看不出來）。"""
    return _signature_ok is False


def handle_webhook(body: bytes, signature: str) -> None:
    global _signature_ok
    if _handler is None:
        raise RuntimeError("LINE BOT 尚未設定，請先在管理後台填入 Channel Secret 與 Access Token。")
    try:
        _handler.handle(body.decode("utf-8"), signature)
        _signature_ok = True
    except InvalidSignatureError:
        if _signature_ok is None:
            _signature_ok = False
        raise ValueError("LINE Webhook 簽名驗證失敗，請確認 Channel Secret 是否正確。")


def is_configured() -> bool:
    return _handler is not None


def reset() -> None:
    global _handler, _messaging_config, _code_lookup, _get_base_url, _verification, _signature_ok
    _handler = None
    _verification, _signature_ok = dict(_UNVERIFIED), None
    _messaging_config = None
    _code_lookup = None
    _get_base_url = None
    logger.info("✓ LINE BOT 設定已清除")
