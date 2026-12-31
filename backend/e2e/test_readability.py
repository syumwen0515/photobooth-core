"""文字大小與對比：一般文字至少 13px、對比至少 4.5:1；純裝飾文字除外。"""

import pytest

from conftest import log_in

DECORATION = ".vert-label, .bottom-text, .hero-footer-text, .gallery-sub, .brand-tagline, .sidebar-brand-sub"
ADMIN_PAGES = ("overview", "sessions", "photos", "selfie", "stats", "look", "content", "ngrok", "cloudflare", "line",
               "accounts", "access", "limits", "audit", "perf", "backup", "settings", "logs", "reset")
# 停用中的控制項不檢查；首頁文字以沒有底圖時的深色背景計算
FIND_PROBLEMS = """decoration => {
    const parse = color => { const n = color.match(/[\\d.]+/g).map(Number); return n.length > 3 ? n : [...n, 1]; };
    const blend = (top, base) => [0, 1, 2].map(i => top[i] * top[3] + base[i] * (1 - top[3]));
    const luminance = color => [0.2126, 0.7152, 0.0722].reduce((sum, weight, i) => {
        const v = color[i] / 255;
        return sum + weight * (v <= 0.03928 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4);
    }, 0);
    const problems = new Set();
    const check = (el, text, style) => {
        const box = el.getBoundingClientRect();
        if (!box.width || !box.height || el.closest(`option, script, style, .sr-only, .skip-link, :disabled, ${decoration}`)) return;
        let opacity = 1;
        const layers = [];
        for (let node = el; node; node = node.parentElement) {
            const own = getComputedStyle(node);
            if (own.visibility === 'hidden') return;
            opacity *= Number(own.opacity);
            layers.push(parse(own.backgroundColor));
        }
        if (opacity === 0) return;
        const background = layers.reduceRight((base, layer) => blend(layer, base), [255, 255, 255]);
        const color = parse(style.color);
        color[3] *= opacity;
        const [low, high] = [luminance(blend(color, background)), luminance(background)].sort((a, b) => a - b);
        const contrast = (high + 0.05) / (low + 0.05);
        const size = parseFloat(style.fontSize);
        if (size < 12.99 || contrast < (size >= 24 ? 3 : 4.5)) {
            problems.add(`${el.id || el.className || el.tagName}「${text.trim().slice(0, 20)}」${size}px ${contrast.toFixed(2)}`);
        }
    };
    const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
    while (walker.nextNode()) {
        const el = walker.currentNode.parentElement;
        if (walker.currentNode.data.trim()) check(el, walker.currentNode.data, getComputedStyle(el));
    }
    document.querySelectorAll('input, textarea').forEach(el => {
        if (el.placeholder) check(el, el.placeholder, getComputedStyle(el, '::placeholder'));
    });
    return [...problems];
}"""
# 進場動畫會改變透明度，直接跳到結束的樣子
FINISH_ANIMATIONS = """() => document.getAnimations().forEach(animation => {
    try { animation.finish(); } catch (_) { animation.cancel(); }
})"""


def _problems(page) -> list:
    page.evaluate(FINISH_ANIMATIONS)
    return page.evaluate(FIND_PROBLEMS, DECORATION)


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_guest_pages_are_readable(selfie_event, new_page, theme):
    page = new_page(viewport={"width": 390, "height": 844}, color_scheme=theme)
    found = {}
    for path, ready in (("/", ".hero-actions"), ("/app", ".tpl-card"), ("/pickup", "#pk-code"), ("/login", "#loginForm")):
        page.goto(path, wait_until="domcontentloaded")
        page.wait_for_selector(ready)
        if path in ("/pickup", "/login"):  # 連同錯誤訊息一起檢查
            page.evaluate("id => { const el = document.getElementById(id); el.hidden = false; el.textContent = '測試訊息'; }",
                          "pk-msg" if path == "/pickup" else "errorMsg")
        found[path] = _problems(page)
    assert not any(found.values()), found


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_admin_pages_are_readable(new_page, theme):
    page = new_page(viewport={"width": 1440, "height": 900}, color_scheme=theme)
    log_in(page)
    assert page.get_attribute("html", "data-theme") == theme  # 沒有選過時跟隨裝置
    found = {}
    for name in ADMIN_PAGES:
        page.click(f'.nav-item[data-page="{name}"]')
        page.wait_for_selector(f"#page-{name}:visible")
        found[name] = _problems(page)
    assert not any(found.values()), found
