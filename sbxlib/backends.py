"""The terminal apps on the Mac that a sandbox can join: herdr (its sidebar)
and Rex (its hosts). A sandbox may be in both at once.

`backends` in config.toml names the default set. `--backend` on `sbx new` and
`sbx fork` overrides it for one sandbox; `sbx herdr` and `sbx rex` add one
later, and `--off` takes it out. sbx adds the herdr machine itself. For Rex it
checks the sandbox and prints the address, and you add the host in the Rex
app (sbxlib/rex.py says why). Each app's own list is the record of which
sandboxes are in it: nothing on the host or in the VM records the choice, so
`sbx rm` and `sbx layout` ask each app.
"""
from __future__ import annotations

from . import herdr, rex
from .config import BACKENDS as NAMES
from .run import Runner

MODULES = {"herdr": herdr, "rex": rex}
TITLE = {"herdr": "herdr", "rex": "Rex"}
WHERE = {"herdr": "your herdr sidebar", "rex": "your Rex hosts"}


def parse(values: list[str], origin: str = "--backend") -> list[str]:
    """["herdr,rex"], ["rex", "herdr"], ["none"] -> the names in NAMES order.
    `none` stands alone: it is the empty set."""
    words = [w.strip().lower() for v in values for w in v.split(",") if w.strip()]
    if "none" in words:
        if len(words) > 1:
            raise ValueError(f"{origin}: 'none' cannot go with another backend")
        return []
    if bad := [w for w in words if w not in NAMES]:
        raise ValueError(f"{origin}: unknown backend {', '.join(map(repr, bad))}; "
                         f"choose from {', '.join(NAMES)}, or none")
    if not words:
        raise ValueError(f"{origin}: name a backend ({', '.join(NAMES)}), or none")
    return [n for n in NAMES if n in words]


def choose(default: list[str], values: list[str] | None, no_herdr: bool = False) -> list[str]:
    """The set for one new sandbox: --backend if given, else config.toml's;
    --no-herdr (the older flag) takes herdr out of either."""
    chosen = parse(values) if values else list(default)
    return [n for n in chosen if not (no_herdr and n == "herdr")]


def present(runner: Runner, hostname: str) -> list[str]:
    """The apps on this Mac that have the sandbox now."""
    return [n for n in NAMES if MODULES[n].find(runner, hostname)]
