"""The portal's JSON API: one function per route.

A read calls sbxlib directly and returns structured data. A change that takes
time, or that the CLI already does with its own checks, is a job (jobs.py):
the portal runs `sbx <command>` and the Activity page keeps its output. A
command that needs the host's root password or a browser sign-in opens in
Terminal, where the user types the answer: the portal never holds the host
password.

Nothing here returns a secret. A token's presence is read from the secret store
without its value (`security find-generic-password` without -w), a binding's
literal value is never read, and the secrets that the user types (a git
token, a Claude token, a sign-in code) go to the child's stdin only.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import threading
import time
import tomllib
from pathlib import Path

from .. import backends as backends_mod, claudetoken, cli, doctor, exposure as exposure_mod, gittoken, \
    guesttop, herdr as herdr_mod, names, previews as previews_mod, remotecontrol, rex as rex_mod, runtime, \
    secretstore, shares as shares_mod, upgrades as upgrades_mod
from .. import projects as projects_mod
from .. import templates as templates_mod
from ..config import (_ENV_MAP, DEFAULTS_ENV, REPO_ROOT, Config, ConfigError, load as load_config,
                      local_conf_path, parse_env_file, state_dir)
from ..inputs import InputError, load_bindings, preview
from ..manifest import MANIFEST_PATH, Manifest, ManifestError
from ..pve import HttpApi, Pve, PveError, Sandbox
from ..run import CommandError, Runner
from ..vm import SIDECAR_SSH_PORT, Vm, VmError, sidecar_alias
from . import gueststats
from .gueststats import GuestStats
from .jobs import Jobs


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def bad(message: str) -> HttpError:
    return HttpError(400, message)


# The errors that the CLI prints as `sbx: error:`. The portal shows them the same way.
USER_ERRORS = (ConfigError, ManifestError, InputError, names.NameError_, PveError, projects_mod.ProjectError,
               templates_mod.TemplateError)
REMOTE_ERRORS = (VmError, CommandError)

_INPUT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]{0,63}$")
_MODE_RE = re.compile(r"^[A-Za-z]{1,32}$")
_LABEL_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,39}$")   # Proxmox's rule for a snapshot name
_HOST_RE = re.compile(r"^[A-Za-z0-9.-]{1,253}$")
_USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_BOX_RE = re.compile(r"^[a-z0-9-]{1,63}$")
_BRANCH_RE = re.compile(r"^[A-Za-z0-9._/+-]{1,200}$")


class Context:
    """What each route needs: the settings, the Proxmox API, the jobs."""

    def __init__(self, jobs: Jobs, runner: Runner | None = None, api=None):
        self.jobs = jobs
        self.runner = runner or Runner()
        self._api = api                 # a test seam, as in cli.main
        self._pve: tuple[tuple, Pve] | None = None
        self.guest_stats = GuestStats()
        # The last disk scan of each sandbox, and one lock for each: a second
        # request waits for the scan that runs, and does not start another.
        self.disk_scans: dict[str, tuple[float, dict]] = {}
        self._disk_locks: dict[str, threading.Lock] = {}
        self._disk_guard = threading.Lock()

    def disk_lock(self, hostname: str) -> threading.Lock:
        with self._disk_guard:
            return self._disk_locks.setdefault(hostname, threading.Lock())

    def cfg(self) -> Config:
        return load_config()

    def _stamp(self) -> tuple:
        out = []
        for p in (state_dir() / "config.toml", local_conf_path(), DEFAULTS_ENV):
            try:
                out.append(p.stat().st_mtime_ns)
            except OSError:
                out.append(0)
        return tuple(out)

    def pve(self, cfg: Config | None = None) -> Pve:
        """One Pve for as long as the settings do not change, so the token
        command runs once and not on each request."""
        stamp = self._stamp()
        if self._pve is None or self._pve[0] != stamp:
            cfg = cfg or self.cfg()
            self._pve = (stamp, Pve(cfg, self._api or HttpApi(cfg, self.runner)))
        return self._pve[1]


# --- helpers ------------------------------------------------------------------

def _sandbox_name(raw: str) -> str:
    return names.hostname(raw)


def _box(ctx: Context, raw: str) -> Sandbox:
    hostname = _sandbox_name(raw)
    box = ctx.pve().find(hostname)
    if box is None:
        raise HttpError(404, f"no sandbox named {hostname}")
    return box


def _vm_path(box: Sandbox, tail: str = "") -> str:
    return f"/nodes/{box.node}/qemu/{box.vmid}{tail}"


def _int(body: dict, key: str, low: int, high: int) -> int | None:
    value = body.get(key)
    if value in (None, ""):
        return None
    try:
        value = int(value)
    except (TypeError, ValueError):
        raise bad(f"{key} must be a whole number") from None
    if not low <= value <= high:
        raise bad(f"{key} must be from {low} to {high}")
    return value


def _str(body: dict, key: str, pattern: re.Pattern | None = None, required: bool = False) -> str:
    value = body.get(key)
    if value in (None, ""):
        if required:
            raise bad(f"{key} is missing")
        return ""
    if not isinstance(value, str) or "\n" in value or "\x00" in value:
        raise bad(f"{key} must be one line of text")
    if pattern is not None and not pattern.match(value):
        raise bad(f"{key}: {value!r} is not valid")
    return value


def _secret(body: dict, key: str) -> str:
    value = body.get(key)
    if not isinstance(value, str) or not value.strip() or any(c.isspace() for c in value.strip()):
        raise bad(f"the {key} is empty or has whitespace in it")
    return value.strip()


def _names_list(body: dict, key: str, pattern: re.Pattern) -> list[str]:
    value = body.get(key) or []
    if not isinstance(value, list) or not all(isinstance(v, str) and pattern.match(v) for v in value):
        raise bad(f"{key} must be a list of names")
    return value


def _job(job) -> dict:
    return {"job": job.summary()}


def _https(hostname: str) -> bool:
    return (state_dir() / "certs" / hostname / "cert.pem").exists()


def _keychain_has(ctx: Context, service: str, account: str = "sbx") -> bool:
    # The keychain item's attributes, not its secret (no -w); off macOS, the file.
    return secretstore.exists(ctx.runner, service, account)


def _box_dict(cfg: Config, box: Sandbox, resource: dict | None = None, guest: dict | None = None) -> dict:
    today = dt.date.today()
    exp = box.expires
    r = resource or {}
    return {
        "name": box.hostname[len(names.PREFIX):], "hostname": box.hostname, "vmid": box.vmid, "node": box.node,
        "status": box.status, "profile": box.profile, "template": box.template, "project": box.project,
        "expires": exp.isoformat() if exp else None, "expired": bool(exp and exp < today),
        "fqdn": cfg.fqdn(box.hostname), "https": _https(box.hostname), "tags": list(box.tags),
        "cpu": r.get("cpu"), "maxcpu": r.get("maxcpu"), "mem": r.get("mem"), "maxmem": r.get("maxmem"),
        "disk": r.get("disk"), "maxdisk": r.get("maxdisk"), "uptime": r.get("uptime"),
        "netin": r.get("netin"), "netout": r.get("netout"), "lock": r.get("lock"),
        # The guest's own figures (gueststats.py): Proxmox's "mem" counts the cache
        # as used, and Proxmox does not know how full the disk is.
        "mem_guest": (guest or {}).get("mem") if box.status == "running" else None,
        "disk_guest": (guest or {}).get("disk") if box.status == "running" else None,
    }


def _guest_stats(ctx: Context, cfg: Config, boxes: list[Sandbox]) -> dict[str, dict]:
    running = [b.hostname for b in boxes if b.status == "running"]
    return ctx.guest_stats.figures(cfg, ctx.runner, running) if running else {}


def _sandbox_rows(ctx: Context, cfg: Config, guest: bool = False) -> tuple[list[dict], list[dict]]:
    """(the sandboxes, the raw resources) from one API call. With `guest`,
    each running sandbox gets its own memory figures too (the memory bars)."""
    pve = ctx.pve(cfg)
    resources = pve.resources()
    by_id = {int(r["vmid"]): r for r in resources if "vmid" in r}
    boxes = pve.sandboxes(resources)
    figures = _guest_stats(ctx, cfg, boxes) if guest else {}
    return [_box_dict(cfg, b, by_id.get(b.vmid), figures.get(b.hostname)) for b in boxes], resources


def _claude_status(ctx: Context) -> dict:
    stored = _keychain_has(ctx, claudetoken.SERVICE, claudetoken.ACCOUNT)
    end = claudetoken.expires()
    return {"stored": stored, "expires": end.isoformat() if end else None,
            "warning": claudetoken.expiry_warning() if stored else None}


def _template_states(cfg: Config, built: dict, boxes: list[dict]) -> tuple[list[dict], str | None]:
    try:
        defs = cli._definitions()
        defs_error = None
    except ConfigError as exc:
        defs, defs_error = {}, str(exc)
    rows = []
    for name in sorted(set(defs) | set(built)):
        defn, versions = defs.get(name), built.get(name, [])
        rows.append({
            "name": name, "default": name == cfg.default_template,
            "source": None if defn is None else ("local" if defn.local else "shared"),
            "state": cli._state(defn, versions),
            "description": defn.description if defn else "",
            "components": list(defn.components) if defn else [],
            "versions": [{"vmid": v.vmid, "vm_name": v.vm_name, "node": v.node, "fingerprint": v.fingerprint}
                         for v in versions],
            "sandboxes": [b["name"] for b in boxes if b["template"] == name],
        })
    return rows, defs_error


# --- overview -----------------------------------------------------------------

def overview(ctx: Context, req) -> dict:
    out: dict = {"errors": {}}
    try:
        cfg = ctx.cfg()
    except ConfigError as exc:
        return {"config_error": str(exc), "checks": [], "claude": _claude_status(ctx),
                "jobs": [j.summary() for j in ctx.jobs.all()[:8]], "errors": {}}
    out["config"] = {"pve_api": cfg.pve_api, "domain": cfg.domain, "default_profile": cfg.default_profile,
                     "default_template": cfg.default_template, "agent_ttl_days": cfg.agent_ttl_days,
                     "cores": cfg.cores, "memory_mb": cfg.memory_mb, "gpu_mapping": cfg.gpu_mapping,
                     "backends": cfg.backends}
    out["checks"] = [dataclasses.asdict(c) for c in doctor.mac_checks(cfg, ctx.runner)]
    boxes, built = [], {}
    try:
        pve = ctx.pve(cfg)
        version = pve.api("GET", "/version") or {}
        out["pve_version"] = version.get("version")
        boxes, resources = _sandbox_rows(ctx, cfg, guest=True)
        built = pve.templates(resources)
    except Exception as exc:  # noqa: BLE001 - the page shows any failure to reach the host
        out["errors"]["pve"] = str(exc)
    out["sandboxes"] = boxes
    out["templates"], defs_error = _template_states(cfg, built, boxes)
    if defs_error:
        out["errors"]["templates"] = defs_error
    out["claude"] = _claude_status(ctx)
    out["projects"] = len(projects_mod.load())
    out["jobs"] = [j.summary() for j in ctx.jobs.all()[:8]]
    out["herdr"] = herdr_mod.available()
    out["rex"] = rex_mod.available()
    return out


# --- sandboxes ----------------------------------------------------------------

def sandboxes(ctx: Context, req) -> dict:
    cfg = ctx.cfg()
    rows, _ = _sandbox_rows(ctx, cfg, guest=True)
    return {"sandboxes": rows, "domain": cfg.domain}


def sandbox(ctx: Context, req, name: str) -> dict:
    cfg = ctx.cfg()
    pve = ctx.pve(cfg)
    resources = pve.resources()
    box = next((b for b in pve.sandboxes(resources) if b.hostname == _sandbox_name(name)), None)
    if box is None:
        raise HttpError(404, f"no sandbox named {names.hostname(name)}")
    resource = next((r for r in resources if int(r.get("vmid", -1)) == box.vmid), {})
    guest = _guest_stats(ctx, cfg, [box]).get(box.hostname)
    out = {"sandbox": _box_dict(cfg, box, resource, guest), "errors": {}}

    def attempt(key, fn):
        try:
            out[key] = fn()
        except PveError as exc:
            out[key] = None
            out["errors"][key] = str(exc)

    attempt("current", lambda: pve.api("GET", _vm_path(box, "/status/current")))
    attempt("config", lambda: pve.api("GET", _vm_path(box, "/config")))
    attempt("snapshots", lambda: [s for s in pve.api("GET", _vm_path(box, "/snapshot")) or []
                                  if s.get("name") != "current"])
    timeframe = req.query.get("timeframe", "hour")
    if timeframe not in ("hour", "day", "week"):
        raise bad("timeframe must be hour, day or week")
    keys = ("time", "cpu", "maxcpu", "mem", "maxmem", "netin", "netout", "diskread", "diskwrite")
    attempt("rrd", lambda: [{k: p.get(k) for k in keys}
                            for p in pve.api("GET", _vm_path(box, "/rrddata"),
                                             {"timeframe": timeframe, "cf": "AVERAGE"}) or []])
    out["address"] = pve.guest_ipv4(box.node, box.vmid) if box.status == "running" else None
    out["remote_control_allowed"] = box.profile == remotecontrol.ALLOWED_PROFILE
    out["gpu_mapping"] = cfg.gpu_mapping
    out["herdr"] = herdr_mod.available()
    out["rex"] = rex_mod.available()
    out["running_job"] = next((j.summary() for j in ctx.jobs.running() if j.target == f"sandbox:{box.hostname}"), None)
    return out


def sandbox_tasks(ctx: Context, req, name: str) -> dict:
    box = _box(ctx, name)
    try:
        tasks = ctx.pve().api("GET", f"/nodes/{box.node}/tasks", {"vmid": box.vmid, "limit": 30}) or []
    except PveError as exc:
        return {"tasks": [], "error": str(exc)}
    return {"tasks": tasks}


def task_log(ctx: Context, req, node: str, upid: str) -> dict:
    if not re.match(r"^[A-Za-z0-9-]+$", node) or not upid.startswith("UPID:"):
        raise bad("not a task")
    import urllib.parse
    lines = ctx.pve().api("GET", f"/nodes/{node}/tasks/{urllib.parse.quote(upid, safe='')}/log",
                          {"limit": 1000}) or []
    return {"lines": [l.get("t", "") for l in lines]}


def _vm(ctx: Context, box: Sandbox) -> Vm:
    return Vm(ctx.cfg(), ctx.runner, box.hostname)


def _ssh(ctx: Context, box: Sandbox, command: str, timeout_hint: str = "") -> str:
    if box.status != "running":
        raise HttpError(409, f"{box.hostname} is {box.status}; start it first")
    done = _vm(ctx, box).run(command, check=False)
    if done.code == 255:
        raise HttpError(502, f"{box.hostname} does not answer on SSH: {done.stderr.strip()[-300:]}")
    return done.stdout


# Each port the sandbox listens on. sudo -n: the dev user has sudo with no
# password, and the process names of other users need it.
_PORTS = "sudo -n ss -ltnpH 2>/dev/null || ss -ltnH"


def _url_of(cfg: Config, hostname: str):
    """A port's address on the tailnet. A loopback port goes through the
    mirror, with TLS when the sandbox has a certificate; a wildcard port
    (Docker) is reachable as it is."""
    https = _https(hostname)
    return lambda port, wildcard: f"{'https' if https and not wildcard else 'http'}://{cfg.fqdn(hostname)}:{port}"


def ports(ctx: Context, req, name: str) -> dict:
    box = _box(ctx, name)
    return {"ports": exposure_mod.parse_ports(_ssh(ctx, box, _PORTS), _url_of(ctx.cfg(), box.hostname))}


_SECTIONS = r"""
s() { printf '\n==sbx:%s\n' "$1"; }
s template; cat /etc/sbx/template 2>/dev/null
s uptime; uptime
s os; . /etc/os-release 2>/dev/null && echo "$PRETTY_NAME"; uname -r
s disk; df -h / | tail -n 1
s memory; free -m | sed -n 2p
s load; cat /proc/loadavg
s claude; test -f ~/.config/sbx/claude.env && echo signed-in || echo none
s repos; for d in ~/code/*/; do [ -d "$d/.git" ] || continue; (cd "$d" && printf '%s\t%s\t%s\t%s\n' "$(basename "$d")" "$(git rev-parse --abbrev-ref HEAD 2>/dev/null)" "$(git status --porcelain 2>/dev/null | wc -l | tr -d ' ')" "$(git log -1 --format='%h %s' 2>/dev/null)"); done
s docker; docker ps -a --format '{{.Names}}\t{{.Image}}\t{{.Status}}' 2>/dev/null
s services; systemctl --failed --no-legend --plain 2>/dev/null | head -n 20
s recipe; tail -n 1 ~/.local/state/sbx/recipe.log 2>/dev/null
"""


def system(ctx: Context, req, name: str) -> dict:
    box = _box(ctx, name)
    text = _ssh(ctx, box, _SECTIONS)
    sections: dict[str, str] = {}
    current = None
    for line in text.splitlines():
        if line.startswith("==sbx:"):
            current = line[6:].strip()
            sections[current] = ""
        elif current:
            sections[current] += line + "\n"
    repos = []
    for line in sections.get("repos", "").splitlines():
        cols = line.split("\t")
        if len(cols) == 4:
            repos.append({"name": cols[0], "branch": cols[1], "changed": int(cols[2] or 0), "last": cols[3]})
    containers = [dict(zip(("name", "image", "status"), l.split("\t"))) for l in sections.get("docker", "").splitlines()
                  if l.count("\t") == 2]
    return {"sections": {k: v.strip() for k, v in sections.items()}, "repos": repos, "containers": containers}


# guesttop.py goes to the sandbox on stdin, and runs as root when sudo lets it
# (root reads the PSS of every process), else as the user. sudo exits 1 when it
# needs a password, and the shell 127 when there is no sudo. Any other exit
# (the portal closed the stream) ends the command.
_GUESTTOP_MEMORY = ('S=$(cat); sudo -n python3 -c "$S" mem 2 300 2>/dev/null; '
                    'case $? in 1|127) exec python3 -c "$S" mem 2 300;; esac')
_TOP = 10


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _text(value, size: int) -> str:
    return value[:size] if isinstance(value, str) else ""


def _memory_reply(line: str) -> dict | None:
    """One line of `guesttop.py mem`, with each value checked (an agent can
    change what its sandbox prints), or None."""
    try:
        raw = json.loads(line)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    items = []
    for item in raw.get("items") if isinstance(raw.get("items"), list) else []:
        if not isinstance(item, dict) or _count(item.get("bytes")) is None:
            continue
        items.append({"kind": "container" if item.get("kind") == "container" else "program",
                      "name": _text(item.get("name"), 80) or "?", "detail": _text(item.get("detail"), 200),
                      "bytes": item["bytes"], "count": _count(item.get("count")) or 1,
                      "estimated": item.get("estimated") is True})
    items = items[:_TOP]
    pressure = None
    if isinstance(raw.get("pressure"), dict):
        pressure = {}
        for kind in ("some", "full"):
            values = raw["pressure"].get(kind)
            if isinstance(values, dict):
                pressure[kind] = {k: float(v) for k, v in values.items()
                                  if k in ("avg10", "avg60") and isinstance(v, (int, float))
                                  and not isinstance(v, bool) and 0 <= v <= 100}
    rest = raw.get("rest") if isinstance(raw.get("rest"), dict) else {}
    out = {k: _count(raw.get(k)) for k in ("total", "available", "free", "cache", "shmem", "swap_total", "swap_free")}
    out.update(items=items, pressure=pressure or None, pss=raw.get("pss") is True,
               rest={"groups": _count(rest.get("groups")) or 0, "bytes": _count(rest.get("bytes")) or 0})
    return out


class Stream:
    """A reply that the server sends as server-sent events: one event for each
    item of `events`, a dict. The server calls close() when the page goes away."""

    def __init__(self, events, close):
        self.events, self.close = events, close


# The CPU needs no root: /proc/<pid>/stat is readable by every user.
_GUESTTOP_CPU = 'S=$(cat); exec python3 -c "$S" cpu 1 300'


def _share(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value <= 1 else None


def _cpu_reply(line: str) -> dict | None:
    """One line of `guesttop.py cpu`, with each value checked, or None."""
    try:
        raw = json.loads(line)
    except ValueError:
        return None
    if not isinstance(raw, dict):
        return None
    items = []
    for item in raw.get("items") if isinstance(raw.get("items"), list) else []:
        if not isinstance(item, dict) or _share(item.get("share")) is None:
            continue
        items.append({"kind": "container" if item.get("kind") == "container" else "program",
                      "name": _text(item.get("name"), 80) or "?", "detail": _text(item.get("detail"), 200),
                      "share": float(item["share"]), "count": _count(item.get("count")) or 1})
    split = raw.get("split") if isinstance(raw.get("split"), dict) else {}
    load = raw.get("load")
    load = [float(x) for x in load[:3]] if isinstance(load, list) and all(
        isinstance(x, (int, float)) and not isinstance(x, bool) and 0 <= x < 1e6 for x in load[:3]) else None
    rest = raw.get("rest") if isinstance(raw.get("rest"), dict) else {}
    pressure = None
    if isinstance(raw.get("pressure"), dict):
        pressure = {kind: {k: float(v) for k, v in values.items()
                           if k in ("avg10", "avg60") and isinstance(v, (int, float)) and not isinstance(v, bool)
                           and 0 <= v <= 100}
                    for kind, values in raw["pressure"].items() if kind in ("some", "full") and isinstance(values, dict)}
    return {"ncpu": _count(raw.get("ncpu")), "items": items[:_TOP],
            "split": {k: _share(split.get(k)) for k in ("user", "system", "iowait", "steal", "idle")},
            "load": load, "pressure": pressure or None,
            "rest": {"groups": _count(rest.get("groups")) or 0, "share": _share(rest.get("share")) or 0.0}}


def _guest_argv(ctx: Context, name: str, command: str) -> tuple[Sandbox, list[str]]:
    """The ssh command for `command` in a running sandbox, on the shared
    connection of the bars (gueststats.py)."""
    box = _box(ctx, name)
    if box.status != "running":
        raise HttpError(409, f"{box.hostname} is {box.status}; start it first")
    argv = _vm(ctx, box).ssh_argv()
    return box, argv[:-1] + gueststats.mux_options() + argv[-1:] + ["--", command]


def _guesttop_stream(ctx: Context, name: str, command: str, check, what: str) -> Stream:
    """guesttop.py in the sandbox, one checked reading for each line it prints,
    while the page listens."""
    box, argv = _guest_argv(ctx, name, command)
    lines = ctx.runner.lines(argv, input=Path(guesttop.__file__).read_bytes())

    def events():
        sent = False
        for line in lines:
            reply = check(line)
            if reply is not None:
                sent = True
                yield reply
        yield {"end": True} if sent else {"error": f"{box.hostname} did not report its {what} (python3 failed in it)"}

    return Stream(events(), lines.close)


def cpu(ctx: Context, req, name: str) -> Stream:
    """The top CPU users, once a second, for five minutes at most."""
    return _guesttop_stream(ctx, name, _GUESTTOP_CPU, _cpu_reply, "CPU")


# The disk: root reads every folder. The scan is one reading, not a stream: it
# reads the whole disk, and the disk changes slowly.
_GUESTTOP_DISK = ('S=$(cat); sudo -n python3 -c "$S" disk 2>/dev/null; '
                  'case $? in 1|127) exec python3 -c "$S" disk;; esac')
DISK_KEEP = 300.0     # seconds: a scan younger than this is shown again
DISK_FRESH = 10.0     # seconds: "measure again" reuses a scan younger than this
DISK_TIMEOUT = 240.0


def _disk_reply(text: str) -> dict:
    """The JSON line of `guesttop.py disk`, with each value checked."""
    line = next((l for l in reversed(text.splitlines()) if l.startswith("{")), "")
    try:
        raw = json.loads(line) if line else None
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        raise HttpError(502, "the sandbox did not report its disk (python3 failed in it)")
    if raw.get("error"):
        raise HttpError(502, _text(raw["error"], 300))
    items = []
    for item in raw.get("items") if isinstance(raw.get("items"), list) else []:
        if isinstance(item, dict) and _count(item.get("bytes")) is not None:
            items.append({"kind": item.get("kind") if item.get("kind") in ("dir", "file", "files") else "dir",
                          "path": _text(item.get("path"), 300) or "?", "bytes": item["bytes"]})
    docker = None
    if isinstance(raw.get("docker"), list):
        docker = [{"type": _text(d.get("type"), 40), "count": _count(d.get("count")) or 0,
                   "active": _count(d.get("active")) or 0, "bytes": _count(d.get("bytes")),
                   "reclaimable": _count(d.get("reclaimable"))}
                  for d in raw["docker"][:8] if isinstance(d, dict)]
    rest = raw.get("rest") if isinstance(raw.get("rest"), dict) else {}
    seconds = raw.get("seconds")
    out = {k: _count(raw.get(k)) for k in ("total", "used", "avail", "scanned")}
    out.update(items=items[:_TOP], docker=docker or None, complete=raw.get("complete") is True,
               rest={"count": _count(rest.get("count")) or 0, "bytes": _count(rest.get("bytes")) or 0},
               seconds=float(seconds) if isinstance(seconds, (int, float)) and not isinstance(seconds, bool) else None)
    return out


def disk(ctx: Context, req, name: str) -> dict:
    """The biggest folders and files of the root file system, and Docker's
    figures. The portal keeps a scan for five minutes; ?fresh=1 scans again."""
    box, argv = _guest_argv(ctx, name, _GUESTTOP_DISK)
    keep = DISK_FRESH if req.query.get("fresh") == "1" else DISK_KEEP
    with ctx.disk_lock(box.hostname):
        at, reply = ctx.disk_scans.get(box.hostname, (0.0, None))
        if reply is None or time.time() - at > keep:
            try:
                done = ctx.runner.run(argv, input=Path(guesttop.__file__).read_bytes(), check=False,
                                      timeout=DISK_TIMEOUT)
            except CommandError:
                raise HttpError(504, f"the scan of the disk of {box.hostname} took too long") from None
            reply, at = _disk_reply(done.stdout), time.time()
            ctx.disk_scans[box.hostname] = (at, reply)
    return dict(reply, measured=at)


def memory(ctx: Context, req, name: str) -> Stream:
    """The top memory users, each two seconds, for five minutes at most."""
    return _guesttop_stream(ctx, name, _GUESTTOP_MEMORY, _memory_reply, "memory")


# The logs that the Logs tab offers. A fixed list: the request names one, and
# never a command or a path.
LOGS = {
    "recipe": ("The recipe", "tail -n {n} ~/.local/state/sbx/recipe.log 2>&1"),
    "remote-control": ("Remote Control", "tail -n {n} ~/.local/state/sbx/remote-control.log 2>&1"),
    "cloud-init": ("cloud-init", "sudo -n tail -n {n} /var/log/cloud-init-output.log 2>&1"),
    "system": ("System journal", "sudo -n journalctl -n {n} --no-pager -o short-iso 2>&1"),
    "mirror": ("Port mirror", "sudo -n journalctl -u sbx-mirror -n {n} --no-pager -o short-iso 2>&1"),
    "caddy": ("Caddy", "sudo -n journalctl -u caddy -n {n} --no-pager -o short-iso 2>&1"),
    "docker": ("Docker", "sudo -n journalctl -u docker -n {n} --no-pager -o short-iso 2>&1"),
    "auth": ("Logins", "sudo -n journalctl _COMM=sshd -n {n} --no-pager -o short-iso 2>&1"),
}
_ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\r")


def log_names(ctx: Context, req) -> dict:
    return {"logs": [{"id": k, "title": v[0]} for k, v in LOGS.items()]}


def log(ctx: Context, req, name: str, which: str) -> dict:
    if which not in LOGS:
        raise HttpError(404, f"no log {which!r}")
    box = _box(ctx, name)
    try:
        n = max(10, min(5000, int(req.query.get("lines", "300"))))
    except ValueError:
        raise bad("lines must be a number") from None
    text = _ssh(ctx, box, LOGS[which][1].format(n=n))
    return {"title": LOGS[which][0], "text": _ANSI.sub("", text)}


POWER = {"start": "Start", "shutdown": "Shut down", "stop": "Stop", "reboot": "Reboot"}


def power(ctx: Context, req, name: str) -> dict:
    action = req.body.get("action")
    if action not in POWER:
        raise bad(f"action must be one of {', '.join(POWER)}")
    box = _box(ctx, name)
    pve = ctx.pve()

    def work(log):
        log(f"{POWER[action]} {box.hostname} (VM {box.vmid})")
        # shutdown asks the guest; stop pulls the power. Both wait for the task.
        pve._wait(box.node, pve.api("POST", _vm_path(box, f"/status/{action}")))
        log("done")

    return _job(ctx.jobs.run_fn(work, f"{POWER[action]} {box.hostname}", f"proxmox: {action} VM {box.vmid}",
                                f"sandbox:{box.hostname}"))


def snapshot_take(ctx: Context, req, name: str) -> dict:
    box = _box(ctx, name)
    label = _str(req.body, "label", _LABEL_RE) or "clean"
    return _job(ctx.jobs.run_sbx(["snap", box.hostname[4:], label], f"Snapshot {box.hostname} as {label}",
                                 f"sandbox:{box.hostname}"))


def snapshot_rollback(ctx: Context, req, name: str, label: str) -> dict:
    box = _box(ctx, name)
    if not _LABEL_RE.match(label):
        raise bad("not a snapshot name")
    return _job(ctx.jobs.run_sbx(["rollback", box.hostname[4:], label], f"Roll back {box.hostname} to {label}",
                                 f"sandbox:{box.hostname}"))


def snapshot_delete(ctx: Context, req, name: str, label: str) -> dict:
    box = _box(ctx, name)
    if not _LABEL_RE.match(label):
        raise bad("not a snapshot name")
    pve = ctx.pve()

    def work(log):
        log(f"deleting snapshot {label} of {box.hostname}")
        pve._wait(box.node, pve.api("DELETE", _vm_path(box, f"/snapshot/{label}")))
        log("done")

    return _job(ctx.jobs.run_fn(work, f"Delete snapshot {label} of {box.hostname}",
                                f"proxmox: delete snapshot {label} of VM {box.vmid}", f"sandbox:{box.hostname}"))


def expiry(ctx: Context, req, name: str) -> dict:
    """A new expiry date, in the sbx-exp- tag, or none."""
    box = _box(ctx, name)
    body = req.body
    if body.get("never"):
        when = None
    elif body.get("days") not in (None, ""):
        when = dt.date.today() + dt.timedelta(days=_int(body, "days", 0, 3650) or 0)
    else:
        try:
            when = dt.date.fromisoformat(_str(body, "date", required=True))
        except ValueError:
            raise bad("date must be YYYY-MM-DD") from None
    tags = [t for t in box.tags if not t.startswith("sbx-exp-")] + ([f"sbx-exp-{when:%Y%m%d}"] if when else [])
    ctx.pve().api("PUT", _vm_path(box), {"tags": ";".join(tags)})
    text = f"expires {when}" if when else "never expires"
    ctx.jobs.record(f"{box.hostname} {text}", f"proxmox: tags of VM {box.vmid}", f"sandbox:{box.hostname}")
    return {"expires": when.isoformat() if when else None}


def destroy(ctx: Context, req, name: str) -> dict:
    box = _box(ctx, name)
    return _job(ctx.jobs.run_sbx(["rm", box.hostname[4:], "-y"], f"Destroy {box.hostname}", f"sandbox:{box.hostname}"))


def herdr_add(ctx: Context, req, name: str) -> dict:
    return _backend_job(ctx, req, name, "herdr")


def rex_add(ctx: Context, req, name: str) -> dict:
    return _backend_job(ctx, req, name, "rex")


def _backend_job(ctx: Context, req, name: str, backend: str) -> dict:
    """`sbx herdr|rex <name>`, or with {"off": true} its --off: in or out of one app."""
    box = _box(ctx, name)
    off = bool(req.body.get("off"))
    if backend == "rex":
        # sbx adds no Rex host; the job checks the sandbox and prints the address (sbxlib/rex.py).
        title = f"Take {box.hostname} out of Rex" if off else f"Get {box.hostname} ready for Rex"
    else:
        title = f"{'Take' if off else 'Add'} {box.hostname} {'out of' if off else 'to'} herdr"
    return _job(ctx.jobs.run_sbx([backend, box.hostname[4:]] + (["--off"] if off else []), title,
                                 f"sandbox:{box.hostname}"))


def layout(ctx: Context, req, name: str) -> dict:
    box = _box(ctx, name)
    args = ["layout", box.hostname[4:]] + (["--replace"] if req.body.get("replace") else []) \
        + (["--no-run"] if req.body.get("no_run") else [])
    return _job(ctx.jobs.run_sbx(args, f"Build the panes of {box.hostname}", f"sandbox:{box.hostname}"))


def gpu(ctx: Context, req, name: str) -> dict:
    action = req.body.get("action")
    if action not in ("attach", "detach"):
        raise bad("action must be attach or detach")
    box = _box(ctx, name)
    return _job(ctx.jobs.run_sbx(["gpu", action, box.hostname[4:]], f"GPU {action}: {box.hostname}",
                                 f"sandbox:{box.hostname}"))


def gpu_status(ctx: Context, req) -> dict:
    cfg = ctx.cfg()
    if not cfg.gpu_mapping:
        return {"mapping": "", "holder": None}
    holder = ctx.pve(cfg).gpu_holder()
    return {"mapping": cfg.gpu_mapping, "holder": {"vmid": holder[0], "name": holder[1]} if holder else None}


def new_sandbox(ctx: Context, req) -> dict:
    """`sbx new`, with each field checked here first, so a typing mistake
    fails in the form and not in the Activity log."""
    b = req.body
    hostname = _sandbox_name(_str(b, "name", required=True))
    args = ["new", hostname[4:]]
    profile = _str(b, "profile")
    if profile:
        if profile not in ("agent", "personal"):
            raise bad("profile must be agent or personal")
        args.append(f"--profile={profile}")
    if tpl := _str(b, "template", templates_mod.NAME_RE):
        args.append(f"--template={tpl}")
    if project := _str(b, "project"):
        # --opt=value: a value that starts with "-" stays a value.
        args.append(f"--project={project}")
        if branch := _str(b, "branch", _BRANCH_RE):
            args.append(f"--branch={branch}")
        if source := _str(b, "from"):
            args.append(f"--from={source}")
        args += [f"--with={n}" for n in _names_list(b, "with", _INPUT_RE)]
        args += [f"--without={n}" for n in _names_list(b, "without", _INPUT_RE)]
    for key, low, high, flag in (("cores", 1, 256, "--cores"), ("memory", 256, 4194304, "--memory"),
                                 ("disk", 1, 65536, "--disk"), ("ttl", 0, 3650, "--ttl")):
        value = _int(b, key, low, high)
        if value is not None:
            args.append(f"{flag}={value}")
    if "backends" in b:
        # The apps this sandbox joins, said in full: a list of names, [] for none.
        chosen = b["backends"]
        if not isinstance(chosen, list) or not all(isinstance(n, str) for n in chosen):
            raise bad("backends must be a list of names")
        try:
            chosen = backends_mod.parse(chosen) if chosen else []
        except ValueError as exc:
            raise bad(str(exc)) from None
        args.append(f"--backend={','.join(chosen) or 'none'}")
    for key in ("gpu", "no_herdr", "no_claude", "no_remote_control"):
        if b.get(key):
            args.append("--" + key.replace("_", "-"))
    if mode := _str(b, "remote_control_mode", _MODE_RE):
        args.append(f"--remote-control-mode={mode}")
    return _job(ctx.jobs.run_sbx(args, f"New sandbox {hostname}", f"sandbox:{hostname}"))


def gc(ctx: Context, req) -> dict:
    return _job(ctx.jobs.run_sbx(["gc", "-y"], "Destroy the expired sandboxes", "gc"))


# --- Remote Control -----------------------------------------------------------

def _rc(ctx: Context, name: str) -> tuple[Sandbox, Vm, str, str]:
    box = _box(ctx, name)
    remotecontrol.check_profile(box.profile, box.hostname)
    project = cli.Project(box.project, "", None, None, None) if box.project else None
    directory = cli._rc_directory(project)
    label = box.hostname + (f" · {box.project}" if box.project else "")
    return box, _vm(ctx, box), directory, label


def rc_status(ctx: Context, req, name: str) -> dict:
    box, vm, _, _ = _rc(ctx, name)
    risks = remotecontrol.risks(box.profile)
    if box.status != "running":
        return {"status": box.status, "signed_in": None, "mode": ctx.cfg().remote_control_mode, "risks": risks}
    return {"status": remotecontrol.status(vm), "signed_in": remotecontrol.logged_in(vm),
            "mode": ctx.cfg().remote_control_mode, "risks": risks}


def rc_action(ctx: Context, req, name: str) -> dict:
    box, vm, directory, label = _rc(ctx, name)
    action = req.body.get("action")
    target = f"sandbox:{box.hostname}"
    # The page shows the risks and asks for the sandbox's name first, as the
    # CLI does; the API refuses a start without that answer.
    if action in ("login", "enable") and req.body.get("confirmed") is not True:
        raise bad("Remote Control starts only after you confirm its risks")
    if action == "login":
        # Step one of the sign-in: the URL to open. The code comes back in step two.
        if remotecontrol.logged_in(vm):
            return {"signed_in": True}
        return {"url": remotecontrol.start_login(vm, directory)}
    if action == "code":
        code = _secret(req.body, "code")
        mode = _str(req.body, "mode", _MODE_RE) or ctx.cfg().remote_control_mode or "acceptEdits"

        def finish(log):
            log("typing the code into the waiting sign-in")
            remotecontrol.finish_login(vm, code)
            log(f"{box.hostname} is signed in to claude.ai; starting the server")
            log(f"Remote Control server: {remotecontrol.enable(vm, directory, label, mode)}")

        return _job(ctx.jobs.run_fn(finish, f"Sign {box.hostname} in to Remote Control",
                                    "remote control: sign-in", target))
    if action == "enable":
        mode = _str(req.body, "mode", _MODE_RE) or ctx.cfg().remote_control_mode or "acceptEdits"
        return _job(ctx.jobs.run_fn(lambda log: log(f"Remote Control server: {remotecontrol.enable(vm, directory, label, mode)}"),
                                    f"Start Remote Control in {box.hostname}", f"remote control: start ({mode})", target))
    if action == "off":
        def off(log):
            if not remotecontrol.disable(vm):
                raise VmError("sbx could not confirm that the claude.ai login left the sandbox; try again")
            log("the server stopped, and the sandbox is signed out of claude.ai")
            log("A snapshot taken after the sign-in still has a copy: revoke the login at claude.ai "
                "(Settings, then the sessions)")

        return _job(ctx.jobs.run_fn(off, f"Stop Remote Control in {box.hostname} and sign it out",
                                    "remote control: off", target))
    raise bad("action must be login, code, enable or off")


# --- upgrades and exposure ----------------------------------------------------

def _each_running(boxes: list[Sandbox], fn, workers: int = 8) -> dict[str, tuple]:
    """fn(box) for each running sandbox, side by side: {hostname: (result, error)}."""
    from concurrent.futures import ThreadPoolExecutor
    running = [b for b in boxes if b.status == "running"]

    def one(b):
        try:
            return b.hostname, fn(b), None
        except (VmError, CommandError, HttpError) as exc:
            return b.hostname, None, str(exc)

    if not running:
        return {}
    with ThreadPoolExecutor(max_workers=min(workers, len(running))) as pool:
        return {host: (result, err) for host, result, err in pool.map(one, running)}


def _probe(ctx: Context, box: Sandbox, script: str) -> str:
    done = _vm(ctx, box).run(script, check=False)
    if done.code == 255:
        raise VmError(f"{box.hostname} does not answer on SSH")
    return done.stdout


def _mac_versions(ctx: Context, up: upgrades_mod.Upstream) -> dict:
    out: dict = {"herdr": None, "sbx": None}
    if herdr_mod.available():
        done = ctx.runner.run(["herdr", "--version"], check=False)
        m = re.search(r"(\d+\.\d+\.\d+)", done.stdout or "")
        latest, err = up.get("github:herdrdev/herdr")
        latest = latest.removeprefix("v") if latest else None
        version = m.group(1) if m else None
        out["herdr"] = {"version": version, "latest": latest, "error": err,
                        "status": upgrades_mod.compare(version, latest) if version and latest else "unknown"}
    # This checkout against its upstream branch, as the last `git fetch` saw it.
    done = ctx.runner.run(["git", "-C", str(REPO_ROOT), "rev-list", "--left-right", "--count", "HEAD...@{upstream}"],
                          check=False)
    counts = (done.stdout or "").split()
    if len(counts) == 2 and all(c.isdigit() for c in counts):
        try:
            fetched = (REPO_ROOT / ".git" / "FETCH_HEAD").stat().st_mtime
        except OSError:
            fetched = None
        out["sbx"] = {"ahead": int(counts[0]), "behind": int(counts[1]), "fetched": fetched}
    return out


def upgrades(ctx: Context, req) -> dict:
    cfg = ctx.cfg()
    up = upgrades_mod.Upstream(state_dir() / "portal" / "upgrades.json", refresh=req.query.get("refresh") == "1")
    out: dict = {"errors": {}}
    try:
        defs = cli._definitions()
    except ConfigError as exc:
        defs = {}
        out["errors"]["templates"] = str(exc)
    boxes, built, sidecars = [], {}, {}
    try:
        pve = ctx.pve(cfg)
        resources = pve.resources()
        boxes, built, sidecars = pve.sandboxes(resources), pve.templates(resources), pve.sidecars()
    except PveError as exc:
        out["errors"]["pve"] = str(exc)
    out["templates"], _ = _template_states(cfg, built, [_box_dict(cfg, b) for b in boxes])
    out["pins"] = upgrades_mod.pins(defs, up)
    # Each source once, before the sandboxes ask side by side.
    for _, source in upgrades_mod.TOOLS.values():
        if source:
            up.get(source)
    fps = upgrades_mod.fingerprints(defs)

    def check(box: Sandbox) -> dict:
        facts, tools = upgrades_mod.sandbox_tools(_probe(ctx, box, upgrades_mod.PROBE), up)
        vm = _vm(ctx, box)
        report = runtime.apply(vm, cfg, box.hostname, box.profile, check=True)
        stale = list(report.changed)
        if box.hostname in sidecars:
            sc = Vm(cfg, ctx.runner, box.hostname, port=SIDECAR_SSH_PORT, alias=sidecar_alias(cfg, box.hostname))
            if runtime.apply_sidecar(sc, check=True):
                stale.append("sidecar")
        return {"build": upgrades_mod.build_state(facts, fps), "built_from": facts.get("SBX_TEMPLATE_NAME"),
                "tools": tools, "runtime": stale, "kept": list(report.kept)}

    checked = _each_running(boxes, check)
    out["sandboxes"] = []
    for box in boxes:
        result, err = checked.get(box.hostname, (None, None))
        out["sandboxes"].append({"name": box.hostname[4:], "status": box.status, "template": box.template,
                                 "error": err, **(result or {})})
    out["mac"] = _mac_versions(ctx, up)
    up.save()
    out["checked_at"] = up.checked_at
    return out


def exposure(ctx: Context, req) -> dict:
    cfg = ctx.cfg()
    out: dict = {"errors": {}}
    boxes, sidecars = [], {}
    pve = None
    try:
        pve = ctx.pve(cfg)
        boxes, sidecars = pve.sandboxes(), pve.sidecars()
    except PveError as exc:
        out["errors"]["pve"] = str(exc)
    # The previews, when they are set up: each sandbox with a sidecar publishes
    # its list, which may be empty.
    set_up = _previews_set_up(cfg)
    published: dict[str, list] = {}
    if set_up:
        try:
            for item in _published(ctx, cfg):
                published.setdefault(item["sandbox"], []).append(
                    {"url": item["url"], "port": item["port"], "policy": ", ".join(item["policies"])})
            for box in boxes:
                if box.hostname in sidecars:
                    published.setdefault(box.hostname, [])
        except (previews_mod.PreviewError, ConfigError, CommandError) as exc:
            out["errors"]["previews"] = str(exc)
            published = {}
    snapshots: dict[str, int | None] = {}
    for box in boxes:
        try:
            snapshots[box.hostname] = len([s for s in pve.api("GET", _vm_path(box, "/snapshot")) or []
                                           if s.get("name") != "current"])
        except PveError:
            snapshots[box.hostname] = None
    probes = _each_running(boxes, lambda b: _probe(ctx, b, exposure_mod.PROBE))
    rex = "rex" in cfg.backends
    out["sandboxes"] = []
    for box in boxes:
        probe, err = probes.get(box.hostname, (None, None))
        # None: not known (no previews set up, no sidecar, or Cloudflare did not answer).
        shown = published.get(box.hostname) if box.hostname in published else None
        row = exposure_mod.sandbox_row(
            box, cfg, sidecar=box.hostname in sidecars, snapshots=snapshots.get(box.hostname), probe=probe,
            previews=shown, rex=rex, url_of=_url_of(cfg, box.hostname))
        row["error"] = err
        out["sandboxes"].append(row)
    try:
        policies = [{"name": p.name, "emails": p.emails, "email_domains": p.email_domains}
                    for p in previews_mod.load_policies().values()] if set_up else []
    except ConfigError as exc:
        policies = []
        out["errors"]["policies"] = str(exc)
    out["mac"] = {"claude": _claude_status(ctx),
                  "previews": {"set_up": set_up, "zone": cfg.preview_zone, "policies": policies},
                  "settings": {"agent_sidecar": cfg.agent_sidecar, "sidecar_claude": cfg.sidecar_claude,
                               "remote_control_mode": cfg.remote_control_mode, "backends": cfg.backends}}
    return out


# --- shared files -----------------------------------------------------------------
#
# The files in each sandbox's ~/share, which sbx-files serves on port 7777 to
# the devices of the tailnet. The browser loads an image or a page straight
# from the sandbox: the CSP (server.py) lets that port of the sandboxes'
# domain into an <img>, a <video> and a sandboxed frame, and nothing else.

def _shares_of(ctx: Context, cfg: Config, box: Sandbox) -> dict:
    done = _vm(ctx, box).run("python3 -", input=shares_mod.PROBE.encode(), check=False)
    if done.code == 255:
        raise VmError(f"{box.hostname} does not answer on SSH")
    try:
        return shares_mod.parse(done.stdout, shares_mod.base_url(_url_of(cfg, box.hostname)))
    except shares_mod.ShareError as exc:
        raise VmError(f"{box.hostname}: {exc}") from None


def _shares_row(cfg: Config, box: Sandbox, sidecar: bool) -> dict:
    # A sandbox with a sidecar in "ask" mode serves port 7777 only after an approval.
    return {"name": box.hostname[4:], "status": box.status, "profile": box.profile,
            "url": shares_mod.base_url(_url_of(cfg, box.hostname)),
            "ask": sidecar and cfg.sidecar_ports == "ask"}


def shares(ctx: Context, req) -> dict:
    """The shared files of every running sandbox, side by side."""
    cfg = ctx.cfg()
    out: dict = {"errors": {}, "sandboxes": []}
    boxes, sidecars = [], {}
    try:
        pve = ctx.pve(cfg)
        boxes, sidecars = pve.sandboxes(), pve.sidecars()
    except PveError as exc:
        out["errors"]["pve"] = str(exc)
    got = _each_running(boxes, lambda b: _shares_of(ctx, cfg, b))
    for box in boxes:
        result, err = got.get(box.hostname, (None, None))
        out["sandboxes"].append({**_shares_row(cfg, box, box.hostname in sidecars), "error": err, **(result or {})})
    return out


def sandbox_shares(ctx: Context, req, name: str) -> dict:
    box = _box(ctx, name)
    if box.status != "running":
        raise HttpError(409, f"{box.hostname} is {box.status}; start it first")
    cfg = ctx.cfg()
    try:
        result = _shares_of(ctx, cfg, box)
    except VmError as exc:
        raise HttpError(502, str(exc)) from None
    return {**_shares_row(cfg, box, box.hostname in ctx.pve(cfg).sidecars()), **result}


def share_text(ctx: Context, req, name: str) -> dict:
    """The start of a text file in ~/share, as text: a browser downloads a .csv
    or a .md that a frame opens, and the page shows text with no markup."""
    box = _box(ctx, name)
    try:
        command = shares_mod.text_command(req.query.get("file"))
    except shares_mod.ShareError as exc:
        raise bad(str(exc)) from None
    done = _vm(ctx, box).run(command, check=False) if box.status == "running" else None
    if done is None:
        raise HttpError(409, f"{box.hostname} is {box.status}; start it first")
    if done.code == 255:
        raise HttpError(502, f"{box.hostname} does not answer on SSH")
    if done.code != 0:
        raise HttpError(404, f"{box.hostname}: {done.stderr.strip()[-300:] or 'the file cannot be read'}")
    try:
        return shares_mod.text_reply(done.stdout)
    except shares_mod.ShareError as exc:
        raise bad(str(exc)) from None


# --- previews -------------------------------------------------------------------
#
# The portal stays on this Mac. Cloudflare Access guards each published
# hostname, and a person of a policy reaches those hostnames only. A change
# runs `sbx publish` or `sbx previews` as a job, with the CLI's own checks.

_PREVIEW_LABEL_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")


def _previews_set_up(cfg: Config) -> bool:
    return bool(cfg.preview_zone and cfg.cloudflare_account_id and cfg.cloudflare_token_command)


def _published(ctx: Context, cfg: Config) -> list[dict]:
    """Every published hostname, with its label and sandbox name, or an error."""
    zone = "." + cfg.preview_zone
    return [{**i, "url": f"https://{i['fqdn']}", "label": i["fqdn"].removesuffix(zone),
             "name": i["sandbox"].removeprefix(names.PREFIX)}
            for i in cli._previews(cfg, ctx.runner).all_published()]


def previews_page(ctx: Context, req) -> dict:
    cfg = ctx.cfg()
    out: dict = {"set_up": _previews_set_up(cfg), "zone": cfg.preview_zone, "items": [], "policies": [],
                 "sandboxes": [], "errors": {}}
    boxes, sidecars = [], {}
    try:
        pve = ctx.pve(cfg)
        boxes, sidecars = pve.sandboxes(), pve.sidecars()
    except PveError as exc:
        out["errors"]["pve"] = str(exc)
    out["sandboxes"] = [{"name": b.hostname[len(names.PREFIX):], "status": b.status, "can_publish": b.hostname in sidecars}
                        for b in boxes]
    if out["set_up"]:
        try:
            live = {b.hostname for b in boxes}
            out["items"] = [{**i, "sandbox_live": i["sandbox"] in live} for i in _published(ctx, cfg)]
        except (previews_mod.PreviewError, ConfigError, CommandError) as exc:
            out["errors"]["cloudflare"] = str(exc)
    try:
        policies = previews_mod.load_policies()
    except ConfigError as exc:
        policies = {}
        if out["set_up"]:
            out["errors"]["policies"] = str(exc)
    used: dict[str, list[str]] = {}
    for item in out["items"]:
        for n in item["policies"]:
            used.setdefault(n, []).append(item["fqdn"])
    out["policies"] = [{"name": p.name, "emails": p.emails, "email_domains": p.email_domains,
                        "used_by": used.get(p.name, [])} for p in policies.values()]
    return out


def preview_withdraw(ctx: Context, req) -> dict:
    cfg = ctx.cfg()
    box = _box(ctx, _str(req.body, "sandbox", _BOX_RE, required=True))
    label = _str(req.body, "label", _PREVIEW_LABEL_RE, required=True)
    return _job(ctx.jobs.run_sbx(["publish", box.hostname[len(names.PREFIX):], f"--host={label}", "--off"],
                                 f"Withdraw https://{label}.{cfg.preview_zone}", f"sandbox:{box.hostname}"))


def preview_access(ctx: Context, req) -> dict:
    """Who may open a published hostname: `sbx publish` again, with the same
    port and label, changes Cloudflare Access only."""
    cfg = ctx.cfg()
    box = _box(ctx, _str(req.body, "sandbox", _BOX_RE, required=True))
    label = _str(req.body, "label", _PREVIEW_LABEL_RE, required=True)
    port = _int(req.body, "port", 1, 65535)
    if port is None:
        raise bad("port is missing")
    chosen = _names_list(req.body, "policies", _PREVIEW_LABEL_RE) or [previews_mod.DEFAULT_POLICY]
    # The service must stay the same, or the CLI publishes the route again.
    plain = ["--plain"] if req.body.get("plain") is True else []
    args = ["publish", box.hostname[len(names.PREFIX):], str(port), f"--host={label}",
            *[f"--policy={p}" for p in chosen], *plain]
    return _job(ctx.jobs.run_sbx(args, f"Change who may open https://{label}.{cfg.preview_zone}",
                                 f"sandbox:{box.hostname}"))


def _policy_rows(body: dict) -> list[tuple[str, list[str], list[str]]]:
    rows = body.get("policies")
    if not isinstance(rows, list) or not rows:
        raise bad("policies must be a list")
    out = []
    for r in rows:
        if not isinstance(r, dict):
            raise bad("each policy must be an object")
        name = _str(r, "name", _PREVIEW_LABEL_RE, required=True)
        lists = []
        for key in ("emails", "email_domains"):
            value = r.get(key) or []
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise bad(f"{name}: {key} must be a list of text")
            lists.append([v.strip() for v in value if v.strip()])
        out.append((name, lists[0], lists[1]))
    return out


def previews_policies_save(ctx: Context, req) -> dict:
    """previews.toml from the page, with the checks of every reader of the
    file. A policy that a live preview uses cannot go. Then `sbx previews
    --sync` brings the policies at Cloudflare up to date."""
    cfg = ctx.cfg()
    lines = ["# Who may open a preview (sbx publish): emails and email domains only.",
             "# The portal writes this file; docs/usage.md, \"Previews\", explains it.", ""]
    for name, emails, domains in _policy_rows(req.body):
        lines.append(f"[policy.{name}]")
        if emails:
            lines.append(f"emails = {json.dumps(emails)}")
        if domains:
            lines.append(f"email_domains = {json.dumps(domains)}")
        lines.append("")
    path = previews_mod.policies_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    new_path = path.with_name(path.name + ".new")
    new_path.write_text("\n".join(lines))
    try:
        new = previews_mod.load_policies(new_path)
    except (ConfigError, tomllib.TOMLDecodeError) as exc:
        new_path.unlink(missing_ok=True)
        raise bad(str(exc)) from None
    if _previews_set_up(cfg):
        try:
            old = set(previews_mod.load_policies()) if path.exists() else set()
            in_use = {n for item in _published(ctx, cfg) for n in item["policies"]}
        except (previews_mod.PreviewError, ConfigError, CommandError) as exc:
            new_path.unlink(missing_ok=True)
            raise HttpError(502, f"Cloudflare did not answer, so the portal cannot see which policies are in use: {exc}")
        gone = sorted((old & in_use) - set(new))
        if gone:
            new_path.unlink(missing_ok=True)
            raise HttpError(409, f"a published preview uses {', '.join(gone)}; change who may open it first")
    os.replace(new_path, path)
    if not _previews_set_up(cfg):
        return {"saved": True}
    return _job(ctx.jobs.run_sbx(["previews", "--sync"], "Bring the preview policies at Cloudflare up to date",
                                 "previews"))


def sandbox_update(ctx: Context, req, name: str) -> dict:
    box = _box(ctx, name)
    return _job(ctx.jobs.run_sbx(["update", box.hostname[4:]], f"Update the sbx files in {box.hostname}",
                                 f"sandbox:{box.hostname}"))


# --- Terminal -----------------------------------------------------------------

# The commands that need a terminal: the host's root password, a browser
# sign-in, an interactive shell, or a hidden prompt for a token (the Cloudflare
# token of `sbx cloudflare-setup`). The portal opens them in Terminal.app.
_TERMINAL = {"ssh", "setup", "template", "claude-token", "remote-control", "herdr", "doctor", "git-token",
             "cloudflare-setup"}


def _applescript_string(text: str) -> str:
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"') + '"'


def terminal_command(args: list[str]) -> str:
    return shlex.join([str(REPO_ROOT / "bin" / "sbx"), *args])


def terminal(ctx: Context, req) -> dict:
    args = req.body.get("args")
    if not (isinstance(args, list) and args and all(isinstance(a, str) and a and "\n" not in a and "\x00" not in a
                                                        for a in args)):
        raise bad("args must be a list of words")
    if args[0] not in _TERMINAL:
        raise bad(f"`sbx {args[0]}` does not open in Terminal from the portal")
    command = terminal_command(args)
    script = f'tell application "Terminal"\nactivate\ndo script {_applescript_string(command)}\nend tell'
    done = ctx.runner.run(["osascript", "-e", script], check=False)
    if done.code != 0:
        raise HttpError(500, f"Terminal did not open: {done.stderr.strip()}")
    ctx.jobs.record(f"Opened in Terminal: sbx {args[0]}", "sbx " + shlex.join(args))
    return {"command": command}


# --- templates ----------------------------------------------------------------

def templates(ctx: Context, req) -> dict:
    cfg = ctx.cfg()
    out: dict = {"errors": {}}
    boxes, built = [], {}
    try:
        boxes, resources = _sandbox_rows(ctx, cfg)
        built = ctx.pve(cfg).templates(resources)
    except Exception as exc:  # noqa: BLE001
        out["errors"]["pve"] = str(exc)
    out["templates"], defs_error = _template_states(cfg, built, boxes)
    if defs_error:
        out["errors"]["definitions"] = defs_error
    out["components"] = components(ctx, req)["components"]
    out["default_template"] = cfg.default_template
    return out


def template(ctx: Context, req, name: str) -> dict:
    if not templates_mod.NAME_RE.match(name):
        raise HttpError(404, "no such template")
    cfg = ctx.cfg()
    out: dict = {"name": name, "errors": {}, "default": name == cfg.default_template}
    paths = templates_mod.definition_paths()
    shared, local = templates_mod.definition_dirs()
    out["shadows_shared"] = (local / f"{name}.toml").is_file() and (shared / f"{name}.toml").is_file()
    if name in paths:
        path = paths[name]
        out["definition"] = {"path": str(path.relative_to(REPO_ROOT)), "text": path.read_text(),
                             "local": path.parent.name == "local"}
        try:
            defn = templates_mod.load(name)
            out["parsed"] = {
                "description": defn.description, "components": list(defn.components), "apt": list(defn.apt),
                "cores": defn.cores, "memory_mb": defn.memory_mb, "disk_gb": defn.disk_gb,
                "image_url": defn.image_url, "settings": templates_mod.effective_settings(defn),
                "build_env": templates_mod.build_env(defn), "fingerprint": templates_mod.fingerprint(defn),
                "derived": templates_mod.derived(name),
            }
        except (templates_mod.TemplateError, OSError) as exc:
            out["errors"]["definition"] = str(exc)
    else:
        out["definition"] = None
    try:
        boxes, resources = _sandbox_rows(ctx, cfg)
        built = ctx.pve(cfg).templates(resources).get(name, [])
        out["versions"] = [{"vmid": v.vmid, "vm_name": v.vm_name, "node": v.node, "fingerprint": v.fingerprint,
                            "sandboxes": [b["name"] for b in boxes if b["template"] == name]} for v in built]
        out["sandboxes"] = [b for b in boxes if b["template"] == name]
        try:
            defn_obj = templates_mod.load(name) if name in paths else None
        except templates_mod.TemplateError:
            defn_obj = None
        out["state"] = cli._state(defn_obj, built)
    except Exception as exc:  # noqa: BLE001
        out["errors"]["pve"] = str(exc)
        out["versions"], out["sandboxes"], out["state"] = [], [], "?"
    if out["definition"] is None and not out["versions"] and "pve" not in out["errors"]:
        raise HttpError(404, f"no template '{name}'")
    return out


def template_save(ctx: Context, req, name: str) -> dict:
    """Save a LOCAL definition. It must parse first: a broken file would stop
    every `sbx template` command."""
    if not templates_mod.NAME_RE.match(name):
        raise bad("not a template name")
    text = req.body.get("text")
    if not isinstance(text, str) or len(text) > 200_000:
        raise bad("text must be the definition")
    _, local = templates_mod.definition_dirs()
    path = local / f"{name}.toml"
    if not path.is_file():
        raise bad(f"{name} has no local definition; a shared one is edited in git. "
                  "Make a local copy first, which then hides the shared one")
    try:
        templates_mod.parse(text, name, path)
    except tomllib.TOMLDecodeError as exc:
        raise bad(f"not valid TOML: {exc}") from None
    tmp = path.with_suffix(".toml.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)
    ctx.jobs.record(f"Saved the definition of template {name}", f"write {path.relative_to(REPO_ROOT)}",
                    f"template:{name}")
    return {"saved": True, "fingerprint": templates_mod.fingerprint(templates_mod.load(name))}


def template_new(ctx: Context, req) -> dict:
    import argparse
    name = _str(req.body, "name", templates_mod.NAME_RE, required=True)
    source = _str(req.body, "from", templates_mod.NAME_RE)
    cli.cmd_template(argparse.Namespace(action="new", name=name, from_name=source or None), ctx.cfg(), ctx.runner)
    ctx.jobs.record(f"New template definition {name}" + (f" from {source}" if source else ""),
                    f"sbx template new {name}" + (f" --from {source}" if source else ""), f"template:{name}")
    return {"name": name}


def template_delete_definition(ctx: Context, req, name: str) -> dict:
    if not templates_mod.NAME_RE.match(name):
        raise bad("not a template name")
    _, local = templates_mod.definition_dirs()
    path = local / f"{name}.toml"
    if not path.is_file():
        raise bad(f"{name} has no local definition; the portal removes local definitions only")
    path.unlink()
    ctx.jobs.record(f"Removed the local definition of template {name}", f"rm {path.relative_to(REPO_ROOT)}",
                    f"template:{name}")
    return {"removed": True}


def template_export(ctx: Context, req, name: str):
    if not templates_mod.NAME_RE.match(name):
        raise bad("not a template name")
    return ("text/plain; charset=utf-8", templates_mod.export_bundle(name), f"{name}.sbx-template.toml")


def _import_plan(body: dict):
    text = body.get("text")
    if not isinstance(text, str) or not text.strip():
        raise bad("paste or choose a template file")
    bundle = templates_mod.read_bundle(text)
    as_name = _str(body, "as", templates_mod.NAME_RE)
    return bundle, templates_mod.plan_import(bundle, as_name, bool(body.get("force")))


def _plan_digest(plan) -> str:
    h = hashlib.sha256()
    for path in sorted(plan.writes):
        h.update(str(path).encode() + b"\0" + plan.writes[path].encode() + b"\0")
    return h.hexdigest()


def template_import(ctx: Context, req) -> dict:
    """Two steps. Without `apply`: the plan, with the full text of each file.
    With `apply` and the plan's digest: the files, exactly as they were shown.
    A component runs as root in the build, so nothing is written unseen."""
    bundle, plan = _import_plan(req.body)
    digest = _plan_digest(plan)
    out = {"name": plan.name, "exported_as": bundle.name, "problems": plan.problems, "warnings": plan.warnings,
           "same": plan.same, "digest": digest,
           "writes": [{"path": str(p.relative_to(REPO_ROOT)), "text": t, "component": p.suffix == ".sh"}
                      for p, t in sorted(plan.writes.items())]}
    if not req.body.get("apply"):
        return out
    if req.body.get("digest") != digest:
        raise HttpError(409, "the files differ from the ones you reviewed; review them again")
    if plan.problems:
        raise bad("nothing imported: " + "; ".join(plan.problems))
    written = templates_mod.apply_import(plan)
    ctx.jobs.record(f"Imported template {plan.name}", f"sbx template import (as {plan.name})", f"template:{plan.name}",
                    [f"wrote {p.relative_to(REPO_ROOT)}" for p in written])
    out["written"] = [str(p.relative_to(REPO_ROOT)) for p in written]
    return out


def components(ctx: Context, req) -> dict:
    out = []
    for name, path in templates_mod.components().items():
        out.append({"name": name, "local": path.parent.name == "local", "description": templates_mod.describe(path),
                    "requires": templates_mod.requires(path)})
    return {"components": out}


def component(ctx: Context, req, name: str) -> dict:
    if not re.match(r"^[a-z][a-z0-9-]{0,31}$", name):
        raise HttpError(404, "no such component")
    path = templates_mod.component_path(name)
    if path is None:
        raise HttpError(404, f"no component {name}")
    users = []
    for tname, tpath in templates_mod.definition_paths().items():
        if name in templates_mod._components_of(tpath):
            users.append(tname)
    return {"name": name, "path": str(path.relative_to(REPO_ROOT)), "local": path.parent.name == "local",
            "text": path.read_text(), "description": templates_mod.describe(path),
            "requires": templates_mod.requires(path), "used_by": users}


def versions(ctx: Context, req) -> dict:
    done = subprocess.run([sys.executable, str(REPO_ROOT / "bin" / "sbx"), "versions"], capture_output=True,
                          stdin=subprocess.DEVNULL, timeout=180, env=dict(os.environ, NO_COLOR="1"))
    return {"text": (done.stdout + done.stderr).decode(errors="replace"), "code": done.returncode}


def versions_write(ctx: Context, req) -> dict:
    return _job(ctx.jobs.run_sbx(["versions", "--write"], "Save the versions that the projects need", "versions"))


# --- projects -----------------------------------------------------------------

def projects(ctx: Context, req) -> dict:
    entries = projects_mod.load()
    boxes: dict[str, list[str]] = {}
    error = None
    try:
        for box in ctx.pve().sandboxes():
            boxes.setdefault(box.project, []).append(box.hostname[4:])
    except Exception as exc:  # noqa: BLE001 - the list must work without the host
        error = str(exc)
    out = []
    for name in sorted(entries):
        e = entries[name]
        root = Path(e.checkout) if e.checkout else None
        out.append({"name": name, "checkout": e.checkout, "checkout_exists": bool(root and root.is_dir()),
                    "url": e.url, "token": _keychain_has(ctx, gittoken.keychain_service(name)),
                    "manifest": bool(root and (root / MANIFEST_PATH).is_file()),
                    "sandboxes": boxes.get(projects_mod.tag(name)[9:], [])})
    return {"projects": out, "error": error}


def _git(ctx: Context, root: Path, *args: str) -> str:
    done = ctx.runner.run(["git", "-C", str(root), *args], check=False)
    return done.stdout.strip() if done.code == 0 else ""


def project(ctx: Context, req, name: str) -> dict:
    entries = projects_mod.load()
    if name not in entries:
        raise HttpError(404, f"no project named {name!r}")
    e = entries[name]
    cfg = ctx.cfg()
    root = Path(e.checkout) if e.checkout and Path(e.checkout).is_dir() else None
    out: dict = {"name": name, "checkout": e.checkout, "checkout_exists": root is not None, "url": e.url,
                 "errors": {}}
    manifest = None
    if root is not None:
        try:
            manifest = cli._read_manifest(root)
        except ManifestError as exc:
            out["errors"]["manifest"] = str(exc)
        out["branch"] = _git(ctx, root, "symbolic-ref", "--short", "-q", "HEAD")
        out["unpushed"] = _git(ctx, root, "rev-list", "--count", "@{u}..HEAD")
        out["layout"] = (root / ".sandbox" / "herdr.toml").is_file() and not (root / ".sandbox").is_symlink()
        if manifest is not None:
            path = root / MANIFEST_PATH
            out["manifest_text"] = path.read_text()
    m = manifest or Manifest()
    out["manifest"] = None if manifest is None else {"setup": m.setup, "env_file": m.env_file, "template": m.template}
    binding_path = state_dir() / "bindings" / f"{name}.toml"
    try:
        bindings = load_bindings(binding_path)
    except InputError as exc:
        out["errors"]["bindings"] = str(exc)
        bindings = None
    inputs = []
    if manifest is not None and bindings is not None:
        for d in preview(m, root, dict(os.environ), bindings.inputs):
            i = d.input
            inputs.append({"name": i.name, "kind": i.kind, "required": i.required, "secret": i.secret,
                           "about": i.about, "dest": i.dest, "url": i.url, "placeholder": i.placeholder is not None,
                           "agent_allowed": i.agent_allowed, "source": d.source, "state": d.state,
                           "action": d.action})
    out["inputs"] = inputs
    out["bindings"] = {"path": str(binding_path), "exists": binding_path.exists(),
                       # The kind of each binding, and a command's or a path's
                       # text. A literal `value` may be a secret: never read.
                       "inputs": [{"name": k, "kind": next(iter(v)),
                                   "detail": "" if "value" in v else (shlex.join(v["command"]) if "command" in v
                                                                      else str(v.get("path", "")))}
                                  for k, v in (bindings.inputs.items() if bindings else [])]}
    access = cli._git_access(cfg, bindings) if bindings is not None else None
    out["git"] = {"source": access.source if access else None, "host": access.host if access else None,
                  "token": _keychain_has(ctx, gittoken.keychain_service(name)),
                  "repos": cli._project_repos(cli.Project(name, e.url, None, root, manifest))}
    try:
        out["sandboxes"] = [_box_dict(cfg, b) for b in ctx.pve(cfg).sandboxes() if b.project == projects_mod.tag(name)[9:]]
    except Exception as exc:  # noqa: BLE001
        out["sandboxes"] = []
        out["errors"]["pve"] = str(exc)
    return out


def project_add(ctx: Context, req) -> dict:
    path = _str(req.body, "path", required=True)
    return _job(ctx.jobs.run_sbx(["project", "add", "--", path], f"Add project {path}", "projects"))


def project_forget(ctx: Context, req, name: str) -> dict:
    if not projects_mod.forget(name):
        raise HttpError(404, f"no project named {name!r}")
    ctx.jobs.record(f"Forgot project {name}", f"sbx project rm {name}", f"project:{name}",
                    ["its bindings file and keychain token are untouched"])
    return {"forgotten": True}


def git_token_set(ctx: Context, req, name: str) -> dict:
    if name not in projects_mod.load():
        raise HttpError(404, f"no project named {name!r}")
    token = _secret(req.body, "token")
    args = ["git-token", "--stdin"]
    if host := _str(req.body, "host", _HOST_RE):
        args.append(f"--host={host}")
    if user := _str(req.body, "username", _USER_RE):
        args.append(f"--username={user}")
    if req.body.get("no_check"):
        args.append("--no-check")
    args += [f"--push={_sandbox_name(n)[4:]}" for n in _names_list(req.body, "push", _BOX_RE)]
    return _job(ctx.jobs.run_sbx(args + ["--", name], f"Store the git token of {name}", f"project:{name}",
                                 stdin=(token + "\n").encode()))


def git_token_push(ctx: Context, req, name: str) -> dict:
    """The stored token, into sandboxes that run already: `sbx git-token --push`."""
    if name not in projects_mod.load():
        raise HttpError(404, f"no project named {name!r}")
    wanted = [_sandbox_name(n)[4:] for n in _names_list(req.body, "sandboxes", _BOX_RE)]
    if not wanted:
        raise bad("name at least one sandbox")
    return _job(ctx.jobs.run_sbx(["git-token", *[f"--push={n}" for n in wanted], "--", name],
                                 f"Send the git token of {name} to {', '.join(wanted)}", f"project:{name}"))


def git_token_remove(ctx: Context, req, name: str) -> dict:
    return _job(ctx.jobs.run_sbx(["git-token", "--remove", "--", name], f"Remove the git token of {name}",
                                 f"project:{name}"))


# --- every git token: a project's, or a named one ------------------------------

def git_tokens(ctx: Context, req) -> dict:
    """Every stored git token. A token names no repository, and a repository
    names no token: a repository with no token of its own is no fault, because
    a sandbox clones it with the named tokens that it holds."""
    entries = projects_mod.load()
    error = None
    try:
        boxes = list(ctx.pve().sandboxes())
    except Exception as exc:  # noqa: BLE001 - the list must work without the host
        boxes, error = [], str(exc)
    tokens = [{"name": t.name, "project": t.name if t.name in entries else None, "host": t.host,
               "stored": t.stored, "own_command": t.own_command, "item": gittoken.keychain_service(t.name),
               "sandboxes": [n[4:] for n in t.sandboxes]}
              for t in cli._stored_git_tokens(ctx.runner, boxes)]
    own = {t["name"] for t in tokens}
    cfg = ctx.cfg()
    return {"tokens": tokens, "error": error,
            "repos_without": sorted(n for n in entries if n not in own),
            "fallback_host": cfg.git_token_host if cfg.git_token_command else None}


def _token_name(name: str) -> str:
    """A named token's name. A project's token has the project's page."""
    try:
        gittoken.check_name(name)
    except InputError as exc:
        raise bad(str(exc)) from None
    if name in projects_mod.load():
        raise bad(f"{name} is a project: its page stores, sends and removes its token")
    return name


def git_token_named_set(ctx: Context, req) -> dict:
    """Store a named token, or replace one: `sbx git-token --name`."""
    name = _token_name(_str(req.body, "name", required=True))
    token = _secret(req.body, "token")
    args = ["git-token", "--stdin", f"--name={name}"]
    if host := _str(req.body, "host", _HOST_RE):
        args.append(f"--host={host}")
    if user := _str(req.body, "username", _USER_RE):
        args.append(f"--username={user}")
    return _job(ctx.jobs.run_sbx(args, f"Store the git token {name}", f"git-token:{name}",
                                 stdin=(token + "\n").encode()))


def _named_sandboxes(req, name: str, verb: str) -> tuple[str, list[str]]:
    name = _token_name(name)
    wanted = [_sandbox_name(n)[4:] for n in _names_list(req.body, "sandboxes", _BOX_RE)]
    if not wanted:
        raise bad(f"name at least one sandbox to {verb}")
    return name, wanted


def git_token_named_push(ctx: Context, req, name: str) -> dict:
    """The stored token, into sandboxes that run already."""
    name, wanted = _named_sandboxes(req, name, "send it to")
    return _job(ctx.jobs.run_sbx(["git-token", f"--name={name}", *[f"--push={n}" for n in wanted]],
                                 f"Send the git token {name} to {', '.join(wanted)}", f"git-token:{name}"))


def git_token_named_drop(ctx: Context, req, name: str) -> dict:
    """The token, out of the sidecars of these sandboxes."""
    name, wanted = _named_sandboxes(req, name, "take it out of")
    return _job(ctx.jobs.run_sbx(["git-token", f"--name={name}", *[f"--drop={n}" for n in wanted]],
                                 f"Take the git token {name} out of {', '.join(wanted)}", f"git-token:{name}"))


def git_token_named_remove(ctx: Context, req, name: str) -> dict:
    name = _token_name(name)
    return _job(ctx.jobs.run_sbx(["git-token", f"--name={name}", "--remove"], f"Remove the git token {name}",
                                 f"git-token:{name}"))


# --- the Claude token -----------------------------------------------------------

def claude(ctx: Context, req) -> dict:
    return _claude_status(ctx)


def claude_set(ctx: Context, req) -> dict:
    token = _secret(req.body, "token")
    if token.startswith("sk-ant-api"):
        raise bad("this is an API key; sbx wants the subscription token that `claude setup-token` prints")
    return _job(ctx.jobs.run_sbx(["claude-token", "--stdin"], "Store a new Claude token and send it to the sandboxes",
                                 "claude-token", stdin=(token + "\n").encode()))


def claude_push(ctx: Context, req) -> dict:
    wanted = [names.hostname(n)[4:] for n in _names_list(req.body, "sandboxes", _BOX_RE)]
    return _job(ctx.jobs.run_sbx(["claude-token", "--push", *wanted], "Send the Claude token to the sandboxes",
                                 "claude-token"))


def claude_remove(ctx: Context, req) -> dict:
    return _job(ctx.jobs.run_sbx(["claude-token", "--remove"], "Remove the Claude token", "claude-token"))


# --- settings -----------------------------------------------------------------

def _reference_rows(heading: str) -> dict[str, list[str]]:
    """The rows of one settings table in docs/reference.md, by key."""
    text = (REPO_ROOT / "docs" / "reference.md").read_text()
    part = text.split(heading, 1)[-1].split("\n### ", 1)[0]
    out = {}
    for line in part.splitlines():
        if not line.startswith("| `"):
            continue
        cells = [c.strip().replace("\\|", "|") for c in re.split(r"(?<!\\)\|", line)[1:-1]]
        key = cells[0].strip("`")
        out[key] = cells
    return out


def _config_toml() -> tuple[Path, dict, str]:
    path = state_dir() / "config.toml"
    if not path.exists():
        return path, {}, ""
    text = path.read_text()
    try:
        return path, tomllib.loads(text), text
    except tomllib.TOMLDecodeError:
        return path, {}, text


def settings(ctx: Context, req) -> dict:
    shared = {v: k for k, v in _ENV_MAP.items()}
    defaults_env = parse_env_file(DEFAULTS_ENV.read_text())
    local_path = local_conf_path()
    local_env = parse_env_file(local_path.read_text()) if local_path.is_file() else {}
    conf_path, conf, conf_text = _config_toml()
    error = None
    try:
        cfg = ctx.cfg()
    except ConfigError as exc:
        cfg, error = None, str(exc)
    mac_rows = _reference_rows("### Mac settings")
    host_rows = _reference_rows("### Host settings")
    mac = []
    for f in dataclasses.fields(Config):
        default = f.default if f.default is not dataclasses.MISSING else f.default_factory()
        env_key = shared.get(f.name)
        if f.name in conf:
            origin = "config.toml"
        elif env_key and env_key in local_env:
            origin = "local.conf"
        elif env_key and env_key in defaults_env:
            origin = "defaults.conf"
        else:
            origin = "default"
        kind = {"int": "int", "list[str]": "list"}.get(str(f.type), "str")
        row = host_rows.get(env_key) if env_key else mac_rows.get(f.name)
        mac.append({"key": f.name, "type": kind, "value": getattr(cfg, f.name) if cfg else conf.get(f.name),
                    "default": default, "origin": origin, "shared": env_key, "editable": env_key is None,
                    "description": (row[-1] if row else ""), "default_text": (row[-2] if row and not env_key else "")})
    host = []
    for key, value in defaults_env.items():
        row = host_rows.get(key)
        host.append({"key": key, "default": value, "local": local_env.get(key), "mac_key": _ENV_MAP.get(key),
                     "description": row[-1] if row else ""})
    return {"error": error, "mac": mac, "host": host,
            "files": {"config.toml": {"path": str(conf_path), "text": conf_text, "exists": conf_path.exists()},
                      "local.conf": {"path": str(local_path), "text": local_path.read_text() if local_path.is_file() else "",
                                     "exists": local_path.is_file()},
                      "defaults.conf": {"path": str(DEFAULTS_ENV), "text": DEFAULTS_ENV.read_text(), "exists": True}},
            "state_dir": str(state_dir())}


def _validate_and_replace(path: Path, text: str) -> None:
    """Write `text` to `path` only when the whole setup loads with it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".portal-tmp")
    tmp.write_text(text)
    tmp.chmod(0o600)
    try:
        load_config(config_path=tmp)
    except (ConfigError, tomllib.TOMLDecodeError) as exc:
        tmp.unlink(missing_ok=True)
        raise bad(f"not saved: {exc}") from None
    os.replace(tmp, path)


def settings_save(ctx: Context, req) -> dict:
    """Set or unset Mac settings in config.toml. A shared key is refused: it
    lives in host/local.conf, which the host scripts read too."""
    from ..hostsetup import set_toml_keys
    values = req.body.get("values")
    if not isinstance(values, dict) or not values:
        raise bad("values must name at least one setting")
    types = {f.name: str(f.type) for f in dataclasses.fields(Config)}
    shared = set(_ENV_MAP.values())
    sets, unsets = {}, []
    for key, value in values.items():
        if key not in types:
            raise bad(f"unknown setting {key!r}")
        if key in shared:
            raise bad(f"{key} is a shared setting of host/local.conf; `sbx setup` changes it")
        if value is None:
            unsets.append(key)
        elif types[key] == "int":
            if isinstance(value, bool) or not isinstance(value, int):
                raise bad(f"{key} must be a whole number")
            sets[key] = value
        elif types[key] == "list[str]":
            if not (isinstance(value, list) and all(isinstance(v, str) for v in value)):
                raise bad(f"{key} must be a list of strings")
            sets[key] = value
        else:
            if not isinstance(value, str) or "\n" in value:
                raise bad(f"{key} must be one line of text")
            sets[key] = value
    path, _, text = _config_toml()
    lines = [l for l in text.splitlines() if not any(re.match(rf"^\s*{k}\s*=", l) for k in unsets)]
    scratch = path.with_name("config.toml.portal-edit")
    scratch.write_text("\n".join(lines) + ("\n" if lines else ""))
    try:
        if sets:
            set_toml_keys(scratch, sets)
        new_text = scratch.read_text()
    finally:
        scratch.unlink(missing_ok=True)
    _validate_and_replace(path, new_text)
    ctx.jobs.record("Changed settings in config.toml", "write ~/.config/sbx/config.toml", "settings",
                    [f"set {k} = {json.dumps(v)}" for k, v in sets.items()] + [f"unset {k}" for k in unsets])
    return {"saved": True}


def settings_raw(ctx: Context, req) -> dict:
    text = req.body.get("text")
    if not isinstance(text, str) or len(text) > 100_000:
        raise bad("text must be the file")
    path, _, _ = _config_toml()
    _validate_and_replace(path, text)
    ctx.jobs.record("Edited config.toml", "write ~/.config/sbx/config.toml", "settings")
    return {"saved": True}


# --- checks -------------------------------------------------------------------

def checks(ctx: Context, req) -> dict:
    groups = []
    try:
        cfg = ctx.cfg()
    except ConfigError as exc:
        return {"groups": [{"title": "Settings", "checks": [{"status": "FAIL", "name": "settings", "detail": str(exc)}]}]}
    started = time.monotonic()
    mac = doctor.mac_checks(cfg, ctx.runner)
    groups.append({"title": "This Mac", "checks": mac})
    if not any(c.status == "FAIL" and c.name == "config.toml" for c in mac):
        groups.append({"title": "Proxmox", "checks": doctor.api_checks(cfg, ctx.runner, ctx._api)})
    if req.query.get("network", "1") != "0":
        groups.append({"title": "Network", "checks": doctor.network_checks(cfg, ctx.runner)})
    for g in groups:
        g["checks"] = [dataclasses.asdict(c) for c in g["checks"]]
    return {"groups": groups, "seconds": round(time.monotonic() - started, 1)}


def isolation(ctx: Context, req) -> dict:
    return _job(ctx.jobs.run_sbx(["doctor", "--isolation"], "Prove the isolation (two probe sandboxes)", "isolation"))


# --- jobs, docs, the guide ------------------------------------------------------

def jobs(ctx: Context, req) -> dict:
    return {"jobs": [j.summary() for j in ctx.jobs.all()]}


def job(ctx: Context, req, job_id: str) -> dict:
    j = ctx.jobs.get(job_id)
    if j is None:
        raise HttpError(404, "no such job")
    try:
        since = int(req.query.get("since", "0"))
    except ValueError:
        since = 0
    return j.detail(since)


def job_cancel(ctx: Context, req, job_id: str) -> dict:
    if not ctx.jobs.cancel(job_id):
        raise bad("the job is not running")
    return {"cancelled": True}


def _doc_paths() -> dict[str, Path]:
    out = {"README": REPO_ROOT / "README.md", "AGENTS": REPO_ROOT / "AGENTS.md"}
    for p in sorted((REPO_ROOT / "docs").glob("*.md")):
        out[p.stem] = p
    return out


def docs(ctx: Context, req) -> dict:
    out = []
    for name, path in _doc_paths().items():
        first = next((l[2:].strip() for l in path.read_text().splitlines() if l.startswith("# ")), name)
        out.append({"name": name, "title": first})
    return {"docs": out}


def doc(ctx: Context, req, name: str) -> dict:
    path = _doc_paths().get(name)
    if path is None:
        raise HttpError(404, f"no document {name!r}")
    return {"name": name, "text": path.read_text()}


def guide(ctx: Context, req) -> dict:
    return {"text": cli.guide_text(ctx.cfg())}


def ping(ctx: Context, req) -> dict:
    return {"ok": True, "pid": os.getpid()}


# --- the routes -----------------------------------------------------------------

_N = r"(?P<name>[a-z0-9-]{1,63})"
ROUTES = [
    ("GET", r"/api/ping", ping),
    ("GET", r"/api/overview", overview),
    ("GET", r"/api/sandboxes", sandboxes),
    ("POST", r"/api/sandboxes", new_sandbox),
    ("GET", rf"/api/sandboxes/{_N}", sandbox),
    ("DELETE", rf"/api/sandboxes/{_N}", destroy),
    ("GET", rf"/api/sandboxes/{_N}/ports", ports),
    ("GET", rf"/api/sandboxes/{_N}/shares", sandbox_shares),
    ("GET", rf"/api/sandboxes/{_N}/shares/text", share_text),
    ("GET", rf"/api/sandboxes/{_N}/system", system),
    ("GET", rf"/api/sandboxes/{_N}/memory", memory),
    ("GET", rf"/api/sandboxes/{_N}/cpu", cpu),
    ("GET", rf"/api/sandboxes/{_N}/disk", disk),
    ("GET", rf"/api/sandboxes/{_N}/tasks", sandbox_tasks),
    ("GET", rf"/api/sandboxes/{_N}/logs/(?P<which>[a-z-]+)", log),
    ("POST", rf"/api/sandboxes/{_N}/power", power),
    ("POST", rf"/api/sandboxes/{_N}/snapshots", snapshot_take),
    ("POST", rf"/api/sandboxes/{_N}/snapshots/(?P<label>[A-Za-z0-9_-]+)/rollback", snapshot_rollback),
    ("DELETE", rf"/api/sandboxes/{_N}/snapshots/(?P<label>[A-Za-z0-9_-]+)", snapshot_delete),
    ("POST", rf"/api/sandboxes/{_N}/expiry", expiry),
    ("POST", rf"/api/sandboxes/{_N}/herdr", herdr_add),
    ("POST", rf"/api/sandboxes/{_N}/rex", rex_add),
    ("POST", rf"/api/sandboxes/{_N}/layout", layout),
    ("POST", rf"/api/sandboxes/{_N}/gpu", gpu),
    ("GET", rf"/api/sandboxes/{_N}/remote-control", rc_status),
    ("POST", rf"/api/sandboxes/{_N}/remote-control", rc_action),
    ("POST", rf"/api/sandboxes/{_N}/update", sandbox_update),
    ("GET", r"/api/logs", log_names),
    ("GET", r"/api/tasks/(?P<node>[A-Za-z0-9-]+)/(?P<upid>UPID:[^/]+)", task_log),
    ("POST", r"/api/gc", gc),
    ("GET", r"/api/gpu", gpu_status),
    ("POST", r"/api/terminal", terminal),
    ("GET", r"/api/templates", templates),
    ("POST", r"/api/templates", template_new),
    ("POST", r"/api/templates/import", template_import),
    ("GET", r"/api/templates/(?P<name>[a-z][a-z0-9-]{0,23})", template),
    ("PUT", r"/api/templates/(?P<name>[a-z][a-z0-9-]{0,23})", template_save),
    ("DELETE", r"/api/templates/(?P<name>[a-z][a-z0-9-]{0,23})", template_delete_definition),
    ("GET", r"/api/templates/(?P<name>[a-z][a-z0-9-]{0,23})/export", template_export),
    ("GET", r"/api/components", components),
    ("GET", r"/api/components/(?P<name>[a-z][a-z0-9-]{0,31})", component),
    ("GET", r"/api/versions", versions),
    ("POST", r"/api/versions", versions_write),
    ("GET", r"/api/projects", projects),
    ("POST", r"/api/projects", project_add),
    ("GET", r"/api/projects/(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,99})", project),
    ("DELETE", r"/api/projects/(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,99})", project_forget),
    ("POST", r"/api/projects/(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,99})/git-token", git_token_set),
    ("DELETE", r"/api/projects/(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,99})/git-token", git_token_remove),
    ("POST", r"/api/projects/(?P<name>[A-Za-z0-9][A-Za-z0-9._-]{0,99})/git-token/push", git_token_push),
    ("GET", r"/api/shares", shares),
    ("GET", r"/api/git-tokens", git_tokens),
    ("POST", r"/api/git-tokens", git_token_named_set),
    ("DELETE", r"/api/git-tokens/(?P<name>[a-z0-9][a-z0-9._-]{0,62})", git_token_named_remove),
    ("POST", r"/api/git-tokens/(?P<name>[a-z0-9][a-z0-9._-]{0,62})/push", git_token_named_push),
    ("POST", r"/api/git-tokens/(?P<name>[a-z0-9][a-z0-9._-]{0,62})/drop", git_token_named_drop),
    ("GET", r"/api/claude-token", claude),
    ("POST", r"/api/claude-token", claude_set),
    ("POST", r"/api/claude-token/push", claude_push),
    ("DELETE", r"/api/claude-token", claude_remove),
    ("GET", r"/api/settings", settings),
    ("PUT", r"/api/settings", settings_save),
    ("PUT", r"/api/settings/raw", settings_raw),
    ("GET", r"/api/checks", checks),
    ("GET", r"/api/upgrades", upgrades),
    ("GET", r"/api/exposure", exposure),
    ("GET", r"/api/previews", previews_page),
    ("POST", r"/api/previews/withdraw", preview_withdraw),
    ("POST", r"/api/previews/access", preview_access),
    ("PUT", r"/api/previews/policies", previews_policies_save),
    ("POST", r"/api/checks/isolation", isolation),
    ("GET", r"/api/jobs", jobs),
    ("GET", r"/api/jobs/(?P<job_id>[0-9a-f-]{1,40})", job),
    ("POST", r"/api/jobs/(?P<job_id>[0-9a-f-]{1,40})/cancel", job_cancel),
    ("GET", r"/api/docs", docs),
    ("GET", r"/api/docs/(?P<name>[A-Za-z-]{1,40})", doc),
    ("GET", r"/api/guide", guide),
]
COMPILED = [(m, re.compile(p + r"$"), fn) for m, p, fn in ROUTES]


def route(method: str, path: str):
    """(the handler, its arguments), or an HttpError: 404 for no path, 405
    for a path with no such method."""
    seen = False
    for m, pattern, fn in COMPILED:
        match = pattern.match(path)
        if match:
            seen = True
            if m == method:
                return fn, match.groupdict()
    raise HttpError(405 if seen else 404, "no such route" if not seen else f"{method} is not allowed here")
