# KNTU PBX — Audit and extension report

**Date:** 2026-12-29 · **Branch:** `feature/freeswitch-multicall-hold-email-alerts` · **Base:** `1c9fecf`

The repository was audited against the Sprint 3 and Sprint 4 backlogs, then extended with several calls per phone, hold with an announcement, call tracking, and e-mail alerts. **The production server was not touched**; everything ran in local containers (§6). The earlier acceptance test on the server is in [`TEST_REPORT.md`](TEST_REPORT.md).

## 1. Architecture

FreeSWITCH 1.11.3 in Podman with host networking, configured by files, deployed by Ansible; Alloy/Loki and node-exporter/Prometheus feed Grafana. Diagrams: [README](../README.md#architecture), [DOCUMENTATION §2, §8.6, §15.7](DOCUMENTATION.md). Two services are new:

| Service | Task | Why it exists |
|---------|------|---------------|
| `kntu-pbx-calls` | follows all calls over the event socket, stores their states in SQLite, offers hold / resume / hang-up | the repository had no event socket client and no call database |
| `kntu-pbx-alertd` | receives Grafana's alerts and mails them | Grafana's own mail has no queue, no delivery status and no separate test recipient |

Both are single Python files that use only the standard library.

## 2. Sprint compliance

Source: `backlog_3.tex` (39 SP) and `backlog_4.tex` (40 SP). The files are not in the repository (`.gitignore`), and no backlog of Sprint 1 or 2 was found, so those two sprints could not be checked.

*Verified* = run in this audit. *Earlier* = passed on the server on 20 December according to `TEST_REPORT.md`, not repeated here.

### Sprint 3

| Item | Requirement | Implementation | Tests | Status |
|------|-------------|----------------|-------|--------|
| KPBX-35 | Ban SIP scanners, rate limit | `infrastructure.yml`, Fail2Ban and nftables templates | 7 wrong passwords: banned after 5; flood of 600 packets: 381 dropped | Verified |
| KPBX-36 | Remove the demo users and dial plans | `config/freeswitch` | files absent; all call tests pass | Verified |
| KPBX-37 | PIN rooms, moderator, wait-mod | `00_pin_conference.xml`, `conf_entry.lua` | `test_pbx_features.py` | Verified; security defect fixed (§3, no. 1) |
| KPBX-38, 39 | Ad-hoc 3-way merge | `merge_to_conf.lua`, `02_adhoc_conf.xml` | `test_pbx_features.py`, `acceptance.py` T12 | Verified |
| KPBX-40, 41, 55 | Cmdlets for registrations, calls, conferences; help | `KntuPbxManager` | Pester with a simulated PBX | Verified; against a live PBX: Earlier |
| KPBX-42 | Voicemail, `*98` | `03_voicemail.xml` | `test_pbx_features.py`, `acceptance.py` T06–T08 | Verified |
| KPBX-43 | One idempotent deployment | `site.yml` | second run `changed=0` | Verified per playbook; defects fixed (§3, no. 3–6) |
| KPBX-44 | Integration test: 3-way, PIN, scanner | `tests/` | as above | Verified |
| KPBX-54 | Rotation of the security logs | `kntu-pbx-security.logrotate.j2` | forced rotation: FreeSWITCH writes to the new file | Verified |
| KPBX-56 | Persian prompts | `sounds/fa/conf` | played in the PIN tests | Verified |

### Sprint 4

| Item | Requirement | Implementation | Tests | Status |
|------|-------------|----------------|-------|--------|
| KPBX-45 | CDR for every call | `cdr_csv.conf.xml` | records inspected | Verified |
| KPBX-46 | Alloy, Loki, Prometheus | `deploy_monitoring.yml` | the playbook's checks | Verified (§6: other image versions) |
| KPBX-47 | Dashboard | `files/monitoring/grafana` | provisioned with all panels, data present (API; not viewed in a browser) | Verified |
| KPBX-48, 49 | SIPp and pytest suites | `test_sip_calls.py`, `test_pbx_features.py` | 6 and 13 passed | Verified |
| KPBX-50 | Backup, restore test | `files/backup` | `kntu-pbx-restore.sh --verify` | Verified |
| KPBX-51 | Load test | `stress_test.py` | 5, 10, 20 calls, none failed; no capacity statement | Verified; 40 calls: Earlier |
| KPBX-52 | Documentation | `README.md`, `docs/` | updated | Verified by reading |
| KPBX-53 | Demo checklist | `docs/DEMO.md` | not rehearsed | Earlier |
| KPBX-57 | Alert rules | `grafana-alerting.yaml.j2` | normal → firing → resolved | Verified; defect fixed (§3, no. 7) |
| KPBX-58 | Retention | `kntu-pbx-cdr.logrotate.j2` | forced rotation | Verified; deletion after the period: Earlier |
| KPBX-59 | Pester tests | `KntuPbxManager/Tests` | 69 passed | Verified |

## 3. Defects

### Fixed

| # | Defect | Effect | Commit |
|---|--------|--------|--------|
| 1 | Moderators were recognised by caller ID, which the phone chooses | any registered user could enter a PIN room without the PIN | `227f858` |
| 2 | Event socket on all interfaces with the password `ClueCon` | every process on the PBX host could control the PBX (other hosts were refused by the ACL) | `49c17cd` |
| 3 | Settings were play variables, which override the inventory | values in `group_vars` had no effect | `49c17cd` |
| 4 | Both inventories were invalid YAML | unusable as committed | `642dd84` |
| 5 | The logrotate check failed when logrotate had never run | first deployment on a new server stopped | `2cbf7c4` |
| 6 | The folder for the alert rules was never created | first monitoring deployment stopped | `2cbf7c4` |
| 7 | "Service is down" did not notice a dead metrics collector | no alert while the last value was `1` | `f732427` |
| 8 | Check mode always announced a new container | no way to see whether a deployment drops calls | `49c17cd` |
| 9 | A declined call (voicemail off) and an unknown number ended as `NORMAL_CLEARING` | caller, CDR and alerts never saw the reason | `04de9e3` |
| 10 | The diagram of the PIN rooms had a syntax error | not shown on GitHub | documentation commit |
| 11 | The SIP error rule could not compare Loki's answer with its threshold and alerted on the evaluation error | one failed login was enough for an alert instead of 20 (seen with Grafana 12.3) | `019eaad` |
| 12 | `Set-FsSequentialHunt` rewrote the dial plan without the new hold audio (a gap in this branch, found before release) | one use of the cmdlet would have removed the announcement | `f884d08` |
| 13 | Test softphone: wrong ACK and CANCEL, phones on RTP ports of the PBX | tests failed at random | `6adb918`, `f92b0e4` |

### Open

| # | Finding | Severity | Recommendation |
|---|---------|----------|----------------|
| 1 | SIP password `1234` for all users, voicemail PIN = extension | high | one random password per user before any exposure |
| 2 | Image tag `latest` | medium | set `pbx_image` to a digest |
| 3 | `*98` selects the mailbox by caller ID (the PIN is still asked) | medium | use the login name, together with real PINs |
| 4 | Pickup (`886`, `*8`, `**<ext>`), `*69`, in-call `*1`–`*4` are never reached | low | move them to the hunting extension or remove them |
| 5 | Voicemail messages are not in the backup | medium | add the volume `vm_data` |
| 6 | The external IP comes from a STUN server at start | low | set a fixed address in `vars.xml` |
| 7 | No CI | medium | run `tests/unit`, syntax checks and Pester on every push |
| 8 | SIP and RTP are not encrypted (out of scope in Sprint 3) | medium | TLS and SRTP in a later sprint |
| 9 | Generated secrets in `Ansible/credentials/` are shared by all environments | low | set them in each vault |
| 10 | `tests/onserver/pbxtest.py` uses the server's address when `PBX_SERVER` is unset | low | make it a required setting |

No. 3 to 6 were found by reading the configuration, not by a test. The Git history was searched for secrets; none were found.

## 4. What was added

- **FreeSWITCH:** `hold_music` exported per call from the dial plan, `kntu_hold/` with the announcement, private event socket. No existing number changed; unknown numbers are now refused with 404.
- **Backend:** `kntu-pbx-calls` (states, history, commands, metrics) and `kntu-pbx-alertd` / `kntu-pbx-alertctl` (mail, test mode, delivery status).
- **Alerts:** eleven rules instead of two.
- **Ansible:** roles `kntu_defaults`, `kntu_calls`, `kntu_alertd`; three environments; validation of the settings.
- **Tests:** unit tests, live multi-call tests, a container lab, an end-to-end alert test.

## 5. Security of the new parts

| Topic | Measure |
|-------|---------|
| Event socket | `127.0.0.1`, generated password, ACL |
| Call commands | local socket for root only; call ids are checked, never passed on as free text |
| Mail notifier | `127.0.0.1` with a token; no login without TLS; header values are cleaned |
| Secrets | files with mode `0600`, Ansible tasks with `no_log`, vault files ignored by Git |
| Alert storms | cooldown per alert, limit per hour |

## 6. Test results

Environment: FreeSWITCH 1.11.3 (amd64 image, emulated on an arm64 Mac); a Rocky 9 container with systemd and Podman as the deployment target; Grafana 12.3.0, Prometheus 3.5.0, Loki 3.5.5, Alloy 1.10.0 instead of the deployed 11.4.0, 3.1.0, 3.3.2, 1.5.1. The phones are simulated (SIPp and the Python softphone in `tests/`).

| Test | Result |
|------|--------|
| Unit tests (`tests/unit`) | **PASS** 68 / 68 |
| Multi-call and hold (`test_multicall.py`), lab | **PASS** 15 / 15 |
| Features (`test_pbx_features.py`), lab and deployed host | **PASS** 13 / 13 each |
| SIPp suite (`test_sip_calls.py`), lab | **PASS** 6 / 6 |
| Acceptance script, lab and deployed host | **PASS** 34 / 34 each |
| All four hold modes, changed during operation | **PASS** |
| Tracker killed, FreeSWITCH killed during a held call | **PASS** recovered in seconds; the lost call is closed as `LOST_TRACK` |
| Alerts: Prometheus/Loki → Grafana → notifier → local SMTP server | **PASS** firing, resolved, test mail, Grafana outage |
| Playbooks: syntax, invalid settings refused, check mode, second run unchanged | **PASS** |
| Fresh deployment of the PBX and monitoring on an empty host | **PASS** second run `changed=0` |
| Brute force and flood | **PASS** |
| Load: 5, 10, 20 concurrent calls | **PASS** no failed call |
| `infrastructure.yml`: PowerShell installation | **BLOCKED** Microsoft has no arm64 RPM; all other tasks passed |
| Pester tests (`KntuPbxManager/Tests`), PowerShell 7.4 container | **PASS** 69 / 69 |
| All 11 Mermaid diagrams render (Mermaid 11) | **PASS** |
| Each of the eleven alert rules fires from a clean evaluation and is mailed once | **PASS** 11 fired; 10 recoveries mailed. The recovery of *call failure rate* (15 minute window) was **not observed** |
| Zoiper, MicroSIP | **NOT TESTED** (AT-22) |
| Real mail server with STARTTLS and login | **NOT TESTED** (local server with TLS and login: unit tests) |
| Production server, real amd64 host, Debian / Ubuntu | **NOT TESTED** |

## 7. Limitations

- The phone decides how many calls it accepts and whether it holds the first call.
- Holding a call and *dialling* another one starts the 3-way merge (KPBX-38). Answering an incoming call does not.
- A call held on the phone can only be resumed on the phone.
- Calls do not survive a crash or a redeployment of FreeSWITCH.
- *SIP errors increasing* counts hang-ups with a cause such as `NO_ANSWER`, `USER_BUSY` or `NO_ROUTE_DESTINATION`. Since these calls keep their real cause (defect 9), it can fire earlier than before; the limit is `alert_sip_errors_threshold`.
- Unknown numbers now count as failed calls in the alert *call failure rate* (more than 50 % of at least 10 calls in 15 minutes by default).
- A dead PBX is reported after 4 to 5 minutes; a dead host cannot report itself.

## 8. Next steps

1. Deploy to a test server, then run the acceptance plan with AT-22 to AT-24 (Zoiper, MicroSIP, real mail server).
2. Replace the SIP passwords and voicemail PINs.
3. Pin the image, add the voicemail volume to the backup, add CI.
