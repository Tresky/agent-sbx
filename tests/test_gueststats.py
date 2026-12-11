"""gueststats.py: the guest's own memory and disk figures, for the portal's bars."""
import os
import shutil
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from sbxlib.config import load as load_config
from sbxlib.portal import gueststats
from sbxlib.run import Result, Runner

MEMINFO = ("MemTotal:  6000000 kB\nMemFree:  1000000 kB\nMemAvailable: 4500000 kB\nBuffers:  100000 kB\n"
           "Cached:  3200000 kB\nShmem:  200000 kB\nSReclaimable:  150000 kB\n")
DF = "==sbx:df\n 64000000000 27000000000 34000000000\n"


class ParseTest(unittest.TestCase):
    def test_used_leaves_out_the_cache(self):
        self.assertEqual(gueststats.parse_meminfo(MEMINFO), {"total": 6_000_000 * 1024, "used": 1_500_000 * 1024,
                                                             "cache": 3_250_000 * 1024})

    def test_one_reply_gives_the_memory_and_the_disk(self):
        got = gueststats.parse(MEMINFO + DF)
        self.assertEqual(got["mem"]["used"], 1_500_000 * 1024)
        self.assertEqual(got["disk"], {"total": 64_000_000_000, "used": 27_000_000_000, "avail": 34_000_000_000})

    def test_a_wrong_df_line_gives_no_disk(self):
        for df in ("", "==sbx:df\n", "==sbx:df\nSize Used Avail\n", "==sbx:df\n0 0 0\n", "==sbx:df\n10 30 30\n"):
            self.assertIsNone(gueststats.parse(MEMINFO + df)["disk"], df)

    def test_the_cache_never_takes_the_bar_past_full(self):
        text = "MemTotal: 1000 kB\nMemAvailable: 100 kB\nCached: 5000 kB\n"
        got = gueststats.parse_meminfo(text)
        self.assertEqual((got["used"], got["cache"]), (900 * 1024, 100 * 1024))

    @unittest.skipUnless(shutil.which("zsh"), "no zsh")
    def test_zsh_runs_the_whole_command(self):
        # The login shell of a sandbox is zsh. A bare "==sbx:df" made zsh stop
        # the line, so the bars lost the guest's figures. Off Linux, the cat
        # and the df fail, but the marker must still come out.
        done = subprocess.run(["zsh", "-f", "-c", gueststats.COMMAND], capture_output=True, text=True)
        self.assertIn("==sbx:df\n", done.stdout)
        self.assertNotIn("not found", done.stderr)

    def test_a_wrong_reply_gives_none(self):
        for text in ("", "MemTotal: 1000 kB\n", "MemTotal: 1000 kB\nMemAvailable: 2000 kB\n", "Traceback"):
            self.assertIsNone(gueststats.parse_meminfo(text), text)


class GuestStatsTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        home = Path(self._tmp.name)
        (home / "config.toml").write_text('pve_api = "https://192.168.1.10:8006"\n'
                                          'pve_token_command = ["true"]\npve_fingerprint = "00"\n')
        self.env = mock.patch.dict(os.environ, {"SBX_CONFIG_DIR": str(home)})
        self.env.start()
        self.cfg = load_config()
        self.calls = []
        self.answers = {}

        def responder(argv, data):
            self.calls.append(list(argv))
            host = next(a for a in argv if "@" in a)
            return self.answers.get(host.split("@")[1].split(".")[0], Result(255, "", "no route"))
        self.runner = Runner(responder=responder)

    def tearDown(self):
        self.env.stop()
        self._tmp.cleanup()

    def test_the_first_read_answers_and_a_fresh_answer_is_not_read_again(self):
        self.answers["sbx-lab"] = MEMINFO + DF
        gm = gueststats.GuestStats()
        got = gm.figures(self.cfg, self.runner, ["sbx-lab", "sbx-down"])
        self.assertEqual(set(got), {"sbx-lab"})
        self.assertEqual(got["sbx-lab"]["mem"]["used"], 1_500_000 * 1024)
        self.assertEqual(got["sbx-lab"]["disk"]["used"], 27_000_000_000)
        self.assertEqual(len(self.calls), 2)
        gm.figures(self.cfg, self.runner, ["sbx-lab", "sbx-down"])
        self.assertEqual(len(self.calls), 2)
        # One connection stays open: the reads share it.
        argv = self.calls[0]
        self.assertIn("ControlMaster=auto", argv)
        self.assertEqual(argv[-2:], ["--", gueststats.COMMAND])
        self.assertLess(argv.index("ControlMaster=auto"), argv.index("--"))

    def test_an_old_answer_is_shown_while_a_new_read_runs(self):
        self.answers["sbx-lab"] = MEMINFO
        gm = gueststats.GuestStats()
        gm.figures(self.cfg, self.runner, ["sbx-lab"])
        gate = threading.Event()
        slow = Runner(responder=lambda argv, data: gate.wait(5) and MEMINFO.replace("4500000", "500000"))
        with mock.patch.object(gueststats.time, "monotonic", return_value=gueststats.time.monotonic() + 30):
            got = gm.figures(self.cfg, slow, ["sbx-lab"])
        self.assertEqual(got["sbx-lab"]["mem"]["used"], 1_500_000 * 1024)     # the old answer, at once
        gate.set()

    def test_a_read_that_raises_counts_as_no_answer(self):
        def boom(argv, data):
            raise OSError("ssh is gone")
        got = gueststats.GuestStats().figures(self.cfg, Runner(responder=boom), ["sbx-lab"])
        self.assertEqual(got, {})


if __name__ == "__main__":
    unittest.main()
