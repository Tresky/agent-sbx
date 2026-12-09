# This machine is an sbx sandbox

sbx wrote this section, and `sbx update` writes it again. Do not edit the text
between the sbx markers, because an update replaces it. Put your own notes
outside the markers.

## The facts

- This VM is `{{hostname}}`, an `{{profile}}` sandbox. Its name on the user's
  network is `{{fqdn}}`.
- The user made it with `sbx` on their own Mac. It is a throwaway Proxmox VM.
  The `sbx` command runs on the Mac, not here. To get an `sbx` command done,
  ask the user to run it.
- The user is `dev`, with sudo and no password.
- `/etc/sbx/sandbox.env` holds these facts for a script. `/etc/sbx/template`
  names the template and its components.

## Show a file to the user

The user cannot see the files of this VM. To show one (an HTML page, an image,
a PDF, a report, a build output):

1. Run `sbx-share <file>...`. It links each file into `~/share` and prints its
   URL.
2. Give the user the URL. They open it in the browser on their Mac.

- The `sbx-files` service serves `~/share` at `{{files_url}}`, with a listing
  of the folder.
- A link keeps the URL current. After an edit, the user reloads the page.
- `sbx-share --copy <file>` keeps a snapshot instead. `sbx-share --list` and
  `sbx-share --rm <name>` manage the folder. `sbx-share --help` shows the rest.
- Only the user's own devices reach this address, through their tailnet. The
  public internet cannot reach it.
- `sbx-files` hides dotfiles. Do not share a file that holds a secret.
- The Artifact tool needs a claude.ai login. Claude Code here usually signs
  in with a token instead, and then the tool fails. Use `sbx-share` instead.
  Do not unset the token variables, and do not run `/login`.

## Servers and ports

- Start a dev server on `127.0.0.1:<port>`, its default. The user reaches it at
  `{{scheme}}://{{fqdn}}:<port>`. Tell the user that URL.
- The `sbx-mirror` service does this for each HTTP server on loopback, within
  two seconds. It adds TLS with a certificate that the Mac trusts, and it
  forwards a server that is not HTTP (a database) as raw TCP.
- Do not bind a server to `0.0.0.0`. Such a server is reachable, but it gets
  no TLS. Docker publishes ports that way.
- The mirror covers ports 1024 to 32767. It skips 2019 (the admin API of the
  system Caddy), 9222 and 9229. Port {{files_port}} is `sbx-files`.
- Rails and Vite accept the name `{{fqdn}}` as a `Host` header with no change.
  Another framework can need the name in its list of allowed hosts.
- Do not change `/etc/caddy/Caddyfile` or the system Caddy: `sbx-mirror` owns
  them. To send one path of a mirrored port to another local server, write a
  route in `/etc/sbx/mirror.d/<name>.toml`:

  ```toml
  [[route]]
  port = 3000                      # the mirrored port
  path = "/vite-dev/*"             # a Caddy path matcher
  to   = "http://127.0.0.1:3036"   # the local server
  ```

- If the user cannot open a port, check that the server listens
  (`ss -ltnp`), then read `journalctl -u sbx-mirror`.
<!-- if:ask -->
- The sidecar opens a port only after the user approves it. Tell the user the
  port, and ask them to approve it on their Mac.
<!-- end -->
<!-- if:ask-proxy -->
- First, ask the sidecar for the port. The user then sees the request:

  ```
  curl -H "Authorization: Bearer $ANTHROPIC_AUTH_TOKEN" -d '{"port": 3000}' http://{{sidecar}}:8081/expose
  ```
<!-- end -->
<!-- if:sidecar -->

## The network and the credentials

- This is an agent sandbox. It reaches the internet through its sidecar, a
  small VM that the user trusts. It cannot reach the user's LAN, their
  tailnet, other sandboxes or the Proxmox host. A connection to a private
  address fails. This is on purpose. Do not try to get around it.
- The sidecar holds the real tokens. This VM holds placeholders only.
<!-- end -->
<!-- if:proxy -->
- Claude Code: `~/.config/sbx/claude.env` sets `ANTHROPIC_BASE_URL` and
  `ANTHROPIC_AUTH_TOKEN`. They point at the sidecar, which adds the user's
  token. Do not change them.
<!-- end -->
<!-- if:sidecar -->
- git: `git clone`, `fetch` and `push` go through the sidecar, which adds the
  token for the host, with HTTPS or SSH remote URLs. A host with no token
  gives public repositories only. `gh` and other API calls get no token.
- For another token, another repository, or a public preview of a port, ask
  the user. They run `sbx git-token`, `sbx repo clone` or `sbx publish` on
  their Mac.
<!-- end -->
<!-- if:personal -->

## The network and the credentials

- This is a personal sandbox. It reaches the internet and the user's LAN. It
  does not reach the tailnet.
- Claude Code signs in with the token in `~/.config/sbx/claude.env`. Do not
  change it.
- git over SSH uses the user's SSH agent, which `sbx ssh` forwards to a
  personal sandbox. A session that `sbx ssh` did not start (Remote Control, a
  resumed session) has no agent. A git token, if the user gave one, is in
  this VM.
<!-- end -->

## The life of this VM

- The user can take a snapshot (`sbx snap`) and return to it
  (`sbx rollback`). A rollback loses everything after the snapshot. Before a
  risky change to the system, suggest a snapshot to the user.
<!-- if:agent -->
- An agent sandbox has a `clean` snapshot from the end of its setup.
<!-- end -->
- The user can give this VM an expiry. `sbx gc` on the Mac destroys an
  expired sandbox, and `sbx extend` moves the expiry. `sbx list` shows it.
- Commit and push work often. The user can destroy this VM at any time.
- `sbx update` on the Mac replaces the files that sbx owns here: this section,
  `~/.zshenv` and `~/.zshrc` (it keeps lines added at their end),
  `/etc/sbx/sandbox.env`, and the sbx services. Put your own shell settings
  at the end of `~/.zshenv` (every shell) or `~/.zshrc` (interactive shells).

## Tools

- Docker with compose, Caddy, Node through nvm, Claude Code, herdr, Rex, the
  AWS CLI and oh-my-zsh. `/etc/sbx/template` lists the other components (Ruby,
  Go, Rust, Python, and so on). A project's `mise.toml`, `.tool-versions` or
  `.ruby-version` picks its versions when the template has mise.
- `agent-browser` drives a headless Chrome. Use it to test a web page:
  open it, click, read it, and take screenshots.
- A project is in `~/code/<project>`. Its recipe is `.sandbox/setup.sh`, and
  the recipe's output is in `~/.local/state/sbx/recipe.log`.
- A server that must survive this shell: a systemd user unit, or a tmux
  session.
