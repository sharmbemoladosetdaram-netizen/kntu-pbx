# KNTU PBX

A FreeSWITCH-based IP-PBX. It runs in a Podman container and is deployed with Ansible.

The repository holds three things:

- **The full FreeSWITCH configuration** (`config/freeswitch`). It starts from the stock FreeSWITCH 1.10 "vanilla" config and adds the project's own changes.
- **Ansible playbooks** (`Ansible/`). One prepares a server; the other ships the config and (re)starts the PBX container.
- **Custom call scenarios**: sequential hunting with call confirmation, permanent conference rooms, and an "emergency meeting" conference that dials out to everyone.

> **Status:** early stage / lab setup. The config still uses FreeSWITCH demo defaults, including the SIP password `1234` and the event-socket password `ClueCon`. Read [Security](docs/DOCUMENTATION.md#11-security-hardening) before exposing the server to any network you don't control.

---

## Contents

- [Architecture](#architecture)
- [Repository layout](#repository-layout)
- [Quick start](#quick-start)
- [Dial plan cheat sheet](#dial-plan-cheat-sheet)
- [Common operations](#common-operations)
- [Management CLI (KntuPbxManager)](#management-cli-kntupbxmanager)
- [Conference](#conference)
- [Security](#security)
- [Call detail records (CDR)](#call-detail-records-cdr)
- [Monitoring](#monitoring)
- [Automated tests](#automated-tests)
- [Backup & restore](#backup--restore)
- [Demo](#demo)
- [Known issues](#known-issues)
- [Full documentation](#full-documentation)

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
        LOG --> AL
        MT["kntu-pbx-metrics.timer<br/>calls · registrations · CPU/RAM"] --> NE
        FS -. fs_cli / podman stats .-> MT
    end

    A -- SSH --> Server
    T -- unarchive --> D
    P1[SIP phones / softphones] -- "SIP 5060 + RTP" --> FS
    P2[SIP trunk / carrier] -- "SIP 5080 + RTP" --> FS
    QA -- "SIP 5060" --> FS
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
│   │   ├── KntuPbxManager/           # PowerShell management module
│   │   ├── monitoring/               # Alloy, Loki, Prometheus, Grafana (+ dashboard) compose stack
│   │   ├── metrics/                  # kntu-pbx-metrics.py + systemd timer (PBX metrics)
│   │   └── backup/                   # backup / restore scripts + systemd timer
│   ├── inventory/
│   │   ├── infrastructure.yml        # inventory template for server preparation
│   │   └── pbx.yml                   # inventory template for PBX deployment
│   └── playbook/
│       ├── infrastructure.yml        # installs podman, PowerShell, Fail2Ban, logrotate
│       ├── deploy_pbx.yml            # ships config, (re)starts the PBX, installs backups
│       └── deploy_monitoring.yml     # log & metric pipeline + Grafana dashboard
├── config/
│   └── freeswitch/                   # complete /etc/freeswitch tree
│       ├── freeswitch.xml            # root config, includes everything else
│       ├── vars.xml                  # global variables (passwords, domain, codecs, ports)
│       ├── autoload_configs/         # per-module config (modules.conf.xml, sofia, conference, …)
│       ├── sip_profiles/             # internal (5060) and external (5080) SIP profiles
│       ├── directory/default/        # SIP users 1000–1019 (+ demo users)
│       └── dialplan/
│           ├── default.xml           # "default" context (stock demo extensions)
│           ├── default/              # ← project-specific extensions live here
│           │   ├── 01_sequential.xml # 2222: sequential hunt 1001→1002→1003
│           │   └── 02_conference.xml # 30xx rooms, 3100 auto-dial-out meeting
│           └── public.xml            # "public" context (unauthenticated / trunk calls)
├── docs/
│   ├── DOCUMENTATION.md              # full technical documentation
│   └── DEMO.md                       # live demo checklist
├── tests/
│   ├── sipp/                         # SIPp scenarios (register, call, callee variants)
│   ├── test_sip_calls.py             # Pytest: register, basic call, hunting, conference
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

- RHEL / Rocky / Alma / CentOS Stream (needed by `deploy_pbx.yml`, which uses `dnf`). Debian/Ubuntu works for `infrastructure.yml` only; see [Known issues](#known-issues).
- SSH access as root or as a sudo user
- Internet access to pull the container image

### 2. Fill in the inventory

The inventory files hold `{{ … }}` **placeholders**. Ansible does not template them, so they are not valid YAML as committed. Replace them with real values:

```yaml
# Ansible/inventory/pbx.yml
all:
  children:
    pbx_servers:
      hosts:
        server1:
          ansible_host: 203.0.113.10
          ansible_user: root
          # prefer SSH keys; if you must use passwords, keep them in an Ansible Vault file
          # ansible_password: "{{ vault_ansible_password }}"
          # ansible_become_pass: "{{ vault_become_pass }}"
```

### 3. Prepare the server (installs Podman)

```bash
ansible-playbook -i Ansible/inventory/pbx.yml Ansible/playbook/infrastructure.yml
```

### 4. Deploy the PBX

```bash
ansible-playbook -i Ansible/inventory/pbx.yml Ansible/playbook/deploy_pbx.yml
```

Run this again whenever you change anything under `config/freeswitch`. It stops the container, ships the new config and starts it again.

### 5. Open the firewall

| Port | Proto | Purpose |
|------|-------|---------|
| 5060 | UDP/TCP | SIP, internal profile (phones register here) |
| 5080 | UDP/TCP | SIP, external profile (trunks / inbound DIDs) |
| 16384–32768 | UDP | RTP media (FreeSWITCH default range) |
| 5066 / 7443 | TCP | SIP over WebSocket / secure WebSocket (WebRTC) |
| 8081 / 8082 | TCP | Verto (WebRTC) ws / wss |
| **8021** | TCP | Event Socket. **Do not expose.** Block it from the outside. |

### 6. Register a phone

Point any SIP softphone (Zoiper, Linphone, MicroSIP, …) at the server:

| Field | Value |
|-------|-------|
| Username / Auth ID | `1001` (any of `1000`–`1019`) |
| Password | `1234` (`default_password` in `vars.xml`; **change it**) |
| Domain / Server | server IP, port `5060` |

Call another registered extension or a conference room (`3000`) to check that audio works.

## Dial plan cheat sheet

| Number | What happens | Defined in |
|--------|--------------|------------|
| any existing extension (`1000`–`1019`, …) | **Sequential hunting:** every device registered for that extension rings in turn, 15 s each (`leg_timeout`); a reject or timeout moves to the next device. If none answers, the call goes to voicemail (unless disabled). | `dialplan/default/01_sequential.xml`, `scripts/seq_contacts.lua`, `03_voicemail.xml` |
| room with a PIN | PIN-protected conference with moderator (see [Conference](#conference)) | `dialplan/default/00_pin_conference.xml` |
| `3000`–`3099` | **Conference rooms.** Callers dialing the same number land in the same room. | `dialplan/default/02_conference.xml` |
| `3100` | **Blast dial / emergency meeting:** joins conference 3100 and auto-dials 1001, 1002 and 1003 into it | `dialplan/default/02_conference.xml` |
| `*97` | Check your own voicemail | `dialplan/default/03_voicemail.xml` |
| `4000` / `*98` | Voicemail main menu | stock |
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
sofia status profile internal reg   # who is registered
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
Set-FsSequentialHunt / Get-FsSequentialHunt  # sequential hunting settings
Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321   # PIN-protected room
Get-FsConferenceRoom                         # rooms, PINs, live state
Enable-FsVoicemail / Disable-FsVoicemail / Get-FsVoicemail / Get-FsVoicemailMessage
Get-Command -Module KntuPbxManager           # full list
```

## Conference

| Number | Behaviour | File |
|--------|-----------|------|
| room with a PIN (`Set-FsConferenceRoom`) | The first caller whose extension equals the room number becomes **moderator** and opens the room; others must enter the PIN (Persian prompts in `sounds/fa/conf`). A closed room plays "not active". | `dialplan/default/00_pin_conference.xml` |
| `3000`–`3099` | Permanent rooms, no PIN | `dialplan/default/02_conference.xml` |
| `3100` | **Blast dial:** joins room 3100 and auto-dials 1001, 1002, 1003 into it | `dialplan/default/02_conference.xml` |

## Security

- **Fail2Ban** (`infrastructure.yml`): bans IPs that produce more than `fail2ban_sip_maxretry` `SIP auth failure` lines within `fail2ban_sip_findtime` seconds, on the SIP ports. It reads `/var/log/freeswitch/freeswitch.log`, which is bind-mounted from the container.
- **logrotate** rotates the SIP and Fail2Ban logs daily (`security_log_rotate_days`).
- **Demo config removed** (unused default XML files), `disable_system_api_commands=true`.
- **No secrets in Git**: SIP test password and Grafana admin password come from environment / inventory; a generated Grafana password is stored in `Ansible/credentials/` (git-ignored).
- Monitoring services (Loki, Prometheus, node-exporter, Alloy) listen on `127.0.0.1` only; only Grafana (`3000/tcp`) is reachable — allow it from admin networks only.

See [Security hardening](docs/DOCUMENTATION.md#11-security-hardening) for the full checklist.

## Call detail records (CDR)

`mod_cdr_csv` writes one CSV row per call (A-leg) to `/var/log/freeswitch/cdr-csv/Master.csv` on the host (plus per-user files), using the `kntu` template in `autoload_configs/cdr_csv.conf.xml`:

```
start_stamp,answer_stamp,end_stamp,caller_id_number,caller_id_name,destination_number,context,duration,billsec,hangup_cause,uuid
"2026-12-08 10:15:02","2026-12-08 10:15:07","2026-12-08 10:16:49","1001","Extension 1001","1002","default","107","102","NORMAL_CLEARING","…"
```

`duration` = end − start, `billsec` = end − answer. `podman exec kntu_pbx_core fs_cli -x 'cdr_csv rotate'` rotates the files.

## Monitoring

```bash
ansible-playbook -i Ansible/inventory/pbx.yml Ansible/playbook/deploy_monitoring.yml
```

| Component | Role | Listens |
|-----------|------|---------|
| Grafana Alloy | tails `freeswitch.log` (label `level`) and the CDR CSVs, pushes to Loki | 127.0.0.1:12345 |
| Loki | log store (`{job="freeswitch"}`, `{job="cdr"}`) | 127.0.0.1:3100 |
| `kntu-pbx-metrics.timer` | every 15 s writes `kntu_pbx_up`, `kntu_pbx_active_calls`, `kntu_pbx_active_channels`, `kntu_pbx_registrations`, `kntu_pbx_container_cpu_percent`, `kntu_pbx_container_memory_bytes` | file `/var/lib/kntu-pbx/metrics/kntu_pbx.prom` |
| node-exporter | host metrics + the PBX textfile metrics | 127.0.0.1:9100 |
| Prometheus | time-series store | 127.0.0.1:9090 |
| Grafana | dashboard **KNTU PBX · Overview** (provisioned, refresh 30 s, any time range) | 0.0.0.0:3000 |

The dashboard shows PBX status, concurrent calls, registrations, SIP errors (auth failures and failed call hangups from the log), recent warnings/errors, container and host CPU/RAM, and the latest CDRs. Grafana's admin password is `grafana_admin_password` from the inventory, or a generated one in `Ansible/credentials/grafana_admin_password`.

## Automated tests

SIPp plays the phones, Pytest runs the scenarios and judges them by SIPp's exit code. Run them from any machine the PBX can reach by SIP (the PBX itself is fine):

```bash
# Debian/Ubuntu: apt install sip-tester   (provides the sipp binary)
pip install -r tests/requirements.txt
export KNTU_PBX_HOST=192.168.21.52 KNTU_SIP_PASSWORD='<password of the test extensions>'
pytest -v tests/                 # KNTU_PBX_CONTAINER=kntu_pbx_core also checks conference membership via fs_cli
```

| Test | Checks |
|------|--------|
| `test_register_with_test_credentials` | REGISTER → 401 → REGISTER + digest → 200 OK |
| `test_register_with_wrong_password_is_rejected` | wrong password never gets 200 OK |
| `test_basic_call_invite_to_bye` | INVITE → 407 → INVITE + auth → 180/200 → ACK → BYE → 200 |
| `test_hunting_timeout_moves_to_next_contact` | 1st contact rings, is CANCELled after `leg_timeout` (15 s), 2nd answers |
| `test_hunting_reject_moves_to_next_contact` | 1st contact answers 486, 2nd answers at once |
| `test_conference_join` | room `3050` answers and the caller joins |

Test extensions default to `1018` (caller) and `1019` (callee); change them with `KNTU_TEST_CALLER` / `KNTU_TEST_CALLEE`. Other settings are listed in `tests/sipp_helper.py`. The wrong-password test causes one `SIP auth failure`, well below the Fail2Ban limit.

**Load / stress test** (on the PBX server, needs `podman` and `sipp`):

```bash
KNTU_PBX_HOST=127.0.0.1 KNTU_SIP_PASSWORD='…' python3 tests/load/stress_test.py --steps 5,10,20,40 --hold 20
```

Each step holds N concurrent calls while CPU/RAM of `kntu_pbx_core` and FreeSWITCH's active calls are sampled; the capacity report is written to `tests/load/reports/` (git-ignored).

## Backup & restore

`deploy_pbx.yml` installs `kntu-pbx-backup.timer` (daily 02:30, `Persistent=true`). It archives `/opt/kntu-pbx-core/freeswitch` (= `/etc/freeswitch`) and `/var/log/freeswitch/cdr-csv` to `/var/backups/kntu-pbx/kntu-pbx-<date>.tar.gz`, keeps the newest 14 (`backup_keep`) and points `latest.tar.gz` at the newest. Every deploy runs one backup and a restore test.

```bash
systemctl start kntu-pbx-backup.service                 # backup now
kntu-pbx-restore.sh --verify                            # restore test: extract + check, no changes
kntu-pbx-restore.sh /var/backups/kntu-pbx/kntu-pbx-20261213-023000.tar.gz   # real restore + container restart
```

A real restore keeps the replaced config as `/opt/kntu-pbx-core/freeswitch.before-restore-<date>`.

## Demo

The live demo checklist (CLI, sequential hunting, blast dial, Grafana dashboard) is in [docs/DEMO.md](docs/DEMO.md).

## Known issues

These are found in the current config. Details and fixes are in the [full documentation](docs/DOCUMENTATION.md#12-known-issues--recommended-fixes).

1. **Event Socket is open to the world.** It listens on `::` port 8021 with the default password `ClueCon`, and host networking puts that on the public interface.
2. **Demo credentials.** All 20 users share the SIP password `1234`.
3. **Malformed line in `vars.xml`.** The `default_password` line is missing its closing `/>`.
4. **`deploy_pbx.yml` only works on RHEL-family hosts.** It uses `dnf`, while `infrastructure.yml` also supports Debian.
5. **Inventory files are not valid YAML until you fill them in.** Unquoted `{{ … }}` placeholders.
6. **Unused variables.** `project_dir`, `freeswitch_version` and `pwsh_version` in `pbx.yml` are never used. The image tag is `latest`, and the path `/opt/kntu-pbx-core` is hard-coded.

## Full documentation

See **[docs/DOCUMENTATION.md](docs/DOCUMENTATION.md)**. It covers deployment internals, how the FreeSWITCH config is loaded, SIP profiles, users, each call scenario step by step, operations, adding users and extensions, security hardening and troubleshooting.
