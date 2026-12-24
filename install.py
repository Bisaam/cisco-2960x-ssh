#!/usr/bin/env python3
"""Install the cisco-2960x-ssh skill for the current user.

Run it from the downloaded folder:  python install.py

It installs pyserial, copies the skill to ~/.claude/skills/cisco-2960x-ssh and runs the
tests there against a simulated switch. Running it again updates the installed copy.
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

NAME = "cisco-2960x-ssh"
SOURCE = Path(__file__).resolve().parent
FILES = ["SKILL.md", "README.md", "LICENSE", "requirements.txt", "install.py",
         "scripts/enable_ssh.py", "tests/fake_switch.py", "tests/test_enable_ssh.py"]


def run(*command: str) -> bool:
    return subprocess.run([sys.executable, *command]).returncode == 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Install the cisco-2960x-ssh skill.")
    parser.add_argument("--skills-dir", type=Path, default=Path.home() / ".claude" / "skills",
                        help="where Claude Code looks for skills (default: ~/.claude/skills)")
    parser.add_argument("--skip-tests", action="store_true")
    args = parser.parse_args()

    if sys.version_info < (3, 10):
        print(f"This needs Python 3.10 or newer. You have {sys.version.split()[0]}.")
        return 1
    missing = [name for name in FILES if not (SOURCE / name).is_file()]
    if missing:
        print("These files are missing, so download the project again: " + ", ".join(missing))
        return 1

    print("[1/3] Installing pyserial, the library that talks to the console cable", flush=True)
    if not run("-m", "pip", "install", "--disable-pip-version-check", "-r",
               str(SOURCE / "requirements.txt")):
        print("Installing pyserial failed. Check your internet connection and run this again.")
        return 1

    target = args.skills_dir.expanduser().resolve() / NAME
    print(f"\n[2/3] Installing the skill in {target}", flush=True)
    if target == SOURCE:
        print("It is already in the right place.")
    elif (target / ".git").exists():
        print("That folder is a Git copy of its own, so I left it alone. Update it with "
              "'git pull', then run install.py from there.")
        return 1
    else:
        for name in FILES:
            (target / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(SOURCE / name, target / name)

    if args.skip_tests:
        print("\n[3/3] Skipping the tests")
    else:
        print("\n[3/3] Testing with a simulated switch (usually under a minute)", flush=True)
        if not run("-B", str(target / "tests" / "test_enable_ssh.py")):
            print("Some tests failed, so don't use this on a real switch yet.")
            return 1

    script = target / "scripts" / "enable_ssh.py"
    print(f"""
INSTALLED. Two ways to use it:

  With Claude Code: start a new session and ask "Enable SSH on my Cisco 2960X".

  On its own, in PowerShell:
    python "{script}" --make-password-file
    python "{script}" --check
    python "{script}\"""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
