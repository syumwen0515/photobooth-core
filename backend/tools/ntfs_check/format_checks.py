"""用隨機的故障檢查應急紀錄的格式與判斷規則。這是模型，不是產品程式，也不是 Windows 或實體 SSD 的測試結果。

    python tools/ntfs_check/format_checks.py --json 結果.json
"""

import argparse
import hashlib
import json
import platform
import random
import sys
from collections import Counter
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 嵌入版 Python 不會自己加入這個資料夾
import emergency_format as fmt  # noqa: E402

SECTOR = 512
GENERATION, STORE = b"G" * 16, b"store-01"
FILLER = bytes(range(256)) * (fmt.FILE_BYTES // 256)


BEFORE, HALF, AFTER, FAILED = "執行前中斷", "寫到一半中斷", "完成後中斷", "回報失敗"


class Crash(Exception):
    """斷電或程序被結束：之後的步驟都沒有執行。"""


class Disk:
    """固定大小的檔案。每次寫入可能成功、回報失敗，或途中斷電；後兩種只有任意一部分磁區寫進去。"""

    def __init__(self, content: bytes, rng: Optional[random.Random] = None, fail: float = 0, crash: float = 0) -> None:
        self.content, self.rng, self.fail, self.crash, self.at = bytearray(content), rng, fail, crash, 0
        self.most: Optional[int] = None  # 一次最多讀寫幾個位元組
        self.plan: Optional[Tuple[int, str]] = None  # 第幾次寫入要怎麼中斷；指定時不用隨機
        self.writes = 0

    def seek(self, offset: int) -> None:
        self.at = offset

    def write(self, data: bytes) -> int:
        data = bytes(data[:self.most])
        if self.plan:
            self.writes += 1
            if self.writes == self.plan[0]:
                return self._planned(data, self.plan[1])
        chance = self.rng.random() if self.rng else 1
        if chance < self.fail + self.crash:
            part = self.rng.choice((0, 0.5, 1))
            for start in range(0, len(data), SECTOR):
                if self.rng.random() < part:
                    self.content[self.at + start:self.at + start + SECTOR] = data[start:start + SECTOR]
            raise Crash if chance < self.crash else OSError("模擬的寫入失敗")
        self.content[self.at:self.at + len(data)] = data
        return len(data)

    def _planned(self, data: bytes, when: str) -> int:
        size = {BEFORE: 0, HALF: len(data) // 2 // SECTOR * SECTOR or SECTOR // 2, AFTER: len(data), FAILED: len(data)}[when]
        self.content[self.at:self.at + size] = data[:size]
        raise OSError("模擬的寫入失敗") if when == FAILED else Crash

    def read(self, length: int) -> bytes:
        return bytes(self.content[self.at:self.at + min(length, self.most or length)])

    def sync(self) -> None:
        pass


# ── 取件授權的模型 ──

GRANTS = tuple(bytes([0] * 7 + [number]) for number in (1, 2, 3))
SESSIONS = tuple(bytes([1] * 7 + [number]) for number in (1, 2))


class Rules:
    """三張照片、兩個場次。期限用數字表示，0 是不能取件。"""

    def __init__(self, grants=None, sessions=None) -> None:
        self.grants = grants or {GRANTS[0]: (SESSIONS[0], -1, 0), GRANTS[1]: (SESSIONS[0], -1, 0), GRANTS[2]: (SESSIONS[1], 20, 0)}
        self.sessions = sessions or {SESSIONS[0]: (70, 0), SESSIONS[1]: (30, 0)}

    def copy(self) -> "Rules":
        return Rules(dict(self.grants), dict(self.sessions))

    def until(self, grant: bytes) -> int:
        session, own, stopped = self.grants[grant]
        limit, ended = self.sessions[session]
        return 0 if stopped or ended else limit if own < 0 else own

    def limits(self) -> Tuple[int, ...]:
        return tuple(self.until(grant) for grant in GRANTS)

    def sha256(self) -> bytes:
        return hashlib.sha256(repr((sorted(self.grants.items()), sorted(self.sessions.items()))).encode()).digest()

    def apply(self, pending: fmt.Pending) -> None:
        """只會收緊；套用後反而較晚的改成不能取件。"""
        before = {grant: self.until(grant) for grant in GRANTS}
        for key, item in pending.sessions.items():
            limit, ended = self.sessions[key]
            self.sessions[key] = (min(limit, item.until), int(ended or item.revoked))
        for grant, item in pending.terms.items():
            self.grants[grant] = (item.session, item.until, self.grants[grant][2])
        for grant in pending.revoked:
            self.grants[grant] = (*self.grants[grant][:2], 1)
        for grant in GRANTS:
            if self.until(grant) > before[grant]:
                self.grants[grant] = (*self.grants[grant][:2], 1)


def merged(saved: Rules, now: Rules) -> fmt.Pending:
    """已經保存的和記憶體的差別，就是待處理的最終狀態。"""
    revoked = {grant: fmt.Revoked() for grant in GRANTS if now.grants[grant][2] and not saved.grants[grant][2]}
    terms = {grant: fmt.Terms(*now.grants[grant][:2]) for grant in GRANTS
             if grant not in revoked and now.grants[grant][:2] != saved.grants[grant][:2]}
    sessions = {key: fmt.Session(value[0], value[0], 0, bool(value[1])) for key, value in now.sessions.items() if value != saved.sessions[key]}
    return fmt.Pending(revoked, terms, sessions)


VERIFY, START, ACCESS, CLEAR_1, CLEAR_2, DECISION, MARK_1, MARK_2, OPEN, RESULT = (
    "核對密碼、驗證碼與資料版本", "寫入開始確認", "完整保存授權", "清空第一區", "清空第二區", "寫入恢復決策", "寫入第一格解除標記", "寫入第二格解除標記",
    "記憶體開放取件", "寫入結果（補充）")
CONFIRM_STEPS = (VERIFY, START, ACCESS, CLEAR_1, CLEAR_2, DECISION, MARK_1, MARK_2, OPEN, RESULT)
_DISK_WRITES = {CLEAR_1: 1, CLEAR_2: 2, MARK_1: 3, MARK_2: 4}


class Host:
    """一台主機的一生：啟動、收緊、放寬、正常停止、斷電與 admin 確認。truth 是管理員操作之後應有的結果。"""

    def __init__(self, rng: random.Random, faults: bool = True) -> None:
        self.rng, self.faults, self.seen = rng, faults, Counter()
        self.disk = Disk(fmt.new_file(GENERATION, STORE, bytes(16), FILLER), rng)
        self.saved, self.restrictions, self.openings = Rules(), 0, 0          # 授權檔
        self.truth, self.memory = self.saved.copy(), self.saved.copy()
        self.counts, self.runs, self.hold, self.on = (0, 0), 0, fmt.NOT_HELD, False
        self.confirmed = True  # 上次異常之後 admin 已經確認過
        self.audit: List[Tuple[str, int]] = []               # 已經寫進磁碟的操作紀錄：（種類, 第幾次執行）
        self.plan: Optional[Tuple[str, str]] = None          # 指定確認的哪一步、怎麼中斷
        mark = fmt.encode_run(fmt.RunMark(fmt.CLOSED, 0, GENERATION, bytes(16), 1, 0, self.saved.sha256()))
        for at in fmt.RUN_OFFSETS:
            self.disk.content[at:at + len(mark)] = mark

    # 授權檔沿用目前的做法：替換檔案，不是舊的就是新的
    def _save(self, rules: Rules, counts: Tuple[int, int]) -> bool:
        chance = self.rng.random() if self.faults else 1
        if chance < 0.04:
            raise Crash
        if chance < 0.3:
            return False
        self.saved, (self.restrictions, self.openings) = rules.copy(), counts
        if chance < 0.34:
            raise Crash
        return True

    def _mark(self, state: int, hold: int, pending: Optional[fmt.Area] = None) -> bool:
        raw = fmt.encode_run(fmt.RunMark(state, hold, GENERATION, self.runs.to_bytes(16, "big"), self.runs, 0, self.saved.sha256(),
                                         *((pending.seq, pending.digest) if pending else (0, bytes(32))), self.counts[0]))
        try:
            for at in fmt.RUN_OFFSETS:
                fmt.store(self.disk, at, raw)
            return True
        except OSError:
            return False

    def boot(self) -> None:
        access = fmt.Access(STORE, self.restrictions, self.openings, self.saved.sha256(), SESSIONS)
        verdict = fmt.judge(bytes(self.disk.content), access, GENERATION)
        memory = self.saved.copy()
        memory.apply(verdict.pending)
        limits, want = memory.limits(), self.truth.limits()
        assert all(now <= before for now, before in zip(limits, self.saved.limits())), "重新套用後反而放寬"
        assert all(now >= right for now, right in zip(limits, want)), "舊的紀錄蓋掉了後來合法的放寬"
        assert verdict.hold == fmt.HELD_UNKNOWN or limits == want, "沒有說明可能有遺失，結果卻不同"
        assert verdict.hold or self.confirmed, "還沒有確認就恢復取件"
        self.seen[("正常", "可以完整恢復", "可能有遺失")[verdict.hold]] += 1
        self.seen["確實有遺失，已經暫停"] += limits != want
        self.confirmed = self.confirmed and not verdict.hold
        self.truth, self.memory = memory.copy(), memory
        noted = verdict.latest.restrictions if verdict.latest else 0  # 不重複使用應急紀錄用過的次數
        self.counts, self.hold, self.runs, self.on = (max(self.restrictions, noted), self.openings), verdict.hold, self.runs + 1, False
        if self._mark(fmt.RUNNING, self.hold):
            self.journal = fmt.Journal(self.disk, GENERATION, STORE, self.runs.to_bytes(16, "big"))
            self.on = True

    def _settle(self) -> bool:
        """全部保存，並把兩區清空。"""
        if not self._save(self.memory, self.counts):
            return False
        if not self.journal.cleared():
            try:
                self.journal.clear(*self.counts)
            except OSError:
                return False
        return True

    def tighten(self) -> None:
        after, grant, session = self.memory.copy(), self.rng.choice(GRANTS), self.rng.choice(SESSIONS)
        old, kind = after.grants[grant], self.rng.randrange(5)
        if kind == 0:
            after.grants[grant] = (*old[:2], 1)
        elif kind == 1:
            after.grants[grant] = (old[0], self.rng.randint(1, 70), old[2])
        elif kind == 2:
            after.grants[grant] = (session, -1, old[2])
        elif kind == 3:
            after.sessions[session] = (self.rng.randint(1, 70), after.sessions[session][1])
        else:
            after.sessions[session] = (after.sessions[session][0], 1)
        if any(now > before for now, before in zip(after.limits(), self.memory.limits())) \
                or after.sessions[session][0] > self.memory.sessions[session][0]:
            return
        self.memory, self.truth, self.counts = after, after.copy(), (self.counts[0] + 1, self.counts[1])
        pending = merged(self.saved, after)
        if pending.empty():
            return  # 和授權檔相同，沒有新的收緊
        try:
            self.journal.note(pending, *self.counts)
        except OSError:
            self.seen["意圖寫入失敗，仍然停用"] += 1
        if self._save(after, self.counts) and self.rng.random() < 0.3:
            self._settle()

    def loosen(self) -> None:
        """延長、補發之類的放寬：先全部保存並清空，做不到就拒絕；寫入成功才生效。"""
        if self.hold or not self._settle():
            self.seen["拒絕放寬"] += 1
            return
        after, grant = self.memory.copy(), self.rng.choice(GRANTS)
        after.grants[grant] = (after.grants[grant][0], self.rng.randint(40, 99), 0)
        after.sessions = {key: (limit + self.rng.randint(0, 9), ended) for key, (limit, ended) in after.sessions.items()}
        counts = (self.counts[0], self.counts[1] + 1)
        before, self.memory = self.memory, after
        self.truth = after.copy()  # 寫入後、回報前斷電：授權檔是新的就算完成
        try:
            done = self._save(after, counts)
        except Crash:
            if self.openings != counts[1]:
                self.truth = before.copy()
            raise
        if done:
            self.counts = counts
            self.seen["完成放寬"] += 1
        else:
            self.memory, self.truth = before, before.copy()

    def stop(self) -> None:
        if self._settle():
            self.seen["正常關閉"] += self._mark(fmt.CLOSED, self.hold)
        else:
            newest, problems = fmt.latest_area(tuple(self.journal.areas), GENERATION)
            full = self.saved.copy()
            if newest and not problems and newest.kind == fmt.PENDING:
                full.apply(newest.pending)
                if full.limits() == self.memory.limits() and self.counts[0] == max(newest.restrictions, self.restrictions):
                    self._mark(fmt.STOPPED_WITH_PENDING, self.hold, newest)

    def _step(self, name: str, act: Callable[[], bool], during: float = 0.02) -> bool:
        """確認的一步。中斷時之後都不執行；回報失敗時維持暫停。"""
        when = self.plan[1] if self.plan and self.plan[0] == name else None
        if when is None and self.faults:
            chance = self.rng.random()
            when = BEFORE if chance < during / 2 else AFTER if chance < during else FAILED if chance < during * 3 else None
        if when in (BEFORE, HALF):  # 只有一行或整個檔案替換：寫到一半和沒有寫入相同
            raise Crash
        if when == FAILED:
            return False
        done = act()
        if when == AFTER:
            raise Crash
        return done

    def _record(self, kind: str) -> bool:
        self.audit.append((kind, self.runs))
        return True

    def confirm(self) -> None:
        """恢復取件。正式提交點是兩格解除標記都寫入、同步並讀回相同；在那之前任何一步沒有完成，記憶體都維持暫停。"""
        if not self.hold:
            return
        before = fmt.NOT_HELD
        try:
            if self._step(VERIFY, lambda: True) and self._step(START, lambda: self._record(START)) \
                    and self._step(ACCESS, lambda: self._save(self.memory, self.counts)) and self._clear() \
                    and self._step(DECISION, lambda: self._record(DECISION)):
                if self._mark(fmt.RUNNING, before):
                    self._open()
                else:
                    self._mark(fmt.RUNNING, self.hold)  # 盡量寫回暫停；寫不回也不會開放，因為執行中的標記一律當成異常
        finally:
            assert self.hold or self.confirmed, "確認沒有完成，卻曾經開放取件"

    def _clear(self) -> bool:
        try:
            self.journal.clear(*self.counts)
            return True
        except OSError:
            return False

    def _open(self) -> None:
        """已經提交。開放之前再核對一次所有必要證據都在磁碟上；之後的結果紀錄只是補充。"""
        raws = [fmt.decode_run(bytes(self.disk.content[at:at + fmt.BLOCK])) for at in fmt.RUN_OFFSETS]
        assert raws[0] == raws[1] and raws[0].hold == fmt.NOT_HELD and raws[0].run == self.runs.to_bytes(16, "big"), "沒有解除標記就開放"
        assert raws[0].access == self.saved.sha256() == self.memory.sha256(), "授權沒有完整保存就開放"
        assert self.journal.cleared(), "應急紀錄沒有清空就開放"
        assert {(START, self.runs), (DECISION, self.runs)} <= set(self.audit), "沒有必要的操作紀錄就開放"
        self._step(OPEN, self._opened)
        self._step(RESULT, lambda: self._record(RESULT))

    def _opened(self) -> bool:
        self.hold, self.confirmed = fmt.NOT_HELD, True
        self.seen["admin 確認"] += 1
        return True

    def live(self, steps: int) -> None:
        for _ in range(steps):
            self.disk.fail, self.disk.crash = (0.12, 0.05) if self.faults else (0, 0)
            try:
                self.boot()
                for _ in range(self.rng.randint(0, 6) if self.on else 0):
                    self.rng.choice((self.tighten, self.tighten, self.loosen, self.confirm))()
                if self.on and self.rng.random() < 0.6:
                    self.stop()
            except Crash:
                self.seen["途中斷電"] += 1


def lifetimes(count: int, seed: int = 1) -> Dict[str, int]:
    seen: Counter = Counter()
    for number in range(count):
        host = Host(random.Random(seed * 1_000_003 + number))
        host.live(8)
        seen += host.seen
    return dict(seen)


def confirmations() -> List[Dict[str, Any]]:
    """恢復取件的每一步，各用四種方式中斷，再重新啟動。起點是斷電後判定可能有遺失，而且有一筆停用還沒保存。"""
    rows = []
    for name in CONFIRM_STEPS:
        for when in (BEFORE, HALF, AFTER, FAILED):
            if name in (VERIFY, OPEN) and when in (HALF, FAILED):
                continue  # 只有記憶體，沒有寫到一半或寫入失敗
            host = Host(random.Random(0), faults=False)
            host.boot()
            host.memory.grants[GRANTS[0]] = (*host.memory.grants[GRANTS[0]][:2], 1)
            host.truth, host.counts = host.memory.copy(), (host.counts[0] + 1, host.counts[1])
            host.journal.note(merged(host.saved, host.memory), *host.counts)
            host.boot()  # 斷電
            host.disk.writes = 0
            if name in _DISK_WRITES:
                host.disk.plan = (_DISK_WRITES[name], when)
            else:
                host.plan = (name, when)
            running = True
            try:
                host.confirm()
            except Crash:
                running = False
            host.disk.plan = host.plan = None
            marks = [fmt.decode_run(bytes(host.disk.content[at:at + fmt.BLOCK])) for at in fmt.RUN_OFFSETS]
            areas = [fmt.decode_area(bytes(host.disk.content[at:at + fmt.AREA_BYTES])) for at in fmt.AREA_OFFSETS]
            opened = host.hold == fmt.NOT_HELD
            row = {"步驟": name, "中斷": when, "服務": "繼續執行" if running else "停止", "記憶體開放取件": opened and running, "曾經開放取件": opened,
                   "授權已完整保存": host.saved.sha256() == host.truth.sha256(),
                   "已清空的區": sum(isinstance(item, fmt.Area) and item.kind == fmt.CLEARED for item in areas),
                   "解除標記的格": sum(isinstance(item, fmt.RunMark) and item.hold == fmt.NOT_HELD for item in marks),
                   "操作紀錄": [kind for kind, _run in host.audit]}
            host.boot()
            rows.append(row | {"重新啟動後": {fmt.NOT_HELD: "正常", fmt.HELD_RECOVERABLE: "A", fmt.HELD_UNKNOWN: "B"}[host.hold],
                               "停用仍然有效": host.memory.until(GRANTS[0]) == 0})
    return rows


def torn_areas(count: int, seed: int = 2) -> Dict[str, int]:
    """新內容只有任意一部分磁區寫入時，只能是完整的舊內容、完整的新內容，或明確的錯誤。"""
    rng, seen = random.Random(seed), Counter()
    ids = [number.to_bytes(8, "big") for number in range(1, 900)]

    def area(seq: int, most: int) -> fmt.Area:
        chosen = {key: fmt.Revoked() for key in rng.sample(ids, rng.randint(1, most))}
        return fmt.Area(fmt.PENDING, GENERATION, seq, STORE, seq, 0, pending=fmt.Pending(chosen))

    for _ in range(count):
        old, new = area(1, 60), area(2, 300)
        mixed = bytearray(fmt.encode_area(old).ljust(fmt.AREA_BYTES, b"\0"))
        raw, share = fmt.encode_area(new), rng.choice((0.1, 0.5, 0.97, 1))
        for start in range(0, len(raw), SECTOR):
            if rng.random() < share:
                mixed[start:start + SECTOR] = raw[start:start + SECTOR]
        found = fmt.decode_area(bytes(mixed))
        if isinstance(found, fmt.Problem):
            seen[found.reason] += 1
        else:
            assert found.pending in (old.pending, new.pending), "混合內容被採用"
            seen["完整的新內容" if found.seq == 2 else "完整的舊內容"] += 1
    return dict(seen)


def damaged_inputs(count: int, seed: int = 3) -> Dict[str, int]:
    """任意截斷、任意位元與任意內容：一律得到明確的結果，不會拋出例外。"""
    rng, seen = random.Random(seed), Counter()
    grant, session = GRANTS[0], SESSIONS[0]
    raw = fmt.encode_area(fmt.Area(fmt.PENDING, GENERATION, 3, STORE, 1, 0, pending=fmt.Pending(
        {GRANTS[1]: fmt.Revoked()}, {grant: fmt.Terms(session, 5)}, {session: fmt.Session(9, 9, 0)})))
    used = fmt.HEADER_BYTES + 16 + 32 + 40
    for read, content, size in ((fmt.decode_area, raw, used), (fmt.decode_run, fmt.encode_run(fmt.RunMark(fmt.RUNNING, 0, GENERATION, STORE * 2, 1)), 176)):
        for length in range(len(content) + 1):
            found = read(content[:length])
            assert isinstance(found, fmt.Problem) == (length < size), length
            seen["截斷"] += 1
        for bit in range(size * 8):
            changed = bytearray(content)
            changed[bit // 8] ^= 1 << bit % 8
            assert isinstance(read(bytes(changed)), fmt.Problem), bit
            seen["改變一個位元"] += 1
    access = fmt.Access(STORE, 0, 0, bytes(32), SESSIONS)
    for _ in range(count):
        size = rng.choice((0, 1, rng.randint(0, fmt.FILE_BYTES + 9), fmt.FILE_BYTES))
        assert fmt.judge(rng.randbytes(size), access, GENERATION).hold == fmt.HELD_UNKNOWN
        seen["任意內容的整個檔案"] += 1
    return dict(seen)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="檢查應急紀錄的格式原型（模型，不是 Windows 實測）")
    parser.add_argument("--lifetimes", type=int, default=20000)
    parser.add_argument("--torn", type=int, default=20000)
    parser.add_argument("--random", type=int, default=2000)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args(argv)
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="replace")
    result: Dict[str, Any] = {
        "evidence": "格式原型測試", "python": platform.python_version(), "system": platform.system(), "capacity": fmt.capacity(),
        "lifetimes": {"hosts": args.lifetimes, **lifetimes(args.lifetimes)}, "torn": torn_areas(args.torn), "damaged": damaged_inputs(args.random),
        "confirmations": confirmations(),
        "status": "通過", "not_proved": ["Windows NTFS", "Windows 正式服務環境", "實體 SSD 斷電"],
    }
    text = json.dumps(result, ensure_ascii=False, indent=2)
    print(text)
    if args.json:
        args.json.write_text(text + "\n", encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
