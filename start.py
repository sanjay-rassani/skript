#!/usr/bin/env python3
"""
start.py - interactive launcher for extract_pdf_parts.py  (Windows / Linux / macOS)

Shows the PDF files in this folder, lets you pick one with the arrow keys
(or by typing its number) and press Enter. The document is then processed
with a live progress bar; the results go into a folder named after the PDF.

Menu key S runs the setup (creates .venv and installs requirements.txt);
it also runs automatically the first time.

The launcher itself uses only the standard library, and the extraction runs
in a separate process with the .venv Python - so the setup can update the
packages while the launcher is open (Windows locks loaded packages).

Started by double-clicking start.bat (Windows) or "PDF Extractor.desktop" /
start.sh (Linux), or with:  python start.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import setup_env  # noqa: E402  (standard library only)

IS_WIN = os.name == "nt"
if IS_WIN:
    os.system("")            # enables ANSI colours in the Windows console

BOLD, DIM, REV, RESET = "\033[1m", "\033[2m", "\033[7m", "\033[0m"
GREEN, RED, CYAN, YELLOW = "\033[32m", "\033[31m", "\033[36m", "\033[33m"


# ------------------------------------------------------------------ keyboard
def read_key() -> str:
    """Return 'up', 'down', 'enter', 'esc' or the typed character."""
    if IS_WIN:
        import msvcrt
        ch = msvcrt.getwch()
        if ch in ("\x00", "\xe0"):
            return {"H": "up", "P": "down"}.get(msvcrt.getwch(), "")
        if ch == "\r":
            return "enter"
        if ch == "\x1b":
            return "esc"
        if ch == "\x03":
            raise KeyboardInterrupt
        return ch
    import select
    import termios
    import tty
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = os.read(fd, 1).decode(errors="ignore")
        if ch == "\x1b":
            if select.select([fd], [], [], 0.05)[0]:
                seq = os.read(fd, 2).decode(errors="ignore")
                return {"[A": "up", "[B": "down", "OA": "up", "OB": "down"}.get(seq, "")
            return "esc"
        if ch in ("\r", "\n"):
            return "enter"
        if ch == "\x03":
            raise KeyboardInterrupt
        return ch
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)


def wait_key(allowed=("enter",)) -> str:
    while True:
        k = read_key()
        if k in allowed or k.lower() in allowed:
            return k.lower() if len(k) == 1 else k


def clear():
    os.system("cls" if IS_WIN else "clear")


def term_width() -> int:
    return max(40, shutil.get_terminal_size((80, 24)).columns)


# ---------------------------------------------------------------------- menu
def list_pdfs() -> list[str]:
    return sorted((f for f in os.listdir(HERE) if f.lower().endswith(".pdf")), key=str.lower)


def header():
    print(f"{BOLD}{CYAN}  PDF Parts Extractor{RESET}")
    print(f"{DIM}  Saves every drawing, table and section of a PDF as separate images.{RESET}")
    print(f"{DIM}  Folder: {HERE}{RESET}\n")


def choose(pdfs: list[str], sel: int, ready: bool):
    """Arrow-key menu. Returns an index, 'setup', 'refresh' or None (quit)."""
    digits = ""
    while True:
        clear()
        header()
        if not ready:
            print(f"  {YELLOW}Environment not set up yet - press {BOLD}S{RESET}{YELLOW} "
                  f"(or just pick a PDF, setup runs first).{RESET}\n")
        if not pdfs:
            print(f"  {YELLOW}No PDF files found in this folder.{RESET}")
            print(f"  Copy a PDF next to start.py, then press {BOLD}R{RESET} to refresh.\n")
        for i, name in enumerate(pdfs):
            done = f"  {GREEN}(done){RESET}" if os.path.isdir(os.path.join(HERE, os.path.splitext(name)[0])) else ""
            line = f" {i + 1:2d}. {name}"
            print(f"  {REV}{BOLD}>{line} {RESET}{done}" if i == sel else f"   {line}{done}")
        print(f"\n{DIM}  Up/Down: move   Enter: start   number: jump   "
              f"S: setup   R: refresh   Q: quit{RESET}")
        if digits:
            print(f"  go to: {digits}")
        k = read_key()
        if k == "up" and pdfs:
            sel, digits = (sel - 1) % len(pdfs), ""
        elif k == "down" and pdfs:
            sel, digits = (sel + 1) % len(pdfs), ""
        elif k.isdigit():
            digits += k
            if 1 <= int(digits) <= len(pdfs):
                sel = int(digits) - 1
            else:
                digits = k if 1 <= int(k) <= len(pdfs) else ""
                if digits:
                    sel = int(k) - 1
        elif k == "enter" and pdfs:
            return sel
        elif k.lower() == "s":
            return "setup"
        elif k.lower() == "r":
            return "refresh"
        elif k.lower() == "q" or k == "esc":
            return None


# ------------------------------------------------------------------- setup
def run_setup() -> bool:
    clear()
    header()
    print(f"  {BOLD}Setup{RESET}: virtual environment + required packages\n")
    print(f"  {BOLD}1{RESET}  Install / update   (keeps the existing .venv)")
    print(f"  {BOLD}2{RESET}  Fresh setup        (deletes .venv and rebuilds it)")
    print(f"  {DIM}Esc  back{RESET}\n")
    k = wait_key(("1", "2", "esc", "enter"))
    if k == "esc":
        return setup_env.is_ready()
    print()
    ok = setup_env.setup(fresh=(k == "2"), log=lambda t: print("  " + t, flush=True))
    print()
    print(f"  {GREEN}{BOLD}Setup finished successfully.{RESET}" if ok else f"  {RED}{BOLD}Setup failed.{RESET}")
    print(f"{DIM}  Press Enter to continue...{RESET}")
    wait_key()
    return ok


# ------------------------------------------------------------------ progress
class Progress:
    """One live progress line at the bottom; log lines are printed above it."""

    def __init__(self):
        self.t0 = time.time()
        self.last = 0.0
        self.frac = 0.0
        self.text = "starting"

    def _bar(self) -> str:
        w = term_width()
        el = time.time() - self.t0
        eta = f" ~{int(el / self.frac - el)}s left" if 0.03 < self.frac < 1 else ""
        bar_w = max(10, min(40, w - 30))
        fill = int(bar_w * self.frac)
        line = f"  [{'#' * fill}{'-' * (bar_w - fill)}] {self.frac * 100:5.1f}% {self.text}{eta}"
        return line[:w - 1]

    def draw(self):
        sys.stdout.write("\r\033[K" + self._bar())
        sys.stdout.flush()

    def update(self, frac: float, text: str):
        self.frac, self.text = frac, text
        now = time.time()
        if now - self.last > 0.1 or frac >= 1:
            self.last = now
            self.draw()

    def log(self, text: str):
        sys.stdout.write("\r\033[K" + text + "\n")
        self.draw()


def run_one(pdf_name: str):
    pdf = os.path.join(HERE, pdf_name)
    out = os.path.join(HERE, os.path.splitext(pdf_name)[0])
    clear()
    header()
    print(f"  {BOLD}Document:{RESET} {pdf_name}")
    print(f"  {BOLD}Output:  {RESET} {out}{os.sep}\n")
    p = Progress()
    p.draw()
    env = dict(os.environ, PYTHONIOENCODING="utf-8", PYTHONUTF8="1")
    cmd = [setup_env.venv_python(), "-u", os.path.join(HERE, "extract_pdf_parts.py"), pdf, "--progress"]
    proc = subprocess.Popen(cmd, cwd=HERE, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, encoding="utf-8", errors="replace", bufsize=1)
    n_images, errors = None, []
    try:
        for raw in proc.stdout:
            line = raw.rstrip("\n")
            if line.startswith("@@PROGRESS "):
                _, frac, *text = line.split(" ", 2)
                p.update(float(frac), text[0] if text else "")
                continue
            t = line.strip()
            if not t or "  ->  " in t:
                continue                       # already shown in the header
            if t.startswith("page"):
                p.log(f"  {GREEN}OK{RESET}  {t}")
            elif t.startswith("done:"):
                try:
                    n_images = int(t.split()[1])
                except (IndexError, ValueError):
                    pass
            else:
                errors.append(t)
                p.log(f"  {RED}{t}{RESET}")
        rc = proc.wait()
    except KeyboardInterrupt:
        proc.terminate()
        proc.wait()
        sys.stdout.write("\n\n")
        print(f"  {YELLOW}Stopped by you. Images saved so far are in {out}{os.sep}{RESET}\n")
        return
    if rc == 0:
        p.update(1.0, "finished")
    sys.stdout.write("\n\n")
    if rc == 0:
        print(f"  {GREEN}{BOLD}Done!{RESET} {n_images if n_images is not None else '?'} images saved in "
              f"{BOLD}{out}{os.sep}{RESET}  ({time.time() - p.t0:.0f}s)\n")
    else:
        print(f"  {RED}{BOLD}Failed{RESET} (exit code {rc}). The messages above show what went wrong.")
        if any("ModuleNotFoundError" in e or "ImportError" in e for e in errors):
            print(f"  A package is missing - press {BOLD}S{RESET} in the menu to run the setup.")
        print()


# ---------------------------------------------------------------------- main
def main():
    os.chdir(HERE)
    sel = 0
    ready = setup_env.is_ready()
    while True:
        pdfs = list_pdfs()
        sel = min(sel, max(0, len(pdfs) - 1))
        choice = choose(pdfs, sel, ready)
        if choice is None:
            clear()
            return
        if choice == "refresh":
            ready = setup_env.is_ready()
            continue
        if choice == "setup":
            ready = run_setup()
            continue
        sel = choice
        if not ready:                      # first start: set up before the first run
            clear()
            header()
            print(f"  {BOLD}First start: setting up the environment (one time only){RESET}\n")
            ready = setup_env.setup(log=lambda t: print("  " + t, flush=True))
            if not ready:
                print(f"\n  {RED}{BOLD}Setup failed.{RESET} Fix the problem above, then press S to retry.")
                print(f"{DIM}  Press Enter to go back to the list...{RESET}")
                wait_key()
                continue
        run_one(pdfs[choice])
        print(f"{DIM}  Press Enter to go back to the list (Q to quit)...{RESET}")
        if wait_key(("enter", "q", "esc")) in ("q", "esc"):
            clear()
            return


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print()
