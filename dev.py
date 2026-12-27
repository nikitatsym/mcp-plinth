#!/usr/bin/env python3
from __future__ import annotations

import os
import shlex
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def _run(cmd: list[str]) -> int:
    print(f":: {shlex.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=ROOT, check=False).returncode


def _aggregate(codes: list[int]) -> int:
    return next((c for c in codes if c != 0), 0)


def lint() -> int:
    return _aggregate(
        [
            _run(["uv", "run", "ruff", "check"]),
            _run(["uv", "run", "mypy"]),
            _run(["uvx", "tackbox@latest", "lint", "."]),
        ]
    )


def test() -> int:
    return _run(["uv", "run", "pytest"])


def check() -> int:
    _hook_hint()
    return _aggregate([lint(), test()])


def install_hook() -> int:
    return _run(["git", "config", "core.hooksPath", ".githooks"])


def _hook_hint() -> None:
    configured = subprocess.run(
        ["git", "config", "--get", "core.hooksPath"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    if not os.environ.get("CI") and configured != ".githooks":
        print("hint: `./dev.py hook` installs the pre-commit gate", file=sys.stderr)


COMMANDS = {
    "lint": lint,
    "test": test,
    "check": check,
    "hook": install_hook,
}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(f"usage: dev.py {{{'|'.join(COMMANDS)}}}", file=sys.stderr)
        return 2
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    sys.exit(main())
