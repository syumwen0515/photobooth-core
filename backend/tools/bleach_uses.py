"""列出程式怎麼使用 bleach：讀語法樹，不是搜尋文字，註解與字串裡的說明不會算進去。

GHSA-g75f-g53v-794x 只影響 bleach 的 linkify(parse_email=True)，本專案只用 bleach.clean()。
任何其他用法（包含別名、from import、動態載入）都會列出來，由 tests/test_html_cleaning.py 擋下。
"""

import ast
from pathlib import Path
from typing import Iterable, List, Set

BACKEND = Path(__file__).resolve().parents[1]
FOLDERS = ("app", "tools", "benchmarks")
LOADERS = {"import_module", "__import__", "find_spec", "run_module", "exec", "eval"}


def _is_bleach(name: object) -> bool:
    return isinstance(name, str) and name.split(".")[0] == "bleach"


def uses(source: str) -> Set[str]:
    """例如 {"import bleach", "bleach.clean"}；看不出用途的（把整個模組交出去）記成「bleach（整個模組）」。"""
    found: Set[str] = set()
    tree = ast.parse(source)
    names = {"bleach"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in filter(lambda item: _is_bleach(item.name), node.names):
                found.add(f"import {item.name}" + (f" as {item.asname}" if item.asname else ""))
                names.add(item.asname or "bleach")
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and _is_bleach(node.module):
            found |= {f"from {node.module} import {item.name}" for item in node.names}
        elif isinstance(node, ast.Call):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            texts = [part.value for part in ast.walk(node) if isinstance(part, ast.Constant) and isinstance(part.value, str)]
            if called in LOADERS and any("bleach" in text for text in texts):
                found.add(f"{called}(…bleach…)")
        if isinstance(node, ast.keyword) and node.arg == "parse_email":
            found.add("parse_email=")
    if not found:
        return found
    accessed = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in names:
            found.add(f"{node.value.id}.{node.attr}")
        elif isinstance(node, ast.Name) and node.id in names and id(node) not in accessed:
            found.add("bleach（整個模組）")
    return found


def project_uses(folders: Iterable[str] = FOLDERS) -> List[str]:
    return sorted(
        f"{path.relative_to(BACKEND).as_posix()}: {use}"
        for folder in folders for path in (BACKEND / folder).rglob("*.py")
        for use in uses(path.read_text(encoding="utf-8"))
    )


if __name__ == "__main__":
    print("\n".join(project_uses()))
