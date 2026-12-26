"""CSP 的 style-src 只允許 nonce：HTML 模板不得使用 style="" 屬性，否則該樣式會被瀏覽器擋下。"""
import re
from pathlib import Path

from app.config import TEMPLATE_DIR


def test_templates_have_no_inline_style_attributes():
    offenders = []
    for path in sorted(Path(TEMPLATE_DIR).rglob("*.html")):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if re.search(r"<[^>]*\sstyle\s*=", line):
                offenders.append(f"{path.name}:{number}")
    assert offenders == []
