# Rex, the server that the Rex app on the Mac reaches over SSH (sbx rex)
#
# Settings, in a definition's [rex] table:
#   channel  the Rex release channel: stable, preview or snapshot (default stable)
#
# The package comes from Rex's own apt repository, through Rex's install
# script, so a system update updates it. Debian and Ubuntu have an unrelated
# Perl package that is also named rex. The script pins Rex's repository above
# it, and the check below stops the build if the wrong one won.
#
# No Rex server runs here, and none is enabled. Each sandbox starts its own on
# the first connection over SSH, so no two clones of this template share a
# server's identity or its sessions.
: "${SBX_REX_CHANNEL:=stable}"

case "$SBX_REX_CHANNEL" in
  stable|preview|snapshot) ;;
  *) echo "[rex] channel must be stable, preview or snapshot, not '$SBX_REX_CHANNEL'" >&2; exit 1 ;;
esac

step "rex ($SBX_REX_CHANNEL)"
tmp="$(mktemp -d)"
curl -fsSL --retry 5 --retry-delay 5 https://pkgs.superlogical.com/rex/install.sh -o "$tmp/install.sh"
sh "$tmp/install.sh" --channel "$SBX_REX_CHANNEL"
rm -rf "$tmp"
# --autostart=false: a check must not start a server in the template.
if ! rex --autostart=false version 2>/dev/null | head -1 | grep -q '^rex '; then
  echo "$(command -v rex) is not Rex: $(rex version 2>&1 | head -1)" >&2
  exit 1
fi
CHECK_TOOLS+=" rex"
