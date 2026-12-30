"""執行後端測試，並分別寫出 pytest 與這個步驟的結束代碼。

RISK-19：Windows 偶爾在所有測試通過之後回傳 1，沒有任何說明。這裡把每一層的結果寫進紀錄，才能分辨是
pytest、測試程序結束時，還是外層的 PowerShell 造成的。結束代碼照原樣傳回，不忽略任何失敗。
"""

import subprocess
import sys

code = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests"]).returncode
print(f"pytest process ended with exit code {code}", flush=True)
sys.exit(code)
