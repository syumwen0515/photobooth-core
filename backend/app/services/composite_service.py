"""照片 + 模板合成：所有函式皆為同步 CPU 工作，呼叫端需以 run_in_executor 包裝。"""

import io
import math
from typing import Dict, List, Optional, Tuple

from PIL import Image, ImageOps

from app.config import (
    COMPOSITE_DEFAULT_POSITION,
    COMPOSITE_IMAGE_FORMATS,
    COMPOSITE_JPEG_QUALITY,
    COMPOSITE_MAX_FULL_DECODE_PIXELS,
    COMPOSITE_MAX_PHOTO_PIXELS,
)

# 支援縮小解碼（DCT scaling）的格式；MPO 是部分手機的多圖 JPEG
_DRAFT_FORMATS = ("JPEG", "MPO")


def photo_pixels(image_bytes: bytes) -> int:
    """只讀檔頭取得原始像素數，不解碼；無效圖片拋出 ValueError。"""
    try:
        with Image.open(io.BytesIO(image_bytes), formats=COMPOSITE_IMAGE_FORMATS) as img:
            return img.width * img.height
    except Exception as e:
        raise ValueError(f"無法讀取照片: {e}") from e


def decode_photo(image_bytes: bytes, cover: Optional[Tuple[int, int]] = None) -> Image.Image:
    """讀取照片並正規化為 RGB；無效或過大時拋出 ValueError。

    指定 cover=(寬, 高) 時，照片會縮到「剛好仍能完整蓋住這個尺寸」：JPEG 在解碼當下就縮小
    （最多 1/8），解碼後再縮到目標大小。記憶體用量取決於槽位大小而不是原圖像素，
    高階手機的原圖不會在記憶體裡展開成原尺寸。
    """
    try:
        img = Image.open(io.BytesIO(image_bytes), formats=COMPOSITE_IMAGE_FORMATS)
        width, height = img.size
        if width * height > COMPOSITE_MAX_PHOTO_PIXELS:
            raise ValueError("照片像素過大")
        if cover is not None and img.format in _DRAFT_FORMATS:
            # EXIF 可能把照片轉 90°：用短邊對長邊估算，轉向後兩邊仍不小於目標
            need = min(1.0, max(cover) / max(1, min(width, height)))
            img.draft("RGB", (math.ceil(width * need), math.ceil(height * need)))
        elif width * height > COMPOSITE_MAX_FULL_DECODE_PIXELS:
            raise ValueError("照片像素過大")
        img = ImageOps.exif_transpose(img)
        if cover is not None:
            scale = max(cover[0] / img.width, cover[1] / img.height)
            if scale < 1:
                size = (max(1, math.ceil(img.width * scale)), max(1, math.ceil(img.height * scale)))
                img = img.resize(size, Image.LANCZOS, reducing_gap=3.0)
        return img.convert("RGB")
    except ValueError:
        raise
    except Exception as e:
        raise ValueError(f"無法讀取照片: {e}") from e


def compose(
    template: Image.Image,
    slots: List[Dict[str, int]],
    photos: Dict[int, Image.Image],
    positions: Optional[Dict[int, Tuple[float, float]]] = None,
) -> Image.Image:
    """將 photos（slot_id → RGB）等比例放大至完整填滿槽位（不變形、不留白，超出部分裁切）後貼入。

    positions（slot_id → (x, y)，0～1）決定超出部分裁掉哪一邊，與 CSS object-position 的百分比相同；
    沒有指定時置中裁切。

    一般槽位（layer 未設或 "under"）貼在模板下方，由模板 Alpha 覆蓋；layer 為 "over" 的槽位
    在模板疊上後才貼，照片蓋在模板上（給畫在模板不透明處的相片框用）。未提供照片的槽位保持空白。
    """
    template = template.convert("RGBA")
    canvas = Image.new("RGBA", template.size, (255, 255, 255, 255))

    def paste(slot: Dict[str, int]) -> None:
        photo = photos.get(slot["slot_id"])
        if photo is None:
            return
        fitted = ImageOps.fit(
            photo, (slot["width"], slot["height"]), Image.LANCZOS,
            centering=(positions or {}).get(slot["slot_id"], COMPOSITE_DEFAULT_POSITION),
        )
        canvas.paste(fitted.convert("RGBA"), (slot["x"], slot["y"]))

    for slot in slots:
        if slot.get("layer") != "over":
            paste(slot)
    canvas.alpha_composite(template)
    for slot in slots:
        if slot.get("layer") == "over":
            paste(slot)
    return canvas.convert("RGB")


def encode_jpeg(img: Image.Image) -> bytes:
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=COMPOSITE_JPEG_QUALITY, optimize=True)
    return buf.getvalue()
