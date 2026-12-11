"""The guest's own memory and disk figures, for the bars of the portal.

Proxmox reports a VM's memory as the balloon driver's `total_mem - free_mem`.
`free_mem` is the guest's MemFree, so the page cache counts as used, and a
sandbox that has read many files looks full. Proxmox (9.2) has no figure
without the cache. The guest agent can read /proc/meminfo only with
VM.GuestAgent.FileRead, which would let the token read every file in every VM,
the sidecars too. So the portal reads /proc/meminfo over SSH. Proxmox does not
know how full a VM's disk is either, so the same read runs `df /`.

One SSH connection to each sandbox stays open for two minutes (ControlMaster):
a read every 15 seconds is a new channel on it, not a new login. A read never
holds a request, except the first read of a sandbox, for WAIT seconds at most.
"""
from __future__ import annotations

import threading
import time

from ..config import Config, state_dir
from ..run import Runner
from ..vm import Vm

FRESH = 15.0     # seconds: an answer younger than this is not read again
KEEP = 90.0      # seconds: an older answer is shown until a new one comes, up to this age
WAIT = 3.0       # seconds: the first read of a sandbox holds the request this long at most
TIMEOUT = 10.0   # seconds: one read
FIELDS = ("MemTotal", "MemAvailable", "Cached", "Buffers", "SReclaimable", "Shmem")
# The login shell of a sandbox is zsh. zsh reads a bare word that starts with
# "=" as the path of a command, and stops the line when there is none, so the
# marker is in quotes.
COMMAND = "cat /proc/meminfo; printf '==sbx:df\\n'; df -B1 --output=size,used,avail / | tail -n 1"


def parse(text: str) -> dict:
    """{"mem": ..., "disk": ...} from the output of COMMAND. A part that is
    missing or wrong is None."""
    mem, _, df = text.partition("==sbx:df")
    return {"mem": parse_meminfo(mem), "disk": parse_df(df)}


def parse_df(text: str) -> dict | None:
    """{total, used, avail} in bytes of the root file system, or None. The use
    in percent is used / (used + avail), as df counts it: the blocks that are
    kept for root are not free for the user."""
    words = text.split()
    if len(words) != 3 or not all(w.isdigit() for w in words):
        return None
    total, used, avail = (int(w) for w in words)
    if not total or used + avail > 2 * total:
        return None
    return {"total": total, "used": used, "avail": avail}


def parse_meminfo(text: str) -> dict | None:
    """{total, used, cache} in bytes from /proc/meminfo, or None. `used` is
    MemTotal - MemAvailable: the cache that the kernel can free is not in it."""
    kb: dict[str, int] = {}
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        words = rest.split()
        if key in FIELDS and words and words[0].isdigit():
            kb[key] = int(words[0]) * 1024
    total, available = kb.get("MemTotal"), kb.get("MemAvailable")
    if not total or available is None or available > total:
        return None
    used = total - available
    cache = kb.get("Cached", 0) + kb.get("Buffers", 0) + kb.get("SReclaimable", 0) - kb.get("Shmem", 0)
    return {"total": total, "used": used, "cache": max(0, min(cache, total - used))}


def mux_options() -> list[str]:
    return ["-o", "ControlMaster=auto", "-o", f"ControlPath={state_dir() / 'mux-%C'}",
            "-o", "ControlPersist=120", "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2"]


class GuestStats:
    def __init__(self):
        self._lock = threading.Lock()
        self._seen: dict[str, tuple[float, dict | None]] = {}   # hostname -> (time, figures)
        self._busy: set[str] = set()

    def figures(self, cfg: Config, runner: Runner, hostnames: list[str]) -> dict[str, dict]:
        """The figures of each running sandbox in `hostnames` that answered.
        An old or missing answer starts a read in the background."""
        start = time.monotonic()
        reads = []
        with self._lock:
            for name in hostnames:
                seen = self._seen.get(name)
                if name in self._busy or (seen and start - seen[0] < FRESH):
                    continue
                self._busy.add(name)
                reads.append((threading.Thread(target=self._read, args=(cfg, runner, name), daemon=True),
                              seen is None))
        for thread, _ in reads:
            thread.start()
        for thread, first in reads:
            if first:
                thread.join(max(0.0, WAIT - (time.monotonic() - start)))
        now = time.monotonic()
        with self._lock:
            out = {}
            for name in hostnames:
                seen = self._seen.get(name)
                if seen and seen[1] and now - seen[0] < KEEP:
                    out[name] = seen[1]
            return out

    def _read(self, cfg: Config, runner: Runner, hostname: str):
        figures = None
        try:
            argv = Vm(cfg, runner, hostname).ssh_argv()
            argv = argv[:-1] + mux_options() + argv[-1:] + ["--", COMMAND]
            done = runner.run(argv, check=False, timeout=TIMEOUT)
            if done.code == 0:
                figures = parse(done.stdout)
                figures = figures if figures["mem"] or figures["disk"] else None
        except Exception:  # noqa: BLE001 - a sandbox that does not answer has no figures
            figures = None
        finally:
            with self._lock:
                self._seen[hostname] = (time.monotonic(), figures)
                self._busy.discard(hostname)
