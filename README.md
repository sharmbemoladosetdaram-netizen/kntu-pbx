# KNTU PBX

A FreeSWITCH-based IP-PBX. It runs in a Podman container and is deployed with Ansible.

The repository holds three things:

- **The full FreeSWITCH configuration** (`config/freeswitch`). It starts from the stock FreeSWITCH 1.10 "vanilla" config and adds the project's own changes.
- **Ansible playbooks** (`Ansible/`). One prepares a server; the other ships the config and (re)starts the PBX container.
- **Custom call scenarios**: sequential hunting with call confirmation, permanent conference rooms, an "emergency meeting" conference that dials out to everyone, and several calls per phone with an announcement for whoever is on hold.

> **Status:** lab setup. The SIP password is still the FreeSWITCH demo value `1234` and every voicemail PIN equals its extension. Read [Security](docs/DOCUMENTATION.md#11-security-hardening) before exposing the server to any network you do not control.

---

## Contents

- [Architecture](#architecture)
- [Repository layout](#repository-layout)
- [Quick start](#quick-start)
- [Dial plan cheat sheet](#dial-plan-cheat-sheet)
- [Common operations](#common-operations)
- [Management CLI (KntuPbxManager)](#management-cli-kntupbxmanager)
- [Several calls, hold and resume](#several-calls-hold-and-resume)
- [Conference](#conference)
- [Security](#security)
- [Call detail records (CDR)](#call-detail-records-cdr)
- [Monitoring](#monitoring)
- [E-mail alerts](#e-mail-alerts)
- [Automated tests](#automated-tests)
- [Manual acceptance test plan](docs/ACCEPTANCE_TEST_PLAN.md)
- [Backup & restore](#backup--restore)
- [Demo](#demo)
- [Known issues](#known-issues)
- [Full documentation](#full-documentation)
- [Audit report](docs/AUDIT_REPORT.md)

---

## Architecture

```mermaid
flowchart LR
    subgraph Control["Control machine (your laptop / CI)"]
        A[Ansible] --> T[tar config/freeswitch]
        QA["tests/ — SIPp + Pytest"]
    end

    subgraph Server["PBX server (RHEL / Rocky / Debian)"]
        D["/opt/kntu-pbx-core/<br/>podman-compose.yml<br/>freeswitch/ (config)"]
        subgraph C["Podman container: kntu_pbx_core<br/>(network_mode: host)"]
            FS[FreeSWITCH<br/>-nonat]
        end
        D -- "bind mount ./freeswitch → /etc/freeswitch" --> FS
        LOG["/var/log/freeswitch<br/>freeswitch.log + cdr-csv/"]
        FS -- "bind mount" --> LOG
        F2B[Fail2Ban] -. reads .-> LOG
        BK["kntu-pbx-backup.timer<br/>→ /var/backups/kntu-pbx"]
        D -. daily archive .-> BK
        LOG -. CDRs .-> BK

        subgraph M["/opt/kntu-pbx-monitoring (Podman)"]
            AL[Grafana Alloy] --> LK[Loki]
            NE[node-exporter] --> PR[Prometheus]
            LK --> GR[Grafana :3000]
            PR --> GR
        end
        CC["kntu-pbx-calls<br/>call states · hold / resume / hang-up"]
        FS <-- "ESL 127.0.0.1:8021" --> CC
        CC -- "metrics" --> NE
        AM["kntu-pbx-alertd<br/>127.0.0.1:9099"]
        GR -- "alerts" --> AM
        LOG --> AL
        MT["kntu-pbx-metrics.timer<br/>calls · registrations · CPU/RAM"] --> NE
        FS -. fs_cli / podman stats .-> MT
    end

    A -- SSH --> Server
    T -- unarchive --> D
    P1[SIP phones / softphones] -- "SIP 5060 + RTP" --> FS
    P2[SIP trunk / carrier] -- "SIP 5080 + RTP" --> FS
    QA -- "SIP 5060" --> FS
    AM -- "SMTP" --> MAIL[Mail server]
```

- **Image:** `docker.io/safarov/freeswitch:latest`
- **Networking:** `host`. FreeSWITCH binds straight to the server's interfaces, so no port mapping is needed and RTP works without NAT tricks.
- **Config:** bind-mounted from `/opt/kntu-pbx-core/freeswitch` to `/etc/freeswitch` in the container.
- **NAT:** FreeSWITCH starts with `-nonat`, which turns off UPnP/NAT-PMP port opening on the router.
- **Logs & CDRs:** `/var/log/freeswitch` in the container is bind-mounted from the host, so the log and the CSV CDRs survive redeploys and are readable by Fail2Ban, Alloy and the backup job.
- **Observability:** a separate Podman stack (Alloy → Loki, node-exporter → Prometheus, Grafana) with a provisioned PBX dashboard. See [Monitoring](#monitoring).

## Repository layout

```
kntu-pbx/
├── Ansible/
│   ├── files/
│   │   ├── podman-compose.yml        # PBX container definition shipped to the server
│   │   ├── KntuPbxManager/           # PowerShell management module (+ Tests/, Pester unit tests)
│   │   ├── systemd/                  # units that start the PBX and monitoring stacks on boot
│   │   ├── monitoring/               # Alloy, Loki, Prometheus, Grafana (+ dashboard) compose stack
│   │   ├── metrics/                  # kntu-pbx-metrics.py + systemd timer (PBX metrics)
│   │   ├── callcontrol/              # kntu-pbx-calls: call states, hold / resume / hang-up
│   │   ├── alerting/                 # kntu-pbx-alertctl: e-mails for the Grafana alerts
│   │   └── backup/                   # backup / restore scripts + systemd timer
│   ├── templates/                    # SIP profile, event socket, hold audio, Fail2Ban, logrotate, rate limit, alert rules
│   ├── inventory/
│   │   ├── development/ staging/ production/   # hosts.yml + group_vars (settings, vault example)
│   │   └── pbx.yml, infrastructure.yml         # one host, address given with -e
│   └── playbook/
│       ├── roles/                    # kntu_defaults (all settings), kntu_calls, kntu_alertd
│       ├── site.yml                 # all of the following in one run
│       ├── infrastructure.yml        # installs podman, PowerShell, Fail2Ban, logrotate, SIP rate limit
│       ├── deploy_pbx.yml            # ships config, (re)starts the PBX only when it changed, backups
│       └── deploy_monitoring.yml     # log & metric pipeline, Grafana dashboard + alert rules
├── config/
│   └── freeswitch/                   # complete /etc/freeswitch tree
│       ├── freeswitch.xml            # root config, includes everything else
│       ├── vars.xml                  # global variables (passwords, domain, codecs, ports)
│       ├── autoload_configs/         # per-module config (modules.conf.xml, sofia, conference, …)
│       ├── sip_profiles/             # internal (5060) and external (5080) SIP profiles
│       ├── directory/default/        # SIP users 1000–1019
│       ├── scripts/                  # seq_contacts.lua, conf_entry.lua, merge_to_conf.lua
│       ├── sounds/                   # prompts: full 8 kHz Callie set + Persian conference prompts
│       └── dialplan/
│           ├── default.xml           # "default" context (stock extensions; the demo ones removed)
│           ├── default/              # ← project-specific extensions live here
│           │   ├── 00_pin_conference.xml  # 30XX PIN rooms (moderator / wait-mod)
│           │   ├── 01_sequential.xml      # sequential hunting of every extension
│           │   ├── 02_adhoc_conf.xml      # target of the ad-hoc 3-way merge (conf_<ext>)
│           │   ├── 02_conference.xml      # 3100 blast dial
│           │   └── 03_voicemail.xml       # *97 / *98, voicemail after hunting
│           └── public.xml            # "public" context (unauthenticated / trunk calls)
├── docs/
│   ├── DOCUMENTATION.md              # full technical documentation
│   ├── AUDIT_REPORT.md               # audit, sprint compliance, test results, limitations
│   └── DEMO.md                       # live demo checklist
├── tests/
│   ├── sipp/                         # SIPp scenarios (register, call, callee variants)
│   ├── test_sip_calls.py             # Pytest + SIPp: register, basic call, hunting, conference
│   ├── test_pbx_features.py          # Pytest + softphones: PIN rooms, wait-mod, 3-way merge, blast dial, voicemail
│   ├── test_multicall.py             # Pytest + softphones: several calls, hold, announcement, call states
│   ├── unit/                         # call tracking and alert mailer without a PBX
│   ├── lab/                          # lab.sh (local FreeSWITCH + test phones), alerting.sh (Grafana -> e-mail)
│   ├── onserver/                     # pbxtest.py (Python softphones) + acceptance.py (34 checks, on the server)
│   └── load/stress_test.py           # stepped load test → capacity report
└── README.md
```

## Quick start

### 1. Prerequisites

On the **control machine**:

- Ansible 2.12+ (`ansible-core`)
- `sshpass` if you log in with a password instead of an SSH key
- `tar`

On the **PBX server**:

- RHEL / Rocky / Alma / CentOS Stream (tested: Rocky 9). The playbooks use the `package` module, so Debian/Ubuntu works too, except that the SIP rate limit is loaded at boot through `/etc/sysconfig/nftables.conf` (RHEL layout).
- SSH access as root or as a sudo user
- Internet access to pull the container image

### 2. Choose the inventory

`development/`, `staging/` and `production/` under `Ansible/inventory/` each hold the hosts and the settings of one environment:

| File | Content |
|------|---------|
| `hosts.yml` | address and login of the PBX. Put the real address here, or in `hosts.local.yml` next to it (git-ignored) |
| `group_vars/pbx_servers/main.yml` | settings: hold audio, alert thresholds, mail server, recipients |
| `group_vars/pbx_servers/vault.yml` | secrets; copy `vault.yml.example`, fill it in, then `ansible-vault encrypt` it. Git ignores this file; an encrypted one can be added with `git add -f` |

Every setting and its default is listed in `Ansible/playbook/roles/kntu_defaults/defaults/main.yml`; the inventory overrides it. For a single host without an environment, `pbx.yml` takes the address on the command line: `-i Ansible/inventory/pbx.yml -e pbx_host=192.0.2.10 -e pbx_user=root`.

### 3. Deploy everything (prepare the server, PBX, monitoring)

Check first, then deploy (add `--ask-vault-pass` when `vault.yml` exists):

```bash
ansible-playbook -i Ansible/inventory/staging Ansible/playbook/site.yml --syntax-check
ansible-playbook -i Ansible/inventory/staging Ansible/playbook/deploy_pbx.yml --check
ansible-playbook -i Ansible/inventory/staging Ansible/playbook/site.yml
```

The settings are validated before anything is changed (unknown hold mode, missing mail server, …). `--check` needs a server that `infrastructure.yml` has prepared once. If its output shows *Start the PBX container* as `changed`, the real run recreates the container and drops active calls.

`site.yml` runs the three playbooks one after the other; each can also be run alone:

| Playbook | What it does |
|----------|--------------|
| `infrastructure.yml` | installs Podman, PowerShell, Fail2Ban, logrotate and the SIP rate limit |
| `deploy_pbx.yml` | ships `config/freeswitch`, hold audio, call tracking, the PowerShell module, backup + CDR retention; starts the PBX |
| `deploy_monitoring.yml` | log & metric pipeline, Grafana dashboard, alert rules, e-mail alerts |

Run `deploy_pbx.yml` again whenever you change anything under `config/freeswitch`. It stages the new configuration next to the deployed one and compares them: **only when something differs (or the container is not running) is the container recreated** — active calls are dropped at that moment. An unchanged run reports `changed=0` and leaves FreeSWITCH alone. Both stacks are started by systemd units (`kntu-pbx-core`, `kntu-pbx-monitoring`), so they come back after a reboot.

### 4. Open the firewall

| Port | Proto | Purpose |
|------|-------|---------|
| 5060 | UDP/TCP | SIP, internal profile (phones register here) |
| 5080 | UDP/TCP | SIP, external profile (trunks / inbound DIDs) |
| 16384–32768 | UDP | RTP media (FreeSWITCH default range) |
| 5066 / 7443 | TCP | SIP over WebSocket / secure WebSocket (WebRTC) |
| 8081 / 8082 | TCP | Verto (WebRTC) ws / wss |
| 8021 | TCP | Event Socket; listens on `127.0.0.1` only, nothing to open |

### 5. Register a phone

Point any SIP softphone (Zoiper, Linphone, MicroSIP, …) at the server:

| Field | Value |
|-------|-------|
| Username / Auth ID | `1001` (any of `1000`–`1019`) |
| Password | `1234` (`default_password` in `vars.xml`; **change it**) |
| Domain / Server | server IP, port `5060` |

Call another registered extension or `9664` (music on hold) to check that audio works; conference rooms have to be created first (see [Conference](#conference)).

## Dial plan cheat sheet

| Number | What happens | Defined in |
|--------|--------------|------------|
| any existing extension (`1000`–`1019`, …) | **Sequential hunting:** every device registered for that extension rings in turn, 15 s each (`leg_timeout`); a reject or timeout moves to the next device. If none answers, the call goes to voicemail (unless disabled). | `dialplan/default/01_sequential.xml`, `scripts/seq_contacts.lua`, `03_voicemail.xml` |
| `3000`–`3099` with a PIN | **PIN-protected conference room.** Moderators (`-Moderators` of `Set-FsConferenceRoom`) join without PIN; everybody else enters the PIN (Persian prompts). With a designated moderator who has not arrived, members wait on hold (`wait-mod`). A wrong PIN is rejected. | `dialplan/default/00_pin_conference.xml`, `scripts/conf_entry.lua` |
| `3000`–`3099` without a PIN | "Room not active", the call ends. Only 30XX numbers are looked up, so a PIN can never shadow an extension. | `dialplan/default/00_pin_conference.xml` |
| `3100` | **Blast dial / emergency meeting:** joins conference 3100 and auto-dials 1001, 1002 and 1003 into it (members: `Set-FsConference`) | `dialplan/default/02_conference.xml` |
| second call from the same phone, first call on hold | **Ad-hoc 3-way merge:** when the third party answers, all three are moved into one conference (`conf_<extension>`); the line that was on hold is released. Calls that are not on hold are never merged. | `scripts/merge_to_conf.lua`, `dialplan/default/02_adhoc_conf.xml` |
| `*97` / `*98` | Check your own voicemail (own mailbox, only the voicemail PIN is asked) | `dialplan/default/03_voicemail.xml` |
| `4000` | Voicemail main menu (asks for mailbox and PIN) | stock |
| `9664` | Music on hold | stock |

Project extensions in `dialplan/default/*.xml` are included **before** the stock extensions, so they take precedence.

## Common operations

```bash
# FreeSWITCH CLI inside the container
podman exec -it kntu_pbx_core fs_cli

# container status / logs
podman ps -f name=kntu_pbx_core
podman logs -f kntu_pbx_core
```

Useful `fs_cli` commands:

```
reloadxml                       # re-read XML after editing config (dialplan, directory)
sofia status                    # SIP profiles and their state
sofia status profile internal reg   # who is registered (every device; `show registrations` lists one row per extension only)
show calls                      # active calls
conference list                 # active conferences
sofia loglevel all 9            # SIP debugging (sofia global siptrace on)
```

## Management CLI (KntuPbxManager)

`deploy_pbx.yml` installs the PowerShell module `KntuPbxManager` for root and imports it in the root profile. Every cmdlet runs `fs_cli` / file edits inside `kntu_pbx_core` through `podman exec`; `-Container` overrides the container name.

```powershell
pwsh
Get-FsUser                                   # extensions in the directory
Add-FsUser -UserId 1020 -Password 'S3cret!'  # new extension (+ reloadxml)
Set-FsSequentialHunt / Get-FsSequentialHunt  # sequential hunting settings (keeps the 3-way merge hook)
Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321 -Moderators 1001,1002   # PIN room, moderators wait for nobody
Get-FsConferenceRoom                         # rooms, PINs, moderators, live state
Get-FsConference                             # conferences: blast dial 3100 with its members, PIN rooms, live ad-hoc merges
Set-FsConference -Members 1001,1002,1003,1004   # who the emergency meeting 3100 calls (validated, + reloadxml)
Get-FsRegistration                           # every registered device: extension, address, user agent, expiry
Get-FsActiveCall                             # live calls: caller, called number, state, duration
Enable-FsVoicemail / Disable-FsVoicemail / Get-FsVoicemail / Get-FsVoicemailMessage
Get-Help Get-FsRegistration -Full            # every cmdlet has comment-based help with examples
Get-Command -Module KntuPbxManager           # full list (18 cmdlets)
```

All `Get-*` cmdlets return PowerShell objects, so they can be filtered and sorted: `Get-FsActiveCall -UserId 1002`, `Get-FsRegistration | Where-Object IP -like '10.*'`. The unit tests run without a container (Pester 5+, `podman` is mocked):

```bash
Invoke-Pester /root/.local/share/powershell/Modules/KntuPbxManager/Tests -Output Detailed
```

Cmdlets that change dial-plan or directory files write into the live configuration on the server; the repository stays the source of truth — commit such changes there too, otherwise the next deploy that finds a difference ships the repository version again.

## Several calls, hold and resume

A phone can be called while it is busy. FreeSWITCH offers the second call to it like the first; the phone shows it as *call waiting*. When the user answers, the phone puts the first call on hold; that party stays connected and hears the hold audio from FreeSWITCH, until the user switches back. This works for any number of calls the phone has lines for.

**What the party on hold hears** is set with Ansible (`hold_audio_mode`) and applied without interrupting calls:

| `hold_audio_mode` | Hold audio |
|---|---|
| `announcement_then_moh` (default) | the announcement once, then music |
| `announcement_repeat` | the announcement again and again, with `hold_announcement_pause_ms` (10000) of silence in between |
| `announcement_once` | the announcement once, then silence |
| `moh` | music only |

`hold_announcement_file` replaces the shipped English recording (WAV, PCM 16 bit, mono); `hold_music_stream` replaces the music.

```bash
ansible-playbook -i Ansible/inventory/staging Ansible/playbook/deploy_pbx.yml -e hold_audio_mode=announcement_repeat
```

**Call states.** The service `kntu-pbx-calls` follows every call over the event socket and stores it in SQLite: `RINGING`, `ANSWERED`, `ACTIVE`, `HELD`, and at the end `ENDED`, `REJECTED` or `FAILED`, with both channel UUIDs, all times, hold duration and hang-up cause. On the server, as root:

```bash
kntu-pbx-calls list                     # live calls and their ids
kntu-pbx-calls hold <call>              # the called party puts the caller on hold; --by caller for the reverse
kntu-pbx-calls resume <call>
kntu-pbx-calls hangup <call>
kntu-pbx-calls history --limit 20       # finished calls; `show <call>` prints one with every state change
kntu-pbx-calls --json status            # event socket, database, live calls
```

**Limits.**
- The phone decides how many calls it accepts and whether answering a second call holds the first. Allow several lines / call waiting in the softphone. This was tested with the simulated phones of `tests/`, not with Zoiper or MicroSIP.
- A phone that holds one call and *dials* another starts the [3-way merge](#conference): all three end up in a conference. Answering an incoming call never merges.
- A call that was put on hold on the phone can only be resumed on the phone.

## Conference

| Number | Behaviour | File |
|--------|-----------|------|
| `3000`–`3099` with a PIN (`Set-FsConferenceRoom -RoomNumber 30xx -Pin … [-Moderators …]`) | Dialling the room plays a Persian prompt and asks for the PIN (8 s per attempt, 3 attempts). Moderators join without PIN. If moderators are configured and none is in the room, a member with the correct PIN waits on hold until a moderator arrives (`wait-mod`); then the meeting starts. A wrong PIN plays the Persian error prompt and ends the call. | `dialplan/default/00_pin_conference.xml`, `scripts/conf_entry.lua` |
| `3000`–`3099` without a PIN | Not a room: "room not active", the call ends. | `dialplan/default/00_pin_conference.xml` |
| `3100` | **Blast dial:** joins room 3100 and auto-dials 1001, 1002, 1003 into it (caller ID `Emergency_Meeting` / `3100`); members are managed with `Set-FsConference` | `dialplan/default/02_conference.xml` |
| second call from the same phone | **Ad-hoc 3-way merge** (KPBX-38/39): while extension A talks to B, A puts the call on hold and calls C from the same phone; when C answers, A, B and C are moved into the conference `conf_A` and A's held line is released. One of the three may leave, the other two stay connected. Only calls from the **same device** (same SIP Contact) are merged — another phone of the same extension is left alone. | `scripts/merge_to_conf.lua`, `dialplan/default/02_adhoc_conf.xml` |

The Persian prompts live in `sounds/fa/conf` (`welcome_enter_pin`, `invalid_pin`, `wait_for_moderator`, `conf_created`, `conf_not_active`; 8 kHz, 16-bit mono). The complete FreeSWITCH 8 kHz "Callie" prompt set is shipped as well, because the voicemail and phrase macros refer to many of its files.

## Security

- **Fail2Ban** (`infrastructure.yml`): bans IPs that produce more than `fail2ban_sip_maxretry` `SIP auth failure` lines within `fail2ban_sip_findtime` seconds, on the SIP ports. It reads `/var/log/freeswitch/freeswitch.log`, which is bind-mounted from the container. Every ban is logged in `/var/log/fail2ban.log` (`Ban <ip>`); lift it with `fail2ban-client set freeswitch-sip unbanip <ip>`.
- **SIP rate limit** (`infrastructure.yml`, KPBX-35): an nftables rule (`/etc/nftables.d/kntu-sip-guard.nft`, table `kntu_sip_guard`) drops the packets of any source address that sends more than `sip_ratelimit_pps` (30) SIP packets per second (burst `sip_ratelimit_burst`, 100). The limit is per address, so a flooding host does not slow down the other phones; the PBX host itself is exempt. It is not a ban — as soon as the source stays under the limit its packets flow again. The number of dropped packets is in `nft list table inet kntu_sip_guard`.
- **logrotate** rotates the SIP and Fail2Ban logs daily (`security_log_rotate_days`). FreeSWITCH itself never rotates the log (`logfile.conf.xml`: `rotate-on-hup=false`, `rollover=0`); the `postrotate` script sends SIGHUP to the `freeswitch` process so it re-opens the new file, then tells Fail2Ban to continue (`flushlogs`). It only works when the host's `logrotate` runs: check `systemctl status logrotate.service`.
- **Demo config removed** (unused default XML files), `disable_system_api_commands=true`.
- **No secrets in Git**: SIP test password and Grafana admin password come from environment / inventory; a generated Grafana password is stored in `Ansible/credentials/` (git-ignored).
- Monitoring services (Loki, Prometheus, node-exporter, Alloy) listen on `127.0.0.1` only; only Grafana (`3000/tcp`) is reachable — allow it from admin networks only.

See [Security hardening](docs/DOCUMENTATION.md#11-security-hardening) for the full checklist.

## Call detail records (CDR)

`mod_cdr_csv` writes one CSV row per call (A-leg) to `/var/log/freeswitch/cdr-csv/Master.csv` on the host (plus per-user files), using the `kntu` template in `autoload_configs/cdr_csv.conf.xml`:

```
start_stamp,answer_stamp,end_stamp,caller_id_number,caller_id_name,dialed_number,context,duration,billsec,hangup_cause,uuid
"2026-12-08 10:15:02","2026-12-08 10:15:07","2026-12-08 10:16:49","1001","Extension 1001","1002","default","107","102","NORMAL_CLEARING","…"
```

`dialed_number` is the number the caller dialled. It stays `1002` also when the call is routed on inside the PBX (voicemail, PIN conference), whereas the stock `destination_number` would read `VM_GATE_1002_on` there. Timestamps are in the container's time zone, which `podman-compose.yml` sets equal to the host's (`TZ`). `duration` = end − start, `billsec` = end − answer.

**Retention (KPBX-58).** `/etc/logrotate.d/kntu-pbx-cdr` renames the CDR files every day to `<name>.csv-<date>`, compresses them the next day and deletes them after `cdr_retention_days` (inventory variable, default 180) days; `mod_cdr_csv` re-opens the files in the `postrotate` hook (`cdr_csv rotate`), so the next record starts a new `Master.csv`. The daily backup run also removes CDR files that FreeSWITCH rotated itself (older than the same number of days). Nothing younger than the retention period is deleted. The SIP and Fail2Ban logs are kept for `security_log_rotate_days` (14) days.

## Monitoring

```bash
ansible-playbook -i Ansible/inventory/staging Ansible/playbook/deploy_monitoring.yml
```

| Component | Role | Listens |
|-----------|------|---------|
| Grafana Alloy | tails `freeswitch.log` (label `level`) and the CDR CSVs, pushes to Loki | 127.0.0.1:12345 |
| Loki | log store (`{job="freeswitch"}`, `{job="cdr"}`) | 127.0.0.1:3100 |
| `kntu-pbx-metrics.timer` | every 15 s writes `kntu_pbx_up`, `kntu_pbx_active_calls`, `kntu_pbx_active_channels`, `kntu_pbx_registrations` (number of registered devices, read from `sofia status profile internal reg`), `kntu_pbx_container_cpu_percent`, `kntu_pbx_container_memory_bytes` | file `/var/lib/kntu-pbx/metrics/kntu_pbx.prom` |
| node-exporter | host metrics + the PBX textfile metrics | 127.0.0.1:9100 |
| Prometheus | time-series store | 127.0.0.1:9090 |
| Grafana | dashboard **KNTU PBX · Overview** (provisioned, refresh 30 s, any time range) | 0.0.0.0:3000 |

The dashboard shows PBX status, concurrent calls, registrations, SIP errors (auth failures and failed call hangups from the log), recent warnings/errors, container and host CPU/RAM, and the latest CDRs. Grafana's admin password is `grafana_admin_password` from the inventory, or a generated one in `Ansible/credentials/grafana_admin_password`. It only applies when Grafana starts with an empty database; if it was changed in the web UI, put it back with `podman exec kntu_mon_grafana grafana cli --homepath /usr/share/grafana --config /etc/grafana/grafana.ini admin reset-admin-password '<password from that file>'`.

**Alert rules (KPBX-57)** are provisioned from `Ansible/templates/grafana-alerting.yaml.j2` and listed in Grafana under *Alerting → Alert rules* (folder *KNTU PBX*). The thresholds are inventory variables:

| Rule (KNTU PBX …) | Severity | Fires when |
|------|------|-----------|
| service is down | critical | FreeSWITCH does not answer, or its metrics are missing or older than 2 minutes |
| event socket unavailable | critical | the call tracking has no event socket connection, or does not run |
| call database failure | critical | the call tracking cannot write its database |
| registrations lost | critical | more than `alert_registration_drop_percent` (50) % of the devices of the last hour are gone |
| disk almost full | critical | a file system is over `alert_disk_percent` (85) % |
| SIP errors increasing | warning | more than `alert_sip_errors_threshold` (20) failed registrations or calls in `alert_sip_errors_window` (5) minutes |
| call failure rate abnormal | warning | over `alert_call_failure_percent` (50) % of at least `alert_call_failure_min_calls` (10) calls failed in 15 minutes |
| call control failing | warning | `alert_callcontrol_failures_threshold` (3) failed hold / resume / hang-up commands in 5 minutes |
| concurrent calls excessive | warning | more than `alert_concurrent_calls_threshold` (50) calls |
| CPU usage high / memory usage high | warning | over `alert_cpu_percent` / `alert_memory_percent` (90) % for 5 minutes |

## E-mail alerts

Grafana decides when an alert fires; `kntu-pbx-alertd` on the PBX host sends the mail. It queues and retries mails, sends one mail per alert within the cooldown, limits the mails per hour and records every delivery.

1. In `group_vars/pbx_servers/main.yml` of the environment:

   ```yaml
   alert_email_enabled: true
   alert_email_smtp_host: smtp.example.org
   alert_email_smtp_port: 587
   alert_email_smtp_tls: starttls            # starttls | ssl | none
   alert_email_from: pbx@example.org
   alert_email_recipients: [ops@example.org]
   alert_email_test_recipient: qa@example.org
   alert_email_min_severity: warning         # info | warning | critical
   alert_email_cooldown_minutes: 30
   ```

2. `alert_email_smtp_username` and `alert_email_smtp_password` belong in the encrypted `vault.yml`.
3. Run `deploy_monitoring.yml` with `--ask-vault-pass`. It logs in to the mail server and shows the result, without sending anything.
4. On the server:

   ```bash
   kntu-pbx-alertctl check                      # configuration and SMTP login, sends nothing
   kntu-pbx-alertctl test --severity critical   # one mail marked [TEST], to the test recipient only
   kntu-pbx-alertctl status                     # known alerts, delivery status of the last mails
   ```

`alert_webhook_url` adds a second receiver (a chat bridge, a ticket system) that gets the same alerts as JSON. The notifier also polls Grafana and Prometheus and mails when one of them stays down. When the whole host is down, nobody sends a mail: watch it from outside as well.

## Automated tests

**Without a server.** The unit tests need only Python; the lab needs Docker (or Podman with `LAB_ENGINE=podman`) and Ansible, and starts this repository's configuration in a local FreeSWITCH:

```bash
pytest tests/unit
tests/lab/lab.sh up
tests/lab/lab.sh test tests/test_multicall.py
tests/lab/lab.sh down
tests/lab/alerting.sh          # alert rules in a real Grafana, mails to a local SMTP server; about 20 minutes
```

**Against a deployed PBX.** These suites run from any machine the PBX can reach by SIP (the PBX itself is fine — use its SIP address, not `127.0.0.1`, because FreeSWITCH binds the server IP only). SIPp **3.7 or newer** is required for the first one; the second uses the pure-Python softphones in `tests/onserver/pbxtest.py` (no SIPp, no root). Both check the PBX through `fs_cli`: set `KNTU_SSH_HOST` so that the tests can run it over SSH, or run where `podman` can exec into the container.

```bash
# Debian/Ubuntu: apt install sip-tester   (provides the sipp binary)
pip install -r tests/requirements.txt
export KNTU_PBX_HOST=192.168.21.52 KNTU_SIP_PASSWORD='<password of the test extensions>' KNTU_SSH_HOST=root@192.168.21.52
pytest -v tests/
```

| Test file | Checks |
|-----------|--------|
| `test_sip_calls.py` (SIPp, KPBX-48/49) | REGISTER with digest auth; wrong password rejected; INVITE → 407 → INVITE + auth → 180/200 → ACK → BYE; hunting: 1st contact CANCELled after `leg_timeout` (15 s), 2nd answers; 1st contact answers 486, 2nd answers at once; conference join (room 3100, membership checked) |
| `test_pbx_features.py` (softphones, KPBX-37/38/39/41/42/44) | PIN room: right PIN joins, wrong PIN is rejected, unprovisioned 30XX refused, members wait for the moderator (`wait_mod` until a moderator joins), a PIN cannot shadow an extension; ad-hoc 3-way merge (held call → 3 members, one leaves, two stay; nothing merged without hold or from another phone of the same extension); blast dial 3100 calls every member; voicemail: unanswered call → voicemail, disabled → hangs up, `*98` login |
| `test_multicall.py` (softphones) | second and third call to a busy phone; hold and resume from either side with `sendonly` and `inactive`; who hears whom; the announcement; states, times and commands of `kntu-pbx-calls` (set `KNTU_CALLS_CLI`, e.g. `"ssh root@<pbx> kntu-pbx-calls"`, otherwise these tests are skipped) |
| `unit/` | call state machine, event socket client, e-mail notifier |

Test extensions: `1016`–`1019` (SIPp caller `1018`, callee `1019`; change with `KNTU_TEST_CALLER` / `KNTU_TEST_CALLEE`). Other settings are listed in `tests/sipp_helper.py`. The wrong-password test causes one `SIP auth failure`, well below the Fail2Ban limit. A third suite, `tests/onserver/acceptance.py` (34 checks: core, profiles, registration, media path, calls, voicemail, PIN conference, blast dial, 3-way merge), runs **on the PBX server** with `python3 acceptance.py`.

**Manual acceptance test plan** (for the acceptance review): [`docs/ACCEPTANCE_TEST_PLAN.md`](docs/ACCEPTANCE_TEST_PLAN.md) — 24 test cases done by hand with softphones, the server terminal and a browser, one *Pass / Fail* per backlog item.

Security checks by hand (KPBX-35), from a machine other than the PBX — `tests/onserver/pbxtest.py scan`:

```bash
python3 tests/onserver/pbxtest.py scan --mode register --count 7 --pps 1   # 5 wrong passwords -> ban (fail2ban.log: "Ban <ip>")
python3 tests/onserver/pbxtest.py scan --mode flood --count 600 --pps 150  # rate limit: nft list table inet kntu_sip_guard
ssh root@<pbx> fail2ban-client set freeswitch-sip unbanip <your ip>
```

**Load / stress test** (on the PBX server, needs `podman` and `sipp`). FreeSWITCH binds the server's IP, not loopback, so use that address:

```bash
KNTU_PBX_HOST=192.168.21.52 KNTU_TEST_LOCAL_IP=192.168.21.52 KNTU_SIP_PASSWORD='…' python3 tests/load/stress_test.py --steps 5,10,20,40 --hold 20
```

Each step holds N concurrent calls while CPU/RAM of `kntu_pbx_core` and FreeSWITCH's active calls are sampled; the capacity report is written to `tests/load/reports/` (git-ignored). Calls are started at up to `--max-rate` (10) per second: FreeSWITCH accepts at most 30 new sessions per second (`sessions-per-second` in `switch.conf.xml`) and counts every call leg as a session, so a step that starts all calls at once merely measures that throttle.

## Backup & restore

`deploy_pbx.yml` installs `kntu-pbx-backup.timer` (daily 02:30, `Persistent=true`). It archives `/opt/kntu-pbx-core/freeswitch` (= `/etc/freeswitch`) and `/var/log/freeswitch/cdr-csv` to `/var/backups/kntu-pbx/kntu-pbx-<date>.tar.gz`, keeps the newest 14 (`backup_keep`) and points `latest.tar.gz` at the newest. The deploy runs a backup (and a restore test) when it changed something, or when the newest backup is older than a day. Settings and the CDR retention period are in `/etc/default/kntu-pbx-backup`.

```bash
systemctl start kntu-pbx-backup.service                 # backup now
kntu-pbx-restore.sh --verify                            # restore test: extract + check, no changes
kntu-pbx-restore.sh /var/backups/kntu-pbx/kntu-pbx-20261213-023000.tar.gz   # real restore + container restart
```

A real restore keeps the replaced config as `/opt/kntu-pbx-core/freeswitch.before-restore-<date>`.

## Demo

The live demo checklist (CLI, sequential hunting, blast dial, Grafana dashboard) is in [docs/DEMO.md](docs/DEMO.md).

## Known issues

Details and fixes are in the [full documentation](docs/DOCUMENTATION.md#12-known-issues--recommended-fixes).

Still open:

1. **Demo credentials.** All 20 users share the SIP password `1234`, and each voicemail PIN equals the extension number. Until the SIP password is changed, FreeSWITCH logs `WARNING: Change default_password in vars.xml!` for every call.
2. **The image tag is `latest`.** Set `pbx_image` to a digest in production, so that a redeploy cannot bring a different FreeSWITCH version.
3. **Stock in-call features are not reachable.** Pickup (`886`, `*8`, `**<ext>`), `*69` and the in-call keys `*1`–`*4` are set up by the stock `Local_Extension`, which the sequential hunting replaces for every extension.
4. **Without `alert_email_enabled` or `alert_webhook_url` nobody is notified.** The rules fire in Grafana only.
5. **Stale PIN entries on the test server.** The FreeSWITCH database still holds PINs for `1000` and `2001`. They are harmless now (only 30XX numbers are looked up) and can be removed with `Remove-FsConferenceRoom`.

Fixed in this revision (details in the documentation): the PBX and monitoring stacks stayed down after a reboot; the PIN prompt gave the caller 8 **milliseconds** to type (the timeout was passed in the wrong unit), so every first attempt failed with a false "invalid PIN"; a PIN stored for an extension number shadowed that extension; the ad-hoc 3-way merge also merged unrelated calls made from another phone of the same extension, and every endpoint with several concurrent calls (load test: 20 % failed calls, an orphaned conference) had its calls merged — it now only merges a call that is on hold; the Sprint 4 fixes (CDR format, log rotation, Fail2Ban visibility, event-socket ACL) had been rolled back on the server by a deploy from an older checkout; `deploy_pbx.yml` recreated the container on every run; the monitoring playbook always recreated the stack; there was no SIP rate limit, no CDR retention, no alert rules, no `Get-FsRegistration` / `Get-FsActiveCall` / `Get-FsConference` / `Set-FsConference`, no comment-based help and no unit tests; the load test exceeded FreeSWITCH's sessions-per-second limit; the deprecated `rtp-timeout-sec` profile parameters logged warnings on every start. Earlier: the malformed `default_password` line in `vars.xml`; missing prompts; failed SIP authentications were not logged; the Fail2Ban filter did not match FreeSWITCH's log format; logrotate renamed the log without FreeSWITCH re-opening it; the registrations metric counted one row per extension; CDRs showed the internal routing target instead of the dialled number; the container ran in UTC; `mod_signalwire` produced an `[ERR]` line every few minutes; the SIPp scenarios did not work with SIPp 3.7.

## Full documentation

See **[docs/DOCUMENTATION.md](docs/DOCUMENTATION.md)**. It covers deployment internals, how the FreeSWITCH config is loaded, SIP profiles, users, each call scenario step by step, operations, adding users and extensions, security hardening and troubleshooting.
