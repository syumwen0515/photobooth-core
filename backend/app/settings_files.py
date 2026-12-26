"""設定檔檢查：啟動與還原後讀一次所有設定檔，內容損壞的由 persistence 記錄，總覽才能立即提醒。"""

import logging

from app import connection_settings, photo_stats, site_settings, template_store

logger = logging.getLogger(__name__)

_LOADERS = (
    site_settings.load_fonts_meta, site_settings.load_gallery_config, site_settings.load_gallery_hidden,
    site_settings.load_announcement_config, site_settings.load_selfie_config, site_settings.load_index_text,
    template_store.load_templates, connection_settings.ngrok_has_stored,
    connection_settings.read_cloudflare_config, connection_settings.load_line_config, photo_stats.init,
)


def check() -> None:
    for load in _LOADERS:
        try:
            load()
        except Exception as exc:  # noqa: BLE001 — 使用該設定的頁面會各自回報，這裡不擋啟動
            logger.error("設定檔檢查失敗: %s", exc)
