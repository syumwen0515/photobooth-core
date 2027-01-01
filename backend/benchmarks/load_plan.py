"""負載與張數的設定（load_profiles.json）：讀取、檢查，以及需要多少空間與時間。

兩種分類並存：負載類型（日常營運、營運高峰及場次交接、極端壓力）與同時取件人數（A1 到 A3、B1、B2）。
情境是兩者的組合，例如 daily-A1 是日常營運、5 位同時取件。A 類情境必須符合門檻，B 類只記錄與分析效能，但不能有安全性失敗。
"""

import json
import re
import unicodedata
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

DEFAULT = Path(__file__).with_name("load_profiles.json")
OPERATIONS = ("場次切換", "整場延長", "整場縮短", "整場停用", "過期整理")
ALONE = "單獨執行"
NAMES = ("daily", "peak", "stress")
_NUMBERS = {"think_seconds": 0.0, "photo_seconds": 0.05, "burst_photos": 0, "burst_seconds": 1, "line_seconds": 0.005, "single_seconds": 0.05, "ftp_seconds": 0,
            "operation_seconds": 0, "seconds": 1}  # 每一項的最小值


class Scale(NamedTuple):
    """系統累積的照片總數、目前場次的照片數，以及歷史取件碼筆數。"""
    total: int
    session: int
    history: int

    def title(self) -> str:
        return f"系統 {self.total:,} 張、目前場次 {self.session:,} 張、歷史取件碼 {self.history:,} 筆"


class Step(NamedTuple):
    """可以單獨執行與續測的一段效能量測。"""
    name: str               # 例如 alone-20000:200、peak-A3-200:200、start-5000
    scale: Scale
    case: Optional["Scenario"]
    codes: Tuple[str, ...]  # 要有結果的 P 項目
    scenario: str           # 報告裡的情境名稱
    standard: bool
    required: bool          # 目前核定的必要情境；B 類另外記錄

    def title(self) -> str:
        what = "重新啟動" if self.codes == ("P13",) else self.case.title() if self.case else ALONE
        return f"{self.scale.total:,}/{self.scale.session:,} 張　{what}"


class Scenario(NamedTuple):
    name: str
    kind: str      # A 或 B
    guests: int
    load: Dict[str, Any]
    timeout: float
    sample_seconds: float

    def title(self) -> str:
        return f"{self.load['title']}，{self.guests} 位同時取件"


def read(path: Optional[Path] = None) -> Dict[str, Any]:
    """內容不正確時拋出 ValueError，不用預設值代替。"""
    data = json.loads((path or DEFAULT).read_text(encoding="utf-8"))
    try:
        for name, load in data["workloads"].items():
            if name not in NAMES and not re.fullmatch(r"[a-z]{1,5}", name) or not _plain(load["title"]):  # 名稱會寫進報告
                raise ValueError("自訂負載的名稱只能用 1 到 5 個小寫英文字母，標題不能有像取件碼的文字")
            if load["class"] not in ("A", "B") or not isinstance(load["title"], str) or not set(load["operations"]) <= set(OPERATIONS) \
                    or type(load["revoked_pickups"]) is not bool or bool(load["operations"]) != (load["operation_seconds"] > 0):
                raise ValueError(f"負載 {name} 的內容不正確")
            for field, least in _NUMBERS.items():
                if type(load[field]) not in (int, float) or not least <= load[field] <= 86400:
                    raise ValueError(f"負載 {name} 的 {field} 必須是 {least} 以上的數字")
        for name, guests in data["guests"].items():
            if not re.fullmatch(r"[AB][1-9][0-9]?", name) or type(guests) is not int or not 1 <= guests <= 200:
                raise ValueError("同時取件人數的名稱是 A 或 B 加上數字，人數是 1 到 200")
        if min(data["timeout_seconds"], data["sample_seconds"]) <= 0 or type(data["history"]) is not int or data["history"] < 0:
            raise ValueError("逾時、取樣間隔或歷史筆數不正確")
        for pair in data["scales"]:
            parse_scale(":".join(map(str, pair)), data["history"])
        if not data["start_photos"] or not all(type(count) is int and 2 <= count <= 100_000 for count in data["start_photos"]) \
                or type(data["photo_mb"]) not in (int, float) or not 0 < data["photo_mb"] <= 50:
            raise ValueError("重新啟動的照片張數或照片大小不正確")
        planned_runs(data)
        standard = data["standard"]
        if not all(pair in data["scales"] for pair in standard["scales"]) or not set(standard["start_photos"]) <= set(data["start_photos"]):
            raise ValueError("Standard 只能是全部張數的一部分")
    except (KeyError, TypeError, AttributeError) as error:
        raise ValueError(f"負載設定檔缺少欄位或格式不正確（{error}）") from error
    return data


def _plain(title: Any) -> bool:
    """標題會寫進報告：不能太長，也不能有 6 個以上的英文字母或數字連在一起（可能是取件碼或檔名）。全形字與中間的空格、連字號也算，和服務接受的取件碼寫法相同。"""
    return isinstance(title, str) and 1 <= len(title) <= 40 \
        and re.search(r"[A-Za-z0-9]{6,}", re.sub(r"[\s\-_.·\u2010-\u2015]", "", unicodedata.normalize("NFKC", title))) is None


def scenario(data: Dict[str, Any], name: str) -> Scenario:
    workload, _, step = name.partition("-")
    if workload not in data["workloads"] or step not in data["guests"]:
        raise ValueError("負載設定裡沒有這個情境")
    load = data["workloads"][workload]
    kind = "B" if "B" in (load["class"], step[0]) else "A"
    return Scenario(name, kind, data["guests"][step], load, data["timeout_seconds"], data["sample_seconds"])


def parse_scale(text: str, history: int) -> Scale:
    parts = [int(part) for part in text.split(":")]
    if len(parts) not in (2, 3) or not 1 <= parts[1] <= parts[0] <= 100_000 or parts[-1] < 0:
        raise ValueError("張數的寫法是 系統總數:目前場次，或再加上 :歷史筆數；目前場次不能比系統總數多")
    return Scale(parts[0], parts[1], parts[2] if len(parts) == 3 else history)


def planned_runs(data: Dict[str, Any]) -> List[Tuple[Scale, Scenario]]:
    """正式驗收要執行的負載：張數與情境的組合。"""
    return [(parse_scale(":".join(map(str, run["scale"])), data["history"]), scenario(data, name)) for run in data["load_runs"] for name in run["scenarios"]]


def photos_in(load: Dict[str, Any], seconds: float) -> int:
    """這段時間最多發布幾張。"""
    return int(seconds / load["photo_seconds"]) + 1 + (int(seconds / load["burst_seconds"]) + 1) * int(load["burst_photos"])


def start_scale(count: int, history: int) -> Scale:
    """重新啟動（P13）只看照片總數：全部照片當成同一個場次。工具的報告與驗收清單用同一個名稱。"""
    return Scale(count, count, history)


def operations_of(case: Scenario) -> List[str]:
    """這種負載一定要有結果的每一種操作；少了任何一種都是尚未執行。"""
    return ["取件縮圖", "取件原圖", "LINE 查詢", "照片發布", "單筆延長", "等待授權的鎖", *case.load["operations"], *(["停用或過期中的取件"] if case.load["revoked_pickups"] else [])]


def scenario_name(scale: Scale, name: str) -> str:
    return f"{scale.title()}；{name}"


def required_scenarios(data: Optional[Dict[str, Any]] = None) -> Dict[str, List[str]]:
    """每個效能項目要有結果的情境：單獨執行的張數，以及所有 A 類負載。B 類另外記錄，不影響是否完成。"""
    from acceptance_rules import PERFORMANCE
    data = data or read()
    alone = [scenario_name(parse_scale(f"{total}:{session}", data["history"]), ALONE) for total, session in data["scales"]]
    starts = [scenario_name(start_scale(count, data["history"]), ALONE) for count in data["start_photos"]]
    return {code: (starts if code == "P13" else alone if rule["alone"] else []) + [
        scenario_name(scale, case.name) for scale, case in planned_runs(data) if case.kind == "A" and set(rule["load"]) & set(operations_of(case))]
        for code, rule in PERFORMANCE.items()}


def steps(data: Dict[str, Any]) -> List[Step]:
    """全部的效能量測，Standard 在前面。數量只由設定檔決定，不在這裡減少。"""
    from acceptance_rules import PERFORMANCE
    scales, starts = [tuple(pair) for pair in data["standard"]["scales"]], data["standard"]["start_photos"]
    found = []
    for total, session in data["scales"]:
        scale = parse_scale(f"{total}:{session}", data["history"])
        found.append(Step(f"alone-{total}:{session}", scale, None, tuple(code for code, rule in PERFORMANCE.items() if rule["alone"] and code != "P13"), scenario_name(scale, ALONE),
                          (total, session) in scales, True))
    for scale, case in planned_runs(data):
        found.append(Step(f"{case.name}-{scale.total}:{scale.session}", scale, case, tuple(code for code, rule in PERFORMANCE.items() if set(rule["load"]) & set(operations_of(case))),
                          scenario_name(scale, case.name), case.kind == "A" and (scale.total, scale.session) in scales, case.kind == "A"))
    for count in data["start_photos"]:
        scale = start_scale(count, data["history"])
        found.append(Step(f"start-{count}", scale, None, ("P13",), scenario_name(scale, ALONE), count in starts, True))
    return sorted(found, key=lambda step: (not step.standard, step.scale.total, step.scale.session, step.case is not None))


def record_bytes(scale: Scale, new: int) -> int:
    """授權檔、副本與歷史紀錄；替換時新舊並存，另外有一份還原用的副本。"""
    return ((scale.total + new) * 1100 + scale.history * 180) * 4


def space(scale: Scale, new: int, photo_bytes: int) -> Tuple[int, int, int]:
    """（檔案數量, 照片內容, 授權及歷史紀錄）。既有照片是 1 位元組的檔案，仍然各占一個磁碟區塊。"""
    return scale.total + new * 2 + 50, scale.total * 4096 + new * (photo_bytes + 200_000), record_bytes(scale, new)
