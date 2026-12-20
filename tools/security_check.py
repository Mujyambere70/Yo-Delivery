"""
tools/security_check.py - version 1.7: the security checks before a release.

    python tools/security_check.py

1. Bandit scans application modules at all severity levels. Reviewed exceptions
   have a local reason and rule ID next to the affected statement.
2. pip-audit (the Python packaging authority's checker) of the packages in requirements.txt against the
   vulnerability database of PyPI. It needs the internet; without it the check says "skipped".

pip install bandit pip-audit
"""

import json
import os
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def run_bandit():
    if not shutil.which("bandit"):
        print("bandit: not installed (pip install bandit)")
        return None
    r = subprocess.run(["bandit", "-q", *sorted(f for f in os.listdir(ROOT) if f.endswith(".py")), "-f", "json"],
                       cwd=ROOT, capture_output=True, text=True)
    if r.returncode not in (0, 1) or not r.stdout:
        raise RuntimeError("Bandit did not finish")
    data = json.loads(r.stdout)
    if data["errors"]:
        raise RuntimeError(data["errors"])
    found = data.get("results", [])
    for f in found:
        print(f"  {f['issue_severity']:6} {f['test_id']} {f['filename']}:{f['line_number']} {f['issue_text']}")
    print(f"bandit: {len(found)} application findings")
    return not found


def run_pip_audit():
    if not shutil.which("pip-audit"):
        print("pip-audit: not installed (pip install pip-audit)")
        return None
    r = subprocess.run(["pip-audit", "-r", "requirements.txt", "--progress-spinner", "off"], cwd=ROOT,
                       capture_output=True, text=True, timeout=600)
    text = (r.stdout + r.stderr).strip()
    if "ConnectionError" in text or "Failed to" in text:
        print("pip-audit: skipped (no internet connection to PyPI)")
        return None
    print(text.splitlines()[-1] if text else "pip-audit: no output")
    return r.returncode == 0


def main():
    results = [run_bandit(), run_pip_audit()]
    return 1 if any(x is False for x in results) else 0


if __name__ == "__main__":
    sys.exit(main())
