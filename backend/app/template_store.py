"""自拍模板的中繼資料與檔案位置。"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, Optional

from fastapi import HTTPException

from app import config
from app.persistence import atomic_write_json

logger = logging.getLogger(__name__)

templates_cache: Optional[Dict[str, Dict[str, Any]]] = None
_TEMPLATE_ID_RE = re.compile(rf"^{re.escape(config.TEMPLATE_ID_PREFIX)}[0-9a-f]{{12}}$")


def clear_cache() -> None:
    """模板中繼資料被還原或重置後呼叫，下次讀取時重新載入。"""
    global templates_cache
    templates_cache = None


def load_templates() -> Dict[str, Dict[str, Any]]:
    global templates_cache
    if templates_cache is None:
        loaded: Dict[str, Dict[str, Any]] = {}
        if config.TEMPLATES_META_FILE.exists():
            try:
                loaded = json.loads(config.TEMPLATES_META_FILE.read_text(encoding="utf-8"))
            except Exception as e:
                logger.warning(f"⚠️ 模板資料讀取失敗: {e}")
        templates_cache = loaded
    return templates_cache


def save_templates(data: Dict[str, Dict[str, Any]]) -> None:
    global templates_cache
    atomic_write_json(config.TEMPLATES_META_FILE, data)
    templates_cache = data


def get_template_or_404(template_id: str) -> Dict[str, Any]:
    tpl = load_templates().get(template_id) if _TEMPLATE_ID_RE.match(template_id) else None
    if tpl is None:
        raise HTTPException(status_code=404, detail="找不到模板")
    return tpl


def template_path(template_id: str) -> Path:
    path = (config.TEMPLATES_DIR / f"{template_id}.png").resolve()
    path.relative_to(config.TEMPLATES_DIR.resolve())
    return path
