"""防爬蟲：robots.txt 全站禁止、所有回應帶 noindex，ngrok 範本只擋爬蟲不擋連結預覽。"""
import pytest
from fastapi.testclient import TestClient

from app import config, main, ngrok_policy


@pytest.fixture
def client():
    with TestClient(main.app) as c:
        yield c


def test_robots_txt_disallows_everything(client):
    resp = client.get("/robots.txt")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert resp.text == "User-agent: *\nDisallow: /\n"
    assert "noindex" in resp.headers["X-Robots-Tag"]


def test_robots_txt_is_not_counted_as_scan_probe(client):
    for _ in range(40):  # 遠超過掃描偵測的 404 門檻
        assert client.get("/robots.txt").status_code == 200


@pytest.mark.parametrize("path", ["/", "/login", "/download/ABCDEF", "/api/announcement", "/health/live"])
def test_every_response_carries_noindex_header(client, path):
    resp = client.get(path)
    assert resp.headers["X-Robots-Tag"] == config.X_ROBOTS_TAG
    assert "noindex" in resp.headers["X-Robots-Tag"]


def test_html_pages_have_robots_meta():
    for name in ("index.html", "download.html", "app.html", "admin.html", "login.html"):
        html = (config.TEMPLATE_DIR / name).read_text(encoding="utf-8")
        assert '<meta name="robots" content="noindex' in html, name


def _crawler_expression():
    tpl = next(t for t in ngrok_policy.TEMPLATES if t["id"] == "block-crawlers")
    policy = ngrok_policy.parse_policy(tpl["yaml"])
    rule = policy["on_http_request"][0]
    assert rule["actions"][0]["type"] == "deny"
    return rule["expressions"][0]


def test_crawler_template_blocks_crawlers_but_not_link_previews():
    expr = _crawler_expression()
    for bot in ("Googlebot", "GPTBot", "ClaudeBot", "CCBot", "Bytespider", "AhrefsBot", "SemrushBot"):
        assert f"contains('{bot}')" in expr
    # 聊天軟體連結預覽、LINE Webhook 與一般瀏覽器不能被擋
    for allowed in ("facebookexternalhit", "Line", "Twitterbot", "Discordbot", "Slackbot", "WhatsApp", "Mozilla", "Safari"):
        assert f"contains('{allowed}')" not in expr
    assert "!req.url.path.startsWith('/api/line/')" in expr
