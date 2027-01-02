"""設定授權碼的時間邊界（RISK-34）：主機時間由測試控制，不受執行速度影響。"""
import base64
import json
import time
from types import SimpleNamespace

import pytest

from app import auth, config, mfa_accounts, mfa_codes, private_dir
from mfa_helpers import post
from test_mfa_login import _password, _signed_in, accounts  # noqa: F401

LIFETIME = config.MFA_SETUP_SECONDS
ADVANCE_PER_READ = 0.0002  # 真實時間在兩次讀取之間也會前進


class Clock:
    """每讀一次就往前走一點；reads 記下讀到的每個時間。"""

    def __init__(self) -> None:
        self.start = float(int(time.time()))  # 剛好整秒
        self.now = self.start
        self.reads: list = []

    def time(self) -> float:
        value = self.now
        self.reads.append(value)
        self.now += ADVANCE_PER_READ
        return value


@pytest.fixture
def clock(accounts, monkeypatch):  # noqa: F811
    clock = Clock()
    monkeypatch.setattr(mfa_accounts, "time", SimpleNamespace(time=clock.time))
    return clock


def _record() -> dict:
    return json.loads(private_dir.path().joinpath(config.MFA_SETUP_CODE_FILE_NAME).read_text(encoding="utf-8"))


def _change_record(**changes) -> None:
    private_dir.replace_file(config.MFA_SETUP_CODE_FILE_NAME, json.dumps({**_record(), **changes}).encode("ascii"), "測試")


def _send(code):
    return post(_password(), "/api/auth/mfa/setup-code", code=code)


def _refused(code) -> bool:
    response = _send(code)
    return (response.status_code, response.json().get("reason")) == (403, "no_setup_code")


CREATED_AT = {
    "同一秒": 0.2,
    "剛好整秒": 0.0,
    "跨過整秒": 1 - ADVANCE_PER_READ / 2,  # 第一次讀取在這一秒，下一次讀取已經是下一秒
}
CREATE = {
    "create-setup-code": mfa_accounts.create_setup_code,
    "reset-mfa admin": lambda: mfa_accounts.reset_from_server("admin"),
}


def _create_at(clock, create, offset) -> str:
    if create is not mfa_accounts.create_setup_code:  # reset-mfa 先寫入修改時間，也會讀一次主機時間
        offset -= ADVANCE_PER_READ
    clock.now = clock.start + offset
    return create()


@pytest.mark.parametrize("create", CREATE.values(), ids=CREATE)
@pytest.mark.parametrize("offset", CREATED_AT.values(), ids=CREATED_AT)
def test_a_new_code_works_wherever_the_second_ends(clock, create, offset):
    code = _create_at(clock, create, offset)
    record = _record()
    assert record["expires_at"] - record["created_at"] == LIFETIME
    assert _send(code).status_code == 200


def test_the_crossing_case_really_crosses_a_second(clock):
    """上面的「跨過整秒」如果不再跨過，就檢查不到 RISK-34。"""
    clock.now = clock.start + CREATED_AT["跨過整秒"]
    mfa_accounts.create_setup_code()
    assert int(clock.reads[0]) == clock.start and int(clock.now) == clock.start + 1
    assert _record()["created_at"] == clock.start


def test_valid_until_one_second_before_the_end(clock):
    code = mfa_accounts.create_setup_code()
    clock.now = _record()["expires_at"] - 1
    assert _send(code).status_code == 200


def test_refused_exactly_at_the_end(clock):
    code = mfa_accounts.create_setup_code()
    clock.now = _record()["expires_at"]
    assert _refused(code)


def test_a_lifetime_over_the_limit_is_still_refused(clock):
    """檢查沒有放寬：多 1 秒也不接受。"""
    code = mfa_accounts.create_setup_code()
    _change_record(expires_at=_record()["created_at"] + LIFETIME + 1)
    assert _refused(code)


def test_refused_while_the_clock_is_before_the_creation(clock):
    code = mfa_accounts.create_setup_code()
    clock.now = _record()["created_at"] - 1
    assert _refused(code)
    clock.now = _record()["created_at"]
    assert _send(code).status_code == 200


def test_first_setup_of_admin_across_a_second(clock):
    clock.now = clock.start + CREATED_AT["跨過整秒"]
    client = _password()
    assert post(client, "/api/auth/mfa/setup-code", code=mfa_accounts.create_setup_code()).status_code == 200
    secret = post(client, "/api/auth/mfa/setup").json()["secret"]
    code = mfa_codes.totp_at(_raw(secret), mfa_codes.time_step(clock.now))
    done = post(client, "/api/auth/mfa/setup/confirm", code=code)
    assert done.status_code == 200 and len(done.json()["recovery_codes"]) == 10
    assert mfa_accounts.is_enabled("admin") and _signed_in(client)


def _raw(secret: str) -> bytes:
    text = secret.replace(" ", "")
    return base64.b32decode(text + "=" * (-len(text) % 8))


@pytest.mark.parametrize("create", CREATE.values(), ids=CREATE)
def test_a_new_code_still_replaces_the_old_one(clock, create):
    old = mfa_accounts.create_setup_code()
    new = _create_at(clock, create, CREATED_AT["跨過整秒"])
    refused = _send(old)
    assert (refused.status_code, refused.json()["reason"]) == (403, "wrong_code")
    assert _send(new).status_code == 200
    assert auth.find_account("admin").get("mfa") is None
