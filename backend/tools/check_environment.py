"""Check that this Python has exactly the packages of the lock file, without using the network.

deploy/start-service.ps1 runs it before every start, and deploy/upgrade-service.ps1 before it reports success.
Packages that are not in the lock file are left alone and not reported, except the ones that must be gone.
The output is plain English on standard output: a Windows service log may not be able to show anything else.
"""

import importlib
import re
import sys
from importlib import metadata
from pathlib import Path
from typing import Dict, Iterable, List, Set

sys.path.insert(0, str(Path(__file__).parent))  # the embeddable Python does not add the folder of the script by itself
import remove_retired_packages as retired  # noqa: E402

LOCK_FILE = Path(__file__).resolve().parents[1] / "requirements.lock.txt"
IMPORTS = ("nh3", "fastapi", "uvicorn", "PIL.Image")  # listed as installed is not enough: compiled files can be missing or damaged


def normalized(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def locked(text: str) -> Dict[str, str]:
    """Package -> version, only the ones that this system needs."""
    from pip._vendor.packaging.markers import Marker

    packages: Dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip() or line[0] in " #":
            continue
        entry = re.fullmatch(r"([A-Za-z0-9._-]+)==([^\s;]+)(?:\s*;\s*(.+?))?\s*\\?", line)
        if not entry:
            raise ValueError(f"cannot read this line of the lock file: {line}")
        if entry[3] is None or Marker(entry[3]).evaluate():
            packages[normalized(entry[1])] = entry[2]
    if not packages:
        raise ValueError("the lock file is empty")
    return packages


def problems(wanted: Dict[str, str], distributions: Iterable[metadata.Distribution], prefix: Path) -> List[str]:
    found: Dict[str, Set[str]] = {}
    outside = []
    for dist in distributions:
        name = normalized(dist.metadata["Name"] or "")
        found.setdefault(name, set()).add(dist.version)
        if name in wanted and not Path(str(dist.locate_file(""))).resolve().is_relative_to(prefix):
            outside.append(name)
    result = [f"{name} {version} is missing" for name, version in wanted.items() if name not in found]
    result += [f"{name} is {', '.join(sorted(found[name]))} instead of {version}"
               for name, version in wanted.items() if name in found and found[name] != {version}]
    result += [f"{name} is installed outside this Python, so the service account may not see it" for name in outside]
    return result + [f"{name} must not be installed" for name in retired.installed() if name in retired.REQUIRED]


def main() -> int:
    print(f"Python: {sys.executable} ({sys.version.split()[0]})")
    try:
        wanted = locked(LOCK_FILE.read_text(encoding="utf-8"))
        found = problems(wanted, metadata.distributions(), Path(sys.prefix).resolve())
        for name in () if found else IMPORTS:
            importlib.import_module(name)
    except Exception as error:
        found = [f"the check could not finish: {type(error).__name__}: {error}"]
    for problem in found:
        print(f"[ERROR] {problem}".encode("ascii", "backslashreplace").decode())
    if not found:
        print(f"Environment OK: {len(wanted)} locked packages, bleach is not installed.")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main())
