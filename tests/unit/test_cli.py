import json
import os
from pathlib import Path
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]


def cli(command, filename):
    # Reproduce Windows redirected-output encoding without touching a window.
    env = dict(os.environ, PYTHONIOENCODING="cp1252")
    return subprocess.run(
        [sys.executable, str(ROOT / "tools/check.py"), command, str(ROOT / "fixtures" / filename)],
        capture_output=True, timeout=10, env=env,
    )


def test_invalid_function_fixture_returns_utf8_json_and_exit_2():
    process = cli("validate", "invalid-hidden-fields.json")
    assert process.returncode == 2, process.stderr.decode("utf-8")
    report = json.loads(process.stdout.decode("utf-8"))
    assert report["ok"] is False
    assert report["counts"]["algorithms"] == 5
    assert report["counts"]["rows"] == 19
    assert len([d for d in report["diagnostics"] if d["code"] == "hidden_field"]) == 8


def test_coverage_plan_is_offline_only_even_with_success_exit_code():
    process = cli("plan", "coverage.method-algo.json")
    assert process.returncode == 0, process.stderr.decode("utf-8")
    report = json.loads(process.stdout.decode("utf-8"))
    assert report["ok"] and report["plan"]["ready"]
    assert report["plan"]["live_ready"] is False
    assert report["plan"]["live_gates"]
    assert report["plan"]["operations"][-1]["phase"] == "VERIFY"
