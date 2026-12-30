"""檢查鎖定的套件有沒有已公開的漏洞；有需要處理的漏洞時以狀態碼 1 結束。

用法（在 backend/ 下，需先安裝 pip-audit）：python tools/audit_dependencies.py
- Python：以 pip-audit 比對正式與測試用的鎖檔
- 網頁：templates/vendor/ 的 JS，依檔名的版本查 npm 公告
"""

import json
import re
import subprocess
import sys
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, List, NamedTuple, Optional, Tuple

BACKEND = Path(__file__).resolve().parents[1]
LOCK_FILES = ("requirements.lock.txt", "requirements-e2e.lock.txt")  # 後者包含所有測試依賴
NPM_ADVISORIES_URL = "https://registry.npmjs.org/-/npm/v1/security/advisories/bulk"
PYPI_URL = "https://pypi.org/pypi/{}/json"
VENDOR_NAME = re.compile(r"^(?P<name>[a-z0-9-]+?)-(?P<version>\d+\.\d+\.\d+)(?:\.min)?\.js$")

# 確認過不影響本服務、而且還沒有修正版的漏洞。一旦有修正版就會重新變成失敗，提醒升級。
ACCEPTED_UNTIL_FIXED: Dict[str, str] = {
    "CVE-2026-137940": "Pillow 的 ImageMath；本服務沒有使用",
}
MAX_EXCEPTION_DAYS = 30
NOTICE_DAYS, URGENT_DAYS = 7, 3  # 剩下這些天數以內，GitHub 的檢查頁會顯示提醒


class LimitedException(NamedTuple):
    """有期限的例外：公告、套件、版本與使用方式都要完全相同，任何一項不同、到期或資料有問題就重新擋下。"""

    advisory: str
    package: str
    version: str
    reason: str
    owner: str             # 核准的人
    created: datetime      # 核准生效的時間（UTC）
    expires: datetime      # 這一刻起失效（UTC），最多在 created 之後 MAX_EXCEPTION_DAYS 天
    uses: Tuple[str, ...]  # 核准時程式使用這個套件的地方，由 bleach_uses.py 讀語法樹取得


# 時間寫死在這裡，重新執行 CI 或重新提交都不會延長。展延要專案擁有者重新核准。
LIMITED_EXCEPTIONS: Tuple[LimitedException, ...] = (
    LimitedException(
        "GHSA-g75f-g53v-794x", "bleach", "6.4.0",
        "只影響 linkify(parse_email=True)，本專案只用 bleach.clean() 清理系統公告；只適用開發與 hardening 整合期間，不代表核准正式部署",
        "Fredericcc",
        datetime(2026, 12, 30, 5, 22, 59, tzinfo=timezone.utc), datetime(2027, 1, 29, 5, 22, 59, tzinfo=timezone.utc),
        ("app/site_settings.py: bleach.clean", "app/site_settings.py: import bleach"),
    ),
)


def current_uses() -> List[str]:
    sys.path.insert(0, str(Path(__file__).parent))
    import bleach_uses
    return bleach_uses.project_uses()


def latest_version(package: str) -> str:
    """PyPI 上最新的正式版本。公告若只寫「受影響到哪一版」，出了修正版 pip-audit 也不會列出來，所以另外查。"""
    with urllib.request.urlopen(PYPI_URL.format(package), timeout=30) as response:
        return json.load(response)["info"]["version"]


def refusal(
    item: LimitedException, version: str, fixes: List[str], now: datetime,
    uses: Callable[[], List[str]], latest: Callable[[str], str],
) -> Optional[str]:
    """例外不能用的原因；None 是可以用。無法確認的一律不能用。"""
    try:
        if not (item.reason.strip() and item.owner.strip() and item.uses):
            return "例外沒有寫理由、負責人或使用範圍"
        if any(moment.utcoffset() != timedelta(0) for moment in (item.created, item.expires)):
            return "例外的時間必須是 UTC"
        if not timedelta(0) < item.expires - item.created <= timedelta(days=MAX_EXCEPTION_DAYS):
            return f"例外的期限不正確，最長 {MAX_EXCEPTION_DAYS} 天"
        if now < item.created:
            return f"例外從 {item.created:%Y-%m-%d %H:%M:%S} UTC 才開始"
        if now >= item.expires:
            return f"例外已在 {item.expires:%Y-%m-%d %H:%M:%S} UTC 到期，要替換套件或由專案擁有者重新核准"
        if version != item.version:
            return f"例外只適用 {item.package} {item.version}"
        if fixes:
            return "已經有修正版，請更新並移除例外"
        if tuple(uses()) != item.uses:
            return "套件的使用方式和核准時不同，要重新評估"
        if (newest := latest(item.package)) != item.version:
            return f"PyPI 已有 {newest}，請確認是否為修正版並更新"
    except Exception as error:  # 設定損壞、無法檢查使用方式或查不到版本時，不能當成有核准
        return f"無法確認例外是否有效（{type(error).__name__}）"
    return None


def describe(item: LimitedException, now: datetime) -> str:
    """例外的完整紀錄；快到期時多一行 GitHub 會顯示在檢查頁的提醒。"""
    left = item.expires - now
    remaining = f"{left.days} 天 {left.seconds // 3600} 小時 {left.seconds % 3600 // 60} 分"
    lines = [
        "有漏洞，依核准的限時例外暫時放行：",
        f"  公告編號：{item.advisory}",
        f"  套件名稱：{item.package}",
        f"  套件版本：{item.version}",
        f"  例外理由：{item.reason}",
        f"  負責人：{item.owner}",
        f"  建立時間：{item.created:%Y-%m-%d %H:%M:%S} UTC",
        f"  到期時間：{item.expires:%Y-%m-%d %H:%M:%S} UTC",
        f"  剩餘期限：{remaining}",
    ]
    subject = f"{item.package} {item.version} 的漏洞例外（{item.advisory}）"
    if left <= timedelta(days=URGENT_DAYS):
        lines.append(f"::warning title=漏洞例外即將到期::{subject}只剩 {remaining}，"
                     f"{item.expires:%Y-%m-%d %H:%M:%S} UTC 起這項檢查會失敗，請立即替換套件")
    elif left <= timedelta(days=NOTICE_DAYS):
        lines.append(f"::warning title=漏洞例外將在 {NOTICE_DAYS} 天內到期::{subject}剩 {remaining}，請安排替換套件")
    return "\n".join(lines)


def python_problems(
    report: dict, now: Optional[datetime] = None, uses: Callable[[], List[str]] = current_uses,
    latest: Callable[[str], str] = latest_version, accepted: Optional[Dict[str, str]] = None,
) -> List[str]:
    """需要處理的漏洞；符合例外的不在裡面，另外記到 accepted（漏洞 → 說明）。"""
    now = now or datetime.now(timezone.utc)
    accepted = {} if accepted is None else accepted
    problems = []
    for package in report["dependencies"]:
        for vuln in package.get("vulns", []):
            fixes = vuln.get("fix_versions") or []
            ids = {vuln["id"], *vuln.get("aliases", [])}
            reason = next((ACCEPTED_UNTIL_FIXED[i] for i in ids if i in ACCEPTED_UNTIL_FIXED), None)
            line = f"{package['name']} {package['version']}: {vuln['id']}（修正版：{', '.join(fixes) or '尚無'}）"
            limited = next((item for item in LIMITED_EXCEPTIONS if isinstance(item, LimitedException)
                            and (item.advisory, item.package) == (vuln["id"], package["name"])), None)
            if reason and not fixes:
                accepted[line] = f"略過 {line} — {reason}"
            elif limited is None:
                problems.append(line)
            elif refused := refusal(limited, package["version"], fixes, now, uses, latest):
                problems.append(f"{line} — {refused}")
            else:
                accepted[line] = describe(limited, now)
    return problems


def audit_python(lock_file: str, accepted: Optional[Dict[str, str]] = None) -> List[str]:
    result = subprocess.run(
        [sys.executable, "-m", "pip_audit", "--require-hashes", "--disable-pip", "--progress-spinner", "off",
         "--format", "json", "-r", str(BACKEND / lock_file)],
        capture_output=True, text=True, encoding="utf-8",
    )
    # 有漏洞時 pip-audit 也以 1 結束，所以以能否解析輸出判斷是否真的檢查過
    try:
        report = json.loads(result.stdout)
        unchecked = [item["name"] for item in report["dependencies"] if "skip_reason" in item]
        if result.returncode not in (0, 1) or not report["dependencies"] or unchecked:
            raise ValueError(f"沒有檢查到所有套件：{unchecked}")
        return python_problems(report, accepted=accepted)
    except (ValueError, KeyError, TypeError, AttributeError):
        raise SystemExit(f"pip-audit 沒有完成 {lock_file} 的檢查：\n{result.stderr}")


def vendored_packages() -> Dict[str, List[str]]:
    packages: Dict[str, List[str]] = {}
    for path in sorted((BACKEND / "app" / "templates" / "vendor").glob("*.js")):
        match = VENDOR_NAME.match(path.name)
        if not match:
            raise SystemExit(f"{path.name} 的檔名必須是「套件名稱-版本.js」，才能查漏洞公告")
        packages.setdefault(match["name"], []).append(match["version"])
    return packages


def audit_vendored_js() -> List[str]:
    packages = vendored_packages()
    request = urllib.request.Request(
        NPM_ADVISORIES_URL, data=json.dumps(packages).encode(), headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=30) as response:
        advisories = json.load(response)
    return [
        f"{name} {', '.join(packages[name])}: {item['title']}（受影響版本 {item['vulnerable_versions']}）{item['url']}"
        for name, items in advisories.items() for item in items
    ]


def main() -> int:
    accepted: Dict[str, str] = {}
    problems = audit_vendored_js()
    for lock_file in LOCK_FILES:
        problems += audit_python(lock_file, accepted)
    problems = list(dict.fromkeys(problems))
    print("\n".join([*accepted.values(), *(f"需要處理：{problem}" for problem in problems)]))
    if problems:
        print(f"共 {len(problems)} 項漏洞需要處理")
    elif accepted:
        print(f"發現 {len(accepted)} 項漏洞，都符合已登記的例外；這不是零漏洞")
    else:
        print("沒有發現漏洞")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
