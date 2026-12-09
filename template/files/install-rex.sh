#!/bin/sh
# Installs Rex, the server that the Rex app on the Mac reaches over SSH. Runs
# as root. The template core runs it (template/provision.sh), and so does sbx
# for a sandbox whose template is older than Rex in the core (`sbx rex`,
# `sbx new --backend rex`): sbxlib/cli.py sends this file over SSH. One
# script, so both install Rex the same way.
#
# The package comes from Rex's own apt repository, through Rex's install
# script, so a system update updates it. Debian and Ubuntu have an unrelated
# Perl package that is also named rex. The script pins Rex's repository above
# it, and the check at the end stops if the wrong one won.
#
# No Rex server runs here, and none is enabled. Each sandbox starts its own on
# the first connection over SSH, so no two clones of a template share a
# server's identity or its sessions.
set -eu
export DEBIAN_FRONTEND=noninteractive
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

# The script runs apt, which can hang on one failed download: each try has a
# time limit, and the whole install is tried again.
try=1
until curl -fsSL --retry 5 --retry-delay 5 https://pkgs.superlogical.com/rex/install.sh -o "$tmp/install.sh" \
      && timeout 20m sh "$tmp/install.sh" --channel stable; do
  if [ "$try" -ge 3 ]; then
    echo "the Rex install failed 3 times" >&2
    exit 1
  fi
  echo "the Rex install failed (try $try of 3)" >&2
  try=$((try + 1))
  sleep 10
done

# --autostart=false: a check must not start a server.
if ! rex --autostart=false version 2>/dev/null | head -1 | grep -q '^rex '; then
  echo "$(command -v rex) is not Rex: $(rex --autostart=false version 2>&1 | head -1)" >&2
  exit 1
fi
