"""The Upgrades page's logic: version order, the pins of each template, the
tools in a sandbox, and the cache of the release pages. No network: a fake
fetcher answers for each source."""
import json
import tempfile
import unittest
from pathlib import Path

from sbxlib import templates as templates_mod, upgrades
from sbxlib.config import REPO_ROOT

LATEST = {
    "github:odin-lang/Odin": "dev-2026-12",
    "odin-wgpu:dev-2026-12": "v29.0.1.1",
    "odin-wgpu:dev-2025-11": "v27.0.2.0",
    "github:premake/premake-core": "v5.0.0",
    "go": "1.27.4",
    "github:herdrdev/herdr": "v0.9.5",
    "github:sheprd-labs/sheprd": "v20261209.1",
    "claude": "2.1.40",
}


def fake_fetch(key):
    if key not in LATEST:
        raise upgrades.UpstreamError(f"no answer for {key}")
    return LATEST[key]


class CompareTest(unittest.TestCase):
    def test_the_order_of_versions(self):
        cases = [
            ("1.27.1", "1.27.4", "older"), ("1.27.4", "1.27.4", "current"), ("go1.27.4", "1.27.4", "current"),
            ("v0.9.5", "0.9.5", "current"), ("0.9.1", "v0.9.5", "older"), ("1.28.0", "1.27.4", "newer"),
            ("dev-2025-11", "dev-2026-12", "older"), ("dev-2026-11", "dev-2026-11a", "older"),
            # A pre-release is older than its release, though it has more digits.
            ("5.0.0-beta8", "5.0.0", "older"), ("5.0.0", "5.0.0-beta8", "newer"),
            ("20261208.3", "20261209.1", "older"),
        ]
        for have, latest, want in cases:
            self.assertEqual(upgrades.compare(have, latest), want, (have, latest))


class PinsTest(unittest.TestCase):
    def defn(self, name, components, settings=None):
        return templates_mod.Definition(name=name, path=REPO_ROOT / "templates" / "local" / f"{name}.toml",
                                        components=tuple(components), settings=settings or {})

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.up = upgrades.Upstream(Path(self._tmp.name) / "cache.json", fetcher=fake_fetch)

    def tearDown(self):
        self._tmp.cleanup()

    def test_the_component_defaults_come_from_the_scripts(self):
        odin = upgrades.component_defaults()["odin"]
        self.assertEqual(set(odin), {"version", "wgpu_version", "premake_version"})

    def test_an_old_odin_pin_gets_the_new_odin_and_its_wgpu(self):
        rows = upgrades.pins({"game": self.defn("game", ["odin"], {"odin": {"version": "dev-2025-11",
                                                                             "wgpu_version": "v27.0.2.0"}})}, self.up)
        by = {r["setting"]: r for r in rows}
        self.assertEqual((by["version"]["status"], by["version"]["origin"]), ("older", "definition"))
        # The advice changes both lines: the new Odin binds to another wgpu-native.
        self.assertEqual(by["version"]["advice"],
                         '[odin]\nversion = "dev-2026-12"\nwgpu_version = "v29.0.1.1"')
        # The old pair matches, so wgpu_version on its own is current.
        self.assertEqual(by["wgpu_version"]["status"], "current")
        self.assertEqual(by["premake_version"]["status"], "older")
        self.assertIn('premake_version = "5.0.0"', by["premake_version"]["advice"])

    def test_a_wgpu_pin_that_its_odin_does_not_bind_to_is_a_mismatch(self):
        rows = upgrades.pins({"game": self.defn("game", ["odin"], {"odin": {"version": "dev-2026-12",
                                                                             "wgpu_version": "v27.0.2.0"}})}, self.up)
        (wgpu,) = [r for r in rows if r["setting"] == "wgpu_version"]
        self.assertEqual((wgpu["status"], wgpu["latest"]), ("mismatch", "v29.0.1.1"))
        self.assertEqual(wgpu["advice"], '[odin]\nwgpu_version = "v29.0.1.1"')

    def test_a_template_without_the_component_has_no_pin_row(self):
        self.assertEqual(upgrades.pins({"web": self.defn("web", ["ruby"])}, self.up), [])

    def test_a_source_that_fails_leaves_the_state_unknown(self):
        up = upgrades.Upstream(Path(self._tmp.name) / "c2.json", fetcher=lambda k: fake_fetch("nothing"))
        (row,) = upgrades.pins({"g": self.defn("g", ["go"])}, up)
        self.assertEqual(row["status"], "unknown")
        self.assertIn("no answer", row["error"])


class ToolsTest(unittest.TestCase):
    PROBE_OUT = """
==sbx:template
SBX_TEMPLATE_NAME=default
SBX_TEMPLATE_HASH=5ccc388bebaa
SBX_COMPONENTS="mise go odin"
==sbx:claude
2.1.31 (Claude Code)
==sbx:herdr
herdr 0.9.5
==sbx:rex
rex 1.0.1 (abc)
==sbx:sheprd-acp
20261208.3
==sbx:odin
/opt/odin/odin version dev-2025-11-nightly
==sbx:go
go version go1.27.1 linux/amd64
"""

    def test_each_tool_against_its_newest_release(self):
        with tempfile.TemporaryDirectory() as d:
            up = upgrades.Upstream(Path(d) / "c.json", fetcher=fake_fetch)
            facts, rows = upgrades.sandbox_tools(self.PROBE_OUT, up)
        by = {r["tool"]: r for r in rows}
        self.assertEqual(facts["SBX_TEMPLATE_HASH"], "5ccc388bebaa")
        self.assertEqual((by["claude"]["version"], by["claude"]["status"]), ("2.1.31", "older"))
        self.assertEqual((by["herdr"]["version"], by["herdr"]["status"]), ("0.9.5", "current"))
        self.assertEqual((by["rex"]["version"], by["rex"]["status"]), ("1.0.1", "installed"))
        self.assertEqual((by["sheprd-acp"]["version"], by["sheprd-acp"]["status"]), ("20261208.3", "older"))
        self.assertEqual((by["odin"]["version"], by["odin"]["status"]), ("dev-2025-11", "older"))
        self.assertEqual((by["go"]["version"], by["go"]["status"]), ("1.27.1", "older"))

    def test_a_missing_tool_is_absent(self):
        with tempfile.TemporaryDirectory() as d:
            up = upgrades.Upstream(Path(d) / "c.json", fetcher=fake_fetch)
            _, rows = upgrades.sandbox_tools("==sbx:odin\n==sbx:go\n", up)
        self.assertEqual({r["tool"]: r["status"] for r in rows if r["tool"] in ("odin", "go")},
                         {"odin": "absent", "go": "absent"})

    def test_the_build_state_follows_the_fingerprint(self):
        facts = {"SBX_TEMPLATE_NAME": "default", "SBX_TEMPLATE_HASH": "aaa"}
        self.assertEqual(upgrades.build_state(facts, {"default": "aaa"}), "current")
        self.assertEqual(upgrades.build_state(facts, {"default": "bbb"}), "older build")
        self.assertEqual(upgrades.build_state(facts, {}), "no definition")
        self.assertEqual(upgrades.build_state({}, {"default": "aaa"}), "unknown")


class CacheTest(unittest.TestCase):
    def test_a_fresh_answer_is_not_asked_again_and_an_old_one_is(self):
        asked = []
        clock = [1000.0]

        def fetcher(key):
            asked.append(key)
            return "1.0"

        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "c.json"
            up = upgrades.Upstream(path, fetcher=fetcher, now=lambda: clock[0])
            up.get("go")
            up.save()
            clock[0] += upgrades.CACHE_TTL - 1
            self.assertEqual(upgrades.Upstream(path, fetcher=fetcher, now=lambda: clock[0]).get("go"), ("1.0", None))
            self.assertEqual(asked, ["go"])
            clock[0] += 2
            upgrades.Upstream(path, fetcher=fetcher, now=lambda: clock[0]).get("go")
            self.assertEqual(asked, ["go", "go"])
            # "Check again" ignores the cache.
            upgrades.Upstream(path, fetcher=fetcher, refresh=True).get("go")
            self.assertEqual(len(asked), 3)
            self.assertEqual(json.loads(path.read_text())["go"]["value"], "1.0")

    def test_a_failure_is_asked_again_sooner(self):
        clock = [0.0]

        def fetcher(key):
            raise upgrades.UpstreamError("down")

        with tempfile.TemporaryDirectory() as d:
            up = upgrades.Upstream(Path(d) / "c.json", fetcher=fetcher, now=lambda: clock[0])
            self.assertEqual(up.get("go"), (None, "down"))
            clock[0] += upgrades.ERROR_TTL + 1
            calls = []
            up.fetcher = lambda k: calls.append(k) or "2.0"
            self.assertEqual(up.get("go"), ("2.0", None))


if __name__ == "__main__":
    unittest.main()
