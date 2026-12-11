#!/usr/bin/env bash
# Runs ONCE, as root, inside the template VM on its first boot. cloud-init
# unpacks the payload to /opt/sbx/payload and starts this script. On success
# the VM seals itself and powers off; host/30-template-build.sh then converts
# it to a template. On failure the VM STAYS UP so the log can be read.
#
# Everything slow lives here so that a clone is ready in about a minute. A
# project recipe does only what is specific to one project.
# -E matters: without it a function does not inherit the ERR trap, and every
# tool step runs through as_user. The first real build died inside as_user
# with no PROVISION FAILED line and no marker, and the host waited two hours.
set -Eeuo pipefail

PAYLOAD=/opt/sbx/payload
FILES="$PAYLOAD/template/files"
# shellcheck disable=SC1091
source "$PAYLOAD/build.conf"
U="$SBX_VM_USER"

mkdir -p /var/lib/sbx
exec > >(tee -a /var/log/sbx-provision.log) 2>&1
trap 'echo "PROVISION FAILED at line $LINENO: $BASH_COMMAND"; touch /var/lib/sbx/provision.failed' ERR
# An exit that the ERR trap did not see (a signal, an explicit exit) still
# leaves the marker, so the host script never waits for a build that is gone.
# shellcheck disable=SC2154  # code is assigned inside the trap itself
trap 'code=$?; [[ $code -eq 0 || -e /var/lib/sbx/provision.ok || -e /var/lib/sbx/provision.failed ]] \
      || { echo "PROVISION FAILED (exit $code)"; touch /var/lib/sbx/provision.failed; }' EXIT

# A BARE template (bare = true in the definition) gets the base packages, the
# user and its components, and none of the core. The sidecar template is bare.
BARE="${SBX_TEMPLATE_BARE:-0}"
# The tools that the final check requires. A component adds its own.
CHECK_TOOLS="node claude herdr rex sheprd-acp agent-browser aws"
[[ "$BARE" == 1 ]] && CHECK_TOOLS=""

step() { printf '\n\033[1m=== %s ===\033[0m\n' "$*"; }
as_user() { sudo -u "$U" -H zsh -c "$1"; }

export DEBIAN_FRONTEND=noninteractive

# apt can loop forever after one failed download ("Tried to start delayed item
# ... but failed") while the network and the mirror are fine; a fresh run gets
# through. So each run has a time limit and is retried. The components are
# sourced, so their apt-get calls go through this too.
cat > /etc/apt/apt.conf.d/80-sbx-retries <<'EOF'
Acquire::Retries "3";
EOF
apt-get() {
  local try
  for try in 1 2 3; do
    timeout 30m apt-get "$@" && return 0
    echo "apt-get $* failed or hung (try $try of 3)" >&2
    dpkg --configure -a || true
    sleep 10
  done
  return 1
}

# An installer script (mise, claude, herdr, nvm, ...) downloads its binary with
# its own curl, which our --retry does not cover: one "Connection reset by
# peer" stops the build, and a stalled download hangs it with no output. The
# installers can run again, so each try has a time limit and the whole command
# is tried again. 3 tries of 10 minutes end before the host's 45-minute stall
# limit. npm and nvm fetch from the network too: one ETIMEDOUT from the npm
# registry stopped a build, so they go through this as well.
as_user_retry() {
  local try
  for try in 1 2 3; do
    timeout 10m sudo -u "$U" -H zsh -c "$1" && return 0
    echo "failed or hung (try $try of 3): $1" >&2
    sleep 10
  done
  return 1
}

if [[ "$BARE" == 1 ]]; then
  step "template ${SBX_TEMPLATE_NAME:-?}: bare, then ${SBX_COMPONENTS:-no components}"
else
  step "template ${SBX_TEMPLATE_NAME:-?}: the core, then ${SBX_COMPONENTS:-no components}"
fi

step "base packages"
# The CORE: what every template has, whatever its components. Language
# toolchains and the libraries of one kind of app are components.
apt-get update -q
if [[ "$BARE" == 1 ]]; then
  # As little as a sidecar needs; its component adds the rest.
  apt-get install -y -q --no-install-recommends qemu-guest-agent ca-certificates curl python3
else
  apt-get install -y -q --no-install-recommends \
    qemu-guest-agent ca-certificates curl wget gnupg unzip zip git git-lfs make pkg-config \
    build-essential clang lld g++ python3 python3-venv \
    zsh tmux htop jq ripgrep fd-find fzf direnv rsync openssh-client less groff-base \
    libssl-dev zlib1g-dev libffi-dev \
    fonts-liberation fonts-dejavu fonts-noto-color-emoji
fi
if [[ -n "${SBX_APT_PACKAGES:-}" ]]; then
  # shellcheck disable=SC2086  # a space-separated list
  apt-get install -y -q --no-install-recommends $SBX_APT_PACKAGES
fi
systemctl enable --now qemu-guest-agent || true
[[ "$BARE" == 1 ]] || ln -sf "$(command -v fdfind)" /usr/local/bin/fd

step "system settings"
cat > /etc/sysctl.d/90-sbx.conf <<'EOF'
fs.inotify.max_user_watches = 524288
fs.inotify.max_user_instances = 1024
EOF
# Ubuntu restricts unprivileged user namespaces through AppArmor, which
# is what the Chromium sandbox is built on: without this every headless browser
# dies with "No usable sandbox". Debian has no such switch.
if [[ -e /proc/sys/kernel/apparmor_restrict_unprivileged_userns ]]; then
  echo "kernel.apparmor_restrict_unprivileged_userns = 0" >> /etc/sysctl.d/90-sbx.conf
fi
sysctl -q --system || true

# A clone must be usable the moment it boots. The apt timers take the dpkg lock
# for minutes on a first boot; the template is rebuilt to pick up updates.
systemctl disable --now apt-daily.timer apt-daily-upgrade.timer unattended-upgrades.service 2>/dev/null || true

if [[ "$BARE" != 1 ]]; then
  # Host allow lists. Rails and Vite refuse a Host header they do not know, and
  # every request through the mirror carries the sandbox name. Set once here,
  # so no project needs a change.
  cat >> /etc/environment <<EOF
RAILS_DEVELOPMENT_HOSTS=.$SBX_DOMAIN
__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS=.$SBX_DOMAIN
EOF
  # A sandbox has no metadata service, and the sidecar's firewall drops its
  # address. With no key or no region, each `aws` call would wait 2 to 4 seconds.
  echo "AWS_EC2_METADATA_DISABLED=true" >> /etc/environment
  ssh-keyscan -t ed25519,rsa github.com gitlab.com >> /etc/ssh/ssh_known_hosts 2>/dev/null || true
fi

step "user $U"
# A bare template has no zsh: its user is there for `sbx ssh --sidecar` only.
if [[ "$BARE" == 1 ]]; then USER_SHELL=/bin/bash; else USER_SHELL=/usr/bin/zsh; fi
id "$U" >/dev/null 2>&1 || useradd -m -s "$USER_SHELL" -G sudo "$U"
echo "$U ALL=(ALL) NOPASSWD:ALL" > "/etc/sudoers.d/90-$U"
chmod 0440 "/etc/sudoers.d/90-$U"
if [[ "$BARE" != 1 ]]; then
  install -o "$U" -g "$U" -m 0644 "$FILES/zshenv" "/home/$U/.zshenv"
  install -o "$U" -g "$U" -m 0644 "$FILES/zshrc"  "/home/$U/.zshrc"
fi
# Every level is named: `install -d` gives the owner to the directories it is
# told about and makes a missing parent as root. A root-owned ~/.local made
# the Claude Code installer fail with EACCES on mkdir ~/.local/share.
install -d -o "$U" -g "$U" "/home/$U/code" \
  "/home/$U/.local" "/home/$U/.local/bin" "/home/$U/.local/share" "/home/$U/.local/state"
# herdr and an agent run for hours with no login session attached.
loginctl enable-linger "$U" || true

if [[ "$BARE" == 1 ]]; then
  install -d -m 0755 /etc/sbx /usr/local/lib/sbx
else

step "docker"
install -m 0755 -d /etc/apt/keyrings
# Docker keeps one repository per distribution: ubuntu or debian, by the image.
OS_ID="$(. /etc/os-release && echo "$ID")"
OS_CODENAME="$(. /etc/os-release && echo "$VERSION_CODENAME")"
curl -fsSL --retry 5 --retry-delay 5 "https://download.docker.com/linux/$OS_ID/gpg" -o /etc/apt/keyrings/docker.asc
echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/$OS_ID $OS_CODENAME stable" \
  > /etc/apt/sources.list.d/docker.list

step "caddy and gh repositories"
curl -1sLf --retry 5 --retry-delay 5 https://dl.cloudsmith.io/public/caddy/stable/gpg.key | gpg --dearmor -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
curl -1sLf --retry 5 --retry-delay 5 https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt > /etc/apt/sources.list.d/caddy-stable.list
curl -fsSL --retry 5 --retry-delay 5 https://cli.github.com/packages/githubcli-archive-keyring.gpg -o /usr/share/keyrings/githubcli-archive-keyring.gpg
echo "deb [arch=amd64 signed-by=/usr/share/keyrings/githubcli-archive-keyring.gpg] https://cli.github.com/packages stable main" \
  > /etc/apt/sources.list.d/github-cli.list

apt-get update -q
apt-get install -y -q docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin caddy gh
usermod -aG docker "$U"

step "docker images: ${SBX_DOCKER_IMAGES:-none}"
# The images that the projects' compose files name. A pull in the template
# saves the same pull in every sandbox. A failure here is a warning: an
# image may be private or renamed, and the recipe pulls again anyway.
systemctl start docker
for img in ${SBX_DOCKER_IMAGES:-}; do
  docker pull -q "$img" || echo "WARNING: could not pull $img"
done

step "sbx-mirror"
install -d /usr/local/lib/sbx /etc/sbx
# The certificate arrives per VM from the CLI. Caddy reads the key through its
# group; sbx-mirror only tests that the files exist.
install -d -m 0755 /etc/sbx/tls
install -m 0644 "$FILES/sbx_mirror.py" /usr/local/lib/sbx/sbx_mirror.py
install -m 0644 "$FILES/bash_env"      /usr/local/lib/sbx/bash_env
install -m 0755 "$FILES/dhcp-renew.sh"  /usr/local/lib/sbx/dhcp-renew.sh
install -m 0755 "$FILES/sbx-recipe-run" /usr/local/bin/sbx-recipe-run
install -m 0644 "$FILES/Caddyfile" /etc/caddy/Caddyfile
install -m 0644 "$FILES/sbx-mirror.service" /etc/systemd/system/sbx-mirror.service
install -m 0644 "$FILES/sbx-dhcp-hostname.service" /etc/systemd/system/sbx-dhcp-hostname.service
systemctl daemon-reload
systemctl enable caddy sbx-mirror sbx-dhcp-hostname

SBX_NODE_VERSIONS="${SBX_NODE_VERSIONS:-lts/*}"
step "node (nvm): $SBX_NODE_VERSIONS"
as_user_retry 'curl -fsSL --retry 5 --retry-delay 5 https://raw.githubusercontent.com/nvm-sh/nvm/v0.40.3/install.sh | PROFILE=/dev/null bash'
first=1
for v in $SBX_NODE_VERSIONS; do
  as_user_retry "nvm install '$v'"
  if [[ $first -eq 1 ]]; then as_user "nvm alias default '$v'"; first=0; fi
done
as_user_retry 'npm install -g yarn pnpm'

step "headless browser"
# The system libraries come from Playwright's own list, which tracks what the
# bundled Chromium links. It calls sudo itself.
as_user_retry 'npx -y playwright@latest install-deps chromium'
as_user_retry 'npm install -g agent-browser && agent-browser install'

step "claude code and herdr"
as_user_retry 'curl -fsSL --retry 5 --retry-delay 5 https://claude.ai/install.sh | bash'
# `herdr --remote <ssh-alias>` on the Mac prefers a herdr already on the
# remote PATH and starts the server side itself; no service is needed.
as_user_retry 'curl -fsSL --retry 5 --retry-delay 5 https://herdr.dev/install.sh | sh'
# Auto Title, a herdr plugin, names each tab and pane after what runs in it,
# such as the topic of a Claude session. Sheprd's sidebar shows those names;
# without the plugin, a sandbox's agents show only "1", "2". The tag pins the
# release, and the plugin's own script checks the binary against that
# release's SHA256SUMS. The install needs no herdr server, and a second run
# replaces the first. The herdr server starts the plugin.
as_user_retry 'herdr plugin install kryptamine/herdr-auto-title --ref v0.26.1 --yes'

step "rex"
# The server side of the Rex app, as herdr's is of herdr. The script is shared
# with `sbx rex`, which installs Rex in a sandbox from an older template.
sh "$FILES/install-rex.sh"

step "sheprd-acp"
# The chat program of Sheprd, the herdr app: Sheprd runs it over SSH to show an
# agent here as a chat. The script checks the release against Sheprd's signed
# manifest. It stays in the template, so a sandbox can run it again to update.
install -m 0755 "$FILES/install-sheprd-acp.sh" /usr/local/lib/sbx/install-sheprd-acp.sh
as_user_retry 'sh /usr/local/lib/sbx/install-sheprd-acp.sh'

step "aws cli"
# The zip from AWS: the packages of the distributions are older. --update lets a
# retry finish a partial install. `aws help` needs the core's groff-base and less.
as_user_retry 'd="$(mktemp -d)" && curl -fsSL --retry 5 --retry-delay 5 "https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip" -o "$d/aws.zip" && unzip -q "$d/aws.zip" -d "$d" && sudo "$d/aws/install" --update && rm -rf "$d"'
as_user 'aws --version'

step "oh-my-zsh"
# A plain clone: the official installer replaces ~/.zshrc and changes the login
# shell, and the core sets both. ~/.zshrc loads it, and a rebuild updates it. A
# stopped clone leaves a partial directory, so each try starts clean.
as_user_retry 'rm -rf ~/.oh-my-zsh && git clone -q --depth 1 https://github.com/ohmyzsh/ohmyzsh.git ~/.oh-my-zsh'

fi  # the core

# The components, in the order of the definition. A local component (not in
# git) wins over a shared one of the same name.
for comp in ${SBX_COMPONENTS:-}; do
  file="$PAYLOAD/template/components/local/$comp.sh"
  [[ -f "$file" ]] || file="$PAYLOAD/template/components/$comp.sh"
  [[ -f "$file" ]] || { echo "PROVISION FAILED: no component $comp"; false; }
  # shellcheck disable=SC1090
  source "$file"
done

# What this template is, for a person or a tool inside a sandbox.
printf 'SBX_TEMPLATE_NAME=%s\nSBX_TEMPLATE_HASH=%s\nSBX_COMPONENTS="%s"\n' \
  "${SBX_TEMPLATE_NAME:-}" "${SBX_TEMPLATE_HASH:-}" "${SBX_COMPONENTS:-}" > /etc/sbx/template

step "checks"
[[ "$BARE" == 1 ]] || { docker --version; caddy version; }
# ~/.zshrc skips a missing oh-my-zsh, so only this check sees a bad install.
[[ "$BARE" == 1 ]] || as_user 'zsh -ic "whence omz >/dev/null"'
# A plugin is not a command, so CHECK_TOOLS does not see it.
[[ "$BARE" == 1 ]] || as_user 'herdr plugin list | grep -F "herdr.auto-title"'
for tool in $CHECK_TOOLS; do
  as_user "command -v $tool >/dev/null && echo \"$tool: \$(command -v $tool)\""
done
# The check that matters: a NON-interactive ssh-style command, with no tty and
# no rc files but ~/.zshenv, still finds the tools.
if [[ -n "$CHECK_TOOLS" ]]; then
  # shellcheck disable=SC2086
  sudo -u "$U" -H env -i HOME="/home/$U" USER="$U" SHELL=/usr/bin/zsh /usr/bin/zsh -c "command -v $CHECK_TOOLS >/dev/null"
fi

step "seal"
# Not under /run: that file system is mounted noexec, and systemd then refuses
# the script with "Permission denied". The seal runs detached from this
# script, because it deletes cloud-init's state while cloud-init still owns
# this process. The ok marker comes AFTER the schedule, so a refused schedule
# leaves only the failed marker.
install -m 0755 "$PAYLOAD/template/seal.sh" /usr/local/lib/sbx/seal.sh
systemd-run --unit=sbx-seal --on-active=15s /usr/local/lib/sbx/seal.sh
touch /var/lib/sbx/provision.ok
echo "provision complete; the VM seals itself and powers off"
