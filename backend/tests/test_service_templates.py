"""正式服務範本的停止時間：服務等待連線有上限，監督器等得更久。實際停止由 CI 的 Windows service stop 驗證。"""

import re
from pathlib import Path

DEPLOY = Path(__file__).resolve().parents[2] / "deploy"


def _one(pattern: str, name: str) -> int:
    found, = re.findall(pattern, (DEPLOY / name).read_text(encoding="utf-8"), re.M)
    return int(found)


def test_supervisors_wait_longer_than_the_service():
    linux = _one(r"^ExecStart=.* --timeout-graceful-shutdown (\d+)$", "photobooth.service")
    windows = _one(r"^& \$python -m uvicorn .* --timeout-graceful-shutdown (\d+)\r?$", "start-service.ps1")
    assert linux == windows > 0  # 0 或沒有設定代表不等或一直等
    rest = 15  # 連線結束之後，保存、關閉通道與背景工作的時間
    assert _one(r"^TimeoutStopSec=(\d+)$", "photobooth.service") >= linux + rest
    assert _one(r"nssm set \S+ AppStopMethodConsole (\d+)", "README.md") >= (windows + rest) * 1000
