"""Running an e2e file by path must use the repo-root pytest.ini (#293).

A pytest.ini inside tests/e2e makes that directory the rootdir when one e2e file
is run alone, so the repo root is not on sys.path and tests/conftest.py (test
Fernet key, SQLite test.db) never loads: the test dies on `import app`.
"""

import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_single_e2e_file_run_uses_repo_root_ini():
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "--collect-only",
            "tests/e2e/test_hipaa_baseline_e2e.py",
        ],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=120,
    )
    out = result.stdout + result.stderr
    assert result.returncode == 0, out
    assert f"rootdir: {REPO_ROOT}\nconfigfile: pytest.ini" in out, out
