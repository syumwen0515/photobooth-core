"""公告的 HTML 清理：規則和審查過的相同、不會自動產生連結，而且 bleach 已經完全移除。"""
import ast
import importlib.util
import re
import sys
from html.parser import HTMLParser
from importlib import metadata
from pathlib import Path

import nh3
import pytest
from fastapi.testclient import TestClient

from app import auth, config, main, site_settings

BACKEND = Path(__file__).resolve().parents[1]


def _tool(name):
    spec = importlib.util.spec_from_file_location(name, BACKEND / "tools" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


package_uses, retired = _tool("package_uses"), _tool("remove_retired_packages")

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
    policy = dict(site_settings._ANNOUNCEMENT_POLICY)
    assert policy.pop("attribute_filter") is site_settings._announcement_attribute
    assert policy == {
        "tags": TAGS, "url_schemes": {"http", "https", "mailto"}, "strip_comments": True, "clean_content_tags": {"script", "style"},
        "attributes": {"*": set(), "a": {"href", "title"}, "img": {"src", "alt", "title"}},
        "link_rel": None, "url_relative": "pass_through", "id_prefix": None,
        "generic_attribute_prefixes": set(), "tag_attribute_values": {}, "set_tag_attribute_values": {},
        "allowed_classes": {}, "filter_style_properties": set(),
    }
    # 套件更新後多出新的參數時失敗：要先決定它的值，不可以沿用套件的預設
    stub = (Path(nh3.__file__).parent / "__init__.pyi").read_text(encoding="utf-8")
    [parameters] = re.findall(r"class Cleaner:\s+def __init__\((.*?)\) -> None:", stub, re.DOTALL)
    assert set(re.findall(r"^\s+(\w+): ", parameters, re.MULTILINE)) == {*policy, "attribute_filter"}

    calls, real = [], site_settings._announcement_cleaner  # 真的用這一個清理，而且拿到的是還沒清理的內容
    monkeypatch.setattr(site_settings, "_announcement_cleaner", type("Recorder", (), {
        "clean": lambda self, html: calls.append(html) or real.clean(html)})())
    render("公告<b>x</b>")
    assert calls == ["<p>公告<b>x</b></p>\n"]


@pytest.mark.parametrize("tag", ["p", "div", "svg", "span"])
@pytest.mark.parametrize("value", ["color:red", "color:" + ":is(" * 200 + ")" * 200, "--x:" + "{" * 200 + "}" * 200, "width:" + "[" * 200])
def test_styles_are_dropped_without_stopping_the_cleaner(tag, value):
    """RUSTSEC-2026-0756：不允許的標籤也會先清理 style，巢狀很深時仍要正常完成，而且不留下 style。"""
    cleaned = site_settings._announcement_cleaner.clean(f'前<{tag} style="{value}">內容</{tag}>後')
    assert "style" not in cleaned and "內容" in cleaned and cleaned.startswith("前") and cleaned.endswith("後")


ATTRIBUTES = (
    "href", "src", "title", "alt", "lang", "dir", "style", "class", "id", "name", "rel", "target", "onclick", "onerror", "srcset", "formaction",
    "action", "background", "xlink:href", "attributeName", "to", "values", "data-x", "width",
)


@pytest.mark.parametrize("tag", sorted(TAGS))
def test_only_listed_attributes_survive(tag):
    """直接看輸出，不看設定：nh3 預設會讓所有標籤保留 lang 與 title，也會替連結加上 rel。"""
    html = f"<{tag} {' '.join(f'{name}="/v"' for name in ATTRIBUTES)}>x</{tag}>"
    if tag in {"tbody", "td", "th", "thead", "tr"}:
        html = f"<table>{html}</table>"
    found = [attributes for name, attributes in _Elements(site_settings._announcement_cleaner.clean(html)).found if name == tag]
    allowed = {"a": {"href", "title"}, "img": {"src", "alt", "title"}}.get(tag, set())
    assert found and set(found[0]) == allowed


@pytest.mark.parametrize("tag", [
    # math、set 與 svg 相關標籤：RUSTSEC-2026-0716 等 ammonia 公告要允許這些標籤才會成立
    "math", "mi", "mo", "mn", "ms", "mtext", "annotation-xml", "set", "svg", "animate", "foreignObject", "use",
    # 內容不當成 HTML 解析的標籤，常用來讓清理前後的解讀不同
    "title", "textarea", "xmp", "iframe", "noembed", "noframes", "plaintext", "noscript", "style", "script", "template",
    "b", "i", "u", "span", "div", "font", "form", "input", "button", "video", "audio", "source", "object", "embed", "link", "meta", "base",
])
def test_other_tags_are_removed(tag):
    for html in (f"<{tag} href='/v'>x</{tag}>", f"<math><{tag} href='javascript:alert(1)'><mi>x</mi></{tag}></math>",
                 f"<svg><{tag} attributeName='href' to='javascript:alert(1)'>x</{tag}></svg>"):
        for content in (render(html), site_settings._announcement_cleaner.clean(html)):
            assert {name for name, _ in _Elements(content).found} <= {"p"}


@pytest.mark.parametrize("url, link, image", [
    ("https://example.com/a", True, False), ("HTTP://example.com", True, False), ("mailto:a@example.com", True, False),
    ("/pickup", True, True), ("#top", True, False), ("?a=1", True, False), ("a.png", True, False), ("/a?u=https://example.com", True, True),
    ("tel:0912345678", False, False), ("tel:+886-2-1234", False, False), ("TEL:0912", False, False), ("sms:0912", False, False),
    ("ftp://example.com", False, False), ("file:///etc/passwd", False, False), ("blob:https://example.com/x", False, False),
    ("data:image/png;base64,AAAA", False, False), ("vbscript:1", False, False), ("javascript:1", False, False), ("intent:1", False, False),
    ("java\u200bscript:1", False, False), ("java\u00adscript:1", False, False), ("&#x01;javascript:1", False, False),
    ("&#106;avascript:1", False, False), ("javascript&colon;1", False, False), ("java&Tab;script:1", False, False),
    ("//evil.example/p.png", True, False), ("/&#47;evil.example/p.png", True, False), ("/&#92;evil.example/p.png", True, False),
    ("/&#9;/evil.example/p.png", True, False), ("//[", False, False), ("http://[", False, False),
])
def test_urls(url, link, image):
    """連結只留 http、https、mailto 與相對位置；圖片只留站內路徑。以字元編碼隱藏的寫法先還原才判斷。"""
    [(_, attributes)] = [item for item in _elements(f'<a href="{url}">x</a>') if item[0] == "a"]
    assert ("href" in attributes) == link
    [(_, attributes)] = [item for item in _elements(f'<img src="{url}">') if item[0] == "img"]
    assert ("src" in attributes) == image


def test_url_check_works_without_the_help_of_nh3():
    """nh3 認為 javascript 夾零寬字元是相對位置；自己的檢查不能只靠 nh3 擋下其他種類。"""
    for value in ("javascript:1", "java\u200bscript:1", "tel:0912", "data:,x", " \tjavascript:1"):
        assert site_settings._announcement_attribute("a", "href", value) is None
    for value in ("https://example.com/p.png", "//example.com/p.png", "p.png", "data:,x"):
        assert site_settings._announcement_attribute("img", "src", value) is None


# ── 不自動產生連結 ────────────────────────────────────────

def test_email_linkification_never_runs(monkeypatch, tmp_path):
    """真的從後台保存、由公開 API 讀出；純文字的電子郵件與網址不會變成連結。"""
    monkeypatch.setattr(config, "ANNOUNCEMENT_CONFIG_FILE", tmp_path / "announcement_config.json")
    monkeypatch.setattr(site_settings, "announcement_config_cache", None)
    client, token = TestClient(main.app), auth.create_session("admin")
    client.cookies.set(config.SESSION_COOKIE_NAME, token)
    try:
        headers = {"X-CSRF-Token": client.get("/api/auth/csrf").json()["token"]}
        for content in ("聯絡 someone@example.com 或 https://example.com", "電話 0912-345-678", ("a." * 400)[:config.MAX_ANNOUNCEMENT_TEXT_LENGTH]):
            saved = client.post("/api/admin/announcement-settings", headers=headers, json={"enabled": True, "content": content})
            assert saved.status_code == 200
            assert client.get("/api/announcement").json()["content_html"] == f"<p>{content}</p>\n"
            assert site_settings.load_announcement_config()["content"] == content  # 保存的仍然是原始 Markdown
    finally:
        auth.destroy_session(token)
    assert not site_settings._announcement_markdown.options["linkify"]
    assert importlib.util.find_spec("linkify_it") is None  # 自動連結需要的套件沒有安裝


# ── 套件的使用範圍 ────────────────────────────────────────

def test_nh3_is_only_used_for_announcements():
    """核准的用途只有系統公告；其他用法要先審查。"""
    assert package_uses.project_uses("nh3") == ["app/site_settings.py: import nh3", "app/site_settings.py: nh3.Cleaner"]
    calls = []  # 在哪個函式呼叫了什麼；同一個檔案裡也只能有公告使用
    for path in (BACKEND / "app").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for scope in [tree, *(node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)))]:
            names = [node for child in ast.iter_child_nodes(scope) if scope is not tree or not isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
                     for node in ast.walk(child) if isinstance(node, (ast.Name, ast.Attribute))]
            calls += [(path.name, getattr(scope, "name", ""), ast.unparse(node)) for node in names
                      if ast.unparse(node) in {"nh3.Cleaner", "_announcement_cleaner"} or getattr(node, "attr", "") == "_announcement_cleaner"]
    assert sorted(calls) == [
        ("site_settings.py", "", "_announcement_cleaner"), ("site_settings.py", "", "nh3.Cleaner"),
        ("site_settings.py", "render_announcement_markdown", "_announcement_cleaner")]
    # 建立的結果直接給 _announcement_cleaner，而且公告函式只用它來清理
    lines = [ast.unparse(node) for node in ast.parse((BACKEND / "app" / "site_settings.py").read_text(encoding="utf-8")).body]
    assert "_announcement_cleaner = nh3.Cleaner(**_ANNOUNCEMENT_POLICY)" in lines
    assert any(line.startswith("def render_announcement_markdown(")
               and line.endswith("return _announcement_cleaner.clean(_announcement_markdown.render(content))") for line in lines)


def test_bleach_is_gone():
    assert package_uses.project_uses("bleach") == [] == package_uses.project_uses("webencodings")
    for name in retired.RETIRED:
        assert importlib.util.find_spec(name) is None and name not in sys.modules
        assert name not in {(item.metadata["Name"] or "").lower() for item in metadata.distributions()}
        for path in BACKEND.glob("requirements*"):
            assert name not in path.read_text(encoding="utf-8").lower()


@pytest.mark.parametrize("source, expected", [
    ("import bleach\nbleach.linkify(x, parse_email=True)", {"import bleach", "bleach.linkify"}),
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
    assert expected <= package_uses.uses(source, "bleach")
    assert {use.replace("bleach", "nh3") for use in expected} <= package_uses.uses(source.replace("bleach", "nh3"), "nh3")


def test_only_code_counts():
    assert package_uses.uses("# bleach.linkify(x, parse_email=True)\nnote = 'import bleach'", "bleach") == set()


# ── 舊環境原地升級 ────────────────────────────────────────

class _Distribution:
    def __init__(self, name, requires=()):
        self.metadata, self.requires = {"Name": name}, list(requires)


def _environment(monkeypatch, *distributions, uninstall=True):
    """假的安裝環境；回傳 pip 收到的套件。"""
    present, calls = list(distributions), []

    def run(command, check):
        names = command[command.index("--yes") + 1:]
        calls.append(names)
        if uninstall:
            present[:] = [item for item in present if item.metadata["Name"].lower() not in names]
    monkeypatch.setattr(retired.metadata, "distributions", lambda: iter(present))
    monkeypatch.setattr(retired.importlib.util, "find_spec", lambda name: None)
    monkeypatch.setattr(retired.subprocess, "run", run)
    return calls


def test_upgrade_removes_only_retired_packages(monkeypatch):
    calls = _environment(monkeypatch, _Distribution("bleach", ["webencodings"]), _Distribution("webencodings"), _Distribution("other"))
    assert retired.main() == 0 and calls == [["bleach", "webencodings"]]
    assert retired.main() == 0 and len(calls) == 1  # 已經沒有就不再執行 pip


def test_upgrade_keeps_a_package_that_something_else_needs(monkeypatch, capsys):
    calls = _environment(monkeypatch, _Distribution("bleach"), _Distribution("webencodings"), _Distribution("html5lib", ["six>=1.9", "webencodings"]))
    assert retired.main() == 0 and calls == [["bleach"]]
    assert "html5lib" in capsys.readouterr().out


@pytest.mark.parametrize("requirement", ["bleach>=6", "Bleach[css]", "bleach; extra == 'html'"])
def test_upgrade_is_not_done_while_something_needs_bleach(monkeypatch, capsys, requirement):
    """bleach 還要留著時，不可以拆掉它需要的 webencodings，也不可以當成升級完成。"""
    calls = _environment(monkeypatch, _Distribution("bleach", ["webencodings"]), _Distribution("webencodings"), _Distribution("other", [requirement]))
    assert retired.main() == 1 and calls == []
    output = capsys.readouterr()
    assert "Kept bleach: still needed by other" in output.out and "Kept webencodings" in output.out and "bleach" in output.err


@pytest.mark.parametrize("name", ["bleach", "webencodings"])
def test_failed_removal_is_not_reported_as_done(monkeypatch, capsys, name):
    _environment(monkeypatch, _Distribution(name), uninstall=False)
    assert retired.main() == 1
    assert f"Still installed: {name}. Stop the service" in capsys.readouterr().err  # 沒有別的套件需要它，不要叫人移除其他套件
