"""取件下載前移除照片中繼資料（EXIF、GPS、XMP、IPTC、相機註解等）。

相機直接放進 incoming/ 的原始檔帶有機型、序號、拍攝時間，部分機種還有 GPS。
這裡不重新編碼影像：只重組檔頭，影像資料從原始檔按位元組原樣串流，畫質不變、
也不必在磁碟多存一份。

- JPEG：保留 JFIF（APP0）、ICC 色彩描述檔（APP2 ICC_PROFILE）、Adobe（APP14）與
  解碼必要的表格；其餘 APPn、註解（COM）以及 EOI 之後的附加資料（多張預覽圖，
  各自帶有 EXIF）全部丟棄。原本的旋轉方向會寫成只含 Orientation 的最小 EXIF，
  避免直拍照片下載後變橫的。
- PNG：丟棄 eXIf、tEXt、zTXt、iTXt、tIME 區塊。
- WebP：只保留影像、色彩描述檔、透明與動畫區塊；旋轉方向同樣寫成最小 EXIF。

解析失敗時改用 Pillow 重新編碼（不帶任何中繼資料），寧可多花一點 CPU，也不把
原始中繼資料送出去。
"""
from __future__ import annotations

import io
import logging
import mmap
import struct
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Tuple, Union

from PIL import ExifTags, Image, ImageOps

from app.config import (
    MAX_UPLOAD_FULL_DECODE_PIXELS, MAX_UPLOAD_JPEG_PIXELS, PHOTO_IMAGE_FORMATS,
    PHOTO_KEEP_WEBP_CHUNKS, PHOTO_STRIP_PNG_CHUNKS, PHOTO_STRIP_REENCODE_JPEG_QUALITY, PHOTO_STRIP_STREAM_CHUNK_BYTES,
)

logger = logging.getLogger(__name__)

# (offset, length) 代表原始檔的一段；bytes 代表新產生的內容
Part = Union[bytes, Tuple[int, int]]

_ORIENTATION_TAG = 0x0112
_SIDEWAYS_ORIENTATIONS = (5, 6, 7, 8)
_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# 沒有長度欄位的 JPEG 標記：SOI、EOI、RSTn、TEM
_JPEG_STANDALONE = {0xD8, 0xD9, 0x01, *range(0xD0, 0xD8)}
_EXIF_HEADER = b"Exif\x00\x00"
_WEBP_EXIF_FLAG = 0x08
_WEBP_METADATA_FLAGS = _WEBP_EXIF_FLAG | 0x04  # EXIF、XMP


class _Unparseable(Exception):
    pass


def read_photo_info(path: Path) -> Dict[str, Any]:
    """後台看大圖用：轉正後的尺寸與相機記錄的拍攝時間（沒有時區，沒有記錄時為 None）。"""
    with open(path, "rb") as fh, Image.open(fh) as image:
        width, height = image.size
        exif = image.getexif()
        if exif.get(_ORIENTATION_TAG) in _SIDEWAYS_ORIENTATIONS:
            width, height = height, width
        raw = exif.get_ifd(ExifTags.IFD.Exif).get(ExifTags.Base.DateTimeOriginal)
    try:
        taken_at = datetime.strptime(str(raw).strip("\x00 "), "%Y:%m:%d %H:%M:%S").isoformat()
    except ValueError:
        taken_at = None
    return {"width": width, "height": height, "taken_at": taken_at}


@dataclass
class CleanedPhoto:
    path: Path
    parts: List[Part]

    @property
    def size(self) -> int:
        return sum(len(p) if isinstance(p, bytes) else p[1] for p in self.parts)

    def iter_bytes(self, still_allowed: Callable[[], bool] = lambda: True) -> Iterator[bytes]:
        """still_allowed：每讀一段之後、送出之前確認仍然可以送；檔案被換掉時中斷，不送出新內容。"""
        with open(self.path, "rb") as fh:
            for part in self.parts:
                if isinstance(part, bytes):
                    yield part
                    continue
                offset, length = part
                fh.seek(offset)
                while length > 0:
                    chunk = fh.read(min(PHOTO_STRIP_STREAM_CHUNK_BYTES, length))
                    if not chunk:
                        return
                    if not still_allowed():
                        raise OSError(f"下載途中照片被換掉或已經停用，已中斷: {self.path.name}")
                    length -= len(chunk)
                    yield chunk


def plan_clean_photo(path: Path) -> CleanedPhoto:
    """回傳去除中繼資料後的檔案組成方式；在 executor 中呼叫（會讀檔）。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(12)
            if head[:2] == b"\xff\xd8":
                return CleanedPhoto(path, _plan_jpeg(path, fh))
            if head[:8] == _PNG_SIGNATURE:
                return CleanedPhoto(path, _plan_png(fh))
            if head[:4] == b"RIFF" and head[8:] == b"WEBP":
                return CleanedPhoto(path, _plan_webp(path, fh))
    except _Unparseable as exc:
        logger.warning("照片中繼資料解析失敗，改為重新編碼後提供下載: %s (%s)", path.name, exc)
    return CleanedPhoto(path, [_reencode_without_metadata(path)])


def _plan_jpeg(path: Path, fh) -> List[Part]:
    size = path.stat().st_size
    if size < 4:
        raise _Unparseable("檔案過短")
    with mmap.mmap(fh.fileno(), 0, access=mmap.ACCESS_READ) as data:
        parts: List[Part] = [(0, 2)]  # SOI
        orientation = None
        exif_inserted = False
        pos = 2
        while True:
            if pos + 4 > size or data[pos] != 0xFF:
                raise _Unparseable(f"位置 {pos} 不是 JPEG 標記")
            marker = data[pos + 1]
            if marker == 0xFF:  # 填充位元組
                pos += 1
                continue
            if marker in _JPEG_STANDALONE:
                raise _Unparseable(f"檔頭出現非預期標記 0x{marker:02X}")
            seg_len = struct.unpack(">H", data[pos + 2:pos + 4])[0]
            if seg_len < 2 or pos + 2 + seg_len > size:
                raise _Unparseable("區段長度錯誤")
            seg_end = pos + 2 + seg_len
            if marker == 0xDA:  # SOS：影像資料開始，一直保留到第一個 EOI
                eoi = data.find(b"\xff\xd9", seg_end)
                if eoi < 0:
                    raise _Unparseable("找不到 EOI")
                if orientation not in (None, 1) and not exif_inserted:
                    parts.insert(_after_jfif(parts, data), _orientation_app1(orientation))
                parts.append((pos, eoi + 2 - pos))
                return _merge_ranges(parts)
            payload = bytes(data[pos + 4:min(seg_end, pos + 4 + 14)])
            if marker == 0xE1 and orientation is None and payload.startswith(b"Exif\x00\x00"):
                orientation = _exif_orientation(bytes(data[pos + 4:seg_end]))
            if _keep_jpeg_segment(marker, payload):
                parts.append((pos, seg_end - pos))
            pos = seg_end


def _keep_jpeg_segment(marker: int, payload: bytes) -> bool:
    if marker == 0xE0:  # APP0 JFIF / JFXX
        return payload.startswith((b"JFIF\x00", b"JFXX\x00"))
    if marker == 0xE2:  # APP2：只留 ICC（MPF 多圖索引會指向已丟棄的附加資料）
        return payload.startswith(b"ICC_PROFILE\x00")
    if marker == 0xEE:  # APP14 Adobe：影響色彩轉換，不能丟
        return payload.startswith(b"Adobe")
    if 0xE0 <= marker <= 0xEF or marker == 0xFE:  # 其他 APPn 與 COM
        return False
    return True  # DQT、DHT、SOFn、DRI 等解碼所需區段


def _after_jfif(parts: List[Part], data) -> int:
    """EXIF 依慣例放在 JFIF 之後；第一個保留區段是 APP0 時插在它後面。"""
    if len(parts) > 1 and isinstance(parts[1], tuple) and data[parts[1][0] + 1] == 0xE0:
        return 2
    return 1


def _exif_orientation(app1_payload: bytes):
    try:
        exif = Image.Exif()
        exif.load(app1_payload)
        value = exif.get(_ORIENTATION_TAG)
    except Exception:
        return None
    return value if isinstance(value, int) and 1 <= value <= 8 else None


def _orientation_exif(orientation: int) -> bytes:
    """只含旋轉方向的 EXIF（TIFF 內容，不含 Exif 檔頭；Pillow 的輸出有沒有檔頭依版本而定）。"""
    exif = Image.Exif()
    exif[_ORIENTATION_TAG] = orientation
    return exif.tobytes().removeprefix(_EXIF_HEADER)


def _orientation_app1(orientation: int) -> bytes:
    body = _EXIF_HEADER + _orientation_exif(orientation)  # 檔頭重複時瀏覽器讀不到方向，直拍照片會變橫的
    return b"\xff\xe1" + struct.pack(">H", len(body) + 2) + body


def _plan_png(fh) -> List[Part]:
    parts: List[Part] = [(0, 8)]
    pos = 8
    while True:
        fh.seek(pos)
        header = fh.read(8)
        if len(header) < 8:
            raise _Unparseable("PNG 在 IEND 前結束")
        length, ctype = struct.unpack(">I4s", header)
        chunk_total = 12 + length
        if ctype not in PHOTO_STRIP_PNG_CHUNKS:
            parts.append((pos, chunk_total))
        pos += chunk_total
        if ctype == b"IEND":
            return _merge_ranges(parts)


def _plan_webp(path: Path, fh) -> List[Part]:
    size = path.stat().st_size
    parts: List[Part] = []
    header_index = None  # VP8X 的位置：旗標要和留下的區塊一致
    orientation = None
    pos = 12
    while pos < size:
        fh.seek(pos)
        header = fh.read(8)
        if len(header) < 8:
            raise _Unparseable("WebP 區塊檔頭不完整")
        kind, length = struct.unpack("<4sI", header)
        total = 8 + length + (length & 1)
        if pos + 8 + length > size:
            raise _Unparseable("WebP 區塊長度錯誤")
        if kind == b"EXIF":
            payload = fh.read(length)
            orientation = _exif_orientation(_EXIF_HEADER + payload.removeprefix(_EXIF_HEADER))
        elif kind == b"VP8X":
            flags = fh.read(length)
            if length < 10:
                raise _Unparseable("VP8X 區塊過短")
            header_index = len(parts)
            parts.append(header + bytes([flags[0] & ~_WEBP_METADATA_FLAGS]) + flags[1:] + b"\0" * (length & 1))
        elif kind in PHOTO_KEEP_WEBP_CHUNKS:
            parts.append((pos, 8 + length))
            if length & 1:
                parts.append(b"\0")  # 補齊用位元組自己寫，原檔最後一個區塊可能沒有
        pos += total
    if not parts:
        raise _Unparseable("WebP 沒有影像區塊")
    if orientation not in (None, 1) and header_index is not None:
        chunk = parts[header_index]
        parts[header_index] = chunk[:8] + bytes([chunk[8] | _WEBP_EXIF_FLAG]) + chunk[9:]
        body = _orientation_exif(orientation)
        parts.append(struct.pack("<4sI", b"EXIF", len(body)) + body + b"\0" * (len(body) & 1))
    body_size = 4 + sum(len(part) if isinstance(part, bytes) else part[1] for part in parts)
    return [struct.pack("<4sI4s", b"RIFF", body_size, b"WEBP"), *parts]


def _merge_ranges(parts: List[Part]) -> List[Part]:
    merged: List[Part] = []
    for part in parts:
        last = merged[-1] if merged else None
        if isinstance(part, tuple) and isinstance(last, tuple) and last[0] + last[1] == part[0]:
            merged[-1] = (last[0], last[1] + part[1])
        else:
            merged.append(part)
    return merged


def open_image(content: bytes, formats: Tuple[str, ...]) -> Image.Image:
    """只用指定格式的解碼器開檔，並在解碼前檢查像素數；不符時拋出 ValueError。"""
    try:
        img = Image.open(io.BytesIO(content), formats=formats)
    except Exception as exc:  # Pillow 對損壞或超大檔案會拋出多種例外
        raise ValueError("檔案不是有效的圖片，或格式不支援") from exc
    limit = MAX_UPLOAD_JPEG_PIXELS if img.format in ("JPEG", "MPO") else MAX_UPLOAD_FULL_DECODE_PIXELS
    if img.width * img.height > limit:
        img.close()
        raise ValueError(f"圖片像素過大（上限 {limit // 1_000_000} 百萬像素）")
    return img


def validate_photo(content: bytes) -> None:
    """收照片前完整讀取一次，確認真的是照片而且沒有缺少後半段（否則客人取件時才發現打不開）。"""
    with open_image(content, PHOTO_IMAGE_FORMATS) as img:
        try:
            img.verify()
        except Exception as exc:
            raise ValueError("檔案不是有效的 JPG／PNG／WebP 照片") from exc
    with open_image(content, PHOTO_IMAGE_FORMATS) as img:  # verify() 之後必須重新開啟
        try:
            img.draft("RGB", (img.width // 8, img.height // 8))  # JPEG 縮小解碼省記憶體，仍會讀完整個檔案
            img.load()
        except Exception as exc:
            raise ValueError("照片檔案不完整，請重新傳送這張照片") from exc


def _reencode_without_metadata(path: Path) -> bytes:
    with Image.open(io.BytesIO(path.read_bytes())) as img:
        img.load()
        fmt = img.format if img.format in ("PNG", "WEBP") else "JPEG"
        img = ImageOps.exif_transpose(img)
        if fmt == "JPEG" and img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        buf = io.BytesIO()
        if fmt == "JPEG":
            img.save(buf, "JPEG", quality=PHOTO_STRIP_REENCODE_JPEG_QUALITY)
        elif fmt == "WEBP":
            img.save(buf, "WEBP", quality=PHOTO_STRIP_REENCODE_JPEG_QUALITY, exif=b"", xmp=b"")
        else:
            img.save(buf, "PNG")
    return buf.getvalue()
