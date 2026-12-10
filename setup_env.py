#!/usr/bin/env python3
"""
setup_env.py - create the virtual environment (.venv) next to this file and
install requirements.txt into it. Uses only the standard library, so it runs
with any Python 3.8+ before anything is installed.

    python setup_env.py           # create .venv if missing, install / update packages
    python setup_env.py --fresh   # delete .venv first and rebuild it from scratch

Also used by start.py (menu key S, and automatically on first start).
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
VENV = os.path.join(HERE, ".venv")
REQS = os.path.join(HERE, "requirements.txt")
IS_WIN = os.name == "nt"


def venv_python() -> str:
    return os.path.join(VENV, "Scripts", "python.exe") if IS_WIN else os.path.join(VENV, "bin", "python")


def is_ready() -> bool:
    """True if .venv exists and the required packages import."""
    py = venv_python()
    if not os.path.isfile(py):
        return False
    try:
        r = subprocess.run([py, "-c", "import pymupdf, numpy"], cwd=HERE,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return False
    return r.returncode == 0


def _run(cmd, log) -> bool:
    log("    $ " + " ".join(os.path.basename(c) if i == 0 else c for i, c in enumerate(cmd)))
    try:
        return subprocess.run(cmd, cwd=HERE).returncode == 0      # pip shows its own progress
    except OSError as e:
        log(f"    error: {e}")
        return False


def setup(fresh: bool = False, log=None) -> bool:
    """Create / repair .venv and install requirements. Returns True on success."""
    if log is None:
        def log(text):
            print(text, flush=True)
    if sys.version_info < (3, 8):
        log(f"Python 3.8 or newer is needed (this is {sys.version.split()[0]}).")
        return False
    py = venv_python()

    log("[1/4] Virtual environment")
    if fresh and os.path.isdir(VENV):
        log("    removing old .venv ...")
        shutil.rmtree(VENV, ignore_errors=True)
    if os.path.isfile(py):
        log("    .venv already exists")
    else:
        log(f"    creating {VENV} ...")
        try:
            import venv
            venv.EnvBuilder(with_pip=True, clear=True).create(VENV)
        except Exception as e:                     # e.g. Debian/Ubuntu without python3-venv
            log(f"    could not create it: {e}")
            if not IS_WIN:
                log("    On Debian/Ubuntu install it with:  sudo apt install python3-venv")
            return False

    log("[2/4] pip")
    if subprocess.run([py, "-m", "pip", "--version"], cwd=HERE,
                      stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode != 0:
        log("    pip missing in .venv, installing it ...")
        if not _run([py, "-m", "ensurepip", "--upgrade"], log):
            return False
    _run([py, "-m", "pip", "install", "--disable-pip-version-check", "-q", "--upgrade", "pip"], log)

    log("[3/4] Packages from requirements.txt")
    if not _run([py, "-m", "pip", "install", "--disable-pip-version-check", "-r", REQS], log):
        log("    installing the packages failed (see the messages above).")
        log("    Check the internet connection, then try again (or use a fresh setup).")
        return False

    log("[4/4] Check")
    r = subprocess.run([py, "-c", "import pymupdf, numpy; print(pymupdf.__version__, numpy.__version__)"],
                       cwd=HERE, capture_output=True, text=True)
    if r.returncode != 0:
        log("    the packages do not import:\n" + r.stderr)
        return False
    pm, np_ = r.stdout.split()
    log(f"    OK - PyMuPDF {pm}, numpy {np_}")
    return True


def main():
    fresh = "--fresh" in sys.argv
    print("PDF Parts Extractor - setup\n")
    ok = setup(fresh=fresh)
    print("\nSetup finished successfully." if ok else "\nSetup FAILED.")
    if "--no-pause" not in sys.argv and sys.stdin.isatty():
        try:
            input("Press Enter to close...")
        except EOFError:
            pass
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
