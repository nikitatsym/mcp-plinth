#!/usr/bin/env python3
"""Single entry point for linters and tests, the same locally, in the pre-commit hook and in CI."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# Git URLs of the servers on this library: one installed copy serves them all, so their tests gate a release.
CONSUMERS: list[str] = []


def _run(cmd: list[str], cwd: Path = ROOT, env: dict[str, str] | None = None) -> int:
    print(f":: {shlex.join(cmd)}", flush=True)
    return subprocess.run(cmd, cwd=cwd, env=env, check=False).returncode


def _aggregate(codes: list[int]) -> int:
    return next((c for c in codes if c != 0), 0)


def lint() -> int:
    # Run all three so one failing linter never hides another's findings.
    return _aggregate(
        [
            _run(["uv", "run", "ruff", "check"]),
            _run(["uv", "run", "mypy"]),
            _run(["uvx", "tackbox@latest", "lint", "."]),
        ]
    )


def test() -> int:
    # The host is private, so only a machine with its checkout can test against the real one.
    host = ROOT.parent / "mcps-host"
    return _run(["uv", "run", *(["--with", str(host)] if host.exists() else []), "pytest"])


def check() -> int:
    _hook_hint()
    return _aggregate([lint(), test()])


def consumers() -> int:
    """Run each consumer's own tests against this checkout instead of the released library."""
    print(f"consumers: {', '.join(CONSUMERS) or 'none yet'}", flush=True)
    return _aggregate([_test_consumer(url) for url in CONSUMERS])


def _test_consumer(url: str) -> int:
    # VIRTUAL_ENV of a surrounding `uv run` would redirect the install away from the consumer.
    env = {k: v for k, v in os.environ.items() if k != "VIRTUAL_ENV"}
    with tempfile.TemporaryDirectory() as tmp:
        home = Path(tmp)
        return (
            _run(["git", "clone", "--quiet", "--depth", "1", url, "."], home, env)
            or _run(["uv", "sync"], home, env)
            or _run(["uv", "pip", "install", str(ROOT)], home, env)
            # Without a sync, `uv run` in the consumer keeps the library installed above.
            or _run([sys.executable, "dev.py", "test"], home, env | {"UV_NO_SYNC": "1"})
        )


def install_hook() -> int:
    """Point git at the repo's tracked pre-commit hook. Idempotent."""
    return _run(["git", "config", "core.hooksPath", ".githooks"])


def _hook_hint() -> None:
    # A fresh clone gates nothing until asked; CI has no use for a hook.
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
    "consumers": consumers,
    "hook": install_hook,
}


def main() -> int:
    if len(sys.argv) != 2 or sys.argv[1] not in COMMANDS:
        print(f"usage: dev.py {{{'|'.join(COMMANDS)}}}", file=sys.stderr)
        return 2
    return COMMANDS[sys.argv[1]]()


if __name__ == "__main__":
    sys.exit(main())
