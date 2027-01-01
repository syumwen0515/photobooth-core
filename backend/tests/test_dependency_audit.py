"""tools/audit_dependencies.py 的判斷規則（不連網路）。"""

import hashlib
import importlib.util
import io
import json
import tarfile
import zipfile
from datetime import datetime, timedelta, timezone
from importlib.metadata import version as metadata_version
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
    _, accepted = next(iter(audit.ACCEPTED_UNTIL_FIXED))
    assert audit.python_problems(report(accepted, [])) == []
    assert audit.python_problems(report("PYSEC-1", [], [accepted])) == []
    assert len(audit.python_problems(report(accepted, ["13.0.1"]))) == 1


def test_accepted_vulnerability_only_applies_to_its_own_package():
    other = report(next(iter(audit.ACCEPTED_UNTIL_FIXED))[1], [])
    other["dependencies"][0]["name"] = "nh3"
    assert len(audit.python_problems(other)) == 1


def test_unknown_vulnerability_is_reported():
    assert len(audit.python_problems(report("CVE-2099-1", []))) == 1


def test_every_vendored_script_can_be_looked_up():
    packages = audit.vendored_packages()
    assert {"axios", "qrcode-generator"} <= set(packages)


# ── 有期限的例外 ───────────────────────────────────────────

# 目前沒有登記任何例外；用一筆假的確認規則仍然有效
LIMITED = audit.LimitedException(
    "GHSA-xxxx-xxxx-xxxx", "example", "6.4.0", "測試用", "負責人",
    datetime(2026, 12, 30, 5, 22, 59, tzinfo=timezone.utc), datetime(2027, 1, 29, 5, 22, 59, tzinfo=timezone.utc),
    ("app/site_settings.py: example.clean", "app/site_settings.py: import example"),
)
SECOND = timedelta(seconds=1)



@pytest.fixture
def registered(monkeypatch):
    monkeypatch.setattr(audit, "LIMITED_EXCEPTIONS", (LIMITED,))


def limited_report(vuln_id=LIMITED.advisory, version=LIMITED.version, fixes=(), name=LIMITED.package, aliases=()):
    return {"dependencies": [{"name": name, "version": version,
                              "vulns": [{"id": vuln_id, "fix_versions": list(fixes), "aliases": list(aliases)}]}]}


def problems(report, now=LIMITED.created, uses=lambda package: list(LIMITED.uses), latest=lambda package: LIMITED.version, accepted=None):
    return audit.python_problems(report, now, uses, latest, accepted)


def record(now):
    accepted = {}
    assert problems(limited_report(), now, accepted=accepted) == []
    return "\n".join(accepted.values())


def test_no_limited_exception_is_registered():
    """新增、展延或放寬例外都會讓這項測試失敗，要先由專案擁有者核准。"""
    assert audit.LIMITED_EXCEPTIONS == () and audit.MAX_EXCEPTION_DAYS == 30
    assert set(audit.ACCEPTED_UNTIL_FIXED) == {("pillow", "CVE-2026-137940")}


def test_removed_bleach_exception_no_longer_applies():
    vuln = {"id": "GHSA-g75f-g53v-794x", "fix_versions": [], "aliases": []}
    report = {"dependencies": [{"name": "bleach", "version": "6.4.0", "vulns": [vuln]}]}
    assert len(audit.python_problems(report, LIMITED.created)) == 1


def test_uses_are_read_from_the_code():
    assert audit.current_uses("nh3") == ["app/site_settings.py: import nh3", "app/site_settings.py: nh3.Cleaner"]


@pytest.mark.parametrize("now", [LIMITED.created, LIMITED.created + timedelta(days=15), LIMITED.expires - SECOND])
def test_valid_until_the_last_second(registered, now):
    text = record(now)
    for value in (LIMITED.advisory, LIMITED.package, LIMITED.version, LIMITED.reason, LIMITED.owner,
                  "2026-12-30 05:22:59 UTC", "2027-01-29 05:22:59 UTC", "剩餘期限"):
        assert value in text


@pytest.mark.parametrize("now", [LIMITED.expires, LIMITED.expires + SECOND, LIMITED.expires + timedelta(days=365), LIMITED.created - SECOND])
def test_blocked_from_the_expiry_moment_and_before_the_approval(registered, now):
    assert len(problems(limited_report(), now)) == 1


def test_expiry_is_the_same_moment_in_every_time_zone(registered):
    taipei = timezone(timedelta(hours=8))
    assert problems(limited_report(), datetime(2027, 1, 29, 13, 22, 58, tzinfo=taipei)) == []
    assert len(problems(limited_report(), datetime(2027, 1, 29, 13, 22, 59, tzinfo=taipei))) == 1
    assert len(problems(limited_report(), datetime(2027, 1, 1))) == 1  # 沒有時區就無法確認


@pytest.mark.parametrize("left, shown", [
    (timedelta(days=7) + SECOND, None),
    (timedelta(days=7), "將在 7 天內到期"), (timedelta(days=3) + SECOND, "將在 7 天內到期"),
    (timedelta(days=3), "即將到期"), (SECOND, "即將到期"),
])
def test_reminders_before_expiry(registered, left, shown):
    warnings = [line for line in record(LIMITED.expires - left).splitlines() if line.startswith("::warning ")]
    assert [shown in line for line in warnings] == ([True] if shown else [])


@pytest.mark.parametrize("change", [
    {"version": "6.4.1"}, {"version": "6.3.0"}, {"fixes": ["6.5.0"]}, {"vuln_id": "GHSA-8rfp-98v4-mmr6"}, {"vuln_id": "CVE-2099-1"},
    {"name": "other"}, {"vuln_id": "PYSEC-1", "aliases": ["CVE-2099-1"]},
])
def test_anything_else_still_fails(registered, change):
    assert len(problems(limited_report(**change))) == 1


def test_another_vulnerability_next_to_the_exception_still_fails(registered):
    report = limited_report()
    report["dependencies"][0]["vulns"].append({"id": "CVE-2099-1", "fix_versions": []})
    report["dependencies"].append({"name": "pillow", "version": "13.0.0", "vulns": [{"id": "CVE-2099-2", "fix_versions": []}]})
    assert len(problems(report)) == 2


@pytest.mark.parametrize("uses", [[], [*LIMITED.uses, "app/other.py: bleach.linkify"], ["app/other.py: bleach.clean"]])
def test_changed_use_needs_a_new_review(registered, uses):
    assert len(problems(limited_report(), uses=lambda package: uses)) == 1


def test_newer_release_ends_the_exception(registered):
    """這則公告只寫受影響到 6.4.0，就算出了修正版也不會列在 fix_versions。"""
    assert len(problems(limited_report(), latest=lambda package: "6.5.0")) == 1


def unavailable(*_, **__):
    raise OSError("network")


@pytest.mark.parametrize("check", ["uses", "latest"])
def test_unavailable_check_is_not_a_pass(registered, check):
    assert len(problems(limited_report(), **{check: unavailable})) == 1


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
    assert len(problems(limited_report())) == 1


@pytest.mark.parametrize("entries", [(), (None,), (LIMITED.advisory,), (tuple(LIMITED),)])
def test_missing_or_unreadable_registration_is_not_used(monkeypatch, entries):
    monkeypatch.setattr(audit, "LIMITED_EXCEPTIONS", entries)
    assert len(problems(limited_report())) == 1


# ── 掃描沒有完成，以及最後的結論 ─────────────────────────────

def scan(monkeypatch, stdout, returncode=1):
    monkeypatch.setattr(audit.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(stdout=stdout, stderr="", returncode=returncode))


@pytest.mark.parametrize("stdout, returncode", [
    ("", 1), ("", 0), ("not json", 0), ("null", 0), ("[]", 0), ("{}", 0), ('{"dependencies": null}', 0), ('{"dependencies": []}', 0),
    ('{"dependencies": [{"name": "example", "skip_reason": "not found"}]}', 0),
    ('{"dependencies": [{"name": "example", "version": "6.4.0", "vulns": [{}]}]}', 1),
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
    (report(next(iter(audit.ACCEPTED_UNTIL_FIXED))[1], []), 0, "發現 1 項漏洞，都符合已登記的例外；這不是零漏洞"),
    (report("CVE-2099-1", []), 1, "共 1 項漏洞需要處理"),
])
def test_conclusion_never_calls_an_exception_zero_vulnerabilities(monkeypatch, capsys, report, code, conclusion):
    monkeypatch.setattr(audit, "audit_vendored_js", lambda: [])
    scan(monkeypatch, json.dumps(report))
    assert audit.main() == code
    assert capsys.readouterr().out.splitlines()[-1] == conclusion


# ── 編譯進套件的 Rust 套件 ───────────────────────────────────

@pytest.mark.parametrize("version, requirement, expected", [
    ("4.2.5", ">= 4.2.7", False), ("4.2.7", ">= 4.2.7", True), ("4.10.0", ">= 4.2.7", True),
    ("4.1.11", ">= 4.1.11, < 4.2.0", True), ("4.2.5", ">= 4.1.11, < 4.2.0", False), ("4.1.10", ">= 4.1.11, < 4.2.0", False),
    ("0.3.4", "^0.3.1", True), ("0.4.0", "^0.3.1", False), ("1.9.0", "1.2", True), ("2.0.0", "^1.2", False), ("0.0.4", "^0.0.3", False),
    ("1.0.0", "= 1.0.0", True), ("1.0.0", "> 1.0.0", False), ("1.0.0", "<= 1.0.0", True), ("4.2.5", "< 5", True), ("4.2.5", ">= 4.3", False),
])
def test_rust_version_ranges(version, requirement, expected):
    assert audit.matches(version, requirement) is expected


@pytest.mark.parametrize("version, requirement", [("4.2.7-rc.1", ">= 4.2.7"), ("4.2.5", "~> 4.2"), ("4.2.5", "*"), ("4.2.5", ""),
    # 省略部分版本號：補零比較會把 4.2.5 誤判成符合「> 4.2」
    ("4.2.5", "> 4.2"), ("4.9.0", "> 4"), ("4.2.5", "<= 4.2"), ("4.2.5", "= 4.2"), ("0.0.5", "0.0"),
])
def test_unreadable_rust_range_is_not_a_pass(version, requirement):
    with pytest.raises((ValueError, AttributeError)):
        audit.matches(version, requirement)


OTHER = {"name": "other", "version": "1.0.0", "purl": "pkg:cargo/other@1.0.0"}
ADVISORY = '```toml\n[advisory]\nid = "RUSTSEC-2099-0001"\npackage = "ammonia"\n{}\n[versions]\npatched = [">= 4.2.7"]\n```\n# 說明'


def rust_sources(monkeypatch, crate="4.2.7", advisory=ADVISORY.format(""), sbom=True, tampered=False, platforms=audit.RUST_PLATFORMS, extra=()):
    """假的 PyPI 與 RustSec；雜湊以假的安裝檔為準，內容被換過時就對不上。"""
    def packed():
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as wheel:
            wheel.writestr("nh3/__init__.py", "")
            if sbom:
                ammonia = {"name": "ammonia", "version": crate, "purl": f"pkg:cargo/ammonia@{crate}"}
                parts = [OTHER] if extra == "only-other" else [ammonia, *extra]
                wheel.writestr("nh3.dist-info/sboms/nh3.cyclonedx.json", json.dumps({"components": parts}))
        return buffer.getvalue()

    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w:gz") as tar:
        for name, text in {"crates/ammonia/RUSTSEC-2099-0001.md": advisory, "crates/other/RUSTSEC-2099-0002.md": "不相關的不會讀"}.items():
            member = tarfile.TarInfo(f"advisory-db-main/{name}")
            member.size = len(text.encode())
            tar.addfile(member, io.BytesIO(text.encode()))
    wheel = packed()
    responses = {audit.RUSTSEC_URL: archive.getvalue(), "wheel": wheel + b"x" if tampered else wheel,
                 audit.PYPI_URL.format("nh3/0.3.8"): json.dumps({"urls": [{"filename": f"nh3-0.3.8-{name}.whl", "url": "wheel"} for name in platforms]}).encode()}
    monkeypatch.setattr(audit, "locked", lambda package: ("0.3.8", {hashlib.sha256(wheel).hexdigest()}))
    monkeypatch.setattr(audit, "latest_version", lambda package: "0.3.8")
    monkeypatch.setattr(audit, "download", responses.__getitem__)


def test_fixed_rust_package_passes(monkeypatch, capsys):
    rust_sources(monkeypatch)
    assert audit.main(["--rust"]) == 0
    assert capsys.readouterr().out.splitlines()[-1] == "沒有發現漏洞"


def test_affected_rust_package_is_reported_even_when_it_seems_unused(monkeypatch, capsys):
    rust_sources(monkeypatch, crate="4.2.5")
    assert audit.main(["--rust"]) == 1
    output = capsys.readouterr().out
    assert "RUSTSEC-2099-0001" in output and "ammonia 4.2.5" in output and ">= 4.2.7" in output


def test_rust_advisory_cannot_use_the_exception_of_another_package(monkeypatch):
    """公告的別名剛好和 Pillow 的例外相同時，仍然要擋下。"""
    cve = next(iter(audit.ACCEPTED_UNTIL_FIXED))[1]
    rust_sources(monkeypatch, crate="4.2.5", advisory=ADVISORY.format(f'aliases = ["{cve}"]'))
    assert audit.main(["--rust"]) == 1


@pytest.mark.parametrize("change", [
    {"sbom": False}, {"tampered": True}, {"platforms": audit.RUST_PLATFORMS[:1]}, {"platforms": ()},
    {"advisory": ADVISORY.format("").replace("toml", "yaml")}, {"advisory": ADVISORY.format("").replace("[versions]", "[other]")}, {"crate": "4.2.5-beta"},
    {"extra": [{"name": "url", "version": "2.5.8"}]}, {"extra": [{**OTHER, "purl": "pkg:generic/other@1.0.0"}]}, {"extra": [{**OTHER, "components": []}]},
    {"advisory": ADVISORY.format("").replace('[">= 4.2.7"]', '"4.2.7"')}, {"advisory": ADVISORY.format('withdrawn = "false"')},
    {"advisory": ADVISORY.format("withdrawn = true")},
    *({"advisory": ADVISORY.format(f'withdrawn = "{day}"')} for day in ("2026-02-30", "2026-13-01", "0000-00-00", "2027-02-29", "")),
    *({"advisory": ADVISORY.format("").replace('package = "ammonia"', f'package = "{name}"')} for name in ("ammonia ", "", "Ammonia", "other")),
    {"advisory": ADVISORY.format("").replace("RUSTSEC-2099-0001", "RUSTSEC-2099-0009")}, {"extra": "only-other"},
])
def test_incomplete_rust_check_is_not_a_pass(monkeypatch, change):
    rust_sources(monkeypatch, **change)
    with pytest.raises((SystemExit, ValueError, KeyError, IndexError, TypeError)) as stopped:
        audit.main(["--rust"])
    assert not isinstance(stopped.value, SystemExit) or stopped.value.code not in (0, None)


@pytest.mark.parametrize("day", ["2026-01-02", "2028-02-29"])
def test_withdrawn_rust_advisory_does_not_count(monkeypatch, day):
    rust_sources(monkeypatch, crate="4.2.5", advisory=ADVISORY.format(f'withdrawn = "{day}"'))
    assert audit.main(["--rust"]) == 0


def test_locked_version_and_hashes_come_from_the_lock_file():
    version, hashes = audit.locked("nh3")
    assert version == metadata_version("nh3") and len(hashes) > 10
    with pytest.raises(SystemExit):
        audit.locked("bleach")


# ── Rust 套件的限時例外 ─────────────────────────────────────

APPROVED = datetime(2026, 12, 30, 21, 45, 33, tzinfo=timezone.utc)
AMMONIA, URL, STYLE = audit.RUST_EXCEPTIONS
STYLE_APPROVED, EXPIRES = datetime(2027, 1, 1, 17, 21, 50, tzinfo=timezone.utc), APPROVED + timedelta(days=30)


def test_only_the_approved_rust_exceptions_are_registered():
    """專案擁有者 2026-12-30 核准前兩項，2027-01-01 核准第三項。新增、展延或放寬都會讓這項測試失敗，要先重新核准。"""
    assert [(item.advisory, item.package, item.version, item.crate, item.crate_version) for item in audit.RUST_EXCEPTIONS] == [
        ("RUSTSEC-2026-0716", "nh3", "0.3.8", "ammonia", "4.2.5"), ("RUSTSEC-2026-0592", "nh3", "0.3.8", "url", "2.5.8"),
        ("RUSTSEC-2026-0756", "nh3", "0.3.8", "ammonia", "4.2.5")]
    assert [item.created for item in audit.RUST_EXCEPTIONS] == [APPROVED, APPROVED, STYLE_APPROVED]
    for item in audit.RUST_EXCEPTIONS:
        assert (item.owner, item.expires) == ("Fredericcc", datetime(2027, 1, 29, 21, 45, 33, tzinfo=timezone.utc))
        assert item.platforms == audit.RUST_PLATFORMS and item.reason
    assert AMMONIA.forbidden_tags == ("math", "set")


def test_approval_still_describes_the_current_code():
    """清理規則、允許的標籤與 nh3 的用法改變時失敗：例外的依據要重新評估，不是只改雜湊。"""
    digest, tags = audit.current_policy()
    assert {item.policy_sha256 for item in audit.RUST_EXCEPTIONS} == {digest}
    assert not tags & {"math", "set"}
    assert AMMONIA.uses == URL.uses == STYLE.uses == tuple(audit.current_uses("nh3"))


STATE = audit.RustState("0.3.8", AMMONIA.components_sha256, "0.3.8", AMMONIA.uses, AMMONIA.policy_sha256, {"a", "p"})


@pytest.fixture
def rust(monkeypatch):
    """兩則已核准的公告；回傳可以改變一項條件再執行檢查的函式。"""
    def advisory(item):
        return {"advisory": {"id": item.advisory, "package": item.crate}, "versions": {"patched": ["99.0.0"]}, "sha256": item.advisory_sha256}

    def run(now=APPROVED, components=(("ammonia", "4.2.5"), ("url", "2.5.8")), advisories=(advisory(AMMONIA), advisory(URL)), package="nh3", exceptions=None, **state):
        current = STATE._replace(**state)
        monkeypatch.setattr(audit, "RUST_PACKAGES", {package: "ammonia"})
        monkeypatch.setattr(audit, "rust_components", lambda name: (current.version, set(components), current.components_sha256))
        monkeypatch.setattr(audit, "rust_advisories", lambda names: list(advisories))
        monkeypatch.setattr(audit, "rust_state", lambda *args: current)
        if exceptions is not None:
            monkeypatch.setattr(audit, "RUST_EXCEPTIONS", exceptions)
        accepted = {}
        return audit.audit_rust(accepted, now), accepted
    run.advisory = advisory
    return run


@pytest.mark.parametrize("now", [APPROVED, APPROVED + timedelta(days=30) - SECOND])
def test_approved_rust_advisories_are_listed_with_the_time_left(rust, now):
    found, accepted = rust(now)
    text = "\n".join(accepted.values())
    assert found == [] and len(accepted) == 2
    for value in ("RUSTSEC-2026-0716", "RUSTSEC-2026-0592", "底層 Rust 套件：ammonia 4.2.5", "底層 Rust 套件：url 2.5.8", "剩餘期限", "Fredericcc",
                  "2026-12-30 21:45:33 UTC", "2027-01-29 21:45:33 UTC", "上游 Rust 修正版", "可直接安裝的 nh3 修正版：尚無", "不包含正式部署"):
        assert value in text


@pytest.mark.parametrize("now", [APPROVED - SECOND, APPROVED + timedelta(days=30), APPROVED + timedelta(days=31), APPROVED.replace(tzinfo=None)])
def test_rust_exceptions_are_blocked_outside_their_period(rust, now):
    found, accepted = rust(now)
    assert len(found) == 2 and accepted == {}


@pytest.mark.parametrize("left, shown", [
    (timedelta(days=7) + SECOND, None), (timedelta(days=7), "將在 7 天內到期"), (timedelta(days=3), "即將到期"), (SECOND, "即將到期")])
def test_rust_exceptions_warn_before_they_expire(rust, left, shown):
    _, accepted = rust(APPROVED + timedelta(days=30) - left)
    warnings = [line for text in accepted.values() for line in text.splitlines() if line.startswith("::warning ")]
    assert [shown in line for line in warnings] == ([True, True] if shown else [])


@pytest.mark.parametrize("change", [
    {"version": "0.3.7"}, {"newest": "0.3.9"}, {"components_sha256": "0" * 64}, {"policy_sha256": "0" * 64}, {"uses": ()},
    {"uses": (*AMMONIA.uses, "app/other.py: nh3.clean")}, {"package": "other"}, {"components": (("ammonia", "4.2.6"), ("url", "2.5.7"))},
])
def test_any_other_condition_blocks_both_rust_advisories(rust, change):
    found, accepted = rust(**change)
    assert len(found) == 2 and accepted == {}


def test_allowing_the_affected_tag_ends_the_ammonia_exception(rust):
    found, accepted = rust(tags={"a", "set"})
    assert len(found) == 1 and "RUSTSEC-2026-0716" in found[0] and len(accepted) == 1


def test_another_advisory_ends_the_approved_ones_too(rust):
    other = {"advisory": {"id": "RUSTSEC-2099-0001", "package": "url"}, "versions": {"patched": []}, "sha256": "0" * 64}
    found, accepted = rust(advisories=(rust.advisory(AMMONIA), rust.advisory(URL), other))
    assert len(found) == 3 and accepted == {}


def test_changed_advisory_text_needs_a_new_review(rust):
    found, accepted = rust(advisories=({**rust.advisory(AMMONIA), "sha256": "0" * 64}, rust.advisory(URL)))
    assert len(found) == 2 and accepted == {}


@pytest.mark.parametrize("change", [
    {"expires": APPROVED + timedelta(days=30) + SECOND}, {"expires": APPROVED}, {"created": None}, {"expires": APPROVED.replace(tzinfo=None) + timedelta(days=9)},
    {"reason": " "}, {"owner": ""}, {"owner": None}, {"uses": ()}, {"platforms": ()}, {"platforms": ("win_amd64",)}, {"policy_sha256": ""},
    {"components_sha256": None}, {"forbidden_tags": None}, {"advisory_sha256": ""}, {"crate": "url"}, {"package": ""}, {"advisory": "RUSTSEC-2026-0592"},
])
def test_damaged_rust_exception_is_not_used(rust, change):
    found, accepted = rust(exceptions=(AMMONIA._replace(**change),))
    assert len(found) == 2 and accepted == {}


@pytest.mark.parametrize("name", ["latest_version", "current_uses", "current_policy"])
def test_rust_exceptions_need_every_condition_confirmed(monkeypatch, rust, name):
    original = audit.rust_state
    rust()
    monkeypatch.setattr(audit, "rust_state", original)
    monkeypatch.setattr(audit, "latest_version", lambda package: "0.3.8")
    assert audit.audit_rust(now=APPROVED) == []
    monkeypatch.setattr(audit, name, unavailable)
    assert len(audit.audit_rust(now=APPROVED)) == 2


# 第三項（RUSTSEC-2026-0756）：三則公告同時存在，和目前 CI 的實際情況相同

@pytest.fixture
def all_three(rust):
    def run(now=STYLE_APPROVED, **change):
        change.setdefault("advisories", tuple(map(rust.advisory, (AMMONIA, URL, STYLE))))
        return rust(now, **change)
    run.advisory = rust.advisory
    return run


@pytest.mark.parametrize("now", [STYLE_APPROVED, EXPIRES - SECOND])
def test_the_style_exception_is_listed_with_its_own_approval_time(all_three, now):
    found, accepted = all_three(now)
    text = next(text for text in accepted.values() if STYLE.advisory in text)
    assert found == [] and len(accepted) == 3
    for value in ("2027-01-01 17:21:50 UTC", "2027-01-29 21:45:33 UTC", "底層 Rust 套件：ammonia 4.2.5", "Fredericcc", "不包含正式部署"):
        assert value in text


def test_the_style_exception_ends_at_the_approved_taipei_time(all_three):
    taipei = timezone(timedelta(hours=8))
    assert all_three(datetime(2027, 1, 30, 5, 45, 32, tzinfo=taipei))[0] == []
    for now in (datetime(2027, 1, 30, 5, 45, 33, tzinfo=taipei), EXPIRES + timedelta(days=1)):
        found, accepted = all_three(now)
        assert len(found) == 3 and accepted == {}


def test_the_style_exception_does_not_start_before_its_approval(all_three):
    found, accepted = all_three(STYLE_APPROVED - SECOND)
    assert len(found) == 1 and STYLE.advisory in found[0] and len(accepted) == 2  # 先核准的兩項不受影響


@pytest.mark.parametrize("change", [
    {"version": "0.3.7"}, {"newest": "0.3.9"}, {"components_sha256": "0" * 64}, {"policy_sha256": "0" * 64}, {"uses": (*STYLE.uses, "app/other.py: nh3.clean")},
    {"package": "other"}, {"components": (("ammonia", "4.2.7"), ("url", "2.5.7"))},
])
def test_any_other_condition_blocks_all_three(all_three, change):
    found, accepted = all_three(**change)
    assert len(found) == 3 and accepted == {}


def test_a_changed_style_advisory_or_a_new_one_blocks_everything(all_three):
    known = tuple(map(all_three.advisory, (AMMONIA, URL)))
    style = all_three.advisory(STYLE)
    other = {"advisory": {"id": "RUSTSEC-2099-0001", "package": "ammonia"}, "versions": {"patched": []}, "sha256": "0" * 64}
    for advisories, count in (((*known, {**style, "sha256": "0" * 64}), 3), ((*known, style, other), 4)):
        found, accepted = all_three(advisories=advisories)
        assert len(found) == count and accepted == {}


def test_rust_exception_does_not_cover_the_python_scan():
    vuln = {"id": "RUSTSEC-2026-0716", "fix_versions": []}
    assert len(audit.python_problems({"dependencies": [{"name": "nh3", "version": "0.3.8", "vulns": [vuln]}]}, APPROVED)) == 1


@pytest.mark.parametrize("before, after, same", [
    ('"table", "tbody"', '"table", "tbody", "set"', False), ('"link_rel": None', '"link_rel": "nofollow"', False),
    ('"filter_style_properties": set()', '"filter_style_properties": {"color"}', False),
    ('value.startswith("/")', 'value.startswith("")', False), ('{"html": True}', '{"html": False}', False),
    ("_announcement_cleaner.clean(_announcement_markdown.render(content))", "_announcement_markdown.render(content)", False),
    ('    "strip_comments": True,', '    # 只是註解\n    "strip_comments": True,', True),
])
def test_policy_digest_follows_the_rules_and_not_the_comments(monkeypatch, tmp_path, before, after, same):
    source = audit.POLICY_FILE.read_text(encoding="utf-8")
    assert before in source
    original = audit.current_policy()[0]
    changed = tmp_path / "site_settings.py"
    changed.write_text(source.replace(before, after), encoding="utf-8")
    monkeypatch.setattr(audit, "POLICY_FILE", changed)
    assert (audit.current_policy()[0] == original) is same


def test_policy_that_cannot_be_read_is_not_a_pass(monkeypatch, tmp_path):
    changed = tmp_path / "site_settings.py"
    changed.write_text(audit.POLICY_FILE.read_text(encoding="utf-8").replace("_ANNOUNCEMENT_POLICY", "_OTHER"), encoding="utf-8")
    monkeypatch.setattr(audit, "POLICY_FILE", changed)
    with pytest.raises(KeyError):
        audit.current_policy()


def test_component_digest_changes_with_the_files(monkeypatch):
    digests = []
    for change in ({}, {"extra": [OTHER]}, {"crate": "4.2.5"}):
        rust_sources(monkeypatch, **change)
        digests.append(audit.rust_components("nh3")[2])
    assert len(set(digests)) == 3
