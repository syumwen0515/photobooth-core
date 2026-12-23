"""網站來源（scheme://host[:port]）的格式檢查；環境變數與後台設定共用。"""

from urllib.parse import urlsplit


def normalize_origin(value: str) -> str:
    origin = value.rstrip("/").lower()
    try:
        parsed = urlsplit(origin)
        parsed.port
    except ValueError as exc:
        raise ValueError(f"「{value}」的主機或連接埠無效") from exc
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or "*" in parsed.netloc or parsed.path
            or parsed.query or parsed.fragment or parsed.username or parsed.password):
        raise ValueError(f"「{value}」必須是完整的來源，例如 https://photo.example.com（不含路徑，也不能使用 *）")
    return origin
