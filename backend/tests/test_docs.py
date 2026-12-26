"""文件與程式一致：連結有效，每個 API 與環境變數都寫在 docs/。"""
import re
from pathlib import Path

from app.main import app

ROOT = Path(__file__).resolve().parents[2]
DOCS = [*ROOT.glob("*.md"), *ROOT.glob("docs/*.md"), *ROOT.glob("deploy/*.md")]
# 舊名稱與測試專用的變數不列在表格
UNLISTED_VARIABLES = {"NGROK_AUTH_TOKEN", "PB_TEST_STORAGE_DIR"}


def _anchors(path: Path) -> set:
    anchors, fenced = set(), False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip().startswith("```"):
            fenced = not fenced
        elif not fenced and (heading := re.match(r"#+ (.*)", line)):
            text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", heading[1]).strip().lower()
            anchors.add(re.sub(r"[^\w\- ]", "", text).replace(" ", "-"))
    return anchors


def test_links_between_documents_work():
    broken = []
    for doc in DOCS:
        for link in re.findall(r"\]\(([^)\s]+)\)", doc.read_text(encoding="utf-8")):
            if link.startswith("http"):
                continue
            name, _, anchor = link.partition("#")
            target = (doc.parent / name).resolve() if name else doc
            if not target.exists() or (anchor and anchor not in _anchors(target)):
                broken.append(f"{doc.name}: {link}")
    assert not broken


def _blank_parameters(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path)


def test_api_document_matches_the_routes():
    documented = set()
    for methods, path in re.findall(r"^\| ([A-Z/]+) \| `([^`?]+)", (ROOT / "docs/api.md").read_text(encoding="utf-8"), re.M):
        documented |= {(method, _blank_parameters(path)) for method in methods.split("/")}
    actual = set()
    for route in app.router.routes:
        if not hasattr(route, "endpoint"):  # 靜態檔目錄
            continue
        methods = getattr(route, "methods", None) or {"WS"}
        actual |= {(method, _blank_parameters(route.path)) for method in methods - {"HEAD"}}
    # 同一個圖示的其他尺寸，文件只寫主要的一個
    actual.discard(("GET", "/apple-touch-icon{}.png"))
    assert actual - documented == set(), "docs/api.md 缺少的端點"
    assert documented - actual == set(), "docs/api.md 已不存在的端點"


def test_every_environment_variable_is_documented():
    code = "\n".join(path.read_text(encoding="utf-8") for path in (ROOT / "backend/app").rglob("*.py"))
    used = set(re.findall(r'(?:getenv|environ\.get|_env\.\w+)\(\s*"([A-Z_]+)"', code))
    used |= set(re.findall(r'"env": "([A-Z_]+)"', code))
    table = (ROOT / "docs/configuration.md").read_text(encoding="utf-8")
    assert used - UNLISTED_VARIABLES == set(re.findall(r"^\| `([A-Z_]+)`", table, re.M))
