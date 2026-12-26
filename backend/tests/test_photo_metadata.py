"""L8：取件下載移除 EXIF／GPS 等中繼資料，影像資料不重新編碼。"""
import io
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient
from PIL import Image, ImageChops, PngImagePlugin

from app import config, main, photo_metadata, pickup_codes, rate_limits

ORIENTATION = 0x0112
GPS_IFD = 0x8825
MAKE = 0x010F


def _segment(marker: int, payload: bytes) -> bytes:
    return bytes([0xFF, marker]) + struct.pack(">H", len(payload) + 2) + payload


def _camera_jpeg(orientation: int = 6) -> bytes:
    img = Image.new("RGB", (64, 32))
    for x in range(64):
        for y in range(32):
            img.putpixel((x, y), (x * 4, y * 8, 128))
    exif = Image.Exif()
    exif[MAKE] = "SecretCam"
    exif[ORIENTATION] = orientation
    exif.get_ifd(GPS_IFD).update({1: "N", 2: (25.0, 2.0, 3.0)})
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90, exif=exif.tobytes(), icc_profile=b"fake-icc-profile")
    data = buf.getvalue()
    # 插入 XMP、註解與廠商 APP 區段，並在 EOI 後附加一張帶 EXIF 的「預覽圖」（MPF 常見結構）
    extra = (
        _segment(0xE1, b"http://ns.adobe.com/xap/1.0/\x00<x:xmpmeta>GPSLatitude</x:xmpmeta>")
        + _segment(0xFE, b"serial 12345")
        + _segment(0xEA, b"maker-notes")
        + _segment(0xE2, b"MPF\x00" + b"\x00" * 16)
    )
    return data[:2] + extra + data[2:] + b"\xff\xd8" + _segment(0xE1, b"Exif\x00\x00SecretCam") + b"\xff\xd9"


def _materialize(path: Path) -> bytes:
    cleaned = photo_metadata.plan_clean_photo(path)
    out = b"".join(cleaned.iter_bytes())
    assert len(out) == cleaned.size
    return out


class StripJpegTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "camera.jpg"

    def tearDown(self):
        self.tmp.cleanup()

    def test_removes_exif_gps_xmp_comments_and_trailing_data(self):
        original = _camera_jpeg()
        self.path.write_bytes(original)
        out = _materialize(self.path)
        for secret in (b"SecretCam", b"GPSLatitude", b"serial 12345", b"maker-notes", b"MPF\x00"):
            self.assertIn(secret, original)
            self.assertNotIn(secret, out)
        self.assertTrue(out.endswith(b"\xff\xd9"))
        self.assertEqual(out.count(b"\xff\xd8"), 1)
        with Image.open(io.BytesIO(out)) as img:
            exif = img.getexif()
            self.assertEqual(dict(exif), {ORIENTATION: 6})
            self.assertEqual(exif.get_ifd(GPS_IFD), {})
            self.assertEqual(img.info.get("icc_profile"), b"fake-icc-profile")

    def test_pixels_are_not_reencoded(self):
        self.path.write_bytes(_camera_jpeg())
        out = _materialize(self.path)
        with Image.open(io.BytesIO(self.path.read_bytes())) as a, Image.open(io.BytesIO(out)) as b:
            self.assertIsNone(ImageChops.difference(a.convert("RGB"), b.convert("RGB")).getbbox())

    def test_kept_orientation_is_readable_by_browsers(self):
        """EXIF 檔頭只能出現一次：重複時 Pillow 讀得到，瀏覽器卻讀不到，直拍照片會變橫的。"""
        self.path.write_bytes(_camera_jpeg(orientation=6))
        out = _materialize(self.path)
        self.assertEqual(out.count(b"Exif\x00\x00"), 1)
        start = out.index(b"Exif\x00\x00") + 6
        self.assertIn(out[start:start + 2], (b"MM", b"II"))

    def test_upright_photo_gets_no_exif_at_all(self):
        self.path.write_bytes(_camera_jpeg(orientation=1))
        out = _materialize(self.path)
        self.assertNotIn(b"Exif\x00\x00", out)
        with Image.open(io.BytesIO(out)) as img:
            self.assertEqual(dict(img.getexif()), {})

    def test_corrupt_header_falls_back_to_reencode_without_metadata(self):
        data = _camera_jpeg()
        # 把第一個區段長度改成超出檔案，解析失敗
        broken = data[:4] + b"\xff\xff" + data[6:]
        self.path.write_bytes(broken)
        with patch.object(photo_metadata, "_reencode_without_metadata", return_value=b"clean") as fallback:
            self.assertEqual(_materialize(self.path), b"clean")
        fallback.assert_called_once()

    def test_reencode_fallback_drops_metadata(self):
        self.path.write_bytes(_camera_jpeg())
        out = photo_metadata._reencode_without_metadata(self.path)
        self.assertNotIn(b"SecretCam", out)
        with Image.open(io.BytesIO(out)) as img:
            self.assertEqual(dict(img.getexif()), {})
            self.assertEqual(img.size, (32, 64))  # 已依 Orientation=6 轉正


class StripPngTests(unittest.TestCase):
    def test_removes_text_exif_and_time_chunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shot.png"
            info = PngImagePlugin.PngInfo()
            info.add_text("Author", "SecretPerson")
            info.add_itxt("Comment", "SecretComment", zip=True)
            exif = Image.Exif()
            exif[MAKE] = "SecretCam"
            Image.new("RGBA", (10, 10), (1, 2, 3, 4)).save(path, "PNG", pnginfo=info, exif=exif.tobytes())
            original = path.read_bytes()
            self.assertIn(b"SecretPerson", original)
            out = _materialize(path)
            for secret in (b"SecretPerson", b"SecretCam", b"tEXt", b"iTXt", b"eXIf"):
                self.assertNotIn(secret, out)
            with Image.open(io.BytesIO(out)) as img:
                self.assertEqual(img.getpixel((0, 0)), (1, 2, 3, 4))


class StripWebpTests(unittest.TestCase):
    def _photo(self, orientation, **options):
        exif = Image.Exif()
        exif[MAKE], exif[ORIENTATION] = "SecretCam", orientation
        buffer = io.BytesIO()
        Image.new("RGB", (33, 21), (200, 10, 10)).save(
            buffer, "WEBP", exif=exif.tobytes(), xmp=b"<x>SecretXmp</x>", icc_profile=b"profile", **options)
        return buffer.getvalue()

    def test_removes_exif_and_xmp_but_keeps_pixels_profile_and_orientation(self):
        for orientation, options in ((6, {"quality": 80}), (1, {"lossless": True})):
            with tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "shot.webp"
                original = self._photo(orientation, **options)
                self.assertIn(b"SecretCam", original)
                path.write_bytes(original)
                with patch.object(photo_metadata, "_reencode_without_metadata", side_effect=AssertionError):
                    out = _materialize(path)
                self.assertNotIn(b"Secret", out)
                self.assertEqual(struct.unpack("<I", out[4:8])[0], len(out) - 8)
                with Image.open(io.BytesIO(out)) as img, Image.open(io.BytesIO(original)) as before:
                    self.assertEqual(img.info["icc_profile"], b"profile")
                    self.assertEqual(dict(img.getexif()), {ORIENTATION: 6} if orientation == 6 else {})
                    self.assertEqual(img.convert("RGB").tobytes(), before.convert("RGB").tobytes())

    def test_damaged_webp_is_reencoded_instead_of_passed_through(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "shot.webp"
            path.write_bytes(self._photo(6)[:-3])
            with patch.object(photo_metadata, "_reencode_without_metadata", return_value=b"clean") as fallback:
                self.assertEqual(_materialize(path), b"clean")
            fallback.assert_called_once()


class PickupDownloadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.incoming = Path(self.tmp.name)
        (self.incoming / "camera.jpg").write_bytes(_camera_jpeg())
        self.patches = [
            patch.object(config, "INCOMING_DIR", self.incoming),
            patch.dict(pickup_codes.code_to_file, {"ABCDEF": "camera.jpg"}, clear=True),
        ]
        for p in self.patches:
            p.start()
        rate_limits.code_request_log.clear()
        pickup_codes._pickup_fail_log.clear()

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def test_pickup_download_has_no_camera_metadata(self):
        response = TestClient(main.app).get("/api/photo/ABCDEF?dl=1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["content-type"], "image/jpeg")
        self.assertEqual(int(response.headers["content-length"]), len(response.content))
        self.assertIn("attachment", response.headers["content-disposition"])
        self.assertNotIn(b"SecretCam", response.content)
        self.assertNotIn(b"GPSLatitude", response.content)
        # 原檔不變，管理端仍可取得相機原始資料
        self.assertIn(b"SecretCam", (self.incoming / "camera.jpg").read_bytes())


if __name__ == "__main__":
    unittest.main()
