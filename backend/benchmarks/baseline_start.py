"""由 bench_pickup.py 執行：在基準版本（Phase 3 開始之前）的程式裡，重複服務啟動時和取件有關的步驟。

每讀到一行就啟動一次，印出花了幾毫秒。基準版本需要的 bleach 已經不再安裝，啟動步驟用不到它，所以用空的模組代替。
"""

import logging
import sys
import time
import types

sys.dont_write_bytecode = True
sys.modules["bleach"] = types.ModuleType("bleach")
sys.path.insert(0, sys.argv[1])
logging.disable(logging.ERROR)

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
