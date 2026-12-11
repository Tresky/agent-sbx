# Architecture

This document is for a maintainer, or for a reader who wants to understand
sbx well enough to change it. It explains each mechanism, why it has its
shape, the traps that the real system found, and what the tests prove.

For the security view of the same design, read [security.md](security.md).

## The shape of the system

```mermaid
flowchart TB
    tailnet{{"🔒 tailnet<br/><small>your devices</small>"}}
    lanrouter["🏠 LAN router → internet"]

    subgraph gwbox["sbx-gw · unprivileged container · starts first at boot"]
        direction LR
        ts0["tailscale0"]
        lan0["lan0<br/><small>DHCP from your LAN</small>"]
        sbxa0["sbxa0<br/><small>10.77.0.1/24</small>"]
        sbxp0["sbxp0<br/><small>10.78.0.1/24</small>"]
    end

    subgraph vmbr77["vmbr77 · agent bridge · VLAN-aware · no host address"]
        direction TB
        subgraph untagged["untagged: the sidecar network"]
            direction LR
            sc1net["sidecar A · net1<br/><small>10.77.0.x · DHCP</small>"]
            sc2net["sidecar B · net1<br/><small>10.77.0.y · DHCP</small>"]
        end
        subgraph vlan2["VLAN 2 · pair A only"]
            direction LR
            sc1wire["sidecar A · net0<br/><small>10.79.0.1/30</small>"]
            a1["🤖 sandbox A<br/><small>10.79.0.2/30 · static</small>"]
        end
        subgraph vlan3["VLAN 3 · pair B only"]
            direction LR
            sc2wire["sidecar B · net0<br/><small>10.79.0.1/30</small>"]
            a2["🤖 sandbox B<br/><small>10.79.0.2/30 · static</small>"]
        end
    end

    subgraph vmbr78["vmbr78 · personal bridge · no host address"]
        p1["👤 personal sandbox<br/><small>10.78.0.z · DHCP</small>"]
    end

    tailnet --- ts0
    lan0 --- lanrouter
    sbxa0 --- sc1net & sc2net
    sbxp0 --- p1
    sc1wire --- a1
    sc2wire --- a2
    sc1net -. "same VM" .- sc1wire
    sc2net -. "same VM" .- sc2wire

    classDef infra fill:#e2e8f0,stroke:#334155,color:#0f172a
    classDef guard fill:#dcfce7,stroke:#15803d,color:#0f172a
    classDef untrusted fill:#fef3c7,stroke:#b45309,color:#0f172a
    classDef personalc fill:#ede9fe,stroke:#6d28d9,color:#0f172a
    classDef outside fill:#f8fafc,stroke:#64748b,color:#0f172a,stroke-dasharray:4 3
    class ts0,lan0,sbxa0,sbxp0 infra
    class sc1net,sc2net,sc1wire,sc2wire guard
    class a1,a2 untrusted
    class p1 personalc
    class tailnet,lanrouter outside
    style gwbox fill:#f1f5f9,stroke:#334155,color:#0f172a
    style vmbr77 fill:#fffbeb,stroke:#b45309,color:#0f172a
    style vmbr78 fill:#f5f3ff,stroke:#6d28d9,color:#0f172a
    style untagged fill:#f0fdf4,stroke:#15803d,color:#0f172a,stroke-dasharray:5 3
    style vlan2 fill:#fefce8,stroke:#ca8a04,color:#0f172a,stroke-dasharray:5 3
    style vlan3 fill:#fefce8,stroke:#ca8a04,color:#0f172a,stroke-dasharray:5 3
```

Three things on the host are not sandboxes. `sbx setup` makes them one time:

| Thing | What it is |
|---|---|
| `sbx-gw`, one unprivileged container | The DHCP and DNS server of the sandboxes, their NAT route to the internet, the firewall, and the Tailscale subnet router. It runs only dnsmasq, nftables and Tailscale, and installs security updates by itself. |
| The templates, `sbx-tpl-<name>-<date>` | One VM for each template definition and each version (Ubuntu 26.04, or the definition's `image_url`: Debian 13 for `debian` and `sidecar`), converted to a Proxmox template, in its own pool. A sandbox is a copy of one: sbx asks Proxmox for its default clone, which on the reference host (LVM-thin) is a full copy. |
| Two bridges | Linux bridges with no physical port. The host holds no address on them, so a sandbox cannot reach the hypervisor. The agent bridge is VLAN-aware: each agent sandbox and its sidecar share a VLAN of their own. |

The `sbx` command on the Mac makes and destroys everything else. The default
numbers are in [reference.md](reference.md): subnets `10.77.0.0/24` and
`10.78.0.0/24`, bridges `vmbr77` and `vmbr78`, templates from `9000` to
`9099`, gateway `9001`, sandboxes `9100` to `9199`, DHCP from `.50` to `.250`
with one-hour leases.

### Settings

`host/defaults.conf` holds every default, and `host/local.conf` holds the
values of one setup. The host scripts source the two files. The CLI
(`sbxlib/config.py`) parses the same two files as plain `KEY=VALUE` lines, so
the two sides cannot disagree. That is why every value in `defaults.conf`
must be a plain literal: the Python side does not expand variables.

`~/.config/sbx/config.toml` is the Mac's own layer. It may repeat a shared key
only with the same value; a different value is an error, because the host
scripts never read that file.

`tests/test_cli.py` checks that the defaults of the `Config` dataclass equal
`defaults.conf`. The tests point `SBX_LOCAL_CONF` at an empty file, so they
see the shared defaults on every setup.

## The two profiles: the profile is the bridge

An agent sandbox's network card sits on the agent bridge, a personal one's on
the personal bridge. The gateway's firewall keys on the interface that a
packet arrives on. The hypervisor sets the bridge, and root inside the VM
cannot change it. A root user controls its own address and MAC, so an address
range or a MAC prefix would give no protection.

The API token may attach a card to the two sandbox bridges only, so even the
CLI cannot put a sandbox on the LAN bridge.

## The sidecar: one agent, one wire, one trusted neighbour

An agent sandbox does not sit on the agent bridge alone. The bridge is
VLAN-aware (`host/10-bridges.sh`), and `sbx new` gives the sandbox's only
network card a tag of its own: `2 + (vmid - vmid_min)`, because a VLAN id
stops at 4094 and a sandbox id starts at 9100 (`Config.vlan_for`). Beside it, `sbx new` clones a **sidecar** from
the `sidecar` template (`templates/sidecar.toml`, `bare = true`, Debian 13:
nftables, one Python service and `cloudflared`, none of the core). The sidecar's `net0` carries the same
tag, with the wire address `<sidecar_link>.1/30`; the sandbox has
`<sidecar_link>.2/30` from cloud-init, static, with the sidecar as its router
and the gateway as its resolver. The sidecar's `net1` sits untagged on the
bridge, where the gateway routes, and takes an address from dnsmasq. Every
pair uses the same /30, because no two pairs share a segment. The tag is
applied on the host side of the tap, so root in the VM cannot move it.

**What the sidecar does** (`sidecar/`):

- `nftables.conf.tmpl`, rendered by `sbx-sidecar-apply` with the two
  interface names it finds: from the sandbox, the two services (8080, 8081),
  a ping, DNS to the gateway, and the internet, nothing private; from the
  shared network, the gateway side only, never another sidecar. Port 22 of the
  sidecar's address is translated to the VM; with `sidecar_ports = open` so is
  1024 to 32767, so the mirror's ports stay direct. With `ask`, a port is
  translated once it is in the nftables set `approved`.
- `sidecar.py`: the credential proxy on the wire (`8080`): the sandbox
  presents its placeholder (bearer, `x-api-key`, or the basic-auth password
  that git sends); the sidecar swaps in the real token and forwards. A
  refusal is a 401 with `WWW-Authenticate: Basic`: git asks first with no
  credential and sends its stored one only after a 401 that names a scheme.
  The expose API (`8081`, on both sides): the sandbox asks for a port; only
  the net side may approve, which adds the port to the set and to
  `/etc/sbx/sidecar/approved`, which the service opens again when it starts.
- `sbx-sidecar-apply`: renders the firewall from `/etc/sbx/sidecar.env`,
  sets the hostname to the SANDBOX's name and asks for the lease again, so
  dnsmasq maps the sandbox's name to the sidecar. It runs after cloud-init on
  each boot, because cloud-init sets the VM's own name back, and then
  restarts the service. `--claude-token` and `--tunnel-token` replace one
  credential from stdin.

**The credential proxy, for a git clone:**

```mermaid
sequenceDiagram
    autonumber
    box rgba(245,158,11,0.15) agent sandbox
        participant git as git
    end
    box rgba(34,197,94,0.15) sidecar
        participant p as 🛡️ proxy :8080
    end
    box rgba(100,116,139,0.12) internet
        participant gh as git host
    end
    Note over git: ~/.git-credentials holds<br/>sbx:<placeholder>@sidecar only
    git->>p: GET /github/org/repo/info/refs (no credential)
    p-->>git: 401 + WWW-Authenticate: Basic
    git->>p: GET … with basic auth sbx:<placeholder>
    alt the placeholder is this sandbox's
        p->>gh: GET /org/repo/info/refs<br/>basic auth <user>:<real token>
        gh-->>p: 200 refs
        p-->>git: 200 refs
    else anything else
        p-->>git: 401 · nothing goes upstream
    end
    Note over p,gh: The real token lives only in the sidecar.<br/>Claude calls work the same way:<br/>placeholder in → real bearer token out.
```

**Several git tokens in one sidecar.** A named token is one line of
`/etc/sbx/sidecar/tokens`, and git in the VM reaches it through
`http://<sidecar>:8080/git/<host>/`. The mechanism is in `handle_git`
(`sidecar/sidecar.py`):

- A `GET .../info/refs` has no body, so the proxy can send it more than once. It
  tries each token for that host, then no token, until the answer is not a 401,
  403 or 404. A token goes only to the host that it is for, and a host with no
  token gets a 403 and no upstream call, so the proxy is not a way out.
- The `POST` that follows has a streamed body, so the proxy sends it once, with
  the token that worked. It remembers that token by host, repository and git
  service, in memory. The key has the service because a token that can read may
  be unable to push.
- A final 401 from the host reaches git as a 403. git deletes a credential that
  gets a 401, here the placeholder in `~/.git-credentials`, and every later git
  command would then fail. The proxy's own 401, for a missing placeholder, stays
  a 401: git needs it, to send the placeholder at all. `RealGitTest` in
  `tests/test_sidecar.py` proves this with the real git program.

`sbx git-token --push` and `sbx new --git` copy this checkout's sidecar scripts
first (`_refresh_sidecar_files`), so a sidecar from an older template works
with no template build. A sidecar of `sbx new --project` keeps `/github/` until
it gets a named token.

**Why the sidecar is a VM, not a container.** A container would need a shell
on the host to provision it (`pct exec`), which the token does not have. A VM
gets its SSH key through cloud-init from the token, the guest agent reports
its address, and the whole template machinery applies. Its sshd moves to 2222,
since 22 is the sandbox's; the CLI keys its host key under
`sidecar.<fqdn>` (`vm.py`).

**What the token needs.** Nothing new: `VM.Config.Network` sets the tag, the
bridge ACL covers a VLAN on that bridge, and the sidecar template sits in the
templates pool. `_project_template` never counts the sidecar template as a
sandbox's template.

**The trap.** Proxmox's own "isolate ports" VNet option would have done the
VLAN's job, but it isolates a container's port too, and the gateway is a
container: every VM would lose its route. The VLAN per pair needs no such
option.

`tests/run-sidecar-test.sh` builds the whole thing in network namespaces and
proves each refusal with a control; `tests/test_sidecar.py` drives the
handlers with in-memory sockets. The sidecar's code comes from its template
only: a fix under `sidecar/` reaches a sandbox after
`sbx template rebuild sidecar` and a new sandbox.

## Names, with no configuration

A sandbox gets its address and its name in one step, from one program:

1. The sandbox asks for an address with DHCP. The request carries its host
   name, for example `sbx-lab`.
2. dnsmasq in the gateway hands out an address. dnsmasq is also the
   authoritative DNS server for `<domain>`, and it answers for every name in
   its lease table. So `sbx-lab.<domain>` exists from that moment.
3. The lease is keyed by the MAC address. A reboot gets the same address back.
   A request with a new host name moves the name.
4. When the sandbox is gone, the lease ends after one hour, and the name goes
   with it. A new sandbox with the same name takes it over at once.

The DHCP request is the registration. No record is written, and no address is
static.

```mermaid
sequenceDiagram
    autonumber
    box rgba(245,158,11,0.15) a new VM
        participant vm as sandbox or sidecar
    end
    box rgba(100,116,139,0.15) sbx-gw
        participant dns as dnsmasq · DHCP + DNS
    end
    box rgba(59,130,246,0.15) your machine
        participant mac as browser · ssh · sbx
    end
    vm->>dns: DHCP request, host name "sbx-lab"
    dns-->>vm: address + one-hour lease
    Note over dns: the lease IS the DNS record:<br/>sbx-lab.sbx.internal → that address
    mac->>dns: sbx-lab.sbx.internal? (Tailscale split DNS)
    dns-->>mac: the address
    Note over vm,mac: No record is written or removed. A removed VM's name<br/>ends with its lease, and a new VM of that name takes it at once.<br/>An agent sandbox's name is answered by its SIDECAR's request.
```

An agent sandbox with a sidecar has a static wire address and no path to the
gateway's DHCP. Its sidecar asks for its own lease under the SANDBOX's name
(`sbx-sidecar-apply`), so the name maps to the sidecar, which passes port 22
and the forwarded ports to the VM.

**Why not mDNS, and why `.internal`.** The first design used `.local` and mDNS,
so that no DNS server was needed. Two facts ended it: macOS may try unicast
DNS first for a `.local` name with two labels, and mDNS is link-local, which
would force the sandboxes onto the LAN segment. `.internal` is reserved for
private use. `.local` cannot work with a DNS server at all, because macOS sends
every `.local` name to mDNS.

**The first DHCP request carries the image's own host name** (`ubuntu` on the Ubuntu image),
because it leaves before cloud-init sets the name. `sbx-dhcp-hostname.service`
asks for the lease again after cloud-init, with `networkctl reconfigure` (a
plain `renew` repeats the old request). The unit must be
`WantedBy=cloud-init.target` and `After=cloud-final.service`. Its first
version was wanted by `multi-user.target`; that closed an ordering cycle,
because `cloud-final.service` runs after `multi-user.target`, and systemd
broke the cycle by a silent deletion of the unit's job. `sbx new` also asks
the sandbox for its lease when the name is late, so the CLI does not depend on
the unit.

**The Mac caches a negative DNS answer for about 75 seconds,** and dnsmasq's
NXDOMAIN carries no SOA record to shorten that. So the CLI never asks the
system resolver for a sandbox name before dnsmasq has it. It asks dnsmasq
directly with a raw DNS query (`dns_has` in `sbxlib/vm.py`), and only then uses
the system resolver.

## The path from the Mac, and the two guards

The gateway runs Tailscale as a subnet router and advertises the two sandbox
subnets. The Mac's Tailscale accepts the routes. Split DNS in the Tailscale
admin console sends `<domain>` to the gateway. Nothing on the Mac is set by
hand: no resolver file and no static route. The same URLs work at home and
away. The sandboxes do not run Tailscale. Source NAT stays on, so a sandbox
sees the gateway's address as the client, never a tailnet address.

**The reverse path.** A subnet route works in both directions unless something
stops it. The default gateway of each sandbox is the subnet router. Tailscale
documents `*`, as a policy source, as "all traffic originating from Tailscale
devices in your tailnet, any approved subnets and autogroup:shared", and the
default policy permits `*` to everything. So, with the defaults, a sandbox can
open a connection to each device in the tailnet. Two guards stop this, and
both are needed.

**Guard 1: nftables in the gateway** (`gw/nftables.conf.tmpl`). The rules live
in their own table. In nftables a drop in any base chain is final, and an
accept only ends the chain that it is in. Tailscale accepts forwarded traffic
toward `tailscale0` in its own chain, and that accept cannot undo a drop here.

```
table inet sbx_guard {
  set private4 { type ipv4_addr; flags interval;
    elements = { 10.0.0.0/8, 172.16.0.0/12, 192.168.0.0/16, 169.254.0.0/16, 100.64.0.0/10 } }

  chain input {                       # what a sandbox may ask of the gateway itself
    type filter hook input priority -10; policy accept;
    iifname { "sbxa0", "sbxp0" } jump from_sandbox
  }
  chain from_sandbox {
    ct state established,related accept
    udp dport { 53, 67 } accept       # DNS and DHCP
    tcp dport 53 accept
    icmp type echo-request accept
    drop
  }
  chain forward {
    type filter hook forward priority -10; policy accept;
    meta nfproto ipv6 iifname { "sbxa0", "sbxp0" } drop
    meta nfproto ipv6 oifname { "sbxa0", "sbxp0" } drop
    ct state established,related accept                  # replies to what a tailnet device opened
    iifname { "sbxa0", "sbxp0" } oifname "tailscale0" drop  # no sandbox opens into the tailnet
    iifname "sbxa0" ip daddr @private4 drop              # agent: nothing private
    iifname "sbxa0" oifname "sbxp0" drop                 # agent: not the personal subnet
    iifname "sbxp0" ip daddr 100.64.0.0/10 drop          # personal: not the tailnet range
    iifname "lan0" oifname { "sbxa0", "sbxp0" } drop     # entry through the tailnet only
  }
}
table ip sbx_nat {
  chain postrouting { type nat hook postrouting priority 100; policy accept;
    oifname "lan0" ip saddr { <agent>.0/24, <personal>.0/24 } masquerade }
}
```

**Guard 2: the tailnet policy** (`tailscale/policy.example.hujson`). The one
accept rule has `autogroup:member` as its source: the devices of human users.
That excludes tagged nodes and traffic that arrives from a subnet route. No
rule names `*`, the gateway's tag, or a sandbox subnet as a source. A
receiving device therefore drops a packet from a sandbox, even if guard 1
fails. `sbx setup` renders the fragment with the setup's own subnets and tag.

## Direct ports, and HTTPS on the same port

A port is direct, because the address is routed and not translated. A packet
for `https://sbx-lab.<domain>:4400` reaches port 4400 of that sandbox with the
destination unchanged. Two sandboxes can both use 4400.

The one piece of work is inside the sandbox. A dev server binds to
`127.0.0.1`, which the network cannot reach, and it speaks plain HTTP. The
template's `sbx-mirror` service (`template/files/sbx_mirror.py`) does the rest:

- Every two seconds, it reads `/proc/net/tcp` and `tcp6` for listeners bound
  to loopback only.
- For each one, it opens the **same port number** on the sandbox's routed
  address. Linux permits the two binds, because the addresses differ.
- It sends one probe: an unknown HTTP method with a valid version. Every HTTP
  server answers that with a status line before it calls the application. A
  Python dev server answers a bad *version* with no status line, which is why
  the version must be valid.
- A port that answered HTTP goes through Caddy, loaded through its admin API
  with one server per port. Caddy adds TLS with the sandbox's certificate,
  sets `X-Forwarded-Proto`, and redirects plain `http://` on that port to
  `https://`. A plain TLS-to-TCP pipe would not do: Rails compares the
  `Origin` header with its own base URL, and every form POST would fail.
- Every other port gets a raw TCP forward.
- A listener on the wildcard address is reachable already. The mirror leaves
  it alone, so it gets no TLS. Docker publishes that way.
- Ports 2019 (the Caddy admin API), 9222 and 9229 (debug ports) are never
  mirrored, and only ports 1024 to 32767 are. `/etc/sbx/mirror.toml` can change
  the lists and force a port to HTTP or to raw.
- When the routed address changes, every raw listener is bound again.

**Routes.** A recipe may give the mirror a route: one path prefix of a
mirrored HTTP port goes to another local upstream, in Caddy, before the port's
own server sees the request. A drop-in under `/etc/sbx/mirror.d/` declares it
(the format is in [projects.md](projects.md)). The mirror reads every `*.toml`
there on each poll, so a route appears within two seconds, and a recipe
rewrites its own file on every run.

Why routes exist: a Rails app in development loads every ES module as its own
request, three hundred and more for one page, and vite_ruby proxies each one
through Rails' Rack middleware. Measured in a sandbox, that is 38 ms per
module and four at a time (puma's 2 workers × 2 threads), against 2 ms from
Vite itself: a page that was ready in 4.1 s and idle at 7.5 s. With the route,
the same page is ready in 0.3 s and idle at 1.2 s, keeps its same-origin URLs,
and `bin/rails s` and `bin/vite dev` run as on the Mac. The alternative,
vite_ruby's `skipProxy`, sends the browser to port 3036 itself and fails on
Vite 6, which answers CORS for localhost origins only.

The template also sets `RAILS_DEVELOPMENT_HOSTS=.<domain>` and
`__VITE_ADDITIONAL_SERVER_ALLOWED_HOSTS=.<domain>` in `/etc/environment`, so
Rails and Vite accept the sandbox name as a `Host` header.

**The certificate.** `sbx new` runs `mkcert` on the Mac and makes a leaf
certificate for the sandbox's two names, the full one and the short one. The
CA's private key never leaves the Mac, so a sandbox cannot make a certificate
that the Mac trusts. The leaf goes into the sandbox over SSH, with the key
readable by Caddy's group only. `sbx rm` deletes the Mac's copy.

## The Mac talks to Proxmox with a scoped token

The CLI holds no root key. The setup runs host scripts in a root shell with a
password (`sbx setup` opens one shared SSH connection, so the password is
asked once). Daily work uses the Proxmox HTTP API (`sbxlib/pve.py`) with a
token that `host/40-api-token.sh` makes. The token belongs to the user
`sbx@pve`, which has four small roles:

| Path | Role | Rights |
|---|---|---|
| `/pool/<pool>` | SbxOperator | allocate, clone into, configure, start and stop, snapshot, destroy VMs in the pool; read the guest agent |
| `/pool/<templates pool>` | SbxTemplateUser | clone each template and read it; not change or destroy one |
| `/storage/<vm storage>` | SbxStorage | allocate disk space |
| `/sdn/zones/localnetwork/<agent bridge>`, `<personal bridge>` | SbxBridge | attach a network card to those two bridges, and no other |
| `/mapping/pci/<mapping>` (optional) | SbxMapping | use the GPU mapping |

`sbx setup` makes one token for each Mac (`cli-<Mac name>`), so a rotation on
one Mac does not stop the others. `sbx doctor` reads `/access/permissions` and
fails when the token has a right on any other path.

- The token lives in the macOS keychain, or off macOS in
  `~/.config/sbx/secrets/`. `config.toml` holds a command that prints it.
- The host's certificate is self-signed, and the CLI refuses to run with no
  verification: either the host's CA file, or a SHA-256 fingerprint pin. With
  a pin, the CLI checks the certificate before it sends the request.
  `sbx setup` uses the CA when the host address is in the certificate, and the
  pin otherwise.
- The token sees only its pool, so a VM ID that another guest holds is
  invisible in the resource list. The CLI asks `/cluster/nextid` for each
  candidate ID instead.
- The token reaches each template through the templates pool, so a new
  version needs no ACL of its own. A template from before named templates had
  an ACL on its own ID; `--adopt` moves it into the pool and removes that
  ACL.

## What `sbx setup` does

`sbxlib/hostsetup.py`:

1. It asks for the host, opens one SSH connection with a shared control
   socket, and runs `host/discover.sh` through it. That script prints JSON:
   the bridges, the storage, the guests, the routes, the addresses, the CA,
   the fingerprint and the certificate's names.
2. It reads the Mac's routes (`netstat -rn`, or `ip -4 route` off macOS) and proposes values for
   `host/local.conf`: the bridge of the default route, a free bridge pair, a
   subnet pair that collides with no route on either side, a free block of
   IDs, and a storage for VM disks (of a type that could make linked
   clones). A value that
   `host/local.conf` has already stays. When the gateway exists, every current
   value stays.
3. It copies `host/`, `gw/`, `template/`, `templates/`, `sbxlib/` and `sidecar/` to
   `/root/sbx/`, then runs each host script whose check fails: the bridges,
   the gateway, Tailscale. It stops at each manual step in the Tailscale admin
   console.
4. The templates: it adopts a template from before named templates, or asks
   which definitions to build, builds them, and sets `default_template`. Then
   it offers to build the `sidecar` template, which every agent sandbox needs.
5. It makes this Mac's token (`40-api-token.sh --emit`) and stores it in the
   secret store (the keychain, or a file off macOS), or keeps the stored one
   and applies the ACLs again.
6. It sets up the Mac and runs `sbx doctor`.

`--local-only` skips steps 2 to 4: it copies `/root/sbx/host/local.conf`, and the
local template definitions and components that this Mac lacks, from the host
instead, so the second Mac and the host agree.

## What `sbx new` does

`sbx new lab --profile agent --project ~/code/app --with rails-master-key`

```mermaid
sequenceDiagram
    autonumber
    box rgba(59,130,246,0.15) your machine
        actor you as 🧑‍💻 you
        participant cli as sbx CLI
    end
    box rgba(100,116,139,0.15) Proxmox host
        participant pve as Proxmox API
        participant gw as sbx-gw · dnsmasq
    end
    box rgba(34,197,94,0.15) trusted
        participant sc as 🛡️ sidecar
    end
    box rgba(245,158,11,0.15) untrusted
        participant vm as 🤖 sandbox
    end
    you->>cli: sbx new app --project <repo>
    cli->>cli: read .sandbox/ recipe, decide inputs,<br/>check the git token covers the repo
    cli->>pve: clone the sidecar template (its VLAN, 2 NICs)
    cli->>pve: clone the sandbox template (1 NIC on that VLAN)
    cli->>pve: start both
    sc->>gw: DHCP with the SANDBOX's hostname
    Note over gw: sbx-app.sbx.internal → the sidecar
    cli->>sc: policy, placeholder, real tokens (over SSH stdin)
    sc->>sc: sbx-sidecar-apply: firewall, proxy, expose API
    cli->>vm: SSH through the sidecar (port 22 is DNAT'ed)
    cli->>vm: placeholder credentials, Claude proxy settings
    vm->>sc: git clone via the proxy
    cli->>vm: run the recipe
    cli->>pve: snapshot "clean"
    cli-->>you: sbx-app is up
```

1. **Everything that can fail without a VM fails first.** The name, the
   project (its origin, branch and manifest), a decision for each input, the
   git access (for `personal`, the SSH agent must hold a key that GitHub
   accepts; for `agent`, the project's token must read each repository), the
   SSH key, the mkcert CA, and a free VM ID.
2. **Clone.** The template is `--template`, the manifest's `[recipe]
   template`, `default_template`, or the only one that is built; `sbx new`
   clones its newest version with `POST /nodes/<node>/qemu/<vmid>/clone`
   (`newid`, `name`, `pool`), and no `full` flag: Proxmox picks the kind of
   clone. On the reference host (LVM-thin) it makes a full copy, so a clone
   takes a minute or two and does not depend on its template. For `agent`,
   the sidecar is cloned first, from the `sidecar` template, under the next
   free id and the name `<hostname>-sc`.
3. **Configure.** The network card on the profile's bridge, cores, memory, the
   cloud-init user, `ip=dhcp`, the sandbox public key (URL-encoded inside the
   form body, which the API expects), and the tags `sbx`, the profile, the
   template, the expiry and the project. For `agent`: the card carries the
   sandbox's VLAN tag, the address is the static wire address with the sidecar as
   router, and the resolver is the gateway. The sidecar gets its two cards,
   the wire address, DHCP on the second, and the tags `sbx-sidecar` and
   `sbx-of-<hostname>`.
4. **Start** the sidecar, then the sandbox, and remove the old host keys of
   that name from the CLI's own `known_hosts`.
5. **Connect.** For `agent`: reach the sidecar first, by the address the guest
   agent reports on the sidecar network, on port 2222; write its policy, the
   per-sandbox secret and the real tokens over SSH stdin; run
   `sbx-sidecar-apply`, which registers the sandbox's name. Then poll dnsmasq
   for the name and connect to the sandbox by name alone (port 22 of the
   sidecar's address is the VM's). For `personal`: poll dnsmasq for the name;
   when the guest agent reports an address first, connect by address, wait
   for cloud-init, start the DHCP-hostname unit, and move to the name as soon
   as dnsmasq has it.
6. **Certificate.** mkcert on the Mac, two files into the sandbox over SSH,
   then `caddy` and `sbx-mirror` restart.
7. **The runtime layer.** The files that sbx owns in the VM come from the
   checkout, over the template's copies: the shell files, `sbx_mirror.py`,
   the recipe runner, `sbx-files` and `sbx-share`, `/etc/sbx/sandbox.env`
   and the notes for Claude Code. A fix to them reaches the next sandbox
   without a template build, and `sbx update` brings it to a sandbox that
   runs already ([The runtime layer](#the-runtime-layer-and-sbx-update)).
   This step comes after the certificate, because the notes name the scheme.
   In `sbx new`, the sidecar gets no refresh: its code comes from its
   template.
8. **Claude Code.** The Claude token goes into `~/.config/sbx/claude.env`;
   with `sidecar_claude = proxy`, the sidecar's base URL and the placeholder
   go there instead, and the token stays in the sidecar.
9. **Git access.** `user.name` and `user.email` go into the global git config,
   from `git_author_name` and `git_author_email`, or from `git config` on the
   Mac. For `personal`, the SSH agent is forwarded for the clones.
   For `agent`, the placeholder goes into `~/.git-credentials` for the
   sidecar's proxy, and every URL of the git host is rewritten to
   `http://<sidecar>:8080/github/`; the sidecar adds the token and the
   bound user name, and sends the request to the bound host (GitHub, GitLab;
   the `/github/` prefix is only a name). Without a
   sidecar, the token itself goes into `~/.git-credentials`, and git uses
   HTTPS for the host even for a URL in the SSH form.
10. **Clone the project** into `~/code/<project>`, with each `repo` input.
11. **Send the inputs** over the SSH channel, and add each path to
    `.git/info/exclude`.
12. **Run the recipe** with `sbx-recipe-run`.
13. **Snapshot** `clean`, for `agent`: the sandbox and its sidecar.
14. **herdr, Rex and the layout.** Add the sandbox to each app of
    `backends` (or `--backend`), and build the project's panes in each.
15. **Remote Control**, for `personal` with a terminal.

A plain agent sandbox, with its sidecar, takes a few minutes on the reference
host; most of it is the two clones and the sidecar's first boot.

## The runtime layer, and `sbx update`

A template caches the slow parts: the packages, the languages and the
images. The small files that sbx owns in a VM are the runtime layer
(`sbxlib/runtime.py`). `sbx new` and `sbx fork` write it, and `sbx update`
writes it again into a sandbox that runs already.

- One SSH call reads the state: the `sha256sum` of each file, and whether the
  sandbox has a certificate. A file that does not exist prints no line, so a
  new VM prints nothing.
- A file that sbx alone writes is replaced when its digest differs.
- A shell file can hold lines that a recipe appended. The update finds the
  longest version that sbx wrote at the start of the file. It replaces that
  version and keeps the rest. The known versions are this checkout's, the
  ones in its git history, and the copy of what sbx last wrote, in
  `~/.local/state/sbx/shell-base/`. The copy matters when you make a sandbox
  from a checkout with uncommitted changes: no git history holds that
  version. A file that starts with no known version was changed in the
  middle: it stays, and the update names it. `sbx new` replaces the
  template's copies whole, because nothing was added yet.
- The notes are a block between two markers in `~/.claude/CLAUDE.md`. The rest
  of the file stays.
- Then each changed file is written, and only the services whose files
  changed restart: `sbx-mirror` and `sbx-files`. An unchanged `sbx-files`
  that is stopped stays stopped, because the user may have stopped it.
- The sidecar's three scripts are compared in the same way. A change runs
  `sbx-sidecar-apply`, which renders the firewall again and restarts the
  proxy.

**sbx-files.** A systemd user unit runs Caddy as `dev` on `127.0.0.1:7777`,
with `~/share` as its root. It is a loopback listener like any dev server, so
`sbx-mirror` gives it https on the routed address, and the firewall does not
change. Three details matter:

- It runs as `dev`, not in the system Caddy. `sbx-share` puts links in
  `~/share` that point into the home directory, and the system Caddy cannot
  read there.
- Its site address is `:7777` with `bind 127.0.0.1`. A site address with a
  host matches the `Host` header, and the mirror passes the browser's `Host`,
  which is the sandbox's name.
- It has no admin API (`admin off`), because the system Caddy holds port 2019.

**The notes.** `template/files/claude-notes.md` holds sections between
`<!-- if:<flag> -->` and `<!-- end -->`. The flags come from the profile and
the settings: `agent` or `personal`, `sidecar`, `proxy`, `ask` and
`ask-proxy`. A `{{name}}` placeholder takes the sandbox's own value.

## SSH

`sbx setup` writes a `Host sbx-*` block (`~/.config/sbx/ssh_config`) with
`HostName %h.<domain>`, the sandbox key with `IdentitiesOnly`, the CLI's own
`known_hosts`, and `ForwardAgent no`. The CLI itself runs `ssh -F /dev/null`
with every option explicit, because that block also matches the full name and
would append the domain twice. `known_hosts` is keyed by the full name, and
the CLI's `HostKeyAlias` is the same, so `sbx rm` removes the one entry.

With `ssh_agent` set (the key is in 1Password), the private key is not a
file. OpenSSH picks an agent key by its public half when `IdentitiesOnly yes`
is set and `IdentityFile` names a `.pub`. So the block, and the CLI's argv,
use `IdentityFile <ssh_key>.pub` plus `IdentityAgent <socket>`. The CLI must
say `IdentityAgent` itself: `-F /dev/null` hides the user's own ssh config,
and without it only `$SSH_AUTH_SOCK` counts.

`IdentityAgent` also changes what `ForwardAgent=yes` forwards, because ssh
points `SSH_AUTH_SOCK` at the `IdentityAgent`. A personal sandbox would then
get 1Password, not the agent that the git preflight checked. So with
`ssh_agent` set and forwarding on, the CLI passes
`ForwardAgent=<$SSH_AUTH_SOCK>`, an explicit path (OpenSSH 8.2 or later), and
falls back to `yes` when the variable is unset. The cloud-init `sshkeys`
parameter gets the same `.pub` as before, so a VM does not know which way the
Mac holds the key.

## herdr, Rex and the pane layout

A sandbox can be in two terminal apps on the Mac, alone or both at once
(`sbxlib/backends.py`). `backends` in `config.toml` names the default set, and
`--backend` names it for one sandbox. Each app's own list is the only record:
`sbx rm` and `sbx layout` ask each app whether it has the sandbox. Both apps
reach the sandbox through its SSH config alias, `sbx-<name>`.

herdr on the Mac keeps "saved machines": one window, a sidebar with Local and
each SSH machine. `sbx new` runs `herdr machine add sbx-<name>`, and `sbx rm`
removes the machine. herdr starts its server side itself; the template holds
the binary. Sheprd, the herdr app, shows the same machines, and it shows an
agent as a chat through `sheprd-acp` in the sandbox
([The templates](#the-templates) explains its install).

Rex keeps "hosts" in your home server, so the Mac app and the phone app see
the same list. sbx adds no host. The Mac app (Rex 1.0) shows only the hosts
that it added itself: a host from `rex hosts add` stays out of sight, and its
label blocks the app's own entry with the same name. So `sbx new` and `sbx rex`
check for `rex` in the sandbox and print its address, `ssh://dev@sbx-<name>`,
and you add it once in the app. The app copies the entry to the hosts list,
with a label that it chooses. sbx finds the entry by the label or by the
address, and `sbx rm` runs `rex hosts remove` with that label. The address
names the user, because the app wants one in each `ssh://` address.

The CLI is inside the app bundle (`sbxlib/rex.py` finds it). Over SSH, Rex
starts the sandbox's own server on the first connection. The template core
installs the package with `template/files/install-rex.sh` and starts nothing.
So no two clones of a template share a server identity. In a sandbox from an
older template, sbx sends the same script over SSH and runs it as root:
`sbx rex` does, and `sbx new --backend rex` does before the 'clean' snapshot.
The pane layout reaches that server by the address
(`rex -S ssh://dev@sbx-<name>`), so it needs no entry in the app.

`sbxlib/layout.py` builds `.sandbox/herdr.toml` with no window open. One
build drives two drivers:

| | herdr (`herdr --machine sbx-<name>`) | Rex (`rex -S sbx-<name>`) |
|---|---|---|
| the layout | a tab in the focused workspace | a session of its own, with one window, both named after `tab` |
| `--replace` | closes the tab | kills the session |
| a split | `pane split --ratio`: the share that the ORIGINAL pane keeps | `split --ratio`: the NEW block's share, in whole percents |
| a command | `pane run`, or `pane send-text` | `send` on stdin, then `send-key enter` |
| the check | `pane layout`: rectangles in cells | `window inspect`: rectangles as fractions |

The build computes each split as the share that the original pane keeps, from
what remains of the row or the column; the Rex driver converts. A remote
pane's `--cwd` is taken as given in both apps, so the CLI passes absolute
paths. After the build, sbx reads each pane's rectangle and warns when a pane
is not where the grid said. The herdr-spreader plugin cannot make such a grid:
it splits each pane from the one made just before it.

Rex resumes Claude Code in a pane by itself when it restores a session. The
resumer of `sbx autostart` therefore skips a session whose process had
`REX_BLOCK` in its environment; the tracker records that mark.

A pane's shell starts inside the project with no `cd`, so nvm's `cd` hook has
not chosen its Node. The template's `~/.zshrc` therefore ends with one `cd .`.
mise's shims need no hook: they read the version files at each call.

## The portal

`sbx web` (`sbxlib/portal/`) starts a web server that uses the standard
library only. The page is static files with no build step. It loads nothing
from outside the portal, except the shared files of the sandboxes (see "The
Shared files page" below).

**Reads and changes.** A read calls `sbxlib` directly and returns JSON. A
change runs `bin/sbx` as a job (`jobs.py`): a child process whose output the
Activity page keeps. The portal therefore uses the CLI's own checks and error
texts, and cannot drift from the CLI. The fast Proxmox calls that the CLI has
no command for are jobs too: power, the expiry tag, and a snapshot delete. A
command that needs a terminal opens in Terminal.app through `osascript`. That
is each command that needs the host's root password or a sign-in in the
browser. Only the commands in a fixed list open there.

**One job for each sandbox.** A second job on the same sandbox is refused
until the first one ends.

**Secrets.** A job's command line holds no secret. A token that the user
pastes goes to the child's stdin (`--stdin`). The portal checks that a token
is in the keychain without `-w`, so it never reads the value. It shows a
binding of kind `value` as "a literal value" and never reads it.

**The locks.** The portal can make and destroy VMs, so a page on another site
must not drive it. The server has four locks:

1. It listens on `127.0.0.1` only.
2. Each request needs the session token. `sbx web` makes a new token at each
   start and prints a link that holds it. The first visit turns the token into
   an `HttpOnly`, `SameSite=Strict` cookie.
3. The `Host` header must be `127.0.0.1:<port>` or `localhost:<port>`. This
   lock stops DNS rebinding: a hostile name that resolves to `127.0.0.1`.
4. A change needs the portal's own `Origin` and a JSON body. A form on another
   site can send neither.

The Content-Security-Policy permits the portal's own script and style only.
The page puts each text from the server into the DOM as text, never as HTML.

**The Shared files page** (`sbxlib/shares.py`) lists the `~/share` folder of
each running sandbox, with one SSH call each. An agent writes what is in that
folder, and it can change what its sandbox prints. So the portal applies
these rules:

- **The portal checks each entry.** It drops a name with a `/`, a control
  character or a leading dot, which `sbx-files` does not serve. It makes each
  address itself, from the name.
- **The browser loads a file straight from the sandbox.** The policy lets
  port 7777 of the sandboxes' domain into an `<img>`, a `<video>`, an
  `<audio>` and a frame, and into nothing else. A script, a style or a fetch
  from there is still refused.
- **A page shows in a sandboxed frame.** The frame has
  `sandbox="allow-scripts"`, so the page runs in an origin of its own. It has
  no forms, no popups and no top navigation, and it cannot reach the portal's
  window or its cookie. A dialog over the frame names the sandbox and the
  address, so the page does not pass for the portal.
- **A text comes over SSH.** A browser downloads a `.csv` or a `.md` that a
  frame opens, so the portal reads the first 256 KB with `head -c` and shows
  it as text.
- **A PDF opens in a tab of its own.** A browser shows no PDF in a sandboxed
  frame, and the portal does not frame one without the sandbox attribute.

**A template import** has two steps. The first step returns the full text of
each file. The second step writes the files only when their digest is the
digest of the files that the user reviewed.

**The Upgrades page** (`sbxlib/upgrades.py`) reads and changes nothing:

- **The pins of each template.** A component setting with a known source of
  releases (`PINS`) is compared with the newest release. The value comes from
  the definition, else from the component's `: "${SBX_X:=default}"` line. Odin's
  `wgpu_version` is compared with the wgpu-native release that `vendor/wgpu`
  of its Odin binds to (`BINDINGS_VERSION_STRING`), not with the newest one.
  A pin that is behind gets the TOML lines to put in the definition.
- **Each running sandbox.** One SSH call reads the versions of its tools and
  `/etc/sbx/template`. The template's fingerprint there tells whether the
  sandbox comes from the definition as it is now. `runtime.apply(check=True)`
  is the check of `sbx update --check`. `sheprd-acp` prints no release, so its
  install script writes it to `~/.local/state/sbx/sheprd-acp-version`.
- **This Mac.** herdr, and this checkout against its upstream branch as the
  last `git fetch` saw it. The page runs no fetch.

The newest releases come from public pages: the redirect of a GitHub
repository's latest-release page (it has no API rate limit), a raw file of an
Odin tag, go.dev's list, and Claude Code's release channel. Each request is a
plain GET with no account and nothing of the user's. `portal/upgrades.json`
keeps each answer for six hours, and a failure for ten minutes. "Check again"
ignores the file.

**The Exposure page** (`sbxlib/exposure.py`) reads and changes nothing. For
each sandbox, Proxmox and the settings tell where the Claude token and the
git tokens are (the rules of [security.md](security.md#how-secrets-are-handled)),
and how many snapshots it has. One SSH call to each running sandbox reads a
full claude.ai login (`claude auth status`, with the token variables unset, as
`sbx remote-control` reads it), the Remote Control server, the ports that the
tailnet reaches, and the items in `~/share`. When previews are set up, the
page asks Cloudflare which hostnames each sandbox publishes. Each finding gets
a level: a claude.ai login in an agent sandbox is high; a login in a personal
sandbox, a public preview, or a token in an agent VM is medium.

**The memory card** (`sbxlib/guesttop.py`) shows what uses the memory of a
sandbox. A hover on a memory bar opens it, and the System tab shows it too.
The portal sends `guesttop.py` to the sandbox over SSH on stdin, and runs
`guesttop.py mem 2 300` with `sudo -n python3`. The file therefore uses the
standard library only. The program prints a reading at once, then one each
two seconds, and the card shows each reading. The stream works as the stream
of the CPU card (below). When `sudo` needs a password (exit 1) or does not
exist (exit 127), the command runs the program again as the user. Any other
exit ends the command, so a stream that the portal closes does not start
again. The same file runs the CPU card. The program reads `/proc`:

- **The size of each process** is its PSS. A page that processes share counts
  once, split among them, so the sizes add up. As root, the program reads the
  PSS of every process. Without sudo, it reads the RSS of the processes of
  other users, and the card marks those sizes with `≈`.
- **The groups.** A docker container is one item; its cgroup gives its ID, and
  `docker ps` gives its name. A process outside a container is grouped by its
  program. An interpreter (node, python, ruby) is grouped by its script too.
- **No command line leaves the sandbox.** A command line can hold a secret, so
  the program reports a base name only, and never the code of `-c` or `-e`.
- **The totals** come from `/proc/meminfo`, and the pressure comes from
  `/proc/pressure/memory` (PSI).

When the Proxmox figure is well above the guest's, the card says so. The
portal checks each value that the sandbox returns, because an agent can change
what its sandbox prints. The page does not redraw a list while a card is open.
The System tab stops its stream when another page opens.

**The memory and disk bars** (`sbxlib/portal/gueststats.py`) show the guest's
own figures. Proxmox computes a VM's `mem` as `total_mem - free_mem` of the
balloon driver. `free_mem` is the guest's MemFree, so Proxmox counts the page
cache as used. Proxmox 9.2 reports no figure without the cache. The guest
agent can read `/proc/meminfo` only with `VM.GuestAgent.FileRead`, and that
privilege would let the token read every file in every VM, the sidecars too.
Proxmox does not know how full a VM's disk is either. So the portal reads
`/proc/meminfo` and `df /` over SSH, in one command:

- **In use** is `MemTotal - MemAvailable`. The cache is `Cached + Buffers +
  SReclaimable - Shmem`, and the bar shows it as a pale part.
- **The disk** is the root file system. Its use in percent is
  `used / (used + avail)`, as `df` counts it: the blocks kept for root are not
  free for the user. A stopped sandbox shows the size of its disk instead.
- **One connection per sandbox.** The reads share one SSH connection
  (`ControlMaster`, kept for two minutes), so a read is a new channel, not a
  new login in the sandbox's journal.
- **No wait.** A request gets the last answer at once and starts a new read
  when the answer is older than 15 seconds. Only the first read of a sandbox
  holds a request, for three seconds at most. Until a sandbox answers, its bar
  shows the Proxmox figure.

Proxmox keeps the history of its own figure only. The memory chart of a
sandbox therefore names the guest's figure, and says that its line is the
Proxmox figure, with the cache.

**The disk card** opens on a hover on a disk bar, and the System tab shows it
too. It is one scan, not a stream: it reads the whole disk, and the disk
changes slowly. The portal runs `guesttop.py disk` with `sudo -n`, with the
fallback of the memory card. The program:

1. Runs `du -x -0 -B1 --max-depth=8 /` with `nice -n 19` and `ionice -c 3`,
   so the scan yields to the work in the sandbox. `-x` stays on the root file
   system, and `-0` keeps a file name with a new line in it whole.
2. Runs `docker system df` at the same time, for the images, the containers,
   the volumes and the build cache, each with what a prune can free.
3. Splits the biggest folder again and again (`split_folders`): a folder of 5%
   of the used space or more, when one subfolder holds 20% of it or more. A
   split gives the subfolders, each file of 1% of the used space or more, and
   the rest of the files in the folder. So a build cache that is spread over
   many small folders stays one item, and the list shows, for example,
   `~/code/myapp/node_modules` and not `~/code`. `node_modules`, `.git`, a
   virtual environment, `/usr` and Docker's store are never split. Each byte
   is in one item, so the items add up to the scan.

The portal keeps a scan for five minutes, and one scan of a sandbox runs at a
time: a second request waits for it. "Measure again" scans again, unless a
scan is younger than ten seconds. A scan that takes more than four minutes
fails. The page shows the age of the scan and its time.

**The CPU card** opens on a hover on a CPU bar, and it changes once a second.
CPU use is a difference between two readings, so the sandbox sends a stream:

1. The page opens an `EventSource` on `/api/sandboxes/<name>/cpu`.
2. The portal runs `guesttop.py cpu 1 300` in the sandbox, on the shared SSH
   connection of the memory bars. It needs no `sudo`, because
   `/proc/<pid>/stat` is readable by every user. The journal therefore gets no
   line for each reading.
3. Each second, the program reads the ticks of each process (by pid and start
   time) and `/proc/stat`, and prints one JSON line. A share is a part of all
   the CPUs of the sandbox, so the shares add up to the sandbox's CPU use. The
   groups are the groups of the memory card. A kernel thread shows as ps shows
   it, for example `[kworker]`.
4. The portal checks each line, and sends it as a server-sent event
   (`server.py`, `_stream`). The stream ends with an event that holds `end` or
   `error`, and the connection then closes.
5. When the card closes, the page closes the `EventSource`. The next write of
   the portal fails, so the portal stops the SSH client
   (`Runner.lines(...).close()`). The program in the sandbox then fails on its
   next line and exits. It also stops by itself after five minutes.

## Claude Code

**The subscription token.** `sbx claude-token` runs `claude setup-token`,
which prints a token valid for one year. The secret store holds the one
master copy (`sbx-claude-token`), and `~/.config/sbx/claude-token.toml`
records its date. `sbx new` writes `export CLAUDE_CODE_OAUTH_TOKEN=...` into
`~/.config/sbx/claude.env` in a personal sandbox, and `~/.zshenv` reads that
file in every shell. An agent sandbox with the proxy (the default) gets the
sidecar's base URL and its placeholder there instead; the token goes to the
sidecar, and `sbx claude-token` updates it there with
`sbx-sidecar-apply --claude-token`. The token does not refresh itself. A copy of the Mac's own
Claude login would be no better: Claude Code replaces the refresh token when it
uses it, so copies on several machines sign each other out.

**Remote Control** needs a full claude.ai login. It refuses the
inference-only token. So each sandbox signs in once: the CLI starts
`claude auth login` in a tmux session in the sandbox, opens the URL on the
Mac, and types the pasted code into the sandbox. The server runs as a systemd
user service in tmux, logs to `~/.local/state/sbx/remote-control.log`, and
needs no inbound port. The CLI first writes the answers to two one-time
dialogs into `~/.claude.json`: the workspace trust and the Remote Control
consent. A full login carries `org:create_api_key` among its scopes, which is
why an agent sandbox gets one only through `sbx remote-control --allow-agent`.
Before each start, the CLI and the portal show `remotecontrol.risks()`, and
the user types the sandbox's name. No option skips the question, so a script
or an agent cannot start Remote Control; the portal's API refuses a start
without `confirmed`. `--off` stops the server, runs `claude auth logout`
without the proxy's variables, deletes `~/.claude/.credentials.json` if it
stays, and reports failure unless the file is gone.

**Resume after a reboot** (`sbx autostart`, `sbxlib/sessions.py`). Claude Code
writes `~/.claude/sessions/<pid>.json` for each running process: the session
id, its folder, its name, and its Remote Control id. The file can outlive its
process, so a session is live only when `/proc/<pid>` exists with the start
time (field 22 of its `stat`) that the file records; a reused pid has another.
A user timer records the live ones every minute, and skips a tick while the
machine shuts down (`/run/nologin`), so a shutdown never empties the list. At
boot a oneshot user unit waits for the network, then resumes each recorded
session that is not live, in a tmux server of its own (`-L sbx-resume`): the
unit stays active after it ran, so systemd leaves that server alone, and a
restart of the Remote Control server's tmux cannot take it down. At boot
Proxmox starts the gateway first (`startup: order=1`), then the guests with
`onboot` and no order, by id, so a sandbox may come up seconds before its
sidecar; the resume waits for the network. The CLI sets `onboot` only: a start
order needs `Sys.Modify` on the whole host, which the token must not have.

```mermaid
sequenceDiagram
    box rgba(100,116,139,0.15) Proxmox host
        participant px as Proxmox
        participant gw as sbx-gw
    end
    box rgba(34,197,94,0.15) trusted
        participant sc as sidecar
    end
    box rgba(245,158,11,0.15) sandbox with sbx autostart
        participant rc as Remote Control server
        participant res as sbx-claude-resume
        participant trk as sbx-claude-track
    end
    Note over trk: while running: every minute, the live<br/>sessions → claude-sessions.json
    Note over px,trk: ⚡ the host restarts
    px->>gw: start (order 1)
    px->>sc: start (onboot)
    px->>rc: start the sandbox (onboot)
    sc->>gw: DHCP: the sandbox's name comes back
    rc->>rc: the server comes back (a user service)
    res->>res: wait for the network (up to 3 min)
    res->>res: for each recorded session not live:<br/>tmux -L sbx-resume · claude --resume <id><br/>--remote-control (full login) or in a terminal
    trk->>trk: from 2 min: record again
    Note over res: A session you ended was dropped from the list<br/>within a minute, so it is not resumed.
```

## sbx fork

`sbx fork <name> <new-name>` (`cmd_fork`) copies a running agent sandbox. The
original is only read: a snapshot of it (with the guest agent's file-system
freeze, so a database in the copy recovers as after a power cut), a FULL
clone from that snapshot, and the removal of that snapshot. A test holds the
command to exactly those three calls on the original.

- **A fresh sidecar, not a copy.** The sidecar holds nothing worth copying,
  and a copy would share its machine id, and with it its DHCP lease. The new
  one is cloned from the `sidecar` template on a new VLAN, with a new
  placeholder secret, and gets the current `sidecar/` files from the
  checkout.
- **Its own name.** The copy has the original's `/etc/sbx/sandbox.env` and
  notes. The runtime layer writes them again with the copy's name, and keeps
  the lines that a recipe appended to the shell files.
- **The copy is cleaned in quarantine.** It boots with the original's full
  claude.ai login on its disk and its Claude services enabled. With the
  internet, it would refresh that login and sign the original out. So the new
  sidecar starts in quarantine (`SBX_SIDECAR_QUARANTINE=1`: a drop of
  everything from the sandbox, while port 22 still comes in by DNAT). Over
  SSH, sbx disables Remote Control, the resume and the tracker, stops every
  `claude`, deletes `~/.claude/.credentials.json` and the session list,
  stops Rex and deletes `~/.local/state/rex` (its `host-id` is the original's
  server identity, and its sessions would come back), and makes a new
  machine id. Then it writes the new placeholder into the Claude
  and git settings and lifts the quarantine.
- **cloud-init does the rest.** The new name gives the clone a new
  cloud-init instance, which sets the hostname and makes new SSH host keys.
  Proxmox gives the clone new MAC addresses.

The copy's tags keep the profile, the template and the project, add
`sbx-fork-of-<name>` and the copy's own expiry, and drop the original's
autostart; `onboot` is 0.

## Previews behind Cloudflare Access

`sbx publish` (`sbxlib/previews.py`) puts a port of an agent sandbox at
`https://<label>.<preview_zone>`. The pieces:

- **One tunnel per sandbox**, named after it and remotely managed: its routes
  (ingress) live at Cloudflare, and only the CLI sets them, with an API token
  that stays in the Mac's secret store. The sidecar runs `cloudflared` with
  that tunnel's connector token alone, which reaches it over SSH stdin
  (`sbx-sidecar-apply --tunnel-token`), so a compromised sidecar cannot add a
  hostname or point one elsewhere.
- **The route** goes to the VM on the pair's wire, `<sidecar_link>.2:<port>`,
  through the port mirror: https when the sandbox has a certificate (with no
  verification on that one private hop), http otherwise or with `--plain`.
- **Access comes first.** A wildcard Access application for `*.<zone>`, with
  the policy `me`, exists before any hostname. A hostname with other policies
  (`previews.toml`, one `--policy` each) gets an application of its own, which
  Cloudflare prefers because it is more specific. That application carries
  `me` first, then the others, so you keep your access to each preview. A
  policy names emails and email domains only, so a Bypass or an "Everyone"
  rule cannot be written. Each named policy is one reusable Access policy,
  `sbx: <name>`, so a change to its emails applies to each hostname that
  carries it.
- **The order is the safety:**

```mermaid
sequenceDiagram
    autonumber
    box rgba(59,130,246,0.15) your machine
        participant cli as sbx publish
    end
    box rgba(100,116,139,0.12) Cloudflare API
        participant acc as Access
        participant tun as Tunnel
        participant dns as DNS
    end
    box rgba(34,197,94,0.15) sidecar
        participant cfd as cloudflared
    end
    cli->>acc: wildcard app *.zone with policy "me" (made once)
    cli->>acc: an app for this hostname (only with --policy)
    cli->>tun: tunnel of this sandbox, route host → VM:port
    tun-->>cli: connector token of that tunnel only
    cli->>cfd: token over SSH stdin, start the service
    cfd->>tun: outbound connection
    cli->>dns: CNAME host → tunnel (last)
    Note over acc,dns: Access before the route, the route before the name:<br/>no moment exists when the hostname is public.
```

**Who may open a hostname changes alone.** `sbx publish` with the port and
the label of a published hostname, and the same service, changes the
hostname's Access application and nothing else: no route, no DNS record, no
token to the sidecar, so `cloudflared` keeps running for the other hostnames.
`sbx previews --sync` puts the emails of `previews.toml` into each `sbx: <name>`
policy that Cloudflare has; it makes no new one.

**The portal's Previews page** reads every hostname of every `sbx-` tunnel with
one listing of the Access applications (`Previews.all_published`). A change
runs the CLI as a job: `sbx publish ... --policy` for who may open a hostname,
`sbx publish ... --off` to withdraw it, and `sbx previews --sync` after the page
writes `previews.toml`. The page writes the file with the checks of
`load_policies`, and refuses to remove a policy that a published hostname
carries. The portal itself is never published: it listens on `127.0.0.1`, and
the Cloudflare token stays in the Mac's secret store.

`--off` removes the DNS record first, then the route, then the hostname's
Access application; the last hostname takes the tunnel with it. `sbx rm`
withdraws a sandbox's previews before it destroys the VMs, and `sbx gc` those
of a sandbox that is gone. The token file on the sidecar and the enabled
`sbx-cloudflared` service bring the tunnel back after a reboot; the app in the
sandbox must be started again.

## The templates

A setup has one template for each kind of project. Each one comes from a
**definition** (`templates/<name>.toml`, or `templates/local/<name>.toml`,
which wins) that names its **components** (`template/components/*.sh`, or
`template/components/local/`) and their settings. [templates.md](templates.md)
is the user's guide; this section is the mechanism.

**The definition parser** is `sbxlib/templates.py`. It imports nothing else
from sbxlib, so the host runs it as a script during a build
(`python3 sbxlib/templates.py env <name>`), and the Mac and the host read a
definition the same way. It checks the definition: each component exists,
appears once, and comes after the components that its `# requires:` line
names; each settings table belongs to a listed component or to `node` or
`docker`. It turns a setting `[ruby] versions = [...]` into the build variable
`SBX_RUBY_VERSIONS`.

**The fingerprint** is a hash of the build variables, with the image's URL,
`provision.sh`,
`seal.sh`, the files in `template/files/`, and each component that the
definition lists. The build tags the template with it (`sbx-h-<hash>`), and
`sbx template list` compares the tag with the definition on the Mac. The three
files that `sbx new` refreshes from the checkout (`zshenv`, `zshrc`,
`sbx_mirror.py`) do not count, because a change to them needs no rebuild.

**Versions.** The managers own them, and each template caches them. mise reads
`.ruby-version`, `.tool-versions` and `mise.toml`, nvm reads `.nvmrc`, and Go
downloads the toolchain that `go.mod` names, so a project always gets its own
versions. mise downloads a precompiled Ruby from `jdx/ruby` when one exists, and
verifies its attestation. It compiles a Ruby that has no such build. A `ruby`
shim installs a missing version at its first call. `sbx versions`
scans the registered projects, groups them by the template that their
sandboxes use, and `--write` saves each group in `templates/local/versions.toml`.
A build adds those after the definition's own versions, so the definition's
first version stays the default.

**What is in a template.** The definition's image (Ubuntu 26.04 by default,
Debian 13 for `debian` and `sidecar`) and the **core**, which every template
has unless its definition is `bare`:

- build tools, shells (zsh, tmux), and command-line tools (jq, ripgrep, fd,
  fzf, direnv, gh, aws);
- the OpenSSL, zlib and ffi headers that most native builds need;
- Docker with compose (from Docker's repository for the image's
  distribution), Caddy, and the Docker images of `[docker] images`;
- Node through nvm, with yarn and pnpm, at the versions of `[node] versions`;
- Chrome through `agent-browser`, with Playwright's system libraries;
- Claude Code, herdr and Rex (`template/files/install-rex.sh`; no Rex server
  runs in the template);
- Auto Title, a herdr plugin that names the tabs and panes (below);
- `sheprd-acp`, the chat program of Sheprd, in `~/.local/bin`
  (`template/files/install-sheprd-acp.sh`, below);
- oh-my-zsh, as a plain clone in `~/.oh-my-zsh`;
- `sbx-mirror`, the DHCP-hostname unit, `sbx-recipe-run`, and a `~/.zshenv`
  that loads `nvm` and the PATH for every shell, including the
  non-interactive one of `ssh host command` and an agent's tool call;
- `/etc/sbx/template`: the template's name, fingerprint and components.

Then the definition's apt packages, and its components in order. A component
is sourced by `provision.sh` as root, with its helpers (`step`, `as_user`,
`$U`) and its error trap. It adds its commands to `CHECK_TOOLS`, and the final
check proves that each one is on the user's PATH in a non-interactive shell.

**oh-my-zsh.** Only `~/.zshrc` loads it, so a non-interactive shell and a
recipe do not have it. `sbx new` also writes that file into the sandboxes of an
older template. The file therefore falls back to the plain prompt when
`~/.oh-my-zsh` is missing, and the final check of a build starts an interactive
shell, because the fallback hides a bad install. The update check is off: a
rebuild updates oh-my-zsh, and the check can stop a new shell with a question.
The theme does not show the host, so `~/.zshrc` adds the sandbox's name to it.

**The AWS CLI.** The core installs version 2 from the zip that AWS publishes,
because the `awscli` packages of the distributions are older. It has no
credentials. A sandbox
has no metadata service, and the sidecar's firewall drops its address, so a call
with no key or no region waits 2 to 4 s for it. `/etc/environment` therefore
sets `AWS_EC2_METADATA_DISABLED=true`.

**sheprd-acp.** Sheprd is the herdr app on the Mac (it was Herdr GPUI). To
show an agent in a sandbox as a chat, it runs `sheprd-acp` there over SSH. It
looks in `~/.herdr/bin`, `~/.cargo/bin`, `~/.local/bin` and the PATH. The core
installs the latest release, and the script trusts Sheprd's update key, not
GitHub:

1. The release file holds `host-chat-manifest.json`, with the SHA-256 of each
   build, and an Ed25519 signature of it.
2. The script checks that signature with the public key that the Sheprd app
   embeds. The Herdr app from before the rename embeds the same key.
3. It checks that the manifest names the release, and that the build has the
   SHA-256 of the manifest.
4. Only then does it install the build. A failed check installs nothing and
   stops the build.

Sheprd makes the same check when it copies `sheprd-acp` to a host itself. The
script stays in `/usr/local/lib/sbx`, so `sh
/usr/local/lib/sbx/install-sheprd-acp.sh` in a sandbox updates the copy there.
No chat and no service starts in the template.

**Auto Title.** Sheprd's sidebar shows each agent by the name of its herdr tab
and pane. herdr itself names a tab only "1", "2". The herdr plugin Auto Title
(`kryptamine/herdr-auto-title`) renames each tab and pane after what runs in
it: the topic of a Claude session, a Git branch, or a process. It reads the
agent's terminal title or transcript, and it calls no model and no service. A
Sheprd chat does not need it: `sheprd-acp` gives the chat's tab the latest
prompt as its name.

- The core installs the plugin after herdr, with `herdr plugin install`. The
  install needs no herdr server, and the server starts the plugin when it
  starts.
- The build pins a release tag, so each rebuild gets the same plugin. The
  plugin's own install script checks the binary against the `SHA256SUMS` of
  that release. That check finds a damaged download only: the trust is in
  GitHub and the plugin's author, not in a key as for `sheprd-acp`.
- A plugin is not a command, so `CHECK_TOOLS` does not find it. The final
  check runs `herdr plugin list` and looks for the plugin by name.
- To move to a newer release, change the tag in `template/provision.sh` and
  rebuild. [usage.md](usage.md#tab-titles) gives the command for a sandbox
  from an older template.

The user `dev` has zsh, sudo with no password, `~/code`, and lingering on,
because herdr and an agent run for hours with no login session.

**How a version is built.** `host/30-template-build.sh <name>` loads the
definition through the parser, removes an earlier build VM of the same name
that failed (it stays up for its log until then), takes the first free ID in
the template range,
and names the VM `sbx-tpl-<name>-<date>`, tagged `sbx-template`,
`sbx-tpl-<name>`, `sbx-h-<hash>` and `sbx-building`. It makes the VM from the
cloud image (q35 and OVMF, so that a clone can take a PCIe GPU later), puts
the provision script, the components and the build variables into a cloud-init
snippet as a base64 payload, and starts the VM on the agent bridge. The build
variables go into `build.conf` through `write_build_conf` in `host/lib.sh`: one
`declare -p` line for each `SBX_` variable, by name. It proves
within three minutes that DHCP and DNS reached the VM, from the gateway's
lease file. Then it watches the provision through the guest agent: each new
log line, a failure marker, a warning after 15 quiet minutes, a stop after 45.
On success the VM seals itself (it deletes cloud-init's state, the machine ID,
the SSH host keys and the payload) and powers off. The host script then
removes the snippet, turns off the first-boot upgrade, converts the VM to a
template, drops the `sbx-building` tag, and moves it into the templates pool.

**Versions of a template, and their cleanup.** `sbx new` clones the newest
version of a name (by the date in the VM name). After each build, the host
script removes each OLDER version of that name that no VM uses any more. A
version is "used" only by a LINKED clone, whose disk names its base
(`base-<vmid>-disk-N`), which a search of
`/etc/pve/nodes/*/qemu-server/*.conf` finds. A full copy, which is what the
reference host makes, names no base and needs no template, so every older
version goes after the next build; the sandboxes keep running. That cleanup needs root, and runs over SSH as part of
`sbx template rebuild` or `sbx template prune`: the API token can still clone
and read templates only.

**A template file** (`sbx template export`) is TOML with one `[sbx_template]`
table: a format number, the name, the definition's text, the full text of each
local component (`[sbx_template.components.<name>] script`), and the SHA-256 of
each shared one (`[sbx_template.shared.<name>] sha256`). A text is a multi-line
literal string, which keeps a script readable, or a JSON-escaped string when it
contains `'''`. `import` plans every write before it makes one: a name that
exists with other content is refused unless `--force`, a missing shared
component is refused, and a shared component with another hash gives a warning.
It checks that the definition parses with the planned components in place,
through a shadow copy of the component directories, before it writes anything.

**A template from before named templates** carries only the `sbx-template` tag.
The CLI shows it as `default`, and each sandbox with no `sbx-tpl-*` tag counts
as its clone. `30-template-build.sh --adopt <vmid> <name>` renames and tags
it, moves it into the templates pool, and removes the old ACL on its ID.

`--finish <name>` attaches to a build VM that is already up.
`host/vm-diag.sh <vmid>` shows what a build VM is doing, through the guest
agent, because the host has no route to a sandbox subnet.

## The GPU

Three levels exist. The lowest level that does the job is the right one:

1. **Software Vulkan**, the default. Enough for a headless run of a wgpu
   application; too slow for a frame-time measurement.
2. **Shared Vulkan through virtio-gpu (Venus).** Experimental. Many sandboxes
   share the card, with no hardware encoder. It needs QEMU arguments that only
   root can set, so they belong in the template.
3. **Passthrough**, one sandbox at a time. A game stream needs this. The host
   console is dark while a VM holds the only GPU. Some cards do not reset after
   a VM stops; the `vendor-reset` module corrects that for many AMD cards. A
   token cannot name a raw PCI address, so root defines a PCI Resource Mapping
   once, and the token gets `Mapping.Use` on it.

Nothing at level 2 or 3 is scripted or tested.

## Traps

Each of these cost real time. Keep them in mind when you change the code.

| Trap | What happens | What to do |
|---|---|---|
| `*` as a Tailscale ACL source | includes approved subnet routes; every sandbox reaches every tailnet device | `autogroup:member` as the source; the nftables drop in a separate table |
| `WantedBy=multi-user.target` with `After=cloud-init.target` | an ordering cycle; systemd deletes the unit's job silently | `WantedBy=cloud-init.target`, `After=cloud-final.service` |
| a VM's first DHCP request | carries the image's host name (`ubuntu`), or none on Debian | ask again after cloud-init with `networkctl reconfigure`, not `renew` |
| the Mac's negative DNS cache | a name looked up too early stays unknown ~75 s | ask dnsmasq directly first |
| `HostKeyAlias %h` in ssh_config | `%h` is not expanded there; every sandbox shares one alias | no `HostKeyAlias`; key by the resolved name |
| a `Host sbx-*` block and a full name | the block matches the full name and appends the domain again | the CLI uses `-F /dev/null` |
| `set -e` and `trap ERR` inside a function | the trap does not run without `set -E` | `set -Eeuo pipefail` and an `EXIT` trap |
| GNU `install -d -o user a/b` | the missing parent `a` is made as root | name every level |
| `/run` | mounted `noexec`; systemd cannot start a script there | put the script under `/usr/local/lib` |
| `sysctl --system` in an unprivileged container | exits non-zero on keys it may not write | `sysctl -p <own file>`, and read the value back |
| dnsmasq `expand-hosts` in a container | reads `/etc/hosts`, where Proxmox writes `127.0.1.1 <hostname>` | `no-hosts` |
| nvm and `set -u` | nvm's functions read unset variables | never `set -u` in a script that loads nvm |
| rvm and `ssh host command`, on a template built with rvm | rvm runs `exec 6>&2`; a daemon started there holds the session's stderr, and ssh never returns | `~/.zshenv` closes fd 6 in a non-interactive shell |
| mise and `.ruby-version` | mise ignores the file unless a setting names Ruby | the `ruby` component sets `idiomatic_version_file_enable_tools` |
| mise's trust and a shim | a shim has no terminal in which to ask; a `mise.toml` with `[env]`, a template or a hook stops the shims with "not trusted", and `[tools]` alone needs no trust | the `mise` component sets `trusted_config_paths` to `~/code` |
| `qm destroy` | removes every ACL on the destroyed VM's path | apply the token's ACLs again after a template rebuild |
| Ubuntu and Chromium | AppArmor blocks unprivileged user namespaces: "No usable sandbox" | `kernel.apparmor_restrict_unprivileged_userns=0` |
| one machine ID across clones | one DHCP client ID, one address for every clone | an empty `/etc/machine-id` in the seal |
| a veth named `eth0` made in a container | collides with the container's own `eth0` | throwaway names, renamed on the move into a namespace |
| a probe harness written for bash, run by zsh | zsh does not word-split `$VAR`; every probe runs nothing | run it with bash; keep a control that must pass |
| `$HOME` in a systemd `ExecStart` | not expanded | the `%h` specifier |
| `script -c` and a zsh user | `script` runs the command through `$SHELL`, and zsh reads `~/.zshenv` again | `SHELL=/bin/sh` for `script` |
| `herdr machine add` from a tool | with a terminal on stdin and output in a pipe, herdr may ask a question nobody sees | run it with stdin closed; never let it fail the sandbox |
| `rex --ratio` | whole percents only; `66.67` is a usage error | round the new block's share |
| `rex send TEXT` | a TEXT that starts with `-` is read as an option | send the text on stdin |
| the first `rex -S` call to a sandbox | it starts the sandbox's Rex server over SSH, slower than Rex's 10 s default per request | `--timeout 60s` |
| a forwarded SSH agent and a key named in ssh config | the sandbox sees the agent only | `ssh-add --apple-use-keychain ~/.ssh/<key>` (plain `ssh-add` off macOS); the CLI checks before a VM exists |
| a Python f-string with `\"` inside `{}` | a syntax error before Python 3.12 | different quotes, or a heredoc |
| `set \| grep '^SBX_'` to save variables | a multi-line variable of another name has lines that start with `SBX_`; they pass the filter and overwrite the real values when the file is sourced | `declare -p` for each name from `compgen -v SBX_` |
| the VM id as a VLAN tag | `bridge vlan add ... vid 9150` says "Invalid VLAN ID": a VLAN id stops at 4094 | `Config.vlan_for`: the sandbox's place in the id range, from 2 |
| `a && b && c` as the last command of a loop, under `set -e` and pipefail | when the last item does not match, the failed chain becomes the loop's status, and the script stops | an `if` statement; `\|\| true` after a `grep` that may find nothing |
| GitLab's 301 from `/<repo>/info/refs` to `https://gitlab.com/<repo>.git/info/refs` | git follows the absolute URL past the proxy, and the sandbox's firewall stops it | the proxy rewrites a `Location` on the git host to a path under `/github/` |
| a 401 that names no auth scheme | git asks again with no credential, gets a second 401, and deletes the stored placeholder from `~/.git-credentials` | `WWW-Authenticate: Basic` on the proxy's 401 |
| `HTTPServer.server_bind` with no resolver in reach | asks DNS for its own name before it listens; the port refuses connections until the lookups time out | skip the lookup (`sidecar.py`), or wait for the socket, not a fixed time |
| "open" mode's DNAT of 1024-32767 | takes the sidecar's own 2222 and 8081 to the VM | return those two ports before any DNAT |
| a oneshot unit that starts tmux | systemd kills the tmux server when the unit exits | `RemainAfterExit=yes`, and a tmux server of its own (`-L`) |
| `startup` order through the API token | refused: needs `Sys.Modify` on `/` | `onboot` only; root sets the gateway's `order=1` |

## What is tested, and how

**Unit tests** (`python3 -m unittest discover -s tests -t .`, no
dependencies):

- the manifest parser, the path guard, the symbolic link refusal, the profile
  policy, and the bindings file;
- the order of API calls in `sbx new`; that a secret never appears in a command
  line or an API call; that the project's git token beats the global one; the
  late-name path; the herdr add and remove; the pane layout arithmetic;
- the API transport against a real local HTTPS server: the token header, the
  double encoding of `sshkeys`, the task wait, and that a wrong CA or a wrong
  pin stops the request before the token is sent;
- `sbx git-token` and `sbx claude-token`: the token reaches its consumer on
  stdin only, and a bad token stores nothing;
- the runtime layer (`tests/test_runtime.py`): a second `sbx update` changes
  nothing, lines that a recipe appended to a shell file stay, a file changed
  in the middle stays, the user's own `CLAUDE.md` text stays, and only the
  services whose files changed restart; `sbx-share` (`tests/test_share.py`);
- `sbx setup`: the values proposed for a new host, an existing host that keeps
  its values, the order of the host steps, `--local-only`, and the per-Mac token;
- `sbx doctor`: the token scope;
- the template definitions: every shipped preset loads, the settings become
  build variables, a local file wins, each mistake is refused, the derived
  versions come after the definition's own, the fingerprint follows exactly
  what goes into a template, bash reads the host entry point's output, and
  the core installs `sheprd-acp` only after the signature check, and Auto
  Title at a pinned release after herdr;
  `sbx template` passes the right steps to the host (`tests/test_template.py`);
- the template build's shell helpers, run under their own `set -euo pipefail`
  with a stub `pvesh` and `qm`: `build.conf` carries each value whole and
  nothing else, and the cleanup removes an unused old version, keeps one that
  a sandbox uses, and does not fail on a template from before named templates;
- the choice of the template in `sbx new`: the option, the manifest, the
  newest version, and a refusal with no VM made when it is not clear;
- the Rails example recipe against three kinds of application, with stubbed
  tools (`tests/test_rails_example.py`);
- the settings: the Python defaults equal `defaults.conf`, and
  `docs/reference.md` names every command and every key
  (`tests/test_docs.py`);
- the sidecar's handlers (`tests/test_sidecar.py`), with in-memory sockets
  and a fake upstream: the credential swap, the refusal of a wrong
  placeholder with a 401 that names Basic, that only the trusted side opens
  a port, and that an approval survives a restart;
- `sbx-sidecar-apply` and the bridge stanzas of `10-bridges.sh` with stub
  commands (`tests/test_host_scripts.py`);
- `sbx publish` against a fake Cloudflare API: Access before the route
  before the name, the policies file, and that the connector token reaches
  the sidecar on stdin only; several policies with `me` first; a change of
  who may open a hostname that touches Access only and leaves the sidecar
  alone; `sbx previews --sync`, which makes no new policy
  (`tests/test_previews.py`); the Previews page's routes, which refuse to
  remove a policy that a hostname carries (`tests/test_portal.py`);
- `sbx autostart`: the tracker's liveness rule, the resumer's commands, and
  that turning it on makes no power, rollback or delete call
  (`tests/test_sessions.py`);
- Remote Control, `--allow-agent` included, the question before each start,
  and the sign-out of `--off` (`tests/test_remotecontrol.py`; the portal's
  side in `tests/test_portal.py`);
- the Upgrades page: the order of versions, the pins with Odin's wgpu pair,
  the tools in a sandbox, and the cache of the release pages, with no network
  (`tests/test_upgrades.py`); the Exposure page: where the tokens are for each
  profile, the ports, and the level of each finding (`tests/test_exposure.py`);
  both routes in `tests/test_portal.py`; the memory card's groups, PSS and
  RSS, against a fake `/proc` (`tests/test_guesttop.py`), and its route
  (`tests/test_portal.py`); the memory bars' figures without the cache, the
  shared connection, and the old answer while a new read runs
  (`tests/test_gueststats.py`); the CPU card's shares, against a fake `/proc`
  that changes between two readings (`tests/test_guesttop.py`), its stream and
  its stop when the page goes away (`tests/test_portal.py`), and
  `Runner.lines` with a real child process (`tests/test_run.py`); the disk
  card's splits, leaves, home and Docker sizes against a fake `du`
  (`tests/test_guesttop.py`), and its route, its cache and its errors
  (`tests/test_portal.py`);
- the Shared files page: the probe against a real folder, the checks of each
  entry that an agent could print, and the text command
  (`tests/test_shares.py`); the routes and the policy that lets port 7777
  into an image or a frame only (`tests/test_portal.py`);
- the secret store (`tests/test_secretstore.py`).

**Behaviour tests** (Docker):

- `tests/run-guard-test.sh`: the gateway rules in network namespaces, with a
  control run for every refusal and a stand-in for Tailscale's accept rule.
  Run it after each change to `gw/nftables.conf.tmpl`.
- `tests/run-dns-test.sh`: the name mechanism with a real DHCP client. Run it
  after each change to `gw/dnsmasq.conf.tmpl`.
- `tests/run-mirror-test.sh`: the port mirror with a real Caddy.
- `tests/run-finish-test.sh`: `30-template-build.sh --finish` with a fake `qm`
  and the real seal script.
- `tests/run-sidecar-test.sh`: the sidecar (`sidecar/`) and the
  VLAN-per-sandbox wiring, against the real gateway rules, with a control for
  every refusal, "open" mode, git's way of sending a credential, and a
  restart of the service. Run it after each change under `sidecar/`.

**On the reference host,** by hand: the gateway, the template build, the
token, `sbx new`, the first-boot naming from the boot journal, the isolation
table of [security.md](security.md), the mirror from a real client, the herdr
sidebar, Remote Control, a private clone and a Claude prompt through a
sidecar, and a preview behind Access. [sidecar-rollout.md](sidecar-rollout.md)
has the dated record. Every
refusal was checked with a controlled pair: the same probe that must fail in
one profile must pass in the other. A refusal with no control proves nothing,
because a broken network refuses everything. `sbx doctor --isolation` now
repeats that pair on any setup.

**Not tested automatically**, because each one needs a real host:

- `template/provision.sh` and the components. A download URL or a package name can
  change.
- That Tailscale routes a subnet from an unprivileged container on your host.
- `sbx setup` against a real host (the unit tests use a fake host).
- GPU passthrough.

## The repository

```
bin/sbx                     the entry point (Python 3.11+, standard library only)
sbxlib/
  cli.py                    every command, the guide, the connect flow
  config.py                 the three settings layers
  hostsetup.py              sbx setup
  doctor.py                 sbx doctor
  pve.py                    the Proxmox HTTP API with the scoped token; tags
  vm.py                     ssh into a sandbox; resolves(); dns_has()
  manifest.py               the untrusted manifest parser and its guards
  inputs.py                 a decision for each input; the bindings file
  gittoken.py               sbx git-token
  claudetoken.py            sbx claude-token
  secretstore.py            the keychain, or files off macOS
  previews.py               sbx publish: Cloudflare tunnel, Access, DNS
  cfsetup.py                sbx cloudflare-setup: a fresh Cloudflare account for previews
  sessions.py               sbx autostart: track and resume Claude sessions
  remotecontrol.py          Remote Control (personal; agent with --allow-agent)
  projects.py               the project registry; the project tag
  versions.py               sbx versions
  templates.py              the template definitions; the host runs it during a build
  backends.py               which terminal apps a sandbox joins
  herdr.py                  herdr's saved machines
  rex.py                    Rex's hosts; finds the CLI in the app
  layout.py                 a project's .sandbox/herdr.toml panes, in herdr or Rex
  names.py                  the host name rules
  run.py                    one place that starts processes, replaceable in tests;
                            Runner.lines for a process that streams its output
  portal/                   sbx web: server.py (the locks), api.py (the routes),
                            jobs.py (the child processes), static/ (the page),
                            gueststats.py (the guest's memory and disk, for the bars)
  guesttop.py               the portal's memory, CPU and disk cards: runs in the sandbox
host/
  defaults.conf             the shared settings; local.conf.example
  lib.sh                    the loader, render(), confirm()
  discover.sh               prints what sbx setup needs to know about the host
  10-bridges.sh             the two bridges
  20-gw-create.sh           the gateway container, its config, Tailscale
  30-template-build.sh      a template version: build, --finish, --prune, --rm, --adopt
  40-api-token.sh           the scoped token: --rotate, --acl-only, --emit, --token-id
  vm-diag.sh                what a build VM is doing, through the guest agent
gw/
  dnsmasq.conf.tmpl         DHCP and DNS
  nftables.conf.tmpl        the guard tables and NAT
  setup.sh                  runs inside the container
templates/                  the shared template definitions; local/ is each person's own
template/
  provision.sh              the core, then the components, once, on the first boot
  components/               the optional parts that a definition lists
  seal.sh                   what must differ between clones is removed
  files/                    sbx_mirror.py and its unit, the DHCP-hostname unit,
                            sbx-recipe-run, zshenv, zshrc, Caddyfile; the runtime
                            layer's sbx-share, sbx-files.service, files.Caddyfile
                            and claude-notes.md
tailscale/policy.example.hujson
sidecar/
  nftables.conf.tmpl        the sidecar's boundary; sbx-sidecar-apply renders it
  sidecar.py                the credential proxy and the expose API
  sbx-sidecar-apply         renders the firewall, registers the sandbox's name
  sbx-sidecar.service, sbx-sidecar-apply.service, sbx-cloudflared.service
examples/rails/.sandbox/    a Rails recipe, manifest and pane layout
tests/                      unit tests and five Docker behaviour tests
docs/                       the documentation
```
