#!/bin/sh
# Installs sheprd-acp, the program that Sheprd (the herdr app on the Mac) runs
# over SSH to show an agent of this sandbox as a chat. Runs as the sandbox
# user. The template core keeps this file in /usr/local/lib/sbx and runs it
# (template/provision.sh). Run it again to update sheprd-acp:
#   sh /usr/local/lib/sbx/install-sheprd-acp.sh
#
# The file comes from the latest release of github.com/sheprd-labs/sheprd. The
# script trusts the vendor's update key, not GitHub or the network. The release
# file holds a manifest of its builds, with their SHA-256, and an Ed25519
# signature of that manifest. Sheprd checks the same signature with the same key
# when it copies sheprd-acp to a host itself. The key below is the one that the
# Sheprd app embeds; the Herdr app before the rename embeds the same key. A file
# that fails a check is not installed, and the script stops.
#
# sheprd-acp goes in ~/.local/bin, beside herdr: Sheprd looks there, and it is
# on the PATH. No chat and no service starts here.
set -eu

REPO=https://github.com/sheprd-labs/sheprd
KEY='-----BEGIN PUBLIC KEY-----
MCowBQYDK2VwAyEAPBcjyJ40Ht9QsVWiyVH2CQpK131WwRBjnFmtSwhDWS8=
-----END PUBLIC KEY-----'

case "$(uname -m)" in
  x86_64 | amd64) target=x86_64-unknown-linux-musl ;;
  aarch64 | arm64) target=aarch64-unknown-linux-musl ;;
  *) echo "sheprd-acp has no build for $(uname -m)" >&2; exit 1 ;;
esac

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# The latest release, from the redirect of its page: the GitHub API has a rate
# limit, and the page has none.
tag="$(curl -fsSLI --retry 5 --retry-delay 5 -o /dev/null -w '%{url_effective}' "$REPO/releases/latest")"
tag="${tag##*/}"
version="${tag#v}"
case "$version" in
  [0-9]*) ;;
  *) echo "no Sheprd release found (the latest release page went to $tag)" >&2; exit 1 ;;
esac

curl -fsSL --retry 5 --retry-delay 5 -o "$tmp/acp.tar.gz" \
  "$REPO/releases/download/$tag/sheprd-acp-$version-linux-musl.tar.gz"
# Only the three files by name: nothing else of the archive is written.
tar -xzf "$tmp/acp.tar.gz" -C "$tmp" host-chat-manifest.json host-chat-manifest.sig "$target/sheprd-acp"

# 1. The vendor's key signed the manifest.
printf '%s\n' "$KEY" > "$tmp/key.pem"
if ! openssl pkeyutl -verify -pubin -inkey "$tmp/key.pem" -rawin \
       -in "$tmp/host-chat-manifest.json" -sigfile "$tmp/host-chat-manifest.sig" >/dev/null 2>&1; then
  echo "the sheprd-acp manifest of $tag has no valid signature from Sheprd's update key" >&2
  exit 1
fi

# 2. The manifest is for this release, and it names the SHA-256 of this build.
want="$(python3 -I - "$tmp/host-chat-manifest.json" "$version" "$target" <<'PY'
import json, sys
path, version, target = sys.argv[1:]
manifest = json.load(open(path))
if manifest.get("version") != version:
    sys.exit(f"the signed manifest is for {manifest.get('version')!r}, not {version}")
for asset in manifest.get("assets", []):
    if asset.get("target") == target:
        print(asset["sha256"])
        break
else:
    sys.exit(f"the signed manifest has no build for {target}")
PY
)"

# 3. The build has that SHA-256.
got="$(sha256sum "$tmp/$target/sheprd-acp" | cut -d ' ' -f 1)"
if [ "$got" != "$want" ]; then
  echo "sheprd-acp of $tag does not match its signed manifest" >&2
  exit 1
fi

install -d "$HOME/.local/bin"
install -m 0755 "$tmp/$target/sheprd-acp" "$HOME/.local/bin/sheprd-acp.new"
mv -f "$HOME/.local/bin/sheprd-acp.new" "$HOME/.local/bin/sheprd-acp"
"$HOME/.local/bin/sheprd-acp" --version >/dev/null
# The program prints no release, so the portal's Upgrades page reads it here.
install -d "$HOME/.local/state/sbx"
printf '%s\n' "$version" > "$HOME/.local/state/sbx/sheprd-acp-version"
echo "sheprd-acp $version installed in ~/.local/bin"
