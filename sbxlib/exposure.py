"""The Exposure page of the portal: what reaches out of each sandbox, and
which credentials are in it.

For each sandbox, from Proxmox and the settings (no SSH):
- where the Claude token and the git tokens are: in the sidecar (the VM has
  a placeholder) or in the VM, by the rules of docs/security.md;
- how many snapshots it has: a snapshot holds the secrets that were on the
  disk when it was taken.

For each running sandbox, from one SSH call (PROBE):
- a full claude.ai login (Remote Control), and whether its server runs;
- the ports that the devices of the tailnet reach;
- the files that sbx-files serves from ~/share.

Then the public previews at Cloudflare, when previews are set up, and the
facts of this Mac: the portal, the Claude token, the preview policies.
"""
from __future__ import annotations

import re

from . import remotecontrol

# One SSH call per running sandbox.
PROBE = rf"""
s() {{ printf '\n==sbx:%s\n' "$1"; }}
s login; {remotecontrol.LOGIN_CHECK}
s rc; systemctl --user is-active {remotecontrol.UNIT} 2>/dev/null
s ports; sudo -n ss -ltnpH 2>/dev/null || ss -ltnH
s share; find ~/share -mindepth 1 -maxdepth 1 2>/dev/null | wc -l
s files; systemctl --user is-active sbx-files 2>/dev/null
"""

QUIET_PORTS = {22, 53, 2019, 5355}   # ssh, the resolver, Caddy's admin API, LLMNR
_LOOPBACK = ("127.0.0.1", "::1", "127.0.0.53", "127.0.0.54")
_WILDCARD = ("*", "0.0.0.0", "::")


def parse_ports(text: str, url_of) -> list[dict]:
    """The listening ports in `ss -ltnp` output. `url_of(port, wildcard)` is
    the port's address on the tailnet."""
    found: dict[int, dict] = {}
    for line in text.splitlines():
        cols = line.split()
        if len(cols) < 4:
            continue
        addr, _, port = cols[3].rpartition(":")
        if not port.isdigit():
            continue
        addr = addr.strip("[]").split("%")[0]
        proc = ""
        if m := re.search(r'users:\(\("([^"]+)"', line):
            proc = m.group(1)
        entry = found.setdefault(int(port), {"port": int(port), "addresses": [], "process": "", "mirrored": False})
        entry["addresses"].append(addr)
        if proc in ("caddy", "python3") and addr not in (*_LOOPBACK[:2], *_WILDCARD):
            entry["mirrored"] = True   # the port mirror's own listener on the routed address
        elif proc and not entry["process"]:
            entry["process"] = proc
    out = []
    for port, e in sorted(found.items()):
        loopback = all(a in _LOOPBACK for a in e["addresses"])
        wildcard = any(a in _WILDCARD for a in e["addresses"])
        # A loopback port goes through the mirror; a wildcard port (Docker) is
        # reachable as it is.
        e.update(system=port in QUIET_PORTS, reachable=wildcard or e["mirrored"] or loopback,
                 url=url_of(port, wildcard))
        out.append(e)
    return out


def credentials(profile: str, sidecar: bool, sidecar_claude: str, git_tokens: list[str]) -> dict:
    """Where the Claude token and the git tokens are (docs/security.md)."""
    if profile == "personal":
        return {"claude_token": "vm", "git": "ssh-agent", "git_tokens": []}
    proxied = sidecar and sidecar_claude == "proxy"
    return {"claude_token": "sidecar" if proxied else "vm",
            "git": "sidecar" if sidecar else "vm", "git_tokens": list(git_tokens)}


def sandbox_row(box, cfg, *, sidecar: bool, snapshots: int | None, probe: str | None, previews,
                rex: bool, url_of) -> dict:
    """One row of the page. `probe` is the PROBE output of a running sandbox,
    or None. `previews` is a list of published hostnames, or None when previews
    are not set up or not readable."""
    from .upgrades import sections
    row = {"name": box.hostname[4:], "hostname": box.hostname, "profile": box.profile, "status": box.status,
           "project": box.project, "sidecar": sidecar, "snapshots": snapshots, "previews": previews,
           "login": None, "rc": None, "ports": None, "share": None, "share_server": None,
           **credentials(box.profile, sidecar, cfg.sidecar_claude, box.git_tokens)}
    if probe is not None:
        got = sections(probe)
        row["login"] = remotecontrol.parse_logged_in(got.get("login", ""))
        row["rc"] = got.get("rc") or "inactive"
        row["ports"] = [p for p in parse_ports(got.get("ports", ""), url_of) if not p["system"] and p["reachable"]]
        share = got.get("share", "").strip()
        row["share"] = int(share) if share.isdigit() else None
        row["share_server"] = got.get("files") or "inactive"
    row["notes"], row["level"] = _assess(row, rex)
    return row


def _assess(row: dict, rex: bool) -> tuple[list[dict], str]:
    """The findings, each with a level, and the highest level of the row. A
    finding that a tab of the sandbox's page shows names that tab."""
    notes = []

    def note(level, text, tab=None):
        notes.append({"level": level, "text": text, "tab": tab})

    agent = row["profile"] == "agent"
    if row["login"]:
        if agent:
            note("high", "A full claude.ai login is in this agent sandbox, where the agent can read it. "
                         "It can make API keys on your organization.", "remote")
        else:
            note("medium", "A full claude.ai login is in this sandbox. It can make API keys on your organization.", "remote")
        if row["rc"] == "active":
            note("medium", "Remote Control runs: a person in your claude.ai account can run commands here.", "remote")
    if row["previews"]:
        note("medium", f"{len(row['previews'])} public preview(s) behind Cloudflare Access.")
    if agent and row["claude_token"] == "vm":
        note("medium", "The Claude token is in the VM, where the agent can read it.")
    if agent and row["git"] == "vm" and row["git_tokens"]:
        note("medium", "The git tokens are in the VM, where the agent can read them.")
    if row["share"]:
        note("low", f"sbx-files serves {row['share']} item(s) in ~/share to your tailnet.", "files")
    if row["ports"]:
        note("low", f"{len(row['ports'])} port(s) reachable from your tailnet.", "ports")
    if agent and rex:
        note("low", "Keep Remote Control off in the Rex apps that connect here; sbx cannot read that switch.")
    if row["login"] and row["snapshots"]:
        note("low", "A snapshot taken after the sign-in keeps a copy of the login.")
    order = {"high": 3, "medium": 2, "low": 1}
    level = max((n["level"] for n in notes), key=order.get, default="none")
    return notes, level
