"""The Exposure page's logic: where the tokens are by profile, the ports, and
the level of each finding."""
import unittest
from types import SimpleNamespace

from sbxlib import exposure
from sbxlib.pve import Sandbox

SS = """LISTEN 0 4096 127.0.0.1:3000 0.0.0.0:* users:(("node",pid=10,fd=3))
LISTEN 0 4096 0.0.0.0:22 0.0.0.0:* users:(("sshd",pid=1,fd=3))
LISTEN 0 4096 10.0.0.5:3000 0.0.0.0:* users:(("python3",pid=11,fd=4))
LISTEN 0 4096 0.0.0.0:5432 0.0.0.0:* users:(("docker-proxy",pid=12,fd=4))
"""


def probe(login=True, rc="active", ports=SS, share="2"):
    status = '{"loggedIn": true, "authMethod": "claude.ai"}' if login else '{"loggedIn": true, "authMethod": "oauth_token"}'
    return f"\n==sbx:login\n{status}\n==sbx:rc\n{rc}\n==sbx:ports\n{ports}==sbx:share\n{share}\n==sbx:files\nactive\n"


def box(profile="agent", tags=()):
    return Sandbox(vmid=9101, hostname="sbx-lab", node="pve", status="running",
                   tags=("sbx", f"sbx-{profile}", "sbx-tpl-default", *tags))


CFG = SimpleNamespace(sidecar_claude="proxy")
URL = lambda port, wildcard: f"{'http' if wildcard else 'https'}://sbx-lab.example:{port}"


class ExposureTest(unittest.TestCase):
    def row(self, b=None, **kw):
        args = dict(sidecar=True, snapshots=1, probe=probe(), previews=None, rex=False, url_of=URL)
        args.update(kw)
        return exposure.sandbox_row(b or box(), CFG, **args)

    def test_the_tokens_follow_the_profile_and_the_sidecar(self):
        self.assertEqual(exposure.credentials("agent", True, "proxy", ["app"]),
                         {"claude_token": "sidecar", "git": "sidecar", "git_tokens": ["app"]})
        self.assertEqual(exposure.credentials("agent", True, "direct", [])["claude_token"], "vm")
        self.assertEqual(exposure.credentials("agent", False, "proxy", ["app"])["git"], "vm")
        self.assertEqual(exposure.credentials("personal", False, "proxy", []),
                         {"claude_token": "vm", "git": "ssh-agent", "git_tokens": []})

    def test_the_tailnet_ports_leave_out_the_system_ones(self):
        r = self.row()
        self.assertEqual([p["port"] for p in r["ports"]], [3000, 5432])
        self.assertEqual(r["ports"][0]["url"], "https://sbx-lab.example:3000")
        self.assertEqual(r["ports"][1]["url"], "http://sbx-lab.example:5432")

    def test_a_login_in_an_agent_sandbox_is_high_and_in_a_personal_one_medium(self):
        r = self.row()
        self.assertEqual((r["login"], r["rc"], r["level"]), (True, "active", "high"))
        self.assertTrue(any("API keys" in n["text"] for n in r["notes"]))
        self.assertTrue(any("snapshot" in n["text"] for n in r["notes"]))
        self.assertEqual(self.row(box("personal"), sidecar=False)["level"], "medium")

    def test_the_long_lived_token_is_not_a_login(self):
        r = self.row(probe=probe(login=False, rc="inactive"))
        self.assertFalse(r["login"])
        self.assertEqual(r["level"], "low")    # the ports and ~/share only
        # Each of the two findings names the tab of the sandbox's page that shows it.
        self.assertEqual({n["tab"] for n in r["notes"]}, {"ports", "files"})

    def test_a_token_in_an_agent_vm_and_a_preview_are_medium(self):
        r = self.row(Sandbox(vmid=1, hostname="sbx-lab", node="pve", status="running",
                                      tags=("sbx", "sbx-agent", "sbx-git-app")),
                     sidecar=False, probe=probe(login=False, ports="", share="0"))
        texts = " ".join(n["text"] for n in r["notes"])
        self.assertIn("Claude token is in the VM", texts)
        self.assertIn("git tokens are in the VM", texts)
        self.assertEqual(r["level"], "medium")
        p = self.row(probe=probe(login=False, ports="", share="0"),
                     previews=[{"url": "https://lab-3000.example.com", "port": "3000", "policy": "me"}])
        self.assertEqual(p["level"], "medium")

    def test_a_stopped_sandbox_has_no_probe_facts(self):
        r = self.row(Sandbox(vmid=1, hostname="sbx-lab", node="pve", status="stopped", tags=("sbx", "sbx-agent")),
                     probe=None)
        self.assertEqual((r["login"], r["ports"], r["share"]), (None, None, None))
        self.assertEqual(r["level"], "none")

    def test_the_rex_rule_shows_for_an_agent_sandbox_only(self):
        rule = lambda r: any("Rex" in n["text"] for n in r["notes"])
        self.assertTrue(rule(self.row(rex=True)))
        self.assertFalse(rule(self.row(box("personal"), rex=True)))


if __name__ == "__main__":
    unittest.main()
