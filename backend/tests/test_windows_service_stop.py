"""Windows 服務停止驗證的判斷（.github/scripts/windows_service_stop.py）。實際的服務只在 Windows service stop 流程執行。"""

import importlib.util
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "windows_service_stop", Path(__file__).resolve().parents[2] / ".github" / "scripts" / "windows_service_stop.py")
check = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check)

DONE = "INFO:     Application shutdown complete.\nINFO:     Finished server process [1]\n"


@pytest.mark.parametrize("exited, code, log, result", [
    (True, 0, DONE, check.NORMAL),
    (False, None, DONE, check.TIMED_OUT),
    (True, 0, "INFO:     Shutting down\n", check.FORCED),  # 強制結束時代碼也可能是 0
    (True, 0, "INFO:     Application shutdown complete.\n", check.FORCED),
    (True, 1, "", check.FORCED),
    (True, 0xC000013A, "", check.FORCED),
    (True, 0xC000013A, DONE, check.FORCED),  # 停止流程走完，但程序結束之前就等不及了
    (True, 0xC0000005, DONE, check.CRASHED),  # 紀錄完整也不能忽略非零代碼
    (True, 1, DONE, check.CRASHED),
])
def test_only_a_finished_stop_counts_as_normal(exited, code, log, result):
    assert check.classify(exited, code, log) == result
