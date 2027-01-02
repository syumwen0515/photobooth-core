"""檢查鎖定的套件有沒有已公開的漏洞；有需要處理的漏洞時以狀態碼 1 結束。

用法（在 backend/ 下）：
- python tools/audit_dependencies.py（需先安裝 pip-audit）
  Python：以 pip-audit 比對正式與測試用的鎖檔；網頁：templates/vendor/ 的 JS，依檔名的版本查 npm 公告
- python tools/audit_dependencies.py --rust
  nh3 裡面編譯進去的 Rust 套件：pip-audit 看不到，所以另外比對 RustSec 公告；例外登記在 RUST_EXCEPTIONS
"""

import ast
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import tokenize
import tomllib
import urllib.request
import zipfile
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Dict, Iterable, List, NamedTuple, Optional, Set, Tuple

BACKEND = Path(__file__).resolve().parents[1]
LOCK_FILES = ("requirements.lock.txt", "requirements-e2e.lock.txt")  # 後者包含所有測試依賴
NPM_ADVISORIES_URL = "https://registry.npmjs.org/-/npm/v1/security/advisories/bulk"
PYPI_URL = "https://pypi.org/pypi/{}/json"
RUSTSEC_URL = "https://codeload.github.com/rustsec/advisory-db/tar.gz/refs/heads/main"  # rustsec.org 的資料來源
RUST_PACKAGES = {"nh3": "ammonia"}  # Python 套件 → 元件清單裡一定要有的 Rust 套件
RUST_PLATFORMS = ("win_amd64", "manylinux_2_17_x86_64")  # 支援的主機：Windows x64、Linux x86_64
VENDOR_NAME = re.compile(r"^(?P<name>[a-z0-9-]+?)-(?P<version>\d+\.\d+\.\d+)(?:\.min)?\.js$")

# 確認過不影響本服務、而且還沒有修正版的漏洞。一旦有修正版就會重新變成失敗，提醒升級。
ACCEPTED_UNTIL_FIXED: Dict[Tuple[str, str], str] = {  # （套件, 公告）；只適用這個套件
    ("pillow", "CVE-2026-137940"): "Pillow 的 ImageMath；本服務沒有使用",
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
    uses: Tuple[str, ...]  # 核准時程式使用這個套件的地方，由 package_uses.py 讀語法樹取得


# Python 套件目前沒有例外。新增或展延都要專案擁有者核准；時間要寫死，重新執行 CI 或重新提交都不會延長。
LIMITED_EXCEPTIONS: Tuple[LimitedException, ...] = ()


class RustException(NamedTuple):
    """編譯進 Python 套件的 Rust 套件的限時例外。下列各項都要和核准時相同，任何一項不同或無法確認就重新擋下。"""

    advisory: str
    package: str                 # 上層 Python 套件；其他套件含有相同的 Rust 套件時不適用
    version: str
    crate: str                   # 底層 Rust 套件
    crate_version: str
    advisory_sha256: str         # 公告全文；內容改變時要重新判斷是否受影響
    platforms: Tuple[str, ...]
    components_sha256: str       # 各平台安裝檔的雜湊與完整的 Rust 元件清單
    uses: Tuple[str, ...]
    policy_sha256: str           # 公告清理的程式與規則（POLICY_NAMES）
    forbidden_tags: Tuple[str, ...]  # 這些標籤一旦允許，公告的漏洞就可能成立
    reason: str
    owner: str
    created: datetime
    expires: datetime


_RUST_APPROVAL = {  # 專案擁有者 2026-12-30 核准；只限開發、測試與 hardening 整合，不包含正式部署。不得自行展延
    "package": "nh3",
    "version": "0.3.8",
    "platforms": ("win_amd64", "manylinux_2_17_x86_64"),
    "components_sha256": "90fe16370cf48eaf4451b2754f22e5b8022959b73af0925be35c329c0ab6024b",
    "uses": ("app/site_settings.py: import nh3", "app/site_settings.py: nh3.Cleaner"),
    "policy_sha256": "78848f8b1d5dfba2b42b01891c2b012f4c8a68b2aee10e4f39e0602d99f33306",
    "owner": "Fredericcc",
    "created": datetime(2026, 12, 30, 21, 45, 33, tzinfo=timezone.utc),
    "expires": datetime(2027, 1, 29, 21, 45, 33, tzinfo=timezone.utc),
}
RUST_EXCEPTIONS: Tuple[RustException, ...] = (
    RustException(
        advisory="RUSTSEC-2026-0716", crate="ammonia", crate_version="4.2.5",
        advisory_sha256="9822d1d7098291ebfc5f71ca82789018dd3ee6a19b5db5f7a466d1e6e35abc0d",
        forbidden_tags=("math", "set"), reason="公告清理的白名單不允許 math、set 標籤與 set 的 href", **_RUST_APPROVAL,
    ),
    RustException(
        advisory="RUSTSEC-2026-0592", crate="url", crate_version="2.5.8",
        advisory_sha256="4a0c241ab8d2cf1125d7666a241d26191381e21ba20e4903cbf01520e762a393",
        forbidden_tags=(), reason="公告清理的執行路徑（nh3 0.3.8 與 ammonia 4.2.5 的原始碼）沒有呼叫 Url::origin()", **_RUST_APPROVAL,
    ),
    # 專案擁有者 2027-01-01 17:21:50 UTC 另外核准；到期時間和上面兩項相同，適用範圍也相同
    RustException(
        advisory="RUSTSEC-2026-0756", crate="ammonia", crate_version="4.2.5",
        advisory_sha256="21fc311f949d4ec5b4e663f8c11029ed2955053e395e84ec76c6742aaad013a6",
        forbidden_tags=(), reason="公告清理允許的 CSS 屬性是空的，不會解析屬性值；ammonia 4.2.5 也沒有遞迴解析巢狀內容",
        **{**_RUST_APPROVAL, "created": datetime(2027, 1, 1, 17, 21, 50, tzinfo=timezone.utc)},
    ),
)
POLICY_FILE = BACKEND / "app" / "site_settings.py"
POLICY_NAMES = (
    "_announcement_markdown", "_URL_SCHEMES", "_URL_IGNORED", "_URL_SCHEME", "_announcement_url_allowed", "_announcement_attribute",
    "_ANNOUNCEMENT_POLICY", "_announcement_cleaner", "render_announcement_markdown",
)


def current_uses(package: str) -> List[str]:
    sys.path.insert(0, str(Path(__file__).parent))
    import package_uses
    return package_uses.project_uses(package)


def latest_version(package: str) -> str:
    """PyPI 上最新的正式版本。公告若只寫「受影響到哪一版」，出了修正版 pip-audit 也不會列出來，所以另外查。"""
    with urllib.request.urlopen(PYPI_URL.format(package), timeout=30) as response:
        return json.load(response)["info"]["version"]


def current_policy() -> Tuple[str, Set[str]]:
    """公告清理的程式與規則（雜湊，不含註解與排版），以及目前允許的標籤。任何一段找不到或重複就失敗。"""
    source = POLICY_FILE.read_text(encoding="utf-8")
    found: Dict[str, List[ast.stmt]] = {}
    for node in ast.parse(source).body:
        targets = node.targets if isinstance(node, ast.Assign) else [node.target] if isinstance(node, ast.AnnAssign) else [node]
        for name in {getattr(target, "id", getattr(target, "name", None)) for target in targets} & set(POLICY_NAMES):
            found.setdefault(name, []).append(node)
    parts = {}
    for name in POLICY_NAMES:
        [node] = found[name]
        text = ast.get_source_segment(source, node)
        tokens = tokenize.generate_tokens(io.StringIO(text).readline)
        skipped = {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT, tokenize.ENDMARKER}
        parts[name] = [token.string for token in tokens if token.type not in skipped]
    policy = {key.value: value for key, value in zip(found["_ANNOUNCEMENT_POLICY"][0].value.keys, found["_ANNOUNCEMENT_POLICY"][0].value.values)}
    return _digest(parts), set(ast.literal_eval(policy["tags"]))


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def period_refusal(item: "LimitedException | RustException", now: datetime) -> Optional[str]:
    """兩種例外共用的期限規則；最後一刻也不放行。"""
    if any(moment.utcoffset() != timedelta(0) for moment in (item.created, item.expires)):
        return "例外的時間必須是 UTC"
    if not timedelta(0) < item.expires - item.created <= timedelta(days=MAX_EXCEPTION_DAYS):
        return f"例外的期限不正確，最長 {MAX_EXCEPTION_DAYS} 天"
    if now < item.created:
        return f"例外從 {item.created:%Y-%m-%d %H:%M:%S} UTC 才開始"
    if now >= item.expires:
        return f"例外已在 {item.expires:%Y-%m-%d %H:%M:%S} UTC 到期，要替換套件或由專案擁有者重新核准"
    return None


def refusal(
    item: LimitedException, version: str, fixes: List[str], now: datetime,
    uses: Callable[[str], List[str]], latest: Callable[[str], str],
) -> Optional[str]:
    """例外不能用的原因；None 是可以用。無法確認的一律不能用。"""
    try:
        if not (item.reason.strip() and item.owner.strip() and item.uses):
            return "例外沒有寫理由、負責人或使用範圍"
        if refused := period_refusal(item, now):
            return refused
        if version != item.version:
            return f"例外只適用 {item.package} {item.version}"
        if fixes:
            return "已經有修正版，請更新並移除例外"
        if tuple(uses(item.package)) != item.uses:
            return "套件的使用方式和核准時不同，要重新評估"
        if (newest := latest(item.package)) != item.version:
            return f"PyPI 已有 {newest}，請確認是否為修正版並更新"
    except Exception as error:  # 設定損壞、無法檢查使用方式或查不到版本時，不能當成有核准
        return f"無法確認例外是否有效（{type(error).__name__}）"
    return None


def describe(item: "LimitedException | RustException", now: datetime, details: Iterable[str] = ()) -> str:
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
        *(f"  {detail}" for detail in details),
    ]
    subject = f"{item.package} {item.version} 的漏洞例外（{item.advisory}）"
    if left <= timedelta(days=URGENT_DAYS):
        lines.append(f"::warning title=漏洞例外即將到期::{subject}只剩 {remaining}，"
                     f"{item.expires:%Y-%m-%d %H:%M:%S} UTC 起這項檢查會失敗，請立即替換套件")
    elif left <= timedelta(days=NOTICE_DAYS):
        lines.append(f"::warning title=漏洞例外將在 {NOTICE_DAYS} 天內到期::{subject}剩 {remaining}，請安排替換套件")
    return "\n".join(lines)


def python_problems(
    report: dict, now: Optional[datetime] = None, uses: Callable[[str], List[str]] = current_uses,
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
            reason = next((ACCEPTED_UNTIL_FIXED[key] for i in ids if (key := (package["name"], i)) in ACCEPTED_UNTIL_FIXED), None)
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


# ── 編譯進 Python 套件的 Rust 套件 ─────────────────────────────

def download(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def locked(package: str, lock_file: str = LOCK_FILES[0]) -> Tuple[str, Set[str]]:
    """鎖檔裡的版本與雜湊。"""
    text = (BACKEND / lock_file).read_text(encoding="utf-8")
    entry = re.search(rf"^{re.escape(package)}==(\S+) \\\n((?:    --hash=.*\n)+)", text, re.MULTILINE)
    if not entry:
        raise SystemExit(f"{lock_file} 沒有 {package}")
    return entry[1], set(re.findall(r"sha256:([0-9a-f]{64})", entry[2]))


def rust_components(package: str) -> Tuple[str, Set[Tuple[str, str]], str]:
    """安裝檔自己附的元件清單（SBOM），以及核對例外用的摘要。雜湊必須在鎖檔裡，確定查的就是主機會安裝的檔案。"""
    version, hashes = locked(package)
    files = json.loads(download(PYPI_URL.format(f"{package}/{version}")))["urls"]
    components: Set[Tuple[str, str]] = set()
    inventory: Dict[str, Dict[str, list]] = {}
    for platform in RUST_PLATFORMS:
        wheels = [item for item in files if item["filename"].endswith(".whl") and platform in item["filename"]]
        if not wheels:
            raise SystemExit(f"{package} {version} 沒有 {platform} 的安裝檔")
        for item in wheels:
            content = download(item["url"])
            checksum = hashlib.sha256(content).hexdigest()
            if checksum not in hashes:
                raise SystemExit(f"{item['filename']} 的雜湊不在鎖檔裡")
            with zipfile.ZipFile(io.BytesIO(content)) as wheel:
                sboms = [name for name in wheel.namelist() if name.endswith(".cyclonedx.json")]
                parts = [part for name in sboms for part in json.loads(wheel.read(name))["components"]]
            # 任何一個元件看不懂就停止，不可以略過後當成沒有問題
            if unknown := [part.get("name") for part in parts if "components" in part
                           or part.get("purl", "").split("?")[0] != f"pkg:cargo/{part['name']}@{part['version']}"]:
                raise SystemExit(f"{item['filename']} 的元件清單有無法辨識的項目：{unknown}")
            found = {(part["name"], part["version"]) for part in parts}
            if RUST_PACKAGES[package] not in {name for name, _ in found}:
                raise SystemExit(f"{item['filename']} 的元件清單沒有 {RUST_PACKAGES[package]}，無法確認")
            components |= found
            inventory.setdefault(platform, {})[item["filename"]] = [checksum, sorted(f"{name}@{number}" for name, number in found)]
    return version, components, _digest(inventory)


def _checked(advisory: dict, package: str, advisory_id: str) -> dict:
    """公告的格式或名稱和預期不同時停止：例如 patched 變成單一字串時，逐字比對會誤判成安全。"""
    info, versions = advisory["advisory"], advisory["versions"]
    ranges = [versions.get("patched", []), versions.get("unaffected", [])]
    if not (
        (info["package"], info["id"]) == (package, advisory_id)
        and all(isinstance(item, list) and all(isinstance(part, str) for part in item) for item in ranges)
        and re.fullmatch(r"\d{4}-\d{2}-\d{2}", info.get("withdrawn", "2000-01-01"))
    ):
        raise ValueError(f"無法辨識 RustSec 公告的格式：{package}/{advisory_id}")
    date.fromisoformat(info.get("withdrawn", "2000-01-01"))  # 不存在的日期不算撤回
    return advisory


def rust_advisories(crates: Iterable[str]) -> List[dict]:
    """RustSec 對這些套件的公告；撤回的不算。"""
    wanted = set(crates)
    advisories = []
    with tarfile.open(fileobj=io.BytesIO(download(RUSTSEC_URL)), mode="r:gz") as archive:
        for member in archive:
            parts = member.name.split("/")  # advisory-db-main/crates/<套件>/RUSTSEC-….md
            if len(parts) == 4 and parts[1] == "crates" and parts[3].startswith("RUSTSEC-") and member.isfile():
                if parts[2] in wanted:
                    text = archive.extractfile(member).read().decode("utf-8")
                    content = tomllib.loads(text.split("```toml", 1)[1].split("```", 1)[0])
                    checked = _checked(content, parts[2], parts[3].removesuffix(".md"))
                    advisories.append({**checked, "sha256": hashlib.sha256(text.encode()).hexdigest()})
    if not advisories:
        raise SystemExit("RustSec 的資料沒有任何相關公告，可能格式改變，無法確認")
    return [item for item in advisories if not item["advisory"].get("withdrawn")]


def _numbers(version: str) -> Tuple[int, ...]:
    if not re.fullmatch(r"\d+(\.\d+){0,2}", version):
        raise ValueError(f"無法比較版本 {version}")
    return tuple(int(part) for part in (version.split(".") + ["0", "0"])[:3])


def matches(version: str, requirement: str) -> bool:
    """版本是否符合 RustSec 的範圍，例如「>= 4.1.11, < 4.2.0」。看不懂的寫法直接失敗，不當成安全。"""
    current = _numbers(version)
    for part in requirement.split(","):
        operator, wanted = re.fullmatch(r"\s*(>=|<=|>|<|=|\^)?\s*(\S+)\s*", part).groups()
        limit = _numbers(wanted)
        if wanted.count(".") < 2 and (operator in (">", "<=", "=") or not any(limit)):
            raise ValueError(f"省略部分版本號的範圍無法確認：{part}")  # 例如「> 4.2」不包含 4.2.5，補零比較會誤判
        if operator in (None, "^"):
            fixed = next((i for i, number in enumerate(limit) if number), 2)
            result = current >= limit and current[:fixed + 1] == limit[:fixed + 1]
        else:
            result = {">=": current >= limit, "<=": current <= limit, ">": current > limit, "<": current < limit, "=": current == limit}[operator]
        if not result:
            return False
    return True


class RustState(NamedTuple):
    """檢查當下的實際情況，用來和核准時的內容比對。"""

    version: str
    components_sha256: str
    newest: str                    # PyPI 上最新的 nh3
    uses: Tuple[str, ...]
    policy_sha256: str
    tags: Set[str]


def rust_state(package: str, version: str, components_sha256: str) -> RustState:
    return RustState(version, components_sha256, latest_version(package), tuple(current_uses(package)), *current_policy())


def rust_refusal(item: RustException, state: RustState, now: datetime) -> Optional[str]:
    """例外不能用的原因；None 是可以用。公告、套件與 Rust 版本由 audit_rust() 先比對。無法確認的一律不能用。"""
    try:
        texts = (item.reason, item.owner, item.advisory_sha256, item.components_sha256, item.policy_sha256)
        if not (all(text.strip() for text in texts) and item.uses and item.platforms):
            return "例外的登記不完整"
        if refused := period_refusal(item, now):
            return refused
        if item.version != state.version:
            return f"例外只適用 {item.package} {item.version}"
        if state.newest != item.version:
            return f"PyPI 已有 {item.package} {state.newest}，請更新或確認是否已包含修正"
        if tuple(item.platforms) != RUST_PLATFORMS:
            return "檢查的平台和核准時不同"
        if item.components_sha256 != state.components_sha256:
            return "安裝檔或 Rust 元件清單和核准時不同"
        if tuple(item.uses) != state.uses:
            return "套件的使用方式和核准時不同，要重新評估"
        if allowed := set(item.forbidden_tags) & state.tags:
            return f"公告清理允許了 {'、'.join(sorted(allowed))}，漏洞可能成立"
        if item.policy_sha256 != state.policy_sha256:
            return "公告清理政策和核准時不同，要重新評估"
    except Exception as error:  # 登記損壞時不能當成有核准
        return f"無法確認例外是否有效（{type(error).__name__}）"
    return None


def audit_rust(accepted: Optional[Dict[str, str]] = None, now: Optional[datetime] = None) -> List[str]:
    """受影響就列出來，不自行判斷「用不到所以沒關係」；要放行只能由專案擁有者核准 RUST_EXCEPTIONS。"""
    now = now or datetime.now(timezone.utc)
    accepted = {} if accepted is None else accepted
    problems = []
    for package in RUST_PACKAGES:
        version, components, digest = rust_components(package)
        advisories = rust_advisories(name for name, _ in components)
        print(f"{package} {version}：{len(components)} 個 Rust 套件，比對 {len(advisories)} 則 RustSec 公告")
        affected = []
        for name, crate_version in sorted(components):
            for item in advisories:
                fixes, unaffected = item["versions"].get("patched", []), item["versions"].get("unaffected", [])
                if item["advisory"]["package"] != name or any(matches(crate_version, wanted) for wanted in [*fixes, *unaffected]):
                    continue
                registered = next((entry for entry in RUST_EXCEPTIONS if isinstance(entry, RustException) and (
                    entry.package, entry.crate, entry.crate_version, entry.advisory, entry.advisory_sha256,
                ) == (package, name, crate_version, item["advisory"]["id"], item["sha256"])), None)
                affected.append((name, crate_version, item["advisory"]["id"], "；".join(fixes) or "尚無", registered))
        if not affected:
            continue
        try:
            state, unknown = rust_state(package, version, digest), None
        except Exception as error:  # 查不到最新版本，或公告清理的程式看不懂：無法確認例外的適用條件
            state, unknown = None, f"無法確認例外的適用條件（{type(error).__name__}）"
        if state is None:
            available = "無法確認"
        elif state.newest == version:
            available = f"尚無（PyPI 最新是 {version}）"
        else:
            available = f"PyPI 已有 {state.newest}，要確認是否包含修正"
        # 出現任何沒有核准的公告時，原本的例外也一起停用：當初是在只有這些公告的前提下核准的
        others = sorted({advisory for _, _, advisory, _, registered in affected if registered is None})
        for name, crate_version, advisory, fixes, registered in affected:
            details = [f"底層 Rust 套件：{name} {crate_version}", f"上游 Rust 修正版：{name} {fixes}", f"可直接安裝的 {package} 修正版：{available}"]
            line = f"{package} {version}: {advisory}；" + "；".join(details)
            if registered is None:
                problems.append(f"{line} — 沒有符合的核准例外")
            elif refused := unknown or rust_refusal(registered, state, now) or (others and f"另有未核准的公告：{'、'.join(others)}"):
                problems.append(f"{line} — {refused}")
            else:
                scope = f"適用範圍：只限公告清理，平台 {'、'.join(registered.platforms)}；不包含正式部署"
                accepted[line] = describe(registered, now, [*details, scope])
    return problems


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


def main(arguments: Iterable[str] = ()) -> int:
    accepted: Dict[str, str] = {}
    if "--rust" in arguments:
        problems = audit_rust(accepted)
    else:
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
    sys.exit(main(sys.argv[1:]))
