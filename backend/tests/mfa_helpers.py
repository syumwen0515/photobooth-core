"""測試共用：像真正的驗證器 App 一樣計算驗證碼，並走完登入流程。"""
import base64
import subprocess
import sys
import time
from pathlib import Path

from app import auth, config, mfa_accounts, mfa_codes

BACKEND = Path(__file__).resolve().parents[1]


def totp(secret: str, offset: int = 0) -> str:
    """secret 是畫面上顯示的金鑰；offset 是往前或往後幾個 30 秒。"""
    raw = base64.b32decode(secret.replace(" ", "") + "=" * (-len(secret.replace(" ", "")) % 8))
    return mfa_codes.totp_at(raw, mfa_codes.time_step(time.time()) + offset)


def fresh_totp(username: str, secret: str) -> str:
    """一組還沒用過的驗證碼：測試不等 30 秒，直接把「上次使用」往前移。"""
    with auth.edit_accounts() as edit:
        edit.find(username)["mfa"]["last_step"] = 0
        edit.save()
    return totp(secret)


def post(client, path: str, **body):
    token = client.get("/api/auth/csrf").json()["token"]
    return client.post(path, json=body, headers={"X-CSRF-Token": token})


def finish_admin_setup(client) -> tuple:
    """密碼已經正確；以設定授權碼完成首次設定，回傳 (金鑰, 復原碼)。"""
    assert post(client, "/api/auth/mfa/setup-code", code=mfa_accounts.create_setup_code()).status_code == 200
    secret = post(client, "/api/auth/mfa/setup").json()["secret"]
    response = post(client, "/api/auth/mfa/setup/confirm", code=totp(secret))
    assert response.status_code == 200, response.text
    return secret, response.json()["recovery_codes"]


def enable(username: str) -> tuple:
    """不經過網頁，直接替帳號開啟 MFA；回傳 (金鑰, 復原碼)。"""
    secret = mfa_codes.new_totp_secret()
    identity = auth.identity_of(auth.find_account(username))
    _, codes = mfa_accounts.enable(identity, secret, mfa_codes.totp_at(secret, mfa_codes.time_step(time.time())))
    return mfa_codes.secret_text(secret), codes


def run_cli(*args: str, env: dict) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "app.settings_cli", *args], cwd=BACKEND, env=env,
        capture_output=True, text=True, encoding="utf-8", timeout=60, check=False,
    )


def run_python(code: str, env: dict) -> subprocess.Popen:
    """另一個真正的 Python 程序。"""
    return subprocess.Popen(
        [sys.executable, "-c", code], cwd=BACKEND, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, text=True, encoding="utf-8",
    )


assert config.MFA_SECRETS_DIR.name == "secrets", "測試必須使用暫存的受保護資料夾"
