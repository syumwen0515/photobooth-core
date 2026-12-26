"""競爭測試共用：讓程式停在指定的地方，由測試決定誰先執行，不依賴等待時間或運氣。"""
import threading
from concurrent.futures import ThreadPoolExecutor

WAIT = 15  # 只在程式有錯、永遠等不到時才會用到


class Gate:
    """第 nth 次呼叫 owner.name 時停住，直到測試放行；其他次照常執行。"""

    def __init__(self, monkeypatch, owner, name, nth=1):
        self._reached, self._release = threading.Event(), threading.Event()
        self._real, self._left, self._count = getattr(owner, name), nth, threading.Lock()
        monkeypatch.setattr(owner, name, self)

    def __call__(self, *args, **kwargs):
        with self._count:
            self._left -= 1
            stop = self._left == 0
        if stop:
            self._reached.set()
            assert self._release.wait(WAIT), "測試沒有放行"
        return self._real(*args, **kwargs)

    def wait(self):
        assert self._reached.wait(WAIT), "程式沒有執行到預定的位置"

    def open(self):
        self._release.set()


def interrupt(gate, request, meanwhile):
    """request 停在 gate 時執行 meanwhile，再放行；回傳 request 的結果。"""
    with ThreadPoolExecutor(1) as pool:
        running = pool.submit(request)
        try:
            gate.wait()
            meanwhile()
        finally:
            gate.open()
        return running.result(WAIT)
