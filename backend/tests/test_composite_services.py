import io
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image, ImageDraw

from app.services import composite_service, template_service


def _template_png(size=(300, 500), holes=((20, 30, 120, 90), (160, 200, 100, 150))) -> bytes:
    img = Image.new("RGBA", size, (10, 20, 30, 255))
    draw = ImageDraw.Draw(img)
    for x, y, w, h in holes:
        draw.rectangle([x, y, x + w - 1, y + h - 1], fill=(0, 0, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


class TemplateDetectionTests(unittest.TestCase):
    def test_detects_slots_sorted_top_to_bottom(self):
        slots = template_service.detect_transparent_slots(_template_png())
        self.assertEqual(slots, [
            {"slot_id": 1, "x": 20, "y": 30, "width": 120, "height": 90},
            {"slot_id": 2, "x": 160, "y": 200, "width": 100, "height": 150},
        ])

    def test_ignores_tiny_noise_and_keeps_l_shape_as_one_slot(self):
        img = Image.new("RGBA", (200, 200), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([10, 10, 109, 59], fill=(0, 0, 0, 0))
        draw.rectangle([10, 60, 59, 159], fill=(0, 0, 0, 0))
        draw.rectangle([150, 150, 154, 154], fill=(0, 0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        slots = template_service.detect_transparent_slots(buf.getvalue())
        self.assertEqual(slots, [{"slot_id": 1, "x": 10, "y": 10, "width": 100, "height": 150}])

    def test_rejects_non_png(self):
        buf = io.BytesIO()
        Image.new("RGB", (10, 10)).save(buf, format="JPEG")
        with self.assertRaises(ValueError):
            template_service.detect_transparent_slots(buf.getvalue())


class CompositeTests(unittest.TestCase):
    def test_photo_fills_slot_without_gaps_and_template_overlays(self):
        tpl = template_service.open_template(_template_png())
        slots = template_service.detect_transparent_slots(_template_png())
        photo = Image.new("RGB", (400, 100), (255, 0, 0))
        out = composite_service.compose(tpl, slots, {1: photo})
        self.assertEqual(out.size, (300, 500))
        self.assertEqual(out.getpixel((30, 40)), (255, 0, 0))
        self.assertEqual(out.getpixel((30, 115)), (255, 0, 0))
        self.assertEqual(out.getpixel((5, 5)), (10, 20, 30))
        self.assertEqual(out.getpixel((200, 250)), (255, 255, 255))

    def test_decode_rejects_garbage(self):
        with self.assertRaises(ValueError):
            composite_service.decode_photo(b"not an image")


class MirroredRowsTests(unittest.TestCase):
    HOLES = tuple((x, y, 80, 60) for y in (20, 120, 220, 320) for x in (10, 210))

    def test_two_column_layout_needs_one_photo_per_row(self):
        slots = template_service.detect_transparent_slots(_template_png((300, 420), self.HOLES))
        self.assertEqual(len(slots), 8)
        self.assertTrue(template_service.looks_mirrored(slots))
        groups = template_service.photo_groups({"slots": slots, "mirror_rows": True})
        self.assertEqual([len(g) for g in groups], [2, 2, 2, 2])
        self.assertEqual([g[0]["x"] for g in groups], [10] * 4)
        self.assertEqual(len(template_service.photo_groups({"slots": slots})), 8)

    def test_single_column_is_not_mirrored(self):
        slots = template_service.detect_transparent_slots(_template_png((300, 420), self.HOLES[::2]))
        self.assertFalse(template_service.looks_mirrored(slots))


class EdgeFilterTests(unittest.TestCase):
    def test_edge_connected_transparent_region_is_dropped_when_inner_slots_exist(self):
        img = Image.new("RGBA", (300, 300), (0, 0, 0, 255))
        draw = ImageDraw.Draw(img)
        draw.rectangle([50, 50, 149, 149], fill=(0, 0, 0, 0))
        draw.rectangle([0, 250, 299, 299], fill=(0, 0, 0, 0))  # 底部整條透明留白
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        slots = template_service.detect_transparent_slots(buf.getvalue())
        self.assertEqual(slots, [{"slot_id": 1, "x": 50, "y": 50, "width": 100, "height": 100}])

    def test_full_bleed_slot_is_kept_when_nothing_else_detected(self):
        img = Image.new("RGBA", (200, 200), (0, 0, 0, 255))
        ImageDraw.Draw(img).rectangle([0, 0, 199, 99], fill=(0, 0, 0, 0))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        slots = template_service.detect_transparent_slots(buf.getvalue())
        self.assertEqual(len(slots), 1)


def _jpeg_bytes(size, color=(128, 128, 128), quality=85) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


class DecodeForSlotTests(unittest.TestCase):
    def test_cover_shrinks_but_still_covers_slot(self):
        photo = composite_service.decode_photo(_jpeg_bytes((4000, 1000)), cover=(200, 200))
        self.assertGreaterEqual(photo.width, 200)
        self.assertGreaterEqual(photo.height, 200)
        self.assertLessEqual(photo.height, 260)  # 縮小解碼後只比目標略大，不是原尺寸

    def test_cover_never_upscales_small_photo(self):
        photo = composite_service.decode_photo(_jpeg_bytes((300, 200)), cover=(1200, 1600))
        self.assertEqual(photo.size, (300, 200))

    def test_png_over_full_decode_limit_is_rejected(self):
        buf = io.BytesIO()
        Image.new("RGB", (100, 100)).save(buf, format="PNG")
        with patch.object(composite_service, "COMPOSITE_MAX_FULL_DECODE_PIXELS", 5_000):
            with self.assertRaises(ValueError):
                composite_service.decode_photo(buf.getvalue(), cover=(50, 50))

    def test_photo_pixels_reads_header_only(self):
        self.assertEqual(composite_service.photo_pixels(_jpeg_bytes((64, 32))), 2048)
        with self.assertRaises(ValueError):
            composite_service.photo_pixels(b"garbage")


_PEAK_RSS_SCRIPT = r"""
import sys
from pathlib import Path
from app.services import composite_service
data = Path(sys.argv[1]).read_bytes()
photos = [composite_service.decode_photo(data, cover=(1200, 1600)) for _ in range(4)]
# VmHWM 是這個行程的記憶體峰值；ru_maxrss 在 Linux 會沿用 fork 前父行程的值，不能用
status = Path("/proc/self/status").read_text()
print(int(next(line.split()[1] for line in status.splitlines() if line.startswith("VmHWM:"))) // 1024)
"""


@unittest.skipUnless(sys.platform.startswith("linux"), "需要 Linux 的 /proc/self/status")
class DecodeMemoryTests(unittest.TestCase):
    def test_four_50mp_photos_stay_far_below_full_decode_memory(self):
        # 4 張 5,000 萬像素照片完整解碼約需 600 MB 以上；縮小解碼應只需要一小部分
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "big.jpg"
            path.write_bytes(_jpeg_bytes((7000, 7100), quality=10))
            backend_dir = Path(__file__).resolve().parents[1]
            env = {**os.environ, "PYTHONPATH": str(backend_dir)}
            out = subprocess.run(
                [sys.executable, "-c", _PEAK_RSS_SCRIPT, str(path)],
                capture_output=True, text=True, timeout=120, cwd=backend_dir, env=env, check=True,
            ).stdout
        peak_mb = int(out.strip().splitlines()[-1])
        self.assertLess(peak_mb, 250, f"peak RSS {peak_mb} MB")



class TemplateEditorModelTests(unittest.TestCase):
    def test_over_layer_photo_is_drawn_on_top_of_opaque_template(self):
        tpl = template_service.open_template(_template_png())
        slots = [
            {"slot_id": 1, "x": 20, "y": 30, "width": 120, "height": 90},
            {"slot_id": 2, "x": 200, "y": 400, "width": 50, "height": 50, "layer": "over"},
        ]
        red, blue = Image.new("RGB", (10, 10), (255, 0, 0)), Image.new("RGB", (10, 10), (0, 0, 255))
        out = composite_service.compose(tpl, slots, {1: red, 2: blue})
        self.assertEqual(out.getpixel((30, 40)), (255, 0, 0))
        self.assertEqual(out.getpixel((220, 420)), (0, 0, 255))   # 不透明處，但照片蓋在模板上
        self.assertEqual(out.getpixel((5, 5)), (10, 20, 30))

    def test_photo_numbers_define_groups_and_order(self):
        tpl = {"slots": [
            {"slot_id": 1, "x": 0, "y": 0, "width": 10, "height": 10, "photo": 2},
            {"slot_id": 2, "x": 20, "y": 0, "width": 10, "height": 10, "photo": 1},
            {"slot_id": 3, "x": 40, "y": 0, "width": 10, "height": 10, "photo": 2},
        ], "mirror_rows": False}
        groups = template_service.photo_groups(tpl)
        self.assertEqual([[s["slot_id"] for s in g] for g in groups], [[2], [1, 3]])

    def test_legacy_slots_without_photo_keep_mirror_behaviour(self):
        slots = [
            {"slot_id": 1, "x": 0, "y": 0, "width": 10, "height": 10},
            {"slot_id": 2, "x": 20, "y": 0, "width": 10, "height": 10},
        ]
        self.assertEqual(len(template_service.photo_groups({"slots": slots, "mirror_rows": True})), 1)
        self.assertEqual(len(template_service.photo_groups({"slots": slots, "mirror_rows": False})), 2)

    def test_scale_slots_follows_new_size_and_stays_inside(self):
        slots = [{"slot_id": 1, "x": 100, "y": 50, "width": 200, "height": 100, "layer": "over", "photo": 1}]
        scaled = template_service.scale_slots(slots, (400, 200), (200, 100))
        self.assertEqual(scaled, [{"slot_id": 1, "x": 50, "y": 25, "width": 100, "height": 50, "layer": "over", "photo": 1}])
        clamped = template_service.scale_slots([{"slot_id": 1, "x": 390, "y": 0, "width": 10, "height": 10}], (400, 200), (401, 200))
        self.assertLessEqual(clamped[0]["x"] + clamped[0]["width"], 401)
