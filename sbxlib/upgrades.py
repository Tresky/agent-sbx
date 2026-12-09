"""The Upgrades page of the portal: what is older than it has to be.

1. The pins of each template: a component setting with a known source of
   releases (PINS), against the newest release there. Odin's wgpu_version is
   not "the newest": it must be the wgpu-native release that vendor/wgpu of the
   chosen Odin binds to, and the page checks it against that.
2. The tools in each running sandbox (PROBE), against the newest release
   where one is known, and the sandbox's template build against its
   definition.
3. herdr on this Mac, and this sbx checkout against its upstream branch.

The sources are public pages, read with a plain GET, with no account and
nothing of the user's: the redirect of a GitHub repository's latest-release
page (it has no API rate limit), a raw file of an Odin tag, go.dev's list of
releases, and Claude Code's release channel. Upstream caches the answers for
six hours, so a page load makes no request while the cache is fresh.
"""
from __future__ import annotations

import json
import re
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import templates as templates_mod
from .config import REPO_ROOT

CACHE_TTL = 6 * 3600
ERROR_TTL = 10 * 60          # a failed source is asked again sooner
_UA = {"User-Agent": "sbx-upgrades"}


class UpstreamError(RuntimeError):
    pass


# --- the sources ------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None      # the redirect itself is the answer


def _get(url: str, timeout: float = 10) -> bytes:
    req = urllib.request.Request(url, headers=_UA)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read()
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpstreamError(f"{url}: {exc}") from None


def github_latest(repo: str) -> str:
    """The tag of a repository's latest release, from the redirect of its page."""
    url = f"https://github.com/{repo}/releases/latest"
    req = urllib.request.Request(url, method="HEAD", headers=_UA)
    try:
        urllib.request.build_opener(_NoRedirect).open(req, timeout=10)
    except urllib.error.HTTPError as exc:
        where = exc.headers.get("Location", "") if exc.code in (301, 302, 303, 307, 308) else ""
        if "/releases/tag/" in where:
            return where.rsplit("/", 1)[-1]
        raise UpstreamError(f"{url}: HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise UpstreamError(f"{url}: {exc}") from None
    raise UpstreamError(f"{url}: no redirect to a release")


_BINDING = re.compile(r'BINDINGS_VERSION_STRING\s*::\s*"([0-9][0-9.]*)"')


def odin_wgpu_binding(tag: str) -> str:
    """The wgpu-native release that vendor/wgpu of an Odin tag binds to."""
    for name in ("wgpu_native_types.odin", "wgpu_native.odin", "wgpu.odin"):
        try:
            text = _get(f"https://raw.githubusercontent.com/odin-lang/Odin/{tag}/vendor/wgpu/{name}").decode()
        except UpstreamError:
            continue
        if m := _BINDING.search(text):
            return "v" + m.group(1)
    raise UpstreamError(f"Odin {tag}: no BINDINGS_VERSION_STRING in vendor/wgpu")


def go_latest() -> str:
    try:
        return json.loads(_get("https://go.dev/dl/?mode=json"))[0]["version"].removeprefix("go")
    except (ValueError, LookupError, TypeError) as exc:
        raise UpstreamError(f"go.dev: {exc}") from None


def claude_latest() -> str:
    """The release that Claude Code's native installer gets, as its install.sh reads it."""
    text = _get("https://downloads.claude.ai/claude-code-releases/latest").decode().strip()
    if not re.fullmatch(r"\d+\.\d+\.\d+\S*", text):
        raise UpstreamError(f"downloads.claude.ai: not a version: {text[:40]!r}")
    return text


def fetch(key: str) -> str:
    """One source, by its cache key."""
    kind, _, arg = key.partition(":")
    if kind == "claude":
        return claude_latest()
    if kind == "github":
        return github_latest(arg)
    if kind == "odin-wgpu":
        return odin_wgpu_binding(arg)
    if kind == "go":
        return go_latest()
    raise UpstreamError(f"no source {key!r}")


class Upstream:
    """The answers of the sources, cached in a JSON file."""

    def __init__(self, path: Path, fetcher=None, now=time.time, refresh: bool = False):
        self.path, self.fetcher, self.now = path, fetcher or fetch, now
        try:
            self.cache = {} if refresh else json.loads(path.read_text())
        except (OSError, ValueError):
            self.cache = {}
        self.checked_at: float | None = None

    def get(self, key: str) -> tuple[str | None, str | None]:
        """(the value, the error)."""
        hit = self.cache.get(key)
        if hit and self.now() - hit.get("at", 0) < (ERROR_TTL if hit.get("error") else CACHE_TTL):
            self._seen(hit["at"])
            return hit.get("value"), hit.get("error")
        try:
            value, error = self.fetcher(key), None
        except UpstreamError as exc:
            value, error = None, str(exc)
        self.cache[key] = {"at": self.now(), "value": value, "error": error}
        self._seen(self.cache[key]["at"])
        return value, error

    def _seen(self, at: float) -> None:
        self.checked_at = at if self.checked_at is None else min(self.checked_at, at)

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.path.write_text(json.dumps(self.cache, indent=1, sort_keys=True))
        except OSError:
            pass    # a cache that cannot be written only costs a request


# --- versions ---------------------------------------------------------------------

_PRE = re.compile(r"[-+.~]?(alpha|beta|rc|pre)", re.I)


def _norm(v: str) -> str:
    return v.strip().removeprefix("v").removeprefix("go")


def compare(have: str, latest: str) -> str:
    """'current', 'older' or 'newer': `have` against `latest`. A pre-release
    is older than the release with the same numbers."""
    a, b = _norm(have), _norm(latest)
    if a == b:
        return "current"
    core_a, core_b = _PRE.split(a)[0], _PRE.split(b)[0]
    nums_a = [int(x) for x in re.findall(r"\d+", core_a)]
    nums_b = [int(x) for x in re.findall(r"\d+", core_b)]
    if nums_a != nums_b:
        return "older" if nums_a < nums_b else "newer"
    pre_a, pre_b = bool(_PRE.search(a)), bool(_PRE.search(b))
    if pre_a != pre_b:
        return "older" if pre_a else "newer"
    # The same numbers: a suffix decides, as dev-2026-11a (a hotfix) follows dev-2026-11.
    return "older" if a < b else "newer"


# --- 1. the pins of each template -----------------------------------------------------

# (component, setting) -> the cache key of its newest release. Odin's
# wgpu_version is checked against its Odin instead (pins()).
PINS = {
    ("odin", "version"): "github:odin-lang/Odin",
    ("odin", "premake_version"): "github:premake/premake-core",
    ("go", "version"): "go",
}
WGPU = ("odin", "wgpu_version")

_DEFAULT = re.compile(r'^: "\$\{SBX_([A-Z0-9_]+):=([^}]*)\}"', re.M)


def component_defaults(root: Path | None = None) -> dict[str, dict[str, str]]:
    """{component: {setting: default}}, from the `: "${SBX_X:=v}"` lines."""
    root = root or REPO_ROOT
    out: dict[str, dict[str, str]] = {}
    base = root / "template" / "components"
    for path in sorted([*base.glob("*.sh"), *base.glob("local/*.sh")]):
        comp = path.stem
        prefix = comp.upper().replace("-", "_") + "_"
        for var, value in _DEFAULT.findall(path.read_text()):
            if var.startswith(prefix):
                out.setdefault(comp, {})[var[len(prefix):].lower()] = value
    return out


def _setting(defn, env: dict, defaults: dict, comp: str, key: str) -> tuple[str | None, str]:
    var = f"SBX_{comp.upper().replace('-', '_')}_{key.upper()}"
    if var in env and env[var]:
        return env[var].split()[0], "definition"
    value = defaults.get(comp, {}).get(key)
    return value, "component default"


def _definition_file(defn) -> str:
    return f"templates/{'local/' if defn.local else ''}{defn.name}.toml"


def pins(defs: dict, upstream: Upstream, root: Path | None = None) -> list[dict]:
    """One row for each pin of each definition that has its component."""
    defaults = component_defaults(root)
    rows = []
    for name in sorted(defs):
        defn = defs[name]
        try:
            env = templates_mod.build_env(defn, root)
        except (templates_mod.TemplateError, OSError):
            env = {}
        for (comp, key), source in [*PINS.items(), (WGPU, None)]:
            if comp not in defn.components:
                continue
            value, origin = _setting(defn, env, defaults, comp, key)
            if value is None:
                continue
            row = {"template": name, "component": comp, "setting": key, "value": value, "origin": origin,
                   "file": _definition_file(defn), "latest": None, "status": "unknown", "error": None,
                   "advice": None}
            if (comp, key) == WGPU:
                odin, _ = _setting(defn, env, defaults, "odin", "version")
                want, err = upstream.get(f"odin-wgpu:{odin}")
                row.update(latest=want, error=err, needs=f"Odin {odin}")
                if want:
                    row["status"] = "current" if _norm(want) == _norm(value) else "mismatch"
                    if row["status"] == "mismatch":
                        row["advice"] = f'[odin]\nwgpu_version = "{want}"'
            else:
                latest, err = upstream.get(source)
                row.update(latest=latest, error=err)
                if latest:
                    row["status"] = compare(value, latest)
                    if row["status"] == "older":
                        row["advice"] = _advice(comp, key, latest, upstream)
            rows.append(row)
    return rows


def _advice(comp: str, key: str, latest: str, upstream: Upstream) -> str:
    value = latest.removeprefix("v") if (comp, key) == ("odin", "premake_version") else latest
    lines = [f"[{comp}]", f'{key} = "{value}"']
    if (comp, key) == ("odin", "version"):
        wgpu, _ = upstream.get(f"odin-wgpu:{latest}")
        if wgpu:
            lines.append(f'wgpu_version = "{wgpu}"')
    return "\n".join(lines)


# --- 2. the tools in a sandbox ----------------------------------------------------------

# One SSH call per sandbox. Each tool prints one line, or nothing when it is
# not there. sheprd-acp prints no release, so its install script records it.
PROBE = r"""
s() { printf '\n==sbx:%s\n' "$1"; }
s template; cat /etc/sbx/template 2>/dev/null
s claude; claude --version 2>/dev/null | head -n 1
s herdr; herdr --version 2>/dev/null | head -n 1
s rex; rex --autostart=false version 2>/dev/null | head -n 1
s sheprd-acp; if [ -x ~/.local/bin/sheprd-acp ]; then cat ~/.local/state/sbx/sheprd-acp-version 2>/dev/null || echo installed; fi
s odin; /opt/odin/odin version 2>/dev/null | head -n 1
s go; go version 2>/dev/null | head -n 1
"""

# tool -> (how to read its version from its line, the cache key of its newest release)
TOOLS = {
    "claude": (r"^(\d+\.\d+\.\d+)", "claude"),
    "herdr": (r"(\d+\.\d+\.\d+)", "github:herdrdev/herdr"),
    "rex": (r"(\d+\.\d+\.\d+)", None),
    "sheprd-acp": (r"^(\d{8}\.\d+|installed)$", "github:sheprd-labs/sheprd"),
    "odin": (r"(dev-\d{4}-\d{2}[a-z]?)", "github:odin-lang/Odin"),
    "go": (r"go(\d+\.\d+(?:\.\d+)?)", "go"),
}


def sections(text: str) -> dict[str, str]:
    out, key = {}, None
    for line in text.splitlines():
        if line.startswith("==sbx:"):
            key = line[6:].strip()
            out[key] = ""
        elif key is not None:
            out[key] += line + "\n"
    return {k: v.strip() for k, v in out.items()}


def _env_lines(text: str) -> dict[str, str]:
    out = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep:
            out[k.strip()] = v.strip().strip('"')
    return out


def sandbox_tools(text: str, upstream: Upstream) -> tuple[dict, list[dict]]:
    """(the template facts, one row per tool) from the PROBE output."""
    got = sections(text)
    facts = _env_lines(got.get("template", ""))
    rows = []
    for tool, (pattern, source) in TOOLS.items():
        line = got.get(tool, "")
        m = re.search(pattern, line, re.M)
        version = m.group(1) if m else None
        row = {"tool": tool, "version": version, "latest": None, "status": "absent" if not line else "unknown",
               "error": None}
        if version and source:
            latest, err = upstream.get(source)
            latest = latest.removeprefix("v") if latest else latest
            row.update(latest=latest, error=err)
            if latest and version != "installed":
                row["status"] = compare(version, latest)
        elif version:
            row["status"] = "installed"
        rows.append(row)
    return facts, rows


def fingerprints(defs: dict) -> dict[str, str | None]:
    out = {}
    for name, defn in defs.items():
        try:
            out[name] = templates_mod.fingerprint(defn)
        except (templates_mod.TemplateError, OSError):
            out[name] = None
    return out


def build_state(facts: dict, fps: dict[str, str | None]) -> str:
    """Whether a sandbox comes from a build of its definition as it is now."""
    have, name = facts.get("SBX_TEMPLATE_HASH"), facts.get("SBX_TEMPLATE_NAME")
    if not have or not name:
        return "unknown"
    if name not in fps:
        return "no definition"
    if fps[name] is None:
        return "unknown"
    return "current" if fps[name] == have else "older build"
