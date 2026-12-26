"""tools/audit_dependencies.py 的判斷規則（不連網路）。"""

import importlib.util
from pathlib import Path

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
