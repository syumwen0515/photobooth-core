"""移除舊版用過、現在不需要的套件；更新套件（pip install）之後與每次啟動時執行，沒有殘留時什麼都不做。

pip install 只會安裝與更新，不會移除鎖檔裡已經拿掉的套件，原地升級的主機會一直留著它們。
只移除 RETIRED 列出的，其他自行安裝的套件不動。REQUIRED 的套件還在時以狀態碼 1 結束，不當成升級完成。
"""

import importlib
import importlib.util
import re
import subprocess
import sys
from importlib import metadata
from typing import Dict, List

RETIRED = ("bleach", "webencodings")  # 2026-12-30 改用 nh3；webencodings 只有 bleach 使用
REQUIRED = {"bleach"}  # 停止維護，一定要移除；其他的若自行安裝的套件還需要，可以留著


def installed() -> List[str]:
    importlib.invalidate_caches()
    names = {(dist.metadata["Name"] or "").lower() for dist in metadata.distributions()}
    return [name for name in RETIRED if name in names or importlib.util.find_spec(name)]


def still_needed(names: List[str]) -> Dict[str, List[str]]:
    """會留下來的套件還需要哪些；留下的套件自己需要的也要一起留。選用的依賴看不出有沒有啟用，一律當成需要。"""
    kept: Dict[str, List[str]] = {}
    while True:
        users: Dict[str, List[str]] = {}
        for dist in metadata.distributions():
            owner = (dist.metadata["Name"] or "").lower()
            if owner in names and owner not in kept:
                continue
            for requirement in dist.requires or []:
                name = re.split(r"[^A-Za-z0-9._-]", requirement, maxsplit=1)[0].lower()
                if name in names:
                    users.setdefault(name, []).append(owner)
        if users.keys() == kept.keys():
            return users
        kept = users


def main() -> int:
    names = installed()
    kept = still_needed(names)
    if remove := [name for name in names if name not in kept]:
        subprocess.run([sys.executable, "-m", "pip", "uninstall", "--yes", *remove], check=False)
    for name, users in kept.items():
        print(f"Kept {name}: still needed by {', '.join(sorted(set(users)))}")
    if left := [name for name in installed() if name not in kept or name in REQUIRED]:
        hint = ("Uninstall the packages listed after 'still needed by', then try again." if REQUIRED & kept.keys()
                else "Stop the service, check the pip message above (files in use, permissions), then try again.")
        print(f"[ERROR] Still installed: {', '.join(left)}. {hint}", file=sys.stderr)
        return 1
    print("Done: bleach is not installed.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
