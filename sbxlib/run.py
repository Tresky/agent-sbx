"""One place that starts processes, so tests can replace it."""
from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass


class CommandError(RuntimeError):
    def __init__(self, argv, code, stderr=""):
        self.argv, self.code, self.stderr = argv, code, stderr
        super().__init__(f"exit {code}: {shlex.join(argv)}" + (f"\n{stderr.strip()}" if stderr else ""))


@dataclass
class Result:
    code: int
    stdout: str = ""
    stderr: str = ""


class Runner:
    """`responder`, when given, REPLACES process execution: it receives
    (argv, input) and returns a Result, a str (stdout), or None.

    `capture` is True (stdout and stderr), False (neither), or "stdout": the
    command can still prompt on the terminal through stderr and stdin."""

    def __init__(self, responder=None, verbose=False):
        self.responder = responder
        self.verbose = verbose
        self.calls: list[list[str]] = []

    def run(self, argv: list[str], *, input: bytes | None = None, capture: bool | str = True,
            check: bool = True, timeout: float | None = None) -> Result:
        self.calls.append(list(argv))
        if self.verbose:
            print(f"+ {shlex.join(argv)}")
        if self.responder is not None:
            got = self.responder(argv, input)
            result = got if isinstance(got, Result) else Result(0, got or "")
        else:
            try:
                done = subprocess.run(argv, input=input, timeout=timeout,
                                      stdout=subprocess.PIPE if capture else None,
                                      stderr=subprocess.PIPE if capture is True else None)
            except FileNotFoundError:
                raise CommandError(argv, 127, f"{argv[0]}: command not found") from None
            except subprocess.TimeoutExpired:
                raise CommandError(argv, 124, "timeout") from None
            result = Result(done.returncode,
                            (done.stdout or b"").decode(errors="replace"),
                            (done.stderr or b"").decode(errors="replace"))
        if check and result.code != 0:
            raise CommandError(argv, result.code, result.stderr)
        return result

    def lines(self, argv: list[str], *, input: bytes | None = None) -> "Lines":
        """A process whose stdout comes one line at a time, for as long as it
        runs. Close the result to stop the process. With a responder, the lines
        are the responder's stdout."""
        self.calls.append(list(argv))
        if self.responder is not None:
            got = self.responder(argv, input)
            text = got.stdout if isinstance(got, Result) else (got or "")
            return Lines(iter(text.splitlines(keepends=True)), lambda: None)
        try:
            proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True)
        except FileNotFoundError:
            raise CommandError(argv, 127, f"{argv[0]}: command not found") from None
        try:
            proc.stdin.write((input or b"").decode())
            proc.stdin.close()
        except BrokenPipeError:
            pass

        def close():
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            proc.stdout.close()
        return Lines(iter(proc.stdout), close)


class Lines:
    """The lines of Runner.lines: iterate them, then close."""

    def __init__(self, it, close):
        self._it, self.close = it, close

    def __iter__(self):
        return self._it
