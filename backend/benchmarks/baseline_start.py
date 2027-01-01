"""由 bench_pickup.py 執行：在基準版本（Phase 3 開始之前）的程式裡，重複服務啟動時和取件有關的步驟。

每讀到一行就啟動一次，印出花了幾毫秒。基準版本需要的 bleach 已經不再安裝，啟動步驟用不到它，所以用空的模組代替。
"""

import logging
import os
import sys
import time
import types
from pathlib import Path

sys.dont_write_bytecode = True
sys.modules["bleach"] = types.ModuleType("bleach")
sys.path.insert(0, sys.argv[1])
logging.disable(logging.ERROR)

# 也可能被直接執行：不在驗收工具建立的工作資料夾裡時，不能碰到服務的資料
from app import config  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import acceptance  # noqa: E402

try:
    _root = acceptance.require_own_work(config.STORAGE_DIR.parent, "bench", fresh=False)
    if not Path(os.path.realpath(config.MFA_SECRETS_DIR)).is_relative_to(_root):
        raise acceptance.UnsafePathError("資料夾沒有隔離")
except acceptance.AcceptanceError as _error:
    print(_error, file=sys.stderr)
    sys.exit(acceptance.UNSAFE)

from app import request_security  # noqa: E402, F401  其他模組要先照這個順序載入
from app import master_key, photo_library, pickup_codes  # noqa: E402

for _line in sys.stdin:
    pickup_codes.code_by_file.clear()
    pickup_codes.code_to_file.clear()
    start = time.perf_counter()
    master_key.prepare()
    pickup_codes.load_photo_codes()
    photo_library.take_in_existing()
    spent = (time.perf_counter() - start) * 1000
    if not pickup_codes.code_to_file:
        sys.exit("基準版本沒有讀到取件碼")
    print(spent, flush=True)
