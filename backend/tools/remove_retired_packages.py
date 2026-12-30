"""移除舊版用過、現在不需要的套件；更新套件（pip install）之後執行，沒有殘留時什麼都不做。

pip install 只會安裝與更新，不會移除鎖檔裡已經拿掉的套件，原地升級的主機會一直留著它們。
只移除 RETIRED 列出的，其他自行安裝的套件不動。移除不了或仍然載入得到時以狀態碼 1 結束。
"""

import importlib
import importlib.util
import re
import subprocess
import sys
from importlib import metadata
from typing import List

RETIRED = ("bleach", "webencodings")  # 2026-12-30 改用 nh3；webencodings 只有 bleach 使用


def installed() -> List[str]:
    importlib.invalidate_caches()
    names = {(dist.metadata["Name"] or "").lower() for dist in metadata.distributions()}
    return [name for name in RETIRED if name in names or importlib.util.find_spec(name)]


def needed_by_others(name: str) -> List[str]:
    """自行安裝的其他套件需要它時不移除，以免弄壞別的程式。"""
    return sorted({
        dist.metadata["Name"] for dist in metadata.distributions()
        if (dist.metadata["Name"] or "").lower() not in RETIRED
        for requirement in dist.requires or []
        if "extra ==" not in requirement and re.split(r"[^A-Za-z0-9._-]", requirement, maxsplit=1)[0].lower() == name
    })


def main() -> int:
    kept = {name: users for name in installed() if (users := needed_by_others(name))}
    if remove := [name for name in installed() if name not in kept]:
        subprocess.run([sys.executable, "-m", "pip", "uninstall", "--yes", *remove], check=False)
    left = [name for name in installed() if name not in kept]
    for name, users in kept.items():
        print(f"Kept {name}: still needed by {', '.join(users)}")
    if left:
        print(f"[ERROR] Could not remove: {', '.join(left)}", file=sys.stderr)
        return 1
    print("No retired packages left." if not kept else "Other retired packages are removed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
