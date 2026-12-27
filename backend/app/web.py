"""路由共用的工具：登入與密碼確認、上傳讀取、HTML 頁面與靜態檔。"""

import asyncio
import contextlib
import os
import re
from pathlib import Path
from typing import AsyncIterator, Dict, Optional

from fastapi import HTTPException, UploadFile
from fastapi.responses import Response
from fastapi.staticfiles import StaticFiles

from app import account_lock, auth, config, mfa_tickets, page_minify


class CachedStaticFiles(StaticFiles):
    def __init__(self, *args, cache_control: str = config.STATIC_CACHE_CONTROL, **kwargs):
        super().__init__(*args, check_dir=False, **kwargs)  # 資料夾在服務啟動、取得 storage 使用權之後才建立
        self.cache_control = cache_control

    async def get_response(self, path, scope):
        resp = await super().get_response(path, scope)
        if resp.status_code in (200, 304):
            resp.headers["Cache-Control"] = self.cache_control
        return resp


def validate_filename_safety(filename: str) -> bool:
    if not filename or filename in ('.', '..'):
        return False
    return not any(p in filename for p in ('/', '\\', '..', '~', '\x00'))


async def read_upload_limited(file: UploadFile, max_bytes: int, detail: str) -> bytes:
    content = await file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(status_code=413, detail=detail)
    return content


def check_length(label: str, value: str, limit: int) -> str:
    """超過上限時說明原因，不自動切掉使用者打的字。"""
    if len(value) > limit:
        raise HTTPException(status_code=400, detail=f"「{label}」最多 {limit} 字，目前 {len(value)} 字")
    return value


def require_auth(pb_session: Optional[str], *, touch: bool = True) -> str:
    """touch=False：頁面在背景定時查詢用，不延長閒置期限。"""
    username = auth.validate_session(pb_session, touch=touch)
    if not username:
        raise HTTPException(status_code=401, detail="請先登入")
    return username


def set_session_cookie(response: Response, token: str) -> None:
    """登入完成：把登入交給瀏覽器，同時清掉登入途中的憑證。"""
    response.set_cookie(
        key=config.SESSION_COOKIE_NAME, value=token, httponly=True, secure=config.SECURE_COOKIES,
        samesite="lax", max_age=config.SESSION_COOKIE_MAX_AGE_SECONDS,
    )
    response.delete_cookie(config.MFA_COOKIE_NAME)


def set_login_ticket(response: Response, ticket: str) -> None:
    response.set_cookie(
        key=config.MFA_COOKIE_NAME, value=ticket, httponly=True, secure=config.SECURE_COOKIES,
        samesite="strict", max_age=config.MFA_SETUP_SECONDS,
    )


@contextlib.asynccontextmanager
async def sensitive_change(permit: auth.Permit) -> AsyncIterator[None]:
    """敏感變更的寫入放在這裡面：確認登入與再次驗證仍然有效之後才執行，執行期間不能被撤銷。

    改密碼、改 MFA 或在主機上重設要取得同一個帳號鎖，登出要取得 auth.revocations，兩個鎖在這裡面都持有，
    所以不會有「登入剛被撤銷，變更卻還是寫進去」的空檔。
    裡面只放短時間的寫入，不可使用 await；較久的工作（備份、還原、重置）在這裡面啟動，啟動後登出不會中止它。
    不可在裡面再改帳號（帳號鎖不能重複取得）。
    """
    pending = asyncio.get_running_loop().run_in_executor(None, account_lock.acquire)
    try:
        held = await asyncio.shield(pending)
    except asyncio.CancelledError:
        # 執行緒之後可能仍會取得鎖，要替它釋放
        pending.add_done_callback(lambda done: None if done.exception() else account_lock.release(done.result()))
        raise
    try:
        with auth.revocations:  # 寫入較久的人都先持有帳號鎖，所以事件迴圈在這裡不會久等
            permit.check()
            yield
    finally:
        account_lock.release(held)


_html_cache: Dict[str, Optional[str]] = {}


def apply_nonce(html: str, nonce: str) -> str:
    return html.replace("__CSP_NONCE__", nonce)


# 頁面內的引用標記（單獨一行）：<!-- __PB_INCLUDE__ 路徑 -->，CSS／JS 內寫成 /* __PB_INCLUDE__ 路徑 */。
# 載入時直接換成檔案內容，送出的頁面仍是單一檔案，沿用同一個 CSP nonce，不需要建置工具。
_INCLUDE_LINE = re.compile(r"^[ \t]*(?:<!--|/\*) __PB_INCLUDE__ (\S+) (?:-->|\*/)\n", re.MULTILINE)


def _read_page(name: str) -> str:
    path = Path(config.TEMPLATE_DIR) / name
    if not path.exists():
        raise FileNotFoundError(f"找不到網頁檔案: {path}")
    return path.read_text(encoding="utf-8")


def _expand_includes(html: str, vendor: bool) -> str:
    """vendor=False 時先留著第三方 JS 的標記，讓壓縮略過它們。"""
    def expand(match: re.Match) -> str:
        if match.group(1).startswith("vendor/") and not vendor:
            return match.group(0)
        return _expand_includes(_read_page(match.group(1)), vendor)

    return _INCLUDE_LINE.sub(expand, html)


def get_html(name: str) -> str:
    """頁面內容，第一次讀取後快取。除開發模式外，送出的是壓縮混淆過的版本（見 page_minify）。"""
    reload_mode = os.getenv("RELOAD_ADMIN_HTML", "false").lower() == "true"
    if _html_cache.get(name) is None or reload_mode:
        html = _expand_includes(_read_page(name), vendor=False)
        if name.endswith(".html") and not reload_mode:
            html = page_minify.minify_page(html, name)
        _html_cache[name] = _expand_includes(html, vendor=True)
    return _html_cache[name]


def with_public_theme(html: str) -> str:
    """插入前台共用的深淺色模式片段（須在 _apply_nonce 之前呼叫，片段內的 nonce 佔位符才會被替換）。"""
    return html.replace(config.PUBLIC_THEME_PLACEHOLDER, get_html(config.PUBLIC_THEME_PARTIAL), 1)


def file_version(path: Path) -> Optional[str]:
    """檔案版本（修改時間 + 大小）：網址只在檔案換掉時改變，平常可直接用瀏覽器快取。"""
    try:
        st = path.stat()
    except FileNotFoundError:
        return None
    return f"{st.st_mtime_ns:x}-{st.st_size:x}"


def require_super_admin(pb_session: Optional[str], detail: str) -> str:
    username = require_auth(pb_session)
    if username != config.SUPER_ADMIN_USERNAME:
        raise HTTPException(status_code=403, detail=detail)
    return username


async def confirm_password(username: str, password: Optional[str]) -> None:
    """已登入者執行敏感操作前再次確認密碼。失敗次數獨立計算，不會連帶鎖住登入。"""
    if not password:
        raise HTTPException(status_code=400, detail="請輸入密碼以確認此操作")
    if auth.is_account_locked(username, auth.CONFIRM_SCOPE):
        raise mfa_tickets.MfaError("password_paused", "密碼錯誤次數過多，請稍後再試", 429)
    loop = asyncio.get_running_loop()
    # PBKDF2 為 CPU 密集，不可在事件迴圈內直接執行
    if not await loop.run_in_executor(None, auth.verify_credentials, username, password, auth.CONFIRM_SCOPE):
        raise mfa_tickets.MfaError("wrong_password", "密碼錯誤")
