"""`sbx new` end to end against a fake process runner: which commands run, in
which order, and what never appears on a command line."""
import contextlib
import datetime as dt
import io
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from sbxlib import cli, gittoken, names
from sbxlib.config import Config, ConfigError, load, parse_env_file
from sbxlib.pve import PveError
from sbxlib.run import Result, Runner

SECRET = "s3cret-master-key-value"
MANIFEST = """
[[input]]
name = "key"
kind = "file"
dest = "config/master.key"
secret = true

[[input]]
name = "ui"
kind = "repo"
url = "git@github.com:me/ui.git"
dest = "../ui"
"""


UPID = "UPID:pve:0001:0002:0003:task:9101:sbx@pve!cli:"


SIDECAR_TPL = {"type": "qemu", "vmid": 9005, "name": "sbx-tpl-sidecar-20260925-1200", "node": "pve", "template": 1,
               "tags": "sbx-template;sbx-tpl-sidecar;sbx-h-sc1"}


class FakeApi:
    """Stands in for HttpApi. 9100 is held by a guest OUTSIDE the token's pool:
    it is absent from resources, and only /cluster/nextid knows it is taken.
    With sidecars=True, each existing sandbox has its sidecar at vmid + 50."""

    def __init__(self, events, existing=(), sidecars=False):
        self.events = events
        self.resources = [{"type": "qemu", "vmid": 9000, "name": "sbx-base", "node": "pve", "template": 1,
                           "tags": "sbx-template"}, dict(SIDECAR_TPL)]
        self.resources += [{"type": "qemu", "vmid": 9101 + i, "name": n, "node": "pve", "status": "running",
                            "tags": "sbx;sbx-agent"} for i, n in enumerate(existing)]
        if sidecars:
            self.resources += [{"type": "qemu", "vmid": 9151 + i, "name": f"{n}-sc", "node": "pve", "status": "running",
                                "tags": f"sbx-sidecar;sbx-of-{n};sbx-tpl-sidecar"} for i, n in enumerate(existing)]

    def __call__(self, method, path, params=None):
        params = dict(params or {})
        self.events.append(("api", method, path, params))
        if path == "/cluster/resources":
            return self.resources
        if path == "/cluster/nextid":
            if int(params["vmid"]) == 9100:
                raise PveError("GET /cluster/nextid: 400 Parameter verification failed: VM 9100 already exists")
            return str(params["vmid"])
        if "/tasks/" in path:
            return {"status": "stopped", "exitstatus": "OK"}
        if path.endswith("/agent/network-get-interfaces"):
            return {"result": [{"name": "lo", "ip-addresses": [{"ip-address-type": "ipv4", "ip-address": "127.0.0.1"}]},
                               {"name": "eth0", "ip-addresses": [{"ip-address-type": "ipv4", "ip-address": "10.77.0.57"}]}]}
        if method in ("POST", "DELETE"):
            return UPID
        return None


class NewTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        tmp = self.tmp = Path(self._tmp.name)
        home = tmp / "cfg"
        home.mkdir()
        (home / "config.toml").write_text("")
        (home / "id_ed25519").write_text("PRIV")
        (home / "id_ed25519.pub").write_text("ssh-ed25519 AAAA sbx\n")
        (tmp / "caroot").mkdir()
        (tmp / "caroot/rootCA.pem").write_text("CA")

        self.app = tmp / "app"
        (self.app / ".sandbox").mkdir(parents=True)
        (self.app / "config").mkdir()
        (self.app / ".sandbox/sandbox.toml").write_text(MANIFEST)
        (self.app / "config/master.key").write_text(SECRET)
        git = ["git", "-C", str(self.app)]
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.app)], check=True)
        subprocess.run(git + ["remote", "add", "origin", "git@github.com:me/app.git"], check=True)

        self.agent_keys = 0  # ssh-add -l exit code: 0 = keys present
        self.more_resources = []  # more built templates, for the template choice
        self.keychain = {}  # service -> value, for what a test stores
        self.clone_fails = set()  # the repositories whose clone fails in the VM
        self.no_rex = False  # True: the sandbox has no rex binary (a template from before Rex was in the core)
        self.rex_install_ok = True  # False: sbx's install of Rex in the sandbox fails
        self.patches = [mock.patch.dict(os.environ, {"SBX_CONFIG_DIR": str(home)}),
                        mock.patch("sbxlib.cli.resolves", return_value=True),
                        mock.patch("sbxlib.cli.dns_has", return_value=True),
                        mock.patch("sbxlib.herdr.available", return_value=True),
                        mock.patch("sbxlib.cli.shutil.which", return_value="/usr/bin/mkcert")]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self._tmp.cleanup()

    def run_new(self, *argv, existing=()):
        """Returns (exit code, events, stdin payloads). `events` is ONE ordered
        log of API calls and local commands, so order can be asserted across both."""
        events, payloads = [], []

        def responder(args, data):
            payloads.append(data)
            events.append(("cmd", " ".join(args)))
            if args[0] == "git" and args[1] == "-C":  # real git for the local checkout
                done = subprocess.run(args, capture_output=True)
                return Result(done.returncode, done.stdout.decode(), done.stderr.decode())
            if args[:2] == ["security", "find-generic-password"] and args[args.index("-s") + 1] in self.keychain:
                return Result(0, self.keychain[args[args.index("-s") + 1]] + "\n")
            if args[0] == "ssh" and "git clone" in args[-1] and any(f"code/{n}" in args[-1] for n in self.clone_fails):
                return Result(128, "", "fatal: unable to access: The requested URL returned error: 403")
            if args[0] == "ssh" and "command -v rex" in args[-1] and self.no_rex:
                return Result(1)
            if args[0] == "ssh" and data and b"pkgs.superlogical.com/rex/install.sh" in data:
                # template/files/install-rex.sh, sent to a sandbox without Rex.
                if not self.rex_install_ok:
                    return Result(1, "", "E: the server cannot be reached\n")
                self.no_rex = False
                return Result(0)
            if args[0] == "ssh" and "-T" in args:  # the GitHub probe with the agent alone
                return Result(1, "", "Hi me! You've successfully authenticated, but GitHub does not provide shell access.")
            if args[0] == "ssh-add":
                return Result(self.agent_keys)
            if args[0] == "mkcert" and "-CAROOT" in args:
                return str(self.tmp / "caroot")
            if args[0] == "mkcert":
                Path(args[args.index("-cert-file") + 1]).write_text("CERT")
                Path(args[args.index("-key-file") + 1]).write_text("KEY")
            return ""

        api = FakeApi(events, existing)
        api.resources += self.more_resources
        code = cli.main(["new", *argv], runner=Runner(responder=responder), api=api)
        return code, events, payloads

    @staticmethod
    def pos(events, kind, *fragments):
        for i, event in enumerate(events):
            if event[0] == kind and all(f in " ".join(map(str, event[1:])) for f in fragments):
                return i
        raise AssertionError(f"no {kind} event with {fragments}")

    RUST = {"type": "qemu", "vmid": 9002, "name": "sbx-tpl-rust-20260925-1200", "node": "pve", "template": 1,
            "tags": "sbx-template;sbx-tpl-rust;sbx-h-abc"}
    RUST_OLD = {"type": "qemu", "vmid": 9003, "name": "sbx-tpl-rust-20260101-0900", "node": "pve", "template": 1,
                "tags": "sbx-template;sbx-tpl-rust;sbx-h-old"}

    def clones(self, events):
        return [e[2] for e in events if e[0] == "api" and e[1] == "POST" and e[2].endswith("/clone")]

    def test_two_templates_and_no_choice_make_no_vm(self):
        self.more_resources = [self.RUST]
        code, events, _ = self.run_new("lab")
        self.assertEqual(code, 1)
        self.assertEqual(self.clones(events), [])

    def test_template_option_clones_the_newest_version(self):
        self.more_resources = [self.RUST_OLD, self.RUST]
        code, events, _ = self.run_new("lab", "--template", "rust")
        self.assertEqual(code, 0)
        # The sidecar first, from its own template; then the sandbox.
        self.assertEqual(self.clones(events), ["/nodes/pve/qemu/9005/clone", "/nodes/pve/qemu/9002/clone"])
        config = next(e[3] for e in events if e[0] == "api" and e[1] == "PUT" and e[2] == "/nodes/pve/qemu/9101/config")
        self.assertIn("sbx-tpl-rust", config["tags"])

    def test_a_template_that_is_not_built_makes_no_vm(self):
        code, events, _ = self.run_new("lab", "--template", "go")
        self.assertEqual(code, 1)
        self.assertEqual(self.clones(events), [])

    def test_the_manifest_names_the_template(self):
        self.more_resources = [self.RUST]
        (self.app / ".sandbox/sandbox.toml").write_text('[recipe]\ntemplate = "rust"\n' + MANIFEST)
        code, events, _ = self.run_new("lab", "--project", str(self.app), "--with", "key")
        self.assertEqual(code, 0)
        self.assertEqual(self.clones(events), ["/nodes/pve/qemu/9005/clone", "/nodes/pve/qemu/9002/clone"])

    def test_a_key_in_an_agent_needs_only_the_pub_on_disk(self):
        (self.tmp / "cfg" / "id_ed25519").unlink()
        (self.tmp / "cfg" / "config.toml").write_text(f'ssh_agent = "{self.tmp}/agent.sock"\n')
        self.more_resources = [self.RUST]
        code, events, _ = self.run_new("lab", "--template", "rust")
        self.assertEqual(code, 0)
        ssh = [e[1] for e in events if e[0] == "cmd" and e[1].startswith("ssh ")]
        self.assertTrue(ssh)
        self.assertTrue(all(f"IdentityAgent={self.tmp}/agent.sock" in c and "id_ed25519.pub" in c for c in ssh), ssh)
        # cloud-init gets the same public key as before.
        config = next(e[3] for e in events if e[0] == "api" and e[1] == "PUT" and e[2] == "/nodes/pve/qemu/9101/config")
        self.assertIn("AAAA", str(config.get("sshkeys", "")))

    def test_no_key_at_all_makes_no_vm(self):
        (self.tmp / "cfg" / "id_ed25519").unlink()
        (self.tmp / "cfg" / "id_ed25519.pub").unlink()
        self.more_resources = [self.RUST]
        code, events, _ = self.run_new("lab", "--template", "rust")
        self.assertEqual(code, 1)
        self.assertEqual(self.clones(events), [])

    def test_agent_without_a_decision_makes_no_vm(self):
        code, events, _ = self.run_new("myapp", "--project", str(self.app))
        self.assertEqual(code, 1)
        self.assertFalse([e for e in events if e[0] == "api"], "the host was contacted before the inputs were settled")

    def test_agent_happy_path(self):
        code, events, payloads = self.run_new("myapp", "--project", str(self.app), "--with", "key")
        self.assertEqual(code, 0)
        pos = lambda *a: self.pos(events, *a)  # noqa: E731

        # 9100 is invisible to the token but taken, so the first free id is
        # 9101 for the sandbox; its sidecar takes the next one, 9102.
        sc_clone = pos("api", "POST", "/nodes/pve/qemu/9005/clone")
        sc_config = pos("api", "PUT", "/nodes/pve/qemu/9102/config")
        sc_start = pos("api", "POST", "/nodes/pve/qemu/9102/status/start")
        clone = pos("api", "POST", "/nodes/pve/qemu/9000/clone")
        config = pos("api", "PUT", "/nodes/pve/qemu/9101/config")
        start = pos("api", "POST", "/nodes/pve/qemu/9101/status/start")
        apply_ = pos("cmd", "-p 2222", "dev@10.77.0.57", "sudo sbx-sidecar-apply")
        recipe = pos("cmd", "sbx-recipe-run code/app .sandbox/setup.sh")
        runner_install = pos("cmd", "sudo install -D -m 0755 -o root -g root /dev/stdin /usr/local/bin/sbx-recipe-run")
        self.assertLess(runner_install, recipe, "the current runner goes in before the recipe runs")
        snapshot = pos("api", "POST", "/nodes/pve/qemu/9101/snapshot")
        order = [sc_clone, sc_config, clone, config, sc_start, start, apply_, recipe, snapshot]
        self.assertEqual(sorted(order), order,
                         "sidecar clone < sandbox clone < starts < sidecar applied < recipe < snapshot")

        self.assertEqual(events[sc_clone][3], {"newid": 9102, "name": "sbx-myapp-sc", "pool": "sbx"})
        self.assertEqual(events[clone][3], {"newid": 9101, "name": "sbx-myapp", "pool": "sbx"})
        sc_params = events[sc_config][3]
        # The sidecar: one leg on the sandbox's VLAN with the wire address, one
        # untagged on the agent bridge with DHCP from the gateway.
        # VLAN 3: the second id of the range (9100 is taken), since a VLAN id
        # stops at 4094 and the VM id cannot be the tag.
        self.assertEqual((sc_params["net0"], sc_params["net1"]), ("virtio,bridge=vmbr77,tag=3", "virtio,bridge=vmbr77"))
        self.assertEqual((sc_params["ipconfig0"], sc_params["ipconfig1"]), ("ip=10.79.0.1/30", "ip=dhcp"))
        self.assertEqual(sc_params["tags"], "sbx-sidecar;sbx-of-sbx-myapp;sbx-tpl-sidecar")
        params = events[config][3]
        # The sandbox: its only NIC on its own VLAN, a static wire address, the
        # sidecar as its router, the gateway as its resolver.
        self.assertEqual(params["net0"], "virtio,bridge=vmbr77,tag=3")
        self.assertEqual(params["ipconfig0"], "ip=10.79.0.2/30,gw=10.79.0.1")
        self.assertEqual((params["nameserver"], params["searchdomain"]), ("10.77.0.1", "sbx.internal"))
        # No sbx-exp tag: a sandbox has no expiry unless --ttl or agent_ttl_days gives one.
        self.assertEqual(params["tags"], "sbx;sbx-agent;sbx-tpl-default;sbx-proj-app")
        self.assertEqual(events[snapshot][3], {"snapname": "clean"})
        pos("cmd", "git clone -q -- git@github.com:me/ui.git code/ui")

        # The secret travels on stdin, never in an argv and never in an API call.
        self.assertFalse([e for e in events if SECRET in " ".join(map(str, e))])
        self.assertIn(SECRET.encode(), payloads)
        # .git/info/exclude hides the sent file and the recipe's env file.
        self.assertIn(b"/config/master.key\n/.sandbox.env\n", payloads)
        # The recipe learns the sandbox's public name and profile from its env file.
        self.assertIn(b"SBX_HOSTNAME=sbx-myapp\nSBX_FQDN=sbx-myapp.sbx.internal\nSBX_PROFILE=agent\n", payloads)
        # An agent sandbox never gets the forwarded SSH agent.
        self.assertFalse([e for e in events if "ForwardAgent=yes" in str(e)])

        # The per-sandbox placeholder: in the sidecar's secret file and in the
        # sandbox's git credentials for the proxy, on stdin only. The sandbox
        # is reached by name alone, never by an address.
        env = next(p for p in payloads if p and p.startswith(b"SBX_SIDECAR_LINK="))
        self.assertIn(b"SBX_SANDBOX_HOSTNAME=sbx-myapp\nSBX_SIDECAR_PORTS=open\n", env)
        creds = next(p for p in payloads if p and p.startswith(b"http://sbx:"))
        placeholder = creds.decode().split(":")[2].split("@")[0]
        self.assertEqual(creds, f"http://sbx:{placeholder}@10.79.0.1:8080\n".encode())
        self.assertIn(f"{placeholder}\n".encode(), payloads)
        self.assertFalse([e for e in events if placeholder in " ".join(map(str, e))])
        pos("cmd", "dev@sbx-myapp.sbx.internal", "url.http://10.79.0.1:8080/github/.insteadOf https://github.com/")
        self.assertFalse([e for e in events if e[0] == "cmd" and "dev@10.79.0.2" in e[1]])
        self.assertTrue(all("dev@10.77.0.57" not in e[1] or "-p 2222" in e[1] for e in events if e[0] == "cmd"),
                        "the address on the sidecar network is the sidecar's, on its own port")

    def named_token(self, name="work", host="github.com"):
        self.keychain[f"sbx-git-{name}"] = "github_pat_named"
        bindings = self.tmp / "cfg" / "bindings"
        bindings.mkdir(exist_ok=True)
        gittoken.write_binding(bindings / f"{name}.toml", name, host, "x-access-token")

    def test_git_gives_a_plain_sandbox_its_tokens_through_the_sidecar(self):
        self.named_token("work")
        self.named_token("other", "gitlab.com")
        code, events, payloads = self.run_new("lab", "--git", "work", "--git", "other")
        self.assertEqual(code, 0)
        # The real tokens: on stdin, one --git-add each, and in no argv.
        self.assertFalse([e for e in events if "github_pat_named" in " ".join(map(str, e))])
        self.assertEqual(payloads.count(b"github_pat_named\n"), 2)
        adds = [e[1] for e in events if e[0] == "cmd" and "--git-add" in e[1]]
        self.assertIn("--git-add work github.com x-access-token", adds[0])
        self.assertIn("--git-add other gitlab.com x-access-token", adds[1])
        self.assertTrue(all("-p 2222" in a for a in adds))
        # A sidecar from an older template gets the scripts that know --git-add.
        script = next(i for i, e in enumerate(events) if e[0] == "cmd" and "/usr/local/lib/sbx/sidecar.py" in e[1])
        self.assertLess(script, next(i for i, e in enumerate(events) if e[0] == "cmd" and "--git-add" in e[1]))
        # The VM: the placeholder, and every kind of remote through the proxy.
        creds = next(p for p in payloads if p and p.startswith(b"http://sbx:"))
        self.assertNotIn(b"github_pat_named", creds)
        rewrite = next(e[1] for e in events if e[0] == "cmd" and "insteadOf" in e[1])
        self.assertIn("dev@sbx-lab.sbx.internal", rewrite)
        for host in ("github.com", "gitlab.com"):
            for remote in (f"https://{host}/", f"git@{host}:", f"ssh://git@{host}/"):
                self.assertIn(f"url.http://10.79.0.1:8080/git/{host}/.insteadOf {remote}", rewrite)
        # The wiring comes before the snapshot, so a rollback keeps it.
        snapshot = next(i for i, e in enumerate(events) if e[0] == "api" and e[2].endswith("/qemu/9101/snapshot"))
        self.assertLess(next(i for i, e in enumerate(events) if e[0] == "cmd" and "insteadOf" in e[1]), snapshot)
        params = events[self.pos(events, "api", "PUT", "/nodes/pve/qemu/9101/config")][3]
        self.assertIn("sbx-git-work", params["tags"].split(";"))
        self.assertIn("sbx-git-other", params["tags"].split(";"))

    def test_a_plain_sandbox_with_no_token_keeps_git_as_it_was(self):
        code, events, _ = self.run_new("lab")
        self.assertEqual(code, 0)
        self.assertFalse([e for e in events if e[0] == "cmd" and ("insteadOf" in e[1] or "--git-add" in e[1])])
        params = events[self.pos(events, "api", "PUT", "/nodes/pve/qemu/9101/config")][3]
        self.assertNotIn("sbx-git-", params["tags"])

    def test_git_with_no_such_token_makes_no_vm(self):
        code, events, _ = self.run_new("lab", "--git", "work")
        self.assertEqual(code, 1)
        self.assertFalse([e for e in events if e[0] == "api"], "the host was contacted for a token that does not exist")

    def test_git_with_a_project_makes_no_vm(self):
        self.named_token()
        code, events, _ = self.run_new("myapp", "--project", str(self.app), "--with", "key", "--git", "work")
        self.assertEqual(code, 1)
        self.assertEqual(self.clones(events), [])

    def test_git_in_a_personal_sandbox_installs_the_token(self):
        self.named_token()
        code, events, payloads = self.run_new("lab", "--profile", "personal", "--no-remote-control", "--git", "work")
        self.assertEqual(code, 0)
        self.assertIn(b"https://x-access-token:github_pat_named@github.com\n", payloads)

    def test_two_tokens_with_no_sidecar_make_no_vm(self):
        self.named_token("work")
        self.named_token("other")
        code, events, _ = self.run_new("lab", "--profile", "personal", "--no-remote-control",
                                       "--git", "work", "--git", "other")
        self.assertEqual(code, 1)
        self.assertEqual(self.clones(events), [])

    def test_repo_clones_each_one_before_the_snapshot(self):
        code, events, _ = self.run_new("lab", "--repo", "me/api", "--repo", "git@github.com:me/web.git")
        self.assertEqual(code, 0)
        clones = [i for i, e in enumerate(events) if e[0] == "cmd" and "git clone" in e[1]]
        self.assertEqual(len(clones), 2)
        snapshot = next(i for i, e in enumerate(events) if e[0] == "api" and e[2].endswith("/qemu/9101/snapshot"))
        self.assertLess(clones[-1], snapshot, "a rollback keeps what was cloned")

    def test_the_author_goes_in_before_the_recipe_and_the_snapshot(self):
        (self.tmp / "cfg/config.toml").write_text('git_author_name = "Ada"\ngit_author_email = "ada@example.com"\n')
        code, events, _ = self.run_new("myapp", "--project", str(self.app), "--with", "key")
        self.assertEqual(code, 0)
        author = self.pos(events, "cmd", "git config --global user.name Ada", "user.email ada@example.com")
        self.assertLess(author, self.pos(events, "cmd", "sbx-recipe-run code/app"), "a recipe can commit")
        self.assertLess(author, self.pos(events, "api", "POST", "/nodes/pve/qemu/9101/snapshot"),
                        "a rollback keeps the author")

    def test_a_plain_sandbox_with_no_author_anywhere_still_starts(self):
        code, events, _ = self.run_new("lab")
        self.assertEqual(code, 0)
        self.assertFalse([e for e in events if e[0] == "cmd" and "git config --global user." in e[1]])

    def test_a_clone_that_fails_still_makes_the_sandbox(self):
        self.clone_fails = {"web"}
        code, events, _ = self.run_new("lab", "--repo", "me/web", "--repo", "me/api")
        self.assertEqual(code, 0)
        self.assertEqual(len([e for e in events if e[0] == "cmd" and "git clone" in e[1]]), 2)
        self.assertTrue([e for e in events if e[0] == "api" and e[2].endswith("/qemu/9101/snapshot")])

    def test_a_repo_that_is_not_a_repo_makes_no_vm(self):
        code, events, _ = self.run_new("lab", "--repo", "no-such-registered-name")
        self.assertEqual(code, 1)
        self.assertFalse([e for e in events if e[0] == "api"])

    def test_no_sidecar_is_the_old_flow(self):
        Path(os.environ["SBX_CONFIG_DIR"], "config.toml").write_text("agent_sidecar = false\n")
        code, events, _ = self.run_new("plain")
        self.assertEqual(code, 0)
        self.assertEqual(self.clones(events), ["/nodes/pve/qemu/9000/clone"])
        params = events[self.pos(events, "api", "PUT", "/nodes/pve/qemu/9101/config")][3]
        self.assertEqual((params["net0"], params["ipconfig0"]), ("virtio,bridge=vmbr77", "ip=dhcp"))
        self.assertNotIn("nameserver", params)

    def test_a_missing_sidecar_template_makes_no_vm(self):
        events = []
        api = FakeApi(events)
        api.resources = [r for r in api.resources if "sbx-tpl-sidecar" not in r["tags"]]
        code = cli.main(["new", "lab"], runner=Runner(responder=lambda a, d: ""), api=api)
        self.assertEqual(code, 1)
        self.assertEqual(self.clones(events), [])

    def test_proxy_mode_keeps_the_claude_token_in_the_sidecar(self):
        Path(os.environ["SBX_CONFIG_DIR"], "config.toml").write_text('sidecar_claude = "proxy"\n')
        events, writes = [], []

        def responder(args, data):
            events.append(("cmd", " ".join(args)))
            if args[:2] == ["security", "find-generic-password"] and "sbx-claude-token" in args:
                return Result(0, "sk-ant-oat01-real")
            if args[0] == "ssh" and data:
                writes.append((next(a for a in args if a.startswith("dev@")), data))  # (user@host, stdin)
            if args[0] == "mkcert" and "-CAROOT" in args:
                return str(self.tmp / "caroot")
            if args[0] == "mkcert":
                Path(args[args.index("-cert-file") + 1]).write_text("CERT")
                Path(args[args.index("-key-file") + 1]).write_text("KEY")
            return ""
        code = cli.main(["new", "px"], runner=Runner(responder=responder), api=FakeApi(events))
        self.assertEqual(code, 0)
        to_sidecar = [d for h, d in writes if h == "dev@10.77.0.57"]
        to_vm = [d for h, d in writes if h == "dev@sbx-px.sbx.internal"]
        self.assertIn(b"claude=sk-ant-oat01-real\ngithub=\ngit_user=x-access-token\n", to_sidecar)
        self.assertFalse([d for d in to_vm if b"sk-ant-oat01-real" in d], "the real token never enters the sandbox")
        env = next(d for d in to_vm if b"export ANTHROPIC_BASE_URL" in d)
        self.assertIn(b"export ANTHROPIC_BASE_URL=http://10.79.0.1:8080\nexport ANTHROPIC_AUTH_TOKEN=", env)
        self.assertFalse([e for e in events if "sk-ant-oat01-real" in " ".join(map(str, e))])

    def test_rm_destroys_the_sidecar_and_gc_removes_an_orphan(self):
        events = []
        api = FakeApi(events, existing=["sbx-old"], sidecars=True)

        def responder(args, data):
            events.append(("cmd", " ".join(args)))
            return ""
        self.assertEqual(cli.main(["rm", "old", "-y"], runner=Runner(responder=responder), api=api), 0)
        deleted = [e[2] for e in events if e[0] == "api" and e[1] == "DELETE"]
        self.assertEqual(deleted, ["/nodes/pve/qemu/9101", "/nodes/pve/qemu/9151"])
        cmds = [e[1] for e in events if e[0] == "cmd" and e[1].startswith("ssh-keygen -R")]
        self.assertTrue(any("sidecar.sbx-old.sbx.internal" in c for c in cmds), "the sidecar's host key goes too")

        events = []
        api = FakeApi(events, existing=["sbx-gone"], sidecars=True)
        api.resources = [r for r in api.resources if r["name"] != "sbx-gone"]  # the sandbox is gone, the sidecar stays
        self.assertEqual(cli.main(["gc", "-y"], runner=Runner(responder=lambda a, d: ""), api=api), 0)
        deleted = [e[2] for e in events if e[0] == "api" and e[1] == "DELETE"]
        self.assertEqual(deleted, ["/nodes/pve/qemu/9151"])

    def test_ssh_sidecar_uses_the_sidecar_port_and_alias(self):
        api = FakeApi([], existing=["sbx-a"], sidecars=True)
        with mock.patch("sbxlib.cli.os.execvp") as execvp:
            cli.main(["ssh", "a", "--sidecar", "--", "uptime"], runner=Runner(responder=lambda a, d: ""), api=api)
        argv = execvp.call_args.args[1]
        self.assertIn("-p", argv)
        self.assertEqual(argv[argv.index("-p") + 1], "2222")
        self.assertIn("HostKeyAlias=sidecar.sbx-a.sbx.internal", argv)
        self.assertEqual(argv[-3:], ["dev@sbx-a.sbx.internal", "--", "uptime"])
        api = FakeApi([], existing=["sbx-b"])
        code = cli.main(["ssh", "b", "--sidecar"], runner=Runner(responder=lambda a, d: ""), api=api)
        self.assertEqual(code, 1, "a sandbox without a sidecar has nothing to open")

    def test_scp_copies_into_the_sandbox(self):
        api = FakeApi([], existing=["sbx-a"])
        with mock.patch("sbxlib.cli.os.execvp") as execvp:
            cli.main(["scp", "a", "-r", "/tmp/f", "/srv/x"], runner=Runner(responder=lambda a, d: ""), api=api)
        self.assertEqual(execvp.call_args.args[0], "scp")
        argv = execvp.call_args.args[1]
        self.assertEqual(argv[0], "scp")
        self.assertIn("-r", argv)
        self.assertIn("ForwardAgent=no", argv)
        self.assertEqual(argv[-3:], ["--", "/tmp/f", "dev@sbx-a.sbx.internal:/srv/x"])

    def test_personal_profile(self):
        code, events, _ = self.run_new("lab", "--profile", "personal", "--project", str(self.app))
        self.assertEqual(code, 0)
        params = events[self.pos(events, "api", "PUT", "/config")][3]
        self.assertEqual((params["net0"], params["tags"]), ("virtio,bridge=vmbr78", "sbx;sbx-personal;sbx-tpl-default;sbx-proj-app"))
        self.assertFalse([e for e in events if e[0] == "api" and e[2].endswith("/snapshot")])
        forwarded = [e[1] for e in events if e[0] == "cmd" and "ForwardAgent=yes" in e[1]]
        self.assertTrue(forwarded and all("git clone" in line for line in forwarded),
                        "the agent is forwarded for git clones only")

    def test_a_late_name_makes_the_cli_ask_for_the_lease_then_use_the_name(self):
        # dnsmasq has the name only AFTER the sandbox was told to ask for its
        # lease. A sandbox without a sidecar registers its own name; with one,
        # the sidecar does, and the sandbox is never reached by address.
        Path(os.environ["SBX_CONFIG_DIR"], "config.toml").write_text("agent_sidecar = false\n")
        seen = []

        def responder_hook(args):
            seen.append(" ".join(args))

        def late_resolves(name):
            return any("systemctl start sbx-dhcp-hostname" in line for line in seen)

        events, payloads = [], []

        def responder(args, data):
            responder_hook(args)
            events.append(("cmd", " ".join(args)))
            if args[0] == "git" and args[1] == "-C":
                done = subprocess.run(args, capture_output=True)
                return Result(done.returncode, done.stdout.decode(), done.stderr.decode())
            if args[0] == "mkcert" and "-CAROOT" in args:
                return str(self.tmp / "caroot")
            if args[0] == "mkcert":
                Path(args[args.index("-cert-file") + 1]).write_text("CERT")
                Path(args[args.index("-key-file") + 1]).write_text("KEY")
            return ""

        with mock.patch("sbxlib.cli.dns_has", side_effect=lambda server, name: late_resolves(name)), \
             mock.patch("sbxlib.cli.time.sleep"), mock.patch("sbxlib.vm.time.sleep"):
            code = cli.main(["new", "late"], runner=Runner(responder=responder), api=FakeApi(events))
        self.assertEqual(code, 0)
        cmds = [e[1] for e in events if e[0] == "cmd" and e[1].startswith("ssh")]
        kick = next(i for i, c in enumerate(cmds) if "systemctl start sbx-dhcp-hostname" in c)
        self.assertIn("dev@10.77.0.57", cmds[kick], "the kick goes through the address")
        later = cmds[kick + 1:]
        self.assertTrue(later and all("dev@sbx-late.sbx.internal" in c for c in later),
                        f"every command after the kick uses the name: {later}")

    def test_the_project_token_beats_the_global_token(self):
        # Controlled pair: the same agent run, with and without a per-project
        # [git] binding. The sandbox must get the project's token, never the
        # global one, when the binding exists.
        home = Path(os.environ["SBX_CONFIG_DIR"])
        (home / "config.toml").write_text('git_token_command = ["print-token", "global"]\n')
        (home / "bindings").mkdir(exist_ok=True)

        def run(with_binding, extra=""):
            binding = home / "bindings" / "app.toml"
            if with_binding:
                binding.write_text('[git]\ntoken_command = ["print-token", "app-only"]\n' + extra)
            elif binding.exists():
                binding.unlink()
            events, payloads = [], []

            def responder(args, data):
                payloads.append(data)
                events.append(("cmd", " ".join(args)))
                if args[0] == "print-token":
                    return f"ghp_{args[1]}\n"
                if args[0] == "git" and args[1] == "-C":
                    done = subprocess.run(args, capture_output=True)
                    return Result(done.returncode, done.stdout.decode(), done.stderr.decode())
                if args[0] == "mkcert" and "-CAROOT" in args:
                    return str(self.tmp / "caroot")
                if args[0] == "mkcert":
                    Path(args[args.index("-cert-file") + 1]).write_text("CERT")
                    Path(args[args.index("-key-file") + 1]).write_text("KEY")
                return ""
            code = cli.main(["new", "tok", "--project", str(self.app), "--with", "key"],
                            runner=Runner(responder=responder), api=FakeApi(events))
            self.assertEqual(code, 0)
            # The token goes to the SIDECAR's tokens file, and to nothing else.
            self.assertFalse([p for p in payloads if p and p.startswith(b"https://x-access-token:")])
            creds = [p for p in payloads if p and p.startswith(b"claude=")]
            self.assertEqual(len(creds), 1)
            [env] = [p for p in payloads if p and p.startswith(b"SBX_SIDECAR_LINK=")]
            return creds[0], env

        creds, env = run(with_binding=True)
        self.assertEqual(creds, b"claude=\ngithub=ghp_app-only\ngit_user=x-access-token\n")
        self.assertIn(b"SBX_GIT_UPSTREAM=https://github.com\n", env)
        self.assertEqual(run(with_binding=False)[0], b"claude=\ngithub=ghp_global\ngit_user=x-access-token\n")
        # A GitLab binding: the sidecar's git upstream and user name follow it.
        creds, env = run(with_binding=True, extra='host = "gitlab.com"\nusername = "oauth2"\n')
        self.assertEqual(creds, b"claude=\ngithub=ghp_app-only\ngit_user=oauth2\n")
        self.assertIn(b"SBX_GIT_UPSTREAM=https://gitlab.com\n", env)

    def test_personal_with_an_empty_ssh_agent_makes_no_vm(self):
        # Controlled pair with test_personal_profile: the same command, and
        # the only difference is whether the agent holds a key.
        self.agent_keys = 1
        code, events, _ = self.run_new("lab", "--profile", "personal", "--project", str(self.app))
        self.assertEqual(code, 1)
        self.assertFalse([e for e in events if e[0] == "api"], "no API call may happen before the access is proved")

    def test_existing_name_is_refused_before_a_clone(self):
        code, events, _ = self.run_new("myapp", existing=["sbx-myapp"])
        self.assertEqual(code, 1)
        self.assertFalse([e for e in events if e[0] == "api" and e[2].endswith("/clone")])

    def test_a_sandbox_has_an_expiry_only_when_asked(self):
        def exp_tags(events):
            tags = [e[3]["tags"] for e in events if e[0] == "api" and e[1] == "PUT" and e[2].endswith("/config")
                    and str(e[3].get("tags", "")).startswith("sbx;")]
            self.assertEqual(len(tags), 1, tags)
            return [t for t in tags[0].split(";") if t.startswith("sbx-exp-")]

        today = dt.date.today()
        for profile in ("agent", "personal"):
            with self.subTest(profile=profile, ttl=None):
                code, events, _ = self.run_new(f"e-{profile}", "--profile", profile, "--no-herdr")
                self.assertEqual(code, 0)
                self.assertEqual(exp_tags(events), [], "the default is no expiry")
            with self.subTest(profile=profile, ttl=5):
                code, events, _ = self.run_new(f"f-{profile}", "--profile", profile, "--no-herdr", "--ttl", "5")
                self.assertEqual(code, 0)
                self.assertEqual(exp_tags(events), [f"sbx-exp-{today + dt.timedelta(days=5):%Y%m%d}"])
        # agent_ttl_days gives an agent sandbox an expiry, and --ttl 0 still removes it.
        Path(os.environ["SBX_CONFIG_DIR"], "config.toml").write_text("agent_ttl_days = 3\n")
        code, events, _ = self.run_new("g", "--no-herdr")
        self.assertEqual((code, exp_tags(events)), (0, [f"sbx-exp-{today + dt.timedelta(days=3):%Y%m%d}"]))
        code, events, _ = self.run_new("h", "--no-herdr", "--ttl", "0")
        self.assertEqual((code, exp_tags(events)), (0, []))

    def test_new_puts_the_sandbox_in_the_herdr_sidebar_unless_told_not_to(self):
        # Controlled pair: the same run with and without --no-herdr.
        code, events, _ = self.run_new("h1")
        self.assertEqual(code, 0)
        self.assertTrue(any(e[0] == "cmd" and e[1] == "herdr machine add sbx-h1 --label sbx-h1" for e in events))
        code, events, _ = self.run_new("h2", "--no-herdr")
        self.assertEqual(code, 0)
        self.assertFalse([e for e in events if e[0] == "cmd" and e[1].startswith("herdr machine add")])

    def joined(self, name, *argv):
        """(exit code, the apps the sandbox joined). herdr: sbx adds the machine.
        Rex: sbx adds no host (the Rex app would not show it); it prints the
        address to add in the app."""
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code, events, _ = self.run_new(name, *argv)
        self.last_out, self.last_events = out.getvalue(), events
        cmds = [e[1] for e in events if e[0] == "cmd"]
        self.assertFalse([c for c in cmds if c.startswith("rex hosts add")], "sbx adds no Rex host")
        return code, ((["herdr"] if f"herdr machine add sbx-{name} --label sbx-{name}" in cmds else [])
                      + (["rex"] if f"Add Remote Host…\" and type ssh://dev@sbx-{name}" in out.getvalue() else []))

    def test_new_joins_the_backends_it_is_given(self):
        with mock.patch("sbxlib.rex.command", return_value="rex"):
            for name, argv, want in (("b1", [], ["herdr"]),                 # the default: herdr alone
                                     ("b2", ["--backend", "rex"], ["rex"]),
                                     ("b3", ["--backend", "herdr,rex"], ["herdr", "rex"]),
                                     ("b4", ["--backend", "rex", "--backend", "herdr"], ["herdr", "rex"]),
                                     ("b5", ["--backend", "none"], [])):
                with self.subTest(argv=argv):
                    self.assertEqual(self.joined(name, *argv), (0, want))
            Path(os.environ["SBX_CONFIG_DIR"], "config.toml").write_text('backends = ["herdr", "rex"]\n')
            for name, argv, want in (("b6", [], ["herdr", "rex"]),             # config.toml's set
                                     ("b7", ["--no-herdr"], ["rex"]),
                                     ("b8", ["--backend", "herdr"], ["herdr"])):
                with self.subTest(config="both", argv=argv):
                    self.assertEqual(self.joined(name, *argv), (0, want))

    def test_an_unknown_backend_makes_no_vm(self):
        code, events, _ = self.run_new("b9", "--backend", "tmux")
        self.assertEqual(code, 1)
        self.assertFalse([e for e in events if e[0] == "api"])

    def test_the_summary_has_a_line_for_each_app_asked_for(self):
        with mock.patch("sbxlib.rex.command", return_value="rex"):
            self.assertEqual(self.joined("b11", "--backend", "herdr,rex"), (0, ["herdr", "rex"]))
        self.assertIn("  herdr  in your herdr sidebar", self.last_out)
        self.assertIn("  rex    ssh://dev@sbx-b11   (add it once in the Rex app", self.last_out)

    def test_a_sandbox_without_rex_gets_it_before_the_clean_snapshot(self):
        # A template from before Rex was in the core: sbx installs it with the
        # core's own script, so a rollback to 'clean' keeps it.
        self.no_rex = True
        with mock.patch("sbxlib.rex.command", return_value="rex"):
            self.assertEqual(self.joined("b10", "--backend", "herdr,rex"), (0, ["herdr", "rex"]))
        events = self.last_events
        install = [i for i, e in enumerate(events) if e[0] == "cmd" and 'sudo sh "$t"' in e[1]]
        snapshot = next(i for i, e in enumerate(events) if e[0] == "api" and e[2].endswith("/qemu/9101/snapshot"))
        self.assertEqual(len(install), 1, "installed once, not again when it joins")
        self.assertLess(install[0], snapshot)

    def test_a_failed_rex_install_leaves_the_sandbox_up_without_rex(self):
        self.no_rex, self.rex_install_ok = True, False
        with mock.patch("sbxlib.rex.command", return_value="rex"):
            self.assertEqual(self.joined("b12", "--backend", "herdr,rex"), (0, ["herdr"]),
                             "the sandbox is complete; Rex is a convenience")
        self.assertIn("  rex    not set up: see the warning above. Later: sbx rex b12", self.last_out)
        self.assertEqual(len([e for e in self.last_events if e[0] == "cmd" and 'sudo sh "$t"' in e[1]]), 1,
                         "one try, not a second one when it would join")

    def test_rm_takes_the_sandbox_out_of_both_apps(self):
        events = []
        api = FakeApi(events, existing=["sbx-old"])

        def responder(args, data):
            events.append(("cmd", " ".join(args)))
            if args[:3] == ["herdr", "machine", "list"]:
                return '[{"id": "abc123", "label": "sbx-old", "target": "sbx-old"}]'
            if args[:3] == ["rex", "hosts", "list"]:
                # The app chose the label; the address names the sandbox.
                return ('{"hosts": [{"host": {"label": "sshsbx-old", "endpoints": ["ssh://dev@sbx-old"]}},'
                        ' {"host": {"label": "other", "endpoints": ["ssh://dev@other"]}}]}')
            return ""
        with mock.patch("sbxlib.rex.command", return_value="rex"):
            self.assertEqual(cli.main(["rm", "old", "-y"], runner=Runner(responder=responder), api=api), 0)
        self.assertIn(("cmd", "herdr machine remove abc123"), events)
        self.assertIn(("cmd", "rex hosts remove sshsbx-old"), events)
        self.assertNotIn(("cmd", "rex hosts remove other"), events)

    def test_the_rex_command_names_the_address_and_adds_no_host(self):
        events, hosts = [], []
        api = FakeApi(events, existing=["sbx-old"])

        def responder(args, data):
            events.append(("cmd", " ".join(args)))
            if args[:3] == ["rex", "hosts", "list"]:
                return '{"hosts": [%s]}' % ",".join(
                    '{"host": {"label": "%s", "endpoints": ["ssh://dev@sbx-old"]}}' % h for h in hosts)
            return ""

        def sbx_rex(*argv):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(cli.main(["rex", "old", *argv], runner=run, api=api), 0)
            return out.getvalue()
        with mock.patch("sbxlib.rex.command", return_value="rex"), mock.patch("sbxlib.cli._need_ssh_include"):
            run = Runner(responder=responder)
            self.assertIn('"Add Remote Host…" and type ssh://dev@sbx-old', sbx_rex())
            hosts.append("sbx-old")          # you add it in the app
            self.assertIn("in your Rex hosts as sbx-old", sbx_rex())
            self.assertIn("left your Rex hosts", sbx_rex("--off"))
        self.assertEqual([e[1] for e in events if e[0] == "cmd" and e[1].startswith(("rex hosts add", "rex hosts remove"))],
                         ["rex hosts remove sbx-old"], "sbx adds none, and --off removes the app's entry")

    def test_the_rex_command_installs_rex_where_it_is_missing(self):
        state = {"has_rex": False, "install_ok": True, "installs": 0}
        api = FakeApi([], existing=["sbx-old"])

        def responder(args, data):
            if args[0] == "ssh" and "command -v rex" in args[-1]:
                return Result(0 if state["has_rex"] else 1)
            if args[0] == "ssh" and data and b"pkgs.superlogical.com/rex/install.sh" in data:
                state["installs"] += 1
                if not state["install_ok"]:
                    return Result(1, "", "E: the server cannot be reached\n")
                state["has_rex"] = True
            return ""
        with mock.patch("sbxlib.rex.command", return_value="rex"), mock.patch("sbxlib.cli._need_ssh_include"):
            run = Runner(responder=responder)
            state["install_ok"] = False
            err = io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["rex", "old"], runner=run, api=api), 1)
            self.assertIn("the Rex install in sbx-old failed: E: the server cannot be reached", err.getvalue())
            state["install_ok"] = True
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cli.main(["rex", "old"], runner=run, api=api), 0)
                self.assertEqual(cli.main(["rex", "old"], runner=run, api=api), 0)
        self.assertEqual(state["installs"], 2, "a failed try, then one install; none once Rex is there")

    def test_a_herdr_timeout_does_not_fail_the_sandbox(self):
        from sbxlib.run import CommandError
        events = []

        def responder(args, data):
            events.append(("cmd", " ".join(args)))
            if args[:3] == ["herdr", "machine", "add"]:
                raise CommandError(args, 124, "timeout")
            if args[0] == "git" and args[1] == "-C":
                r = subprocess.run(args, capture_output=True)
                return Result(r.returncode, r.stdout.decode(), r.stderr.decode())
            if args[0] == "mkcert" and "-CAROOT" in args:
                return str(self.tmp / "caroot")
            if args[0] == "mkcert":
                Path(args[args.index("-cert-file") + 1]).write_text("CERT")
                Path(args[args.index("-key-file") + 1]).write_text("KEY")
            return ""
        code = cli.main(["new", "slow"], runner=Runner(responder=responder), api=FakeApi(events))
        self.assertEqual(code, 0, "the sandbox is complete; herdr is a convenience")

    def test_rm_removes_the_saved_herdr_machine(self):
        events = []
        api = FakeApi(events, existing=["sbx-old"])

        def responder(args, data):
            events.append(("cmd", " ".join(args)))
            if args[:3] == ["herdr", "machine", "list"]:
                return '[{"id": "abc123", "label": "sbx-old", "target": "sbx-old"}, {"id": "zzz", "target": "other"}]'
            return ""
        self.assertEqual(cli.main(["rm", "old", "-y"], runner=Runner(responder=responder), api=api), 0)
        self.assertIn(("cmd", "herdr machine remove abc123"), events)
        self.assertNotIn(("cmd", "herdr machine remove zzz"), events)

    def claude_responder(self, events, payloads, token="sk-ant-oat01-tok", has_file=()):
        """`security` holds `token`; a sandbox in `has_file` has the token file."""
        def responder(args, data):
            events.append(("cmd", " ".join(args)))
            payloads.append(data)
            if args[:2] == ["security", "find-generic-password"] and "sbx-claude-token" in args:
                return Result(0 if token else 44, token)
            if args[0] == "ssh" and "ANTHROPIC_BASE_URL" in args[-1]:  # which kind of token file the sandbox has
                return "direct" if any(f"@{h}." in " ".join(args) for h in has_file) else "none"
            if args[0] == "mkcert" and "-CAROOT" in args:
                return str(self.tmp / "caroot")
            if args[0] == "mkcert":
                Path(args[args.index("-cert-file") + 1]).write_text("CERT")
                Path(args[args.index("-key-file") + 1]).write_text("KEY")
            return ""
        return responder

    def test_new_signs_claude_in_unless_told_not_to(self):
        # The direct lane: the token goes into the sandbox. (The default,
        # proxy, has test_proxy_mode_keeps_the_claude_token_in_the_sidecar.)
        Path(os.environ["SBX_CONFIG_DIR"], "config.toml").write_text('sidecar_claude = "direct"\n')
        # Controlled pair: the same run with and without --no-claude.
        for flag, want in (((), True), (("--no-claude",), False)):
            events, payloads = [], []
            code = cli.main(["new", "c1", *flag], runner=Runner(responder=self.claude_responder(events, payloads)),
                            api=FakeApi(events))
            self.assertEqual(code, 0)
            self.assertEqual(b"export CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-tok\n" in payloads, want)
            self.assertEqual(any("hasCompletedOnboarding" in e[1] for e in events if e[0] == "cmd"), want)
            # The token travels on stdin, never in an argv.
            self.assertFalse([e for e in events if "sk-ant-oat01-tok" in " ".join(map(str, e))])
        self.assertFalse([e for e in events if "sbx-claude-token" in str(e)], "--no-claude must not read the keychain")

    def test_new_without_a_token_still_makes_the_sandbox(self):
        events, payloads = [], []
        code = cli.main(["new", "c2"], runner=Runner(responder=self.claude_responder(events, payloads, token="")),
                        api=FakeApi(events))
        self.assertEqual(code, 0)
        self.assertFalse([p for p in payloads if p and b"CLAUDE_CODE_OAUTH_TOKEN" in p])

    def test_claude_token_writes_only_where_the_file_is_or_the_name_is_given(self):
        events, payloads = [], []
        api = FakeApi(events, existing=["sbx-a", "sbx-b", "sbx-c", "sbx-off"])
        api.resources[-1]["status"] = "stopped"
        runner = Runner(responder=self.claude_responder(events, payloads, token="sk-ant-oat01-new", has_file=["sbx-a"]))
        with mock.patch("sys.stdin", io.StringIO("sk-ant-oat01-new\n")):
            code = cli.main(["claude-token", "--stdin", "c"], runner=runner, api=api)
        self.assertEqual(code, 0)
        writes = [e[1] for e in events if e[0] == "cmd" and "claude.env" in e[1] and "cat >" in e[1]]
        self.assertEqual(len(writes), 2)
        self.assertTrue(any("@sbx-a." in w for w in writes) and any("@sbx-c." in w for w in writes),
                        "sbx-a has the file; sbx-c is named; sbx-b has neither")
        self.assertFalse([e for e in events if e[0] == "cmd" and "@sbx-off." in e[1]], "a stopped VM is not contacted")
        self.assertIn(b"export CLAUDE_CODE_OAUTH_TOKEN=sk-ant-oat01-new\n", payloads)
        self.assertTrue(any(e[1].startswith("security add-generic-password") for e in events if e[0] == "cmd"))
        from sbxlib import claudetoken
        self.assertEqual(claudetoken.expires(), dt.date.today() + claudetoken.LIFETIME)

    def test_claude_token_refuses_an_api_key(self):
        events = []
        with mock.patch("sys.stdin", io.StringIO("sk-ant-api03-xyz\n")):
            code = cli.main(["claude-token", "--stdin"], runner=Runner(responder=self.claude_responder(events, [])),
                            api=FakeApi(events))
        self.assertEqual(code, 1)
        self.assertFalse([e for e in events if "add-generic-password" in str(e)])

    def test_claude_token_expiry_warning(self):
        from sbxlib import claudetoken
        self.assertIsNone(claudetoken.expiry_warning())  # no record, no warning
        made = dt.date(2026, 1, 1)
        claudetoken.store(Runner(responder=lambda a, d: ""), "t", today=made)
        end = made + claudetoken.LIFETIME
        self.assertIsNone(claudetoken.expiry_warning(end - dt.timedelta(days=31)))
        self.assertIn("expires on", claudetoken.expiry_warning(end - dt.timedelta(days=30)))
        self.assertIn("expired on", claudetoken.expiry_warning(end))

    def test_rm_and_gc_touch_only_sandboxes(self):
        events = []
        api = FakeApi(events, existing=["sbx-old"])
        api.resources[-1]["tags"] = "sbx;sbx-agent;sbx-exp-20200101"
        api.resources.append({"type": "qemu", "vmid": 500, "name": "sbx-lookalike", "node": "pve", "tags": ""})
        self.assertEqual(cli.main(["gc", "-y"], runner=Runner(responder=lambda a, d: ""), api=api), 0)
        deleted = [e[2] for e in events if e[0] == "api" and e[1] == "DELETE"]
        # A VM with a matching NAME but no `sbx` tag is not ours to destroy.
        self.assertEqual(deleted, ["/nodes/pve/qemu/9101"])


class GitAuthorTest(unittest.TestCase):
    """Real git and a real shell: where the author comes from, and what a commit
    in the sandbox records."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"HOME": str(self.home), "GIT_CONFIG_NOSYSTEM": "1",
                                           "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig")})
        env.start()
        self.addCleanup(env.stop)
        self.checkout = self.home / "app"
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.checkout)], check=True)

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True, cwd=cwd).stdout.strip()

    def author(self, project=None, **settings):
        return cli._git_author(Config(**settings), Runner(), project)

    def in_checkout(self):
        return SimpleNamespace(checkout=self.checkout)

    def test_config_wins_over_git(self):
        self.git("config", "--global", "user.name", "Global")
        self.git("config", "--global", "user.email", "global@example.com")
        self.assertEqual(self.author(self.in_checkout(), git_author_name="Ada", git_author_email="ada@example.com"),
                         ("Ada", "ada@example.com"))

    def test_each_value_falls_back_alone(self):
        self.git("config", "--global", "user.email", "global@example.com")
        self.assertEqual(self.author(git_author_name="Ada"), ("Ada", "global@example.com"))

    def test_with_no_checkout_git_gives_the_global_values(self):
        self.git("config", "--global", "user.name", "Global")
        self.git("config", "--global", "user.email", "global@example.com")
        self.assertEqual(self.author(), ("Global", "global@example.com"))
        self.assertEqual(self.author(SimpleNamespace(checkout=None)), ("Global", "global@example.com"))

    def test_a_checkout_can_have_its_own_author(self):
        self.git("config", "--global", "user.name", "Global")
        self.git("config", "--global", "user.email", "global@example.com")
        self.git("-C", str(self.checkout), "config", "user.email", "local@example.com")
        self.assertEqual(self.author(self.in_checkout()), ("Global", "local@example.com"))

    def test_an_include_if_of_the_checkout_counts(self):
        (self.home / "work.inc").write_text("[user]\n\temail = work@example.com\n")
        self.git("config", "--global", "user.email", "global@example.com")
        self.git("config", "--global", f"includeIf.gitdir:{self.checkout.resolve()}/.path", str(self.home / "work.inc"))
        self.assertEqual(self.author(self.in_checkout())[1], "work@example.com")

    def test_no_git_on_this_machine_is_no_author(self):
        def responder(argv, data):
            raise cli.CommandError(argv, 127, "git: command not found")
        self.assertEqual(cli._git_author(Config(), Runner(responder=responder), None), ("", ""))

    def test_a_commit_in_the_sandbox_records_the_author_and_the_shell_runs_nothing_from_it(self):
        name = "Ada O'Neil \"$(touch pwned)\" Jr"
        home = self.home

        class LocalVm:
            def __init__(self, shell):
                self.shell = shell

            def run(self, cmd, **k):
                done = subprocess.run([self.shell, "-c", cmd], capture_output=True, text=True, cwd=home)
                assert done.returncode == 0, done.stderr

        for shell in ("sh", "zsh"):
            if shutil.which(shell) is None:
                continue
            with self.subTest(shell=shell):
                cli._install_git_author(Config(git_author_name=name, git_author_email="ada@example.com"),
                                        Runner(), LocalVm(shell), None)
                self.git("commit", "-q", "--allow-empty", "-m", "one", cwd=self.checkout)
                self.assertEqual(self.git("log", "-1", "--format=%an|%ae|%cn|%ce", cwd=self.checkout),
                                 f"{name}|ada@example.com|{name}|ada@example.com")
                self.assertFalse((home / "pwned").exists())

    def test_with_no_author_nothing_goes_into_the_sandbox(self):
        class NoVm:
            def run(self, cmd, **k):
                raise AssertionError(cmd)
        cli._install_git_author(Config(), Runner(), NoVm(), None)


class GuideTest(unittest.TestCase):
    def test_guide_and_bare_sbx_print_the_same_screen(self):
        import contextlib, io
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"SBX_CONFIG_DIR": tmp}):
            outs = []
            for argv in (["guide"], []):
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    self.assertEqual(cli.main(argv, runner=Runner(responder=lambda a, d: "")), 0)
                outs.append(out.getvalue())
        self.assertEqual(outs[0], outs[1])
        text = outs[0]
        for needle in ("sbx new lab", "sbx git-token", "sbx.internal", "agent", "personal", "usage.md",
                       "9001 sbx-gw", "sbx-tpl-*", "sbx template rebuild", "vmbr77, vmbr78", "10.77.0.0/24"):
            self.assertIn(needle, text)
        self.assertLess(text.count("\n"), 80, "the guide must fit two screens at most")


class SmallTests(unittest.TestCase):
    def test_hostname(self):
        self.assertEqual(names.hostname("myapp"), "sbx-myapp")
        self.assertEqual(names.hostname("sbx-my-game"), "sbx-my-game")
        for bad in ["", "MyApp", "a_b", "-a", "a-", "a--b", "gw", "template", "base-1", "x" * 70, "a.b"]:
            with self.subTest(bad=bad), self.assertRaises(names.NameError_):
                names.hostname(bad)

    def test_project_name(self):
        self.assertEqual(names.project_name("git@github.com:example/ui-kit.git"), "ui-kit")
        self.assertEqual(names.project_name("https://github.com/a/b/"), "b")

    def test_defaults_env_is_read_by_python_as_bash_reads_it(self):
        env = parse_env_file('A=1\n# c\nB="x y"  # tail\nC=\n')
        self.assertEqual(env, {"A": "1", "B": "x y", "C": ""})
        none = Path("/nonexistent")
        cfg = load(config_path=none, local_path=none)
        self.assertEqual((cfg.domain, cfg.agent_bridge, cfg.template_pool), ("sbx.internal", "vmbr77", "sbx-templates"))

    def test_config_defaults_match_defaults_conf(self):
        # A Config() made in code must agree with the file that the host reads.
        from sbxlib.config import _ENV_MAP, Config, DEFAULTS_ENV
        shared = parse_env_file(DEFAULTS_ENV.read_text())
        plain = Config()
        for env_key, field in _ENV_MAP.items():
            with self.subTest(key=env_key):
                self.assertEqual(str(getattr(plain, field)), shared[env_key])

    def test_vlan_follows_the_id_range_and_stays_in_range(self):
        cfg = load()
        self.assertEqual((cfg.vlan_for(9100), cfg.vlan_for(9101), cfg.vlan_for(9199)), (2, 3, 101))
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "local.conf"
            local.write_text("SBX_VMID_MIN=100\nSBX_VMID_MAX=9999\n")
            with self.assertRaisesRegex(ConfigError, "wider than the 4093 VLANs"):
                load(local_path=local)

    def test_config_toml_cannot_disagree_with_a_shared_key(self):
        with tempfile.TemporaryDirectory() as tmp:
            conf = Path(tmp) / "config.toml"
            conf.write_text('domain = "sbx.internal"\n')
            self.assertEqual(load(config_path=conf).domain, "sbx.internal")
            conf.write_text('domain = "other.internal"\n')
            with self.assertRaisesRegex(ConfigError, "SBX_DOMAIN in host/local.conf"):
                load(config_path=conf)

    def test_local_conf_overrides_the_defaults_for_the_mac_too(self):
        # One override file for the host scripts AND the Mac tool: a bridge
        # renamed for the host must not leave `sbx new` on the old bridge.
        with tempfile.TemporaryDirectory() as tmp:
            local = Path(tmp) / "local.conf"
            local.write_text("SBX_AGENT_BRIDGE=vmbr90\nSBX_DOMAIN=lab.internal\nSBX_GW_CTID=123\n")
            cfg = load(config_path=Path("/nonexistent"), local_path=local)
        self.assertEqual((cfg.agent_bridge, cfg.personal_bridge, cfg.domain), ("vmbr90", "vmbr78", "lab.internal"))


if __name__ == "__main__":
    unittest.main()


class ExtendTest(unittest.TestCase):
    """sbx extend: the expiry tag is replaced, and the other tags stay."""

    def run_extend(self, tags, *argv):
        import datetime as dt
        from sbxlib.pve import Sandbox
        box = Sandbox(9107, "sbx-app", "pve", "running", tuple(tags))
        pve = mock.Mock()
        pve.require.return_value = box
        with mock.patch("sbxlib.cli._pve", return_value=pve):
            code = cli.main(["extend", "app", *argv], runner=Runner(responder=lambda a, d: ""))
        return code, pve.set_expiry.call_args, dt

    def test_never_removes_the_expiry(self):
        code, call, _ = self.run_extend(["sbx", "sbx-agent", "sbx-exp-20260929"], "--never")
        self.assertEqual(code, 0)
        self.assertIsNone(call.args[1])

    def test_days_count_from_the_later_of_today_and_the_expiry(self):
        import datetime as dt
        today = dt.date.today()
        later = today + dt.timedelta(days=10)
        _, call, _ = self.run_extend(["sbx", f"sbx-exp-{later:%Y%m%d}"], "--days", "5")
        self.assertEqual(call.args[1], later + dt.timedelta(days=5))
        _, call, _ = self.run_extend(["sbx", "sbx-exp-20200101"], "--days", "5")
        self.assertEqual(call.args[1], today + dt.timedelta(days=5))

    def test_set_expiry_keeps_the_other_tags(self):
        import datetime as dt
        from sbxlib.pve import Pve, Sandbox
        calls = []
        pve = Pve.__new__(Pve)
        pve.api = lambda method, path, body=None: calls.append((method, path, body))
        box = Sandbox(9107, "sbx-app", "pve", "running", ("sbx", "sbx-agent", "sbx-proj-app", "sbx-exp-20260929"))
        pve.set_expiry(box, dt.date(2026, 10, 9))
        self.assertEqual(calls[-1][2], {"tags": "sbx;sbx-agent;sbx-proj-app;sbx-exp-20261009"})
        pve.set_expiry(box, None)
        self.assertEqual(calls[-1][2], {"tags": "sbx;sbx-agent;sbx-proj-app"})
