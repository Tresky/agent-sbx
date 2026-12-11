# Daily use

This document is for a user with a working setup. To set up sbx, read
[setup.md](setup.md). For every option of every command, read
[reference.md](reference.md).

## Choose a profile

A sandbox has a profile. The profile answers one question: **who runs
inside?** An AI agent with full permissions, or you.

| | `agent` | `personal` |
|---|---|---|
| Network | Its sidecar, and the internet through it. No LAN, no tailnet, no other sandbox, not even the gateway. | The internet, the LAN, and the sidecars. No tailnet. |
| Sidecar | A small trusted VM on the sandbox's own VLAN: it holds the credentials and the port policy, and it is the sandbox's only neighbour. | None. |
| Git access | A token for one project, or a [named token](#a-sandbox-for-several-repositories), held by the sidecar. The VM presents a placeholder. Without a token, public repositories only. | Your SSH agent, forwarded for the git clones only. |
| Secrets | Each input of the project needs `--with` or `--without`. Nothing goes in by default. | Each input that sbx finds goes in, and sbx prints the list. |
| Snapshot | A `clean` snapshot after the recipe. | None by default. |
| Claude Remote Control | Only with `sbx remote-control <name> --allow-agent`. | Yes, so claude.ai/code and the Claude phone app can drive the sandbox. |
| Expiry | None by default. `agent_ttl_days` in `config.toml` can set one. | None by default. |

The two profiles share everything else: the templates, the tools, the names,
the certificate, and the ports. [security.md](security.md) shows what an agent
sandbox can reach, and how the profiles are enforced.

The default profile is `agent`. To change it, set `default_profile` in
`~/.config/sbx/config.toml`.

## Make a sandbox

```
sbx new lab                                   a plain sandbox
sbx new lab --profile personal                a sandbox for your own work
sbx new app --project ~/code/app              clone the project and run its recipe
sbx new app --project ~/code/app --with rails-master-key --without STRIPE_SECRET_KEY
```

- A plain sandbox is ready in a few minutes: an agent sandbox's sidecar comes
  up first. A project adds its recipe.
- `<name>` is one DNS label: lowercase letters, digits and hyphens. The VM's
  host name is `sbx-<name>`.
- `--project` takes a checkout path, a git URL, or a name that `sbx projects`
  lists. The sandbox clones the PUSHED state of the branch; `--branch` picks
  another. sbx warns when you have local commits that are not pushed. A
  private repository needs no checkout on your machine: `sbx git-token <URL>`,
  then `--project <URL>` ([projects.md](projects.md)).
- An `agent` sandbox of a project needs a decision for each input. Run
  `sbx inputs <project>` first: it lists the inputs and makes nothing.
- `--cores`, `--memory` and `--disk` change the size.
- A sandbox has no expiry by default. `--ttl DAYS` gives it one.
  [Remove sandboxes](#remove-sandboxes) tells what an expiry does.

sbx checks everything that can fail before it makes a VM: the name, the
project, each input, the git access, the SSH key, and a free VM ID. A mistake
therefore costs no VM.

[projects.md](projects.md) explains how a project declares its recipe and its
inputs.

### The git author

`sbx new` sets `user.name` and `user.email` in the sandbox, before the recipe
runs. Each value comes from the first of these that has one:

1. `git_author_name` and `git_author_email` in `~/.config/sbx/config.toml`:

   ```toml
   git_author_name  = "Ada Lovelace"
   git_author_email = "ada@example.com"
   ```

2. `git config` on your machine. sbx runs it in the project's checkout when
   there is one, so the checkout's own config and an `includeIf` apply. One
   project can therefore have its own author.

An agent sandbox gets the same author, so the agent can read that name and
email. `sbx new` prints the author that it set, and warns when a value is
missing.

A sandbox that runs already keeps its author. To change it, run this. The inner
quotes keep a name with a space in one piece:

```
sbx ssh <name> -- git config --global user.name "'Ada Lovelace'"
sbx ssh <name> -- git config --global user.email ada@example.com
```

## A sandbox for several repositories

Three things stay apart: a git token, a repository and a sandbox. A token names
no repository, and a repository names no token. You give a sandbox the tokens
that you choose. sbx checks nothing in advance: a clone works with the tokens
that the sandbox holds, or it fails and says so.

1. Store each token under a name, and paste it at the hidden prompt:

   ```
   sbx git-token --name work
   sbx git-token --name oss --host gitlab.com
   ```

   [projects.md](projects.md#a-github-token) shows how to make a token.

2. Register the repositories that you use often. This step needs no token, and
   you can skip it:

   ```
   sbx repo add git@github.com:me/api.git
   sbx repo add me/web
   ```

3. Make the sandbox with its tokens and its repositories. `--repo` takes a
   registered name, a git URL, or `owner/repo`. A clone that fails gives a
   warning, and the sandbox still comes up:

   ```
   sbx new lab --git work --git oss --repo api --repo web
   ```

To change a sandbox that runs already:

```
sbx git-token --name work --push lab     give it this token
sbx git-token --name work --drop lab     take this token out
sbx repo clone lab api me/docs           try to clone into ~/code
```

Inside the sandbox, a plain `git clone`, `git fetch` or `git push` uses the same
tokens, with an HTTPS or an SSH remote URL.

- **The tokens stay out of the VM.** The sidecar holds them, and the VM holds a
  placeholder, as for a project.
- **The sidecar finds the token.** For each repository, it tries each token for
  that host, then no token, because a public repository needs none. A token
  that can only read does not stop a push: a token that can write is tried too.
- **A failed clone breaks nothing.** The next git command works as before.
- **The reach is the sum of the tokens.** An agent in the sandbox can use every
  repository that any of its tokens covers. Give a sandbox only what its work
  needs.
- **Other hosts.** Git on a host with no token goes straight to that host, so
  it reaches public repositories only.
- **Git only.** The proxy carries git. A call to the host's API, as `gh` makes,
  gets no token.
- **A push or a drop restarts the sidecar's proxy.** A Claude reply that is in
  progress at that moment can stop.
- **Later changes.** `sbx fork` gives the copy the same tokens. A rollback to a
  snapshot from before a push removes that token, so push it again. After you
  replace a token, push it to each sandbox that holds it.
- **No sidecar, one token.** A personal sandbox, or an agent sandbox with
  `agent_sidecar = false`, keeps one token, in the VM.
- **The lists.** `sbx git-token --list` shows each token and the sandboxes that
  hold it. `sbx repo list` shows the repositories, which are the same list as
  `sbx projects`. `sbx git-token --name work --remove` forgets a token on your
  machine. A sidecar that has it keeps it, so also revoke the token at the host.

## Reach a sandbox

**Shell.** Each of these works:

```
sbx ssh lab
sbx ssh lab -- uname -a
ssh sbx-lab
```

To copy a file in: `sbx scp lab ./notes.txt /home/dev/notes.txt` (`-r` for a
directory). It is `scp` with the same key and host-key handling as `sbx ssh`.

`ssh sbx-<name>` needs the `Include` line in `~/.ssh/config`, which
`sbx setup` offers to add.

An agent sandbox's name is its sidecar, which passes port 22 to the VM. The
sidecar itself answers on port 2222: `sbx ssh <name> --sidecar`. Its log is
`sudo journalctl -u sbx-sidecar` there.

**Ports in "ask" mode.** With `sidecar_ports = "ask"` in `config.toml`, an
agent sandbox's ports stay closed until you approve one. The sandbox asks its
sidecar (`POST http://<sidecar_link>.1:8081/expose` with `{"port": 3000}` and
its placeholder); you answer from your machine:

```
curl http://sbx-lab.sbx.internal:8081/requests
curl -d '{"port": 3000}' http://sbx-lab.sbx.internal:8081/approve     (or /deny)
```

An approval lasts until a denial, across reboots. sbx has no command for it
yet. The default, `open`, forwards every port from 1024 to 32767.

**Names.** Each sandbox has the name `sbx-<name>.<domain>`, for example
`sbx-lab.sbx.internal`. The name exists as soon as the sandbox boots. Nothing
is written when you make or remove a sandbox.

**Ports.** Every port of a sandbox is direct, with the same number. A dev
server on `127.0.0.1:3000` in the sandbox is reachable from your Mac at:

```
https://sbx-lab.sbx.internal:3000
```

- A server needs no bind option. Keep its default `127.0.0.1`.
- A server that answers HTTP gets `https://` with a certificate that your Mac
  trusts. A plain `http://` request on that port redirects to `https://`.
- Any other port (a database, a debugger) is forwarded as raw TCP.
- A server that binds every interface (`0.0.0.0`) is reachable already, but
  gets no TLS. Docker publishes that way, so a database container is plain
  TCP on its port.
- Two sandboxes can use the same port, because each has its own address.

HTTPS needs the mkcert CA on your Mac. Without it, a sandbox serves `http://`
only. `sbx doctor` checks it.

### Share files

Each sandbox serves its folder `~/share` to your Mac on port 7777. Use it to
look at a file that the sandbox made: an HTML page, an image, a PDF or a
report.

In the sandbox:

```
sbx-share map.html                  link the file into ~/share, and print its URL
sbx-share --copy report.pdf         a copy: later edits do not change it
sbx-share --as demo.html out.html   ... under another name
sbx-share --list                    what ~/share holds, with the URLs
sbx-share --rm map.html             take it out; a linked file stays
```

On your Mac:

```
sbx files lab                       open the listing of ~/share in the browser
```

- The address of a file is `https://sbx-lab.sbx.internal:7777/map.html`. A
  link keeps the address current: after an edit, reload the page.
- The `sbx-files` service runs Caddy as `dev` on `127.0.0.1:7777`. The port
  mirror adds https, as for any dev server.
- The devices that reach the sandbox's ports reach the files: the devices of
  your tailnet's members. The public internet does not. Only `sbx publish`
  makes a public hostname.
- Dotfiles are hidden. They are not listed, and a request for one gets a 404.
- The portal's Shared files page lists the files of every running sandbox,
  with their addresses, and shows a preview of each. A page shows in a frame
  that cannot reach the portal. A PDF opens in a new tab. The page of each
  sandbox has the same list in its Shared files tab, and the first files on
  its Overview tab. On the Exposure page, the `~/share` count opens that tab.
- Claude Code in the sandbox knows `sbx-share` from its notes
  ([The notes for Claude Code](#the-notes-for-claude-code)). Ask it to show
  you a file, and it gives you the URL.
- With `sidecar_ports = "ask"`, approve port 7777 one time, as any other port.
- A sandbox from before this feature gets it with `sbx update`
  ([Update a sandbox](#update-a-sandbox)).

### Previews

`sbx publish` puts a port of an agent sandbox at a public hostname, behind
Cloudflare Access: only the people that its policy names get past a sign-in.
It is for previews, not for a public site.

```mermaid
flowchart LR
    visitor["🧑 visitor<br/><small>browser</small>"]
    subgraph cf["☁️ Cloudflare"]
        direction TB
        access{"Access<br/><small>email one-time PIN<br/>policy: me · team · …</small>"}
        edge["tunnel edge"]
    end
    subgraph pair["on the Proxmox host"]
        direction LR
        cfd["🛡️ sidecar<br/><small>cloudflared</small>"]
        mirror["🤖 sandbox<br/><small>port mirror → 127.0.0.1:3000</small>"]
    end
    visitor -- "https://lab-3000.zone" --> access
    access -- "signed in" --> edge
    access -. "✗ not on the policy" .-> nope["login page only"]
    edge == "the sidecar's own<br/>outbound tunnel" ==> cfd
    cfd -- "its VLAN" --> mirror

    classDef guard fill:#dcfce7,stroke:#15803d,color:#0f172a
    classDef untrusted fill:#fef3c7,stroke:#b45309,color:#0f172a
    classDef outside fill:#f8fafc,stroke:#64748b,color:#0f172a
    classDef denied fill:#fef2f2,stroke:#b91c1c,color:#7f1d1d,stroke-dasharray:4 3
    class cfd guard
    class mirror untrusted
    class visitor,access,edge outside
    class nope denied
    style cf fill:#fff7ed,stroke:#ea580c,color:#0f172a
    style pair fill:#f8fafc,stroke:#334155,color:#0f172a
    linkStyle 2 stroke:#b91c1c,stroke-width:2px,stroke-dasharray:6 4
```

```
sbx publish lab 3000                                https://lab-3000.<preview_zone>, for you
sbx publish lab 3000 --policy team                  for you and the people of [policy.team]
sbx publish lab 3000 --policy team --policy friend  for you, team and friend
sbx publish lab 3000 --host demo                    https://demo.<preview_zone>
sbx publish lab                                     what lab publishes
sbx previews                                        what every sandbox publishes, and who may open each
sbx publish lab 3000 --off                          withdraw it
```

Each published address has its own list of people. `me` always stays on it,
so you keep your access. To change who may open an address, run
`sbx publish` again with the same port (and the same `--host`) and the new
policies: only the Cloudflare sign-in changes, and the tunnel keeps running.
The portal's Previews page does the same with a click, and it shows every
address of every sandbox. Each visitor signs in with an email address and a
one-time PIN, and reaches only the addresses whose policies name them. The
portal itself stays on your Mac: nobody gets to it through a preview.

The tunnel reaches the port as your Mac does, through the port mirror: a
server on `127.0.0.1` needs nothing. When the sandbox has a certificate, the
tunnel speaks https to it; a server of its own on `0.0.0.0` with no TLS needs
`--plain`. `sbx rm` withdraws a sandbox's previews; `sbx gc` withdraws the
ones whose sandbox is gone. A preview survives a reboot of the sidecar, but
the app in the sandbox must run for it to answer.

A preview arrives with its public hostname, which Rails and Vite do not know.
Start the server with it allowed, for example
`RAILS_DEVELOPMENT_HOSTS=".sbx.internal,.<preview_zone>" bin/dev`, and
`__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS=.<preview_zone>` for Vite.

Set it up once:

1. In the Cloudflare dashboard, two things that no API token can do:
   - **a domain of its own** for the previews, on the account and active (not
     your main domain: an agent serves what it wants there);
   - **Cloudflare One (Zero Trust)** turned on: a team name, and a plan (Free
     will do).
2. An API token. `sbx cloudflare-setup --token-guide` shows the permissions:
   one token for sbx, or one that may change who signs in and nothing else.
3. With the token in `CLOUDFLARE_API_TOKEN` (or `--stdin`; never an argument):

   ```
   sbx cloudflare-setup --account-id <id> --zone previews.example.com --email you@example.com
   ```

   It checks the token, the domain and Zero Trust; adds the One-time PIN
   login method if it is missing; makes the policy `sbx: me` and the wildcard
   Access application; stores the token; and writes `preview_zone`,
   `cloudflare_account_id` and `[policy.me]`. A second run changes only the
   emails. `--dry-run` shows what it would do. With `--access-only`, it
   updates who may sign in and stores no token.

More policies go into `~/.config/sbx/previews.toml`, by hand or on the
portal's Previews page (under "People"):

```
[policy.me]
emails = ["you@example.com"]

[policy.team]
emails = ["a@example.com"]
email_domains = ["example.org"]
```

The first `sbx publish` makes one Access application for every hostname of
the domain, with the policy `me`, before it makes any name. A hostname with
other policies gets an application of its own, with `me` first. A policy
names emails and email domains only: sbx has no way to publish past a
sign-in.

After you change the emails of a policy by hand, run `sbx previews --sync`.
It brings each policy at Cloudflare up to date, so the change applies to
each address that uses it. The portal runs it after each save.

Policies that you add to the wildcard application in the dashboard stay: sbx
only makes sure `sbx: me` is among them.

**A server that machines must reach** (an MCP server that Claude calls, OAuth
endpoints) cannot sign in to Access. Let those paths alone through, by hand:
in Zero Trust, a self-hosted application for the same hostname with only
those paths (for example `mcp`, `.well-known/oauth-protected-resource*`,
`.well-known/oauth-authorization-server*`, `oauth/token`), and a policy with
Action **Bypass**, Include **Everyone**. The more specific application wins
for its paths; the rest of the hostname stays behind the sign-in. The app on
those paths is then public, so it must check its own tokens, and the agent in
the sandbox writes that code. `sbx publish --off` and `sbx rm` remove such an
application with the hostname, so a bypass never outlives its preview.
[security.md](security.md) explains the tunnel and its token.

## Work in a sandbox

- The user is `dev`, with sudo and no password.
- A project is in `~/code/<project>`.
- The recipe's output is in `~/.local/state/sbx/recipe.log`.
- `sbx-share <file>` shows a file to you in the browser
  ([Share files](#share-files)).
- `/etc/sbx/sandbox.env` holds the sandbox's name, address and profile, for a
  script.
- Every template has Node (nvm), Docker with compose, Caddy, Chrome (through
  `agent-browser`), Claude Code, herdr with its Auto Title plugin, Rex and
  `sheprd-acp`. It also has the components of its definition: Ruby, Go, Rust,
  Python, and so on.
  `cat /etc/sbx/template` in the sandbox shows which.
- Rails and Vite accept the sandbox's name as a `Host` header with no change
  in the project. A preview's hostname needs the step in
  [Previews](#previews).
- A template with the `ruby` component has mise, and so does `debian`. A
  project's `.ruby-version`, `.tool-versions` or `mise.toml` picks its versions.
  `mise install ruby` fetches the Ruby only. `mise install` with no name fetches
  every tool of the project, and their shims come before nvm's Node and the
  template's Go on the PATH.

### herdr and Rex

`sbx new` puts each sandbox in the terminal apps that `backends` in
`~/.config/sbx/config.toml` names. The apps are herdr (its sidebar) and Rex
(its hosts). A sandbox can be in both. `sbx rm` takes it out of each app that
has it.

```toml
backends = ["herdr"]            # the default
backends = ["rex"]              # Rex only
backends = ["herdr", "rex"]     # both
backends = []                   # none
```

`--backend` overrides the setting for one sandbox:

```
sbx new lab --backend rex          Rex only
sbx new lab --backend herdr,rex    both
sbx new lab --backend none         neither
```

To change the apps of a sandbox later:

```
sbx herdr lab             add the sandbox to the herdr sidebar
sbx herdr lab --attach    open one full herdr window on this sandbox
sbx herdr lab --off       take it out of the herdr sidebar
sbx rex lab               check the sandbox for Rex, and print the address to add
sbx rex lab --off         remove its entry from your Rex hosts
sbx layout lab            build the project's panes again in each app that has it
```

Rex, as herdr, is in the core of every template: no definition names it. Rex
needs the Rex app on your Mac, and sbx finds its CLI inside the app. A sandbox
from a template that was built before Rex joined the core has no Rex. In it,
`sbx rex <name>` installs Rex with the template's own script, and
`sbx new --backend rex` does the same before the 'clean' snapshot.

sbx adds the herdr machine itself, but it adds no Rex host. The Rex app shows
only the hosts that it added itself, so sbx prints the sandbox's address. Add
it once in the app:

1. In the Rex app, open the Command Palette.
2. Pick "Add Remote Host…".
3. Type `ssh://dev@sbx-lab`. Use the short name: an address with the domain
   does not connect.

**Warning:** an agent in an agent sandbox can ask the Rex app to act on your
Mac or phone. Keep Remote Control off in the Rex app on each device
(Settings > General). [security.md](security.md#the-limits) explains why.

In Rex, the project's panes are a session of their own, with the name of the
layout's `tab`. A Claude Code session in a Rex pane comes back in that pane
after a reboot: Rex resumes it, not `sbx autostart`.

### Sheprd chats

Sheprd, the herdr app on the Mac, can show an agent in a sandbox as a chat
instead of a terminal. It runs `sheprd-acp` in the sandbox over SSH. Every
template has `sheprd-acp`, and sbx sets up nothing more. In Sheprd, select the
sandbox's machine and start a chat.

The template has the release that was the latest when the template was built.
To update it, run the template's script in the sandbox:

```
sh /usr/local/lib/sbx/install-sheprd-acp.sh
```

A sandbox from an older template does not have that script. Send it from the
repository on your Mac:

```
ssh sbx-lab sh -s < template/files/install-sheprd-acp.sh
```

The script installs the file only when Sheprd's update key signed the
release's list of builds. [architecture.md](architecture.md#the-templates)
explains the check.

### Tab titles

herdr's Auto Title plugin names each tab and pane of a sandbox after what runs
in it, such as the topic of a Claude session. The herdr sidebar and Sheprd's
sidebar show those names. Every template has the plugin.

A sandbox from an older template shows its agents only as "1", "2". Install
the plugin in it, and start it:

```
ssh sbx-lab herdr plugin install kryptamine/herdr-auto-title --ref v0.26.1 --yes
ssh sbx-lab herdr plugin action invoke herdr.auto-title.restart
```

Use the tag that `template/provision.sh` pins.
[architecture.md](architecture.md#the-templates) explains the plugin.

## Claude Code

Claude Code in each sandbox signs in to your Claude subscription (Pro or Max),
not to an API key.

1. Run `sbx claude-token` one time. It runs `claude setup-token` on your Mac,
   which opens the browser. Paste the token that it prints at the hidden
   prompt. The token is valid for one year.
2. Each new sandbox gets the token. An agent sandbox's sidecar holds it, and
   the sandbox gets a placeholder and the sidecar's address
   (`sidecar_claude = "proxy"`, the default). `--no-claude` on `sbx new` skips
   it.
3. From 30 days before the expiry, `sbx new` and `sbx list` print a warning.
   Run `sbx claude-token` again. It writes the new token into each running
   sandbox that has one.

```
sbx claude-token --status        is a token stored, and when does it expire
sbx claude-token --push <name>   write the stored token into a sandbox that has none
sbx claude-token --remove        forget the token, and delete it from each sandbox
```

**Warning:** a personal sandbox holds the token itself, and so does an agent
sandbox with `sidecar_claude = "direct"`: its agent can read it. Use a token
that you can revoke in your claude.ai account settings.

### The notes for Claude Code

sbx writes notes about the sandbox into `~/.claude/CLAUDE.md` in each
sandbox. Claude Code reads that file at the start of each session. The notes
tell it these things:

- the sandbox's name, profile and address;
- how to show you a file (`sbx-share`) and a server (the port mirror);
- what the network and the sidecar permit, and what to ask you for;
- the tools of the template, the snapshots, and where the recipe's output is.

The notes are between two markers. `sbx update` replaces the text between the
markers and keeps the rest of the file, so you can add your own rules after
them. The source is `template/files/claude-notes.md`. sbx keeps the sections
for the sandbox's profile and settings, and fills in its names.

### Remote Control

`claude remote-control` lets claude.ai/code and the Claude phone app drive a
sandbox. It needs a full claude.ai sign-in, one time per sandbox.

1. `sbx new` starts the sign-in at its end for a personal sandbox, when a
   terminal is present. Later, run `sbx remote-control <name>`.
2. sbx shows the risks of the full login. Type the sandbox's name to
   continue. sbx asks this before each start, and no option skips it.
3. sbx opens the sign-in URL on your Mac. Click **Authorize**, then paste the
   code that the page shows.
4. The server runs as a service in the sandbox and restarts by itself.

```
sbx remote-control <name> --status   the server's state
sbx remote-control <name> --off      stop the server and sign the sandbox out
sbx remote-control <name> --mode bypassPermissions   the permission mode of its sessions
```

`--off` removes the login from the sandbox. A snapshot that you took after
the sign-in keeps a copy, so revoke the login at claude.ai too
([security.md](security.md)).

`--no-remote-control` on `sbx new` skips it; `--remote-control-mode` sets
the mode.

An agent sandbox gets Remote Control only when you ask for it, one sandbox at
a time: `sbx remote-control <name> --allow-agent`. The full sign-in can make
API keys on your organization, and the agent in that sandbox can read it; the
command shows the risks each time, and you type the sandbox's name. `sbx new` never does it for an agent sandbox. The
sessions of Remote Control talk to Anthropic with that sign-in; a `claude` in
a terminal of the sandbox keeps the sidecar's proxy.

## After a host reboot

A sandbox does not start with the host unless you mark it:

```
sbx autostart lab            start at boot, and resume its Claude Code sessions
sbx autostart lab --status   what it would resume
sbx autostart lab --off
```

Marking changes the VMs' configuration and installs two small programs in
the sandbox; nothing running is restarted. At the next boot the gateway
starts first, then the sandbox and its sidecar, and every Claude Code
session that was running in it comes back with `claude --resume`: on Remote
Control when the sandbox has the full claude.ai login, else in a terminal. A
session that you ended is not resumed. The resumed sessions run in their own
tmux server: `sbx ssh lab`, then `tmux -L sbx-resume ls`.
[architecture.md](architecture.md#claude-code) shows the boot, step by step.

A session that ran in a Rex pane is the exception. Rex resumes it in its pane
when Rex connects to the sandbox again, so `sbx autostart` leaves it alone.
`sbx autostart lab --status` marks it.

## Update a sandbox

A new version of sbx can bring new files and services for the sandboxes.
`sbx update` writes them into a sandbox that runs already, so you do not
have to make the sandbox again.

**Caution:** a change to the sidecar's scripts restarts the sidecar's proxy.
A Claude reply or a git command in progress at that moment can stop.

1. Pull the new version of sbx on your Mac.
2. See what is out of date. This changes nothing:

   ```
   sbx update --all --check
   ```

3. Write the changes:

   ```
   sbx update --all          every running sandbox
   sbx update lab            one sandbox
   ```

| Part | Files | After a change |
|---|---|---|
| shell | `~/.zshenv`, `~/.zshrc` | the next shell reads them |
| mirror | `/usr/local/lib/sbx/sbx_mirror.py` | `sbx-mirror` restarts, and open forwarded connections drop |
| recipe runner | `sbx-recipe-run`, `bash_env` | the next recipe uses them |
| file server | the `sbx-files` unit and its Caddyfile | `sbx-files` restarts |
| sbx-share | `/usr/local/bin/sbx-share` | nothing |
| facts | `/etc/sbx/sandbox.env` | nothing |
| notes | the sbx block in `~/.claude/CLAUDE.md` | the next Claude Code session reads them |
| sidecar | the sidecar's scripts | the sidecar applies its firewall again and restarts its proxy |

- It writes only the files that differ, and it restarts only the services
  whose files changed. A second run changes nothing.
- A recipe can append lines to `~/.zshenv` (the Rails example adds
  `PGHOST`). The update keeps the lines after the part that sbx wrote. A
  shell file that was changed in the middle stays as it is, and the update
  names it. Merge that file by hand.
- A sandbox made from a checkout with uncommitted changes can have a shell
  file that no git version matches. The update then names that file too. A
  sandbox from this version on keeps a copy of what sbx wrote, so the next
  update finds the part that sbx wrote.
- A stopped sandbox is skipped. Start it, then run `sbx update` again.
- A rollback to a snapshot from before an update returns the old files. Run
  `sbx update` again after it.
- `sbx update` does not change the parts of the template: the packages, the
  languages and the components. A change to those needs
  `sbx template rebuild` and a new sandbox.
- `sbx new` and `sbx fork` write the same files, so a new sandbox is
  current.

## Fork a sandbox

```
sbx fork app app2            a second copy of app, as it is now
sbx fork app app2 --ttl 7    ... that expires in seven days
```

The copy has everything that is on the original's disk: the database and the
Docker volumes, uncommitted work, the installed tools, Claude's conversation
history. It gets its own name, a new sidecar on a VLAN of its own, and new
credentials. The original keeps running: sbx takes a snapshot of it, copies
from that, and removes the snapshot.

What the copy does not get:

- **Running processes.** A dev server, or a Claude session, must be started
  again. A conversation of the original continues in the copy as a branch:
  `claude --resume <id>`.
- **The claude.ai login.** Two copies of one login sign each other out, so
  the copy has none. Remote Control: `sbx remote-control app2 --allow-agent`.
- **Previews and autostart.** `sbx publish` and `sbx autostart` for the copy.
- **The Rex sessions.** The copy gets a Rex server of its own, with no
  sessions. Add the copy in the Rex app, as for a new sandbox.

A fork is for agent sandboxes. [architecture.md](architecture.md#sbx-fork)
explains the steps.

## Snapshots

```
sbx snap lab             take a snapshot named "clean"
sbx snap lab before-upgrade
sbx snap lab before-upgrade --ram   with the memory: a rollback resumes it as it was
sbx rollback lab         return to "clean"
sbx rollback lab before-upgrade
```

A snapshot covers the sandbox and its sidecar, with the same label, and
neither stops for it.

An agent sandbox gets a `clean` snapshot, of it and its sidecar, after its
recipe, so a rollback returns it to a sandbox that is ready for work. A
sandbox made before sidecars were in `clean` rolls back alone, with a
warning; its sidecar keeps its state.

**Caution:** a snapshot contains the secrets that are on the disk.
`sbx rm` destroys the snapshots with the VM.

## Remove sandboxes

```
sbx list          every sandbox, with its profile, template, project, expiry and start at boot
sbx rm lab        destroy one sandbox, its sidecar and their snapshots, and withdraw its previews
sbx gc            destroy each expired sandbox, and a sidecar or a preview tunnel whose
                  sandbox is gone (it asks first)
sbx extend lab --days 7    an expiry seven days later
sbx extend lab --never     no expiry
```

- A sandbox has no expiry by default. `sbx new --ttl DAYS` or
  `sbx extend --days N` gives it one.
- The expiry is a soft limit. Nothing destroys a sandbox by itself. `sbx list`
  marks an expired sandbox, and `sbx gc` destroys it.
- A removed sandbox's name stays in DNS for up to one hour. A new sandbox with
  the same name takes the name at once.

## The portal

The portal is a web page for everything that sbx does. It runs on your Mac
only.

```
sbx web                  start the portal, and open it in the browser
sbx web --no-open        print the link only
```

Keep the terminal window open while you use the portal. Ctrl-C stops it.

The portal has these pages:

| Page | What you do there |
|---|---|
| Overview | See the sandboxes, the templates, the Claude token and the checks of this Mac. |
| Sandboxes | Make, start, stop, snapshot and destroy sandboxes. Each sandbox has tabs for its facts and charts, its listening ports, its shared files, its system, its logs, its snapshots, its Remote Control, its Proxmox configuration and its Proxmox tasks. |
| Shared files | See the files in `~/share` of each running sandbox, with the address of each. Copy an address, open the file, or see a preview of an image, a page, a folder, a text, a video or a sound. See [Share files](#share-files). |
| Templates | See each template and its versions. Edit a local definition, export or import a template, and see the components. |
| Projects | See each project's recipe, inputs, bindings and sandboxes. Store or remove its git token, and install it into a sandbox that runs already. |
| Tokens | Store, send or remove the Claude token. See each git token, a project's or a [named one](#a-sandbox-for-several-repositories), and the sandboxes that hold it. Add, replace, send, take out or remove a named token. A repository with no token of its own is normal: a named token can cover it. |
| Upgrades | See what is behind: each template's pins against the newest releases (Odin, its wgpu-native, premake, Go), the tools in each running sandbox, the sbx files that `sbx update` would write, and herdr on this Mac. Rebuild a template in Terminal, or update a sandbox's sbx files. |
| Previews | See every published address, and who may open each. Change who may open one, or withdraw it. Add, change and remove the policies (the people). Before previews are set up, it shows the steps, and it runs `sbx cloudflare-setup` in Terminal, which asks for the token there. |
| Exposure | See what reaches out of each sandbox: a claude.ai login, the public previews, the ports on your tailnet, the files in `~/share`. See where its Claude token and git tokens are, and how many snapshots hold a copy of the disk. Each count of ports or shared files opens the tab of the sandbox that lists them. |
| Checks | Run the checks of `sbx doctor`, and the isolation test. |
| Activity | See each change that the portal made, with the full output. |
| Settings | Change the Mac settings in `config.toml`. See the host settings. |
| Docs | Read these documents. |

A memory bar shows the memory that is in use in the sandbox. The pale part
after it is the cache: the kernel frees it when a program needs it. Proxmox
counts the cache as used, so its own pages show a fuller bar. A disk bar shows
how full the sandbox's root file system is, in percent.

To see what uses the memory of a sandbox, put the pointer on its memory bar
on the Overview or the Sandboxes page. A card shows the top 10 programs and
docker containers, the cache, and the memory pressure. The sandbox updates
the card each two seconds while it is open. The System tab of the sandbox
shows the same card.

To see what uses the CPU, put the pointer on the CPU bar. A card shows the
top 10 users, the split (user, system, I/O wait, steal), the load and the CPU
pressure. The sandbox updates the card once a second while it is open.

To see what uses the disk, put the pointer on the disk bar. A card shows the
biggest folders and files, and Docker's images, containers, volumes and build
cache, each with what `docker system prune` can free. The System tab shows the
same card. The scan reads the whole disk, so it takes some seconds; the portal
keeps it for five minutes, and "Measure again" scans again.
[architecture.md](architecture.md#the-portal) explains how the cards measure.

The portal runs the same `sbx` commands that you type. A command that needs
the host's root password or a sign-in in the browser opens in Terminal. For
example, `sbx template rebuild` and `sbx setup` open in Terminal. You type the
password there, not in the portal.

A token that you paste into the portal goes to `sbx` over stdin, and then into
the keychain. The portal never shows a token.

[architecture.md](architecture.md#the-portal) explains how the portal keeps
other web pages out.

## Projects

sbx records each project that a command sees. `--project <name>` then works by
name.

```
sbx projects                   the projects, their git tokens and their sandboxes
sbx project add ~/code/app     record a checkout
sbx project rm app             forget a project
sbx inputs app                 what the recipe asks for, and where each value comes from
sbx git-token app              store a git token for the project's agent sandboxes
sbx git-token app --push lab   ... and install it into a sandbox that runs already
```

[projects.md](projects.md) explains recipes, inputs and git tokens.

## Templates

Each sandbox is a clone of one template. You can have one template for each
kind of project: `rails`, `rust`, your own.

```
sbx new lab --template rust     a sandbox from a named template
sbx template list               the definitions, and which are built and current
sbx template rebuild rust       build a new version (15 to 40 minutes)
sbx template new web --from rails   start your own definition
```

A project can name its template in `.sandbox/sandbox.toml`
(`[recipe] template = "rails"`). Without a name, `sbx new` uses
`default_template` from `config.toml`.

A rebuild makes a new version. A sandbox is a full copy of its template and
does not need it afterwards, so a rebuild never touches a sandbox. [templates.md](templates.md)
explains templates in full.

## The GPU

A sandbox has software Vulkan, which needs no setup. For the real GPU, set up
a PCI Resource Mapping first (the GPU appendix of [setup.md](setup.md)). Then:

```
sbx new game --gpu        give the GPU to a new sandbox
sbx gpu status            which sandbox holds the GPU
sbx gpu attach <name>     move the GPU to a sandbox (it restarts)
sbx gpu detach <name>     take the GPU back (the sandbox restarts)
```

One sandbox at a time can hold the GPU.
