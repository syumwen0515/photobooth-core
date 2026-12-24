"""瀏覽器收到的頁面：壓縮混淆、保留必要標記，失敗時退回原始內容。"""

import re
import sys

import pytest
from fastapi.testclient import TestClient

from app import config, page_minify, web
from app.main import app

PAGES = ("index.html", "app.html", "login.html", "download.html", "pickup.html", "admin.html")


@pytest.fixture
def served(monkeypatch):
    """正式模式的 get_html()，不影響其他測試的快取。"""
    monkeypatch.setenv("RELOAD_ADMIN_HTML", "false")
    monkeypatch.setattr(web, "_html_cache", {})
    return web.get_html


def _own_scripts(html):
    return [body for body in re.findall(r"<script\b[^>]*>(.*?)</script>", html, re.DOTALL)
            if "Axios" not in body[:300] and config.QR_CODE_GENERATOR_PLACEHOLDER not in body]


@pytest.mark.parametrize("name", PAGES + ("partials/public_theme.html",))
def test_page_is_minified(served, name, monkeypatch):
    html = served(name)
    monkeypatch.setenv("RELOAD_ADMIN_HTML", "true")
    source = web.get_html(name)
    assert len(html) < len(source)
    assert [c for c in re.findall(r"<!--.*?-->", html) if config.PAGE_MARKER_PREFIX not in c] == []
    scripts = _own_scripts(html)
    assert scripts
    names = set(re.findall(r"^\s*(?:async )?function (\w{4,})", source, re.MULTILINE))
    for body in scripts:
        assert not names & set(re.findall(r"function (\w+)", body))
        assert not re.search(r"/\* |^\s*//", body, re.MULTILINE)
    # 佔位符數量不變，否則 nonce 或取件碼不會被換掉
    for marker in ("__CSP_NONCE__", "{code}", config.PUBLIC_THEME_PLACEHOLDER, config.QR_CODE_GENERATOR_PLACEHOLDER):
        assert html.count(marker) == source.count(marker), marker


def test_vendor_scripts_are_untouched(served):
    axios = web._read_page("vendor/axios-1.22.0.min.js")
    assert axios.strip() in served("login.html")
    assert "__PB_INCLUDE__" not in served("admin.html")


@pytest.mark.parametrize("route", ["/", "/app", "/login", "/pickup"])
def test_routes_send_the_minified_page(served, route):
    html = TestClient(app).get(route).text
    assert "__" + "PB_" not in html and "__CSP_NONCE__" not in html
    assert not re.search(r"<!--", html)


def test_page_still_opens_when_the_minifier_is_missing_or_fails(served, monkeypatch, caplog):
    monkeypatch.setitem(sys.modules, "minify", None)
    assert "<!--" in served("login.html")
    assert "login.html" in caplog.text
    monkeypatch.undo()
    broken = "<script>function (</script>"
    assert page_minify.minify_page(broken, "x.html") == broken
