"""還原備份的檔案選擇器：iPhone/iPad 不認得 .pbbak/.pbkey，accept 寫自訂副檔名會讓檔案變灰無法點選。"""
import re
from pathlib import Path

from app.backup_crypto import MAGIC
from app.backup_keys import KEY_FILE_FORMAT
from app.config import TEMPLATE_DIR

ADMIN_HTML = (Path(TEMPLATE_DIR) / "admin.html").read_text(encoding="utf-8")


def test_restore_file_inputs_do_not_filter_by_extension():
    for input_id in ("restoreFile", "restoreKeyFile", "restoreRetryKeyFile"):
        tag = re.search(rf'<input[^>]*id="{input_id}"[^>]*>', ADMIN_HTML)
        assert tag, input_id
        assert "accept=" not in tag.group(0), input_id


def test_client_precheck_matches_server_formats():
    # 前端預先檢查用的常數必須與伺服器一致，否則正確的檔案會被前端擋下
    assert f"'{MAGIC.decode('ascii')}'" in ADMIN_HTML
    assert f"'{KEY_FILE_FORMAT}'" in ADMIN_HTML
