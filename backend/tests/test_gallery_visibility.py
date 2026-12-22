import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from app import config, photo_library, site_settings, thumbnails
from app.routes import gallery as gallery_routes


class GalleryVisibilityTests(unittest.TestCase):
    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.root = Path(self.temp_dir.name)
        self.incoming_dir = self.root / "incoming"
        self.thumb_dir = self.root / "thumbs"
        self.incoming_dir.mkdir()
        self.thumb_dir.mkdir()
        (self.incoming_dir / "sample.jpg").write_bytes(b"source")
        (self.thumb_dir / "cached.webp").write_bytes(b"thumbnail")

    def tearDown(self):
        self.temp_dir.cleanup()

    def test_disabled_gallery_rejects_cached_public_thumbnail(self):
        with patch.object(config, "INCOMING_DIR", self.incoming_dir), \
             patch.object(config, "THUMB_DIR", self.thumb_dir), \
             patch.object(thumbnails, "pub_thumb_path", return_value=self.thumb_dir / "cached.webp"), \
             patch.object(site_settings, "load_gallery_config", return_value={"enabled": False}):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(gallery_routes.get_gallery_thumb_public("sample.jpg"))

        self.assertEqual(raised.exception.status_code, 404)

    def test_enabled_gallery_serves_cached_public_thumbnail(self):
        with patch.object(config, "INCOMING_DIR", self.incoming_dir), \
             patch.object(config, "THUMB_DIR", self.thumb_dir), \
             patch.object(thumbnails, "pub_thumb_path", return_value=self.thumb_dir / "cached.webp"), \
             patch.object(site_settings, "load_gallery_config", return_value={"enabled": True}):
            response = asyncio.run(gallery_routes.get_gallery_thumb_public("sample.jpg"))

        self.assertEqual(response.path, str(self.thumb_dir / "cached.webp"))

    def test_gallery_failure_is_not_returned_as_an_empty_success(self):
        photo_library.gallery_list_cache.clear()
        with patch.object(photo_library, "scan_incoming_names", side_effect=OSError("disk unavailable")), \
             patch.object(site_settings, "load_gallery_config", return_value={"enabled": True}):
            with self.assertRaises(HTTPException) as raised:
                asyncio.run(gallery_routes.get_gallery_list())

        self.assertEqual(raised.exception.status_code, 503)


    def test_gallery_is_disabled_by_default(self):
        self.assertFalse(config.GALLERY_CONFIG_DEFAULTS["enabled"])
        with patch.object(config, "GALLERY_CONFIG_FILE", self.root / "missing.json"), \
             patch.object(site_settings, "gallery_config_cache", None):
            listing = asyncio.run(gallery_routes.get_gallery_list())
        self.assertFalse(listing["enabled"])
        self.assertEqual(listing["photos"], [])


if __name__ == "__main__":
    unittest.main()