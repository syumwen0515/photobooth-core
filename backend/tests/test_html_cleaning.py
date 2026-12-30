"""公告的 HTML 清理：現有規則沒有放寬，也沒有用到 GHSA-g75f-g53v-794x 影響的電子郵件連結轉換。"""
import importlib.util
import sys
from html.parser import HTMLParser
from pathlib import Path

import bleach
import bleach.linkifier
import pytest
from fastapi.testclient import TestClient

from app import auth, config, main, site_settings

TOOL = Path(__file__).resolve().parents[1] / "tools" / "bleach_uses.py"
spec = importlib.util.spec_from_file_location("bleach_uses", TOOL)
bleach_uses = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bleach_uses)

TAGS = {
    "a", "blockquote", "br", "code", "del", "em", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "img", "li", "ol", "p", "pre", "s",
    "strong", "table", "tbody", "td", "th", "thead", "tr", "ul",
}
render = site_settings.render_announcement_markdown


class _Elements(HTMLParser):
    """瀏覽器會看到的元素與屬性；只是顯示成文字的 &lt;script&gt; 不算。"""

    def __init__(self, html):
        super().__init__()
        self.found = []
        self.feed(html)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.found.append((tag, dict(attrs)))

    def handle_comment(self, data):
        self.found.append(("comment", {}))


def _elements(content):
    return _Elements(render(content)).found


def test_ordinary_announcements_look_the_same():
    assert render("# 標題\n\n**粗體** *斜體* ~~刪除~~ `碼`\n\n- 一\n- 二\n\n> 引用\n\n---") == (
        "<h1>標題</h1>\n<p><strong>粗體</strong> <em>斜體</em> <s>刪除</s> <code>碼</code></p>\n"
        "<ul>\n<li>一</li>\n<li>二</li>\n</ul>\n<blockquote>\n<p>引用</p>\n</blockquote>\n<hr>\n")
    assert _elements('[官網](https://example.com/a?b=1 "說明") [寫信](mailto:a@example.com) ![圖](/api/logo.png "標誌")') == [
        ("p", {}), ("a", {"href": "https://example.com/a?b=1", "title": "說明"}), ("a", {"href": "mailto:a@example.com"}),
        ("img", {"src": "/api/logo.png", "alt": "圖", "title": "標誌"})]
    assert [tag for tag, _ in _elements("| 甲 | 乙 |\n| --- | --- |\n| 1 | 2 |")] == [
        "table", "thead", "tr", "th", "th", "tbody", "tr", "td", "td"]


@pytest.mark.parametrize("content", [
    "<script>alert(1)</script>", "<ScRiPt src=//evil.example/x.js></sCrIpT>", "<svg><script>alert(1)</script></svg>",
    "<svg onload=alert(1)>", "<math><mi xlink:href='javascript:alert(1)'>x</mi></math>", "<iframe src='https://evil.example'></iframe>",
    "<img src=x onerror=alert(1)>", "<img src='//evil.example/p.png'>", "<img src='https://evil.example/p.png'>",
    "<img src='/\\evil.example/p.png'>", "<img src='data:image/svg+xml,<svg onload=alert(1)>'>",
    "<a href='javascript:alert(1)'>x</a>", "<a href='JaVa&#x53;cript:alert(1)'>x</a>", "<a href='java\tscript:alert(1)'>x</a>",
    "<a href='javascript\u200b:alert(1)'>x</a>", "<a href='data:text/html,<script>alert(1)</script>'>x</a>", "<a href='vbscript:x'>x</a>",
    "<a href='https://example.com' onclick=alert(1) style='position:fixed' target=_blank>x</a>", "<p style='background:url(//evil.example)'>x</p>",
    "<form action='/api/x'><button formaction='javascript:alert(1)'>x</button></form>", "<style>*{display:none}</style>",
    "<noscript><p title='</noscript><img src=x onerror=alert(1)>'></noscript>", "<!-- <img src=x onerror=alert(1)> -->",
    "<base href='//evil.example/'>", "<meta http-equiv=refresh content='0;url=//evil.example'>", "<object data='//evil.example'></object>",
    "[x](javascript:alert(1))", "[x](data:text/html;base64,PHNjcmlwdD4=)", "![x](//evil.example/p.png)",
])
def test_dangerous_html_is_still_removed(content):
    for tag, attributes in _elements(f"前 {content} 後") + _elements(content):
        assert tag in TAGS
        assert set(attributes) <= {"a": {"href", "title"}, "img": {"src", "alt", "title"}}.get(tag, set())
        assert attributes.get("href", "https://").split(":")[0] in {"http", "https", "mailto"}
        assert attributes.get("src", "/x").startswith("/") and not attributes.get("src", "/x").startswith(("//", "/\\"))


def test_cleaning_rules_are_the_reviewed_ones(monkeypatch):
    """放寬任何一條規則都要先改這裡：標籤、屬性、網址種類，以及移除而不是保留。"""
    calls, real = [], bleach.clean
    monkeypatch.setattr(bleach, "clean", lambda *args, **options: calls.append((args, options)) or real(*args, **options))
    render("公告")
    [(args, options)] = calls
    allowed = options.pop("attributes")
    assert args == ("<p>公告</p>\n",)
    assert options == {"tags": TAGS, "protocols": {"http", "https", "mailto"}, "strip": True, "strip_comments": True}
    names = ("href", "src", "title", "alt", "style", "class", "id", "target", "onclick", "onerror", "srcset", "formaction")
    assert {tag: {name for name in names if allowed(tag, name, "/x")} for tag in TAGS} == {
        **{tag: set() for tag in TAGS}, "a": {"href", "title"}, "img": {"src", "alt", "title"}}


# ── GHSA-g75f-g53v-794x ──────────────────────────────────

def test_email_linkification_never_runs(monkeypatch, tmp_path):
    """真的從後台保存、由公開 API 讀出；連結轉換的任何一部分執行到就失敗。"""
    reached = []

    def refuse(name):
        def fail(*_args, **_options):
            reached.append(name)
            raise AssertionError(f"{name} 不可以執行")
        return fail

    monkeypatch.setattr(bleach, "linkify", refuse("linkify"))
    monkeypatch.setattr(bleach.linkifier.Linker, "__init__", refuse("Linker"))
    for name in ("__init__", "__iter__", "handle_email_addresses"):
        monkeypatch.setattr(bleach.linkifier.LinkifyFilter, name, refuse(f"LinkifyFilter.{name}"))
    with pytest.raises(AssertionError):  # 確認這個檢查真的擋得到
        bleach.linkifier.Linker(parse_email=True)
    reached.clear()

    monkeypatch.setattr(config, "ANNOUNCEMENT_CONFIG_FILE", tmp_path / "announcement_config.json")
    monkeypatch.setattr(site_settings, "announcement_config_cache", None)
    client, token = TestClient(main.app), auth.create_session("admin")
    client.cookies.set(config.SESSION_COOKIE_NAME, token)
    try:
        headers = {"X-CSRF-Token": client.get("/api/auth/csrf").json()["token"]}
        for content in ("聯絡 someone@example.com 或 https://example.com", ("a." * 400)[:config.MAX_ANNOUNCEMENT_TEXT_LENGTH]):
            saved = client.post("/api/admin/announcement-settings", headers=headers, json={"enabled": True, "content": content})
            assert saved.status_code == 200
            assert client.get("/api/announcement").json()["content_html"] == f"<p>{content}</p>\n"  # 純文字不會變成連結
    finally:
        auth.destroy_session(token)
    assert not reached and not site_settings._announcement_markdown.options["linkify"]


def test_bleach_is_only_used_for_cleaning():
    """新的用法要先審查：安全公告涉及的 linkify 會被長文字拖慢，而且 bleach 已經停止維護，不會有修正版。"""
    assert bleach_uses.project_uses() == ["app/site_settings.py: bleach.clean", "app/site_settings.py: import bleach"]
    holders = [name for name, module in list(sys.modules.items()) if name.startswith("app.") for value in vars(module).values()
               if getattr(value, "__module__", None) == "bleach.linkifier" or value is bleach.linkifier]
    assert not holders


@pytest.mark.parametrize("source, expected", [
    ("import bleach\nbleach.linkify(x, parse_email=True)", {"bleach.linkify", "parse_email="}),
    ("import bleach as b\nb.linkify(x)", {"import bleach as b", "b.linkify"}),
    ("from bleach import linkify as f\nf(x)", {"from bleach import linkify"}),
    ("from bleach.linkifier import LinkifyFilter", {"from bleach.linkifier import LinkifyFilter"}),
    ("import bleach.linkifier\nbleach.linkifier.Linker()", {"import bleach.linkifier", "bleach.linkifier"}),
    ("import bleach\ngetattr(bleach, 'link' + 'ify')(x)", {"bleach（整個模組）"}),
    ("import bleach\nf = bleach\nf.linkify(x)", {"bleach（整個模組）"}),
    ("import importlib\nimportlib.import_module('bleach.linkifier')", {"import_module(…bleach…)"}),
    ("def f():\n    from bleach.sanitizer import Cleaner", {"from bleach.sanitizer import Cleaner"}),
])
def test_other_ways_to_reach_it_are_noticed(source, expected):
    assert expected <= bleach_uses.uses(source)


def test_only_code_counts():
    assert bleach_uses.uses("# bleach.linkify(x, parse_email=True)\nnote = 'import bleach'") == set()
