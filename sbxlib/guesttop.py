"""The top memory and CPU users of a sandbox.

    python3 guesttop.py                  the memory: one JSON line
    python3 guesttop.py mem [S] [MAX]    the memory: one JSON line each S seconds
                                         (default 2), for MAX seconds at most
                                         (default 300)
    python3 guesttop.py cpu [S] [MAX]    the CPU: the same, each second by default
    python3 guesttop.py disk             the disk: one JSON line, after a du of /

The portal sends this file over SSH and runs it in the sandbox with
`python3 -c`, so it uses the standard library only and imports nothing from
sbxlib.

The memory runs with `sudo -n`. As root it reads the PSS of each process: the
process's own pages, plus its share of the pages that it shares with other
processes. A shared page therefore counts once, and the sizes add up. Without
root it reads the PSS of the user's own processes, and the RSS of the rest (an
estimate).

The CPU needs no root: /proc/<pid>/stat is readable by every user. Each line
gives the CPU time of each item over the last interval, as a share of all the
CPUs of the sandbox, so the shares add up to the sandbox's CPU use.

The disk runs `du` on the root file system once, with the lowest CPU and I/O
priority, and `docker system df`. As root it reads every folder; without root
it skips the folders that the user cannot read, and says so. It then splits
the biggest folders until the list shows where the space is (see disk()).

A docker container is one item. A process outside a container is grouped by
its program, and an interpreter (node, python, ruby) also by its script. The
output names a program or a script by its base name only, never by its full
command line: a command line can hold a secret.
"""
from __future__ import annotations

import json
import os
import pwd
import re
import shutil
import subprocess
import sys
import threading
import time

INTERPRETERS = {"node", "nodejs", "bun", "deno", "python", "ruby", "perl", "php", "java", "dotnet", "beam.smp"}
# The flags whose value is the next word, not the script.
VALUE_FLAGS = {"-r", "--require", "--import", "--loader", "--experimental-loader", "-I", "-cp", "-classpath",
               "--class-path", "-W", "-X", "--title", "--env-file"}
# The flags that run code from the command line: the code is never shown.
INLINE_FLAGS = {"-e", "--eval", "-p", "--print", "-c"}
# The subcommands of bun and deno that come before the script.
SUBCOMMANDS = {"run", "x", "exec"}
# A file name that says less than the package that holds it: ".../claude-code/cli.js" is claude-code.
GENERIC = {"cli", "index", "main", "server", "start", "run", "app", "entry"}
NOT_PACKAGES = {"dist", "bin", "lib", "src", "build", "out", "node_modules", ".bin", "esm", "cjs", "versions"}
EXTENSIONS = re.compile(r"\.(m?js|cjs|ts|py|rb|pl|php|jar)$")
VERSION = re.compile(r"^v?\d+(\.\d+)+$")
CONTAINER = re.compile(r"(?:docker|libpod)[-/]([0-9a-f]{64})")
LABEL_MAX = 60


def _read(path: str) -> str:
    with open(path, "rb") as fh:
        return fh.read().decode(errors="replace")


def _kb(text: str, key: str) -> int | None:
    for line in text.splitlines():
        if line.startswith(key + ":"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def script_name(word: str) -> str:
    parts = [p for p in word.split("/") if p]
    if not parts:
        return ""
    name = EXTENSIONS.sub("", parts[-1])
    if name in GENERIC or VERSION.match(name):
        for folder in reversed(parts[:-1]):
            if folder not in NOT_PACKAGES and not folder.startswith("@") and not VERSION.match(folder):
                return folder
    return name


def program(comm: str, argv: list[str]) -> str:
    """The label of one process: its program, and for an interpreter its script."""
    arg0 = argv[0] if argv and argv[0] else ""
    # comm is the file name, cut to 15 characters. A binary that has a version
    # for a name (~/.local/share/claude/versions/2.1.40) says nothing.
    base0 = os.path.basename(arg0)
    if base0 and len(comm) == 15 and base0.startswith(comm):
        comm = base0
    elif VERSION.match(comm) and arg0:
        comm = script_name(arg0) or comm
    kind = re.sub(r"[\d.]+$", "", comm)
    if kind not in INTERPRETERS:
        return comm[:LABEL_MAX]
    words, i = argv[1:], 0
    while i < len(words):
        word = words[i]
        if word in INLINE_FLAGS:
            return f"{comm} {word}"
        if word == "-m" and i + 1 < len(words):
            return f"{comm} -m {words[i + 1]}"[:LABEL_MAX]
        if word == "-jar" and i + 1 < len(words):
            return f"{comm} {script_name(words[i + 1])}"[:LABEL_MAX]
        if word in VALUE_FLAGS:
            i += 2
            continue
        if word.startswith("-") or (kind in ("bun", "deno") and word in SUBCOMMANDS):
            i += 1
            continue
        # java names a main class, with dots: org.gradle.launcher.GradleMain is GradleMain.
        name = word.rsplit(".", 1)[-1] if kind == "java" and "/" not in word else script_name(word)
        return f"{comm} {name}"[:LABEL_MAX] if name else comm[:LABEL_MAX]
    return comm[:LABEL_MAX]


def meminfo(proc: str) -> dict[str, int]:
    out = {}
    try:
        text = _read(os.path.join(proc, "meminfo"))
    except OSError:
        return out
    for line in text.splitlines():
        key, _, rest = line.partition(":")
        fields = rest.split()
        if fields and fields[0].isdigit():
            out[key] = int(fields[0]) * 1024
    return out


def pressure(proc: str, resource: str = "memory") -> dict | None:
    """The pressure (PSI) of "memory" or "cpu": the share of time that some
    tasks, or all tasks, waited for it. None when the kernel does not report it."""
    try:
        text = _read(os.path.join(proc, "pressure", resource))
    except OSError:
        return None
    out = {}
    for line in text.splitlines():
        kind, *fields = line.split()
        values = dict(f.split("=", 1) for f in fields if "=" in f)
        try:
            out[kind] = {"avg10": float(values["avg10"]), "avg60": float(values["avg60"])}
        except (KeyError, ValueError):
            continue
    return out or None


def container_names() -> dict[str, str]:
    try:
        done = subprocess.run(["docker", "ps", "--no-trunc", "--format", "{{.ID}}\t{{.Names}}"],
                              capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return {}
    return dict(line.split("\t", 1) for line in done.stdout.splitlines() if "\t" in line)


def collect(proc: str = "/proc", top: int = 10, names=container_names) -> dict:
    groups: dict[tuple[str, str], dict] = {}
    me = str(os.getpid())
    for pid in os.listdir(proc):
        if not pid.isdigit() or pid == me:
            continue
        base = os.path.join(proc, pid)
        try:
            rss = _kb(_read(os.path.join(base, "status")), "VmRSS")
            if not rss:
                continue            # a kernel thread, or a zombie
            comm = _read(os.path.join(base, "comm")).strip()
            argv = _read(os.path.join(base, "cmdline")).split("\0")
            cgroup = _read(os.path.join(base, "cgroup"))
        except OSError:
            continue                # the process ended
        try:
            pss = _kb(_read(os.path.join(base, "smaps_rollup")), "Pss")
        except OSError:
            pss = None              # another user's process, and no root
        label = program(comm, argv)
        found = CONTAINER.search(cgroup)
        key = ("container", found.group(1)) if found else ("program", label)
        group = groups.setdefault(key, {"bytes": 0, "count": 0, "estimated": False, "parts": {}})
        size = (pss if pss is not None else rss) * 1024
        group["bytes"] += size
        group["count"] += 1
        group["estimated"] = group["estimated"] or pss is None
        group["parts"][label] = group["parts"].get(label, 0) + size

    known = names() if any(kind == "container" for kind, _ in groups) else {}
    rows = []
    for (kind, ident), group in groups.items():
        parts = sorted(group["parts"], key=lambda p: -group["parts"][p])
        rows.append({"kind": kind, "name": known.get(ident, ident[:12]) if kind == "container" else ident,
                     "detail": ", ".join(parts[:3]) if kind == "container" else "",
                     "bytes": group["bytes"], "count": group["count"], "estimated": group["estimated"]})
    rows.sort(key=lambda r: -r["bytes"])
    rest = rows[top:]

    info = meminfo(proc)
    cache = info.get("Cached", 0) + info.get("Buffers", 0) + info.get("SReclaimable", 0) - info.get("Shmem", 0)
    return {
        "total": info.get("MemTotal"), "available": info.get("MemAvailable"), "free": info.get("MemFree"),
        "cache": max(0, cache) if info else None, "shmem": info.get("Shmem"),
        "swap_total": info.get("SwapTotal"), "swap_free": info.get("SwapFree"),
        "pressure": pressure(proc),
        "items": rows[:top],
        "rest": {"groups": len(rest), "bytes": sum(r["bytes"] for r in rest)},
        "pss": not any(r["estimated"] for r in rows),
    }


# --- the CPU -------------------------------------------------------------------

def cpu_times(proc: str) -> tuple[int, dict[str, int], int]:
    """(all the ticks, the ticks of each kind, the number of CPUs) from /proc/stat."""
    split, count = {}, 0
    for line in _read(os.path.join(proc, "stat")).splitlines():
        if line.startswith("cpu "):
            v = [int(x) for x in line.split()[1:9]]
            v += [0] * (8 - len(v))
            user, nice, system, idle, iowait, irq, softirq, steal = v
            # guest and guest_nice are in user and nice already.
            split = {"user": user + nice, "system": system + irq + softirq, "iowait": iowait,
                     "steal": steal, "idle": idle}
        elif line.startswith("cpu"):
            count += 1
    return sum(split.values()), split, count


def process_ticks(proc: str) -> dict[tuple[str, int], int]:
    """The CPU ticks (user and system) of each process, by (pid, start time):
    a pid that the kernel gives again is another process."""
    out = {}
    for pid in os.listdir(proc):
        if not pid.isdigit():
            continue
        try:
            # The name in parentheses can hold spaces: the fields start after the last ")".
            rest = _read(os.path.join(proc, pid, "stat")).rpartition(")")[2].split()
            out[(pid, int(rest[19]))] = int(rest[11]) + int(rest[12])
        except (OSError, IndexError, ValueError):
            continue
    return out


def describe(proc: str, pid: str) -> tuple[str, str | None]:
    """(the label, the container ID or None) of one process. A kernel thread
    has no command line; it is shown as ps shows it: [kworker]."""
    base = os.path.join(proc, pid)
    try:
        comm = _read(os.path.join(base, "comm")).strip()
        argv = _read(os.path.join(base, "cmdline")).split("\0")
        cgroup = _read(os.path.join(base, "cgroup"))
    except OSError:
        return "?", None
    if not argv[0]:
        return f"[{comm.split('/')[0]}]"[:LABEL_MAX], None
    found = CONTAINER.search(cgroup)
    return program(comm, argv), found.group(1) if found else None


def loadavg(proc: str) -> list[float] | None:
    try:
        return [float(x) for x in _read(os.path.join(proc, "loadavg")).split()[:3]]
    except (OSError, ValueError):
        return None


def cpu_stream(proc: str = "/proc", interval: float = 1.0, duration: float = 300.0, top: int = 10,
               names=container_names, sleep=time.sleep):
    """One reading each `interval` seconds, for `duration` seconds at most."""
    labels: dict[tuple[str, int], tuple[str, str | None]] = {}
    known: dict[str, str] = {}
    asked = 0.0
    total0, split0, _ = cpu_times(proc)
    before = process_ticks(proc)
    end = time.monotonic() + duration
    while time.monotonic() < end:
        sleep(interval)
        total, split, ncpu = cpu_times(proc)
        now = process_ticks(proc)
        span = max(1, total - total0)
        groups: dict[tuple[str, str], dict] = {}
        for key, ticks in now.items():
            used = ticks - before.get(key, 0)    # a new process: all its ticks are in this interval
            if used <= 0:
                continue
            if key not in labels:
                labels[key] = describe(proc, key[0])
            label, cid = labels[key]
            group = groups.setdefault(("container", cid) if cid else ("program", label),
                                      {"ticks": 0, "count": 0, "parts": {}})
            group["ticks"] += used
            group["count"] += 1
            group["parts"][label] = group["parts"].get(label, 0) + used
        cids = [ident for kind, ident in groups if kind == "container"]
        if any(c not in known for c in cids) and time.monotonic() - asked > 10:
            known, asked = names(), time.monotonic()
        rows = []
        for (kind, ident), group in groups.items():
            parts = sorted(group["parts"], key=lambda p: -group["parts"][p])
            rows.append({"kind": kind, "name": known.get(ident, ident[:12]) if kind == "container" else ident,
                         "detail": ", ".join(parts[:3]) if kind == "container" else "",
                         "share": min(1.0, group["ticks"] / span), "count": group["count"]})
        rows.sort(key=lambda r: -r["share"])
        rest = rows[top:]
        yield {
            "ncpu": ncpu, "interval": interval,
            "split": {k: min(1.0, max(0, split[k] - split0.get(k, 0)) / span) for k in split},
            "load": loadavg(proc), "pressure": pressure(proc, "cpu"),
            "items": rows[:top],
            "rest": {"groups": len(rest), "share": min(1.0, sum(r["share"] for r in rest))},
        }
        total0, split0, before = total, split, now
        labels = {k: v for k, v in labels.items() if k in now}


def memory_stream(proc: str = "/proc", interval: float = 2.0, duration: float = 300.0, sleep=time.sleep):
    """collect() at once, then each `interval` seconds, for `duration` seconds at most."""
    end = time.monotonic() + duration
    while True:
        yield collect(proc)
        if time.monotonic() + interval >= end:
            return
        sleep(interval)


# --- the disk ------------------------------------------------------------------

# Folders that are one item: what is in them is one thing, or says little.
LEAF_PATHS = {"/usr", "/boot", "/var/lib/docker", "/var/lib/containerd", "/snap"}
LEAF_NAMES = {"node_modules", ".git", ".venv", "venv", "__pycache__", "target", ".next", ".turbo", "vendor"}
DU_DEPTH = 8
DU_TIMEOUT = 150.0
SPLIT_MIN = 0.05     # a folder of 5% of the used space or more can be split
SPLIT_PART = 0.20    # ... when one subfolder holds 20% of it or more
FILE_MIN = 0.01      # a file of 1% of the used space or more is its own item
DOCKER_UNITS = {"B": 1, "kB": 10 ** 3, "KB": 10 ** 3, "MB": 10 ** 6, "GB": 10 ** 9, "TB": 10 ** 12, "PB": 10 ** 15}


def du_lines(root: str = "/") -> tuple[list[str], bool]:
    """(the lines of `du -x`, whether du read every folder)."""
    argv = ["nice", "-n", "19"] + (["ionice", "-c", "3"] if shutil.which("ionice") else [])
    done = subprocess.run(argv + ["du", "-x", "-0", "-B1", f"--max-depth={DU_DEPTH}", root],
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=DU_TIMEOUT)
    return done.stdout.decode(errors="replace").split("\0"), done.returncode == 0


def docker_bytes(text) -> int | None:
    m = re.match(r"^([\d.]+)\s*([kKMGTP]?B)$", str(text or "").split(" ")[0])
    return int(float(m.group(1)) * DOCKER_UNITS[m.group(2)]) if m and m.group(2) in DOCKER_UNITS else None


def docker_df() -> list[dict] | None:
    """`docker system df`: the images, the containers, the volumes and the
    build cache, each with the size that `docker system prune` can free."""
    try:
        done = subprocess.run(["docker", "system", "df", "--format", "{{json .}}"],
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=60)
    except (OSError, subprocess.SubprocessError):
        return None
    rows = []
    for line in done.stdout.decode(errors="replace").splitlines():
        try:
            d = json.loads(line)
            rows.append({"type": str(d.get("Type", ""))[:40], "count": int(d.get("TotalCount") or 0),
                         "active": int(d.get("Active") or 0), "bytes": docker_bytes(d.get("Size")),
                         "reclaimable": docker_bytes(d.get("Reclaimable"))})
        except (ValueError, TypeError, AttributeError):
            continue
    return rows or None


def big_files(folder: str, at_least: float) -> list[tuple[str, int]]:
    """The files directly in `folder` of `at_least` bytes or more (on disk)."""
    out = []
    try:
        with os.scandir(folder) as it:
            for entry in it:
                try:
                    if entry.is_file(follow_symlinks=False):
                        size = entry.stat(follow_symlinks=False).st_blocks * 512
                        if size >= at_least:
                            out.append((entry.path, size))
                except OSError:
                    continue
    except OSError:
        pass
    return out


def home_of_user() -> str:
    try:
        name = os.environ.get("SUDO_USER") or pwd.getpwuid(os.getuid()).pw_name
        return pwd.getpwnam(name).pw_dir.rstrip("/")
    except KeyError:
        return ""


def split_folders(sizes: dict[str, int], root: str, files=big_files) -> list[tuple[str, str, int]]:
    """(kind, path, bytes) items from the folder sizes of du.

    It starts with the root, and splits the biggest folder again and again: a
    folder of 5% of the used space or more, when one of its subfolders holds
    20% of it or more. A split gives the subfolders, each big file, and the
    rest of the files in the folder ("files"). A folder whose space is spread
    over many small parts (a build cache) stays one item, and so does a leaf
    (node_modules, /usr). Each byte is in one item, so the items add up."""
    children: dict[str, list[str]] = {}
    for path in sizes:
        if path != root:
            children.setdefault(os.path.dirname(path), []).append(path)
    used = sizes[root] or 1
    items = {root: ("dir", sizes[root])}

    def can_split(path: str, size: int) -> bool:
        kids = children.get(path)
        return (bool(kids) and size >= used * SPLIT_MIN and path not in LEAF_PATHS
                and os.path.basename(path) not in LEAF_NAMES and max(sizes[k] for k in kids) >= size * SPLIT_PART)

    for _ in range(40):
        open_ = [(size, path) for path, (kind, size) in items.items() if kind == "dir" and can_split(path, size)]
        if not open_:
            break
        size, path = max(open_)
        del items[path]
        rest = size
        for kid in children[path]:
            items[kid] = ("dir", sizes[kid])
            rest -= sizes[kid]
        for file, fsize in files(path, used * FILE_MIN):
            items[file] = ("file", fsize)
            rest -= fsize
        if rest > 0:
            items[path] = ("files", rest)
    return sorted(((kind, path, size) for path, (kind, size) in items.items()), key=lambda i: -i[2])


def disk(root: str = "/", top: int = 10, du=du_lines, docker=docker_df, files=big_files, home=None) -> dict:
    start = time.monotonic()
    docker_rows: list = []
    worker = threading.Thread(target=lambda: docker_rows.append(docker()), daemon=True)
    worker.start()
    try:
        lines, complete = du(root)
    except subprocess.TimeoutExpired:
        return {"error": f"the scan of the disk took more than {int(DU_TIMEOUT)} s"}
    sizes = {}
    for line in lines:
        size, _, path = line.partition("\t")
        if size.isdigit() and path:
            sizes[path] = int(size)
    if root not in sizes:
        return {"error": "du gave no size for " + root}
    home = home_of_user() if home is None else home
    show = lambda p: "~" + p[len(home):] if home and (p == home or p.startswith(home + "/")) else p
    items = split_folders(sizes, root, files)
    st = os.statvfs(root)
    worker.join(60)
    rest = items[top:]
    return {
        "total": st.f_blocks * st.f_frsize, "used": (st.f_blocks - st.f_bfree) * st.f_frsize,
        "avail": st.f_bavail * st.f_frsize, "scanned": sizes[root],
        "items": [{"kind": kind, "path": show(path), "bytes": size} for kind, path, size in items[:top]],
        "rest": {"count": len(rest), "bytes": sum(size for _, _, size in rest)},
        "docker": docker_rows[0] if docker_rows else None,
        "complete": complete and os.geteuid() == 0,
        "seconds": round(time.monotonic() - start, 1),
    }


def main(args: list[str]) -> None:
    if args[:1] == ["disk"]:
        print(json.dumps(disk()))
        return
    if args[:1] not in (["cpu"], ["mem"]):
        print(json.dumps(collect()))
        return
    stream, default = (cpu_stream, 1.0) if args[0] == "cpu" else (memory_stream, 2.0)
    interval = max(0.5, float(args[1])) if len(args) > 1 else default
    duration = min(600.0, float(args[2])) if len(args) > 2 else 300.0
    try:
        for reading in stream(interval=interval, duration=duration):
            print(json.dumps(reading), flush=True)
    except BrokenPipeError:
        # The portal closed the stream: the card closed.
        os._exit(0)


if __name__ == "__main__":
    main(sys.argv[1:])
