"""路由共用的工具：登入與密碼確認、上傳讀取、HTML 頁面與靜態檔。"""

import asyncio
import os
import re
from pathlib import Path
from typing import Dict, Optional

from fastapi import HTTPException, UploadFile
from fastapi.staticfiles import StaticFiles

from app import auth, config


class CachedStaticFiles(StaticFiles):
    def __init__(self, *args, cache_control: str = config.STATIC_CACHE_CONTROL, **kwargs):
        super().__init__(*args, **kwargs)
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


def require_auth(pb_session: Optional[str]) -> str:
    username = auth.validate_session(pb_session)
    if not username:
        raise HTTPException(status_code=401, detail="請先登入")
    return username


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
    return _INCLUDE_LINE.sub(lambda match: _read_page(match.group(1)), path.read_text(encoding="utf-8"))


def get_html(name: str) -> str:
    reload_mode = os.getenv("RELOAD_ADMIN_HTML", "false").lower() == "true"
    if _html_cache.get(name) is None or reload_mode:
        _html_cache[name] = _read_page(name)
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
        raise HTTPException(status_code=429, detail="密碼錯誤次數過多，請稍後再試")
    loop = asyncio.get_running_loop()
    # PBKDF2 為 CPU 密集，不可在事件迴圈內直接執行
    if not await loop.run_in_executor(None, auth.verify_credentials, username, password, auth.CONFIRM_SCOPE):
        raise HTTPException(status_code=403, detail="密碼錯誤")
