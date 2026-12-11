"""sbxlib/shares.py: the listing of ~/share that the portal shows. The probe
runs for real here, in a folder of its own; the parse is fed what an agent
could print in its place."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sbxlib import shares

BASE = "https://sbx-lab.sbx.internal:7777/"


class ProbeTest(unittest.TestCase):
    def test_the_probe_lists_the_folder_as_sbx_files_serves_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            share = home / "share"
            share.mkdir()
            (home / "map.html").write_text("<p>hi</p>")
            (share / "map.html").symlink_to(home / "map.html")
            (share / "report 1.pdf").write_bytes(b"%PDF-1.7" + b"x" * 100)
            (share / "gone.png").symlink_to(home / "missing.png")
            (share / "site").mkdir()
            (share / ".env").write_text("SECRET=1")
            done = subprocess.run([sys.executable, "-"], input=shares.PROBE, capture_output=True, text=True,
                                  env=dict(os.environ, HOME=str(home)), timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        got = shares.parse(done.stdout, BASE)
        self.assertTrue(got["exists"])
        by = {e["name"]: e for e in got["entries"]}
        self.assertEqual(sorted(by), ["gone.png", "map.html", "report 1.pdf", "site"], "a dotfile is hidden")
        self.assertEqual(by["map.html"]["link"], str(home / "map.html"))
        self.assertEqual((by["map.html"]["kind"], by["map.html"]["size"]), ("page", 9))
        self.assertEqual(by["report 1.pdf"]["url"], BASE + "report%201.pdf")
        self.assertIsNone(by["report 1.pdf"]["link"], "a copy")
        self.assertTrue(by["gone.png"]["broken"])
        self.assertEqual((by["site"]["kind"], by["site"]["url"], by["site"]["size"]), ("folder", BASE + "site/", None))
        self.assertEqual(got["total"], 4)

    def test_no_folder_is_an_empty_listing(self):
        with tempfile.TemporaryDirectory() as tmp:
            done = subprocess.run([sys.executable, "-"], input=shares.PROBE, capture_output=True, text=True,
                                  env=dict(os.environ, HOME=tmp), timeout=30)
        got = shares.parse(done.stdout, BASE)
        self.assertEqual((got["exists"], got["entries"], got["total"]), (False, [], 0))


class ParseTest(unittest.TestCase):
    def test_each_value_from_the_sandbox_is_checked(self):
        raw = {"exists": True, "total": "many", "server": "active; rm -rf /", "entries": [
            {"name": "../../etc/passwd", "dir": False},
            {"name": ".ssh", "dir": True},
            {"name": "a\nb.txt"},
            {"name": "", "dir": False},
            {"name": 7},
            "not an entry",
            {"name": "x" * 256},
            {"name": '"><img src=x onerror=alert(1)>.html', "dir": "yes", "size": -5, "mtime": True,
             "link": "/home/dev/\x1b[31mred"},
            {"name": "ok.CSV", "dir": False, "size": 12, "mtime": 1700000000},
        ]}
        got = shares.parse("noise before\n" + json.dumps(raw), BASE)
        self.assertEqual([e["name"] for e in got["entries"]], ['"><img src=x onerror=alert(1)>.html', "ok.CSV"])
        odd, ok = got["entries"]
        self.assertEqual(odd["url"], BASE + "%22%3E%3Cimg%20src%3Dx%20onerror%3Dalert%281%29%3E.html")
        self.assertEqual((odd["kind"], odd["size"], odd["mtime"]), ("page", None, None), "only True is a folder")
        self.assertEqual(odd["link"], "/home/dev/?[31mred")
        self.assertEqual((ok["kind"], ok["size"], ok["mtime"]), ("text", 12, 1700000000))
        self.assertEqual((got["server"], got["total"]), ("unknown", 2))

    def test_no_listing_is_an_error(self):
        for text in ("", "zsh: command not found: python3", "[1, 2]"):
            with self.subTest(text=text), self.assertRaises(shares.ShareError):
                shares.parse(text, BASE)

    def test_the_list_stops_at_the_limit(self):
        raw = {"exists": True, "total": 900, "entries": [{"name": f"f{i}.txt"} for i in range(600)]}
        got = shares.parse(json.dumps(raw), BASE)
        self.assertEqual((len(got["entries"]), got["total"]), (shares.MAX_ENTRIES, 900))

    def test_kinds(self):
        for name, is_dir, kind in (("a.PNG", False, "image"), ("a.svg", False, "image"), ("index.htm", False, "page"),
                                   ("a.pdf", False, "pdf"), ("a.mp4", False, "video"), ("a.md", False, "text"),
                                   ("Makefile", False, "other"), ("a.bin", False, "other"), ("a.png", True, "folder")):
            with self.subTest(name=name):
                self.assertEqual(shares.kind_of(name, is_dir), kind)


class TextTest(unittest.TestCase):
    def test_the_command_quotes_the_name_and_refuses_a_path(self):
        self.assertEqual(shares.text_command("my notes.md"), f"head -c {shares.MAX_TEXT + 1} -- ~/share/'my notes.md'")
        self.assertEqual(shares.text_command("=x;rm -rf ~"), f"head -c {shares.MAX_TEXT + 1} -- ~/share/'=x;rm -rf ~'")
        for name in ("../.ssh/id_ed25519", ".env", "a/b", "", None, "a\nb"):
            with self.subTest(name=name), self.assertRaises(shares.ShareError):
                shares.text_command(name)

    def test_the_reply_cuts_long_text_and_refuses_binary(self):
        self.assertEqual(shares.text_reply("hi\n"), {"text": "hi\n", "truncated": False})
        long = shares.text_reply("é" * shares.MAX_TEXT)
        self.assertTrue(long["truncated"])
        self.assertLessEqual(len(long["text"].encode()), shares.MAX_TEXT + 3)
        with self.assertRaises(shares.ShareError):
            shares.text_reply("PNG\x00\x00")


if __name__ == "__main__":
    unittest.main()
