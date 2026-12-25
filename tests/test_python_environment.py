"""Python version check and .venv rebuild on first launch."""

import sys

import pytest

import app


@pytest.fixture
def venv_dir(tmp_path, monkeypatch):
    path = tmp_path / ".venv"
    monkeypatch.setattr(app, "VENV_DIR", str(path))
    monkeypatch.setattr(app, "REQUIREMENTS_STAMP", str(path / ".requirements.sha256"))
    monkeypatch.delenv(app._BOOTSTRAP_ENV, raising=False)
    return path


def test_old_python_stops_before_creating_venv(venv_dir, monkeypatch, caplog):
    monkeypatch.setattr(sys, "version_info", (3, 9, 6))
    with pytest.raises(SystemExit):
        app._bootstrap()
    assert "needs Python 3.12 or newer" in caplog.text
    assert not venv_dir.exists()


def test_unusable_venv_is_rebuilt(venv_dir, monkeypatch):
    (venv_dir / "bin").mkdir(parents=True)
    (venv_dir / "left-over").write_text("old")
    started = []
    monkeypatch.setattr(app.os, "execv", lambda *args: started.append(args))
    monkeypatch.setattr("venv.EnvBuilder.create", lambda self, path: None)
    monkeypatch.setattr("backend.exiftool.ensure_exiftool", lambda: None)
    monkeypatch.setattr(app, "_install_requirements", lambda: None)
    app._bootstrap()
    assert started and not (venv_dir / "left-over").exists()


def test_missing_venv_is_not_usable(venv_dir):
    assert not app._venv_usable()
