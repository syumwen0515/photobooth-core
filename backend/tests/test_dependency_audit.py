"""tools/audit_dependencies.py 的判斷規則（不連網路）。"""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

BACKEND = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("audit_dependencies", BACKEND / "tools" / "audit_dependencies.py")
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)


def report(vuln_id, fixes, aliases=()):
    vuln = {"id": vuln_id, "fix_versions": fixes, "aliases": list(aliases)}
    return {"dependencies": [{"name": "pillow", "version": "13.0.0", "vulns": [vuln]}, {"name": "ok", "version": "1"}]}


def test_accepted_vulnerability_fails_again_once_a_fix_exists():
    accepted = next(iter(audit.ACCEPTED_UNTIL_FIXED))
    assert audit.python_problems(report(accepted, [])) == []
    assert audit.python_problems(report("PYSEC-1", [], [accepted])) == []
    assert len(audit.python_problems(report(accepted, ["13.0.1"]))) == 1


def test_unknown_vulnerability_is_reported():
    assert len(audit.python_problems(report("CVE-2099-1", []))) == 1


def test_every_vendored_script_can_be_looked_up():
    packages = audit.vendored_packages()
    assert {"axios", "qrcode-generator"} <= set(packages)


# ── 有期限的例外 ───────────────────────────────────────────

LIMITED = audit.LIMITED_EXCEPTIONS[0]
SECOND = timedelta(seconds=1)


def bleach_report(vuln_id=LIMITED.advisory, version=LIMITED.version, fixes=(), name=LIMITED.package, aliases=()):
    return {"dependencies": [{"name": name, "version": version,
                              "vulns": [{"id": vuln_id, "fix_versions": list(fixes), "aliases": list(aliases)}]}]}


def problems(report, now=LIMITED.created, uses=lambda: list(LIMITED.uses), latest=lambda package: LIMITED.version, accepted=None):
    return audit.python_problems(report, now, uses, latest, accepted)


def record(now):
    accepted = {}
    assert problems(bleach_report(), now, accepted=accepted) == []
    return "\n".join(accepted.values())


def test_only_the_approved_exception_is_registered():
    """核准的內容寫死在這裡：展延、放寬或新增例外都會讓這項測試失敗，要先由專案擁有者核准。"""
    assert len(audit.LIMITED_EXCEPTIONS) == 1 and audit.MAX_EXCEPTION_DAYS == 30
    assert (LIMITED.advisory, LIMITED.package, LIMITED.version, LIMITED.owner) == ("GHSA-g75f-g53v-794x", "bleach", "6.4.0", "Fredericcc")
    assert LIMITED.created.isoformat() == "2026-12-30T05:22:59+00:00"
    assert LIMITED.expires.isoformat() == "2027-01-29T05:22:59+00:00"


def test_registered_exception_matches_the_code_and_the_lock_file():
    assert audit.current_uses() == list(LIMITED.uses)
    for name in audit.LOCK_FILES:
        assert f"\n{LIMITED.package}=={LIMITED.version} " in (BACKEND / name).read_text(encoding="utf-8")


@pytest.mark.parametrize("now", [LIMITED.created, LIMITED.created + timedelta(days=15), LIMITED.expires - SECOND])
def test_valid_until_the_last_second(now):
    text = record(now)
    for value in (LIMITED.advisory, LIMITED.package, LIMITED.version, LIMITED.reason, LIMITED.owner,
                  "2026-12-30 05:22:59 UTC", "2027-01-29 05:22:59 UTC", "剩餘期限"):
        assert value in text


@pytest.mark.parametrize("now", [LIMITED.expires, LIMITED.expires + SECOND, LIMITED.expires + timedelta(days=365), LIMITED.created - SECOND])
def test_blocked_from_the_expiry_moment_and_before_the_approval(now):
    assert len(problems(bleach_report(), now)) == 1


def test_expiry_is_the_same_moment_in_every_time_zone():
    taipei = timezone(timedelta(hours=8))
    assert problems(bleach_report(), datetime(2027, 1, 29, 13, 22, 58, tzinfo=taipei)) == []
    assert len(problems(bleach_report(), datetime(2027, 1, 29, 13, 22, 59, tzinfo=taipei))) == 1
    assert len(problems(bleach_report(), datetime(2027, 1, 1))) == 1  # 沒有時區就無法確認


@pytest.mark.parametrize("left, shown", [
    (timedelta(days=7) + SECOND, None),
    (timedelta(days=7), "將在 7 天內到期"), (timedelta(days=3) + SECOND, "將在 7 天內到期"),
    (timedelta(days=3), "即將到期"), (SECOND, "即將到期"),
])
def test_reminders_before_expiry(left, shown):
    warnings = [line for line in record(LIMITED.expires - left).splitlines() if line.startswith("::warning ")]
    assert [shown in line for line in warnings] == ([True] if shown else [])


@pytest.mark.parametrize("change", [
    {"version": "6.4.1"}, {"version": "6.3.0"}, {"fixes": ["6.5.0"]}, {"vuln_id": "GHSA-8rfp-98v4-mmr6"}, {"vuln_id": "CVE-2099-1"},
    {"name": "other"}, {"vuln_id": "PYSEC-1", "aliases": ["CVE-2099-1"]},
])
def test_anything_else_still_fails(change):
    assert len(problems(bleach_report(**change))) == 1


def test_another_vulnerability_next_to_the_exception_still_fails():
    report = bleach_report()
    report["dependencies"][0]["vulns"].append({"id": "CVE-2099-1", "fix_versions": []})
    report["dependencies"].append({"name": "pillow", "version": "13.0.0", "vulns": [{"id": "CVE-2099-2", "fix_versions": []}]})
    assert len(problems(report)) == 2


@pytest.mark.parametrize("uses", [[], [*LIMITED.uses, "app/other.py: bleach.linkify"], ["app/other.py: bleach.clean"]])
def test_changed_use_needs_a_new_review(uses):
    assert len(problems(bleach_report(), uses=lambda: uses)) == 1


def test_newer_release_ends_the_exception():
    """這則公告只寫受影響到 6.4.0，就算出了修正版也不會列在 fix_versions。"""
    assert len(problems(bleach_report(), latest=lambda package: "6.5.0")) == 1


def unavailable(*_, **__):
    raise OSError("network")


@pytest.mark.parametrize("check", ["uses", "latest"])
def test_unavailable_check_is_not_a_pass(check):
    assert len(problems(bleach_report(), **{check: unavailable})) == 1


@pytest.mark.parametrize("change", [
    {"expires": LIMITED.created + timedelta(days=30) + SECOND},
    {"expires": LIMITED.created}, {"created": LIMITED.expires + SECOND}, {"created": LIMITED.created + timedelta(days=1)},
    {"created": LIMITED.created.replace(tzinfo=None)}, {"expires": LIMITED.expires.replace(tzinfo=None)},
    {"expires": LIMITED.expires.replace(tzinfo=timezone(timedelta(hours=8)))},
    {"owner": " "}, {"owner": None}, {"reason": ""}, {"reason": None}, {"uses": ()},
    {"created": "2026-12-30"}, {"expires": None}, {"version": None}, {"advisory": None}, {"package": ""},
])
def test_damaged_incomplete_or_longer_exception_is_not_used(monkeypatch, change):
    monkeypatch.setattr(audit, "LIMITED_EXCEPTIONS", (LIMITED._replace(**change),))
    assert len(problems(bleach_report())) == 1


@pytest.mark.parametrize("registered", [(), (None,), ("GHSA-g75f-g53v-794x",), (tuple(LIMITED),)])
def test_missing_or_unreadable_registration_is_not_used(monkeypatch, registered):
    monkeypatch.setattr(audit, "LIMITED_EXCEPTIONS", registered)
    assert len(problems(bleach_report())) == 1


# ── 掃描沒有完成，以及最後的結論 ─────────────────────────────

def scan(monkeypatch, stdout, returncode=1):
    monkeypatch.setattr(audit.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=stdout, stderr="", returncode=returncode))


@pytest.mark.parametrize("stdout, returncode", [
    ("", 1), ("", 0), ("not json", 0), ("null", 0), ("[]", 0), ("{}", 0), ('{"dependencies": null}', 0), ('{"dependencies": []}', 0),
    ('{"dependencies": [{"name": "bleach", "skip_reason": "not found"}]}', 0),
    ('{"dependencies": [{"name": "bleach", "version": "6.4.0", "vulns": [{}]}]}', 1),
    ('{"dependencies": [{"name": "ok", "version": "1", "vulns": []}]}', 2),
])
def test_failed_or_unreadable_scan_is_not_a_pass(monkeypatch, stdout, returncode):
    scan(monkeypatch, stdout, returncode)
    with pytest.raises(SystemExit) as stopped:
        audit.audit_python("requirements.lock.txt")
    assert stopped.value.code not in (0, None)


def test_script_lookup_without_network_is_not_a_pass(monkeypatch):
    monkeypatch.setattr(audit.urllib.request, "urlopen", unavailable)
    with pytest.raises(OSError):
        audit.main()


@pytest.mark.parametrize("report, code, conclusion", [
    ({"dependencies": [{"name": "ok", "version": "1", "vulns": []}]}, 0, "沒有發現漏洞"),
    (report(next(iter(audit.ACCEPTED_UNTIL_FIXED)), []), 0, "發現 1 項漏洞，都符合已登記的例外；這不是零漏洞"),
    (report("CVE-2099-1", []), 1, "共 1 項漏洞需要處理"),
])
def test_conclusion_never_calls_an_exception_zero_vulnerabilities(monkeypatch, capsys, report, code, conclusion):
    monkeypatch.setattr(audit, "audit_vendored_js", lambda: [])
    scan(monkeypatch, json.dumps(report))
    assert audit.main() == code
    assert capsys.readouterr().out.splitlines()[-1] == conclusion
