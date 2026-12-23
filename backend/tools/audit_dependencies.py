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
from pathlib import Path
from typing import Dict, List

BACKEND = Path(__file__).resolve().parents[1]
LOCK_FILES = ("requirements.lock.txt", "requirements-e2e.lock.txt")  # 後者包含所有測試依賴
NPM_ADVISORIES_URL = "https://registry.npmjs.org/-/npm/v1/security/advisories/bulk"
VENDOR_NAME = re.compile(r"^(?P<name>[a-z0-9-]+?)-(?P<version>\d+\.\d+\.\d+)(?:\.min)?\.js$")

# 確認過不影響本服務、而且還沒有修正版的漏洞。一旦有修正版就會重新變成失敗，提醒升級。
ACCEPTED_UNTIL_FIXED: Dict[str, str] = {
    "CVE-2026-137940": "Pillow 的 ImageMath；本服務沒有使用",
}


def python_problems(report: dict) -> List[str]:
    problems = []
    for package in report["dependencies"]:
        for vuln in package.get("vulns", []):
            fixes = vuln.get("fix_versions") or []
            ids = {vuln["id"], *vuln.get("aliases", [])}
            reason = next((ACCEPTED_UNTIL_FIXED[i] for i in ids if i in ACCEPTED_UNTIL_FIXED), None)
            line = f"{package['name']} {package['version']}: {vuln['id']}（修正版：{', '.join(fixes) or '尚無'}）"
            if reason and not fixes:
                print(f"略過 {line} — {reason}")
            else:
                problems.append(line)
    return problems


def audit_python(lock_file: str) -> List[str]:
    result = subprocess.run(
        [sys.executable, "-m", "pip_audit", "--require-hashes", "--disable-pip", "--progress-spinner", "off",
         "--format", "json", "-r", str(BACKEND / lock_file)],
        capture_output=True, text=True, encoding="utf-8",
    )
    # 有漏洞時 pip-audit 也以 1 結束，所以以能否解析輸出判斷是否真的檢查過
    try:
        return python_problems(json.loads(result.stdout))
    except (ValueError, KeyError):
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
    problems = audit_vendored_js()
    for lock_file in LOCK_FILES:
        problems += audit_python(lock_file)
    for problem in dict.fromkeys(problems):
        print(f"需要處理：{problem}")
    print("沒有需要處理的漏洞" if not problems else f"共 {len(set(problems))} 項")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
