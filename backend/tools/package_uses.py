"""列出程式怎麼使用某個套件：讀語法樹，不是搜尋文字，註解與字串裡的說明不會算進去。

用在兩個地方：限定套件只能用在審查過的位置（tests/test_html_cleaning.py），
以及確認有期限的漏洞例外沒有被用在別處（audit_dependencies.py）。別名、from import、動態載入都會列出來。
"""

import ast
import sys
from pathlib import Path
from typing import Iterable, List, Set

BACKEND = Path(__file__).resolve().parents[1]
FOLDERS = ("app", "tools", "benchmarks")
LOADERS = {"import_module", "__import__", "find_spec", "run_module", "exec", "eval"}


def uses(source: str, package: str) -> Set[str]:
    """例如 {"import nh3", "nh3.Cleaner"}；看不出用途的（把整個模組交出去）記成「nh3（整個模組）」。"""
    def is_package(name: object) -> bool:
        return isinstance(name, str) and name.split(".")[0] == package

    found: Set[str] = set()
    tree = ast.parse(source)
    names = {package}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in filter(lambda item: is_package(item.name), node.names):
                found.add(f"import {item.name}" + (f" as {item.asname}" if item.asname else ""))
                names.add(item.asname or package)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and is_package(node.module):
            found |= {f"from {node.module} import {item.name}" for item in node.names}
        elif isinstance(node, ast.Call):
            called = node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
            texts = [part.value for part in ast.walk(node) if isinstance(part, ast.Constant) and isinstance(part.value, str)]
            if called in LOADERS and any(package in text for text in texts):
                found.add(f"{called}(…{package}…)")
    if not found:
        return found
    accessed = {id(node.value) for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name) and node.value.id in names:
            found.add(f"{node.value.id}.{node.attr}")
        elif isinstance(node, ast.Name) and node.id in names and id(node) not in accessed:
            found.add(f"{package}（整個模組）")
    return found


def project_uses(package: str, folders: Iterable[str] = FOLDERS) -> List[str]:
    return sorted(
        f"{path.relative_to(BACKEND).as_posix()}: {use}"
        for folder in folders for path in (BACKEND / folder).rglob("*.py")
        for use in uses(path.read_text(encoding="utf-8"), package)
    )


if __name__ == "__main__":
    print("\n".join(project_uses(sys.argv[1])))
