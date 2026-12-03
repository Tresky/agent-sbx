"""The runtime layer (sbxlib/runtime.py): what `sbx new` writes into a
sandbox and `sbx update` writes again, and how it keeps what a recipe or a
person added."""
import contextlib
import hashlib
import io
import shlex
import unittest
from unittest import mock

from sbxlib import cli, runtime
from sbxlib.config import Config
from sbxlib.pve import Pve, Sandbox
from sbxlib.run import Result, Runner


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


class FakeVm:
    """A VM as a dict of files. It answers the probe and the fetch the way the
    real commands do, and records every other command."""

    def __init__(self, files=None, cert=False, hostname="sbx-lab"):
        self.files = dict(files or {})
        self.cert, self.hostname = cert, hostname
        self.puts, self.commands = [], []

    def _paths(self, command):
        return [w for w in shlex.split(command.replace(";", " ; ")) if w in self.files]

    def run(self, command, *, input=None, check=True, capture=True):
        if command.startswith("sha256sum"):
            out = "".join(f"{sha(self.files[p])}  {p}\n" for p in self._paths(command))
            return Result(0, out + ("cert\n" if self.cert else ""))
        if "base64 -w0" in command:
            import base64
            return Result(0, "".join(f"{p}\t{base64.b64encode(self.files[p]).decode()}\n"
                                     for p in dict.fromkeys(self._paths(command))))
        self.commands.append(command)
        return Result(0)

    def put(self, data, dest, *, mode="0600", sudo=False, group="root"):
        self.puts.append(dest)
        self.files[dest] = data


def no_history(src):
    return ()


class NotesTest(unittest.TestCase):
    def test_an_agent_sandbox_gets_the_sidecar_sections_and_its_own_names(self):
        text = runtime.notes(Config(), "sbx-lab", "agent", https=True)
        self.assertIn("`sbx-lab`", text)
        self.assertIn(f"https://sbx-lab.{Config().domain}:{runtime.FILES_PORT}/", text)
        self.assertIn("through its sidecar", text)
        self.assertIn("ANTHROPIC_BASE_URL", text)
        self.assertNotIn("This is a personal sandbox", text)
        self.assertNotIn("/expose", text)  # ports are open by default
        self.assertNotIn("{{", text)
        self.assertNotIn("<!--", text)

    def test_a_personal_sandbox_gets_its_own_section(self):
        text = runtime.notes(Config(), "sbx-me", "personal", https=False)
        self.assertIn("This is a personal sandbox", text)
        self.assertNotIn("through its sidecar", text)
        self.assertNotIn("clean` snapshot", text)
        self.assertIn(f"http://sbx-me.{Config().domain}:{runtime.FILES_PORT}/", text)

    def test_ask_mode_says_how_to_ask_for_a_port(self):
        cfg = Config(sidecar_ports="ask")
        text = runtime.notes(cfg, "sbx-lab", "agent", https=True)
        self.assertIn(f"http://{cfg.sidecar_addr}:8081/expose", text)
        self.assertNotIn("/expose", runtime.notes(Config(sidecar_ports="ask", sidecar_claude="direct"),
                                                   "sbx-lab", "agent", https=True))

    def test_an_agent_sandbox_with_no_sidecar_gets_no_sidecar_text(self):
        text = runtime.notes(Config(agent_sidecar=False), "sbx-lab", "agent", https=True)
        self.assertNotIn("sidecar holds", text)


class MergeNotesTest(unittest.TestCase):
    def test_an_empty_file_gets_the_block(self):
        out = runtime.merge_notes("", "# notes\n")
        self.assertEqual(out, f"{runtime.NOTES_BEGIN}\n# notes\n{runtime.NOTES_END}\n")

    def test_the_users_text_stays_and_the_block_goes_first(self):
        out = runtime.merge_notes("my own rule\n", "# notes")
        self.assertTrue(out.startswith(runtime.NOTES_BEGIN))
        self.assertTrue(out.endswith("\n\nmy own rule\n"))

    def test_a_second_merge_replaces_the_block_and_keeps_the_rest(self):
        once = runtime.merge_notes("before\n", "old")
        edited = "top\n" + once + "after\n"
        out = runtime.merge_notes(edited, "new")
        self.assertIn("new", out)
        self.assertNotIn("old", out)
        self.assertTrue(out.startswith("top\n"))
        self.assertTrue(out.endswith("before\nafter\n"))
        self.assertEqual(runtime.merge_notes(out, "new"), out)


class MergeShellTest(unittest.TestCase):
    OLD, NEW = b"export A=1\n", b"export A=2\n"

    def test_lines_added_at_the_end_stay(self):
        added = b"export PGHOST=127.0.0.1  # sbx-rails-postgres\n"
        self.assertEqual(runtime.merge_shell(self.OLD + added, self.NEW, [self.OLD]), self.NEW + added)

    def test_the_current_file_stays_the_same(self):
        self.assertEqual(runtime.merge_shell(self.NEW, self.NEW, [self.OLD]), self.NEW)

    def test_a_change_in_the_middle_is_left_to_a_person(self):
        self.assertIsNone(runtime.merge_shell(b"export A=9\n", self.NEW, [self.OLD]))

    def test_the_longest_version_wins(self):
        longer = self.OLD + b"export B=1\n"
        self.assertEqual(runtime.merge_shell(longer + b"mine\n", self.NEW, [self.OLD, longer]), self.NEW + b"mine\n")

    def test_the_git_history_holds_the_committed_versions(self):
        history = runtime.git_history("zshenv")
        if not history:
            self.skipTest("no git history in this checkout")
        self.assertTrue(all(isinstance(v, bytes) and v for v in history))


class FilesTest(unittest.TestCase):
    def test_the_caddyfile_listens_on_loopback_at_the_port_and_hides_dotfiles(self):
        caddyfile = (runtime.FILES / "files.Caddyfile").read_text()
        self.assertIn(f"http://:{runtime.FILES_PORT} {{", caddyfile)
        self.assertIn("bind 127.0.0.1", caddyfile)
        self.assertIn("hide .*", caddyfile)
        self.assertIn("admin off", caddyfile)

    def test_the_unit_reads_the_caddyfile_that_the_update_writes(self):
        unit = (runtime.FILES / "sbx-files.service").read_text()
        caddyfile = next(it for it in runtime.items(Config(), "sbx-lab", "agent", True) if it.dest.endswith("Caddyfile"))
        self.assertIn(f"--config %h/{caddyfile.dest}", unit)
        self.assertIn(f"%h/{runtime.SHARE_DIR}", unit)

    def test_the_facts(self):
        cfg = Config()
        text = runtime.facts(cfg, "sbx-lab", "agent").decode()
        self.assertIn("SBX_NAME=lab\n", text)
        self.assertIn(f"SBX_FQDN=sbx-lab.{cfg.domain}\n", text)
        self.assertIn(f"SBX_FILES_PORT={runtime.FILES_PORT}\n", text)
        self.assertIn(f"SBX_SIDECAR={cfg.sidecar_addr}\n", text)
        self.assertNotIn("SBX_SIDECAR=", runtime.facts(cfg, "sbx-me", "personal").decode())


class ApplyTest(unittest.TestCase):
    def wanted(self, https=False, profile="agent"):
        return {it.dest: it for it in runtime.items(Config(), "sbx-lab", profile, https)}

    def test_a_new_vm_gets_every_file_and_the_services_start(self):
        vm = FakeVm()
        report = runtime.apply(vm, Config(), "sbx-lab", "agent", fresh=True, history=no_history)
        self.assertEqual(set(vm.puts), set(self.wanted()) | {f"{runtime.SHELL_BASE}/zshenv",
                                                              f"{runtime.SHELL_BASE}/zshrc"})
        self.assertEqual(report.changed, ["shell", "mirror", "recipe runner", "file server", "sbx-share",
                                          "facts", "notes"])
        self.assertIn("sudo systemctl restart sbx-mirror", vm.commands)
        self.assertTrue(any("systemctl --user restart sbx-files" in c for c in vm.commands))

    def test_a_second_run_changes_nothing(self):
        vm = FakeVm(cert=True)
        runtime.apply(vm, Config(), "sbx-lab", "agent", fresh=True, history=no_history)
        vm.puts, vm.commands = [], []
        report = runtime.apply(vm, Config(), "sbx-lab", "agent", history=no_history)
        self.assertEqual((report.changed, vm.puts, vm.commands), ([], [], []))

    def test_check_reports_and_changes_nothing(self):
        vm = FakeVm()
        report = runtime.apply(vm, Config(), "sbx-lab", "agent", check=True, history=no_history)
        self.assertIn("notes", report.changed)
        self.assertEqual((vm.puts, vm.commands), ([], []))

    def test_the_certificate_picks_the_scheme_of_the_notes(self):
        vm = FakeVm(cert=True)
        runtime.apply(vm, Config(), "sbx-lab", "agent", fresh=True, history=no_history)
        self.assertIn(b"https://sbx-lab.", vm.files[runtime.NOTES_FILE])

    def test_an_update_keeps_what_a_recipe_added_to_the_shell_files(self):
        current = self.wanted()[".zshenv"].data
        old, added = b"# an older zshenv\n", b"export PGHOST=127.0.0.1  # sbx-rails-postgres\n"
        vm = FakeVm({".zshenv": old + added})
        report = runtime.apply(vm, Config(), "sbx-lab", "agent", history=lambda src: (old,))
        self.assertEqual(vm.files[".zshenv"], current + added)
        self.assertIn("shell", report.changed)

    def test_the_copy_of_what_sbx_wrote_is_the_base_when_git_has_no_such_version(self):
        current = self.wanted()[".zshenv"].data
        dirty, added = b"# written from a checkout with uncommitted changes\n", b"export MINE=1\n"
        vm = FakeVm({".zshenv": dirty + added, f"{runtime.SHELL_BASE}/zshenv": dirty})
        report = runtime.apply(vm, Config(), "sbx-lab", "agent", history=no_history)
        self.assertEqual(report.kept, [])
        self.assertEqual(vm.files[".zshenv"], current + added)
        self.assertEqual(vm.files[f"{runtime.SHELL_BASE}/zshenv"], current)

    def test_an_up_to_date_shell_file_gets_its_base_with_no_report(self):
        current = self.wanted()[".zshenv"].data
        vm = FakeVm({".zshenv": current + b"export MINE=1\n"})
        runtime.apply(vm, Config(), "sbx-lab", "agent", history=no_history)
        self.assertNotIn(".zshenv", vm.puts)
        self.assertEqual(vm.files[".zshenv"], current + b"export MINE=1\n")
        self.assertEqual(vm.files[f"{runtime.SHELL_BASE}/zshenv"], current)

    def test_a_shell_file_changed_in_the_middle_stays(self):
        vm = FakeVm({".zshenv": b"something else entirely\n"})
        report = runtime.apply(vm, Config(), "sbx-lab", "agent", history=no_history)
        self.assertEqual(vm.files[".zshenv"], b"something else entirely\n")
        self.assertEqual(report.kept, ["~/.zshenv"])

    def test_a_fresh_vm_replaces_the_templates_shell_files(self):
        vm = FakeVm({".zshenv": b"the template's own copy\n"})
        runtime.apply(vm, Config(), "sbx-lab", "agent", fresh=True, history=no_history)
        self.assertEqual(vm.files[".zshenv"], self.wanted()[".zshenv"].data)

    def test_the_users_claude_md_stays(self):
        vm = FakeVm({runtime.NOTES_FILE: b"# my rules\nuse tabs\n"})
        runtime.apply(vm, Config(), "sbx-lab", "agent", fresh=True, history=no_history)
        text = vm.files[runtime.NOTES_FILE].decode()
        self.assertTrue(text.startswith(runtime.NOTES_BEGIN))
        self.assertTrue(text.endswith("# my rules\nuse tabs\n"))

    def test_an_unchanged_file_server_is_not_restarted(self):
        vm = FakeVm()
        runtime.apply(vm, Config(), "sbx-lab", "agent", fresh=True, history=no_history)
        vm.files[runtime.NOTES_FILE] = b"stale"
        vm.puts, vm.commands = [], []
        report = runtime.apply(vm, Config(), "sbx-lab", "agent", history=no_history)
        self.assertEqual(report.changed, ["notes"])
        self.assertEqual(vm.commands, [])

    def test_the_sidecar_is_applied_only_when_its_files_change(self):
        sc = FakeVm()
        self.assertTrue(runtime.apply_sidecar(sc))
        self.assertEqual(sc.commands, ["sudo sbx-sidecar-apply"])
        sc.commands = []
        self.assertFalse(runtime.apply_sidecar(sc))
        self.assertEqual(sc.commands, [])



class CommandTest(unittest.TestCase):
    LAB = Sandbox(9101, "sbx-lab", "pve", "running", ("sbx", "sbx-agent"))
    ME = Sandbox(9103, "sbx-me", "pve", "running", ("sbx", "sbx-personal"))
    OFF = Sandbox(9105, "sbx-off", "pve", "stopped", ("sbx", "sbx-agent"))

    def setUp(self):
        self.pve = mock.create_autospec(Pve, instance=True)
        self.pve.sandboxes.return_value = [self.LAB, self.ME, self.OFF]
        self.pve.require.side_effect = lambda h: {b.hostname: b for b in self.pve.sandboxes()}[h]
        self.pve.sidecars.return_value = {"sbx-lab": mock.Mock()}
        self.calls = []

    def run_cli(self, *argv, responder=lambda a, d: "", changed=("notes",), sidecar=True):
        def apply(vm, cfg, host, profile, **k):
            self.calls.append((host, profile, k))
            return runtime.Report(changed=list(changed))

        def apply_sidecar(sc, **k):
            self.calls.append(("sidecar", sc.port, k))
            return sidecar
        out = io.StringIO()
        with mock.patch("sbxlib.cli._pve", return_value=self.pve), \
             mock.patch("sbxlib.cli.runtime.apply", side_effect=apply), \
             mock.patch("sbxlib.cli.runtime.apply_sidecar", side_effect=apply_sidecar), \
             contextlib.redirect_stdout(out):
            args = cli.build_parser().parse_args(list(argv))
            code = args.fn(args, Config(), Runner(responder=responder))
        return code, out.getvalue()

    def test_update_needs_names_or_all(self):
        with self.assertRaises(cli.InputError):
            self.run_cli("update")
        with self.assertRaises(cli.InputError):
            self.run_cli("update", "lab", "--all")

    def test_update_all_skips_a_stopped_sandbox_and_updates_the_sidecar(self):
        code, out = self.run_cli("update", "--all")
        self.assertEqual(code, 0)
        self.assertEqual([c[0] for c in self.calls], ["sbx-lab", "sidecar", "sbx-me"])
        self.assertEqual(self.calls[1][1], cli.SIDECAR_SSH_PORT)
        self.assertIn("sbx-lab: updated: notes, sidecar (its proxy restarted)", out)
        self.assertIn("sbx-me: updated: notes", out)
        self.assertIn("sbx-off: stopped; skipped", out)

    def test_a_named_stopped_sandbox_fails(self):
        code, _ = self.run_cli("update", "off")
        self.assertEqual((code, self.calls), (1, []))

    def test_check_changes_nothing_and_says_what_is_out_of_date(self):
        code, out = self.run_cli("update", "lab", "--check")
        self.assertEqual(code, 0)
        self.assertEqual(self.calls[0][2], {"check": True})
        self.assertEqual(self.calls[1][2], {"check": True})
        self.assertIn("sbx-lab: out of date: notes, sidecar", out)

    def test_up_to_date(self):
        _, out = self.run_cli("update", "me", changed=(), sidecar=False)
        self.assertEqual(out, "sbx-me: up to date\n")

    def test_files_opens_the_listing(self):
        seen = []

        def responder(argv, data):
            seen.append(argv)
            return "cert\nunit\nactive\n" if argv[0] == "ssh" else ""
        with mock.patch("sbxlib.cli.shutil.which", return_value="/usr/bin/open"):
            code, out = self.run_cli("files", "lab", responder=responder)
        url = f"https://sbx-lab.{Config().domain}:{runtime.FILES_PORT}/"
        self.assertEqual((code, out), (0, url + "\n"))
        self.assertEqual(seen[-1], ["/usr/bin/open", url])

    def test_files_in_a_sandbox_from_before_says_to_update(self):
        with self.assertRaises(cli.VmError) as caught:
            self.run_cli("files", "lab", responder=lambda a, d: "cert\n")
        self.assertIn("sbx update lab", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
