"""公告從後台保存到首頁顯示：排版、連結與圖片照常，危險內容與不允許的連結不會出現。"""

import pytest

SIZES = {"phone": {"width": 390, "height": 844}, "desktop": {"width": 1440, "height": 900}}
CONTENT = {
    "zh-TW": "## 今日活動\n\n**拍照** *免費*，~~下午三點~~改為四點\n\n1. 掃描 QR Code\n2. 輸入 `取件碼`\n\n| 場次 | 時間 |\n| --- | --- |\n| 甲 | 10:00 |\n\n"
             "> 請保留取件碼\n\n[官網](https://example.com/a?b=1&c=2) [寫信](mailto:a@example.com) [取件](/pickup)",
    "en-US": "## Today's event\n\n**Photos** are *free*, ~~3 pm~~ 4 pm\n\n1. Scan the QR code\n2. Enter your `pickup code`\n\n| Session | Time |\n| --- | --- |\n| A | 10:00 |\n\n"
             "> Keep your pickup code\n\n[Website](https://example.com/a?b=1&c=2) [Email](mailto:a@example.com) [Pickup](/pickup)",
}
DANGEROUS = (
    "\n\n[tel](tel:0912345678) <script>window.hacked = 1</script><img src=/x onerror='window.hacked = 1'>"
    "<img src='/&#47;tracker.example/p.png'><img src='https://tracker.example/p.png'>"
    "<a href='javascript:window.hacked = 1' style='position:fixed'>js</a><math><set href='javascript:window.hacked = 1'><mi>m</mi></set></math>"
)


@pytest.mark.parametrize("size", SIZES)
@pytest.mark.parametrize("locale", CONTENT)
def test_announcement_from_the_admin_page_to_the_guest(browser, server, admin_session, locale, size):
    admin = browser.new_context(base_url=server, storage_state=admin_session)
    guest = browser.new_context(base_url=server, locale=locale, viewport=SIZES[size])

    def save(enabled, content):
        token = admin.request.get("/api/auth/csrf").json()["token"]
        response = admin.request.post("/api/admin/announcement-settings", headers={"X-CSRF-Token": token}, data={"enabled": enabled, "content": content})
        assert response.ok, response.text()

    requests = []
    guest.route(lambda url: not url.startswith(server), lambda route: (requests.append(route.request.url), route.abort()))
    try:
        save(True, CONTENT[locale] + DANGEROUS)
        page = guest.new_page()
        page.goto("/", wait_until="domcontentloaded")
        page.wait_for_selector("#announcementPopup:visible")
        assert page.text_content("#announcementLabel") == {"zh-TW": "系統公告", "en-US": "SYSTEM NOTICE"}[locale]
        content = page.locator("#announcementContent")
        assert content.evaluate("e => [...new Set([...e.querySelectorAll('*')].map(x => x.localName))].sort()") == [
            "a", "blockquote", "code", "em", "h2", "img", "li", "ol", "p", "s", "strong", "table", "tbody", "td", "th", "thead", "tr"]
        assert content.evaluate("e => [...e.querySelectorAll('a')].map(x => x.getAttribute('href'))") == [
            "https://example.com/a?b=1&c=2", "mailto:a@example.com", "/pickup", None, None]
        assert content.evaluate("e => [...e.querySelectorAll('img')].map(x => x.getAttribute('src'))") == ["/x", None, None]
        page.locator("#announcementContent a").first.click(trial=True)
        page.wait_for_timeout(300)
        assert page.evaluate("window.hacked") is None
        assert not [url for url in requests if "tracker.example" in url]
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")  # 手機不會左右捲動
    finally:
        save(False, "")
        guest.close()
        admin.close()
