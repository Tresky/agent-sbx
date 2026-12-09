"""Rex as a second backend: the hosts on the Mac (sbxlib/rex.py), the choice
of apps (sbxlib/backends.py), the `backends` setting, and the pane layout
through `rex -S <host>` (layout.Rex). The fake CLI answers with the JSON
shapes of Rex 1.0.0-preview."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sbxlib import backends, layout, rex
from sbxlib.config import ConfigError, load
from sbxlib.run import Result

from .test_layout import MYAPP


class FakeHostsCli:
    """`rex hosts ...` on the Mac. A host is a label (at ssh://dev@<label>), or
    (label, address) for a label that the Rex app chose. sbx never adds one."""

    def __init__(self, hosts=()):
        self.hosts = [h if isinstance(h, tuple) else (h, f"ssh://dev@{h}") for h in hosts]
        self.calls = []

    def run(self, argv, *, input=None, check=True, capture=True, timeout=None):
        assert argv[0] == "rex", argv
        args = argv[1:]
        self.calls.append(args)
        if args[:3] == ["hosts", "list", "--json"]:
            hosts = [{"host": {"id": f"host:{n}", "label": n, "endpoints": [e]}, "from": "home"}
                     for n, e in self.hosts]
            return Result(0, json.dumps({"home": {"label": ""}, "hosts": hosts, "warnings": []}), "")
        if args[:2] == ["hosts", "remove"]:
            if args[2] not in [n for n, _ in self.hosts]:
                return Result(1, "", f'Error: no host has that label: "{args[2]}"\n')
            self.hosts = [h for h in self.hosts if h[0] != args[2]]
            return Result(0, f"Removed {args[2]}.\n", "")
        raise AssertionError(f"unexpected rex call {args}")


class Hosts(unittest.TestCase):
    def setUp(self):
        patch = mock.patch("sbxlib.rex.command", return_value="rex")
        patch.start()
        self.addCleanup(patch.stop)

    def test_find_by_the_label_or_by_the_address(self):
        # The app took "sshsbx-a" because the name was in use; the address still names sbx-a.
        fake = FakeHostsCli([("sshsbx-a", "ssh://dev@sbx-a"), "sbx-b", ("c", "ssh://dev@sbx-c.example:22"),
                             ("d", "https://sbx-d")])
        self.assertEqual(rex.find(fake, "sbx-a")["label"], "sshsbx-a")
        self.assertEqual(rex.find(fake, "sbx-b")["label"], "sbx-b")
        for other in ("sbx-c", "sbx-d", "sbx-e"):
            self.assertIsNone(rex.find(fake, other), other)

    def test_remove_takes_the_label_the_app_chose_and_only_what_is_there(self):
        fake = FakeHostsCli([("sshsbx-a", "ssh://dev@sbx-a")])
        self.assertTrue(rex.remove(fake, "sbx-a"))
        self.assertFalse(rex.remove(fake, "sbx-a"))
        self.assertEqual([c for c in fake.calls if c[:2] == ["hosts", "remove"]], [["hosts", "remove", "sshsbx-a"]])

    def test_a_failure_is_no_host(self):
        class Broken:
            def run(self, argv, **kw):
                return Result(4, "", "Error: the server cannot be reached\n")
        self.assertIsNone(rex.find(Broken(), "sbx-a"))
        self.assertFalse(rex.remove(Broken(), "sbx-a"))

    def test_the_address_names_the_user(self):
        self.assertEqual(rex.endpoint("sbx-a", "dev"), "ssh://dev@sbx-a")
        self.assertIn("Add Remote Host", rex.how_to_add("sbx-a", "dev"))


class Command(unittest.TestCase):
    def test_the_environment_overrides_the_search(self):
        with mock.patch.dict(os.environ, {"SBX_REX_COMMAND": "/opt/rex/bin/rex"}):
            self.assertEqual(rex.command(), "/opt/rex/bin/rex")
        with mock.patch.dict(os.environ, {"SBX_REX_COMMAND": ""}):
            self.assertIsNone(rex.command())
            self.assertFalse(rex.available())

    def test_the_cli_inside_the_app_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            cli = Path(tmp, "Rex.app", rex.APP_CLI)
            cli.parent.mkdir(parents=True)
            cli.write_text("#!/bin/sh\n")
            cli.chmod(0o755)
            env = {k: v for k, v in os.environ.items() if k != "SBX_REX_COMMAND"}
            with mock.patch.dict(os.environ, env, clear=True), \
                 mock.patch("sbxlib.rex.shutil.which", return_value=None), \
                 mock.patch("sbxlib.rex.APPS", (str(Path(tmp, "Rex.app")),)):
                self.assertEqual(rex.command(), str(cli))


class Choice(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(backends.parse(["rex,herdr"]), ["herdr", "rex"])
        self.assertEqual(backends.parse(["rex", "herdr", "rex"]), ["herdr", "rex"])
        self.assertEqual(backends.parse(["none"]), [])
        for bad in (["none,rex"], ["tmux"], [","]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                backends.parse(bad)

    def test_choose(self):
        self.assertEqual(backends.choose(["herdr"], None), ["herdr"])
        self.assertEqual(backends.choose(["herdr"], ["rex"]), ["rex"], "--backend replaces the default")
        self.assertEqual(backends.choose(["herdr", "rex"], None, no_herdr=True), ["rex"])
        self.assertEqual(backends.choose(["herdr"], None, no_herdr=True), [])

    def test_the_setting(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp, "config.toml")
            conf.write_text('backends = ["rex", "herdr"]\n')
            self.assertEqual(load(conf).backends, ["herdr", "rex"])
            conf.write_text("backends = []\n")
            self.assertEqual(load(conf).backends, [])
            conf.write_text('backends = ["tmux"]\n')
            with self.assertRaises(ConfigError):
                load(conf)
            conf.write_text('backends = "rex"\n')
            with self.assertRaises(ConfigError):
                load(conf)
        self.assertEqual(load(Path(os.devnull)).backends, ["herdr"], "the default keeps the old behavior")


class FakeRex:
    """`rex -S ssh://dev@sbx-x --timeout 60s ...` against the sandbox's Rex server.
    Blocks get ids in order; each split records the rects, in fractions."""

    def __init__(self, sessions=()):
        self.calls = []          # (args, stdin text)
        self.sessions = list(sessions)
        self.next_id = 1
        self.rects = {}

    def run(self, argv, *, input=None, check=True, capture=True, timeout=None):
        assert argv[:5] == ["rex", "-S", "ssh://dev@sbx-x", "--timeout", "60s"], argv
        args = argv[5:]
        self.calls.append((args, (input or b"").decode()))
        return Result(0, self.answer(args), "")

    def new(self, kind):
        out = f"{kind}:{self.next_id}"
        self.next_id += 1
        return out

    def answer(self, args):
        if args == ["ls", "--json"]:
            return json.dumps({"sessions": self.sessions})
        if args[0] == "kill":
            self.sessions = [s for s in self.sessions if s["session_id"] != args[1]]
            return ""
        if args[0] == "new":
            sid, wid, bid = self.new("session"), self.new("window"), self.new("block")
            self.sessions.append({"session_id": sid, "label": args[1]})
            self.rects[bid] = (0.0, 0.0, 1.0, 1.0)
            return json.dumps({"session_id": sid, "initial_windows": [{"window_id": wid, "block_ids": [bid]}]})
        if args[0] == "split":
            opts = dict(zip(args[1::2], args[2::2]))
            src, share = opts["-b"], int(opts["--ratio"]) / 100
            assert "--focus=false" in args and "--json" in args
            x, y, w, h = self.rects[src]
            bid = self.new("block")
            if opts["--split"] == "below":
                self.rects[src], self.rects[bid] = (x, y, w, h * (1 - share)), (x, y + h * (1 - share), w, h * share)
            else:
                self.rects[src], self.rects[bid] = (x, y, w * (1 - share), h), (x + w * (1 - share), y, w * share, h)
            return json.dumps({"anchor_id": src, "block_ids": [bid]})
        if args[:2] == ["window", "inspect"]:
            # A chain of splits, as deep as the blocks: `walk` must find every leaf.
            node = None
            for bid, r in reversed(list(self.rects.items())):
                leaf = {"block_id": bid, "rect": list(r)}
                node = leaf if node is None else {"rect": [0, 0, 1, 1], "split": {"before": leaf, "after": node}}
            return json.dumps({"layers": [{"kind": "tiled", "layout": node}, {"kind": "floating"}]})
        if args[:2] == ["block", "rename"] or args[0] in ("send", "send-key"):
            return ""
        raise AssertionError(f"unexpected rex call {args}")


class RexLayout(unittest.TestCase):
    def setUp(self):
        patch = mock.patch("sbxlib.layout.time.sleep")
        patch.start()
        self.addCleanup(patch.stop)

    def driver(self, fake):
        # As sbx makes it: the address, so the build needs no host entry in the app.
        from sbxlib import cli
        from sbxlib.config import Config
        from sbxlib.vm import Vm
        with mock.patch("sbxlib.rex.command", return_value="rex"):
            h = cli._layout_driver(fake, Vm(Config(), fake, "sbx-x"), "sbx-x", "rex")
        self.assertEqual((h.command, h.server), ("rex", "ssh://dev@sbx-x"))
        return h

    def test_grid_ratios_cwds_and_check(self):
        fake = FakeRex()
        lay = layout.parse(MYAPP)
        h = self.driver(fake)
        ids = layout.build(h, lay, "/home/dev/code/myapp")
        self.assertEqual(len(ids), 8)
        new = next(a for a, _ in fake.calls if a[0] == "new")
        self.assertEqual(new, ["new", "myapp", "--window", "myapp", "--cwd", "/home/dev/code/myapp", "--json"])
        splits = [a for a, _ in fake.calls if a[0] == "split"]
        self.assertEqual(len(splits), 7)
        # Rex's --ratio is the NEW block's share, in whole percents: the bottom row keeps 50.
        self.assertEqual(splits[0][1:9], ["-s", "session:1", "-b", "block:3", "--split", "below", "--ratio", "50"])
        # The rails | compose split: rails keeps 0.5, so compose's region gets 50.
        auth = next(a for a in splits if "/home/dev/code/myapp/services/auth" in a)
        self.assertEqual(auth[auth.index("--ratio") + 1], "50")
        ui_lib = next(a for a in splits if "/home/dev/code/ui-lib/packages/core" in a)
        self.assertEqual(ui_lib[ui_lib.index("--split") + 1], "right")
        renames = {a[5] for a, _ in fake.calls if a[:2] == ["block", "rename"]}
        self.assertEqual(renames, set(lay.names))
        # A command goes in on stdin, then one Enter: the panes with a command run.
        typed = [t for a, t in fake.calls if a[0] == "send"]
        self.assertEqual(sorted(typed), ["bin/rails s", "docker compose up", "yarn build:watch"])
        self.assertEqual(len([a for a, _ in fake.calls if a[0] == "send-key" and a[-1] == "enter"]), 3)
        self.assertEqual(layout.check(h, lay, ids), [])

    def test_thirds_round_to_whole_percents_and_still_check(self):
        fake = FakeRex()
        lay = layout.parse('tab = "t"\n[[row]]\npanes = ["a", "b", "c"]\n')
        h = self.driver(fake)
        ids = layout.build(h, lay, "/c")
        ratios = [a[a.index("--ratio") + 1] for a, _ in fake.calls if a[0] == "split"]
        self.assertEqual(ratios, ["67", "50"])
        self.assertEqual(layout.check(h, lay, ids), [])

    def test_no_run_types_without_enter(self):
        fake = FakeRex()
        layout.build(self.driver(fake), layout.parse(MYAPP), "/home/dev/code/myapp", run=False)
        self.assertEqual(len([a for a, _ in fake.calls if a[0] == "send"]), 3)
        self.assertFalse([a for a, _ in fake.calls if a[0] == "send-key"])

    def test_an_existing_session_needs_replace(self):
        fake = FakeRex(sessions=[{"session_id": "session:old", "label": "myapp"},
                                 {"session_id": "session:mine", "label": "scratch"}])
        lay = layout.parse(MYAPP)
        with self.assertRaises(layout.LayoutError):
            layout.build(self.driver(fake), lay, "/home/dev/code/myapp")
        self.assertFalse([a for a, _ in fake.calls if a[0] == "new"])
        layout.build(self.driver(fake), lay, "/home/dev/code/myapp", replace=True)
        self.assertIn(["kill", "session:old"], [a for a, _ in fake.calls])
        self.assertNotIn(["kill", "session:mine"], [a for a, _ in fake.calls], "another session stays")

    def test_check_reports_a_wrong_rectangle(self):
        fake = FakeRex()
        lay = layout.parse(MYAPP)
        h = self.driver(fake)
        ids = layout.build(h, lay, "/home/dev/code/myapp")
        fake.rects[ids["caddy"]] = (0.0, 0.0, 0.1, 0.1)
        problems = layout.check(h, lay, ids)
        self.assertEqual(len(problems), 1)
        self.assertIn("caddy", problems[0])


if __name__ == "__main__":
    unittest.main()
