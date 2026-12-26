import asyncio

from fastapi.testclient import TestClient
from PIL import Image

from app import config, main, site_settings, thumbnails


def test_prewarm_creates_admin_and_public_webp(tmp_path, monkeypatch):
    incoming, thumbs = tmp_path / "incoming", tmp_path / "thumbs"
    incoming.mkdir()
    thumbs.mkdir()
    Image.new("RGB", (900, 1200), "gray").save(incoming / "a.jpg")
    monkeypatch.setattr(config, "INCOMING_DIR", incoming)
    monkeypatch.setattr(config, "THUMB_DIR", thumbs)
    monkeypatch.setattr(site_settings, "load_gallery_config", lambda: {"enabled": True, "watermark_text": "test"})

    async def run():
        monkeypatch.setattr(thumbnails, "_thumb_semaphore", asyncio.Semaphore(2))
        monkeypatch.setattr(thumbnails, "_prewarm_lock", asyncio.Semaphore(1))
        await thumbnails._prewarm_thumbs("a.jpg")
        await thumbnails._prewarm_thumbs("missing.jpg")

    asyncio.run(run())
    assert (thumbs / "a.jpg.thumb.webp").is_file()
    assert thumbnails.pub_thumb_path("a.jpg").is_file()
    assert len(list(thumbs.iterdir())) == 2


def test_background_is_revalidated_instead_of_downloaded_again():
    path = config.BG_DIR / "cache_test.webp"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    try:
        client = TestClient(main.app)
        url = f"{config.STATIC_BG_ROUTE}/cache_test.webp"
        first = client.get(url)
        assert first.headers["cache-control"] == "no-cache"
        again = client.get(url, headers={"If-None-Match": first.headers["etag"]})
        assert again.status_code == 304
    finally:
        path.unlink()
