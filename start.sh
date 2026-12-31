#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
VENV_DIR="$PROJECT_DIR/.venv"
PYTHON_BIN="${PYTHON_BIN:-python3}"
PORT="${PORT:-8000}"
REQUIREMENTS_FILE="$PROJECT_DIR/backend/requirements.lock.txt"
INSTALL_MARKER="$VENV_DIR/.requirements-installed"

fail() {
    printf '\n[錯誤] %s\n' "$1" >&2
    shift
    printf '  %s\n' "$@" >&2
    exit 1
}

supported_python() {
    "$1" -c 'import sys; sys.exit(sys.version_info < (3, 12))' >/dev/null 2>&1
}

# 只建立 .venv；照片與設定在 backend/storage，不會更動
create_venv() {
    command -v "$PYTHON_BIN" >/dev/null 2>&1 || fail "找不到 $PYTHON_BIN。" \
        "請先安裝 Python 3.12 以上版本，再重新執行 ./start.sh。" \
        "Ubuntu 24.04：sudo apt install python3 python3-venv"
    supported_python "$PYTHON_BIN" || fail "需要 Python 3.12 以上，目前是 $("$PYTHON_BIN" --version 2>&1)。" \
        "已另外安裝新版時，請指定它：PYTHON_BIN=python3.12 ./start.sh" \
        "Debian 12、Ubuntu 22.04 內建的版本較舊，安裝方式見 deploy/README.md 第 2 節。"
    rm -rf -- "$VENV_DIR"
    "$PYTHON_BIN" -m venv "$VENV_DIR" || {
        rm -rf -- "$VENV_DIR"
        fail "無法建立 Python 虛擬環境。" \
            "請安裝對應的 venv 套件（例如 sudo apt install python3-venv），並確認磁碟還有空間。"
    }
}

if ! supported_python "$VENV_DIR/bin/python" || ! "$VENV_DIR/bin/python" -m pip --version >/dev/null 2>&1; then
    if [[ -e "$VENV_DIR" ]]; then
        echo "虛擬環境不完整或 Python 版本太舊，重新建立 .venv（不會動到照片與設定）……"
    fi
    create_venv
fi

# 標記是上次裝好的鎖檔內容，不看檔案時間：保留舊檔案時間的部署方式會讓新鎖檔看起來比標記舊
if ! cmp -s "$REQUIREMENTS_FILE" "$INSTALL_MARKER"; then
    echo "安裝需要的套件，第一次約需幾分鐘……"
    "$VENV_DIR/bin/python" -m pip install --require-hashes -r "$REQUIREMENTS_FILE" || fail "套件安裝失敗。" \
        "請確認網路連線與磁碟空間，再重新執行 ./start.sh；會從失敗的地方繼續，不會動到照片與設定。"
    cp -- "$REQUIREMENTS_FILE" "$INSTALL_MARKER"
fi

# 每次啟動都檢查：安裝標記只代表鎖檔的套件裝好了，不代表舊套件已經移除
"$VENV_DIR/bin/python" "$PROJECT_DIR/backend/tools/remove_retired_packages.py" || fail "無法移除不再使用的舊套件。" \
    "原因與處理方式顯示在上方，完成後重新執行 ./start.sh；不會動到照片與設定。"

cd "$PROJECT_DIR/backend"
exec "$VENV_DIR/bin/python" -m uvicorn app.main:app --no-proxy-headers --workers 1 --host 0.0.0.0 --port "$PORT"
