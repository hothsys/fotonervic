"""First-launch dependency installation with the installed uv binary."""

import os
import shutil
import subprocess
import sys
import venv
import zipfile
from pathlib import Path

import pytest

import app


@pytest.fixture
def offline_wheel(tmp_path):
    # A minimal local package keeps the launcher regression independent of
    # PyPI, the image stack, and any pre-populated network cache.
    wheel = tmp_path / "fotonervic_fixture-1-py3-none-any.whl"
    dist = "fotonervic_fixture-1.dist-info"
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("fotonervic_fixture.py", "OK = True\n")
        archive.writestr(
            f"{dist}/METADATA", "Metadata-Version: 2.1\nName: fotonervic-fixture\nVersion: 1\n"
        )
        archive.writestr(
            f"{dist}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        )
        archive.writestr(f"{dist}/RECORD", "")
    return wheel


def test_first_launch_installs_in_clean_environment(tmp_path, offline_wheel):
    uv_name = "uv.exe" if os.name == "nt" else "uv"
    uv = Path(sys.executable).with_name(uv_name)
    if not uv.is_file():
        installed = shutil.which(uv_name)
        if installed is None:
            pytest.skip("uv is optional and isn't installed in this test environment")
        uv = Path(installed)
    env_dir = tmp_path / "environment"
    venv.EnvBuilder(with_pip=False).create(env_dir)
    bin_dir = env_dir / ("Scripts" if os.name == "nt" else "bin")
    python = bin_dir / ("python.exe" if os.name == "nt" else "python")
    shutil.copy2(uv, bin_dir / uv_name)
    requirements = tmp_path / "requirements.txt"
    requirements.write_text(str(offline_wheel) + "\n", encoding="utf-8")
    stamp = env_dir / ".requirements.sha256"
    env = {**os.environ, "UV_OFFLINE": "1", "UV_NO_INDEX": "1", "UV_NO_CACHE": "1"}
    code = """
import sys
from pathlib import Path
import app

app.VENV_DIR, app.REQUIREMENTS, app.REQUIREMENTS_STAMP = sys.argv[1:]
assert not Path(app.REQUIREMENTS_STAMP).exists()
app._install_requirements()
import fotonervic_fixture
assert fotonervic_fixture.OK
assert Path(app.REQUIREMENTS_STAMP).is_file()
"""
    result = subprocess.run(
        [str(python), "-c", code, str(env_dir), str(requirements), str(stamp)],
        cwd=Path(app.__file__).parent,
        env=env,
        capture_output=True,
        text=True,
        timeout=25,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_without_uv_uses_existing_pip_fallback():
    assert app._installer(None) is app._pip_install
