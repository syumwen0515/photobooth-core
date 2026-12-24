"""送出頁面前壓縮並混淆：移除註解與縮排，JS 的變數與函式改成短名稱。

原始檔不變，只影響瀏覽器收到的內容；開發時設 RELOAD_ADMIN_HTML=true 就會送出原始碼。
這只是讓 F12 看到的程式難以閱讀，不是安全機制：文字、API 路徑仍看得到，權限一律由後端檢查。
"""

import logging
import re

from app import config

logger = logging.getLogger(__name__)

# 依出現順序比對，最外層優先：JS 字串裡的 <style> 或註解裡的 <script> 不會被單獨處理
_PARTS = re.compile(
    r"<!--(?P<comment>.*?)-->|(?P<open><(?P<tag>script|style)\b[^>]*>)(?P<body>.*?)(?P<close></(?P=tag)>)",
    re.DOTALL,
)
_LINE_BREAK = re.compile(r"\s*\n\s*")


def _minify_js(minifier, source: str) -> str:
    # 頂層名稱是全域變數，minifier 不會改；包進函式後才會一起縮短。頁面因此不能使用 onclick="..." 等行內事件（CSP 本來就擋）
    return minifier.string("application/javascript", f"(()=>{{{source}\n}})()")


def minify_page(html: str, name: str) -> str:
    """壓縮一個頁面或片段；失敗時回傳原內容，寧可看得到原始碼也不能讓頁面打不開。"""
    try:
        import minify  # tdewolff-minify；延後載入，開發模式與指令列工具用不到

        output, position = [], 0
        for part in _PARTS.finditer(html):
            output.append(_LINE_BREAK.sub("\n", html[position:part.start()]))
            position = part.end()
            body = part["body"]
            if body is None:
                # 之後才替換的標記（例如深淺色片段）必須留著
                output.append(part[0] if config.PAGE_MARKER_PREFIX in part["comment"] else "")
            elif not body.strip() or any(marker in body for marker in config.PAGE_VERBATIM_MARKERS):
                output.append(part[0])
            else:
                small = _minify_js(minify, body) if part["tag"] == "script" else minify.string("text/css", body)
                output.append(part["open"] + small + part["close"])
        output.append(_LINE_BREAK.sub("\n", html[position:]))
        return "".join(output)
    except (ImportError, OSError, ValueError) as error:
        logger.warning("⚠ %s 無法壓縮混淆，改送出原始內容（請確認已依 requirements.lock.txt 更新套件）：%s", name, error)
        return html
