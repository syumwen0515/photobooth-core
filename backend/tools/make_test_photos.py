"""建立合成的測試照片，並模擬相機 FTP 與後製軟體把它們放進測試安裝的 incoming。照片不含任何真人或活動內容。

    python tools/make_test_photos.py make --temp <空的測試資料夾> --formal-storage <正式 storage> --count 30 --prefix A
    python tools/make_test_photos.py send --from <make 印出的照片資料夾> --storage <測試安裝的 storage> --formal-storage <正式 storage> --mode chunked

不在正式 storage 建立任何照片：send 只接受先用 acceptance.py mark-test-install 標記、而且和正式 storage 分開的測試安裝。
不刪除 incoming 裡的任何檔案；make 建立的照片用 acceptance.py clean 刪除。
"""

import argparse
import contextlib
import json
import re
import shutil
import sys
import time
from io import BytesIO
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import acceptance  # noqa: E402
import acceptance_files  # noqa: E402
import acceptance_rules as rules  # noqa: E402
from acceptance_files import Held, NotSameError, write_all  # noqa: E402

MAX_COUNT, MAX_MB = 20_000, 50.0
MANIFEST = "manifest.json"
CHUNK = 256 * 1024
_MADE = re.compile(r"[A-Za-z0-9]{1,20}-\d{3,5}")  # make 產生的名稱
_TARGET = re.compile(r"[^\\/:*?\"<>|\x00-\x1f]{1,200}\.jpe?g", re.I)  # incoming 裡的單一檔名
MODES = {
    "normal": "整份寫入最後的檔名",
    "chunked": "邊傳邊寫，和相機 FTP 相同",
    "stop": "傳到一半就停止，留下不完整的檔案",
    "restart": "傳到一半停止 5 秒，再從頭寫一次完整的內容",
    "same-name": "使用已經存在的檔名，要求主機不覆蓋（另外編號）",
    "overwrite": "覆寫已經存在的同名照片，和後製軟體相同",
    "temp-rename": "先寫成 .tmp，完成後才改成最後的檔名",
}


def draw(number: int, label: str, megabytes: float) -> bytes:
    """大約指定大小、印有大字編號的 JPEG。"""
    from PIL import Image, ImageDraw, ImageFont
    side = max(320, int((megabytes * 1024 * 1024 * 2.6) ** 0.5))  # 大部分是真正的影像：提供下載時會移除補上的註解，補太多就量不到這個大小
    picture = Image.effect_noise((side, side * 2 // 3 + 1), 48).convert("RGB")
    band = Image.new("RGB", (side, side // 4), [(200, 40, 40), (40, 110, 200), (30, 140, 70), (150, 60, 170)][number % 4])
    ImageDraw.Draw(band).text((side // 20, side // 24), label, fill="white", font=ImageFont.load_default(side // 7))
    picture.paste(band, (0, side // 5))
    buffer = BytesIO()
    picture.save(buffer, "JPEG", quality=94)
    return pad(buffer.getvalue(), int(megabytes * 1024 * 1024))


def pad(content: bytes, size: int) -> bytes:
    """用註解區段補到指定大小，放在影像資料之前：傳到一半的檔案一定缺少影像，不會剛好是一張完整的照片。"""
    filling = bytearray()
    while (missing := size - len(content) - len(filling)) >= 4:
        length = min(missing, 65_537)
        filling += b"\xff\xfe" + (length - 2).to_bytes(2, "big") + b" " * (length - 4)
    return content[:2] + bytes(filling) + content[2:]


def budget(count: int, megabytes: float) -> acceptance.Budget:
    total = int(count * max(megabytes, 0.1) * 1.3 * 1024 * 1024)
    return acceptance.Budget(count + 2, total, 0, 50_000, count * max(megabytes, 0.1) * 0.15, total)


def _make(args: argparse.Namespace) -> int:
    base = acceptance.real_folder(args.temp, "測試資料夾")
    acceptance.require_separate(base, args.formal_storage)
    rows = budget(args.count, args.size_mb).describe(base, args.reserve_gb)
    acceptance.show_budget(rows)
    if not rows["空間足夠"]:
        raise acceptance.LowSpaceError("磁碟空間不足，沒有建立任何照片")
    if args.dry_run:
        return 0
    space = acceptance.Workspace(base, "photos", args.formal_storage)
    watch = _watch(base, args.reserve_gb)
    made: List[str] = []
    try:
        with Held(space.folder) as folder:
            for number in range(1, args.count + 1):
                name = f"{args.prefix}-{number:03d}"
                try:
                    content = draw(number, name, args.size_mb)
                    watch.need(len(content))  # 一開始就不夠時，連第一張都不寫
                    with folder.create(f"{name}.jpg") as file:
                        write_all(file, content, CHUNK, watch.need)
                except acceptance.LowSpaceError:
                    print(f"⚠ 剩餘空間低於安全保留，建立 {len(made)} 張後停止", file=sys.stderr)
                    break
                made.append(name)
            with folder.create(MANIFEST) as file:
                file.write(json.dumps({"names": made, "size_mb": args.size_mb}).encode())
    except BaseException:
        space.close(keep=True)
        raise
    print(f"已建立 {len(made)} 張，在：{space.folder}\n用完後執行 tools/acceptance.py clean --temp <測試資料夾> --yes 刪除")
    return 0 if len(made) == args.count else acceptance.NO_SPACE


def _watch(folder: Path, reserve_gb: float) -> acceptance.DiskWatch:
    return acceptance.DiskWatch(folder, acceptance.reserve_bytes(shutil.disk_usage(folder).total, reserve_gb))


def manifest(source: Held) -> List[str]:
    """make 建立的照片名稱。紀錄檔可能被改過，所以只接受 make 會產生的名稱，不接受任何路徑。"""
    try:
        with source.open(MANIFEST) as file:
            names = json.loads(file.read(2_000_000))["names"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise acceptance.UnsafePathError("照片的紀錄檔讀不到或格式不正確，沒有傳送") from error
    if not isinstance(names, list) or not 0 < len(names) <= MAX_COUNT or len(set(map(str, names))) != len(names) \
            or not all(isinstance(name, str) and _MADE.fullmatch(name) for name in names):
        raise acceptance.UnsafePathError("照片的紀錄檔含有不是這個工具建立的名稱，沒有傳送")
    return names


class Sender:
    """把照片放進 folder（已經拿住的 incoming）。覆寫時先確認是同一個一般檔案才改變內容，不跟隨連結。"""

    def __init__(self, folder: Held, watch: acceptance.DiskWatch) -> None:
        self.folder, self.watch = folder, watch

    def _fill(self, file: Any, content: bytes, seconds: float) -> None:
        """分段寫入，總共花大約 seconds 秒；每一段之前確認剩餘空間。"""
        parts = max(1, (len(content) + CHUNK - 1) // CHUNK)
        write_all(file, content, CHUNK, self.watch.need, lambda _size: time.sleep(seconds / parts))

    def _replace(self, name: str, content: bytes, seconds: float, same: Optional[Tuple[int, int]] = None) -> None:
        try:
            with self.folder.open(name, write=True, same=same) as file:
                self.watch.need(len(content))  # 清空之前就確認放得下
                file.truncate(0)
                self._fill(file, content, seconds)
        except FileNotFoundError as error:
            raise acceptance.AcceptanceError("找不到要覆寫的照片。系統收到照片後會改名，請用 --target 指定現在的檔名") from error
        except NotSameError as error:
            raise acceptance.UnsafePathError(f"{error}，沒有覆寫") from error

    def send(self, name: str, content: bytes, mode: str, seconds: float) -> Tuple[str, float]:
        """放一張照片；回傳實際使用的檔名，以及最後一次寫入的時間。"""
        folder = self.folder
        self.watch.need(len(content))
        if mode == "overwrite":
            self._replace(name, content, seconds)
            return name, time.time()
        target = name
        if mode == "same-name":
            number = 1
            while folder.exists(target):
                target, number = f"{Path(name).stem}({number}){Path(name).suffix}", number + 1
        part = f"{target}.tmp" if mode == "temp-rename" else target
        try:
            if folder.exists(target):
                raise FileExistsError
            with folder.create(part) as file:
                mine = folder.created(part, file)
                if mode in ("stop", "restart"):
                    self._fill(file, content[:len(content) // 2], seconds / 2)
                else:
                    self._fill(file, content, 0 if mode == "normal" else seconds)
            if mode == "temp-rename":
                folder.rename_new(part, target, mine)
        except FileExistsError as error:
            raise acceptance.AcceptanceError("incoming 已經有相同的檔名，沒有覆寫。要測試同名請用 same-name 或 overwrite") from error
        except NotSameError as error:
            raise acceptance.UnsafePathError(f"{error}，已停止傳送") from error
        if mode == "restart":
            # POSIX：開著原本的檔案，識別資料才不會在這 5 秒被新的檔案重複使用。Windows 不會重複使用，而且開著會讓系統不能改名
            with contextlib.nullcontext() if acceptance_files.WINDOWS else folder.open(target, same=mine):
                time.sleep(5)
                self._replace(target, content, seconds, mine)
        return target, time.time()


SCHEMA = {
    "傳送方式": acceptance.OneOf(*MODES.values()), "張數": acceptance.number, "完成的張數": acceptance.number,
    "每張間隔秒": acceptance.number, "每張傳送秒": acceptance.number, "全部傳送秒": acceptance.number,
    "每張開始到寫完的毫秒": [acceptance.number],
    "項目結果": [{"編號": acceptance.OneOf(*rules.CASES), "情境": acceptance.Text(60), "判定": acceptance.OneOf(rules.UNDECIDED), "說明": acceptance.Text(100)}],
}


def _send(args: argparse.Namespace) -> int:
    source_folder = acceptance.real_folder(args.source, "照片資料夾")
    storage = acceptance.test_storage(args.storage, args.formal_storage)
    incoming_folder = acceptance.real_folder(storage / "incoming", "測試安裝的 incoming")
    with Held(source_folder) as source, Held(storage) as owner, Held(incoming_folder, owner) as incoming:
        mark = acceptance.read_mark(source_folder, "work")
        if mark is None or mark["tool"] != "photos":
            raise acceptance.UnsafePathError("只能傳送 make 建立的照片，不能傳送其他資料夾的照片")
        try:  # 掛載點看起來是一般的資料夾，裡面卻可能是正式的照片
            owner.require_same_mount(incoming)
        except NotSameError as error:
            raise acceptance.UnsafePathError("測試安裝的 incoming 是掛載點，或無法確認，沒有傳送") from error
        for formal in args.formal_storage:
            acceptance.refuse_overlap(incoming_folder, {"指定的正式 storage": formal, "正式的 incoming": formal / "incoming"})
        # 拿住之後再確認一次：之後寫入的就是這裡確認過的資料夾
        if acceptance.test_storage(args.storage, args.formal_storage) != storage or not (source.at_path() and owner.at_path() and incoming.at_path()):
            raise acceptance.UnsafePathError("資料夾在檢查途中被調換，沒有傳送")
        return _deliver(args, source, incoming)


def _photo(source: Held, name: str) -> bytes:
    try:
        with source.open(name) as file:
            return file.read()
    except OSError as error:
        raise acceptance.UnsafePathError(f"照片不是 make 建立的一般檔案（{type(error).__name__}），已停止傳送") from error


def _deliver(args: argparse.Namespace, source: Held, incoming: Held) -> int:
    names = [f"{name}.jpg" for name in manifest(source)][args.skip:][:args.count]
    if not names:
        raise acceptance.AcceptanceError("沒有可以傳送的照片")
    watch = _watch(incoming.path, args.reserve_gb)
    try:
        each = [int(args.edited_mb * 1.3 * 1024 * 1024)] * len(names) if args.mode == "overwrite" else [source.info(name).st_size for name in names]
    except OSError as error:
        raise acceptance.UnsafePathError("紀錄檔列出的照片不存在，沒有傳送") from error
    if not watch.room(sum(each) * 2):  # 系統收到後另外產生縮圖，並可能暫時有兩份
        raise acceptance.LowSpaceError("磁碟空間不足，沒有傳送")
    sender = Sender(incoming, watch)
    report = acceptance.Report("make_test_photos", args, f"{len(names)} 張", {
        "每張間隔秒": args.interval, "每張傳送秒": args.seconds, **({"覆寫的新內容 MB": args.edited_mb} if args.mode == "overwrite" else {})})
    began, stopped = time.monotonic(), False
    sent: List[str] = []
    times: List[float] = []
    for name in names:
        start = time.monotonic()
        content = _photo(source, name)
        as_name = args.target or (f"{args.rename}{name}" if args.rename else name)
        if args.mode == "overwrite":  # 內容和原本不同，和重新輸出的成品一樣
            content = draw(int(Path(name).stem.rsplit("-", 1)[1]) + 1, f"{Path(name).stem} v2", args.edited_mb)
        try:
            used, finished = sender.send(as_name, content, args.mode, args.seconds)
        except acceptance.LowSpaceError as error:
            print(f"⚠ {error}，傳送 {len(sent)} 張後停止", file=sys.stderr)
            stopped = True
            break
        sent.append(used)
        times.append(round((time.monotonic() - start) * 1000, 1))
        print(f"{time.strftime('%H:%M:%S', time.localtime(finished))} {used}")
        time.sleep(args.interval)
    print(f"傳送 {len(sent)} 張（{MODES[args.mode]}）")
    if args.report:
        content_: Dict[str, object] = {
            "傳送方式": MODES[args.mode], "張數": len(names), "完成的張數": len(sent), "每張間隔秒": args.interval, "每張傳送秒": args.seconds,
            "全部傳送秒": round(time.monotonic() - began, 1), "每張開始到寫完的毫秒": times,
            "項目結果": [{"編號": args.case, "情境": rules.SENT, "判定": rules.UNDECIDED, "說明": "只完成傳送；結果要到後台確認，並用 pickup_state.py 比對"}]}
        lines = [f"傳送方式：{MODES[args.mode]}", f"完成 {len(sent)} 張，共 {len(names)} 張", "只完成傳送，不代表案例通過"]
        for path in report.save(args.report, content_, SCHEMA, lines, formal=args.formal_storage):
            print(f"報告：{path}")
    return acceptance.NO_SPACE if stopped else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="建立與傳送合成的測試照片")
    sub = parser.add_subparsers(dest="command", required=True)
    make = sub.add_parser("make", help="在獨立的測試資料夾建立印有編號的照片")
    make.add_argument("--temp", type=Path, required=True, help="空的測試資料夾")
    make.add_argument("--count", type=int, default=30)
    make.add_argument("--size-mb", type=float, default=8)
    make.add_argument("--prefix", type=acceptance.run_name, default="A", help="檔名開頭；不同場次要測相同編號時用相同的開頭")
    make.add_argument("--dry-run", action="store_true", help="只列出需要多少空間與時間")
    send = sub.add_parser("send", help="把照片放進測試安裝的 incoming")
    send.add_argument("--from", dest="source", type=Path, required=True)
    send.add_argument("--storage", type=Path, required=True, help="已標記的測試安裝的 storage")
    send.add_argument("--mode", choices=list(MODES), default="chunked", help="；".join(f"{name} {text}" for name, text in MODES.items()))
    send.add_argument("--count", type=int, default=MAX_COUNT, help="只傳前幾張")
    send.add_argument("--skip", type=int, default=0, help="略過前幾張")
    send.add_argument("--interval", type=float, default=1, help="兩張之間隔幾秒")
    send.add_argument("--seconds", type=float, default=1, help="每張花幾秒傳完")
    send.add_argument("--rename", type=acceptance.run_name, help="檔名前面加上這段文字，模擬後製輸出的新檔名")
    send.add_argument("--target", help="覆寫模式：照片現在的檔名（系統收到後會改名）；只處理一張")
    send.add_argument("--edited-mb", type=float, default=1, help="覆寫模式的新內容大小")
    acceptance.add_report_options(send, "C1")
    for command in (make, send):
        acceptance.add_safety_options(command)
        command.add_argument("--reserve-gb", type=float, default=acceptance.MIN_RESERVE_GB, help="至少保留多少磁碟空間；只能比預設更多")
    args = parser.parse_args()
    if not args.formal_storage:
        parser.error("必須用 --formal-storage 指定正式的 storage，才能確認測試照片和它分開")
    if not 1 <= args.count <= MAX_COUNT:
        parser.error(f"張數必須是 1 到 {MAX_COUNT:,}")
    if args.command == "make":
        if not 0 < args.size_mb <= MAX_MB:
            parser.error(f"每張大小必須大於 0，最大 {MAX_MB:g} MB")
        return _make(args)
    if min(args.skip, args.interval, args.seconds) < 0 or not 0 < args.edited_mb <= MAX_MB:
        parser.error("間隔與秒數不能是負數")
    if args.target and (args.mode != "overwrite" or not _TARGET.fullmatch(args.target)):
        parser.error("--target 只能和 overwrite 一起使用，而且必須是 incoming 裡的 JPEG 檔名")
    if args.target:
        args.count = 1
    return _send(args)


if __name__ == "__main__":
    sys.exit(acceptance.run(main))
