"""The files in a sandbox's ~/share, for the portal's Shared files page.

sbx-share puts a file in ~/share, and sbx-files serves the folder on port
FILES_PORT, with https from the port mirror (template/files/files.Caddyfile).
This module reads the folder over SSH, with one call for each sandbox, and
makes the address of each entry.

An agent can change what its sandbox prints. So the portal checks each value
that PROBE returns, makes each address itself, and refuses a name that
sbx-files would not serve.
"""
from __future__ import annotations

import json
import re
import shlex
import urllib.parse

from .runtime import FILES_PORT, SHARE_DIR

MAX_ENTRIES = 500          # the page lists this many, and says how many more there are
MAX_TEXT = 256 * 1024      # a text preview shows this much of a file

# python3 reads this program on stdin (`python3 -`), in the sandbox, as its user.
PROBE = r'''
import json, os, stat, subprocess
root = os.path.expanduser("~/%(dir)s")
out = {"exists": os.path.isdir(root), "entries": [], "total": 0}
if out["exists"]:
    names = sorted(n for n in os.listdir(root) if not n.startswith("."))
    out["total"] = len(names)
    for n in names[:%(max)d]:
        p = os.path.join(root, n)
        link = os.readlink(p) if os.path.islink(p) else None
        try:
            st, broken = os.stat(p), False
        except OSError:
            st, broken = os.lstat(p), True
        out["entries"].append({"name": n, "dir": stat.S_ISDIR(st.st_mode), "size": st.st_size,
                               "mtime": int(st.st_mtime), "link": link, "broken": broken})
try:
    out["server"] = subprocess.run(["systemctl", "--user", "is-active", "sbx-files"],
                                   capture_output=True, text=True, timeout=5).stdout.strip()
except Exception:
    out["server"] = ""
print(json.dumps(out))
''' % {"dir": SHARE_DIR, "max": MAX_ENTRIES}

# What the page can show of each kind. An image shows in an <img>, and a
# page, a folder or a medium in a sandboxed frame. A text comes over SSH, and
# shows as text. A PDF opens in a tab of its own: a browser shows none in a
# sandboxed frame.
_KINDS = {
    "image": "png jpg jpeg gif webp avif bmp ico svg",
    "page": "html htm",
    "pdf": "pdf",
    "video": "mp4 webm mov m4v ogv",
    "audio": "mp3 wav ogg oga m4a flac",
    "text": "txt md markdown log csv tsv json jsonl ndjson yaml yml toml xml ini cfg conf sh bash zsh py rb js mjs "
            "ts tsx jsx go rs c h cc cpp hpp java kt swift sql diff patch css scss odin lua zig",
}
_BY_EXT = {ext: kind for kind, exts in _KINDS.items() for ext in exts.split()}
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
_STATE = re.compile(r"[a-z-]{0,32}")


class ShareError(Exception):
    pass


def check_name(name) -> str:
    """A name in ~/share that sbx-files serves: one path part, no dotfile."""
    if (not isinstance(name, str) or not name or len(name) > 255 or name.startswith(".")
            or "/" in name or _CONTROL.search(name)):
        raise ShareError(f"{name!r} is not a name in ~/{SHARE_DIR}")
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise ShareError(f"{name!r} is not a name in ~/{SHARE_DIR}") from None
    return name


def kind_of(name: str, is_dir: bool) -> str:
    if is_dir:
        return "folder"
    _, dot, ext = name.rpartition(".")
    return _BY_EXT.get(ext.lower(), "other") if dot else "other"


def base_url(url_of) -> str:
    """The address of the listing. `url_of` is the portal's (port, wildcard) -> URL."""
    return url_of(FILES_PORT, False) + "/"


def url_for(base: str, name: str, is_dir: bool) -> str:
    return base + urllib.parse.quote(name, safe="") + ("/" if is_dir else "")


def _count(value) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def parse(text: str, base: str) -> dict:
    """PROBE's output, checked: each entry with its address and its kind."""
    lines = (text or "").strip().splitlines()
    try:
        raw = json.loads(lines[-1]) if lines else None
    except ValueError:
        raw = None
    if not isinstance(raw, dict):
        raise ShareError("the sandbox gave no listing of ~/share")
    entries = []
    items = raw.get("entries")
    for e in (items if isinstance(items, list) else [])[:MAX_ENTRIES]:
        if not isinstance(e, dict):
            continue
        try:
            name = check_name(e.get("name"))
        except ShareError:
            continue
        is_dir = e.get("dir") is True
        link = e.get("link")
        entries.append({"name": name, "url": url_for(base, name, is_dir), "kind": kind_of(name, is_dir),
                        "size": None if is_dir else _count(e.get("size")), "mtime": _count(e.get("mtime")),
                        "link": _CONTROL.sub("?", link)[:300] if isinstance(link, str) else None,
                        "broken": e.get("broken") is True})
    server = raw.get("server")
    return {"exists": raw.get("exists") is True, "entries": entries,
            "total": max(_count(raw.get("total")) or 0, len(entries)),
            "server": server if isinstance(server, str) and _STATE.fullmatch(server) else "unknown"}


def text_command(name: str) -> str:
    """The shell command that prints the start of a file, for a text preview."""
    return f"head -c {MAX_TEXT + 1} -- ~/{SHARE_DIR}/{shlex.quote(check_name(name))}"


def text_reply(out: str) -> dict:
    if "\x00" in out:
        raise ShareError("this file is not text")
    # `head -c` counts bytes, so the cut is in bytes too.
    data = out.encode("utf-8", "replace")
    return {"text": data[:MAX_TEXT].decode("utf-8", "replace"), "truncated": len(data) > MAX_TEXT}
