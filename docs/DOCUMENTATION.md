# KNTU PBX — Technical Documentation

This document covers how the KNTU PBX is built, deployed, configured and run. It describes what the repository does today, including what is broken. Every statement is taken from the files in this repository.

---

## Table of contents

1. [Overview](#1-overview)
2. [Architecture](#2-architecture)
3. [Repository layout](#3-repository-layout)
4. [Prerequisites](#4-prerequisites)
5. [Deployment with Ansible](#5-deployment-with-ansible)
6. [Container runtime](#6-container-runtime)
7. [FreeSWITCH configuration](#7-freeswitch-configuration)
8. [Custom call scenarios](#8-custom-call-scenarios)
9. [Operations](#9-operations)
10. [Extending the PBX](#10-extending-the-pbx)
11. [Security hardening](#11-security-hardening)
12. [Known issues & recommended fixes](#12-known-issues--recommended-fixes)
13. [Troubleshooting](#13-troubleshooting)
14. [Reference](#14-reference)
15. [Observability, automated tests & backup](#15-observability-automated-tests--backup)

---

## 1. Overview

KNTU PBX is a telephone exchange built on **[FreeSWITCH](https://freeswitch.org/)**. The design has three parts:

| Concern | Choice |
|---------|--------|
| Telephony engine | FreeSWITCH 1.10.x (container image `docker.io/safarov/freeswitch:latest`) |
| Runtime | Podman + podman-compose, one container, host networking |
| Configuration | Full XML config tree kept in Git (`config/freeswitch`) |
| Deployment | Ansible: a server-prep playbook and an idempotent-ish deploy playbook |

The FreeSWITCH config started as the stock **vanilla** configuration (demo users, demo dial plan, all the default modules). The project then adds its own changes on top:

- `vars.xml`: adds `disable_system_api_commands=true`
- `dialplan/default/00_pin_conference.xml` + `scripts/conf_entry.lua`: PIN-protected conference rooms **3000–3099** with moderators and *wait for moderator*
- `dialplan/default/01_sequential.xml` + `scripts/seq_contacts.lua`: sequential hunting of every extension, then voicemail
- `scripts/merge_to_conf.lua` + `dialplan/default/02_adhoc_conf.xml`: ad-hoc 3-way merge
- `dialplan/default/02_conference.xml`: dial-out "emergency meeting" (blast dial) on **3100**
- `dialplan/default/03_voicemail.xml`: voicemail after hunting, `*97` / `*98`
- `autoload_configs/cdr_csv.conf.xml`, `event_socket.conf.xml`, `logfile.conf.xml`: CDR format, event-socket ACL, log rotation

Everything else under `config/freeswitch` is upstream default config. `vars.xml.orig` holds the untouched original `vars.xml` for comparison. FreeSWITCH does not load it.

---

## 2. Architecture

### 2.1 Component view

```mermaid
flowchart TB
    subgraph CTRL["Control machine"]
        REPO["Git checkout<br/>config/freeswitch<br/>Ansible/"]
        ANS[ansible-playbook]
        REPO --> ANS
    end

    subgraph SRV["PBX server"]
        direction TB
        DIR["/opt/kntu-pbx-core/"]
        CMP["podman-compose.yml"]
        CFG["freeswitch/  (config tree)"]
        DIR --- CMP
        DIR --- CFG
        subgraph CT["container kntu_pbx_core — network_mode: host"]
            FS["freeswitch -nonat"]
            ETC["/etc/freeswitch"]
            FS --- ETC
        end
        CFG == bind mount ==> ETC
    end

    ANS -- "SSH (become: root)" --> SRV

    PH["SIP phones / softphones<br/>(users 1000–1019)"] -- "SIP :5060<br/>RTP :16384-32768" --> FS
    WEB["WebRTC clients"] -- "WS :5066 / WSS :7443<br/>Verto :8081/:8082" --> FS
    TRK["SIP trunk / carrier"] -- "SIP :5080" --> FS
    ADM["Admin (fs_cli)"] -- "podman exec" --> FS
    CALLS["kntu-pbx-calls<br/>call states, hold / resume"] -- "ESL 127.0.0.1:8021" --> FS
```

### 2.2 Why host networking

SIP signalling carries IP addresses and ports inside the message body (SDP). A thousand RTP ports also have to be reachable. With `network_mode: host`, FreeSWITCH sees the server's real IP addresses, so `local_ip_v4` resolves correctly. No port mapping or Podman NAT sits in the media path. The cost: **every port FreeSWITCH opens is open on the host**, including the event socket (see [§11](#11-security-hardening)).

### 2.3 Deployment flow

```mermaid
sequenceDiagram
    autonumber
    participant Op as Operator
    participant L as Control machine (localhost)
    participant S as PBX server
    participant P as Podman

    Op->>L: ansible-playbook deploy_pbx.yml
    L->>S: dnf install podman podman-compose tar gzip
    L->>S: mkdir /opt/kntu-pbx-core
    L->>S: stat podman-compose.yml
    alt compose file already exists
        L->>P: podman-compose down
    end
    L->>L: tar -czf /tmp/freeswitch_config.tar.gz config/freeswitch
    L->>S: unarchive → /opt/kntu-pbx-core/freeswitch
    L->>S: copy podman-compose.yml
    L->>P: podman-compose up -d (pulls image if needed)
    L->>P: podman ps -f name=kntu_pbx_core
    P-->>Op: container status (debug output)
```

---

## 3. Repository layout

```
kntu-pbx/
├── .gitignore                         # ignores *.retry, ansible.log, secrets.yml, *.key, *.pem, .env
├── README.md
├── docs/DOCUMENTATION.md              # this file
├── docs/DEMO.md                       # live demo checklist
├── tests/                             # SIPp + Pytest suites, softphone library, load test (§15.3)
├── Ansible/
│   ├── files/podman-compose.yml       # container definition
│   ├── files/KntuPbxManager/          # PowerShell module + Pester tests (KPBX-40/41/55/59)
│   ├── files/systemd/                 # kntu-pbx-core.service, kntu-pbx-monitoring.service
│   ├── files/monitoring/              # Alloy, Loki, Prometheus, node-exporter, Grafana stack (§15)
│   ├── files/metrics/                 # PBX metrics collector + systemd timer (§15.1)
│   ├── files/backup/                  # backup / restore scripts + systemd timer (§15.4)
│   ├── templates/                     # SIP profile, Fail2Ban, logrotate, rate limit, alert rules
│   ├── files/callcontrol/             # kntu-pbx-calls (§8.6)
│   ├── files/alerting/                # kntu-pbx-alertctl (§15.7)
│   ├── inventory/                     # development/, staging/, production/, single-host files (§5.1)
│   └── playbook/
│       ├── roles/                     # kntu_defaults, kntu_calls, kntu_alertd
│       ├── site.yml                   # all three playbooks in one run
│       ├── infrastructure.yml         # install Podman stack (Debian + RHEL), Fail2Ban, logrotate, rate limit
│       ├── deploy_pbx.yml             # ship config, recreate the container only on change, backups
│       └── deploy_monitoring.yml      # monitoring stack + alert rules (§15)
└── config/freeswitch/                 # mounted as /etc/freeswitch
    ├── freeswitch.xml                 # root document
    ├── vars.xml                       # global pre-processor variables   (modified)
    ├── vars.xml.orig                  # pristine copy, not loaded
    ├── autoload_configs/              # one file per module (*.conf.xml)
    ├── sip_profiles/                  # internal.xml (rendered from Ansible/templates), external.xml (+ ipv6 variants)
    ├── directory/                     # user directory (default domain): 1000–1019
    ├── kntu_hold/                     # hold announcement; hold_audio.xml is rendered by Ansible
    ├── scripts/                       # seq_contacts.lua, conf_entry.lua, merge_to_conf.lua
    ├── sounds/                        # complete 8 kHz Callie set + fa/conf (Persian conference prompts)
    ├── dialplan/
    │   ├── default.xml                # "default" context (stock extensions without the demo ones)
    │   ├── default/                   # included into the default context, before the stock extensions
    │   │   ├── 00_pin_conference.xml      (project: 30XX PIN rooms)
    │   │   ├── 01_sequential.xml          (project: sequential hunting)
    │   │   ├── 02_adhoc_conf.xml          (project: ad-hoc merge target)
    │   │   ├── 02_conference.xml          (project: 3100 blast dial)
    │   │   └── 03_voicemail.xml           (project: *97 / *98)
    │   ├── public.xml                 # "public" context (unauthenticated inbound)
    │   ├── public/00_inbound_did.xml  # DID 5551212 → 1000 (stock example)
    │   ├── features.xml               # helper context for in-call features
    │   └── skinny-patterns*.xml       # Cisco SCCP dial plan (stock)
    ├── chatplan/                      # SIP MESSAGE routing
    ├── ivr_menus/                     # demo IVRs
    ├── lang/                          # phrase macros (en, de, es, fr, he, pt, ru, sv)
    └── *.tpl, *.ttml, mime.types …    # voicemail e-mail templates, tone files
```

---

## 4. Prerequisites

### 4.1 Control machine

| Requirement | Notes |
|-------------|-------|
| Ansible (ansible-core ≥ 2.12) | Uses only `ansible.builtin` modules |
| `tar` | The deploy playbook runs `tar` locally (`delegate_to: localhost`) |
| `sshpass` | Only needed for password-based SSH (`ansible_password`) |
| Write access to `/tmp` | The config archive is written to `/tmp/freeswitch_config.tar.gz` |

### 4.2 PBX server

| Requirement | Notes |
|-------------|-------|
| OS | **RHEL-family** (Rocky, Alma, RHEL, CentOS Stream) for `deploy_pbx.yml`. `infrastructure.yml` also supports Debian/Ubuntu. |
| Privileges | Root or a sudoer (`become: true`) |
| Network | Outbound HTTPS to `docker.io` for the image pull. Outbound UDP 3478 to `stun.freeswitch.org` (used by `vars.xml` to find the public IP). |
| Resources | FreeSWITCH is light: 1 vCPU / 1 GB RAM is fine for a lab. Size up for transcoding or large conferences. |

---

## 5. Deployment with Ansible

### 5.1 Inventory

One directory per environment: `Ansible/inventory/development`, `staging` and `production`, each with `hosts.yml` (group `pbx_servers`) and `group_vars/pbx_servers/main.yml`. Secrets go into `group_vars/pbx_servers/vault.yml`:

```bash
cd Ansible/inventory/production/group_vars/pbx_servers
cp vault.yml.example vault.yml          # fill in, then:
ansible-vault encrypt vault.yml         # git ignores vault.yml; add an encrypted one with git add -f
```

The older files `pbx.yml` and `infrastructure.yml` still work for a single host: `-e pbx_host=192.0.2.10 -e pbx_user=root`.

**Precedence.** All settings with their defaults are in the role `kntu_defaults` (`Ansible/playbook/roles/kntu_defaults/defaults/main.yml`). Role defaults are the weakest source, so the inventory, the vault and `-e` win. The role also validates the settings before a playbook changes anything.

**Generated secrets.** `esl_password`, `grafana_admin_password` and `alert_email_token` are generated on first use and kept in `Ansible/credentials/` on the control machine (git-ignored). The files are shared by all environments; set the values in each `vault.yml` to separate them.

### 5.2 Playbook: `infrastructure.yml`: prepare the server

```bash
ansible-playbook -i Ansible/inventory/staging Ansible/playbook/infrastructure.yml
```

| # | Task | Details |
|---|------|---------|
| 1 | Install Podman (Debian/Ubuntu) | `apt`: `podman`, `podman-compose`, `slirp4netns`, `fuse-overlayfs`; refreshes the cache if it is older than 1 h. Only when `os_family == Debian`. |
| 2 | Install Podman (RHEL/CentOS) | `dnf`: same packages, `update_cache: true`. Only when `os_family == RedHat`. |
| 3 | Verify Podman | `podman --version` (read-only, `changed_when: false`) |
| 4 | Verify podman-compose | `podman-compose --version` |
| 5 | Print versions | `debug` message with both versions |

The playbook continues with the SIP hardening (not only on a fresh server — run it whenever the
variables below change):

| # | Task | Details |
|---|------|---------|
| 6 | PowerShell | Microsoft repository + `powershell` (RHEL family) |
| 7 | Fail2Ban | filter `freeswitch-sip` and jail `freeswitch-sip` (`/etc/fail2ban/…`); `fail2ban_sip_maxretry` (5), `fail2ban_sip_findtime` (60 s), `fail2ban_sip_bantime` (3600 s); restart of the service when a file changed |
| 8 | logrotate | `/etc/logrotate.d/kntu-pbx-security` for `freeswitch.log` and `fail2ban.log`, `security_log_rotate_days` (14) |
| 9 | SIP rate limit (KPBX-35) | `/etc/nftables.d/kntu-sip-guard.nft`, syntax-checked and applied at the end of the run; `sip_ratelimit_pps` (30), `sip_ratelimit_burst` (100), `sip_ratelimit_window` (60), `sip_ports`, `sip_ratelimit_exempt` (the PBX host). `nftables.service` is enabled so the file is loaded at boot (RHEL layout: `/etc/sysconfig/nftables.conf` includes `/etc/nftables.d/*.nft`) |

On RHEL 8/9, `podman-compose` comes from **EPEL**. Enable it first (`dnf install epel-release`) or task 2 fails.

### 5.3 Playbook: `deploy_pbx.yml`: ship config and (re)start

```bash
ansible-playbook -i Ansible/inventory/staging Ansible/playbook/deploy_pbx.yml
```

| # | Task | Details |
|---|------|---------|
| 1 | Ensure packages | `ansible.builtin.package`: `podman`, `podman-compose`, `tar`, `gzip` (apt or dnf) |
| 2 | Build the archive | **control machine**: `tar -czf <unique temp file> config/freeswitch`. Unique name, so parallel deploys cannot clobber each other; removed at the end |
| 3 | Stage | unpack the archive into `/opt/kntu-pbx-core/.staging/`, render `sip_profiles/internal.xml`, `event_socket.conf.xml` and `kntu_hold/hold_audio.xml` into it |
| 4 | Compare | `diff -rq` between the staged tree and `/opt/kntu-pbx-core/freeswitch` (ignoring `freeswitch.xml.fsxml` and `tls/`, which FreeSWITCH writes itself, and `kntu_hold/`, see 5b) → `same`, `changed` or `absent` |
| 5 | Replace (only when `changed`/`absent` or `podman-compose.yml` differs) | `podman-compose down`, delete the deployed tree, move the staged tree in place, `podman-compose up -d`. **Active calls are dropped here.** |
| 5b | Hold audio | when only `kntu_hold/` differs: copy it and `reloadxml`; no call is dropped |
| 6 | Boot unit | install and enable `kntu-pbx-core.service`; starts the stack when the container is not running |
| 7 | Readiness | waits until `fs_cli -x status` reports `UP` |
| 7b | Call tracking | role `kntu_calls`: `/usr/local/sbin/kntu-pbx-calls`, `/etc/kntu-pbx/calls.json`, `kntu-pbx-calls.service` (§8.6) |
| 8–10 | PowerShell module (with its Pester tests), profile, `Import-Module` line | `/root/.local/share/powershell/Modules/KntuPbxManager`, `/root/.config/powershell` |
| 11–14 | Backup + retention | scripts, `/etc/default/kntu-pbx-backup` (`backup_keep`, `cdr_retention_days`), timer, `/etc/logrotate.d/kntu-pbx-cdr` (§15.4, §15.6) |
| 15 | Backup + restore test | runs `kntu-pbx-backup.service` when the deploy changed something or the newest backup is older than a day, then `kntu-pbx-restore.sh --verify` |

**Behaviour to know about:**

- **An unchanged run reports `changed=0` and leaves the container alone** (KPBX-43). The comparison is by content: files changed inside the container by the cmdlets (`Add-FsUser`, `Set-FsSequentialHunt`, …) make the next run ship the repository version again — commit such changes.
- A changed configuration replaces the deployed tree wholesale, so files deleted from the repository disappear from the server too.
- The SIP profile is rendered from `Ansible/templates/internal.xml.j2`; `config/freeswitch/sip_profiles/internal.xml` in the repository is not used.

### 5.4 Running everything or only part of it

`site.yml` imports `infrastructure.yml`, `deploy_pbx.yml` and `deploy_monitoring.yml`, so one run deploys the whole system (KPBX-43):

```bash
ansible-playbook -i Ansible/inventory/staging Ansible/playbook/site.yml
```

To check what would change without applying it:

```bash
ansible-playbook -i Ansible/inventory/staging Ansible/playbook/deploy_pbx.yml --check
```

Check mode really stages and compares the configuration in a temporary folder on the server, so *Start the PBX container: changed* means that the real run drops active calls. The settings alone can be validated with `--tags validate`.

---

## 6. Container runtime

`Ansible/files/podman-compose.yml`:

```yaml
version: '3.8'
services:
  freeswitch:
    image: {{ pbx_image }}               # default docker.io/safarov/freeswitch:latest
    container_name: {{ pbx_container }}  # default kntu_pbx_core
    network_mode: "host"
    restart: unless-stopped
    command: ["freeswitch", "-nonat"]
    volumes:
      - ./freeswitch:/etc/freeswitch:Z
      - ./fs_cli.conf:/etc/fs_cli.conf:ro,Z      # login of fs_cli, mode 0600
      - /var/log/freeswitch:/var/log/freeswitch:z   # log + CDRs on the host
      - db_data:/var/lib/freeswitch/db
      - vm_data:/var/lib/freeswitch/storage
```

| Key | Meaning |
|-----|---------|
| `image` | Community FreeSWITCH image (Debian-based). It reads its config from `/etc/freeswitch`. |
| `container_name` | Fixed name `kntu_pbx_core`; used by `podman exec`, `podman logs` and the status task |
| `network_mode: host` | No network isolation; FreeSWITCH binds directly to host interfaces |
| `restart: unless-stopped` | Restart on crash. With Podman, surviving a **host reboot** also needs a systemd unit (see below). |
| `command` | `freeswitch -nonat`: skip UPnP / NAT-PMP router probing. This is the hardening step recommended in `README_IMPORTANT.txt`. |
| `volumes` | `/opt/kntu-pbx-core/freeswitch` → `/etc/freeswitch`; host `/var/log/freeswitch` → log + CDRs (`:z` = shared SELinux label, also read by Alloy); named volumes for databases and voicemail |

**Starting on boot.** Podman has no daemon to honour `restart:` after a reboot. `deploy_pbx.yml` and `deploy_monitoring.yml` therefore install systemd units: `kntu-pbx-core.service` and `kntu-pbx-monitoring.service` (oneshot with `RemainAfterExit=yes`, `ExecStart=podman-compose up -d`, `ExecStop=podman-compose down`, after `network-online.target`). They are enabled, so both stacks come back after a reboot; `systemctl restart kntu-pbx-core` restarts the PBX stack. While the host runs, the containers' own `restart: unless-stopped` policy handles crashes.

**SELinux (RHEL family).** If SELinux is enforcing, the container may get *permission denied* reading the bind-mounted config. Add the `:Z` relabel flag to the volume (`./freeswitch:/etc/freeswitch:Z`) or label the directory with `container_file_t`.

**Time zone.** The image contains no timezone data and defaults to UTC. `podman-compose.yml` sets `TZ: "<+0330>-3:30"` (Iran, UTC+03:30, no DST since 2022) so that FreeSWITCH's log lines and CDR timestamps match the host's local time and the times of logrotate, the backups and Fail2Ban. Without it the log is 3 h 30 min behind the host and Fail2Ban warns about a *timezone problem*. If the PBX is deployed in another zone, change the value together with the host's timezone (a zone name such as `Asia/Tehran` needs `/usr/share/zoneinfo` mounted into the container).

**Signals.** PID 1 of the container is the image's `/bin/sh /entrypoint.sh`, not FreeSWITCH; it ignores SIGHUP and stops FreeSWITCH on SIGTERM (`freeswitch -stop`). A signal meant for FreeSWITCH must be sent to the process itself, e.g. `podman exec kntu_pbx_core sh -c 'kill -HUP $(pidof freeswitch)'` — this is what the logrotate `postrotate` script does.

**Sound files.** Demo prompts, music on hold and conference sounds need the FreeSWITCH sound packages inside the container. If calls play silence and the log shows `File … not found` for `.wav` sounds, check the image's documentation for how it installs sounds (environment variables or a mounted sounds directory) and add that to the compose file.

---

## 7. FreeSWITCH configuration

### 7.1 How the XML is assembled

FreeSWITCH loads `freeswitch.xml`. A **pre-processor** expands it into one big document before any module reads it:

```mermaid
flowchart TD
    ROOT[freeswitch.xml] --> VARS["vars.xml<br/>$${variables}"]
    ROOT --> CONF["section configuration<br/>autoload_configs/*.xml"]
    ROOT --> DP["section dialplan<br/>dialplan/*.xml"]
    ROOT --> CP["section chatplan<br/>chatplan/*.xml"]
    ROOT --> DIRS["section directory<br/>directory/*.xml"]
    ROOT --> LANG["section languages<br/>lang/*/*.xml"]
    DP --> DEF["default.xml<br/>context 'default'"]
    DP --> PUB["public.xml<br/>context 'public'"]
    DP --> FEAT["features.xml"]
    DEF --> INC["default/*.xml<br/>(included near the END of the context)"]
    CONF --> SOFIA["sofia.conf.xml → sip_profiles/*.xml"]
```

Rules worth knowing:

- `<X-PRE-PROCESS cmd="set" data="name=value"/>` defines `$${name}`. It is substituted **once, at load time**. In contrast, `${name}` is a channel variable that is evaluated per call.
- `<X-PRE-PROCESS cmd="include" data="glob"/>` inlines files **in alphabetical order** at that exact spot. That is why the custom files are numbered `01_`, `02_`.
- A pre-process line cannot be commented out with `<!-- -->`; delete it or rename the tag (e.g. `XX-PRE-PROCESS`).
- Included fragments should be wrapped in `<include>…</include>` (see [§12.7](#127-dial-plan-fragments-without-include)).

### 7.2 Global variables (`vars.xml`)

The values that matter for this deployment:

| Variable | Value | Effect |
|----------|-------|--------|
| `default_password` | `1234` | SIP password for **every** directory user. The stock `global` extension logs a warning on every call while this is still `1234`. |
| `disable_system_api_commands` | `true` | **Project change.** Turns off the `system` API command, so nobody can run shell commands on the host through fs_cli/ESL. |
| `domain` / `domain_name` | `$${local_ip_v4}` | The SIP domain is the server's primary IPv4 address. Phones register to `1001@<server-ip>`. |
| `sound_prefix` | `$${sounds_dir}/en/us/callie` | Prompt voice |
| `hold_music` | `local_stream://moh` | Music on hold source |
| `global_codec_prefs` / `outbound_codec_prefs` | `OPUS,G722,PCMU,PCMA,H264,VP8` | Codec negotiation order |
| `external_rtp_ip` / `external_sip_ip` | `stun:stun.freeswitch.org` | Public IP found through STUN at startup; written into SDP for NATed peers |
| `internal_sip_port` / `internal_tls_port` | `5060` / `5061` | Internal profile (TLS disabled: `internal_ssl_enable=false`) |
| `external_sip_port` / `external_tls_port` | `5080` / `5081` | External profile (TLS disabled) |
| `internal_auth_calls` | `true` | Phones on 5060 must authenticate |
| `outbound_caller_name` / `outbound_caller_id` | `FreeSWITCH` / `0000000000` | Default outbound caller ID |
| `default_provider*` | `example.com` / `joeuser` / `password` | Placeholder trunk (`directory/default/example.com.xml`), `register=false` |
| `console_loglevel` | `info` | |

To see any computed value at runtime: `fs_cli -x 'eval $${local_ip_v4}'`.

### 7.3 Loaded modules

`autoload_configs/modules.conf.xml` loads the stock set, including:

- **Core / logging:** `mod_console`, `mod_logfile`, `mod_cdr_csv` (CDRs as CSV), `mod_event_socket`
- **Endpoints:** `mod_sofia` (SIP), `mod_loopback`, `mod_rtc`, `mod_verto` (WebRTC), `mod_signalwire`
- **Applications:** `mod_commands`, `mod_conference`, `mod_dptools`, `mod_db`, `mod_expr`, `mod_fifo`, `mod_hash`, `mod_voicemail`, `mod_esf`, `mod_fsv`, `mod_valet_parking`, `mod_httapi`
- **Dial plan:** `mod_dialplan_xml`, `mod_dialplan_asterisk`
- **Codecs:** `mod_spandsp`, `mod_g723_1`, `mod_g729`, `mod_amr`, `mod_b64`, `mod_opus`, `mod_av`, `mod_png`
- **Formats / streams:** `mod_sndfile`, `mod_native_file`, `mod_local_stream`, `mod_tone_stream`
- **Scripting / say:** `mod_lua`, `mod_say_en`

`mod_signalwire` is not loaded (`modules.conf.xml`): it is not needed for a private PBX and, loaded, it polled the SignalWire cloud every few minutes and logged an `[ERR] Curl Result 28` each time the host has no route to it.

### 7.4 SIP profiles

| Profile | File | Port | Auth | Context | Used by |
|---------|------|------|------|---------|---------|
| `internal` | `sip_profiles/internal.xml` | 5060 (TLS 5061, off) | `auth-calls=true`; ACL `domains` | `public`, but authenticated users jump to their `user_context` = `default` | Phones / softphones |
| `external` | `sip_profiles/external.xml` | 5080 (TLS 5081, off) | `auth-calls=false` | `public` | Trunks, carriers, inbound DIDs |

The internal profile also opens SIP over WebSocket on **5066** (ws) and **7443** (wss). `mod_verto` listens on **8081** (ws) and **8082** (wss).

How a call is routed:

```mermaid
flowchart LR
    PH[Phone 1001] -- "INVITE :5060<br/>(digest auth)" --> INT[internal profile]
    INT -- "user_context=default" --> CDEF[context default]
    TR[Trunk] -- "INVITE :5080<br/>(no auth)" --> EXT[external profile]
    EXT --> CPUB[context public]
    CPUB -- "matched DID → transfer" --> CDEF
    CPUB -- "no match" --> REJ[rejected]
```

The `public` context **cannot** reach extensions or outside lines directly. It only reaches what `dialplan/public/*.xml` explicitly transfers into `default`. The only stock rule maps DID `5551212` to extension `1000`.

### 7.5 User directory

`directory/default.xml` defines the domain `$${domain}` (the server IP) and includes `directory/default/*.xml`:

| User(s) | Password | Voicemail PIN | Notes |
|---------|----------|---------------|-------|
| `1000`–`1019` | `$${default_password}` (= `1234`) | same as the extension number | `user_context=default`, `toll_allow=domestic,international,local`; caller-ID name `Extension 10xx`. Each has a `callgroup` (e.g. `1001` → `techsupport`). |
| `example.com` | — | — | Gateway (trunk) definition using `default_provider*` vars |

### 7.6 Dial plan: the `default` context

FreeSWITCH reads the extensions in a context **from top to bottom**. When an extension's conditions match, its actions are queued. Hunting **stops at the first matching extension that lacks `continue="true"`**. Order therefore decides everything.

Order inside `dialplan/default.xml` (abridged):

| Position | Extension | Pattern | Purpose |
|----------|-----------|---------|---------|
| top | `unloop`, `tod_example`, `holiday_example`, `global` … | — | Housekeeping (`continue="true"`) |
| | `Local_Extension` | `^(10[01][0-9])$` | Ring the user 30 s, then voicemail |
| | `group_dial_*` | `2000`, `2001`, `2002` | Ring call groups sales / support / billing |
| | `operator`, `vmain` | `0`, `4000`, `*98` | Operator, voicemail |
| | **`nb_conferences`** | **`^(30\d{2})$`** | Narrowband conference `30xx-<domain>@default` |
| | **`wb_conferences`** | **`^(31\d{2})$`** | Wideband conference `31xx-<domain>@wideband` |
| | `uwb_`, `cdquality_*` | `32xx`, `33xx`, `35xx`–`38xx` | More conference profiles |
| | demos | `5000` IVR, `5900`/`5901` park, `9178`–`9198`, `9664` MOH … | Stock demos |
| after `extension-intercom` | **`default/*.xml` included here** | | **Project extensions** (see below), before `Local_Extension` |
| bottom | `refer`, `ruri`, `7004`, `enum`, `acknowledge_call` | | Fallbacks |
| last | `unknown_number` | `^.+$` | Everything else: refused with `NO_ROUTE_DESTINATION` (404) |

The project extensions, in the order in which they are tried:

| Extension (file) | Pattern | What it does |
|------------------|---------|--------------|
| `kaman_conf_entry` (00_pin_conference.xml) | `^30\d{2}$` **and** a PIN in `kaman_conf_pins` | PIN conference room (§8.2) |
| `kaman_conf_unprovisioned` (00_pin_conference.xml) | `^30\d{2}$` without PIN | "room not active", hang up |
| `sequential_hunting_with_confirm` (01_sequential.xml) | every number that is a directory user | sequential hunting of its devices, then voicemail (§8.1) |
| `adhoc_conf_join` (02_adhoc_conf.xml) | `^conf_(\d+)$` | target of the ad-hoc 3-way merge (§8.4) |
| `outbound_blast_dial` (02_conference.xml) | `^3100$` | emergency meeting with dial-out (§8.3) |
| `voicemail_disabled`, `voicemail_leave`, `voicemail_check_own` (03_voicemail.xml) | `VM_GATE_<ext>_off`, `VM_GATE_<ext>_…`, `*97` / `*98` | voicemail (§8.5) |

Only `30XX` is looked up for PIN rooms. An earlier version matched every number that had a PIN, so a PIN stored for `1000` or `2001` turned that extension / call group into a conference room. (Stock extensions that are now shadowed by the project files: `nb_conferences` `30XX` and `vmain` `*98`.)

---

## 8. Custom call scenarios

### 8.1 Sequential hunting of every extension

Files: `dialplan/default/01_sequential.xml`, `scripts/seq_contacts.lua`, `dialplan/default/03_voicemail.xml`

```xml
<extension name="sequential_hunting_with_confirm">
  <condition field="${user_exists(id ${destination_number} ${domain_name})}" expression="^true$">
    <action application="set" data="group_confirm_file=tone_stream://%(200,0,800)"/>
    <action application="set" data="continue_on_fail=true"/>
    <action application="set" data="hangup_after_bridge=true"/>
    <action application="set" data="seq_contacts=${lua($${conf_dir}/scripts/seq_contacts.lua ${destination_number} ${domain_name})}"/>
    <action application="bridge" data="{leg_timeout=15,execute_on_answer=lua $${conf_dir}/scripts/merge_to_conf.lua hook ${uuid}}${seq_contacts}"/>
    <action application="set" data="vm_state=${cond('${db(select/kaman_vm_enabled/${destination_number})}' == 'off' ? off : on)}"/>
    <action application="transfer" data="VM_GATE_${destination_number}_${vm_state} XML default"/>
  </condition>
</extension>
```

| Action | Effect |
|--------|--------|
| `user_exists(id <number> <domain>)` | The extension matches every dialed number that is a directory user, so it runs instead of the stock `Local_Extension` |
| `seq_contacts.lua` | `sofia_contact internal/<ext>@<domain>` returns the registered devices of the extension, comma separated; the script turns the commas into `\|`, which makes `bridge` try the devices **one after the other** |
| `execute_on_answer=lua merge_to_conf.lua hook ${uuid}` | Arms the ad-hoc 3-way merge on every leg (§8.4) |
| `leg_timeout=15`, `continue_on_fail=true` | Each device rings 15 s; a timeout, reject or missing registration moves on to the next device |
| `hangup_after_bridge=true` | When the bridged call ends, the caller is hung up instead of falling through to voicemail |
| `VM_GATE_<ext>_<on/off>` | Nobody answered: the call goes to voicemail unless the extension was switched off with `Disable-FsVoicemail` (`kaman_vm_enabled` realm) |

The stock `Local_Extension` (`1000`–`1019`) is never reached for directory users; new users created with `Add-FsUser` are callable without widening a pattern.

### 8.2 PIN-protected conference rooms (3000–3099)

Files: `dialplan/default/00_pin_conference.xml`, `scripts/conf_entry.lua`

A room is a `30XX` number that has a PIN in FreeSWITCH's database (`kaman_conf_pins`, set with `Set-FsConferenceRoom`). Dialling it runs `conf_entry.lua`:

```mermaid
flowchart TD
    D([Caller dials 30XX]) --> P{PIN stored?}
    P -- no --> NA(["room not active (Persian), hang up"])
    P -- yes --> M{Caller is a moderator?<br/>extension in kaman_conf_moderators}
    M -- yes --> C1([joined as moderator, no PIN])
    M -- no --> PIN["PIN prompt (Persian), 3 attempts, 8 s each"]
    PIN -- wrong 3 times --> REJ(["invalid PIN (Persian), CALL_REJECTED"])
    PIN -- correct --> W{Moderators configured<br/>and none in the room?}
    W -- yes --> WAIT["joined with wait-mod:<br/>music on hold until a moderator arrives"]
    W -- no --> C2([joined])
    WAIT -.->|moderator joins| C2
```

- Moderators join without PIN and hear "conference created" when they open the room.
- With `+flags{wait-mod}` the conference plays music on hold to everybody until a member with the `moderator` flag joins; then the flag is cleared and the meeting starts.
- A `30XX` number without a PIN is not a room: the caller hears "room not active" and the call ends.
- The prompts are Persian (`sounds/fa/conf`: `welcome_enter_pin`, `invalid_pin`, `wait_for_moderator`, `conf_created`, `conf_not_active`), 8 kHz / 16-bit mono.
- `playAndGetDigits()` takes its timeout in **milliseconds**; the script passes `8000`. With the former value `8` the caller had 8 ms after the prompt, every first attempt failed and played the "invalid PIN" prompt.

Room number and PIN are set with `Set-FsConferenceRoom -RoomNumber 30xx -Pin … [-Moderators 1001,1002]`; only `30XX` numbers are accepted.

### 8.3 Emergency meeting with automatic dial-out (3100)

File: `dialplan/default/02_conference.xml`

```xml
<extension name="outbound_blast_dial">
  <condition field="destination_number" expression="^3100$">
    <action application="conference_set_auto_outcall" data="user/1001"/>
    <action application="conference_set_auto_outcall" data="user/1002"/>
    <action application="conference_set_auto_outcall" data="user/1003"/>
    <action application="set" data="conference_auto_outcall_caller_id_name=Emergency_Meeting"/>
    <action application="set" data="conference_auto_outcall_caller_id_number=3100"/>
    <action application="answer"/>
    <action application="conference" data="3100@default"/>
  </condition>
</extension>
```

| Action | Effect |
|--------|--------|
| `conference_set_auto_outcall user/100X` | Adds a dial string to the list FreeSWITCH calls automatically when this caller enters the conference |
| `conference_auto_outcall_caller_id_name/number` | What the called phones display: `Emergency_Meeting` / `3100` |
| `conference 3100@default` | Joins room `3100`, then the auto-outcalls go out in parallel; everybody who answers lands in the same room |

The member list is managed with `Get-FsConference` / `Set-FsConference -Members …` (validated against the directory, then `reloadxml`).

Useful extra variables, set before `conference`: `conference_auto_outcall_timeout=60` (seconds to ring), `conference_auto_outcall_flags=mute`, `conference_auto_outcall_announce=say:Emergency meeting`, `conference_auto_outcall_profile=default`.

### 8.4 Ad-hoc 3-way merge

Files: `scripts/merge_to_conf.lua`, `dialplan/default/02_adhoc_conf.xml`

Sequential hunting arms `execute_on_answer=lua merge_to_conf.lua hook <caller leg uuid>` on every leg it originates. When that leg is answered:

1. `hook` starts `merge` in its own thread (`luarun`) and returns at once.
2. `merge` waits until the caller and the answered leg are bridged (up to 15 s).
3. It looks for another call of the same extension from the **same device** (identical SIP Contact, host and port) that is **on hold** (`callstate HELD`, i.e. the phone sent a re-INVITE with `a=sendonly`).
4. If there is one, the other party, the caller's new line and the newly answered party are transferred to `conf_<extension> XML default` (→ `conference conf_<extension>@default`), and the caller's held line is hung up.

```mermaid
sequenceDiagram
    participant A as Phone 1001 (line 1)
    participant A2 as Phone 1001 (line 2)
    participant B as 1002
    participant C as 1003
    A->>B: call, talking
    A2->>C: second call, C answers
    Note over A2: hook fires on C's leg
    C->>B: merge: both calls -> conf_1001
    B-->>A: BYE (held line released)
    Note over A2,C: A (line 2), B and C are in conf_1001
```

The device check matters because an extension may be registered on several phones (`multiple-registrations=contact`): a call made from a second phone of the same extension must not be merged with the first phone's call. The hold check matters because endpoints may hold several calls at once (console, call-centre softphone, load generator): without it every new call of such an endpoint merged the other calls into a conference and hung up the first of them. One of the three may leave the conference; the other two stay connected.

### 8.5 Voicemail

File: `dialplan/default/03_voicemail.xml`

| Number | Behaviour |
|--------|-----------|
| `VM_GATE_<ext>_on` | After hunting: `voicemail default <domain> <ext>` (caller leaves a message) |
| `VM_GATE_<ext>_off` | After hunting with voicemail disabled for the extension: hang up with the reason of the last device (`CALL_REJECTED`, `USER_BUSY`, `NO_ANSWER`, …) |
| `*97`, `*98` | `voicemail check default <domain> <caller id>`: the caller's own mailbox, only the voicemail PIN is asked (default PIN = extension number) |
| `4000` | Stock main menu: asks for mailbox number and PIN |

### 8.6 Several calls, hold and resume

Files: `dialplan/default/01_sequential.xml`, `kntu_hold/`, `Ansible/templates/hold_audio.xml.j2`, `Ansible/files/callcontrol/kntu_pbx_calls.py`

A busy extension is not refused: the hunting offers the call to the registered device in any case, and the device answers `180` (call waiting), `486` (no free line) or lets it ring. Hold is standard SIP: the phone sends a re-INVITE with `a=sendonly` or `a=inactive`, and FreeSWITCH plays the value of `hold_music` to the other party.

```mermaid
sequenceDiagram
    participant A as A (1001)
    participant F as FreeSWITCH
    participant B as B (1002)
    participant C as C (1003)
    A->>F: INVITE 1002
    F->>B: call 1
    Note over A,B: call 1 ACTIVE
    C->>F: INVITE 1002
    F->>B: call 2 (call waiting)
    B->>F: re-INVITE call 1, sendonly
    F-->>A: announcement, then music
    Note over A,F: call 1 HELD, A stays connected
    B->>F: 200 OK call 2
    Note over B,C: call 2 ACTIVE
    B->>F: re-INVITE call 2 sendonly, call 1 sendrecv
    Note over A,B: call 1 ACTIVE, call 2 HELD
```

**Hold audio.** `vars.xml` includes `kntu_hold/hold_audio.xml`, which sets the global `kntu_hold_audio`; the dial plan exports it as `hold_music` to both legs. (The `hold-music` parameter of the SIP profile has no effect while the global `hold_music` exists.) The dial plan reads the global again after `reloadxml`, so a change applies to the next hold.

**State machine** of `kntu-pbx-calls`:

```mermaid
stateDiagram-v2
    [*] --> RINGING: CHANNEL_CREATE
    RINGING --> ANSWERED: CHANNEL_ANSWER
    ANSWERED --> ACTIVE: CHANNEL_BRIDGE
    ACTIVE --> HELD: CHANNEL_HOLD
    HELD --> ACTIVE: CHANNEL_UNHOLD
    ACTIVE --> ANSWERED: bridge left (voicemail, conference)
    RINGING --> REJECTED: busy, declined
    RINGING --> FAILED: other errors
    RINGING --> ENDED: caller gave up
    ANSWERED --> ENDED
    ACTIVE --> ENDED
    HELD --> ENDED
```

- Every change is made under one lock and written in one transaction to `/var/lib/kntu-pbx/calls/calls.db` (tables `calls`, `transitions`). Finished calls are kept for `call_history_days` (180). The database is created by the service itself; no migration step is needed.
- After a restart of the service or a lost event socket the service compares its calls with `show channels`; calls that no longer exist are closed with the cause `LOST_TRACK`.
- Commands go through a local socket that only root can open. They use `uuid_hold <uuid>`, `uuid_hold off <uuid>` and `uuid_kill <uuid>`, check the call's state first and wait until FreeSWITCH reports the change. Commands for the same call run one after the other.
- A call held by the phone itself cannot be resumed with a command: only the phone can take its own hold back.

**Phones.** The number of simultaneous calls is a setting of the phone. Zoiper and MicroSIP were not tested here; check in each client that call waiting / multiple lines is on, that answering a second call holds the first, and that "auto-reject when busy" or single-call mode is off.

---

## 9. Operations

### 9.1 CLI access

```bash
podman exec -it kntu_pbx_core fs_cli          # interactive console (/exit or Ctrl-D to leave)
podman exec kntu_pbx_core fs_cli -x 'status'  # one-shot command
```

### 9.2 Everyday commands

| Command | Purpose |
|---------|---------|
| `status` | Uptime, sessions, sessions/sec |
| `version` | FreeSWITCH version |
| `reloadxml` | Re-read all XML (dial plan, directory, vars) without a restart |
| `reload mod_conference` | Reload one module's config |
| `sofia status` | Profiles, gateways and their state |
| `sofia status profile internal reg` | Registered endpoints |
| `sofia profile internal restart` | Restart a SIP profile (drops its calls) |
| `show channels` / `show calls` | Active channels / bridged calls |
| `uuid_kill <uuid>` | Hang up one call |
| `originate user/1001 &echo` | Make 1001 ring and connect it to the echo app |
| `originate user/1001 9664 XML default` | Ring 1001, then connect it to extension 9664 (music on hold) |
| `conference list` | All conferences and members |
| `conference 3005 kick all` | Empty a room |
| `conference 3005 mute <member_id>` | Mute a member |
| `sofia global siptrace on` | Print SIP packets to the console |
| `console loglevel debug` | More verbose console |
| `fsctl shutdown elegant` | Stop after the last call ends |

### 9.3 Applying config changes without a restart

`deploy_pbx.yml` recreates the container when anything but the hold audio differs. To try a dial plan or directory change without that, copy the single file and reload:

```bash
scp config/freeswitch/dialplan/default/01_sequential.xml root@SERVER:/opt/kntu-pbx-core/freeswitch/dialplan/default/
ssh root@SERVER podman exec kntu_pbx_core fs_cli -x reloadxml
```

Do not `rsync` the whole tree: `event_socket.conf.xml`, `sip_profiles/internal.xml` and `kntu_hold/hold_audio.xml` on the server are rendered by Ansible.

SIP profile changes need `sofia profile <name> restart`. Changes to `modules.conf.xml`, `switch.conf.xml` or `vars.xml` values used by profiles are safest with a full restart: `podman restart kntu_pbx_core` or a re-run of `deploy_pbx.yml`.

### 9.4 Logs & CDRs

| What | Where (host) |
|------|--------------|
| Container stdout | `podman logs -f kntu_pbx_core` |
| FreeSWITCH log file | `/var/log/freeswitch/freeswitch.log` (bind-mounted from the container's `$${log_dir}`) |
| CDRs | `/var/log/freeswitch/cdr-csv/Master.csv` (+ one file per user), `kntu` template in `cdr_csv.conf.xml` |
| Voicemail / FS databases | named volumes `vm_data`, `db_data` |
| Recordings | `$${recordings_dir}` inside the container (not persisted) |
| Backups | `/var/backups/kntu-pbx/` (§15.4) |

CDR columns: `start_stamp, answer_stamp, end_stamp, caller_id_number, caller_id_name, destination_number, context, duration, billsec, hangup_cause, uuid`. `duration` covers the whole call, `billsec` only the answered part; `hangup_cause` uses the Q.850 names (`NORMAL_CLEARING`, `USER_BUSY`, `NO_ANSWER`, `CALL_REJECTED`, …).

Because the log directory is on the host, logs and CDRs survive `deploy_pbx.yml` (which re-creates the container), and Fail2Ban, Grafana Alloy and the backup job can read them.

### 9.5 Health check

```bash
podman exec kntu_pbx_core fs_cli -x 'sofia status' | grep -E 'internal|external'
```

Both profiles should show `RUNNING`.

---

## 10. Extending the PBX

### 10.1 Add a user

1. Copy an existing user: `cp directory/default/1019.xml directory/default/1020.xml`.
2. Edit `id="1020"`, `vm-password`, `accountcode`, `effective_caller_id_*`, and give it a **unique password** instead of `$${default_password}`:
   ```xml
   <param name="password" value="a-long-random-secret"/>
   ```
3. Nothing else: sequential hunting matches every directory user (§8.1), so the new extension is callable without touching a pattern.
4. Deploy (or rsync + `reloadxml`).

### 10.2 Add a dial plan scenario

1. Create `config/freeswitch/dialplan/default/03_<name>.xml`:
   ```xml
   <include>
     <extension name="my_feature">
       <condition field="destination_number" expression="^2300$">
         <action application="answer"/>
         <action application="playback" data="ivr/ivr-welcome.wav"/>
         <action application="hangup"/>
       </condition>
     </extension>
   </include>
   ```
2. The project files are included **before** the stock extensions, so they win. Keep patterns narrow: a broad pattern there hijacks normal dialling. Ranges not used anywhere include `21xx`–`29xx` (except `2000`–`2002`), `34xx` and `39xx`.
3. `reloadxml`, then test from a registered phone. To see which extension matched, run `console loglevel debug` and look for `Regex (PASS)` lines.

### 10.3 Connect a SIP trunk

1. Create `sip_profiles/external/<provider>.xml`:
   ```xml
   <include>
     <gateway name="provider">
       <param name="username" value="..."/>
       <param name="password" value="..."/>
       <param name="realm" value="sip.provider.example"/>
       <param name="proxy" value="sip.provider.example"/>
       <param name="register" value="true"/>
     </gateway>
   </include>
   ```
2. Inbound: add a DID rule in `dialplan/public/` (copy `00_inbound_did.xml`) that transfers to an extension (e.g. `1001`).
3. Outbound: add an extension in `default/` that bridges to `sofia/gateway/provider/$1`, gated by `${toll_allow}`.
4. `sofia profile external rescan`, then `sofia status gateway provider`.

Keep trunk credentials out of Git: use a git-ignored file, Ansible Vault and a template.

---

## 11. Security hardening

FreeSWITCH's own `README_IMPORTANT.txt` (shipped in `config/freeswitch`) warns that the vanilla config is a demo, not a production setup. On a host with a public IP, **scanners will find a SIP port on 5060 within minutes**. Toll fraud through weak SIP passwords is the most common way a PBX gets abused.

Checklist, most important first:

| # | Item | How |
|---|------|-----|
| 1 | **Event Socket** (done, `deploy_pbx.yml`) | listens on `127.0.0.1` with a generated password, ACL `loopback.auto`; the password is only in files with mode `0600`. Whoever has root on the PBX host still has full control |
| 2 | **Change SIP passwords** | Replace `default_password=1234` in `vars.xml`, or better, give each user a unique random password (§10.1). |
| 3 | **Change voicemail PINs** | Each user's `vm-password` equals the extension number |
| 4 | **Firewall** | Allow 5060/5080 and the RTP range only from known networks. Drop 8021 completely. Close 5066/7443/8081/8082 if you don't use WebRTC. |
| 5 | **fail2ban** | Jail `freeswitch-sip` (`infrastructure.yml`) bans an IP after `fail2ban_sip_maxretry` failed SIP authentications within `fail2ban_sip_findtime` seconds, on ports 5060/5061/5080/5081 for UDP and TCP. It matches `[WARNING] sofia_reg.c:… SIP auth failure (REGISTER|INVITE) on sofia profile 'internal' for […] from ip <ip>`. These lines are only written with `log-auth-failures=true` in the internal profile (`Ansible/templates/internal.xml.j2`); with the stock `false` FreeSWITCH answers 403 and logs nothing. Fail2Ban never bans the server's own address (`ignoreself`) |
| 5b | **Rate limit** (done, `infrastructure.yml`) | `/etc/nftables.d/kntu-sip-guard.nft`: per source address at most `sip_ratelimit_pps` (30) SIP packets/s, burst `sip_ratelimit_burst` (100), on the SIP ports; excess packets are dropped, nothing is banned. `nft list table inet kntu_sip_guard` shows the dropped-packet counter |
| 6 | **Remove demo content** (mostly done) | Removed: `brian.xml`, `skinny-example.xml`, the `pizza_demo` / `ivr_demo` dial plan extensions, `mod_signalwire`. Left: the placeholder trunk `example.com.xml`, demo IVR menus and phrase files (`lang/*/demo`), which nothing references |
| 7 | **Restrict outbound** | Before adding a trunk, gate outbound calls on `${toll_allow}` and limit international dialing |
| 8 | **TLS / SRTP** | Set `internal_ssl_enable=true`, provide certificates in `$${certs_dir}`, set `rtp_secure_media=optional` or `mandatory` |
| 9 | **Secrets in Git** | Keep `ansible_password` / `ansible_become_pass` in Ansible Vault (`secrets.yml` is already in `.gitignore`); prefer SSH keys |
| 10 | **Pin the image** | Replace `:latest` with a tested tag or digest |

`disable_system_api_commands=true` is already set, which removes one attack path: shell execution through the `system` API.

---

## 12. Known issues & recommended fixes

### 12.1 Conference extensions are shadowed by stock ones — fixed

`<X-PRE-PROCESS cmd="include" data="default/*.xml"/>` now sits right after the `global` extension in `dialplan/default.xml`, before `Local_Extension` and the stock conference ranges, so the project extensions (`00_pin_conference`, `01_sequential`, `02_conference`, `03_voicemail`) take priority. Keep their patterns narrow: a broad pattern there hijacks normal dialing.

### 12.2 Event Socket with the default password — fixed

The socket listened on `::` with the password `ClueCon`; the ACL refused other hosts, but every process on the PBX host could control the PBX. It now listens on `127.0.0.1` with a password generated by Ansible, which `fs_cli` reads from `/etc/fs_cli.conf` in the container.

### 12.3 Malformed `default_password` line in `vars.xml` — fixed

The `default_password` line was missing its closing `/>` (FreeSWITCH's pre-processor still read the variable, but the file was not well-formed XML). It is closed now. Pick a real password while you are there:

```xml
<X-PRE-PROCESS cmd="set" data="default_password=CHANGE-ME"/>
```

### 12.4 `deploy_pbx.yml` was RHEL-only — fixed

Task 1 used `ansible.builtin.dnf`. Both `deploy_pbx.yml` and `deploy_monitoring.yml` now use `ansible.builtin.package`, which picks apt or dnf automatically. What is still RHEL-specific is only the boot-time loading of the rate limit (the include line in `/etc/sysconfig/nftables.conf`).

### 12.5 Inventory placeholders — fixed

The `{{ … }}` placeholders were not valid YAML. The inventories are valid now; see §5.1.

### 12.6 Stale files and unused variables

- ~~`unarchive` never removes files that were deleted from the repo (§5.3).~~ Fixed: `deploy_pbx.yml` replaces the deployed tree wholesale when it differs (§5.3).
- ~~`project_dir`, `freeswitch_version` and `pwsh_version` are unused.~~ Removed. `pbx_dir`, `pbx_image` and `pbx_container` are used by the playbooks.
- ~~The config archive goes to a fixed `/tmp/freeswitch_config.tar.gz` on the control machine.~~ Fixed: unique temporary name, removed at the end of the run.

### 12.7 Dial plan fragments without `<include>`

`01_sequential.xml` and `02_conference.xml` hold bare `<extension>` elements. The FreeSWITCH convention, also stated in `freeswitch.xml`, is to wrap partial files in `<include>…</include>`, as the stock files in the same directory do. Wrap them to stay consistent and avoid parser surprises:

```xml
<include>
  <extension name="…">…</extension>
</include>
```

### 12.8 Persistence of runtime data

Logs and CDRs are on the host (`/var/log/freeswitch`), voicemail and FreeSWITCH databases are in named volumes, configuration and CDRs are backed up daily (§15.4). In-call recordings are still not persisted.

### 12.9 Sound set was incomplete — fixed

`config/freeswitch/sounds` ships a subset of the FreeSWITCH "callie" 8 kHz prompts. Missing were the music for `hold_music` (`9664` dropped the call with `Unknown source moh`), `ascii/35.wav` and `ascii/42.wav` ("pound"/"star", needed by the voicemail login prompt *enter your ID followed by pound*: the phrase macro failed and the caller got "goodbye"), and `fa/conf/invalid_pin.wav`. Now shipped: `ascii/`, `misc/`, `directory/`, `phonetic-ascii/`, `ivr/ivr-that_was_an_invalid_entry.wav` and `music/8000/`. The PIN-error prompt is the English one until a Persian `invalid_pin.wav` exists; the dial plan uses the variable `invalid_pin_sound`.

### 12.10 Failed authentications were invisible — fixed

With the stock `log-auth-failures=false` a wrong SIP password is answered with 403 and nothing is logged, so Fail2Ban had nothing to match and the Grafana panel *SIP errors* stayed empty. The internal profile now logs `SIP auth failure (REGISTER|INVITE) on sofia profile 'internal' for [user@domain] from ip <ip>` at WARNING level. The Fail2Ban filter was rewritten for this format (the old expressions expected the IP *before* the message and matched nothing) and the jail now bans UDP and TCP. Verified on the test server: five wrong passwords from one address → ban, nftables `reject` rule, `fail2ban.log` entry, `unban` restores service.

### 12.11 Log rotation lost the log handle — fixed

`logrotate` renamed `freeswitch.log`, but FreeSWITCH kept writing to the renamed file: the new `freeswitch.log` was never created and Fail2Ban/Alloy watched an empty path. With the stock `rotate-on-hup=true` a SIGHUP would even make FreeSWITCH delete logrotate's `freeswitch.log.1`, because both use the same names. Now `logfile.conf.xml` has `rotate-on-hup=false` and `rollover=0`, and the `postrotate` script sends SIGHUP to the `freeswitch` process (FreeSWITCH re-opens the file) and runs `fail2ban-client flushlogs`. The rotation itself depends on the host's logrotate run (`systemctl status logrotate.service`).

### 12.12 `show registrations` counts one row per extension — fixed in the metrics

FreeSWITCH's `sip_registrations` table keeps a single row per extension: a second device of the same extension overwrites the row and unregistering that device deletes it, although the other device is still registered. With two phones up, `show registrations` returned `0 total`. `kntu-pbx-metrics.py` therefore counts `sofia status profile internal reg` instead; use the same command when you check registrations by hand.

### 12.13 CDR destination after internal transfers — fixed

A `transfer` inside the dial plan (voicemail, PIN conference) overwrites `destination_number`, so CDRs read `VM_GATE_1002_on` or `KAMAN_CONF_…`. The `kntu` CDR template now uses `sip_req_user` (the dialled number) and falls back to `destination_number` for channels without a SIP request-uri.

### 12.14 Open points found in the acceptance test

- `deploy_pbx.yml` recreates the container only when the configuration differs (§5.3); a run that changes nothing reports `changed=0`.
- The Grafana admin password in `Ansible/credentials/grafana_admin_password` only applies when Grafana starts with an empty database. If it is changed in the web UI, the monitoring playbook stops at the Grafana check; reset it with `podman exec kntu_mon_grafana grafana cli --homepath /usr/share/grafana --config /etc/grafana/grafana.ini admin reset-admin-password '<password>'`.
- Without `alert_email_enabled` or `alert_webhook_url` the alerts are only visible in Grafana.
- SIP password `1234`, voicemail PIN = extension number: credential decisions, not changed here. Until the SIP password is changed, FreeSWITCH logs `CRIT WARNING: Change default_password in vars.xml!` for every call.

### 12.15 Stacks stayed down after a reboot — fixed

Podman has no daemon: after a reboot of the PBX host neither `kntu_pbx_core` nor the monitoring containers were started (observed on the test server: the PBX was down until somebody deployed again, the monitoring stack stayed down for hours). Both playbooks now install and enable systemd units (`kntu-pbx-core.service`, `kntu-pbx-monitoring.service`) that run `podman-compose up -d`.

### 12.16 PIN prompt timed out after 8 milliseconds — fixed

`conf_entry.lua` passed `8` as the timeout of `session:playAndGetDigits()`. The Lua binding hands the value to `switch_play_and_get_digits` unchanged, and that function counts **milliseconds**. After the prompt the caller had 8 ms: the first attempt always failed, the "invalid PIN" prompt played, and only digits typed during that prompt were picked up by the next attempt. A caller who waited for the prompt to end was rejected. Now `8000`.

### 12.17 A PIN could shadow an extension — fixed

`kaman_conf_entry` matched every dialed number that had a PIN in `kaman_conf_pins`. `Set-FsConferenceRoom -RoomNumber 1000` therefore turned extension 1000 (the operator target) into a PIN prompt, and the test server held such entries for `1000` and `2001`. The lookup is limited to `30XX` and the cmdlet refuses other numbers (`Remove-FsConferenceRoom` still accepts any number, to clean up old entries).

### 12.18 The 3-way merge hijacked calls of other phones of the same extension — fixed

`merge_to_conf.lua` treated every active call of the caller's extension as "the call on hold". Extensions are registered on several devices at once, so an unrelated call on another phone of the same extension was dragged into the conference. The script now compares the SIP Contact (`sip_contact_host:port`) of the two caller legs.

### 12.18b The 3-way merge fired on every concurrent call — fixed

The first device check was not enough: the merge ran for *every* answered call while the device had another active call, held or not. The load test (one endpoint, 40 concurrent calls) lost 20 % of its calls and left a `conf_1018` with orphaned members; consoles and trunks with several calls would have been hit the same way. The merge now requires that the other call is on hold (`callstate HELD`), which is what a phone does before it adds a third person.

### 12.19 A deploy rolled the Sprint 4 fixes back — fixed by unifying the tree

On the test server a deploy from an older checkout replaced the configuration with a version without the Sprint 4 changes (stock CDR template, `rotate-on-hup=true`, no event-socket ACL), because two checkouts had gone separate ways: one held the Sprint 3 work (PIN rooms, ad-hoc merge), the other the Sprint 4 fixes. The repository now contains both.

### 12.20 `deploy_pbx.yml` recreated the container on every run — fixed

The playbook tore the container down and started it again on every run, dropping active calls and reporting `changed` for everything. It now stages the configuration, compares it with the deployed tree and replaces it only when it differs (§5.3); `changed=0` on an unchanged run. `site.yml` deploys host preparation, PBX and monitoring with one command (KPBX-43).

### 12.21 Missing KPBX-40 / 41 / 55 / 57 / 58 / 59 — implemented

`Get-FsRegistration`, `Get-FsActiveCall`, `Get-FsConference`, `Set-FsConference`, comment-based help on every cmdlet, Pester unit tests (`Ansible/files/KntuPbxManager/Tests`, 69 tests, `podman` mocked), Grafana alert rules (§15.5) and CDR retention (§15.6).

### 12.22 Load test exceeded FreeSWITCH's session rate — fixed

`stress_test.py` started all calls of a step within one second; from 40 calls on, FreeSWITCH refused sessions (`Over Session Rate of 30!`, `Error Creating Session`), which measured its `sessions-per-second` limit rather than the capacity. The limit counts call *legs* (two per call), so even the first fix (20 calls per second) tripped it at the 40-call step; the default is now 10 calls per second and all steps complete without a failed call (40 of 40 on the test server, CPU ≈ 4 %, ≈ 180 MB). Steps now start at most `--max-rate` (10) calls per second (the limit counts call legs, two per call).

### 12.23 Deprecated SIP profile parameters — fixed

`rtp-timeout-sec` / `rtp-hold-timeout-sec` are no longer read by FreeSWITCH 1.10; they only produced two warnings per profile on every start. Removed from all four profiles; the timeouts are channel variables (`media_timeout`, `media_hold_timeout`).

### 12.24 A forged caller ID made anybody a moderator — fixed

`conf_entry.lua` compared the caller ID with the list of moderators. The caller ID is chosen by the phone, so any registered user could enter a PIN room without the PIN. The script now uses the login name (`user_name`).

### 12.25 Inventory settings were ignored — fixed

Most settings were defined under `vars:` of the plays, which has a higher precedence than the inventory: a value in `group_vars` had no effect. See §5.1.

### 12.26 The "service is down" rule missed a dead metrics collector — fixed

node-exporter keeps serving the last metrics file, so `kntu_pbx_up` stayed `1` after the collector stopped. The rule now also checks the age of the file.

### 12.27 The first deployment on a new server failed — fixed

`deploy_pbx.yml` stopped at the logrotate check when logrotate had never run on the host, and `deploy_monitoring.yml` stopped because the folder for the alert rules did not exist.

### 12.28 Refused calls ended as `NORMAL_CLEARING` — fixed

With voicemail switched off, a declined or unanswered call was hung up with a fixed `NORMAL_CLEARING`, and a number that matched nothing fell off the end of the dial plan with the same cause. The caller now gets the reason of the last device, and unknown numbers are refused with `NO_ROUTE_DESTINATION`.

### 12.29 One SIP error was enough for the alert — fixed

The query of *SIP errors increasing* had no `queryType: instant`, so Loki returned a time series. Grafana could not compare it with the threshold and alerted because of the error (`execErrState: Alerting`).

### 12.30 Stock in-call features are not reachable

Pickup (`886`, `*8`, `**<ext>`), `*69` and the in-call keys `*1`–`*4` are bound in the stock `Local_Extension`, which `sequential_hunting_with_confirm` replaces. Found by reading the dial plan; not changed.

---

## 13. Troubleshooting

| Symptom | Likely cause | Check / fix |
|---------|--------------|-------------|
| Playbook stops at *Check the settings* | a value in the inventory is missing or invalid | the message names it; §5.1 |
| `fs_cli` says `Error Connecting` | `fs_cli.conf` does not match the event socket password | run `deploy_pbx.yml` |
| Second caller goes to voicemail while the phone is in a call | the phone rejects a second call | allow several lines / call waiting on the phone; `kntu-pbx-calls history` shows the call |
| Party on hold hears silence | mode `announcement_once` after the announcement, or the sound file is missing | `podman exec kntu_pbx_core fs_cli -x 'global_getvar kntu_hold_audio'` |
| Holding a call and dialling a third party creates a conference | 3-way merge (§8.4), intended | let the third party call in instead |
| `kntu-pbx-calls` shows no calls | service or event socket down | `kntu-pbx-calls status`; `journalctl -u kntu-pbx-calls` |
| No alert mails | see `kntu-pbx-alertctl status` | `kntu-pbx-alertctl check`, then `test`; `journalctl -u kntu-pbx-alertd` |
| `No package podman-compose available` (RHEL) | EPEL not enabled | `dnf install -y epel-release` |
| Container exits immediately | XML error in config | `podman logs kntu_pbx_core`; look for `[ERR] … XML` with a file and line |
| `Permission denied` on `/etc/freeswitch` | SELinux label | Add `:Z` to the volume (§6) |
| Phone gets `403 Forbidden` | Wrong password, or the domain does not match the server IP | Use the server's IP as domain; `sofia status profile internal reg`; `sofia global siptrace on` |
| Phone registers but calls fail with `404` / `NO_ROUTE_DESTINATION` | No extension matches | `console loglevel debug`, watch the `Regex` lines |
| One-way or no audio | RTP blocked, or wrong external IP in SDP | Open UDP 16384–32768; `fs_cli -x 'eval $${external_rtp_ip}'`; set a real IP in `vars.xml` instead of STUN if the server has a static public IP |
| `3100` doesn't dial anyone | Users 1001–1003 not registered | `sofia status profile internal reg` |
| Silence instead of prompts / MOH | Sound files missing in image | §6, "Sound files" |
| Container not back after reboot | Podman has no daemon | systemd unit, §6 |
| Changes "don't apply" | Forgot `reloadxml`, or a stale file still on the server | §9.3, §12.6 |
| PBX / Grafana down after a reboot | Nothing starts the stacks | `systemctl status kntu-pbx-core kntu-pbx-monitoring` (both enabled by the playbooks, §12.15) |
| Caller enters the right PIN and hears "invalid PIN" | Old `conf_entry.lua` (8 ms timeout) | Deploy the current `scripts/conf_entry.lua` (§12.16) |
| Dialling an extension plays the PIN prompt | A PIN was stored for that number (old behaviour) | `Remove-FsConferenceRoom -RoomNumber <ext>`; the lookup now covers 30XX only (§12.17) |
| Two unrelated calls end up in one conference | Old `merge_to_conf.lua` (extension instead of device) | Deploy the current script (§12.18) |
| A phone is silent for a moment, then works again | SIP rate limit: it sent more than 30 packets/s | `nft list table inet kntu_sip_guard` (counter); raise `sip_ratelimit_pps` in `infrastructure.yml` |
| Grafana check fails with 401 | Admin password changed in the web UI | §12.14 |
| `conference <room> list` says "not found" | A PIN room's conference is named `<room>-<domain>` | `conference list`, or `Get-FsConference` |

---

## 14. Reference

### 14.1 Ports

| Port | Proto | Component | Expose? |
|------|-------|-----------|---------|
| 5060 | UDP/TCP | SIP internal profile | Yes (restrict by source if you can) |
| 5061 | TCP | SIP-TLS internal (disabled) | If TLS enabled |
| 5080 | UDP/TCP | SIP external profile | Only to trunk providers |
| 5081 | TCP | SIP-TLS external (disabled) | If TLS enabled |
| 5066 / 7443 | TCP | SIP over WS / WSS | Only if WebRTC used |
| 8081 / 8082 | TCP | Verto WS / WSS | Only if Verto used |
| 16384–32768 | UDP | RTP media | Yes |
| 8021 | TCP | Event Socket (ESL) | **Never** |

### 14.2 Numbers

| Number | Function | Source |
|--------|----------|--------|
| 1000–1019 | Extensions | stock |
| 0 / operator | Operator → transfers to `1000` in the `features` context | stock |
| 2000 / 2001 / 2002 | Call groups sales / support / billing | stock |
| any extension | Sequential hunting of its devices, then voicemail | project |
| **3000–3099** | PIN-protected conference rooms (moderators, wait-mod) | project |
| **3100** | Emergency meeting with dial-out | project |
| conf_<ext> | Ad-hoc 3-way merge target (internal, not dialled) | project |
| 30xx / 31xx / 32xx / 33xx | Conferences @ 8 / 16 / 32 / 48 kHz | stock |
| 4000 | Voicemail main menu (mailbox + PIN) | stock |
| *97 / *98 | Own mailbox (PIN only) | project |
| 5000 | Demo IVR | stock |
| 5900 / 5901 | Park / unpark | stock |
| 6000, 60xx | Valet parking | stock |
| 9196 | Echo test | stock |
| 9664 | Music on hold | stock |
| 9195 / 9197 / 9198 | Delayed echo / milliwatt / tone stream | stock |
| *69 / 869 | Call return | stock |
| 870 / redial | Redial | stock |
| *8 / **ext | Group / directed pickup | stock |

### 14.3 Further reading

- FreeSWITCH documentation: <https://developer.signalwire.com/freeswitch/>
- XML dial plan: <https://developer.signalwire.com/freeswitch/FreeSWITCH-Explained/Dialplan/XML-Dialplan/>
- `mod_conference`: <https://developer.signalwire.com/freeswitch/FreeSWITCH-Explained/Modules/mod_conference_3965534/>
- Bridge / `continue_on_fail` / `group_confirm`: <https://developer.signalwire.com/freeswitch/FreeSWITCH-Explained/Dialplan/Variables-Master-List/>
- Ansible Vault: <https://docs.ansible.com/ansible/latest/vault_guide/index.html>
- Podman systemd integration: <https://docs.podman.io/en/latest/markdown/podman-generate-systemd.1.html>

---

## 15. Observability, automated tests & backup

Added in Sprint 4. Overview:

```mermaid
flowchart LR
    subgraph PBX["kntu_pbx_core"]
        FS[FreeSWITCH]
    end
    LOG["/var/log/freeswitch<br/>freeswitch.log · cdr-csv/*.csv"]
    FS --> LOG

    subgraph MON["/opt/kntu-pbx-monitoring"]
        AL[Grafana Alloy] -->|push| LK[(Loki)]
        NE[node-exporter] -->|scrape| PR[(Prometheus)]
        LK -->|LogQL| GR[Grafana]
        PR -->|PromQL| GR
    end
    LOG --> AL
    MT[kntu-pbx-metrics.timer] -->|"kntu_pbx.prom<br/>(textfile)"| NE
    FS -. "fs_cli · podman stats" .-> MT

    subgraph QA["tests/"]
        PY[pytest] --> SP[SIPp scenarios]
    end
    SP -->|SIP| FS

    BK[kntu-pbx-backup.timer] -->|daily tar.gz| ST[("/var/backups/kntu-pbx")]
    LOG --> BK
    CFG["/opt/kntu-pbx-core/freeswitch"] --> BK
    ST -->|"kntu-pbx-restore.sh --verify / restore"| CFG
```

### 15.1 Log & metric pipeline

`Ansible/playbook/deploy_monitoring.yml` copies `Ansible/files/monitoring/` to `/opt/kntu-pbx-monitoring`, writes `grafana.env` (admin password, mode 0600), renders the alert rules and starts the stack with podman-compose. The stack is recreated only when one of these files changed (Grafana reads its provisioning files only at start); otherwise it is just made sure to run. The systemd unit `kntu-pbx-monitoring.service` starts it at boot. The playbook then checks that Loki and Prometheus are ready, that `kntu_pbx_up` can be queried in Prometheus, that Grafana has both data sources and that the two alert rules are provisioned.

| File | Purpose |
|------|---------|
| `alloy/config.alloy` | `local.file_match` → `loki.source.file` → `loki.process` (extracts `level` from `[WARNING]`, `[ERR]`, …) → `loki.write`. Streams: `{job="freeswitch"}` and `{job="cdr"}` |
| `loki/loki-config.yml` | single binary, filesystem storage, `127.0.0.1:3100` |
| `prometheus/prometheus.yml` | scrapes node-exporter (`127.0.0.1:9100`, label `instance="kntu-pbx"`) every 15 s |
| `grafana/provisioning/` | data sources `Prometheus` (uid `kntu-prometheus`) and `Loki` (uid `kntu-loki`), dashboard provider |
| `grafana/provisioning/alerting/alerting.yaml` | rendered from `Ansible/templates/grafana-alerting.yaml.j2`: contact point, notification policy, alert rules (§15.5) |
| `grafana/dashboards/kntu-pbx-overview.json` | the dashboard (§15.2) |
| `Ansible/files/metrics/kntu-pbx-metrics.py` | runs every 15 s via systemd timer; writes PBX metrics for node-exporter's textfile collector |

PBX metrics (`kntu_pbx_*`):

| Metric | Source |
|--------|--------|
| `kntu_pbx_up` | `fs_cli -x status` answers with `UP` |
| `kntu_pbx_active_calls` | `show calls count` |
| `kntu_pbx_active_channels` | `show channels count` |
| `kntu_pbx_registrations` | `sofia status profile internal reg` (number of registered devices; see §12.12) |
| `kntu_pbx_container_cpu_percent`, `kntu_pbx_container_memory_bytes`, `kntu_pbx_container_memory_percent` | `podman stats --no-stream` |

### 15.2 Grafana dashboard

*KNTU PBX · Overview* (folder *KNTU PBX*, also the home dashboard). Refresh 30 s, default range 1 h, any range selectable.

| Row | Panels |
|-----|--------|
| PBX health | PBX status (UP/DOWN), concurrent calls, registrations, SIP errors in the selected range |
| Traffic & registrations | calls/channels and registrations over time |
| SIP errors | errors per interval (Loki: `SIP auth failure` and hangups with a failure cause), recent `WARNING`/`ERR` log lines |
| Resources | PBX container CPU and memory, host CPU and memory |
| Call detail records | latest CDR rows |

### 15.3 Automated SIP tests and load test

Except for the unit tests, all suites run against the deployed PBX and need no agent on it. They read the PBX through `fs_cli`: set `KNTU_SSH_HOST` (`root@<pbx>`, key authentication) or run where `podman` can exec into the container.

```bash
export KNTU_PBX_HOST=192.168.21.52 KNTU_SIP_PASSWORD='…' KNTU_SSH_HOST=root@192.168.21.52
pytest -v tests/            # SIPp (6), features (13), multi-call and hold (15), unit tests (68)
```

**`tests/test_sip_calls.py`** drives SIPp **3.7+**; a test passes when SIPp exits with 0 (every expected message arrived):

| Scenario file | Role |
|---------------|------|
| `register.xml` | REGISTER with digest auth; the Contact is SIPp's own port. `expires=0` unregisters |
| `uac_call.xml` | caller: INVITE → 407 → INVITE + auth → 1xx → 200 → ACK → pause → BYE |
| `uas_answer.xml` | callee that rings and answers |
| `uas_reject.xml` | callee that answers `486 Busy Here` |
| `uas_noanswer.xml` | callee that rings until the PBX sends CANCEL |
| `ooc_notify.xml` | answers FreeSWITCH's unsolicited MWI NOTIFY |

Hunting tests register two callees for the same extension (`multiple-registrations=contact`) from two ports; `seq_contacts.lua` returns the contacts in registration order. The conference test dials `3100` and checks the membership.

**`tests/test_pbx_features.py`** uses the pure-Python softphones of `tests/onserver/pbxtest.py` (REGISTER with digest auth, RFC 2833 DTMF, real audio), because SIPp can only send DTMF through a raw socket (root) and the ad-hoc merge needs one phone holding two calls: PIN room (right / wrong PIN, unprovisioned, wait for moderator, no shadowing of an extension), 3-way merge (a held call on the same phone merges; concurrent calls without hold and another phone of the same extension do not; one leaves / two stay), blast dial, voicemail (`*98`, disabled, unanswered).

**`tests/onserver/acceptance.py`** (34 checks, KPBX-44) runs **on the PBX server** (`python3 acceptance.py`): core, profiles, registration, media path, extension call, voicemail (leave / `*98` / disabled), PIN room, unprovisioned room, blast dial, ad-hoc merge.

**`tests/onserver/pbxtest.py scan`** emulates a SIP scanner: `--mode register` (bad passwords → Fail2Ban), `--mode flood` (packet flood → rate limit).

**Load / stress test** (KPBX-51, on the PBX server, needs `podman` and `sipp`; use the server's address, not `127.0.0.1`):

```bash
KNTU_PBX_HOST=192.168.21.52 KNTU_TEST_LOCAL_IP=192.168.21.52 KNTU_SIP_PASSWORD='…' python3 tests/load/stress_test.py --steps 5,10,20,40 --hold 20
```

Calls are started at up to `--max-rate` (10) per second (FreeSWITCH's `sessions-per-second` is 30, and it counts every call leg). Each step holds N concurrent calls while `podman stats` and `show calls count` are sampled; the report goes to `tests/load/reports/`. The load is signalling only: SIPp sends SDP but no RTP.

**PowerShell unit tests** (KPBX-59): `Invoke-Pester /root/.local/share/powershell/Modules/KntuPbxManager/Tests` — 69 tests without a container (`podman` is replaced by a function).

### 15.4 Backup and restore

| Item | Value |
|------|-------|
| Script | `/usr/local/sbin/kntu-pbx-backup.sh` (from `Ansible/files/backup/`) |
| Schedule | `kntu-pbx-backup.timer`, daily 02:30 (+ up to 10 min random delay), `Persistent=true` catches up after downtime |
| Content | `/opt/kntu-pbx-core/freeswitch` (stored as `freeswitch/`) and `/var/log/freeswitch/cdr-csv` (stored as `cdr-csv/`) |
| Target | `/var/backups/kntu-pbx/kntu-pbx-YYYYMMDD-HHMMSS.tar.gz` (0600), `latest.tar.gz` symlink, newest `backup_keep` (14) kept |
| Settings | `/etc/default/kntu-pbx-backup` |

`kntu-pbx-restore.sh --verify [archive]` extracts to a temp directory and checks that the files FreeSWITCH needs to start are there; it changes nothing. `deploy_pbx.yml` runs a backup and this restore test when the deploy changed something or the newest backup is older than a day. `kntu-pbx-restore.sh <archive>` restores for real: the current config is moved to `freeswitch.before-restore-<date>`, the archive is copied in, CDR rows missing from the live files are appended (live CDRs are never overwritten), the container is restarted and the script waits until `fs_cli status` reports `UP`.

### 15.5 Alert rules (KPBX-57)

`Ansible/templates/grafana-alerting.yaml.j2` is rendered to `/opt/kntu-pbx-monitoring/grafana/provisioning/alerting/alerting.yaml`; Grafana loads it at start (the monitoring stack is recreated when the file changes). Folder *KNTU PBX*, evaluated every minute. The README lists the eleven rules with their thresholds.

*Service is down* and *event socket unavailable* also fire when their metric is missing or its file is older than 2 minutes; the other rules treat "no data" as normal. Because of the waiting times a dead PBX is reported after about 4 to 5 minutes. States are shown under *Alerting → Alert rules*; the API: `/api/v1/provisioning/alert-rules`, `/api/alertmanager/grafana/api/v2/alerts`.

### 15.6 Retention of logs and CDRs (KPBX-58)

| Data | Mechanism | Variable | Default |
|------|-----------|----------|---------|
| `freeswitch.log`, `fail2ban.log` | `/etc/logrotate.d/kntu-pbx-security` (`infrastructure.yml`), daily, compressed | `security_log_rotate_days` | 14 days |
| CDR files (`*.csv` in `cdr-csv/`) | `/etc/logrotate.d/kntu-pbx-cdr` (`deploy_pbx.yml`): renamed daily to `<name>.csv-<date>`, compressed the next day, deleted after N days; the `postrotate` hook runs `cdr_csv rotate`, which makes `mod_cdr_csv` close and re-open its files (it keeps them open — renaming alone leaves the records going into the renamed file) | `cdr_retention_days` | 180 days |
| CDR files that FreeSWITCH rotated itself (`*.csv.<date>`) | the daily backup run removes them when older than N days | `KNTU_CDR_RETENTION_DAYS` in `/etc/default/kntu-pbx-backup` | 180 days |
| backups | `kntu-pbx-backup.sh` keeps the newest N archives | `backup_keep` | 14 |

Nothing younger than the retention period is deleted; the live `*.csv` files are never touched.

### 15.7 E-mail notifications

```mermaid
flowchart LR
    PR[Prometheus] --> GR[Grafana rules]
    LK[Loki] --> GR
    GR -- "webhook + token<br/>127.0.0.1:9099" --> AD[kntu-pbx-alertd]
    AD --> DB[("alerts.db<br/>state, deliveries")]
    AD -- "SMTP, STARTTLS / TLS" --> MX[Mail server]
    CLI["kntu-pbx-alertctl test"] --> MX
```

| Topic | Behaviour |
|-------|-----------|
| Subject | `CRITICAL - KNTU PBX service is down`, `RESOLVED - …`, `[TEST] CRITICAL - …` |
| Content | alert, severity, status, service, host, time, description, measured values, recommended investigation |
| Repetition | one mail per alert within `alert_email_cooldown_minutes`; at most `alert_email_max_per_hour` mails per hour in total |
| Failed delivery | the mail is retried after 30 s, 2, 10, 30 and 60 minutes, then marked `failed`; attempts and errors are shown by `kntu-pbx-alertctl status` and in the journal |
| Watchdog | Grafana and Prometheus are polled every minute; after 3 failures in a row the notifier reports them itself |
| Protection | listens on `127.0.0.1`, needs the token; the SMTP password is only in `/etc/kntu-pbx/alertd.json` (mode `0600`) and is not logged; a login without TLS is refused |
| Test mode | `kntu-pbx-alertctl test` sends one mail to `alert_email_test_recipient` only; it does not touch alerts or services |

Configuration: README, *E-mail alerts*. Limit: when the PBX host itself is down, no mail is sent; use an external check for that.
