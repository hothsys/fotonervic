"""The missing-Command-Line-Tools path of ./server.sh, with stubbed macOS commands."""

import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

FUNCTION = (ROOT / "server.sh").read_text().split('APPLE_PYTHON="${', 1)[1]
FUNCTION = 'APPLE_PYTHON="${' + FUNCTION.split("Command Line Tools installed.", 1)[0]
FUNCTION += 'Command Line Tools installed."\n}\n'


def run(tmp_path, xcode_select, pgrep="exit 1", **env):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    stubs = {"uname": "echo Darwin", "python3": ":", "xcode-select": xcode_select, "pgrep": pgrep}
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text(f"#!/bin/bash\n{body}\n")
        path.chmod(0o755)
    return subprocess.run(
        [
            shutil.which("bash"),
            "-c",
            "set -euo pipefail\n" + FUNCTION + "ensure_command_line_tools",
        ],
        env={
            "PATH": f"{bin_dir}:/usr/bin:/bin",
            "STATE": str(tmp_path),
            "APPLE_PYTHON": str(bin_dir / "python3"),
            "CLT_POLL_SECONDS": "0",
            "HOME": os.environ.get("HOME", "/tmp"),
            **env,
        },
        capture_output=True,
        text=True,
        timeout=30,
    )


# Tools appear on the third check, after --install was asked for.
APPEARS = """[[ "$1" == --install ]] && { echo yes > "$STATE/installs"; exit 0; }
echo . >> "$STATE/polls"
(( $(wc -l < "$STATE/polls") > 2 ))"""
ABSENT = '[[ "$1" == --install ]] && exit 0; exit 1'


def test_tools_present_no_installer(tmp_path):
    result = run(tmp_path, "exit 0")
    assert result.returncode == 0 and result.stdout == ""


def test_installs_waits_and_continues(tmp_path):
    result = run(tmp_path, APPEARS)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "installs").exists()
    assert "Command Line Tools installed." in result.stdout


def test_installer_that_cannot_start(tmp_path):
    result = run(tmp_path, "exit 1")
    assert result.returncode == 1
    assert "did not start" in result.stderr


def test_cancelled_install(tmp_path):
    pgrep = 'echo . >> "$STATE/seen"; (( $(wc -l < "$STATE/seen") < 2 ))'
    result = run(tmp_path, ABSENT, pgrep)
    assert result.returncode == 1
    assert "closed before it finished" in result.stderr


def test_wait_has_a_limit(tmp_path):
    result = run(tmp_path, ABSENT, CLT_WAIT_SECONDS="0")
    assert result.returncode == 1
    assert "Gave up waiting" in result.stderr
