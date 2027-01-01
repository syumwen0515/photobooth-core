"""從客人的角度量測取件：連線、首位元組、縮圖與原圖完整下載的時間，1 到 50 人同時下載，以及通道中斷多久。

    python benchmarks/bench_download.py --links links.txt --route local --report <報告資料夾>
    python benchmarks/bench_download.py --links links.txt --route ngrok --approved-test-tunnel --report <報告資料夾>
    python benchmarks/bench_download.py --links links.txt --route ngrok --approved-test-tunnel --watch 300 --report <報告資料夾>   通道中斷與恢復

links.txt 每行一個測試照片的取件網址（…/download/取件碼）。只讀取這些網址，不修改主機；只能使用核准的測試通道、測試照片與測試帳號。
外部量測要在另一個網路執行（例如手機熱點）：在主機上執行，量到的不是客人的網路。本機與外部分開記錄，本機快不代表客人下載快。
報告不含網址、取件碼、網域或 IP 位址。
"""

import argparse
import hashlib
import http.client
import itertools
import re
import ssl
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple
from urllib.parse import urlsplit

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import acceptance  # noqa: E402
import acceptance_rules as rules  # noqa: E402

ROUTES = {"local": "現場網路（不經過通道）", "ngrok": "外部：ngrok", "cloudflare": "外部：Cloudflare Tunnel"}
STEPS = (1, 5, 10, 20, 30, 50)
OK, REFUSED, ERROR, LATE = "成功", "預期的拒絕", "非預期錯誤", "逾時"
AWAY = "通道沒有連上主機"  # 由通道業者回應，要求沒有到達服務
GATEWAY = {502, 503, 504, *range(520, 531)}
MB = 1024 * 1024
MAX_PHOTO = 100 * MB


_CODE = re.compile(r"[A-HJ-NP-Z2-9]{6}(?:[A-HJ-NP-Z2-9]{2})?")  # 和服務的取件碼相同；這個工具在別的裝置執行，不讀取服務的設定


class Link(NamedTuple):
    secure: bool
    host: str
    port: Optional[int]
    code: str


class Download(NamedTuple):
    result: str
    connect: float  # DNS、TCP 與 TLS
    first: float    # 從開始到收到第一個位元組
    total: float
    size: int
    error: str = ""
    lost: bool = False  # 沒有收到服務的回應：網路中斷、逾時，或通道沒有連上主機
    content: str = ""   # 內容的雜湊；只有觀察中斷時才計算


def read_links(path: Path) -> List[Link]:
    """看不懂的內容不印出來：裡面可能有取件碼。"""
    links = []
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            parts = urlsplit(line.strip())
            head, _, code = parts.path.rpartition("/")
            if parts.scheme not in ("http", "https") or not parts.hostname or head != "/download" or not _CODE.fullmatch(code):
                raise ValueError
            links.append(Link(parts.scheme == "https", parts.hostname, parts.port, code))
    except (OSError, ValueError) as error:
        raise acceptance.AcceptanceError("取件網址的檔案讀不到，或有一行不是取件網址") from error
    if not links:
        raise acceptance.AcceptanceError("檔案裡沒有取件網址")
    return links


def fetch(link: Link, thumb: bool, timeout: float, compare: bool = False) -> Download:
    """每一次都重新連線，和不同客人的手機相同。不跟隨轉址：取件不需要轉址，出現時代表通道設定不對。"""
    start = time.perf_counter()
    connected = first = 0.0
    size, digest = 0, hashlib.sha256()

    def spent() -> float:
        return (time.perf_counter() - start) * 1000
    connection = http.client.HTTPSConnection(link.host, link.port, timeout=timeout, context=ssl.create_default_context()) if link.secure \
        else http.client.HTTPConnection(link.host, link.port, timeout=timeout)
    try:
        connection.connect()
        connected = spent()
        connection.request("GET", f"/api/photo/{link.code}" + ("/thumb" if thumb else ""), headers={"User-Agent": "acceptance-check/1.0", "Accept": "image/*"})
        response = connection.getresponse()
        while chunk := response.read1(256 * 1024):
            first = first or spent()
            size += len(chunk)
            if compare:
                digest.update(chunk)
            if spent() > timeout * 1000:
                return Download(LATE, connected, first, spent(), size, lost=True)
            if size > MAX_PHOTO:
                return Download(ERROR, connected, first, spent(), size, "內容太大")
        total = spent()
        if response.status in GATEWAY or response.getheader("ngrok-error-code"):  # ngrok 離線時也回應 404，不是服務拒絕
            return Download(ERROR, connected, first, total, size, AWAY, True)
        if response.status == 404:
            return Download(REFUSED, connected, first, total, size)
        if response.status != 200:
            return Download(ERROR, connected, first, total, size, f"狀態碼 {response.status}")
        if not (response.getheader("Content-Type") or "").startswith("image/"):
            return Download(ERROR, connected, first, total, size, "回應不是照片")
        if (response.getheader("Content-Length") or str(size)) != str(size):
            return Download(ERROR, connected, first, total, size, "下載不完整")
        return Download(OK, connected, first, total, size, content=digest.hexdigest() if compare else "")
    except TimeoutError:
        return Download(LATE, connected, first, spent(), size, lost=True)
    except (OSError, http.client.HTTPException) as error:
        return Download(ERROR, connected, first, spent(), size, type(error).__name__, True)
    finally:
        connection.close()


class Step:
    """幾個人同時下載：每人輪流下載縮圖與原圖，直到這一段的次數做完。"""

    def __init__(self, links: List[Link], people: int, rounds: int, timeout: float, refused: bool) -> None:
        self.links, self.people, self.timeout, self.refused = links, people, timeout, refused
        self.rounds, self.turns = rounds, iter(range(rounds))
        self.broken: List[str] = []  # 量測程式自己的錯誤
        self.found: Dict[str, List[Download]] = {"縮圖": [], "原圖": []}
        self.opened = 0  # 應該拒絕卻可以下載的次數
        self._lock = threading.Lock()

    def _next(self) -> Optional[int]:
        with self._lock:
            return next(self.turns, None)

    def _person(self) -> None:
        while (turn := self._next()) is not None:
            link = self.links[turn % len(self.links)]
            for kind, thumb in (("縮圖", True), ("原圖", False)):
                try:
                    done = fetch(link, thumb, self.timeout)
                except Exception as error:  # 執行緒的例外不會傳回主程序
                    with self._lock:
                        self.broken.append(type(error).__name__)
                    return
                with self._lock:
                    self.found[kind].append(done)

    def run(self) -> Dict[str, Any]:
        began = time.perf_counter()
        people = [threading.Thread(target=self._person, daemon=True) for _ in range(self.people)]
        for person in people:
            person.start()
        for person in people:
            person.join()
        if self.broken or any(len(downloads) != self.rounds for downloads in self.found.values()):
            raise acceptance.AcceptanceError(f"下載沒有全部做完（{'、'.join(sorted(set(self.broken))) or '次數不符'}），不能產生結果")
        seconds = time.perf_counter() - began
        everything = [done for kind in self.found.values() for done in kind]
        return {"同時人數": self.people, "秒": round(seconds, 2), "合計 MB/秒": round(sum(done.size for done in everything) / MB / seconds, 3),
                **{kind: self._rows(downloads) for kind, downloads in self.found.items()}}

    def _rows(self, downloads: List[Download]) -> Dict[str, Any]:
        good = [done for done in downloads if done.result == OK]
        counts = {name: sum(done.result == name for done in downloads) for name in (OK, REFUSED, ERROR, LATE)}
        if self.refused:  # 應該被拒絕的取件碼還能下載：不是成功，是違反安全性
            self.opened += counts[OK]
        else:  # 沒有預期拒絕時，拒絕就是錯誤
            counts[ERROR], counts[REFUSED] = counts[ERROR] + counts[REFUSED], 0
        errors = {error: sum(done.error == error for done in downloads) for error in {done.error for done in downloads if done.error}}
        return {"次數": counts, "錯誤種類": errors, "每人 MB/秒": [round(done.size / MB / (done.total / 1000), 3) for done in good],
                "連線毫秒": [round(done.connect, 1) for done in good], "首位元組毫秒": [round(done.first, 1) for done in good],
                "完整下載毫秒": [round(done.total, 1) for done in good]}


def watch(link: Link, seconds: float, timeout: float) -> Dict[str, Any]:
    """每秒取一次縮圖，記下每一次中斷持續多久。操作者在這段期間中斷並恢復通道。

    先確認原本可以下載，恢復後要拿到相同的內容。只有沒收到服務的回應才算中斷；服務自己回應的錯誤（例如次數限制）另外計算。
    """
    first = fetch(link, True, min(timeout, 5), True)
    began, broken, outages, tries, failures, wrong = time.monotonic(), None, [], 0, 0, 0
    while first.result == OK and (now := time.monotonic()) - began < seconds:
        tries += 1
        done = fetch(link, True, min(timeout, 5), True)
        if not done.lost and (done.result != OK or done.content != first.content):
            failures, wrong = failures + 1, wrong + 1
            print(f"{time.strftime('%H:%M:%S')} 服務的回應不正確")
        elif done.result == OK:
            if broken is not None:
                outages.append(round(time.monotonic() - broken, 1))
                broken = None
                print(f"{time.strftime('%H:%M:%S')} 恢復，中斷約 {outages[-1]} 秒")
        else:
            failures += 1
            if broken is None:
                broken = now
                print(f"{time.strftime('%H:%M:%S')} 中斷")
        time.sleep(max(0.0, 1 - (time.monotonic() - now)))
    return {"觀察秒數": round(time.monotonic() - began, 1), "嘗試": tries, "失敗": failures, "每次中斷秒數": outages, "結束時仍然中斷": broken is not None,
            "開始時可以下載": first.result == OK, "服務回應錯誤": wrong}


_KIND = {
    "次數": {name: acceptance.number for name in (OK, REFUSED, ERROR, LATE)}, "錯誤種類": acceptance.Each(acceptance.Text(40), acceptance.number),
    **{name: [acceptance.number] for name in ("每人 MB/秒", "連線毫秒", "首位元組毫秒", "完整下載毫秒")},
}
SCHEMA = {
    "路徑": acceptance.OneOf(*ROUTES.values()),
    "下載": [{"同時人數": acceptance.number, "秒": acceptance.number, "合計 MB/秒": acceptance.number, "縮圖": _KIND, "原圖": _KIND}],
    "中斷觀察": {"觀察秒數": acceptance.number, "嘗試": acceptance.number, "失敗": acceptance.number, "每次中斷秒數": [acceptance.number], "結束時仍然中斷": acceptance.number,
               "開始時可以下載": acceptance.number, "服務回應錯誤": acceptance.number},
    "違反的安全性": [acceptance.OneOf(*rules.SAFETY)],
    "項目結果": [{"編號": acceptance.OneOf("L11", "L12", "L13"), "情境": acceptance.Text(60), "判定": acceptance.OneOf(*rules.RULES["statuses"]), "說明": acceptance.Text(200)}],
}


def results(route: str, steps: List[Dict[str, Any]], outage: Optional[Dict[str, Any]], opened: int = 0, refused: bool = False) -> List[Dict[str, str]]:
    """只有外部路徑列入 L11 到 L13：本機量得再快，也不能代表客人的下載體驗。"""
    if opened:  # 安全性失敗不論在哪裡量到都要列出
        return [{"編號": "L11", "情境": ROUTES[route], "判定": rules.FAIL, "說明": f"違反 X4 {rules.SAFETY['X4']}：應該拒絕的取件碼可以下載 {opened} 次"}]
    if route == "local" or refused and not outage:
        return []
    rows = []
    if steps:
        bad = sum(step[kind]["次數"][name] for step in steps for kind in ("縮圖", "原圖") for name in (ERROR, LATE))
        good = sum(step["原圖"]["次數"][OK] for step in steps)
        status, reason = (rules.FAIL, f"有 {bad} 次非預期的錯誤或逾時") if bad else (rules.MEASURED, "沒有核定的門檻，由專案擁有者評估") if good else (rules.NOT_RUN, "沒有成功的下載")
        rows.append({"編號": "L11", "情境": ROUTES[route], "判定": status, "說明": reason})
        rows.append({"編號": "L12", "情境": ROUTES[route], "判定": rules.MEASURED if good else rules.NOT_RUN,
                     "說明": f"同時下載時合計最高 {max(step['合計 MB/秒'] for step in steps)} MB/秒；兩端網路較慢的一邊決定，是主機上傳頻寬的下限"})
    if outage:
        status, reason = _recovery(outage)
        rows.append({"編號": "L13", "情境": ROUTES[route], "判定": status, "說明": reason})
    return rows


def _recovery(outage: Dict[str, Any]) -> Tuple[str, str]:
    if not outage["開始時可以下載"]:
        return rules.UNDECIDED, "開始時就不能下載，不能當作恢復的依據"
    if outage["服務回應錯誤"]:
        return rules.FAIL, f"有 {outage['服務回應錯誤']} 次是服務回應錯誤，或內容和原本不同"
    if outage["結束時仍然中斷"]:
        return rules.FAIL, "結束時仍然中斷"
    if not outage["每次中斷秒數"]:
        return rules.UNDECIDED, "觀察期間沒有中斷，還沒有驗證到恢復"
    return rules.MEASURED, "恢復後原本的取件網址可以取得相同的照片；同一個案例編號的狀態比對也通過，L13 才算通過"


def main() -> int:
    parser = argparse.ArgumentParser(description="取件下載的量測（只讀取）")
    parser.add_argument("--links", type=Path, required=True, help="每行一個測試照片的取件網址")
    parser.add_argument("--route", choices=list(ROUTES), required=True)
    parser.add_argument("--approved-test-tunnel", action="store_true", help="確認使用的是核准的測試通道、測試照片與測試帳號；外部路徑必須加上")
    parser.add_argument("--people", type=int, nargs="+", default=list(STEPS), help="依序用幾個人同時下載")
    parser.add_argument("--rounds", type=int, default=60, help="每一段總共下載幾組縮圖與原圖")
    parser.add_argument("--timeout", type=float, default=60, help="一次下載最多等幾秒")
    parser.add_argument("--refused-expected", action="store_true", help="這些取件碼應該被拒絕（已停用或過期）")
    parser.add_argument("--watch", type=float, metavar="秒", help="改為觀察通道中斷多久")
    acceptance.add_report_options(parser, "L11", origins=list(acceptance.ORIGINS))
    acceptance.add_safety_options(parser)
    args = parser.parse_args()
    if args.watch is not None and args.refused_expected:
        parser.error("--watch 看的是原本可以使用的網址有沒有恢復，不能和 --refused-expected 一起使用")
    if args.watch is not None and args.case == "L11":
        args.case = "L13"
    if args.route != "local" and not args.approved_test_tunnel:
        parser.error("外部路徑只能使用核准的測試通道與測試照片；確認後加上 --approved-test-tunnel")
    if (args.origin == acceptance.EXTERNAL) == (args.route == "local") and args.origin in (acceptance.EXTERNAL, acceptance.FORMAL_HOST):
        parser.error("外部路徑要在另一個網路的裝置執行，用 --origin external-client；在正式主機執行只能量現場網路（--route local）")
    if not all(1 <= people <= 50 for people in args.people) or not 1 <= args.rounds <= 5000 or args.timeout <= 0 or (args.watch is not None and args.watch <= 0):
        parser.error("同時人數是 1 到 50，次數是 1 到 5,000，秒數要大於 0")
    links = read_links(args.links)
    if args.refused_expected:  # 每一個都要確認被拒絕
        args.rounds = max(args.rounds, len(links))
    load = {"測試照片": len(links), "每段次數": args.rounds, "逾時秒數": args.timeout}
    report = acceptance.Report("bench_download", args, "通道中斷觀察" if args.watch else f"{'、'.join(map(str, args.people))} 人同時下載", load)
    steps, outage, opened, lines = [], None, 0, [f"路徑：{ROUTES[args.route]}"]
    if args.watch:
        outage = watch(links[0], args.watch, args.timeout)
        lines += [f"觀察 {outage['觀察秒數']} 秒，嘗試 {outage['嘗試']} 次，失敗 {outage['失敗']} 次", f"中斷 {len(outage['每次中斷秒數'])} 次：{outage['每次中斷秒數']} 秒"]
    else:
        from bench_pickup import summary
        for people in args.people:
            group = Step(links, people, args.rounds, args.timeout, args.refused_expected)
            step = group.run()
            opened += group.opened
            steps.append(step)
            lines.append(f"{people} 人同時下載：合計 {step['合計 MB/秒']} MB/秒")
            for kind in ("縮圖", "原圖"):
                rows = step[kind]
                lines.append(f"  {kind}：" + "，".join(f"{name} {value}" for name, value in itertools.chain(rows["次數"].items(), rows["錯誤種類"].items())))
                lines += [f"  {kind}{name}：" + "，".join(f"{key} {value:,}" for key, value in summary(rows[name]).items())
                          for name in ("連線毫秒", "首位元組毫秒", "完整下載毫秒") if rows[name]]
            print("\n".join(lines[-9:]))
    found = results(args.route, steps, outage, opened, args.refused_expected)
    if opened:
        lines.append(f"✗ 違反 X4：應該拒絕的取件碼可以下載 {opened} 次")
    lines += [f"{row['編號']} {row['判定']}：{row['說明']}" for row in found] or ["現場網路的結果只用來對照，不代表客人的外部下載體驗"]
    print("\n".join(lines[-max(1, len(found)):]))
    if args.report:
        content = {"路徑": ROUTES[args.route], "下載": steps, "違反的安全性": ["X4"] if opened else [], "項目結果": found, **({"中斷觀察": outage} if outage else {})}
        for path in report.save(args.report, content, SCHEMA, lines, known=[link.code for link in links], formal=args.formal_storage):
            print(f"報告：{path}")
    bad = any(step[kind]["次數"][name] for step in steps for kind in ("縮圖", "原圖") for name in (ERROR, LATE))
    status = _recovery(outage)[0] if outage else rules.MEASURED
    return acceptance.FAILED if bad or opened or status == rules.FAIL else acceptance.CANNOT_DECIDE if status == rules.UNDECIDED else 0


if __name__ == "__main__":
    sys.exit(acceptance.run(main))
