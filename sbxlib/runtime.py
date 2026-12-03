"""The runtime layer of a sandbox: the small files and services that sbx owns
in a VM, apart from the slow parts that the template caches.

`sbx new` writes them into each new sandbox, and `sbx update` writes them
again into a sandbox that runs already. A new feature of this kind therefore
reaches an existing sandbox with no new VM and no template build. A change to
the template itself (a package, a component) still needs a template build and
a new sandbox.

There are three kinds of file:

- WHOLE files, which sbx alone writes. A file is replaced when its digest
  differs from the checkout's.
- SHELL files (~/.zshenv, ~/.zshrc). A recipe appends lines to them (the Rails
  example adds PGHOST). The update keeps what follows a version that sbx wrote
  and replaces that version. sbx keeps a copy of what it wrote in SHELL_BASE,
  because a checkout with uncommitted changes writes a version that no git
  history holds; a sandbox from before that copy has the git history only. A
  file that starts with no known version was changed in the middle: it stays
  as it is, and the report names it.
- NOTES: a marked block in ~/.claude/CLAUDE.md, the instructions that Claude
  Code in the sandbox reads (template/files/claude-notes.md, with the
  sandbox's own facts). The text outside the markers stays.

One SSH call reads the state (`sha256sum` of each file, and whether the
sandbox has a certificate). A VM that has none of the files prints nothing.
A second call reads the shell and notes files that need a merge. Then each
changed file is written, and the steps that the changes need run: a restart
of sbx-mirror, of sbx-files, or of the sidecar's proxy.

sbx-files serves ~/share on 127.0.0.1:FILES_PORT as dev. sbx-mirror gives the
port https on the sandbox's own address, as it does for any dev server, so
only the devices that reach the sandbox reach the files: the user's tailnet,
never the public internet.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import re
import shlex
import subprocess
from dataclasses import dataclass, field

from .config import REPO_ROOT, Config
from .vm import Vm, VmError

FILES_PORT = 7777
SHARE_DIR = "share"  # in dev's home
NOTES_FILE = ".claude/CLAUDE.md"
SHELL_BASE = ".local/state/sbx/shell-base"  # the shell files as sbx wrote them
NOTES_BEGIN = "<!-- sbx:begin: sbx update replaces the text up to sbx:end -->"
NOTES_END = "<!-- sbx:end -->"
CERT = "/etc/sbx/tls/cert.pem"
FILES = REPO_ROOT / "template" / "files"
SIDECAR = REPO_ROOT / "sidecar"


@dataclass(frozen=True)
class Item:
    part: str          # the name that the report shows
    dest: str          # a path in the VM; a relative path is in dev's home
    data: bytes
    mode: str = "0644"
    sudo: bool = False
    kind: str = "whole"  # whole, shell or notes
    src: str = ""        # the file in template/files, for the git history of a shell file


@dataclass
class Report:
    changed: list[str] = field(default_factory=list)  # the parts, in order
    kept: list[str] = field(default_factory=list)     # shell files that were changed by hand
    warnings: list[str] = field(default_factory=list)

    def add(self, part: str) -> None:
        if part not in self.changed:
            self.changed.append(part)


@dataclass
class State:
    sha: dict[str, str]
    cert: bool


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def flags(cfg: Config, profile: str) -> set[str]:
    """The conditions that pick the sections of the notes."""
    out = {profile}
    if cfg.sidecar_for(profile):
        out.add("sidecar")
        if cfg.sidecar_claude == "proxy":
            out.add("proxy")
        if cfg.sidecar_ports == "ask":
            out.add("ask")
            if cfg.sidecar_claude == "proxy":
                out.add("ask-proxy")
    return out


def files_url(cfg: Config, hostname: str, https: bool) -> str:
    return f"{'https' if https else 'http'}://{cfg.fqdn(hostname)}:{FILES_PORT}/"


def facts(cfg: Config, hostname: str, profile: str) -> bytes:
    """/etc/sbx/sandbox.env: the sandbox's facts, for sbx-share and any script."""
    values = {
        "SBX_NAME": hostname.removeprefix("sbx-"),
        "SBX_HOSTNAME": hostname,
        "SBX_FQDN": cfg.fqdn(hostname),
        "SBX_PROFILE": profile,
        "SBX_FILES_PORT": str(FILES_PORT),
        "SBX_PORTS": cfg.sidecar_ports if cfg.sidecar_for(profile) else "open",
    }
    if cfg.sidecar_for(profile):
        values["SBX_SIDECAR"] = cfg.sidecar_addr
    lines = ["# Written by sbx (sbxlib/runtime.py). `sbx update` writes it again."]
    lines += [f"{k}={shlex.quote(v)}" for k, v in values.items()]
    return ("\n".join(lines) + "\n").encode()


_IF = re.compile(r"^<!-- if:([\w-]+) -->\n(.*?)^<!-- end -->\n", re.S | re.M)


def notes(cfg: Config, hostname: str, profile: str, https: bool) -> str:
    """The notes for Claude Code in this sandbox: claude-notes.md with the
    sections of its profile and settings, and its own names."""
    on = flags(cfg, profile)
    text = _IF.sub(lambda m: m.group(2) if m.group(1) in on else "", (FILES / "claude-notes.md").read_text())
    values = {"hostname": hostname, "profile": profile, "fqdn": cfg.fqdn(hostname),
              "files_port": str(FILES_PORT), "files_url": files_url(cfg, hostname, https),
              "scheme": "https" if https else "http",
              "sidecar": cfg.sidecar_addr if cfg.sidecar_for(profile) else ""}
    for key, value in values.items():
        text = text.replace("{{" + key + "}}", value)
    return text


def merge_notes(existing: str, block: str) -> str:
    """CLAUDE.md with the sbx block replaced, or added at the top. The rest of
    the file stays as it is."""
    wrapped = f"{NOTES_BEGIN}\n{block.strip()}\n{NOTES_END}"
    start = existing.find(NOTES_BEGIN)
    end = existing.find(NOTES_END, start) if start != -1 else -1
    if start != -1 and end != -1:
        return existing[:start] + wrapped + existing[end + len(NOTES_END):]
    if not existing.strip():
        return wrapped + "\n"
    return wrapped + "\n\n" + existing


def merge_shell(remote: bytes, current: bytes, history) -> bytes | None:
    """The current file, then what was added at the end of the old one. None
    when the old one starts with no version that sbx wrote: someone changed it
    in the middle, and only a person can merge that."""
    for base in sorted({current, *history}, key=len, reverse=True):
        if base and remote.startswith(base):
            return current + remote[len(base):]
    return None


@functools.cache
def git_history(src: str) -> tuple[bytes, ...]:
    """Every committed version of template/files/<src>, from this checkout.
    No history (no git, or no checkout) leaves only the current file."""
    rel = f"template/files/{src}"
    git = ["git", "-C", str(REPO_ROOT)]
    try:
        log = subprocess.run(git + ["log", "--format=%H", "--", rel], capture_output=True, text=True)
    except OSError:
        return ()
    out = []
    for rev in log.stdout.split() if log.returncode == 0 else []:
        show = subprocess.run(git + ["show", f"{rev}:{rel}"], capture_output=True)
        if show.returncode == 0:
            out.append(show.stdout)
    return tuple(out)


def items(cfg: Config, hostname: str, profile: str, https: bool) -> list[Item]:
    def f(name: str) -> bytes:
        return (FILES / name).read_bytes()
    return [
        Item("shell", ".zshenv", f("zshenv"), kind="shell", src="zshenv"),
        Item("shell", ".zshrc", f("zshrc"), kind="shell", src="zshrc"),
        Item("mirror", "/usr/local/lib/sbx/sbx_mirror.py", f("sbx_mirror.py"), sudo=True),
        Item("recipe runner", "/usr/local/bin/sbx-recipe-run", f("sbx-recipe-run"), mode="0755", sudo=True),
        Item("recipe runner", "/usr/local/lib/sbx/bash_env", f("bash_env"), sudo=True),
        Item("file server", ".config/sbx/files.Caddyfile", f("files.Caddyfile")),
        Item("file server", ".config/systemd/user/sbx-files.service", f("sbx-files.service")),
        Item("sbx-share", "/usr/local/bin/sbx-share", f("sbx-share"), mode="0755", sudo=True),
        Item("facts", "/etc/sbx/sandbox.env", facts(cfg, hostname, profile), sudo=True),
        Item("notes", NOTES_FILE, notes(cfg, hostname, profile, https).encode(), kind="notes"),
    ]


def sidecar_items() -> list[Item]:
    """The sidecar's scripts. Its template has older copies; these replace them."""
    return [
        Item("sidecar", "/usr/local/bin/sbx-sidecar-apply", (SIDECAR / "sbx-sidecar-apply").read_bytes(),
             mode="0755", sudo=True),
        Item("sidecar", "/usr/local/lib/sbx/sidecar-nftables.tmpl", (SIDECAR / "nftables.conf.tmpl").read_bytes(),
             sudo=True),
        Item("sidecar", "/usr/local/lib/sbx/sidecar.py", (SIDECAR / "sidecar.py").read_bytes(), sudo=True),
    ]


def probe(vm: Vm, paths: list[str]) -> State:
    """The digest of each file that exists, and whether the VM has a
    certificate. A file that does not exist prints no line."""
    q = " ".join(shlex.quote(p) for p in paths)
    out = vm.run(f"sha256sum -- {q} 2>/dev/null; test -e {CERT} && echo cert; true").stdout
    sha, cert = {}, False
    for line in out.splitlines():
        digest, sep, path = line.partition("  ")
        if sep and re.fullmatch(r"[0-9a-f]{64}", digest):
            sha[path] = digest
        elif line.strip() == "cert":
            cert = True
    return State(sha, cert)


def fetch(vm: Vm, paths: list[str]) -> dict[str, bytes]:
    """The exact bytes of a few files, base64 on the wire."""
    script = "; ".join(f"printf '%s\\t' {shlex.quote(p)}; base64 -w0 -- {shlex.quote(p)}; echo" for p in paths)
    out = {}
    for line in vm.run(script).stdout.splitlines():
        path, sep, data = line.partition("\t")
        if sep:
            out[path] = base64.b64decode(data)
    missing = [p for p in paths if p not in out]
    if missing:
        raise VmError(f"{vm.hostname}: could not read {', '.join(missing)}")
    return out


def apply(vm: Vm, cfg: Config, hostname: str, profile: str, *, fresh: bool = False, check: bool = False,
          history=git_history) -> Report:
    """Bring the runtime layer of one sandbox up to date. `fresh` (sbx new):
    the shell files are the template's and nothing was added, so they are
    replaced whole. `check`: report, and change nothing."""
    report = Report()
    first = items(cfg, hostname, profile, False)
    bases = {it.dest: f"{SHELL_BASE}/{it.src}" for it in first if it.kind == "shell"}
    state = probe(vm, [it.dest for it in first] + list(bases.values()))
    wanted = items(cfg, hostname, profile, state.cert)

    def needs_text(it: Item) -> bool:
        if it.dest not in state.sha:
            return False
        if it.kind == "notes":
            return True
        return it.kind == "shell" and not fresh and state.sha[it.dest] != _sha(it.data)

    reads = [it.dest for it in wanted if needs_text(it)]
    reads += [bases[d] for d in list(reads) if d in bases and bases[d] in state.sha]
    texts = fetch(vm, reads) if reads else {}
    writes, quiet = [], []
    for it in wanted:
        want = it.data
        if it.kind == "shell":
            if it.dest in texts:
                known = (*history(it.src), *([texts[bases[it.dest]]] if bases[it.dest] in texts else []))
                want = merge_shell(texts[it.dest], it.data, known)
                if want is None:
                    report.kept.append(f"~/{it.dest}")
                    continue
            # The copy of what sbx wrote: the merge base of the next update.
            if state.sha.get(bases[it.dest]) != _sha(it.data):
                quiet.append((Item(it.part, bases[it.dest], it.data), it.data))
        elif it.kind == "notes":
            old = texts.get(it.dest, b"").decode("utf-8", "replace")
            want = merge_notes(old, it.data.decode()).encode()
        if state.sha.get(it.dest) != _sha(want):
            writes.append((it, want))
            report.add(it.part)
    if check or not (writes or quiet):
        return report

    for it, want in writes + quiet:
        vm.put(want, it.dest, mode=it.mode, sudo=it.sudo)
    if "mirror" in report.changed:
        vm.run("sudo systemctl restart sbx-mirror")
    if "file server" in report.changed:
        # Written or changed: (re)start it. An unchanged unit that is stopped
        # stays stopped, because the user may have stopped it.
        done = vm.run(f"mkdir -p ~/{SHARE_DIR} && systemctl --user daemon-reload && "
                      "systemctl --user enable -q sbx-files && systemctl --user restart sbx-files", check=False)
        if done.code != 0:
            report.warnings.append("sbx-files did not start; in the sandbox: journalctl --user -u sbx-files")
    return report


def apply_sidecar(sc: Vm, *, check: bool = False) -> bool:
    """The sidecar's scripts from this checkout. True when they changed. A
    change re-applies the sidecar's firewall and restarts its proxy: a Claude
    reply or a git command in progress at that moment can stop."""
    wanted = sidecar_items()
    state = probe(sc, [it.dest for it in wanted])
    changed = [it for it in wanted if state.sha.get(it.dest) != _sha(it.data)]
    if changed and not check:
        for it in changed:
            sc.put(it.data, it.dest, mode=it.mode, sudo=it.sudo)
        sc.run("sudo sbx-sidecar-apply")
    return bool(changed)
