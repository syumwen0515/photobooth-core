"""start.sh：Python 版本太舊時說明原因，不完整的虛擬環境會重建，且不動照片與設定。"""

import os
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="start.sh 只在 Linux／macOS 使用")

# 假的 Python：只認得 start.sh 會用到的幾種呼叫，並記錄建立與安裝
FAKE_PYTHON = """#!/usr/bin/env bash
case "$*" in
  "-c "*) exit {supported} ;;
  "--version") echo "Python {version}" ;;
  "-m pip --version") exit 0 ;;
  "-m venv "*) echo venv >> "$CALLS"; mkdir -p "$3/bin"; cp "$0" "$3/bin/python" ;;
  "-m pip install "*) echo install >> "$CALLS"; exit "${{PIP_EXIT:-0}}" ;;
  *"/backend/tools/remove_retired_packages.py") echo clean >> "$CALLS"; exit "${{CLEAN_EXIT:-0}}" ;;
  "-m uvicorn "*) echo run >> "$CALLS" ;;
esac
"""


def _executable(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "project"
    (root / "backend" / "storage").mkdir(parents=True)
    (root / "backend" / "storage" / "photo.jpg").write_text("photo")
    (root / "backend" / "requirements.lock.txt").write_text("")
    shutil.copy(REPO / "start.sh", root / "start.sh")
    return root


def _start(project, supported=True, **env):
    python = _executable(project.parent / "python", FAKE_PYTHON.format(
        supported=0 if supported else 1, version="3.12.3" if supported else "3.11.2"))
    calls = project.parent / "calls"
    calls.unlink(missing_ok=True)
    result = subprocess.run(["bash", str(project / "start.sh")], capture_output=True, text=True,
                            env={**os.environ, "PYTHON_BIN": str(python), "CALLS": str(calls), **env})
    assert (project / "backend" / "storage" / "photo.jpg").read_text() == "photo"
    return result, calls.read_text().split() if calls.exists() else []


def test_first_start_installs_and_later_starts_do_not(project):
    assert _start(project)[1] == ["venv", "install", "clean", "run"]
    assert _start(project)[1] == ["clean", "run"]


def test_old_python_is_explained(project):
    result, calls = _start(project, supported=False)
    assert result.returncode == 1 and calls == []
    assert "3.12" in result.stderr and "3.11.2" in result.stderr


def test_incomplete_environment_is_rebuilt(project):
    (project / ".venv" / "bin").mkdir(parents=True)
    assert _start(project)[1] == ["venv", "install", "clean", "run"]


def test_failed_installation_is_explained_and_retried(project):
    result, calls = _start(project, PIP_EXIT="1")
    assert result.returncode == 1 and "run" not in calls
    assert "套件安裝失敗" in result.stderr
    assert _start(project)[1] == ["install", "clean", "run"]


def test_old_packages_must_be_removed_before_starting(project):
    """移除不了時不啟動；安裝標記已經寫好、而且比鎖檔新，之後每次啟動仍然要檢查。"""
    result, calls = _start(project, CLEAN_EXIT="1")
    assert result.returncode == 1 and calls == ["venv", "install", "clean"]
    assert "舊套件" in result.stderr
    assert _start(project, CLEAN_EXIT="1")[1] == ["clean"]
    assert _start(project)[1] == ["clean", "run"]


@pytest.mark.parametrize("old_marker", ["", "installed\n", "bleach==6.4.0\n"])
def test_upgrade_installs_even_when_the_marker_looks_newer(project, old_marker):
    """舊版留下的標記比新鎖檔新時，也要先安裝新套件再移除舊的，否則服務會缺少 nh3 而無法啟動。"""
    _start(project)
    (project / "backend" / "requirements.lock.txt").write_text("nh3==0.3.8\n")
    marker = project / ".venv" / ".requirements-installed"
    marker.write_text(old_marker)
    os.utime(project / "backend" / "requirements.lock.txt", (1, 1))
    assert _start(project)[1] == ["install", "clean", "run"]
    assert _start(project)[1] == ["clean", "run"]
