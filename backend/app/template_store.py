"""自拍模板的中繼資料與檔案位置。"""

import json
import logging
import re
from pathlib import Path
from typing import Any, Dict, List, Optional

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


def is_visible(tpl: Dict[str, Any]) -> bool:
    """客人能不能選這個模板：有相片框，而且後台沒有關閉顯示。舊資料沒有 visible 欄位，視為顯示。"""
    return bool(tpl["slots"]) and tpl.get("visible", True)


def reorder_templates(template_ids: List[str]) -> None:
    """依 template_ids 重新排列。順序就是資料檔裡的先後，客人看到的也是這個順序。"""
    current = load_templates()
    if sorted(template_ids) != sorted(current):
        raise HTTPException(status_code=409, detail="模板清單已經改變，請重新整理後再調整順序")
    save_templates({template_id: current[template_id] for template_id in template_ids})


def template_path(template_id: str) -> Path:
    path = (config.TEMPLATES_DIR / f"{template_id}.png").resolve()
    path.relative_to(config.TEMPLATES_DIR.resolve())
    return path
