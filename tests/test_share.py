"""sbx-share (template/files/sbx-share): the command that puts a file in
~/share in the sandbox and prints its URL."""
import importlib.machinery
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path

_path = Path(__file__).resolve().parent.parent / "template/files/sbx-share"
_loader = importlib.machinery.SourceFileLoader("sbx_share", str(_path))
_spec = importlib.util.spec_from_loader("sbx_share", _loader)
share = importlib.util.module_from_spec(_spec)
sys.modules["sbx_share"] = share
_loader.exec_module(share)


class ShareTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()
        self.dir = self.home / "share"
        self.page = self.home / "work" / "map.html"
        self.page.parent.mkdir()
        self.page.write_text("<h1>v1</h1>")

    def tearDown(self):
        self._tmp.cleanup()

    def run_share(self, *paths, **kw):
        return share.share(list(map(str, paths)), self.dir, home=self.home, **kw)

    def test_a_link_follows_later_edits(self):
        [(name, dest)] = self.run_share(self.page)
        self.assertEqual(name, "map.html")
        self.assertTrue(dest.is_symlink())
        self.page.write_text("<h1>v2</h1>")
        self.assertEqual(dest.read_text(), "<h1>v2</h1>")

    def test_a_copy_does_not(self):
        [(_, dest)] = self.run_share(self.page, copy=True)
        self.page.write_text("<h1>v2</h1>")
        self.assertEqual(dest.read_text(), "<h1>v1</h1>")

    def test_sharing_again_replaces_the_entry(self):
        self.run_share(self.page, copy=True)
        [(_, dest)] = self.run_share(self.page)
        self.assertTrue(dest.is_symlink())

    def test_another_name(self):
        [(name, _)] = self.run_share(self.page, as_name="report.html")
        self.assertEqual(name, "report.html")
        with self.assertRaises(share.ShareError):
            self.run_share(self.page, self.page, as_name="x")

    def test_dotfiles_the_home_and_the_folder_itself_are_refused(self):
        hidden = self.home / "work" / ".env"
        hidden.write_text("SECRET=1")
        for bad in (hidden, self.home, self.dir.parent):
            with self.subTest(bad=bad), self.assertRaises(share.ShareError):
                self.run_share(bad)
        self.dir.mkdir(exist_ok=True)
        with self.assertRaises(share.ShareError):
            self.run_share(self.dir)

    def test_a_real_folder_in_share_is_not_replaced(self):
        (self.dir / "map.html").mkdir(parents=True)
        with self.assertRaises(share.ShareError):
            self.run_share(self.page)

    def test_a_file_that_is_in_share_already_stays(self):
        self.dir.mkdir()
        inside = self.dir / "notes.txt"
        inside.write_text("x")
        [(name, dest)] = self.run_share(inside)
        self.assertEqual((name, dest.read_text(), dest.is_symlink()), ("notes.txt", "x", False))

    def test_remove_and_list(self):
        self.run_share(self.page)
        folder = self.home / "work"
        self.run_share(folder, as_name="all-work")
        listed = share.entries(self.dir)
        self.assertEqual([n for n, _, _ in listed], ["all-work", "map.html"])
        self.assertEqual(listed[0][2], True)
        share.remove(["map.html", "all-work"], self.dir)
        self.assertTrue(self.page.exists())
        self.assertEqual(share.entries(self.dir), [])
        with self.assertRaises(share.ShareError):
            share.remove(["map.html"], self.dir)

    def test_the_url(self):
        facts_file = self.home / "sandbox.env"
        facts_file.write_text("# sbx\nSBX_FQDN=sbx-lab.sbx.internal\nSBX_FILES_PORT=7777\n")
        base = share.base_url(share.read_facts(str(facts_file)), https=True)
        self.assertEqual(base, "https://sbx-lab.sbx.internal:7777/")
        self.assertEqual(share.url_for(base, "my map.html", False), base + "my%20map.html")
        self.assertEqual(share.url_for(base, "site", True), base + "site/")
        with self.assertRaises(share.ShareError):
            share.read_facts(os.devnull + "-missing")


if __name__ == "__main__":
    unittest.main()
