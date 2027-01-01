"""應急紀錄 pickup-emergency.bin 的格式原型。只用來驗證設計：產品沒有使用它，它也不讀取任何產品資料。

固定 64 KB：兩格執行標記，加上兩區待處理集合。任何輸入都回傳明確的結果；內容有問題時是 Problem，不會拋出格式例外。
"""

import hashlib
import struct
from typing import Dict, Iterable, List, NamedTuple, Optional, Set, Tuple, Union

BLOCK = 4096
FILE_BYTES = 64 * 1024
RUN_OFFSETS = (0, BLOCK)
AREA_BYTES = (FILE_BYTES - 2 * BLOCK) // 2
AREA_OFFSETS = (2 * BLOCK, 2 * BLOCK + AREA_BYTES)
VERSION = 3  # 1：沒有兩區的連結與清空紀錄；2：執行標記沒有停止時的停用次數，證明不了應急紀錄完整
DIGEST = hashlib.sha256().digest_size
NO_LINK = bytes(16)

# 識別字, 版本, 標頭長度, 種類, 旗標, 世代, 操作版本, 另一區的操作版本, 另一區的檢查碼前 16 位元組,
# 授權資料代號, 停用次數, 開放次數, 執行代號, 寫入時間, 停用筆數, 期限筆數, 場次筆數, 內容長度
_AREA = struct.Struct("<8s4H16sQQ16s8sQQ16sqIIII")
_AREA_MAGIC = b"PBPEND02"
_REVOKED = struct.Struct("<8sIBBH")     # 授權, 版本, 原因, 旗標, 保留
_TERMS = struct.Struct("<8s8sqII")      # 授權, 場次, 自己的期限（-1：跟隨場次）, 版本, 旗標
_SESSION = struct.Struct("<8sqqIIII")   # 場次, 取件期限, 結束時間, 寬限秒數, 版本, 旗標（1：整場停用）, 保留
HEADER_BYTES = _AREA.size + DIGEST
ROOM = AREA_BYTES - HEADER_BYTES

PENDING, CLEARED, SCOPE_UNKNOWN = 1, 2, 3
_KINDS = (PENDING, CLEARED, SCOPE_UNKNOWN)
REASONS = (1, 2)            # 人工停用、補發時停用舊碼
FOLLOW_SESSION = -1
UNLIMITED = bytes(8)        # 「不限期限」場次的保留代號

# 識別字, 版本, 標頭長度, 狀態, 暫停, 世代, 執行代號, 順序, 寫入時間, 授權檔 SHA-256, 待處理的操作版本, 待處理的 SHA-256, 停止時的停用次數
_RUN = struct.Struct("<8s4H16s16sQq32sQ32sQ")
_RUN_MAGIC = b"PBRUNST2"
RUNNING, CLOSED, STOPPED_WITH_PENDING = 1, 2, 3
_STATES = (RUNNING, CLOSED, STOPPED_WITH_PENDING)
NOT_HELD, HELD_RECOVERABLE, HELD_UNKNOWN = 0, 1, 2
_HOLDS = (NOT_HELD, HELD_RECOVERABLE, HELD_UNKNOWN)

# 無法採用的原因
TRUNCATED, WRONG_SIZE, NOT_OURS, NEWER_VERSION, UNSUPPORTED, BAD_LENGTH, BAD_DIGEST, DUPLICATE, BAD_VALUE, BAD_SESSION = (
    "長度不足", "檔案大小不正確", "不是應急紀錄", "不認識的版本", "不支援的種類或旗標", "筆數與長度不一致", "檢查碼不正確",
    "重複的代號", "欄位內容不正確", "場次對應不正確")
OTHER_GENERATION, CONFLICT, BROKEN_LINK, WRONG_STORE, OLDER_ACCESS, LATER_OPENING = (
    "世代不同", "相同操作版本但內容不同", "兩區的先後關係不一致", "屬於另一份授權資料", "授權檔比應急紀錄舊", "應急紀錄之後已經放寬過")
MARKS_DIFFER, ACCESS_CHANGED, PENDING_CHANGED, NOT_CLEARED, NOT_COMPLETE = (
    "兩格執行標記不一致", "授權檔和停止時的不同", "待處理紀錄和停止時的不同", "標記是正常關閉，應急紀錄卻沒有清空", "停止時還有操作沒有留下紀錄")

# 為什麼暫停：給 admin 確認畫面的第一項說明
CLEAN, RECOVERABLE, INTERRUPTED, INCONSISTENT, EARLIER = (
    "正常關閉", "服務自己停止，待處理的操作都有留下", "沒有正常停止", "紀錄不一致或讀不出來", "先前的異常還沒有確認")


class Problem(NamedTuple):
    reason: str
    where: str = ""


class Terms(NamedTuple):
    session: bytes
    until: int = FOLLOW_SESSION
    version: int = 1


class Session(NamedTuple):
    until: int
    ends_at: int
    grace: int
    revoked: bool = False
    version: int = 1


class Revoked(NamedTuple):
    reason: int = 1
    version: int = 1


class Pending(NamedTuple):
    """所有尚未保存的收緊合併後的最終狀態。"""

    revoked: Dict[bytes, Revoked] = {}
    terms: Dict[bytes, Terms] = {}
    sessions: Dict[bytes, Session] = {}

    def empty(self) -> bool:
        return not (self.revoked or self.terms or self.sessions)


class Area(NamedTuple):
    kind: int
    generation: bytes
    seq: int                 # 每次寫入都加一，清空也算一次寫入
    store: bytes
    restrictions: int        # 寫入當時的停用次數與開放次數
    openings: int
    run: bytes = bytes(16)
    at: int = 0
    pending: Pending = Pending()
    other_seq: int = 0       # 寫入當時另一區的操作版本與檢查碼；0 是第一次建立
    other_digest: bytes = NO_LINK
    digest: bytes = b""      # 讀取時填入


class RunMark(NamedTuple):
    state: int
    hold: int
    generation: bytes
    run: bytes
    seq: int
    at: int = 0
    access: bytes = bytes(32)
    pending_seq: int = 0
    pending_digest: bytes = bytes(32)
    restrictions: int = 0    # 停止時記憶體裡的停用次數：最後一次收緊有沒有留下，要靠它核對


# ── 寫入 ──

def _seal(head: bytes, body: bytes = b"") -> bytes:
    raw = head + hashlib.sha256(head + body).digest() + body
    return raw + bytes(-len(raw) % BLOCK)


def encode_area(area: Area) -> bytes:
    """要寫入的區塊，長度是 4 KB 的倍數。放不下時改成「範圍不明」，不會只記錄一部分。"""
    revoked, terms, sessions = area.pending
    terms = {grant: item for grant, item in terms.items() if grant not in revoked}  # 停用優先，同一筆只留一個結果
    body = b"".join(
        [_REVOKED.pack(grant, item.version, item.reason, 0, 0) for grant, item in sorted(revoked.items())]
        + [_TERMS.pack(grant, item.session, item.until, item.version, 0) for grant, item in sorted(terms.items())]
        + [_SESSION.pack(key, item.until, item.ends_at, item.grace, item.version, int(item.revoked), 0) for key, item in sorted(sessions.items())])
    kind, counts = area.kind, (len(revoked), len(terms), len(sessions))
    if len(body) > ROOM:
        kind, body, counts = SCOPE_UNKNOWN, b"", (0, 0, 0)
    return _seal(_AREA.pack(
        _AREA_MAGIC, VERSION, _AREA.size, kind, 0, area.generation, area.seq, area.other_seq, area.other_digest,
        area.store, area.restrictions, area.openings, area.run, area.at, *counts, len(body)), body)


def encode_run(mark: RunMark) -> bytes:
    return _seal(_RUN.pack(
        _RUN_MAGIC, VERSION, _RUN.size, mark.state, mark.hold, mark.generation, mark.run, mark.seq, mark.at,
        mark.access, mark.pending_seq, mark.pending_digest, mark.restrictions))


# ── 讀取：先檢查格式，再檢查內容的意思 ──

def _check_head(raw: bytes, layout: struct.Struct, magic: bytes) -> Union[Problem, Tuple]:
    if len(raw) < layout.size + DIGEST:
        return Problem(TRUNCATED)
    values = layout.unpack_from(raw)
    if values[0] != magic:
        return Problem(NOT_OURS)
    if values[1] != VERSION:
        return Problem(NEWER_VERSION)
    if values[2] != layout.size:
        return Problem(BAD_LENGTH)
    return values


def _in_order(ids: List[bytes]) -> bool:
    return all(first < second for first, second in zip(ids, ids[1:]))


def decode_area(raw: bytes) -> Union[Area, Problem]:
    values = _check_head(raw, _AREA, _AREA_MAGIC)
    if isinstance(values, Problem):
        return values
    _, _, _, kind, flags, generation, seq, other_seq, other_digest, store, restrictions, openings, run, at, *counts, length = values
    if length > ROOM or counts[0] * _REVOKED.size + counts[1] * _TERMS.size + counts[2] * _SESSION.size != length:
        return Problem(BAD_LENGTH)
    if len(raw) < HEADER_BYTES + length:
        return Problem(TRUNCATED)
    digest, body = raw[_AREA.size:HEADER_BYTES], raw[HEADER_BYTES:HEADER_BYTES + length]
    if hashlib.sha256(raw[:_AREA.size] + body).digest() != digest:
        return Problem(BAD_DIGEST)
    if kind not in _KINDS or flags:
        return Problem(UNSUPPORTED)
    if kind != PENDING and length or kind == PENDING and not length or not seq or other_seq >= seq:
        return Problem(BAD_VALUE)
    pending = _read_items(body, counts)
    if isinstance(pending, Problem):
        return pending
    return Area(kind, generation, seq, store, restrictions, openings, run, at, pending, other_seq, other_digest, digest)


def _read_items(body: bytes, counts: List[int]) -> Union[Pending, Problem]:
    first, second = counts[0] * _REVOKED.size, counts[0] * _REVOKED.size + counts[1] * _TERMS.size
    revoked = list(_REVOKED.iter_unpack(body[:first]))
    terms = list(_TERMS.iter_unpack(body[first:second]))
    sessions = list(_SESSION.iter_unpack(body[second:]))
    if not all(_in_order([item[0] for item in items]) for items in (revoked, terms, sessions)) \
            or {item[0] for item in revoked} & {item[0] for item in terms}:
        return Problem(DUPLICATE)
    if any(flags or spare for *_, flags, spare in revoked) or any(flags for *_, flags in terms) \
            or any(flags not in (0, 1) or spare for *_, flags, spare in sessions):
        return Problem(UNSUPPORTED)
    if any(reason not in REASONS for _, _, reason, _, _ in revoked) \
            or any(until < FOLLOW_SESSION for _, _, until, _, _ in terms) \
            or any(key == UNLIMITED or ends_at < 0 or until != ends_at + grace for key, until, ends_at, grace, *_ in sessions):
        return Problem(BAD_VALUE)
    return Pending(
        {key: Revoked(reason, version) for key, version, reason, _, _ in revoked},
        {key: Terms(session, until, version) for key, session, until, version, _ in terms},
        {key: Session(until, ends_at, grace, bool(flags), version) for key, until, ends_at, grace, version, flags, _ in sessions})


def decode_run(raw: bytes) -> Union[RunMark, Problem]:
    values = _check_head(raw, _RUN, _RUN_MAGIC)
    if isinstance(values, Problem):
        return values
    if hashlib.sha256(raw[:_RUN.size]).digest() != raw[_RUN.size:_RUN.size + DIGEST]:
        return Problem(BAD_DIGEST)
    _, _, _, state, hold, generation, run, seq, at, access, pending_seq, pending_digest, restrictions = values
    if state not in _STATES or hold not in _HOLDS:
        return Problem(UNSUPPORTED)
    return RunMark(state, hold, generation, run, seq, at, access, pending_seq, pending_digest, restrictions)


def check_sessions(pending: Pending, known: Iterable[bytes]) -> Optional[Problem]:
    """每一筆都要對應到授權檔裡存在的場次；場次本身也一樣。"""
    allowed: Set[bytes] = set(known) | {UNLIMITED}
    if any(item.session not in allowed for item in pending.terms.values()) or not pending.sessions.keys() <= allowed:
        return Problem(BAD_SESSION)
    return None


# ── 兩區與兩格合起來的判斷 ──

class Access(NamedTuple):
    """授權檔裡用來比對的部分。"""

    store: bytes
    restrictions: int
    openings: int
    sha256: bytes
    sessions: Tuple[bytes, ...] = ()


class Verdict(NamedTuple):
    hold: int                          # NOT_HELD 才能直接恢復取件
    pending: Pending = Pending()       # 可以安全重新套用的收緊；hold 不是 NOT_HELD 時也一樣
    problems: Tuple[Problem, ...] = ()
    latest: Optional[Area] = None
    cause: str = CLEAN


def latest_area(areas: Tuple[Union[Area, Problem], ...], generation: bytes) -> Tuple[Optional[Area], Tuple[Problem, ...]]:
    """目前有效的一區。有任何疑問時另外回傳原因；呼叫的人必須當成「可能有遺失的操作」。"""
    names = ("A 區", "B 區")
    problems = [item._replace(where=name) for item, name in zip(areas, names) if isinstance(item, Problem)]
    valid = [item for item in areas if isinstance(item, Area)]
    if any(item.generation != generation for item in valid):
        return None, (*problems, Problem(OTHER_GENERATION))
    if not valid:
        return None, tuple(problems)
    newest = max(valid, key=lambda item: item.seq)
    if len(valid) == 2:
        older = valid[0] if newest is valid[1] else valid[1]
        if newest.seq == older.seq:
            if newest.digest != older.digest:
                return None, (Problem(CONFLICT),)
        elif newest.other_seq != older.seq or newest.other_digest != older.digest[:16]:
            return None, (Problem(BROKEN_LINK),)
    return newest, tuple(problems)


def judge(content: Optional[bytes], access: Access, generation: bytes) -> Verdict:
    """啟動時的判斷。generation 是確認紀錄裡登記的世代；content 是 None 代表檔案不見或讀不到。"""
    if content is None or len(content) != FILE_BYTES:
        return Verdict(HELD_UNKNOWN, problems=(Problem(WRONG_SIZE if content is not None else TRUNCATED),), cause=INCONSISTENT)
    marks = [decode_run(content[at:at + BLOCK]) for at in RUN_OFFSETS]
    areas = tuple(decode_area(content[at:at + AREA_BYTES]) for at in AREA_OFFSETS)
    newest, problems = latest_area(areas, generation)
    found = [*problems, *(item._replace(where=f"執行標記第 {index} 格") for index, item in enumerate(marks, 1) if isinstance(item, Problem))]
    pending = Pending()
    if newest is not None:
        if newest.store != access.store:
            found.append(Problem(WRONG_STORE))
        elif newest.openings < access.openings and newest.kind != CLEARED:
            found.append(Problem(LATER_OPENING))  # 放寬之前一定會清空：不套用，也不開放
        elif newest.kind == CLEARED and access.restrictions < newest.restrictions:
            found.append(Problem(OLDER_ACCESS))   # 清空時已經保存的授權檔不見了
        elif newest.kind == SCOPE_UNKNOWN:
            found.append(Problem(UNSUPPORTED, "範圍不明"))
        elif problem := check_sessions(newest.pending, access.sessions):
            found.append(problem)
        elif access.restrictions < newest.restrictions:
            pending = newest.pending  # 授權檔每次都保存全部內容：次數已經跟上，就包含這些收緊，不再套用
    hold, more = _stopped(marks, areas, newest, access, generation)
    found += more
    if found or newest is None:
        return Verdict(HELD_UNKNOWN, pending, tuple(found), newest, INCONSISTENT)
    return Verdict(hold, pending, (), newest, _cause(marks[0], hold))


def _stopped(marks: List[Union[RunMark, Problem]], areas: Tuple[Union[Area, Problem], ...], newest: Optional[Area],
             access: Access, generation: bytes) -> Tuple[int, List[Problem]]:
    """上次是怎麼停止的。完整恢復的每一項證據都要成立；有一項不成立就是 HELD_UNKNOWN，並回傳原因。

    只有在斷電或當機（標記還是執行中）時沒有原因：那不是不一致，而是本來就沒有證據。
    """
    first, second = marks
    if not isinstance(first, RunMark) or not isinstance(second, RunMark):
        return HELD_UNKNOWN, []  # 讀不出來的原因已經由呼叫的人記下
    if first != second:
        return HELD_UNKNOWN, [Problem(MARKS_DIFFER)]
    if first.generation != generation:
        return HELD_UNKNOWN, [Problem(OTHER_GENERATION, "執行標記")]
    if first.state == RUNNING or newest is None:
        return HELD_UNKNOWN, []
    wrong = []
    if first.access != access.sha256:
        wrong.append(Problem(ACCESS_CHANGED))
    if first.state == CLOSED:
        if not all(isinstance(item, Area) and item.kind == CLEARED for item in areas):
            wrong.append(Problem(NOT_CLEARED))
        return (HELD_UNKNOWN, wrong) if wrong else (first.hold, [])
    if newest.kind != PENDING or (first.pending_seq, first.pending_digest) != (newest.seq, newest.digest):
        wrong.append(Problem(PENDING_CHANGED))
    if first.restrictions != max(newest.restrictions, access.restrictions):
        wrong.append(Problem(NOT_COMPLETE))  # 最後一次收緊既不在授權檔，也不在應急紀錄
    return (HELD_UNKNOWN, wrong) if wrong else (max(first.hold, HELD_RECOVERABLE), [])


def _cause(mark: Union[RunMark, Problem], hold: int) -> str:
    if hold == NOT_HELD:
        return CLEAN
    if not isinstance(mark, RunMark) or mark.state == RUNNING:
        return INTERRUPTED
    return RECOVERABLE if hold == HELD_RECOVERABLE and mark.state == STOPPED_WITH_PENDING else EARLIER


# ── 固定大小的檔案 ──

class ShortError(OSError):
    """寫入或讀回的長度不足。"""


def write_at(handle, offset: int, data: bytes) -> int:
    """寫到完整為止。handle 要有 seek()、write()、read()、sync()。"""
    done = 0
    while done < len(data):
        handle.seek(offset + done)
        count = handle.write(data[done:])
        if not count:
            raise ShortError(f"只寫入 {done}／{len(data)} 位元組")
        done += count
    return done


def read_at(handle, offset: int, length: int) -> bytes:
    """讀到完整為止；檔案提早結束時回傳讀到的部分，由 decode 判斷。"""
    parts, done = [], 0
    while done < length:
        handle.seek(offset + done)
        part = handle.read(length - done)
        if not part:
            break
        parts.append(part)
        done += len(part)
    return b"".join(parts)


def store(handle, offset: int, data: bytes) -> None:
    """寫入、同步、整塊讀回核對；三者都成功才算持久化完成。讀回可能來自快取，不能代替斷電測試。"""
    write_at(handle, offset, data)
    handle.sync()
    if read_at(handle, offset, len(data)) != data:
        raise ShortError("讀回的內容和寫入的不同")


class Journal:
    """兩區輪流寫入。known 是目前兩區的內容；寫入失敗的那一區之後不再當成有效。"""

    def __init__(self, handle, generation: bytes, store_id: bytes, run: bytes) -> None:
        self.handle, self.generation, self.store_id, self.run = handle, generation, store_id, run
        self.areas: List[Union[Area, Problem]] = [decode_area(read_at(handle, at, AREA_BYTES)) for at in AREA_OFFSETS]
        self.seq = max((item.seq for item in self.areas if isinstance(item, Area)), default=0)

    def _write(self, kind: int, pending: Pending, restrictions: int, openings: int) -> None:
        newest = max((0, 1), key=lambda index: self.areas[index].seq if isinstance(self.areas[index], Area) else -1)
        target, other = 1 - newest, self.areas[newest]
        linked = (other.seq, other.digest[:16]) if isinstance(other, Area) else (0, NO_LINK)
        self.seq += 1  # 失敗的寫入也用掉一個版本，同一個版本不會有兩種內容
        raw = encode_area(Area(kind, self.generation, self.seq, self.store_id, restrictions, openings, self.run, 0, pending, *linked))
        self.areas[target] = Problem(BAD_DIGEST)
        store(self.handle, AREA_OFFSETS[target], raw)
        self.areas[target] = decode_area(raw)

    def note(self, pending: Pending, restrictions: int, openings: int) -> None:
        self._write(PENDING, pending, restrictions, openings)

    def cleared(self) -> bool:
        return all(isinstance(item, Area) and item.kind == CLEARED for item in self.areas)

    def clear(self, restrictions: int, openings: int) -> None:
        """一般保存全部成功之後才能呼叫。兩區都清空才算完成，放寬授權與正常關閉都要等它。"""
        for _ in AREA_OFFSETS:
            self._write(CLEARED, Pending(), restrictions, openings)


def new_file(generation: bytes, store_id: bytes, run: bytes, filler: bytes, hold: int = NOT_HELD, *, restrictions: int = 0, openings: int = 0) -> bytes:
    """第一次建立的完整內容。filler 是不可壓縮的內容，讓檔案系統真的配置空間。"""
    content = bytearray(filler[:FILE_BYTES])
    if len(content) != FILE_BYTES:
        raise ValueError("填充內容的長度不正確")
    first = encode_area(Area(CLEARED, generation, 1, store_id, restrictions, openings, run))
    digest = first[_AREA.size:HEADER_BYTES]
    second = encode_area(Area(CLEARED, generation, 2, store_id, restrictions, openings, run, 0, Pending(), 1, digest[:16]))
    mark = encode_run(RunMark(RUNNING, hold, generation, run, 1))
    for offset, raw in ((RUN_OFFSETS[0], mark), (RUN_OFFSETS[1], mark), (AREA_OFFSETS[0], first), (AREA_OFFSETS[1], second)):
        content[offset:offset + len(raw)] = raw
    return bytes(content)


def capacity() -> Dict[str, int]:
    return {"header": HEADER_BYTES, "room": ROOM, "revoked": ROOM // _REVOKED.size, "terms": ROOM // _TERMS.size, "sessions": ROOM // _SESSION.size}
