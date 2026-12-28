# KNTU PBX — Acceptance Test Plan (ATP)

Manual test procedure for the backlog of Sprint 3 (`backlog_3.tex`) and Sprint 4 (`backlog_4.tex`).
Every test is done by hand: with softphones, on the server terminal and in a browser. For each step
the **Expected** column says what you must see for a *Pass*.

- **Version / date:** 2026-12-20 · **System:** PBX server `192.168.21.52` (FreeSWITCH 1.11.3 in the `kntu_pbx_core` container)
- **Time needed:** about 45 minutes (AT-21, the demo rehearsal, and the optional reboot not counted)

---

## 1. What you need

| Item | Details |
|------|---------|
| Softphones | 4 SIP softphones (Zoiper, Linphone, MicroSIP, …) on a PC / phone that can reach the server. Register the accounts **1001, 1002, 1003, 1004**: password `1234`, server **and** domain `192.168.21.52` |
| Server terminal | `ssh root@192.168.21.52` |
| Browser | Grafana at `http://192.168.21.52:3000`, user `admin`. The password is in the file `Ansible/credentials/grafana_admin_password` on the project laptop |
| Project laptop | The repository with Ansible, `pytest` and SIPp 3.7+ (for AT-10, AT-18) |

**How to read the steps**

| Written as | Means |
|------------|-------|
| **PBX:** `command` | On the server: `podman exec kntu_pbx_core fs_cli -x 'command'` |
| **PS>** `command` | On the server type `pwsh` first, then the command (PowerShell management CLI) |
| Phone **100x** | The softphone registered as extension 100x |
| `<PC-IP>` | The IP address of the PC the softphones run on |

**Rules**

1. Do the tests in order; they build on each other (phones stay registered).
2. Hang up all phones at the end of every test.
3. Clean-up steps are part of the test (unban, restore the member list, switch voicemail on again).

---

## 2. Sprint 4 — quick check (about 10 minutes)

The shortest proof that Sprint 4 works as expected: nine steps, one Sprint 4 backlog item each.
They are the same tests as AT-12 to AT-21 below, only shortened.

| # | Do this | You see | Backlog |
|---|---------|---------|---------|
| 1 | Phone **1001** calls `1002`, **1002** answers, hang up. Then on the server: `tail -n 1 /var/log/freeswitch/cdr-csv/Master.csv` | One line with **11 quoted fields**: start, answer and end time, `1001`, caller name, `1002`, `default`, duration, billed seconds, `NORMAL_CLEARING`, call ID | KPBX-45 |
| 2 | Browser: `http://192.168.21.52:3000` (user `admin`, password file `Ansible/credentials/grafana_admin_password`). Open the dashboard **KNTU PBX · Overview**. | *PBX status* `UP`, *Registrations* = number of phones; the page refreshes by itself (30 s) and the time range can be changed | KPBX-46, 47 |
| 3 | Grafana menu *Alerting → Alert rules*. | **KNTU PBX service is down** and **KNTU PBX SIP errors increasing**, state **Normal** | KPBX-57 |
| 4 | Project laptop, in the project folder: `export KNTU_PBX_HOST=192.168.21.52 KNTU_SIP_PASSWORD=1234 KNTU_SSH_HOST=root@192.168.21.52` then `pytest -v tests/` (5 minutes) | `18 passed` | KPBX-48, 49 |
| 5 | Server: go to `/root/kntu-tests` and run the load test below (3 minutes) | `5 of 5`, `10 of 10`, `20 of 20`, `40 of 40` calls successful; a report file is written | KPBX-51 |
| 6 | Server: `systemctl start kntu-pbx-backup.service`, then `kntu-pbx-restore.sh --verify` | `verify OK: /var/backups/kntu-pbx/latest.tar.gz (… files, … CDR files)` | KPBX-50 |
| 7 | Server: `grep rotate /etc/logrotate.d/kntu-pbx-security /etc/logrotate.d/kntu-pbx-cdr` | `rotate 14` (logs) and `rotate 180` (CDRs) | KPBX-58 |
| 8 | Server: `pwsh -Command "Invoke-Pester /root/.local/share/powershell/Modules/KntuPbxManager/Tests"` (15 seconds) | `Tests Passed: 69, Failed: 0, Skipped: 0, …` | KPBX-59 |
| 9 | Open `README.md` (sections *Security*, *Conference*, *Management CLI*, *Monitoring*; the architecture diagram) and `docs/DEMO.md` | Both are complete | KPBX-52, 53 |

Step 5, the load test:

```bash
cd /root/kntu-tests
KNTU_PBX_HOST=192.168.21.52 KNTU_TEST_LOCAL_IP=192.168.21.52 KNTU_SIP_PASSWORD=1234 python3 load/stress_test.py --steps 5,10,20,40 --hold 20
```

Each step prints a line with `'successful'` equal to `'step_calls'` and `'failed': 0`, for example
`'step_calls': 40, 'successful': 40, 'failed': 0`. The last line names the report (`Report: …/capacity-<date>.md`).

Optional (6 more minutes): see an alert fire — AT-17.

---

## 3. Result sheet

Fill in *Pass* or *Fail* after each test.

| ID | Sprint | Backlog item | Test | Result |
|----|--------|--------------|------|--------|
| AT-01 | 3 + 4 | KPBX-36, 48 | Register and make a call | |
| AT-02 | 4 | KPBX-49 | Sequential hunting | |
| AT-03 | 3 | KPBX-37, 44, 56 | PIN conference room | |
| AT-04 | 3 | KPBX-37 | Wait for the moderator | |
| AT-05 | 3 | KPBX-38, 39 | Ad-hoc 3-way conference | |
| AT-06 | 3 | KPBX-41 | Blast dial 3100 and its member list | |
| AT-07 | 3 | KPBX-42 | Voicemail | |
| AT-08 | 3 | KPBX-40, 55 | Management CLI: registrations, calls, help | |
| AT-09 | 3 | KPBX-35, 36, 44 | SIP scanner ban, rate limit, demo config removed | |
| AT-10 | 3 | KPBX-43 | Deploy once, deploy again | |
| AT-11 | 3 | KPBX-54 | Log rotation | |
| AT-12 | 4 | KPBX-45 | Call detail records (CDR) | |
| AT-13 | 4 | KPBX-58 | Retention of logs and CDRs | |
| AT-14 | 4 | KPBX-50 | Daily backup and restore test | |
| AT-15 | 4 | Sprint 4 (stability) | PBX and monitoring start after a restart | |
| AT-16 | 4 | KPBX-46, 47 | Grafana dashboard | |
| AT-17 | 4 | KPBX-57 | Alert rules fire and resolve | |
| AT-18 | 4 | KPBX-48, 49 | SIP test suite (SIPp / pytest) | |
| AT-19 | 4 | KPBX-51 | Load test | |
| AT-20 | 4 | KPBX-59 | PowerShell unit tests (Pester) | |
| AT-21 | 4 | KPBX-52, 53 | Documentation and demo rehearsal | |
| AT-22 | extension | multi-call | Second call to a busy phone, hold, resume | |
| AT-23 | extension | hold audio | Announcement for the party on hold | |
| AT-24 | extension | e-mail alerts | Test mail and a real alert by mail | |

---

## 4. Test cases

### Part 1 — Making calls

#### AT-01 · Register and make a call (KPBX-36, KPBX-48, Sprint 3 + 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Register the four softphones. | Every phone shows **Registered**. PBX: `sofia status profile internal reg` lists 1001–1004. |
| 2 | Phone **1001** calls `1002`; **1002** answers. | You hear each other. PBX: `show calls count` → `1 total.` |
| 3 | **1001** hangs up. | The call ends on both phones. PBX: `show calls count` → `0 total.` |

#### AT-02 · Sequential hunting (KPBX-49, Sprint 4)

Precondition: extension **1002** is registered on **two** devices or softphone instances. The one that rings first is called **A**, the other **B**.

| # | Do this | Expected |
|---|---------|----------|
| 1 | Phone **1001** calls `1002`. Do not answer on A. | A rings for **15 seconds**. |
| 2 | Wait. Answer on B when it rings. | After 15 s A stops and **B rings**. Answer on B: you are connected. Hang up. |
| 3 | **1001** calls `1002` again; press **Reject** on A at once; answer on B. | B rings **immediately** (no 15 s wait). Hang up. |

#### AT-03 · PIN conference room (KPBX-37, KPBX-44, KPBX-56, Sprint 3)

Precondition: PS> `Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321` → `Conference room 3010 configured (… verified).`

| # | Do this | Expected |
|---|---------|----------|
| 1 | Phone **1002** dials `3010`. | The call is answered; a **Persian** prompt asks for the PIN. |
| 2 | When the prompt has ended, dial `1111` and press `#`. | A Persian **"invalid PIN"** prompt; then the call ends by itself. |
| 3 | PBX: `conference list` | `+OK No active conferences.` — nobody was let in. |
| 4 | **1002** dials `3010` again; when the prompt has ended, dial `4321#`. | You are in the room. PBX: `conference list` → `Conference 3010-192.168.21.52 (1 member …)` and a member line containing `1002`. |
| 5 | Hang up. **1002** dials `3099` (no PIN configured). | A Persian **"room not active"** prompt; the call ends. |

#### AT-04 · Wait for the moderator (KPBX-37, KPBX-56, Sprint 3)
`
Precondition: PS> `Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321 -Moderators 1001`

| # | Do this | Expected |
|---|---------|----------|
| 1 | Phone **1002** dials `3010`, enters `4321#`. | A Persian "wait for the moderator" prompt, then **music on hold**. |
| 2 | PBX: `conference list` | The conference flags contain **`wait_mod`**. |
| 3 | Phone **1001** (the moderator) dials `3010`. | **No PIN is asked**; 1001 joins. |
| 4 | Talk on both phones. | The music on 1002 has stopped; you hear each other. |
| 5 | PBX: `conference list` | `(2 members …)`, flags **without** `wait_mod`; member `1001` has the flag `moderator`. Hang up both. |

Clean-up: PS> `Remove-FsConferenceRoom -RoomNumber 3010 -Confirm:$false`

#### AT-05 · Ad-hoc 3-way conference (KPBX-38, KPBX-39, Sprint 3)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Phone **1001** calls `1002`; **1002** answers. | You hear each other. |
| 2 | On **1001** press **Hold**. | 1002 hears music on hold. |
| 3 | On **1001** open a **second line** and call `1003` (do not end the first call); **1003** answers. | **All three** can talk at once. The first line on 1001 is released by the PBX. |
| 4 | PBX: `conference list` | `Conference conf_1001@default (3 members …)` with members 1001, 1002 and 1003. |
| 5 | **1002** hangs up. | 1001 and 1003 **stay connected** (`2 members`). Hang up. |

#### AT-06 · Blast dial 3100 and its member list (KPBX-41, Sprint 3)

| # | Do this | Expected |
|---|---------|----------|
| 1 | PS> `Get-FsConference -Name 3100` | `Type: BlastDial`, `MemberList: 1001, 1002, 1003`. |
| 2 | Phone **1004** dials `3100`. | 1001, 1002 and 1003 ring **at the same time**; the caller is shown as `Emergency_Meeting` / `3100`. |
| 3 | Answer on 1001, 1002 and 1003. | All four can talk. PBX: `conference 3100 list` → `Conference 3100@default (4 members …)`. Hang up all. |
| 4 | PS> `Set-FsConference -Members 1001,1002` | `Blast dial 3100 now calls: 1001, 1002 (verified).` and `FreeSWITCH: +OK` (config reloaded). `Get-FsConference -Name 3100` → `MemberList: 1001, 1002`. |
| 5 | PS> `Set-FsConference -Members 1001,1002,1999` | Red error: `Cannot add '1999' … it is not an extension of the PBX.` |
| 6 | PS> `Set-FsConference -Members 1001,1002,1003` | The original list is restored. |

#### AT-07 · Voicemail (KPBX-42, Sprint 3)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Phone **1001** calls `1002`; do not answer. | After 15 s **voicemail answers** (greeting), then a tone. |
| 2 | Speak a few words; hang up. | The message is saved for 1002. |
| 3 | Phone **1002** dials `*98`. | Voicemail answers and asks for the password. |
| 4 | Dial `1002#` (the PIN is the extension number); follow the menu to the new messages. | You hear the message you recorded. Hang up. |
| 5 | PS> `Disable-FsVoicemail -UserId 1002` | `Voicemail disabled for extension 1002 (verified).` |
| 6 | **1001** calls `1002`; do not answer. | After about 15 s the call **ends** — no voicemail. Then PS> `Enable-FsVoicemail -UserId 1002`. |

### Part 2 — Management and security

#### AT-08 · Management CLI: registrations, calls, help (KPBX-40, KPBX-55, Sprint 3)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Phones 1001–1003 are registered. PS> `Get-FsRegistration` | One row per phone: `UserId`, `Status Registered`, `IP`, `Port`, `ExpiresInSec`. |
| 2 | PS> `Get-FsRegistration -UserId 1002` | Only the row of 1002. |
| 3 | Phone **1001** calls `1002`; **1002** answers. PS> `Get-FsActiveCall` | One row: `CallerNumber 1001`, `CalledNumber 1002`, `CallState ACTIVE`, `DurationSec` counting up. |
| 4 | PS> `Get-FsActiveCall -UserId 1004` | Nothing (1004 has no call). Hang up. |
| 5 | PS> `Get-Help Get-FsRegistration` and `Get-Help Set-FsConference -Examples` | Description, parameters and examples for each cmdlet. |
| 6 | PS> `Get-Command -Module KntuPbxManager` | 18 cmdlets. |

#### AT-09 · SIP scanner ban, rate limit, demo config removed (KPBX-35, KPBX-36, KPBX-44, Sprint 3)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Server: `ls /opt/kntu-pbx-core/freeswitch/directory/default/` and PBX: `reloadxml` | Only `1000.xml` … `1019.xml` and `default.xml` (demo users removed); `+OK [Success]` — the dial plan loads without an error. |
| 2 | Phone **1004**: set a **wrong** password (`9999`) and press **Register** 6 times, about once per second. | The first tries show `403 Forbidden`. After the 5th try the phone gets **no answer** any more (timeout) — it is banned. |
| 3 | Server: `fail2ban-client status freeswitch-sip` | `Currently banned: 1`; `Banned IP list:` shows `<PC-IP>`. |
| 4 | Server: `tail -n 1 /var/log/fail2ban.log` | A line ending with `Ban <PC-IP>` — the ban is logged. |
| 5 | Server: `fail2ban-client set freeswitch-sip unbanip <PC-IP>`; put password `1234` back and register. | The phone registers again. |
| 6 | Server: `nft list table inet kntu_sip_guard` | A rule with `limit rate over 30/second burst 100 packets` — the SIP **rate limit** is loaded (ordinary phones never reach it). |

#### AT-10 · Deploy once, deploy again (KPBX-43, Sprint 3)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Project laptop, in the project folder: `ansible-playbook -i Ansible/inventory/pbx.local.yml Ansible/playbook/site.yml` | The recap shows `failed=0` for all three playbooks (server preparation, PBX, monitoring). |
| 2 | Server: `podman inspect -f '{{.State.StartedAt}}' kntu_pbx_core` — note the time. | e.g. `2026-12-20 20:57:05 …` |
| 3 | Run the same `ansible-playbook` command again. | Recap: `changed=0` (at most 1: the daily backup) and `failed=0`. |
| 4 | Server: the same `podman inspect` command. | The **same** start time — the PBX was not restarted, no call was dropped. |

#### AT-11 · Log rotation (KPBX-54, Sprint 3)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Server: `logrotate -f /etc/logrotate.d/kntu-pbx-security`, then `ls -l /var/log/freeswitch/freeswitch.log* /var/log/fail2ban.log*` | A new, small `freeswitch.log`; the previous one is now `freeswitch.log.1`. The same for `fail2ban.log`. |
| 2 | Make a short call (1001 → 1002). | — |
| 3 | Server: `tail -n 3 /var/log/freeswitch/freeswitch.log` | Lines with the **current** time — FreeSWITCH writes into the new file. |
| 4 | Server: `fail2ban-client status freeswitch-sip` | `File list: /var/log/freeswitch/freeswitch.log` — Fail2Ban keeps reading the new file. |

### Part 3 — Records, backup, monitoring

#### AT-12 · Call detail records (KPBX-45, Sprint 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Make a short call (1001 → 1002) and hang up. | — |
| 2 | Server: `tail -n 1 /var/log/freeswitch/cdr-csv/Master.csv` | One line with **11 quoted fields**: start, answer and end time, `1001`, caller name, `1002`, `default`, duration, billed seconds, `NORMAL_CLEARING`, call ID. |

#### AT-13 · Retention of logs and CDRs (KPBX-58, Sprint 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Server: `grep rotate /etc/logrotate.d/kntu-pbx-security /etc/logrotate.d/kntu-pbx-cdr` | `rotate 14` for the logs and `rotate 180` for the CDRs. |
| 2 | Server: `grep RETENTION /etc/default/kntu-pbx-backup` | `KNTU_CDR_RETENTION_DAYS=180` |
| 3 | Server: `logrotate -f /etc/logrotate.d/kntu-pbx-cdr`, then `ls /var/log/freeswitch/cdr-csv/` | The old file as `Master.csv-<date>` (kept) and a new, empty `Master.csv`. |
| 4 | Make a call; then `tail -n 1 /var/log/freeswitch/cdr-csv/Master.csv` | The new call is in the **new** file; the old file is unchanged. |

#### AT-14 · Daily backup and restore test (KPBX-50, Sprint 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Server: `systemctl status kntu-pbx-backup.timer` | `Loaded: loaded (… enabled …)` and `Active: active (waiting)` — it runs every day. |
| 2 | Server: `systemctl start kntu-pbx-backup.service`, then `ls -lt /var/backups/kntu-pbx` | A new `kntu-pbx-<date>.tar.gz` and `latest.tar.gz ->` pointing to it. |
| 3 | Server: `kntu-pbx-restore.sh --verify` | `verify OK: /var/backups/kntu-pbx/latest.tar.gz (… files, … CDR files)` |

#### AT-15 · PBX and monitoring start after a restart (Sprint 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Server: `systemctl is-enabled kntu-pbx-core kntu-pbx-monitoring` | `enabled` (two lines). |
| 2 | Server: `podman stop kntu_pbx_core` | The phones lose their registration — the PBX is down. |
| 3 | Server: `systemctl restart kntu-pbx-core`; wait 20 seconds. | `podman ps` shows `kntu_pbx_core … Up`; the phones register again. |
| 4 | Optional, if a reboot is allowed: `reboot` the server and wait 2 minutes. | `podman ps` shows `kntu_pbx_core` **and** the five `kntu_mon_*` containers `Up`; Grafana opens. |

#### AT-16 · Grafana dashboard (KPBX-46, KPBX-47, Sprint 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Browser: `http://192.168.21.52:3000` — user `admin`, password from `Ansible/credentials/grafana_admin_password`. | Grafana opens. |
| 2 | Open the dashboard **KNTU PBX · Overview** (menu *Dashboards*). | *PBX status* = `UP`; *Registrations* = number of registered phones. |
| 3 | Phone **1001** calls `1002`; **1002** answers; keep the call up. | *Concurrent calls* shows `1` (the page refreshes every 30 s). Hang up. |
| 4 | Top right: change the time range from **Last 15 minutes** to **Last 24 hours**. | The graphs reload for the new range. |
| 5 | Menu *Connections → Data sources*. | `Prometheus` and `Loki`. |

#### AT-17 · Alert rules fire and resolve (KPBX-57, Sprint 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Grafana menu *Alerting → Alert rules*. | Eleven rules in the folder *KNTU PBX*, among them **KNTU PBX service is down** and **KNTU PBX SIP errors increasing**, state **Normal**. |
| 2 | Server: `podman stop kntu_pbx_core`; wait **5 minutes**; reload the page. | *KNTU PBX service is down* → **Alerting**. |
| 3 | Server: `podman start kntu_pbx_core`; wait **2 minutes**; reload the page. | The rule is back to **Normal**. |

### Part 4 — Automated tests and documentation

#### AT-18 · SIP test suite with SIPp / pytest (KPBX-48, KPBX-49, Sprint 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Project laptop, in the project folder: `export KNTU_PBX_HOST=192.168.21.52 KNTU_SIP_PASSWORD=1234 KNTU_SSH_HOST=root@192.168.21.52` | — |
| 2 | `pytest -v tests/` | every test passes or is skipped, none fails, after about 7 minutes (register, wrong password, basic call, hunting timeout, hunting reject, conference join, PIN rooms, wait for moderator, 3-way merge, blast dial, voicemail). |

#### AT-19 · Load test (KPBX-51, Sprint 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Server: `cd /root/kntu-tests` (a copy of the project's `tests/` folder), then `KNTU_PBX_HOST=192.168.21.52 KNTU_TEST_LOCAL_IP=192.168.21.52 KNTU_SIP_PASSWORD=1234 python3 load/stress_test.py --steps 5,10,20,40 --hold 20` | For every step `'successful'` equals `'step_calls'` and `'failed': 0` (5, 10, 20 and **40 of 40** calls), with CPU and memory of the container for each step. |
| 2 | Open the report named in the last line. | `Report: /root/kntu-tests/load/reports/capacity-<date>.md` — a capacity table; "Highest step with all calls successful: **40**". |

#### AT-20 · PowerShell unit tests (KPBX-59, Sprint 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Server: `pwsh -Command "Invoke-Pester /root/.local/share/powershell/Modules/KntuPbxManager/Tests"` | Last line: `Tests Passed: 69, Failed: 0, Skipped: 0, Inconclusive: 0, NotRun: 0` (about 15 seconds, no PBX needed). |

#### AT-21 · Documentation and demo rehearsal (KPBX-52, KPBX-53, Sprint 4)

| # | Do this | Expected |
|---|---------|----------|
| 1 | Open `README.md` in the repository (GitHub or editor). | The sections *Security*, *Conference*, *Management CLI* and *Monitoring* exist; the architecture diagram renders. |
| 2 | Open `docs/DEMO.md`. | The live demo checklist (CLI, hunting, blast dial, PIN room, 3-way merge, dashboard, alert rules). |
| 3 | Follow `docs/DEMO.md` once from start to end (rehearsal). | Every box can be ticked. |

### Part 5 — Several calls, hold and e-mail alerts

#### AT-22 · Second call to a busy phone, hold, resume

Phone **1002** must allow several lines / call waiting. Do this once with Zoiper and once with MicroSIP: neither has been tested yet.

| # | Do this | Expected |
|---|---------|----------|
| 1 | **1001** calls `1002`; **1002** answers. | Both hear each other. |
| 2 | **1003** calls `1002`. | **1002** shows a second incoming call; the first call goes on. |
| 3 | **1002** answers the second call. | **1002** and **1003** hear each other; **1001** stays connected and hears the announcement, then music. |
| 4 | Server: `kntu-pbx-calls list` | 1001 → 1002 `HELD`, 1003 → 1002 `ACTIVE`. |
| 5 | **1002** switches back to the first call. | **1001** and **1002** talk; **1003** hears the announcement. |
| 6 | **1001** hangs up. | **1003** is still connected; **1002** can resume that call. |

#### AT-23 · Announcement for the party on hold

| # | Do this | Expected |
|---|---------|----------|
| 1 | Keep a call between **1001** and **1002** up. Project laptop: `ansible-playbook -i Ansible/inventory/pbx.local.yml Ansible/playbook/deploy_pbx.yml -e hold_audio_mode=announcement_repeat` | The call is not interrupted. |
| 2 | **1002** puts the call on hold for 40 seconds. | **1001** hears the announcement several times, 10 seconds apart; **1002** hears nothing of it. |
| 3 | Run the playbook again without `-e`. | The next hold plays the announcement once, then music. |

#### AT-24 · Test mail and a real alert by mail

Needs the mail settings of the README, *E-mail alerts*.

| # | Do this | Expected |
|---|---------|----------|
| 1 | Server: `kntu-pbx-alertctl test --severity critical` | `sent`; the test recipient gets `[TEST] CRITICAL - …`, nobody else gets a mail. |
| 2 | `podman stop kntu_pbx_core`; wait 6 minutes. | Mail `CRITICAL - KNTU PBX service is down` with host, time and recommended steps. |
| 3 | `podman start kntu_pbx_core`; wait 4 minutes. | Mail `RESOLVED - KNTU PBX service is down`. |

---

## 5. Result

| | |
|---|---|
| Date / tester | |
| Passed | ____ of 21 |
| Failed (ID, what happened) | |
| Signature | |

## 6. If something does not work

| Symptom | What to do |
|---------|------------|
| A phone does not register | Check the password (`1234`) and that **domain** and server are both `192.168.21.52`. |
| The PIN is not accepted | Wait until the prompt has **ended**, then dial the PIN and `#`. You have 8 seconds and 3 attempts. |
| `conference 3010 list` says *not found* | A PIN room is named with the domain: PBX: `conference list` shows `3010-192.168.21.52`. |
| No 3-way merge | The first call must be **on hold** before the second call; both calls must come from the same phone. |
| Grafana login fails | The password is in `Ansible/credentials/grafana_admin_password` on the project laptop. |
