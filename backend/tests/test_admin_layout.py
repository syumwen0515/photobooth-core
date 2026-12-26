"""後台版面：側欄選單、手機下拉選單與頁面區塊必須一一對應，翻譯也要齊全。"""
import re

from app import config, web

HTML = web.get_html("admin.html")


def _translation_keys(lang: str) -> set:
    start = HTML.index(f"'{lang}': {{") + len(lang) + 5
    end = HTML.index("\n        }", start)
    return set(re.findall(r"^\s*'([^']+)':", HTML[start:end], re.M))


def test_sidebar_select_and_pages_match():
    sections = re.findall(r'<section id="page-([a-z]+)" class="admin-page" data-page="\1" data-group="([a-z]+)">', HTML)
    pages = [page for page, _ in sections]
    nav = re.findall(r'<a href="#([a-z]+)" class="nav-item" data-page="\1">', HTML)
    options = re.findall(r'<option value="([a-z]+)" data-i18n="nav\.\1">', HTML)
    assert pages and pages == nav == options
    assert len(set(pages)) == len(pages)
    assert pages[0] == "overview"


def test_every_page_and_group_is_translated():
    sections = re.findall(r'<section id="page-([a-z]+)" class="admin-page" data-page="\1" data-group="([a-z]+)">', HTML)
    for lang in ("zh-TW", "en"):
        keys = _translation_keys(lang)
        for page, group in sections:
            assert f"nav.{page}" in keys, (lang, page)
            assert f"nav.group.{group}" in keys, (lang, group)


def test_headings_have_no_description_lines():
    # 使用者要求：頁面標題與卡片標題下不放說明文字（2026-12-11）
    assert 'id="pageDesc"' not in HTML
    assert not re.search(r"'page\.[a-z]+\.desc'", HTML)
    assert not re.search(r'class="card-desc[^"]*" data-i18n=', HTML)


def test_translation_languages_have_same_keys():
    assert _translation_keys("zh-TW") == _translation_keys("en")


def test_old_tab_hashes_still_resolve():
    aliases = re.search(r"const PAGE_ALIASES = \{(.*?)\};", HTML, re.S).group(1)
    for old in ("activities", "home", "connections", "security", "system"):
        assert re.search(rf"\b{old}: '", aliases), old


def test_admin_has_no_inline_password_fields_in_cards():
    # 需要密碼的操作一律使用 confirmAction(..., { requirePassword: true }) 的確認視窗
    pages = HTML[HTML.index('<main id="pageMain"'):HTML.index("</main>")]
    assert 'type="password" id="backupPassword"' not in pages
    assert 'id="restorePassword"' not in pages
    assert 'id="restorePreviousPassword"' not in pages


def test_every_admin_part_is_included_exactly_once():
    shell = (config.TEMPLATE_DIR / "admin.html").read_text(encoding="utf-8")
    included = re.findall(r"__PB_INCLUDE__ (\S+)", shell)
    files = [path.relative_to(config.TEMPLATE_DIR).as_posix()
             for path in (config.TEMPLATE_DIR / "admin").rglob("*") if path.is_file()]
    shared = [name for name in included if not name.startswith("admin/")]
    assert shared[0].startswith("vendor/axios-") and shared[1:] == [
        "partials/storage.html", "partials/web_font.html", "partials/mfa_setup.js",
    ]
    assert sorted(set(included) - set(shared)) == sorted(files)
    assert len(included) == len(set(included))
    assert "__PB_INCLUDE__" not in HTML


def test_no_page_waits_for_external_resources():
    """外部字型站連不上時，頁面不能停在空白：樣式只能由 partials/web_font.html 以腳本加入。"""
    for path in config.TEMPLATE_DIR.glob("*.html"):
        html = web.get_html(path.name)
        assert not re.search(r"<(?:link|script)[^>]+(?:href|src)=[\"']https?://", html), path.name
        assert not re.search(r"@import\s+url\([\"']?https?://", html), path.name
