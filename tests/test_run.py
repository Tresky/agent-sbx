"""Runner.lines: a real child process whose output comes one line at a time."""
import sys
import time
import unittest

from sbxlib.run import Runner


class LinesTest(unittest.TestCase):
    def test_each_line_comes_and_stdin_reaches_the_child(self):
        code = "import sys; data = sys.stdin.read(); print('got', len(data)); print('two')"
        lines = Runner().lines([sys.executable, "-c", code], input=b"abc")
        self.assertEqual(list(lines), ["got 3\n", "two\n"])
        lines.close()

    def test_close_stops_a_child_that_runs_on(self):
        code = "import time\nwhile True:\n    print('tick', flush=True)\n    time.sleep(0.05)"
        lines = Runner().lines([sys.executable, "-c", code])
        self.assertEqual(next(iter(lines)), "tick\n")
        start = time.monotonic()
        lines.close()
        self.assertLess(time.monotonic() - start, 3)

    def test_a_responder_gives_its_lines(self):
        lines = Runner(responder=lambda argv, data: "a\nb\n").lines(["ssh", "x"])
        self.assertEqual(list(lines), ["a\n", "b\n"])


if __name__ == "__main__":
    unittest.main()
