"""tools/check_environment.py：Windows 服務啟動前確認套件和鎖檔相同，不連網路。"""

import subprocess
import sys
from pathlib import Path

import pytest

BACKEND = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BACKEND / "tools"))
import check_environment as check  # noqa: E402

LOCK = """# comment
nh3==0.3.8 \\
    --hash=sha256:00
    # via -r requirements.txt
Some_Package==1.0 ; sys_platform == 'nowhere' \\
    --hash=sha256:00
"""


class Package:
    def __init__(self, name, version, folder):
        self.metadata, self.version, self.folder = {"Name": name}, version, folder

    def locate_file(self, _):
        return self.folder


@pytest.fixture
def environment(monkeypatch, tmp_path):
    """假的環境：nh3 正確，另外有一個不在鎖檔裡的套件。"""
    def run(*packages, retired=()):
        monkeypatch.setattr(check.retired, "installed", lambda: list(retired))
        return check.problems({"nh3": "0.3.8"}, packages, tmp_path)
    run.package = lambda name, version, folder=tmp_path / "Lib": Package(name, version, folder)
    return run


def test_only_what_this_system_needs_is_read():
    assert check.locked(LOCK) == {"nh3": "0.3.8"}
    real = check.locked(check.LOCK_FILE.read_text(encoding="utf-8"))
    assert real["nh3"] == "0.3.8" and "bleach" not in real and ("uvloop" in real) == (sys.platform != "win32")


@pytest.mark.parametrize("text", ["", "# only a comment", "nh3>=0.3.8", "nh3 @ https://example.com/nh3.whl"])
def test_unreadable_lock_file_is_not_a_pass(text):
    with pytest.raises(ValueError):
        check.locked(text)


def test_matching_environment_passes_and_other_packages_are_ignored(environment):
    assert environment(environment.package("NH3", "0.3.8"), environment.package("other", "9")) == []
    assert environment(environment.package("nh3", "0.3.8"), retired=["webencodings"]) == []


def test_every_difference_is_reported(environment, tmp_path):
    package = environment.package
    assert environment() == ["nh3 0.3.8 is missing"]
    assert environment(package("nh3", "0.3.7")) == ["nh3 is 0.3.7 instead of 0.3.8"]
    assert len(environment(package("nh3", "0.3.8"), package("nh3", "0.3.7"))) == 1
    assert "outside this Python" in environment(package("nh3", "0.3.8", tmp_path.parent))[0]
    assert environment(package("nh3", "0.3.8"), retired=["bleach"]) == ["bleach must not be installed"]


@pytest.mark.parametrize("broken", ["locked", "problems"])
def test_a_check_that_cannot_finish_fails(monkeypatch, capsys, broken):
    def fail(*_):
        raise OSError("無法讀取")
    monkeypatch.setattr(check, broken, fail)
    assert check.main() == 1
    assert capsys.readouterr().out.isascii()


def test_damaged_package_fails_even_when_it_is_listed(monkeypatch, capsys):
    monkeypatch.setattr(check, "problems", lambda *_: [])
    assert check.main() == 0
    monkeypatch.setattr(check, "IMPORTS", ("nh3_missing_file",))
    assert check.main() == 1 and "could not finish" in capsys.readouterr().out


def test_it_runs_as_a_file_without_the_script_folder_on_the_path():
    """嵌入版 Python 不會把指令檔的資料夾加進搜尋路徑；-I 的行為相同。"""
    result = subprocess.run([sys.executable, "-I", str(BACKEND / "tools" / "check_environment.py")], capture_output=True, text=True)
    assert result.stdout.startswith("Python: ") and "Traceback" not in result.stderr


def test_service_scripts_never_install_at_start():
    start = (BACKEND.parent / "deploy" / "start-service.ps1").read_text(encoding="ascii")
    assert "check_environment.py" in start and "upgrade-service.ps1" in start and "pip" not in start
    upgrade = (BACKEND.parent / "deploy" / "upgrade-service.ps1").read_text(encoding="ascii")
    assert upgrade.index("--require-hashes") < upgrade.index("'remove_retired_packages.py'") < upgrade.index("'check_environment.py'") < upgrade.index("Upgrade complete. ")
