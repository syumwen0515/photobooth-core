"""網站內容的設定讀寫：公開相簿、公告、自拍活動、首頁文字與自訂字型。"""

import logging
from pathlib import Path
from typing import Any, Dict, FrozenSet, Iterable, List, Optional, Set
from urllib.parse import urlsplit

import bleach
from markdown_it import MarkdownIt

from app import config
from app.persistence import atomic_write_json, read_json

logger = logging.getLogger(__name__)


def _is_dict(data: Any) -> bool:
    return isinstance(data, dict)


def _load_saved(path: Path, defaults: Dict[str, Any]) -> Dict[str, Any]:
    """讀取設定檔並補上預設值；檔案損壞或讀不到時使用預設值（損壞的原檔由 persistence 保留並提醒）。"""
    try:
        saved = read_json(path, _is_dict) or {}
    except OSError as exc:
        logger.error("設定檔 %s 無法讀取，暫時使用預設值: %s", path.name, exc)
        saved = {}
    return {**defaults, **{key: value for key, value in saved.items() if key in defaults}}


def _valid_fonts(data: Any) -> bool:
    return isinstance(data, list) and all(
        isinstance(font, dict) and all(isinstance(font.get(key), str) for key in ("family", "filename", "format"))
        for font in data
    )


def load_fonts_meta() -> List[Dict]:
    return read_json(config.FONTS_META_FILE, _valid_fonts) or []


def save_fonts_meta(fonts: List[Dict]) -> None:
    atomic_write_json(config.FONTS_META_FILE, fonts)


def clear_cache() -> None:
    """設定檔被還原或重置後呼叫，下次讀取時重新載入。"""
    global gallery_config_cache, announcement_config_cache, selfie_config_cache, gallery_hidden_cache
    gallery_config_cache = announcement_config_cache = selfie_config_cache = gallery_hidden_cache = None


gallery_config_cache: Optional[Dict[str, Any]] = None


def load_gallery_config() -> Dict[str, Any]:
    global gallery_config_cache
    if gallery_config_cache is not None:
        return dict(gallery_config_cache)
    gallery_config_cache = _load_saved(config.GALLERY_CONFIG_FILE, config.GALLERY_CONFIG_DEFAULTS)
    return dict(gallery_config_cache)


def save_gallery_config(data: Dict[str, Any]) -> None:
    global gallery_config_cache
    atomic_write_json(config.GALLERY_CONFIG_FILE, data)
    gallery_config_cache = dict(data)


# 不放進公開相簿的照片檔名
gallery_hidden_cache: Optional[Set[str]] = None


def load_gallery_hidden() -> FrozenSet[str]:
    """讀不出清單時拋出例外：寧可公開相簿暫時打不開，也不把管理員隱藏的照片公開出去。"""
    global gallery_hidden_cache
    if gallery_hidden_cache is None:
        names = read_json(config.GALLERY_HIDDEN_FILE, lambda data: isinstance(data, list))
        if names is None and config.GALLERY_HIDDEN_FILE.exists():
            raise RuntimeError("公開相簿隱藏清單損壞，請從備份還原")
        gallery_hidden_cache = {str(name) for name in names or []}
    return frozenset(gallery_hidden_cache)


def _save_gallery_hidden(names: Set[str]) -> None:
    global gallery_hidden_cache
    atomic_write_json(config.GALLERY_HIDDEN_FILE, sorted(names))
    gallery_hidden_cache = names


def set_gallery_hidden(filename: str, hidden: bool) -> None:
    current = load_gallery_hidden()
    if (filename in current) != hidden:
        _save_gallery_hidden(set(current | {filename}) if hidden else set(current - {filename}))


def hide_from_gallery(filenames: Iterable[str]) -> None:
    """一次隱藏多張；已經隱藏的不變。"""
    current = load_gallery_hidden()
    wanted = current.union(filenames)
    if wanted != current:
        _save_gallery_hidden(set(wanted))


def forget_gallery_hidden(filenames: Iterable[str]) -> None:
    """照片刪除後移出清單，之後同名的新照片才不會一開始就被隱藏。"""
    try:
        current = load_gallery_hidden()
    except (OSError, ValueError, RuntimeError):
        logger.exception("公開相簿隱藏清單無法讀取")
        return
    remaining = current.difference(filenames)
    if remaining != current:
        _save_gallery_hidden(set(remaining))


announcement_config_cache: Optional[Dict[str, Any]] = None
_announcement_markdown = MarkdownIt("default", {"html": True}).enable(["table", "strikethrough"])
_ANNOUNCEMENT_HTML_TAGS = {
    "a", "blockquote", "br", "code", "del", "em", "h1", "h2", "h3", "h4",
    "h5", "h6", "hr", "img", "li", "ol", "p", "pre", "s", "strong",
    "table", "tbody", "td", "th", "thead", "tr", "ul",
}


def _valid_announcement(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    content = data.get("content", "")
    return (
        type(data.get("enabled", False)) is bool
        and isinstance(content, str) and len(content) <= config.MAX_ANNOUNCEMENT_TEXT_LENGTH
    )


def load_announcement_config() -> Dict[str, Any]:
    global announcement_config_cache
    if announcement_config_cache is not None:
        return dict(announcement_config_cache)

    try:
        saved = read_json(config.ANNOUNCEMENT_CONFIG_FILE, _valid_announcement) or {}
    except OSError as exc:
        logger.exception("讀取系統公告設定失敗")
        raise RuntimeError("讀取系統公告設定失敗") from exc
    announcement_config_cache = {
        key: saved.get(key, default) for key, default in config.ANNOUNCEMENT_CONFIG_DEFAULTS.items()
    }
    return dict(announcement_config_cache)


def save_announcement_config(data: Dict[str, Any]) -> None:
    global announcement_config_cache
    atomic_write_json(config.ANNOUNCEMENT_CONFIG_FILE, data)
    announcement_config_cache = dict(data)


def _announcement_allowed_attribute(tag: str, name: str, value: str) -> bool:
    if tag == "a":
        return name in {"href", "title"}
    if tag == "img":
        if name in {"alt", "title"}:
            return True
        if name == "src":
            parsed = urlsplit(value)
            return (
                value.startswith("/")
                and not value.startswith("//")
                and "\\" not in value
                and not parsed.scheme
                and not parsed.netloc
            )
    return False


def render_announcement_markdown(content: str) -> str:
    rendered = _announcement_markdown.render(content)
    return bleach.clean(
        rendered,
        tags=_ANNOUNCEMENT_HTML_TAGS,
        attributes=_announcement_allowed_attribute,
        protocols={"http", "https", "mailto"},
        strip=True,
        strip_comments=True,
    )


# ── 自拍活動設定與模板中繼資料（write-through 記憶體快取）────
selfie_config_cache: Optional[Dict[str, Any]] = None


def load_selfie_config() -> Dict[str, Any]:
    global selfie_config_cache
    if selfie_config_cache is None:
        selfie_config_cache = _load_saved(config.SELFIE_CONFIG_FILE, config.SELFIE_CONFIG_DEFAULTS)
    return dict(selfie_config_cache)


def save_selfie_config(data: Dict[str, Any]) -> None:
    global selfie_config_cache
    atomic_write_json(config.SELFIE_CONFIG_FILE, data)
    selfie_config_cache = dict(data)


def load_index_text() -> Dict[str, Any]:
    result = _load_saved(config.INDEX_TEXT_FILE, config.INDEX_TEXT_DEFAULTS)
    try:
        fonts = load_fonts_meta()
    except OSError as exc:
        logger.error("字型清單無法讀取，暫時使用預設字型: %s", exc)
        fonts = []

    font = result.get("font", config.INDEX_TEXT_DEFAULTS["font"])
    if font in config.GOOGLE_FONTS:
        result["font_source"] = "google"
    else:
        font_info = next((f for f in fonts if f["family"] == font), None)
        if font_info:
            result["font_source"] = "custom"
            result["font_file"]   = f"{config.STATIC_FONTS_ROUTE}/{font_info['filename']}"
            result["font_format"] = font_info["format"]
        else:
            result["font"] = config.INDEX_TEXT_DEFAULTS["font"]
            result["font_source"] = "google"

    if result.get("snow_effect") not in config.SNOW_EFFECT_MODES:
        result["snow_effect"] = config.INDEX_TEXT_DEFAULTS["snow_effect"]
    return result


def save_index_text(data: Dict[str, str]) -> None:
    atomic_write_json(config.INDEX_TEXT_FILE, data)
