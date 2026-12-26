"""把例外轉成可以顯示在後台的訊息：不含伺服器路徑，完整內容只寫進日誌。"""

import shutil

INTERNAL_ERROR = "內部錯誤，詳情請看系統日誌"


def public_error(exc: BaseException) -> str:
    if isinstance(exc, shutil.Error):  # 內容是一長串來源與目的路徑
        return "檔案複製失敗"
    if isinstance(exc, OSError):
        # str(OSError) 會附上檔案路徑；只留系統的說明文字（例如 No space left on device）
        if exc.filename is not None or exc.filename2 is not None:
            return exc.strerror or "檔案存取失敗"
        return str(exc) or "檔案存取失敗"
    if isinstance(exc, ValueError):
        return str(exc)
    return INTERNAL_ERROR
