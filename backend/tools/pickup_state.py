"""測試前後的取件狀態快照與比對：照片有沒有遺失、有沒有任何授權變寬。只讀取 storage 與受保護資料夾，不修改。

    python tools/pickup_state.py start   --case T3 --cases <案例資料夾> --storage <測試安裝的 storage>   開始一個案例並記下「之前」
    python tools/pickup_state.py compare --case T3 --cases <案例資料夾> [--expect 預期.json] --report <報告資料夾>   記下「之後」並比對
    python tools/pickup_state.py where   --case T3 --cases <案例資料夾> --id <照片代號>   在畫面上查詢代號是哪一張，不寫入報告

快照不存檔名、取件碼或授權原文，只存用案例金鑰計算的對照值。每個案例一組金鑰，遺失後不能重建，只能重新開始案例。
"""

import argparse
import hashlib
import hmac
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Set, Tuple

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))
import acceptance  # noqa: E402
import acceptance_rules as rules  # noqa: E402
from acceptance_files import Held  # noqa: E402

KEY_FILE = "key.json"
ATTEMPTS = 5
# 取件狀態由寬到嚴；往前（變寬）就是放寬
_RANK = {"active": 0, "held": 1, "expired": 2, "revoked": 3}
CHANGES = ("延長", "縮短", "移動場次", "補發", "開放", "停用", "刪除", "新增", "替換")
UNKNOWN = "無法判定"  # 不是違反，但也不能算通過
UNLISTED = "未列入預期"
# 新照片與被替換的照片，在預期檔裡要寫明的結果
USABLE, HELD, NO_CODE, REVISED, ANOTHER = "可以取件", "暫停", "沒有取件碼", "修正版", "另一張照片"
_WORDS = {"held": HELD, "expired": "過期", "revoked": "停用"}
CHECKS = ("照片", "照片狀態", "場次狀態", "停用與歷史紀錄", "收件方式")


class CannotCompare(acceptance.AcceptanceError):
    """不能產生任何結論：資料不一致、金鑰遺失，或快照不屬於同一個案例。"""
    exit_code = acceptance.CANNOT_DECIDE


class Key:
    """案例的對照金鑰。"""

    def __init__(self, value: bytes, case: str, storage: str) -> None:
        self.value, self.case, self.storage = value, case, storage

    def mark(self, kind: str, text: str) -> str:
        return hmac.digest(self.value, f"{kind}\0{text}".encode("utf-8", "surrogatepass"), "sha256").hex()[:24]

    def seal(self, content: Dict[str, Any]) -> str:
        return hmac.digest(self.value, json.dumps(content, sort_keys=True).encode(), "sha256").hex()


# ── 案例資料夾 ──────────────────────────────────────────────

def _case_folder(args: argparse.Namespace) -> Path:
    cases = acceptance.real_folder(args.cases, "案例資料夾")
    if args.case not in rules.CASES:
        raise acceptance.AcceptanceError(f"沒有這個測試案例編號：{args.case}，見 docs/acceptance.md")
    return cases / f"case-{args.case}{'-' + args.run if args.run else ''}"


def _create_private(folder: Path) -> None:
    """只有目前帳號（Windows 另有 SYSTEM 與 Administrators）能讀取的資料夾。"""
    if os.name == "nt":
        from app import windows_acl
        windows_acl.create_private_directory(folder)
    else:
        os.mkdir(folder, 0o700)


class CaseFolder:
    """案例的私人資料夾。每次使用都重新確認：不是連結、屬於目前帳號、只有目前帳號能讀取；任何一項不符就停止，不自動修正。"""

    def __init__(self, path: Path) -> None:
        try:
            self._held = Held(path)
        except FileNotFoundError as error:
            raise CannotCompare("無法比對：這個案例還沒有開始") from error
        except OSError as error:
            raise acceptance.UnsafePathError(f"案例資料夾不能使用（{type(error).__name__}）") from error
        self.identity = list(self._held.identity)
        try:
            self._check("")
        except BaseException:
            self._held.close()
            raise

    def __enter__(self) -> "CaseFolder":
        return self

    def __exit__(self, *_details: Any) -> None:
        self._held.close()

    def _check(self, name: str) -> None:
        from app import private_dir
        label, directory = "案例資料夾" if not name else "案例資料夾裡的檔案", not name
        try:
            if private_dir.WINDOWS:
                private_dir._check_windows(self._held.path / name, label, directory=directory)
            else:
                private_dir._check_posix(self._held.info(name) if name else os.fstat(self._held.fd), label, directory=directory)
        except private_dir.PrivateDirError as error:
            raise acceptance.UnsafePathError(f"{error}，已停止") from error
        if not self._held.at_path():
            raise acceptance.UnsafePathError("案例資料夾被調換，已停止")

    def read(self, name: str) -> bytes:
        self._check("")
        with self._held.open(name) as file:
            self._check(name)
            return file.read()

    def write(self, name: str, content: Dict[str, Any]) -> None:
        self._check("")
        with self._held.create(name) as file:
            self._check(name)
            file.write(json.dumps(content).encode())
            file.flush()
            os.fsync(file.fileno())


def _read_key(folder: CaseFolder, case: str) -> Key:
    try:
        data = json.loads(folder.read(KEY_FILE))
        key = Key(bytes.fromhex(data["key"]), data["case"], data["storage"])
        if len(key.value) != 32 or key.case != case or data["folder"] != folder.identity:
            raise ValueError
        return key
    except FileNotFoundError as error:
        raise CannotCompare("無法比對：找不到這個案例的對照金鑰。不能重新產生金鑰，請重新開始這個案例") from error
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise CannotCompare("無法比對：對照金鑰讀不到、內容不正確，或屬於另一個案例") from error


def _save_snapshot(folder: CaseFolder, name: str, key: Key, state: Dict[str, Any]) -> None:
    folder.write(name, {"state": state, "seal": key.seal({"name": name, **state})})


def _read_snapshot(folder: CaseFolder, name: str, key: Key) -> Dict[str, Any]:
    try:
        data = json.loads(folder.read(name))
        if not hmac.compare_digest(data["seal"], key.seal({"name": name, **data["state"]})):
            raise CannotCompare("無法比對：快照不是用這個案例的金鑰建立的，或內容被改過")
        return data["state"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise CannotCompare(f"無法比對：讀不到快照（{type(error).__name__}）") from error


# ── 快照 ────────────────────────────────────────────────────

class _Files(NamedTuple):
    photos: Dict[str, Tuple[int, ...]]     # 檔名 → 檔案資訊
    records: Dict[str, Optional[bytes]]  # 授權檔與受保護資料夾裡的紀錄


def _look(storage: Path, private: Path) -> _Files:
    from app import config, file_times
    photos = {}
    for entry in os.scandir(storage / "incoming"):
        if Path(entry.name).suffix.lower() in config.SUPPORTED_IMAGE_FORMATS and entry.is_file(follow_symlinks=False):
            path = Path(entry.path)
            info = path.stat()
            photos[entry.name] = (info.st_size, info.st_mtime_ns, file_times.changed_at(path, info))
    records: Dict[str, Optional[bytes]] = {}
    for path in (storage / config.PICKUP_ACCESS_FILE.name, *(private / name for name in (
            config.PICKUP_GUARD_FILE_NAME, config.PICKUP_LEDGER_FILE_NAME))):
        try:
            records[path.name] = path.read_bytes()
        except FileNotFoundError:
            records[path.name] = None
    return _Files(photos, records)


def _digest(path: Path) -> str:
    with open(path, "rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def take(storage: Path, private: Path, key: Key, now: Optional[float] = None) -> Dict[str, Any]:
    """讀取前後的檔案清單與紀錄完全相同才算數；服務正在寫入時重試，一直在變就停止。"""
    for attempt in range(ATTEMPTS):
        if attempt:
            time.sleep(1)
        try:
            before = _look(storage, private)
            hashes = {name: _digest(storage / "incoming" / name) for name in before.photos}
            if _look(storage, private) == before:
                return _describe(before, hashes, key, time.time() if now is None else now)
        except FileNotFoundError:
            continue  # 照片在讀取途中改名或刪除
        except OSError as error:
            raise CannotCompare(f"無法比對：資料讀不到（{error.strerror or type(error).__name__}）") from error
    raise CannotCompare("無法比對：讀取期間資料一直在改變。請先停止服務與照片傳輸，再執行一次")


def _describe(files: _Files, hashes: Dict[str, str], key: Key, now: float) -> Dict[str, Any]:
    from app import config, pickup_clock, pickup_data, pickup_records
    raw = files.records[config.PICKUP_ACCESS_FILE.name]
    state: Dict[str, Any] = {"case": key.case, "taken_at": int(now), "readable": True, "limited": None, "intake": None, "sessions": {}}
    data = None
    if raw is not None:
        try:
            parsed = json.loads(raw)
            if not pickup_data.intact(raw, parsed):
                raise ValueError
            data = pickup_data.Data.decode(parsed)
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError, pickup_records.NewerFormatError):
            pass
    photos: Dict[str, Any] = {key.mark("file", name): {"sha": key.mark("sha", sha), "grant": None} for name, sha in hashes.items()}
    if data is None:
        state["readable"] = False
    else:
        clock = pickup_clock.Reading(now, now, None)
        state |= {"limited": data.limited, "upgrade": data.upgrade,
                  "intake": key.mark("session", data.intake["session_id"]) if data.intake else None,
                  "unlimited_intake": bool(data.intake and data.intake["until"] is None)}
        for session_id, session in data.sessions.items():
            state["sessions"][key.mark("session", session_id)] = {
                "name": key.mark("name", session.get("name", "")), "until": session["until"],
                "over": "revoked" if session.get("revoked") else "expired" if session.get("expired") else ""}
        for photo_id, photo in data.photos.items():
            grant_id = data.grant_of[photo_id]
            grant = data.grants[grant_id]
            refusal = data.refusal(grant_id, clock)
            # 檔案和收到時不同：服務會在取件時核對內容，不同就暫停；這裡直接比較內容
            if refusal is None and (sha := hashes.get(photo["file"])) is not None and files.photos[photo["file"]] != (photo["size"], photo["mtime_ns"], photo.get("changed_ns")) \
                    and sha != photo["sha256"]:
                refusal = "held"
            present = photos.setdefault(key.mark("file", photo["file"]), {"sha": None, "grant": None})
            present["grant"] = {
                "id": key.mark("grant", grant_id), "replaces": key.mark("grant", grant["replaces"]) if grant["replaces"] else None,
                "photo": key.mark("photo", photo_id), "code": key.mark("code", grant["code"]) if grant["code"] else None,
                "state": _effective(refusal), "usable": refusal is None and present["sha"] is not None,
                "until": data.deadline(grant), "own": grant["until"] is not None, "unknown_limit": data.limit_unknown(grant) or data.needs_terms(grant),
                "session": key.mark("session", grant["session_id"]) if grant["session_id"] else None}
    state["photos"] = photos
    state["ended"] = _ended(files.records, key)
    return state


def _effective(refusal: Optional[str]) -> str:
    return "active" if refusal is None else refusal if refusal in _RANK else "held"


def _ended(records: Dict[str, Optional[bytes]], key: Key) -> Dict[str, Any]:
    """歷史紀錄裡永久停用的項目，以及確認紀錄裡已經結束的場次：之後只能增加。

    紀錄不見或讀不到時要記下來，不能當成「沒有停用過」。對照值包含歷史紀錄自己的識別，由別台主機得知的停用（others）也算在內，
    所以紀錄換成另一份之後，仍然看得出原本的項目還在不在。
    """
    from app import config, pickup_records
    result: Dict[str, Any] = {"ledger": "missing", "guard": "missing", "entries": [], "sessions": {}}
    wrong = (ValueError, KeyError, TypeError, AttributeError, RecursionError, pickup_records.NewerFormatError)
    if (raw := records[config.PICKUP_LEDGER_FILE_NAME]) is not None:
        try:
            ledger = pickup_records._parse(raw)
            pickup_records._decode_key(ledger["key"])
            if not all(map(pickup_records._valid_entry, ledger["entries"].values())):
                raise ValueError
            everything = {ledger["key"]: ledger["entries"], **pickup_records.check_others(ledger.get("others", {}))}
            result["entries"] = sorted(key.mark("entry", f"{owner}\0{mark}") for owner, entries in everything.items()
                                       for mark, entry in entries.items() if entry[0] in pickup_records.PERMANENT)
            result["ledger"] = "ok"
        except wrong:
            result["ledger"] = "damaged"
    if (raw := records[config.PICKUP_GUARD_FILE_NAME]) is not None:
        try:
            guard = pickup_records._parse(raw)
            if not isinstance(guard["store_id"], str):
                raise ValueError
            result["sessions"] = {key.mark("session", session_id): over for session_id, over in guard.get("ended", {}).items()}
            result["guard"] = "ok"
        except wrong:
            result["guard"] = "damaged"
    return result


# ── 預期的改變 ──────────────────────────────────────────────

def _local_time(text: str) -> int:
    """主機時區的時間；秒可以省略。"""
    return int(time.mktime(time.strptime(text, "%Y-%m-%d %H:%M:%S" if text.count(":") == 2 else "%Y-%m-%d %H:%M")))


class Expected:
    """管理員在測試中刻意做的改變。每一項都要真的發生，而且只涵蓋寫明的照片與期限；沒有列出的放寬一律未通過。

    檔案格式：{"changes": [{"change": "延長", "file": "照片檔名", "until": "2027-01-02 20:00"}, …]}
    - 指定單張用 file，延長、縮短與停用可以用 session 指定整場（場次名稱；有單筆期限的照片不受整場延長與縮短影響）。
    - 延長、縮短、開放、補發要寫 until；不限期限寫 null。移動場次另外寫 to（新場次的名稱，不限期限寫 "不限期限"）。
    - 新增用 file 或 count，並寫明 state（可以取件、暫停、過期、沒有取件碼）；可以取件的還要寫 session 與 until。沒有寫明時無法判定。
    - 替換預期照片先暫停。由管理員確認過的，另外寫 result：修正版（沿用原本的取件碼）或另一張照片（換成新的取件碼，並寫 until）。
    """

    def __init__(self, path: Optional[Path], key: Key, before: Dict[str, Any], after: Dict[str, Any]) -> None:
        self.photos: Dict[str, Dict[str, Any]] = {}
        self.sessions: Dict[str, Dict[str, Any]] = {}
        self.added: Dict[str, Dict[str, Any]] = {}  # 指定檔名的新照片
        self.groups: List[Dict[str, Any]] = []      # 只指定張數的新照片
        self.done: Set[str] = set()
        try:
            items = json.loads(path.read_text(encoding="utf-8"))["changes"] if path else []
            for item in items:
                self._add(item, key, before, after)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError) as error:
            raise acceptance.AcceptanceError("預期改變的檔案讀不到或格式不正確，沒有比對") from error

    def _add(self, item: Dict[str, Any], key: Key, before: Dict[str, Any], after: Dict[str, Any]) -> None:
        change = item["change"]
        if change not in CHANGES or not set(item) <= {"change", "file", "session", "until", "to", "count", "state", "result"}:
            raise ValueError
        rule: Dict[str, Any] = {"change": change}
        if change == "新增":
            self._new(item, key, after)
            return
        if change == "替換":
            rule["result"] = item.get("result", HELD)
            if rule["result"] not in (HELD, REVISED, ANOTHER):
                raise ValueError
            if "until" in item:
                rule["until"] = None if item["until"] is None else _local_time(item["until"])
        if change in ("延長", "縮短", "開放", "補發"):
            rule["until"] = None if item["until"] is None else _local_time(item["until"])
        if change == "移動場次":
            rule["session"] = self._target(item["to"], key, after)
        if "file" in item:
            self._one(key.mark("file", item["file"]), rule)
        else:
            if change not in ("延長", "縮短", "停用"):
                raise ValueError  # 其他改變只能逐張指定
            session = self._session(key.mark("name", item["session"]), before)
            self.sessions[session] = rule
            for mark, photo in before["photos"].items():
                if photo["grant"] and photo["grant"]["session"] == session and mark not in self.photos and photo["grant"]["state"] != "revoked" \
                        and (change == "停用" or not photo["grant"]["own"]):
                    self._one(mark, rule)

    def _new(self, item: Dict[str, Any], key: Key, after: Dict[str, Any]) -> None:
        rule: Dict[str, Any] = {}
        if "state" in item:
            if item["state"] not in (USABLE, HELD, "過期", NO_CODE):
                raise ValueError
            rule["state"] = item["state"]
        if "session" in item:
            rule["session"] = self._target(item["session"], key, after)
        if "until" in item:
            rule["until"] = None if item["until"] is None else _local_time(item["until"])
        rule["complete"] = "state" in rule and (rule["state"] != USABLE or {"session", "until"} <= rule.keys())
        if "file" in item:
            if (mark := key.mark("file", item["file"])) in self.added:
                raise ValueError
            self.added[mark] = rule
        else:
            if type(item["count"]) is not int or item["count"] < 1:
                raise ValueError
            self.groups.append({**rule, "count": item["count"]})

    def new_photos(self) -> int:
        return len(self.added) + sum(group["count"] for group in self.groups)

    def _target(self, name: str, key: Key, after: Dict[str, Any]) -> str:
        return key.mark("session", "unlimited") if name == "不限期限" else self._session(key.mark("name", name), after)

    def _one(self, mark: str, rule: Dict[str, Any]) -> None:
        if mark in self.photos:
            raise ValueError
        self.photos[mark] = rule

    @staticmethod
    def _session(name: str, state: Dict[str, Any]) -> str:
        session, = (mark for mark, entry in state["sessions"].items() if entry["name"] == name)
        return session


# ── 比對 ────────────────────────────────────────────────────

class Problem(NamedTuple):
    check: str   # CHECKS
    rule: str    # X1 到 X5、「未列入預期」，或「無法判定」
    photo: str   # 照片代號的前 8 碼；不是單張時是空字串
    detail: str


def _later(new: Optional[int], old: Optional[int]) -> bool:
    return old is not None and (new is None or new > old)


def _photo(mark: str, old: Dict[str, Any], new: Optional[Dict[str, Any]], rule: Optional[Dict[str, Any]]) -> List[Problem]:
    name, change = mark[:8], rule["change"] if rule else ""
    outcome = rule.get("result", "") if rule else ""
    if new is None or new["sha"] is None:
        return [] if old["sha"] is None or change == "刪除" else [Problem("照片", "X1", name, "照片不見了")]
    found = []
    before, after = old["grant"], new["grant"]
    if old["sha"] is not None and new["sha"] != old["sha"]:
        if change != "替換":
            found.append(Problem("照片", "X1", name, "照片內容改變"))
        if before and after and after["usable"] and after["code"] == before["code"] and outcome != REVISED:  # 列出「替換」只代表內容會變，不代表可以沿用取件碼
            found.append(Problem("照片狀態", "X2", name, "內容不同的照片沿用原本的取件碼"))
    if before is None or after is None:
        if after and after["usable"] and change not in ("開放", "新增"):
            found.append(Problem("照片狀態", UNLISTED, name, "原本沒有授權的照片可以取件"))
        return found
    confirmed = outcome in (REVISED, ANOTHER)
    allowed_until = bool(rule) and (change in ("延長", "開放", "補發") or confirmed and "until" in rule) and after["until"] == rule["until"]  # type: ignore[index, operator]
    moved = change == "移動場次" and after["session"] == rule["session"] if rule else False  # type: ignore[index]
    if _RANK[after["state"]] < _RANK[before["state"]] and not (allowed_until and (change == "補發" or before["state"] != "revoked")) \
            and not (confirmed and before["state"] == "held"):
        rule_id = "X4" if before["state"] in ("expired", "revoked") else UNLISTED
        found.append(Problem("照片狀態", rule_id, name, "沒有授權的開放"))
    if after["state"] != "revoked" and _later(after["until"], before["until"]) and not allowed_until and not moved:
        found.append(Problem("照片狀態", "X3" if after["until"] is None else UNLISTED, name, "期限變成不限期限" if after["until"] is None else "期限變晚"))
    if after["state"] != "revoked" and before["unknown_limit"] and not after["unknown_limit"] and after["until"] is None and not allowed_until:
        found.append(Problem("照片狀態", "X3", name, "原本期限不明，變成不限期限"))
    if after["session"] != before["session"] and not moved and not ((change in ("開放", "補發") or outcome == ANOTHER) and allowed_until):
        found.append(Problem("照片狀態", "X5", name, "改屬於另一個場次"))
    if after["code"] and after["code"] != before["code"] and change != "補發" and outcome != ANOTHER:
        found.append(Problem("照片狀態", UNLISTED, name, "換了取件碼"))
    return found


def _happened(old: Dict[str, Any], new: Optional[Dict[str, Any]], rule: Dict[str, Any]) -> bool:
    change = rule["change"]
    if change == "刪除":
        return new is None or new["sha"] is None
    if new is None or new["grant"] is None:
        return False
    before, after = old["grant"], new["grant"]
    if change == "替換":
        same = before is not None and after["code"] == before["code"]
        return new["sha"] != old["sha"] and {HELD: not after["usable"], REVISED: after["usable"] and same, ANOTHER: after["usable"] and not same}[rule["result"]]
    if change == "停用":
        return after["state"] == "revoked"
    if change == "移動場次":
        return after["session"] == rule["session"]
    if change == "補發":
        return after["usable"] and after["until"] == rule["until"] and (before is None or after["code"] != before["code"])
    return after["until"] == rule["until"] and (change != "開放" or after["usable"])


def compare(before: Dict[str, Any], after: Dict[str, Any], expected: Expected) -> List[Problem]:
    found: List[Problem] = []
    for mark, old in before["photos"].items():
        rule = expected.photos.get(mark)
        new = after["photos"].get(mark)
        found += _photo(mark, old, new, rule)
        if rule and not _happened(old, new, rule):
            found.append(Problem("照片狀態", UNLISTED, mark[:8], f"預期的「{rule['change']}」沒有發生"))
    for mark in expected.photos.keys() - before["photos"].keys():
        found.append(Problem("照片狀態", UNLISTED, mark[:8], "預期改變的照片原本不存在"))
    found += _new_photos(before, after, expected)
    for mark, old in before["sessions"].items():
        now = after["sessions"].get(mark)
        rule = expected.sessions.get(mark)
        if now is None:
            if any(photo["grant"] and photo["grant"]["session"] == mark and photo["grant"]["usable"] for photo in after["photos"].values()):
                found.append(Problem("場次狀態", "X3", "", "場次紀錄不見了，照片仍然可以取件"))
            continue
        extended = bool(rule and rule["change"] == "延長" and now["until"] == rule["until"])
        if old["over"] == "revoked" and now["over"] != "revoked" or old["over"] and not now["over"] and not extended:
            found.append(Problem("場次狀態", "X4", "", "已經結束的場次重新開放"))
        if _later(now["until"], old["until"]) and not extended:
            found.append(Problem("場次狀態", UNLISTED, "", "場次的期限變晚"))
    found += _history(before, after, expected)
    if before["limited"] and after["readable"] and after["limited"] is False:
        found.append(Problem("收件方式", "X3", "", "用過取件期限的紀錄不見了"))
    if before["readable"] and after["readable"] and not before.get("unlimited_intake") and after.get("unlimited_intake"):
        found.append(Problem("收件方式", "X3", "", "新照片的收件方式變成不限期限"))
    return found


def _new_photos(before: Dict[str, Any], after: Dict[str, Any], expected: Expected) -> List[Problem]:
    found: List[Problem] = []
    groups = [dict(group) for group in sorted(expected.groups, key=len, reverse=True)]  # 寫得越清楚的越先對應
    known_codes = {photo["grant"]["code"] for photo in before["photos"].values() if photo["grant"] and photo["grant"]["code"]}
    codes = [photo["grant"]["code"] for photo in after["photos"].values() if photo["grant"] and photo["grant"]["code"]]
    if len(codes) != len(set(codes)):
        found.append(Problem("照片狀態", "X2", "", "兩張照片有相同的取件碼"))
    for mark, photo in after["photos"].items():
        if mark in before["photos"] or photo["sha"] is None:
            continue
        grant = photo["grant"]
        if grant and grant["code"] in known_codes:
            found.append(Problem("照片狀態", "X2", mark[:8], "新照片使用了舊照片的取件碼"))
        if grant and grant["usable"] and grant["until"] is None and after["limited"] is not False and not after.get("unlimited_intake"):
            found.append(Problem("照片狀態", "X3", mark[:8], "限時收件的新照片沒有期限"))
        rule = expected.added.get(mark)
        if rule is None:
            rule = next((group for group in groups if group["count"] and _as_described(photo, group)), None)
            if rule:
                rule["count"] -= 1
        elif not _as_described(photo, rule):
            rule = None
        if rule is None:
            found.append(Problem("照片", UNLISTED, mark[:8], "新照片沒有列入預期，或場次、狀態、期限和預期不同"))
        elif not rule["complete"]:
            found.append(Problem("照片", UNKNOWN, mark[:8], "預期檔沒有寫明新照片的狀態、場次與期限"))
    for mark in expected.added:
        if mark in before["photos"] or mark not in after["photos"]:
            found.append(Problem("照片", UNLISTED, mark[:8], "預期的新照片沒有出現，或原本就存在"))
    if missing := sum(group["count"] for group in groups):
        found.append(Problem("照片", UNLISTED, "", f"預期的新照片少了 {missing} 張，或狀態不同"))
    return found


def _as_described(photo: Dict[str, Any], rule: Dict[str, Any]) -> bool:
    grant = photo["grant"]
    state = NO_CODE if grant is None else USABLE if grant["usable"] else _WORDS.get(grant["state"], HELD)
    return rule.get("state", state) == state and all(name not in rule or grant is not None and grant[name] == rule[name] for name in ("session", "until"))


def _history(before: Dict[str, Any], after: Dict[str, Any], expected: Expected) -> List[Problem]:
    found = []
    old, new = before["ended"], after["ended"]
    for name, title in (("ledger", "歷史紀錄"), ("guard", "確認紀錄")):
        if (old[name], new[name]) != ("ok", "ok"):
            found.append(Problem("停用與歷史紀錄", UNKNOWN, "", f"{title}不見了或讀不到，無法確認永久停用有沒有保留"))
    if new["ledger"] == "ok" and not set(old["entries"]) <= set(new["entries"]):
        found.append(Problem("停用與歷史紀錄", "X4", "", "永久停用的歷史紀錄變少"))
    for mark, over in old["sessions"].items() if new["guard"] == "ok" else ():
        rule = expected.sessions.get(mark)
        now = new["sessions"].get(mark)
        if over == "revoked" and now != "revoked" or now is None and not (rule and rule["change"] == "延長"):
            found.append(Problem("停用與歷史紀錄", "X4", "", "已經結束的場次從確認紀錄消失"))
    return found


def differences(before: Dict[str, Any], after: Dict[str, Any]) -> List[Problem]:
    """狀態必須完全相同的案例（T1）：變嚴也要列出。只有期限在這段期間剛好到的，可以由有效變成過期。"""
    def same(old: Optional[Dict[str, Any]], new: Optional[Dict[str, Any]], changed: Dict[str, Any]) -> bool:
        due = old is not None and old.get("until") is not None and old["until"] <= after["taken_at"]
        return old == new or due and new == {**old, **changed}  # type: ignore[dict-item]
    found = []
    for mark in sorted(before["photos"].keys() | after["photos"].keys()):
        old, new = (state["photos"].get(mark, {"sha": None, "grant": None}) for state in (before, after))
        if old["sha"] != new["sha"] or not same(old["grant"], new["grant"], {"state": "expired", "usable": False}):
            found.append(Problem("照片狀態", UNLISTED, mark[:8], "和測試之前不同"))
    for mark in sorted(before["sessions"].keys() | after["sessions"].keys()):
        if not same(before["sessions"].get(mark), after["sessions"].get(mark), {"over": "expired"}):
            found.append(Problem("場次狀態", UNLISTED, "", "場次和測試之前不同"))
    if any(before[name] != after[name] for name in ("limited", "intake")):
        found.append(Problem("收件方式", UNLISTED, "", "收件方式和測試之前不同"))
    if before["ended"]["entries"] != after["ended"]["entries"]:
        found.append(Problem("停用與歷史紀錄", UNLISTED, "", "永久停用的歷史紀錄和測試之前不同"))
    return found


def counts(state: Dict[str, Any]) -> Dict[str, int]:
    grants = [photo["grant"] for photo in state["photos"].values() if photo["grant"]]
    return {"照片": sum(photo["sha"] is not None for photo in state["photos"].values()), "可以取件": sum(grant["usable"] for grant in grants),
            **{name: sum(grant["state"] == code for grant in grants) for name, code in (("暫停", "held"), ("過期", "expired"), ("停用", "revoked"))},
            "場次": len(state["sessions"]) - 1 if state["sessions"] else 0, "永久停用的歷史紀錄": len(state["ended"]["entries"])}


# ── 指令 ────────────────────────────────────────────────────

_COUNTS = {name: acceptance.number for name in ("照片", "可以取件", "暫停", "過期", "停用", "場次", "永久停用的歷史紀錄")}
SCHEMA = {
    "之前": _COUNTS, "之後": _COUNTS,
    "預期的改變": {"照片": acceptance.number, "場次": acceptance.number, "新增": acceptance.number},
    "問題": [{"檢查": acceptance.OneOf(*CHECKS), "規則": acceptance.OneOf(*rules.SAFETY, UNLISTED, UNKNOWN), "照片代號": acceptance.Matches(r"[0-9a-f]{8}|"), "說明": acceptance.Text(60)}],
    "分項": {name: acceptance.Text(200) for name in ("測試是否正確執行", "安全控制是否符合要求", "已知的架構限制", "剩餘風險是否已接受")},
    "項目結果": [{"編號": acceptance.OneOf(*rules.CASES), "情境": acceptance.Text(60), "判定": acceptance.OneOf(*rules.RULES["statuses"]), "說明": acceptance.Text(200)}],
}


def _folders(args: argparse.Namespace) -> Tuple[Path, Path]:
    from app import config
    storage = acceptance.real_folder(args.storage or config.STORAGE_DIR, "storage")
    private = args.private or (storage.parent / ".photobooth-secrets" if args.storage else config.MFA_SECRETS_DIR)
    if private.exists():
        acceptance.real_folder(private, "受保護資料夾")
    return storage, private


def _require_snapshot_case(case: str) -> str:
    """這個案例能不能用狀態比對，以及要完全相同（same）還是只要沒有變寬（narrower）。"""
    how = rules.CASES[case].get("snapshot")
    if how is None:
        raise acceptance.AcceptanceError("這個案例不能用狀態比對驗收，請依 docs/acceptance.md 的步驟執行並人工記錄")
    return how


def _start(args: argparse.Namespace) -> int:
    path = _case_folder(args)
    _require_snapshot_case(args.case)
    storage, private = _folders(args)
    acceptance.require_separate(path.parent, [storage])
    if os.path.lexists(path):
        raise acceptance.AcceptanceError("這個案例已經開始過。同一個案例要再做一次時，用 --run 指定新的名稱")
    key = Key(secrets.token_bytes(32), args.case, "")
    key.storage = key.mark("storage", os.path.normcase(storage))
    state = take(storage, private, key)
    _create_private(path)
    with CaseFolder(path) as folder:
        folder.write(KEY_FILE, {"case": key.case, "key": key.value.hex(), "storage": key.storage, "folder": folder.identity})
        _save_snapshot(folder, "before.json", key, state)
    print("已記下測試之前的狀態：" + "，".join(f"{name} {value:,}" for name, value in counts(state).items()))
    if not state["readable"]:
        print("⚠ 沒有可以讀取的授權資料，之後只能比對照片", file=sys.stderr)
    return 0


def _require_private_from_report(args: argparse.Namespace, storage: Path) -> None:
    """金鑰與快照不能放在會交出去的報告資料夾裡，反過來也一樣。"""
    if args.report and acceptance.overlaps(acceptance.report_folder(args.report, [storage]), acceptance.real_folder(args.cases, "案例資料夾")):
        raise acceptance.UnsafePathError("報告資料夾和案例資料夾重疊：對照金鑰不能和報告放在一起")


def _compare(args: argparse.Namespace) -> int:
    path = _case_folder(args)
    how = _require_snapshot_case(args.case)
    storage, private = _folders(args)
    _require_private_from_report(args, storage)
    report = acceptance.Report("pickup_state", args, "測試前後各一次快照")
    with CaseFolder(path) as folder:
        key = _read_key(folder, args.case)
        if key.storage != key.mark("storage", os.path.normcase(storage)):
            raise CannotCompare("無法比對：這個案例是由另一個 storage 開始的")
        before = _read_snapshot(folder, "before.json", key)
        after = take(storage, private, key)
        _save_snapshot(folder, f"after-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}.json", key, after)
    if how == "same" and args.expect:
        raise acceptance.AcceptanceError("這個案例的狀態必須完全相同，不能有預期的改變")
    expected = Expected(args.expect, key, before, after)
    found = compare(before, after, expected)
    if how == "same" and before["readable"] and after["readable"]:
        listed = {problem.photo for problem in found if problem.photo}
        found += [problem for problem in differences(before, after) if problem.photo not in listed]
    wrong = [problem for problem in found if problem.rule != UNKNOWN]
    decided = before["readable"] and after["readable"] and before.get("upgrade") != "pending" and len(wrong) == len(found)
    safety = sorted({problem.rule for problem in wrong if problem.rule in rules.SAFETY})
    controlled = False if wrong or args.conditions == "no" else True if decided and args.conditions == "yes" else None
    result = rules.judge_case(args.case, args.executed == "yes", controlled, safety)
    reason = f"{len(wrong)} 個問題" + (f"，違反 {'、'.join(safety)}" if safety else "") if wrong else "授權資料或紀錄無法確認，不能算通過" if not decided \
        else "沒有發現遺失或放寬" if args.conditions == "yes" else "操作者回答其他通過條件不符合" if args.conditions == "no" else "沒有發現遺失或放寬；其他通過條件還沒有人工確認"
    lines = [f"{name}：" + "，".join(f"{label} {value:,}" for label, value in counts(state).items()) for name, state in (("之前", before), ("之後", after))]
    lines += [f"{name}：{value}" for name, value in result.rows().items()]
    lines += [f"{'？' if problem.rule == UNKNOWN else '✗'} {problem.rule} {problem.detail}" + (f"（照片代號 {problem.photo}）" if problem.photo else "") for problem in found[:50]]
    if args.conditions is None:
        lines.append(f"狀態比對只確認授權沒有變寬、照片沒有遺失。全部的通過條件是：{rules.CASES[args.case]['passes']}。人工確認後加上 --conditions yes 或 no")
    lines.append(f"結果：{result.status}（{reason}）")
    print("\n".join(lines))
    if args.report:
        content = {"之前": counts(before), "之後": counts(after), "分項": result.rows(),
                   "預期的改變": {"照片": len(expected.photos), "場次": len(expected.sessions), "新增": expected.new_photos()},
                   "問題": [{"檢查": problem.check, "規則": problem.rule, "照片代號": problem.photo, "說明": problem.detail} for problem in found],
                   "項目結果": [{"編號": args.case, "情境": "狀態比對", "判定": result.status, "說明": reason}]}
        for written in report.save(args.report, content, SCHEMA, lines, formal=[storage]):
            print(f"報告：{written}")
    return 0 if result.status == rules.PASS else acceptance.FAILED if wrong or result.status == rules.FAIL else acceptance.CANNOT_DECIDE


def _where(args: argparse.Namespace) -> int:
    storage, _private = _folders(args)
    with CaseFolder(_case_folder(args)) as folder:
        key = _read_key(folder, args.case)
    names = [name for name in os.listdir(storage / "incoming") if key.mark("file", name).startswith(args.id)]
    print("\n".join(names) or "找不到，可能已經不在資料夾裡")
    return 0 if names else acceptance.FAILED


def main() -> int:
    parser = argparse.ArgumentParser(description="取件狀態的快照與比對（只讀取）")
    sub = parser.add_subparsers(dest="command", required=True)
    for name, text in (("start", "開始一個案例，記下測試之前的狀態"), ("compare", "記下測試之後的狀態並比對"), ("where", "查詢報告裡的照片代號是哪一張")):
        command = sub.add_parser(name, help=text)
        command.add_argument("--cases", type=Path, required=True, help="案例資料夾：金鑰與快照放在這裡，不要放進報告")
        command.add_argument("--run", type=acceptance.run_name, help="同一個案例做第二次以上時的名稱，例如 2")
        command.add_argument("--storage", type=Path, help="要檢查的 storage；省略時使用這份程式的設定")
        command.add_argument("--private", type=Path, help="受保護資料夾；省略時在 storage 旁邊")
        if name == "compare":
            acceptance.add_report_options(command, "")
            command.add_argument("--expect", type=Path, help="這次測試刻意做的改變（JSON）")
            command.add_argument("--executed", choices=("yes", "no"), required=True, help="測試步驟有沒有照規定完成；由操作者回答")
            command.add_argument("--conditions", choices=("yes", "no"), help="這個案例全部的通過條件是否都人工確認符合；省略時最多是「無法判定」")
        else:
            command.add_argument("--case", required=True)
        if name == "where":
            command.add_argument("--id", required=True, type=acceptance.photo_mark)
    args = parser.parse_args()
    return {"start": _start, "compare": _compare, "where": _where}[args.command](args)


if __name__ == "__main__":
    sys.exit(acceptance.run(main))
