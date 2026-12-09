"""Rex on the Mac keeps "hosts": the Rex servers that its app, its phone app
and the `rex` CLI connect to by label. A sandbox is an SSH config alias
(`sbx-<name>`, through the block that `sbx setup` wrote), and Rex runs the
system ssh, so the sandbox's address is `ssh://dev@sbx-<name>`. Over SSH, Rex
starts the sandbox's own Rex server when none runs; the template's `rex`
component holds the binary.

sbx adds no host. The Mac app (Rex 1.0) shows only the hosts that it added
itself: a host from `rex hosts add` is in the list, but the app does not show
it, and its label blocks the app's own entry with the same name. So sbx checks
the sandbox and prints the address, and you add it once in the app ("Add
Remote Host…"). The app gives the entry a label and copies it to the hosts
list, where `find()` sees it by its label or by its address. The pane layout
does not need the entry: it reaches the sandbox by its address.

The address names the user although the SSH block names it too: the app wants
a user in each ssh:// address.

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


def endpoint(hostname: str, user: str) -> str:
    return f"ssh://{user}@{hostname}"


def how_to_add(hostname: str, user: str) -> str:
    return f'in the Rex app, open the Command Palette, pick "Add Remote Host…" and type {endpoint(hostname, user)}'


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


def _ssh_host(address: object) -> str | None:
    """ssh://dev@sbx-a:22 -> sbx-a; anything else -> None."""
    if not isinstance(address, str) or not address.startswith("ssh://"):
        return None
    return address[len("ssh://"):].split("/", 1)[0].rsplit("@", 1)[-1].split(":", 1)[0]


def find(runner: Runner, hostname: str) -> dict | None:
    """The sandbox's entry: the label is the sandbox's name, or an ssh:// address
    names it. The app picks the label itself, and takes another one when the
    name is in use."""
    listed = hosts(runner)
    return (next((h for h in listed if h.get("label") == hostname), None)
            or next((h for h in listed if hostname in map(_ssh_host, h.get("endpoints") or [])), None))


def remove(runner: Runner, hostname: str) -> bool:
    if not available() or (host := find(runner, hostname)) is None:
        return False
    try:
        return _run(runner, "hosts", "remove", str(host.get("label")), timeout=30).code == 0
    except CommandError:
        return False
