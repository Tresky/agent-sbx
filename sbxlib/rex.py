"""Rex on the Mac keeps "hosts": the Rex servers that its app, its phone app
and the `rex` CLI connect to by label. Your home server keeps the list, so
every device that follows the same home sees the same hosts. A sandbox is an
SSH config alias (`sbx-<name>`, through the block that `sbx setup` wrote), and
Rex runs the system ssh, so `rex hosts add sbx-<name> ssh://sbx-<name>` is the
whole step. Over SSH, Rex starts the sandbox's own Rex server when none runs;
the template's `rex` component holds the binary.

The CLI comes inside the app bundle and is not on the PATH until the app puts
it there, so `command()` looks in both places. $SBX_REX_COMMAND overrides the
search; set and empty, it means "no Rex" (the tests set it so).

Every function here is best effort, as in herdr.py: Rex is a convenience, and
its absence or failure must not fail a sandbox.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from .run import CommandError, Runner

APP_CLI = "Contents/Helpers/Rex Server.rex/Contents/MacOS/rex"
APPS = ("/Applications/Rex.app", "~/Applications/Rex.app")


def command() -> str | None:
    if "SBX_REX_COMMAND" in os.environ:
        return os.environ["SBX_REX_COMMAND"] or None
    if found := shutil.which("rex"):
        return found
    for app in APPS:
        path = Path(app).expanduser() / APP_CLI
        if path.is_file() and os.access(path, os.X_OK):
            return str(path)
    return None


def available() -> bool:
    return command() is not None


def endpoint(hostname: str) -> str:
    return f"ssh://{hostname}"


def _run(runner: Runner, *args: str, timeout: int):
    # stdin closed, as for herdr: nothing may wait for an answer nobody sees.
    return runner.run([command(), *args], input=b"", check=False, timeout=timeout)


def hosts(runner: Runner) -> list[dict]:
    """The hosts of your home and of this Mac's own server: {"label", "endpoints", ...}."""
    if not available():
        return []
    try:
        done = _run(runner, "hosts", "list", "--json", timeout=20)
    except CommandError:
        return []
    if done.code != 0:
        return []
    try:
        data = json.loads(done.stdout or "{}")
    except ValueError:
        return []
    entries = data.get("hosts") if isinstance(data, dict) else None
    return [e["host"] for e in entries or [] if isinstance(e, dict) and isinstance(e.get("host"), dict)]


def find(runner: Runner, hostname: str) -> dict | None:
    return next((h for h in hosts(runner) if h.get("label") == hostname), None)


def add(runner: Runner, hostname: str) -> str:
    """Returns 'added', 'present', or an error text."""
    if not available():
        return "Rex is not installed on this Mac"
    if find(runner, hostname):
        return "present"
    try:
        done = _run(runner, "hosts", "add", hostname, endpoint(hostname), timeout=60)
    except CommandError as exc:
        return "Rex did not answer within 60 s" if exc.code == 124 else str(exc)
    if done.code != 0:
        lines = (done.stderr or done.stdout).strip().splitlines()
        return lines[-1] if lines else f"exit {done.code}"
    return "added"


def remove(runner: Runner, hostname: str) -> bool:
    if not available() or find(runner, hostname) is None:
        return False
    try:
        return _run(runner, "hosts", "remove", hostname, timeout=30).code == 0
    except CommandError:
        return False
