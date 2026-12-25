#!/usr/bin/env python3
"""
Recursively scans directories for corrupt or partial image files.
Detects: truncated files, missing image data, corrupt headers,
and files with EXIF metadata but no recoverable image content.

Entry point: sets up the app's own Python environment, then starts the
server. The application itself lives in backend/.

Zero configuration: on first launch this creates a virtual environment in
.venv/ (so nothing is installed into the system's or Homebrew's Python), installs
requirements.txt into it, and restarts itself inside it. Later launches only
install when requirements.txt has changed (e.g. a Dependabot update).

Packages are installed with uv (https://docs.astral.sh/uv/), itself installed
into .venv by pip on first launch: it downloads in parallel and links packages
from its cache, so a reinstall after a requirements.txt change takes well under
a second. Without uv, plain pip does the same, more slowly. Requirements marked
"# optional" may fail without stopping the app; only their feature turns off.
ExifTool downloads at the same time (backend/exiftool.py).
"""

import hashlib
import logging
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser

MIN_PYTHON = (3, 12)  # numpy in requirements.txt needs it
APP_DIR = os.path.dirname(os.path.abspath(__file__))
VENV_DIR = os.path.join(APP_DIR, ".venv")
REQUIREMENTS = os.path.join(APP_DIR, "requirements.txt")
REQUIREMENTS_STAMP = os.path.join(VENV_DIR, ".requirements.sha256")
_BOOTSTRAP_ENV = "FOTONERVIC_IN_VENV"  # set before restarting, so a mismatch can't loop

log = logging.getLogger("app")

# ─── Python environment ─────────────────────────────────────────────────────


def _venv_bin(name):
    if os.name == "nt":
        return os.path.join(VENV_DIR, "Scripts", name + ".exe")
    return os.path.join(VENV_DIR, "bin", name)


def _venv_python():
    return _venv_bin("python")


def _in_venv():
    return os.path.realpath(sys.prefix) == os.path.realpath(VENV_DIR)


def _require_python():
    """Exit with what to do when this Python is too old."""
    if sys.version_info[:2] >= MIN_PYTHON:
        return
    need = f"{MIN_PYTHON[0]}.{MIN_PYTHON[1]}"
    have = f"{sys.version_info[0]}.{sys.version_info[1]}"
    if _in_venv():
        fix = f"Delete the .venv folder, then start again with Python {need} or newer."
    elif sys.platform == "darwin":
        fix = (
            "Install it from https://www.python.org/downloads/macos/, "
            "open a new Terminal window and start the app again."
        )
    else:
        fix = "Install a newer Python, then start the app again."
    log.error(f"This app needs Python {need} or newer; this is Python {have}. {fix}")
    sys.exit(1)


def _venv_usable():
    """True if .venv runs, is new enough, and was set up or can still be."""
    check = f"import sys; sys.exit(sys.version_info < {MIN_PYTHON})"
    if not os.path.exists(REQUIREMENTS_STAMP):
        check = "import pip; " + check  # a half-built .venv has no pip
    try:
        return subprocess.run([_venv_python(), "-c", check], capture_output=True).returncode == 0
    except OSError:
        return False


def _remove_venv():
    if os.path.islink(VENV_DIR):
        os.unlink(VENV_DIR)
    elif os.path.isdir(VENV_DIR):
        shutil.rmtree(VENV_DIR)


def _parse_requirements():
    """(required, optional) requirement strings from requirements.txt. A line
    is optional when its comment contains "optional"."""
    required, optional = [], []
    with open(REQUIREMENTS) as f:
        for line in f:
            spec, _, comment = line.partition("#")
            spec = spec.strip()
            if spec:
                (optional if "optional" in comment.lower() else required).append(spec)
    return required, optional


def _run_installer(cmd):
    """Run an install command; on failure, log what it printed (the reason)."""
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        output = (proc.stderr or proc.stdout or "").strip()
        log.warning(
            f"{os.path.basename(cmd[0])} failed (exit {proc.returncode}): "
            + ("\n" + output[-2000:] if output else "no output")
        )
    return proc.returncode == 0


def _pip_install(*specs):
    return _run_installer(
        [sys.executable, "-m", "pip", "install", "--quiet", "--disable-pip-version-check", *specs]
    )


def _uv(required, optional):
    """Path of uv in .venv, installing it with pip first if needed (the uv line
    in requirements.txt, so Dependabot keeps it current). None if that fails."""
    uv = _venv_bin("uv")
    if not os.path.exists(uv):
        spec = next(
            (s for s in required + optional if s.split(">")[0].split("=")[0].strip() == "uv"), "uv"
        )
        log.info("Installing uv, the fast package installer, with pip...")
        t = time.time()
        if _pip_install(spec) and os.path.exists(uv):
            log.info(f"  uv ready ({time.time() - t:.1f} s)")
        else:
            log.warning("uv could not be installed; using pip instead (slower).")
    return uv if os.path.exists(uv) else None


def _installer(uv):
    """install(*specs) -> bool, with uv when available, else pip."""
    if uv is None:
        return _pip_install

    def install(*specs):
        # Use the system certificate store as curl does. This option works
        # on uv 0.13.15 and replaces the alias removed in uv 0.14.
        return _run_installer(
            [uv, "pip", "install", "--quiet", "--system-certs", "--python", sys.executable, *specs]
        )

    return install


def _install_requirements():
    with open(REQUIREMENTS, "rb") as f:
        digest = hashlib.sha256(f.read()).hexdigest()
    try:
        with open(REQUIREMENTS_STAMP) as f:
            if f.read().strip() == digest:
                log.info("Dependencies up to date.")  # already installed for this requirements.txt
                return
    except OSError:
        pass

    required, optional = _parse_requirements()
    started = time.time()
    first = not os.path.exists(REQUIREMENTS_STAMP)
    log.info(("Installing" if first else "requirements.txt changed; updating") + " dependencies...")
    uv = _uv(required, optional)
    install = _installer(uv)
    names = [spec.split(">")[0].split("=")[0].split("<")[0].strip() for spec in required + optional]
    log.info(f"Installing {len(names)} packages with {'uv' if uv else 'pip'}: {', '.join(names)}")
    # One pass for everything; if something fails, the required ones, then each
    # optional one on its own, so a failure only turns off that feature
    if not install(*required, *optional):
        if required and not install(*required):
            log.error(
                "Could not install the required packages (" + ", ".join(required) + "). "
                "Check your internet connection and run the app again."
            )
            sys.exit(1)
        for spec in optional:
            if not install(spec):
                log.warning(
                    f"Could not install optional {spec}; the feature that needs it is turned off."
                )
    with open(REQUIREMENTS_STAMP, "w") as f:
        f.write(digest)
    log.info(f"Dependencies ready ({time.time() - started:.1f} s).")


def _bootstrap():
    """Run inside .venv (creating it first if needed), with requirements.txt installed."""
    if not _in_venv() and not os.environ.get(_BOOTSTRAP_ENV):
        if not _venv_usable():
            _require_python()  # before touching .venv
            _remove_venv()  # venv would keep an old interpreter link
            log.info("Creating the app's Python environment in .venv ...")
            t = time.time()
            import venv

            venv.EnvBuilder(with_pip=True).create(VENV_DIR)
            log.info(f"  .venv created ({time.time() - t:.1f} s)")
        python = _venv_python()
        os.environ[_BOOTSTRAP_ENV] = "1"
        os.execv(python, [python, "-u", os.path.abspath(__file__), *sys.argv[1:]])
    _require_python()
    # ExifTool needs nothing from pip, so its download (if due) runs alongside the install
    from backend.exiftool import ensure_exiftool

    ensure_exiftool()
    _install_requirements()


# ─── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    from backend.log import setup_logging

    log_file = setup_logging()  # first: the bootstrap's own steps are logged too
    _bootstrap()

    from backend.config import APP_TITLE
    from backend.server import AppServer, ScannerHandler

    port = int(sys.argv[1]) if len(sys.argv) > 1 else 5900
    log.info(
        f"Serving {APP_TITLE} on port {port} (Python {sys.version.split()[0]}, PID {os.getpid()}"
        + (f", log file {log_file}" if log_file else "")
        + ")..."
    )
    print()
    print("╔══════════════════════════════════════════════╗")
    print(f"║{APP_TITLE.center(46)}║")
    print(f"║  Open http://localhost:{port} in your browser  ║")
    print("╚══════════════════════════════════════════════╝")
    print()
    threading.Timer(1.2, lambda: webbrowser.open(f"http://localhost:{port}")).start()
    server = AppServer(("127.0.0.1", port), ScannerHandler)
    # server.sh stop sends SIGTERM, which by default ends Python without any
    # clean-up; exit normally instead, so worker processes are shut down too
    signal.signal(signal.SIGTERM, lambda signum, frame: sys.exit(0))
    try:
        server.serve_forever()
    except (KeyboardInterrupt, SystemExit):
        log.info("Shutting down.")
        server.server_close()
