"""guesttop.py: the top memory users of a sandbox, read from a fake /proc."""
import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sbxlib import guesttop

CID = "a" * 64


class ProgramTest(unittest.TestCase):
    def test_a_plain_program_is_its_name(self):
        self.assertEqual(guesttop.program("postgres", ["postgres: checkpointer", ""]), "postgres")

    def test_an_interpreter_adds_its_script(self):
        self.assertEqual(guesttop.program("node", ["node", "/home/dev/code/app/node_modules/.bin/vite", "--port", "3000"]),
                         "node vite")
        self.assertEqual(guesttop.program("node", ["node", "--max-old-space-size=4096",
                                                 "/usr/lib/node_modules/@anthropic-ai/claude-code/cli.js"]),
                         "node claude-code")
        self.assertEqual(guesttop.program("node", ["node", "-r", "dotenv/config", "server.js"]), "node server")
        self.assertEqual(guesttop.program("ruby3.3", ["ruby3.3", "bin/rails", "server"]), "ruby3.3 rails")
        self.assertEqual(guesttop.program("python3", ["python3", "-m", "http.server", "8000"]), "python3 -m http.server")
        self.assertEqual(guesttop.program("java", ["java", "-Xmx1g", "-cp", "/opt/g.jar",
                                                 "org.gradle.launcher.daemon.bootstrap.GradleDaemon"]),
                         "java GradleDaemon")
        self.assertEqual(guesttop.program("bun", ["bun", "run", "dev"]), "bun dev")

    def test_code_on_the_command_line_is_never_shown(self):
        self.assertEqual(guesttop.program("python3", ["python3", "-c", "print('ghp_secret')"]), "python3 -c")
        self.assertEqual(guesttop.program("node", ["node", "-e", "fetch('x', {token: 'abc'})"]), "node -e")

    def test_a_cut_name_and_a_version_name_take_the_file_name(self):
        self.assertEqual(guesttop.program("containerd-shim", ["/usr/bin/containerd-shim-runc-v2", "-namespace", "moby"]),
                         "containerd-shim-runc-v2")
        self.assertEqual(guesttop.program("2.1.40", ["/home/dev/.local/share/claude/versions/2.1.40"]), "claude")


def write(root: Path, rel: str, text: str):
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


def proc_entry(root: Path, pid: int, comm: str, argv: list[str], rss_kb: int | None, pss_kb: int | None = None,
               cgroup: str = "0::/user.slice/user-1000.slice/session-1.scope"):
    base = f"{pid}"
    write(root, f"{base}/comm", comm + "\n")
    write(root, f"{base}/cmdline", "\0".join(argv) + "\0")
    write(root, f"{base}/cgroup", cgroup + "\n")
    write(root, f"{base}/status", f"Name:\t{comm}\n" + (f"VmRSS:\t{rss_kb} kB\n" if rss_kb is not None else ""))
    if pss_kb is not None:
        write(root, f"{base}/smaps_rollup", f"00400000-7fff [rollup]\nRss: {rss_kb} kB\nPss: {pss_kb} kB\n")


class CollectTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.proc = Path(self._tmp.name)
        write(self.proc, "meminfo", "MemTotal:  8000000 kB\nMemFree:  1000000 kB\nMemAvailable: 5000000 kB\n"
                                    "Buffers:  100000 kB\nCached:  3000000 kB\nShmem:  200000 kB\n"
                                    "SReclaimable:  100000 kB\nSwapTotal: 0 kB\nSwapFree: 0 kB\n")
        write(self.proc, "pressure/memory", "some avg10=2.50 avg60=1.00 avg300=0.20 total=123\n"
                                            "full avg10=0.40 avg60=0.10 avg300=0.00 total=45\n")
        write(self.proc, "self/status", "VmRSS: 1 kB\n")     # not a pid: skipped
        proc_entry(self.proc, 2, "kthreadd", [], None)        # a kernel thread: no VmRSS
        proc_entry(self.proc, 100, "claude", ["claude"], 900_000, 800_000)
        proc_entry(self.proc, 101, "claude", ["claude", "--resume"], 500_000, 400_000)
        proc_entry(self.proc, 200, "node", ["node", "/srv/app/node_modules/.bin/vite"], 300_000, 250_000)
        # A root process, read without root: no smaps_rollup, so the RSS.
        proc_entry(self.proc, 300, "dockerd", ["/usr/bin/dockerd"], 120_000)
        cg = f"0::/system.slice/docker-{CID}.scope"
        proc_entry(self.proc, 400, "postgres", ["postgres"], 200_000, 150_000, cg)
        proc_entry(self.proc, 401, "postgres", ["postgres: writer"], 60_000, 20_000, cg)
        proc_entry(self.proc, 402, "bash", ["bash"], 4_000, 3_000, cg)
        for i in range(12):
            proc_entry(self.proc, 1000 + i, f"tool{i}", [f"tool{i}"], 1_000 + i, 1_000 + i)

    def tearDown(self):
        self._tmp.cleanup()

    def collect(self, **kw):
        return guesttop.collect(str(self.proc), names=lambda: {CID: "app-db-1"}, **kw)

    def test_the_groups_add_their_pss_and_sort_by_size(self):
        out = self.collect()
        first = out["items"][0]
        self.assertEqual((first["name"], first["count"], first["bytes"], first["estimated"]),
                         ("claude", 2, 1_200_000 * 1024, False))
        names = [i["name"] for i in out["items"]]
        self.assertEqual(names[:4], ["claude", "node vite", "app-db-1", "dockerd"])
        self.assertEqual(len(out["items"]), 10)
        self.assertNotIn("kthreadd", names)

    def test_a_container_is_one_item_that_names_its_programs(self):
        db = next(i for i in self.collect()["items"] if i["kind"] == "container")
        self.assertEqual((db["name"], db["count"], db["bytes"]), ("app-db-1", 3, 173_000 * 1024))
        self.assertEqual(db["detail"], "postgres, bash")

    def test_an_unreadable_pss_falls_back_to_the_rss_and_says_so(self):
        out = self.collect()
        dockerd = next(i for i in out["items"] if i["name"] == "dockerd")
        self.assertEqual((dockerd["bytes"], dockerd["estimated"]), (120_000 * 1024, True))
        self.assertFalse(out["pss"])

    def test_the_rest_is_summed(self):
        out = self.collect(top=3)
        self.assertEqual(len(out["items"]), 3)
        # dockerd, then the 12 tools: 13 groups beyond the top 3.
        self.assertEqual(out["rest"]["groups"], 13)
        self.assertEqual(out["rest"]["bytes"], (120_000 + sum(1_000 + i for i in range(12))) * 1024)

    def test_the_totals_and_the_pressure(self):
        out = self.collect()
        self.assertEqual((out["total"], out["available"], out["free"]), (8_000_000 * 1024, 5_000_000 * 1024, 1_000_000 * 1024))
        self.assertEqual(out["cache"], (3_000_000 + 100_000 + 100_000 - 200_000) * 1024)
        self.assertEqual(out["pressure"], {"some": {"avg10": 2.5, "avg60": 1.0}, "full": {"avg10": 0.4, "avg60": 0.1}})

    def test_no_pressure_file_gives_none(self):
        (self.proc / "pressure" / "memory").unlink()
        self.assertIsNone(self.collect()["pressure"])

    def test_docker_is_asked_only_when_a_container_runs(self):
        asked = []
        for pid in (400, 401, 402):
            for f in (self.proc / str(pid)).iterdir():
                f.unlink()
            (self.proc / str(pid)).rmdir()
        guesttop.collect(str(self.proc), names=lambda: asked.append(1) or {})
        self.assertEqual(asked, [])


def stat_line(pid: int, comm: str, ticks: int, start: int = 100) -> str:
    # Fields 3 to 22 after the name: state, ppid ... utime (14), stime (15) ... starttime (22).
    rest = ["S"] + ["0"] * 10 + [str(ticks - ticks // 4), str(ticks // 4)] + ["0"] * 6 + [str(start)] + ["0"] * 5
    return f"{pid} ({comm}) " + " ".join(rest) + "\n"


class CpuTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.proc = Path(self._tmp.name)
        write(self.proc, "loadavg", "2.10 1.80 1.20 3/400 9999\n")
        write(self.proc, "pressure/cpu", "some avg10=12.00 avg60=4.00 avg300=1.00 total=9\n")
        self.put_stat(user=1000, system=200, idle=2800)
        # pid, comm, argv, cgroup, ticks before, ticks after
        self.procs = [
            (100, "node", ["node", "/srv/app/node_modules/.bin/vite"], "", 100, 400),
            (101, "claude", ["claude"], "", 50, 150),
            (102, "kworker/0:1-events", [], "", 10, 30),
            (103, "postgres", ["postgres"], f"0::/system.slice/docker-{CID}.scope", 0, 100),
            (104, "sleepy", ["sleepy"], "", 70, 70),
            (105, "tmux: server (1)", ["tmux"], "", 5, 25),
        ]
        for pid, comm, argv, cg, before, _ in self.procs:
            write(self.proc, f"{pid}/stat", stat_line(pid, comm, before))
            write(self.proc, f"{pid}/comm", comm + "\n")
            write(self.proc, f"{pid}/cmdline", "\0".join(argv) + ("\0" if argv else ""))
            write(self.proc, f"{pid}/cgroup", (cg or "0::/user.slice") + "\n")

    def tearDown(self):
        self._tmp.cleanup()

    def put_stat(self, user, system, idle, iowait=0, steal=0):
        write(self.proc, "stat", f"cpu  {user} 0 {system} {idle} {iowait} 0 0 {steal} 0 0\n"
                                 f"cpu0 0 0 0 0 0 0 0 0 0 0\ncpu1 0 0 0 0 0 0 0 0 0 0\nintr 1 2 3\n")

    def advance(self, _seconds):
        # One interval: the sandbox used 1000 more ticks, and a process started (pid 900).
        self.put_stat(user=1700, system=400, idle=2900, iowait=0, steal=0)
        for pid, comm, _, _, _, after in self.procs:
            write(self.proc, f"{pid}/stat", stat_line(pid, comm, after))
        write(self.proc, "900/stat", stat_line(900, "cargo", 50, start=5000))
        write(self.proc, "900/comm", "cargo\n")
        write(self.proc, "900/cmdline", "cargo\0build\0")
        write(self.proc, "900/cgroup", "0::/user.slice\n")

    def test_the_times_of_proc_stat(self):
        total, split, ncpu = guesttop.cpu_times(str(self.proc))
        self.assertEqual((total, ncpu), (4000, 2))
        self.assertEqual(split, {"user": 1000, "system": 200, "iowait": 0, "steal": 0, "idle": 2800})

    def test_a_name_with_spaces_and_parentheses_is_read(self):
        ticks = guesttop.process_ticks(str(self.proc))
        self.assertEqual(ticks[("105", 100)], 5)

    def test_one_reading_shares_the_ticks_of_the_interval(self):
        stream = guesttop.cpu_stream(str(self.proc), names=lambda: {CID: "app-db-1"}, sleep=self.advance)
        r = next(stream)
        got = {i["name"]: round(i["share"], 3) for i in r["items"]}
        self.assertEqual(got, {"node vite": 0.3, "claude": 0.1, "app-db-1": 0.1, "cargo": 0.05,
                               "[kworker]": 0.02, "tmux: server (1)": 0.02})
        self.assertEqual(r["items"][0]["name"], "node vite")
        self.assertNotIn("sleepy", got)       # no CPU in the interval
        self.assertEqual((r["ncpu"], r["load"]), (2, [2.1, 1.8, 1.2]))
        self.assertEqual({k: round(v, 3) for k, v in r["split"].items()},
                         {"user": 0.7, "system": 0.2, "iowait": 0.0, "steal": 0.0, "idle": 0.1})
        self.assertEqual(r["pressure"], {"some": {"avg10": 12.0, "avg60": 4.0}})
        db = next(i for i in r["items"] if i["kind"] == "container")
        self.assertEqual(db["detail"], "postgres")

    def test_the_rest_is_summed(self):
        r = next(guesttop.cpu_stream(str(self.proc), top=2, names=dict, sleep=self.advance))
        self.assertEqual(len(r["items"]), 2)
        self.assertEqual((r["rest"]["groups"], round(r["rest"]["share"], 3)), (4, 0.19))


class MemoryStreamTest(unittest.TestCase):
    def test_a_reading_at_once_then_each_interval_until_the_end(self):
        with tempfile.TemporaryDirectory() as tmp:
            proc = Path(tmp)
            write(proc, "meminfo", "MemTotal: 1000 kB\nMemAvailable: 400 kB\n")
            clock = [0.0]
            slept = []

            def sleep(seconds):
                slept.append(seconds)
                clock[0] += seconds
            with mock.patch.object(guesttop.time, "monotonic", side_effect=lambda: clock[0]):
                readings = list(guesttop.memory_stream(str(proc), interval=2, duration=7, sleep=sleep))
        self.assertEqual(len(readings), 4)        # at 0, 2, 4 and 6 seconds
        self.assertEqual(slept, [2, 2, 2])
        self.assertEqual(readings[0]["total"], 1000 * 1024)


G = 10 ** 9
# du -x / sizes of a sandbox with 40 GB in use.
SIZES = {
    "/": 40 * G, "/usr": 6 * G, "/usr/lib": 4 * G, "/var": 14 * G, "/var/lib": 13 * G,
    "/var/lib/docker": 12 * G, "/var/lib/docker/overlay2": 11 * G, "/var/log": 1 * G,
    "/home": 15 * G, "/home/dev": 15 * G, "/home/dev/code": 9 * G, "/home/dev/code/myapp": 8 * G,
    "/home/dev/code/myapp/node_modules": 5 * G, "/home/dev/code/myapp/node_modules/next": 2 * G,
    "/home/dev/code/myapp/.git": 2 * G, "/home/dev/code/other": 1 * G,
    "/home/dev/.cache": 5 * G, "/home/dev/.cache/go-build": 4 * G,
    **{f"/home/dev/.cache/go-build/{i:02x}": 4 * G // 256 for i in range(256)},
    "/etc": G // 100,
}


def du(sizes):
    return lambda root: ([f"{size}\t{path}" for path, size in sizes.items()] + [""], True)


class DiskTest(unittest.TestCase):
    def files(self, folder, at_least):
        return [("/swap.img", 4 * G)] if folder == "/" else []

    def test_the_biggest_folders_split_until_the_space_shows(self):
        items = {path: (kind, size) for kind, path, size in split_of(SIZES, self.files)}
        # Leaves: Docker's store, node_modules, .git, /usr.
        for leaf in ("/var/lib/docker", "/home/dev/code/myapp/node_modules", "/home/dev/code/myapp/.git", "/usr"):
            self.assertEqual(items[leaf][0], "dir", leaf)
        self.assertNotIn("/var/lib/docker/overlay2", items)
        self.assertNotIn("/home/dev/code/myapp/node_modules/next", items)
        # A build cache spread over many small folders stays one item.
        self.assertEqual(items["/home/dev/.cache/go-build"], ("dir", 4 * G))
        self.assertNotIn("/home/dev/.cache/go-build/00", items)
        # A big file at the top is its own item; the rest of the files there is one item.
        self.assertEqual(items["/swap.img"], ("file", 4 * G))
        self.assertEqual(items["/"][0], "files")
        # Each byte is in one item.
        self.assertEqual(sum(size for _, size in items.values()), 40 * G)

    def test_the_scan_names_the_home_with_a_tilde_and_adds_docker(self):
        rows = [{"type": "Build Cache", "count": 40, "active": 0, "bytes": 3 * G, "reclaimable": 3 * G}]
        out = guesttop.disk("/", top=5, du=du(SIZES), docker=lambda: rows, files=self.files, home="/home/dev")
        paths = [i["path"] for i in out["items"]]
        self.assertEqual(paths[0], "/var/lib/docker")
        self.assertIn("~/code/myapp/node_modules", paths)
        self.assertEqual((len(out["items"]), out["scanned"], out["docker"]), (5, 40 * G, rows))
        self.assertEqual(out["rest"]["bytes"], 40 * G - sum(i["bytes"] for i in out["items"]))
        self.assertGreater(out["total"], 0)       # os.statvfs of this machine's /

    def test_a_scan_without_a_size_for_the_root_is_an_error(self):
        out = guesttop.disk("/", du=lambda root: (["5\t/etc"], False), docker=lambda: None, files=self.files)
        self.assertIn("error", out)

    def test_dockers_sizes(self):
        self.assertEqual(guesttop.docker_bytes("2.3GB"), 2_300_000_000)
        self.assertEqual(guesttop.docker_bytes("1.2GB (52%)"), 1_200_000_000)
        self.assertEqual(guesttop.docker_bytes("512kB"), 512_000)
        self.assertEqual(guesttop.docker_bytes("0B"), 0)
        self.assertIsNone(guesttop.docker_bytes("lots"))


def split_of(sizes, files):
    return guesttop.split_folders(sizes, "/", files)


class StandAloneTest(unittest.TestCase):
    def test_it_imports_the_standard_library_only(self):
        # The portal sends the file alone: an import of sbxlib fails in the sandbox.
        tree = ast.parse(Path(guesttop.__file__).read_text())
        mods = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                mods |= {a.name.split(".")[0] for a in node.names}
            elif isinstance(node, ast.ImportFrom):
                self.assertEqual(node.level, 0)
                mods.add(node.module.split(".")[0])
        self.assertLessEqual(mods, {"__future__", "json", "os", "pwd", "re", "shutil", "subprocess", "sys", "threading", "time"})

    @unittest.skipUnless(os.path.exists("/proc/self/smaps_rollup"), "needs Linux")
    def test_it_runs_as_the_portal_runs_it(self):
        done = subprocess.run([sys.executable, "-I", "-c", Path(guesttop.__file__).read_text()],
                              capture_output=True, text=True, check=True)
        out = json.loads(done.stdout)
        self.assertGreater(out["total"], 0)
        self.assertTrue(out["items"])


if __name__ == "__main__":
    unittest.main()
