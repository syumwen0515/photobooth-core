"""一次性驗證：只在 probe 分支，不合併。在不同階段故意崩潰，看有沒有輸出、代碼是否保留。"""
import os, subprocess, sys, tempfile, pathlib, importlib.metadata as m
work = pathlib.Path(tempfile.mkdtemp())
(work / "test_x.py").write_text('''
import atexit, ctypes, os, sys, threading, time
W, MARK = os.environ["WHERE"], "PROBE-SECRET-VALUE"
def crash(*_):
    hidden = MARK
    ctypes.string_at(0)
class Late:
    def __del__(self): crash()
if W == "atexit": atexit.register(crash)
if W == "module-teardown": sys.modules["late_probe"] = Late()
if W == "native-thread":
    k = ctypes.WinDLL("kernel32")
    def later():
        k.CreateThread(None, 0, ctypes.c_void_p(0x10), None, 0, None); time.sleep(1)
    atexit.register(later)
def test_a():
    if W == "test": crash()
''')
print(sys.version, "pytest", m.version("pytest"), flush=True)
for where in ("none", "test", "atexit", "module-teardown", "native-thread"):
    for value in ("", "1"):
        done = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "test_x.py"], cwd=work, capture_output=True, text=True,
                              env={**os.environ, "WHERE": where, "PYTHONFAULTHANDLER": value})
        out = done.stdout + done.stderr
        print(f"RESULT {where:16} setting={value or '-'} exit=0x{done.returncode & 0xFFFFFFFF:08X} passed={'1 passed' in out} "
              f"report={'fatal exception' in out or 'Fatal Python' in out} leaked_value={'PROBE-SECRET' in out}", flush=True)
        if value and where not in ("none", "test"):
            print("\n".join(out.splitlines()[:14]), flush=True)
