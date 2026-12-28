# KNTU PBX — Verification report

> This is the report of 20 December 2026. Several calls, hold, e-mail alerts and the results of 29 December 2026 are in [`AUDIT_REPORT.md`](AUDIT_REPORT.md).

**Date:** 2026-12-20
**Target:** PBX server `192.168.21.52` (Rocky Linux 9.7), container `kntu_pbx_core`, FreeSWITCH 1.11.3
**Subject:** acceptance criteria of `backlog_3.tex` (Sprint 3) and `backlog_4.tex` (Sprint 4), tested on the server
**Result:** every acceptance criterion that can be checked on the server is met; **11 defects were found and fixed** on the way (§2). Open points are credential decisions and are listed in §4.

---

## 1. Where the project stood

The repository and the server had drifted apart:

| Piece | State found | How it shows |
|-------|-------------|--------------|
| Two checkouts | `~/Downloads/kntu-pbx (1)/kntu-pbx` held the Sprint 4 fixes (uncommitted); `~/Desktop/123/kntu-pbx` held the Sprint 3 work (PIN rooms, ad-hoc merge — untracked, partly in `git stash` "badboy") | neither checkout could deploy the whole system |
| Server | ran the Sprint 3 state; a deploy from the older checkout on 20 Dec 14:28 had **rolled back the Sprint 4 fixes** (stock CDR format, `rotate-on-hup=true`, no event-socket ACL) | CDR file with two different column layouts |
| Monitoring stack | down since the reboot at 14:22 (nothing starts the containers) | 5 containers `Exited`, no Grafana, no metrics in Prometheus |
| Sprint 4 unit test | `test_conference_join` failed on the server | 30XX rooms are PIN rooms there, the test dialled one without PIN |

The working copy now contains **both** lines of work, and everything in this report was verified against a deployment made from it.

## 2. Defects found and fixed

| # | Defect | Effect | Fix |
|---|--------|--------|-----|
| 1 | PBX and monitoring stacks are not started after a reboot | PBX down until somebody deploys again; monitoring down for hours | systemd units `kntu-pbx-core.service`, `kntu-pbx-monitoring.service`, installed and enabled by the playbooks |
| 2 | `conf_entry.lua` passed `8` as the PIN timeout — the API counts **milliseconds** | after the prompt the caller had 8 ms: every first attempt failed with a false "invalid PIN"; whoever waited for the prompt to end was rejected | `8000` |
| 3 | The PIN-room lookup matched **any** number that had a PIN | a PIN stored for `1000`/`2001` turned the extension / call group into a PIN prompt (the operator target 1000 no longer rang) | only `30XX` is looked up; `Set-FsConferenceRoom` refuses other numbers |
| 4 | `merge_to_conf.lua` merged every active call of the same **extension** | an unrelated call on another phone of the same extension was dragged into a conference and the first call hung up | same **device** (SIP Contact) required |
| 5 | `merge_to_conf.lua` merged on **every** concurrent call of a device | load test: 20 % failed calls, a leftover `conf_1018` with 9 orphaned members; consoles, call-centre phones and trunks with several calls would hit the same | merge only into a call that is **on hold** (`callstate HELD`) |
| 6 | Sprint 4 fixes rolled back on the server by a deploy from an older checkout | stock CDR format, log rotation broken again, event socket without ACL | tree unified; see §1 |
| 7 | `deploy_pbx.yml` recreated the container on every run | every deploy dropped active calls and reported `changed` for everything | stage → compare → replace only on change (`changed=0` otherwise); `site.yml` deploys everything in one run |
| 8 | `deploy_monitoring.yml` always recreated the stack, and the Grafana admin password had drifted (changed in the web UI) | monitoring restarts on every run; playbook stopped with 401 | recreate only on change; password reset to the project's credential file |
| 9 | Load test started a whole step within one second, and FreeSWITCH's `sessions-per-second` (30) counts call legs | from 40 calls on FreeSWITCH refused sessions — the test measured the throttle | steps start at ≤ 10 calls/s |
| 10 | `mod_cdr_csv` keeps its files open: renaming the CDR file did not start a new one | retention (KPBX-58) could not work | `postrotate` runs `cdr_csv rotate` |
| 11 | Deprecated `rtp-*-timeout-sec` parameters in all four SIP profiles | two warnings per profile on every start | removed (channel variables `media_timeout` / `media_hold_timeout`) |

While testing, the new cmdlets and tests also caught two bugs of their own before deployment (unescaped `$$` in a shell command, a phantom row for an empty voicemail box).

## 3. Acceptance criteria, checked on the server

### Sprint 3 (`backlog_3.tex`)

| Item | Criterion | Evidence | Result |
|------|-----------|----------|--------|
| KPBX-35 | repeated failures → automatic IP ban | 7 bad-password REGISTERs: 5 × `403`, then timeouts; `fail2ban.log`: `Ban 192.168.20.45`; address in the nftables sets (UDP + TCP); `unbanip` restores service | **PASS** |
| KPBX-35 | rate limit without disturbing legitimate clients | 600 packets at 150 pps: 381 dropped (`nft list table inet kntu_sip_guard`), a phone on another address registered **during** the flood, FreeSWITCH `UP`, no throttle errors, normal SIP from the same address right after | **PASS** |
| KPBX-35 | bans traceable | `/var/log/fail2ban.log` (`Found …` / `Ban …`) | **PASS** |
| KPBX-36 | `brian.xml`, `pizza_demo`, `ivr_demo` removed; main routes work | not present; `reloadxml` `+OK`; all call tests pass | **PASS** |
| KPBX-37 | 30XX rooms only with a valid PIN | right PIN joins at once; wrong PIN → Persian error prompt + `BYE`; unprovisioned 30XX → "not active" | **PASS** |
| KPBX-37 | members wait in `wait-mod` until the moderator arrives | conference flag `wait_mod` with MOH until the moderator (no PIN) joins, then cleared | **PASS** |
| KPBX-38 | script identifies the active channels; 1003 merges with 1001–1002; one leaves, two stay | `conf_1001` = 3 members, held line released, 1002 hangs up → 1001 and 1003 stay connected | **PASS** |
| KPBX-39 | `execute_on_answer` hook runs on the third call; all three channels in `conf_<ext>@default` | log: hook executes on the answered leg; `conference list` shows the three members | **PASS** |
| KPBX-40 | `Get-FsRegistration` / `Get-FsActiveCall` show registrations / calls as filterable objects | live output with 4 registered devices and an `ACTIVE` call 1018 → 1017; `-UserId` filter | **PASS** |
| KPBX-41 | `Get-FsConference` shows rooms and the members of 3100; `Set-FsConference` validates, updates and reloads | `3100 … 1001, 1002, 1003`; unknown member refused; change applied with `reloadxml` | **PASS** |
| KPBX-42 | unanswered call → voicemail; `*98` opens the own mailbox | hunt runs 15 s, voicemail answers; `*98` + PIN stays in the menu; disabled → call ends | **PASS** |
| KPBX-43 | everything deployed with one playbook run; re-run idempotent | `site.yml`; second and third run of `deploy_pbx.yml`: `changed=0`, container not recreated | **PASS** |
| KPBX-44 | 3-way conference in `conference list`; wrong PIN not accepted; scanner ban checked | see above; ban verified with `fail2ban-client`, `fail2ban.log` and `nft` (`sngrep` is not installed on the server — the same packets were checked with `nft list ruleset`) | **PASS** |
| KPBX-54 | logs rotate and compress; Fail2Ban keeps monitoring | `logrotate -f`: `.1` renamed, `.2.gz` compressed, FreeSWITCH writes into the new file, Fail2Ban counted a failure logged after the rotation | **PASS** |
| KPBX-55 | `Get-Help` with description and parameters, an example per cmdlet | 18 / 18 cmdlets | **PASS** |
| KPBX-56 | Persian prompts for PIN / error / wait-for-moderator; compatible sample rate | 5 prompts in `sounds/fa/conf`, 8 kHz / 16-bit mono, played in the tests | **PASS** |

### Sprint 4 (`backlog_4.tex`)

| Item | Criterion | Evidence | Result |
|------|-----------|----------|--------|
| KPBX-45 | one CSV record per call with time, source, destination, duration, hang-up cause | `Master.csv`, 11 columns (`kntu` template); voicemail call keeps `1019` as dialled number | **PASS** |
| KPBX-46 | Alloy → Loki, metrics in Prometheus, both in Grafana | playbook checks pass: Loki `/ready`, Prometheus `/ready`, `kntu_pbx_up` queryable, both data sources; Loki answered the alert query with 32 lines | **PASS** |
| KPBX-47 | panels for calls, registrations, SIP errors; periodic refresh, selectable range | dashboard *KNTU PBX · Overview* provisioned, refresh 30 s, any range | **PASS** |
| KPBX-47/46 | stacks up | 6 containers `Up` (PBX + 5 monitoring) after the playbook | **PASS** |
| KPBX-48 | REGISTER scenario, full INVITE … BYE cycle, exit code | `test_sip_calls.py` (SIPp 3.7) | **PASS** |
| KPBX-49 | timeout and reject scenarios; conference join; runnable with pytest | 6 SIPp tests + 12 softphone tests | **PASS** (18 / 18) |
| KPBX-50 | daily backup by timer; restore tested | timer enabled; `kntu-pbx-restore.sh --verify` → `verify OK` after every deploy | **PASS** |
| KPBX-51 | stepped load, CPU/RAM per step, capacity report | 5 / 10 / 20 / 40 concurrent calls, **all successful**, CPU ≈ 4 %, memory ≈ 180 MB; report in `tests/load/reports/` | **PASS** |
| KPBX-52 | README covers security, conference, CLI, monitoring; Mermaid renders | rewritten; 8 diagrams with valid types | **PASS** (rendering checked syntactically) |
| KPBX-53 | demo checklist for CLI, hunting, blast dial, dashboard | `docs/DEMO.md`, extended by PIN room, 3-way merge and alert rules; every step was exercised by the tests above | **PASS** |
| KPBX-57 | alert rules for service stop and SIP errors; Firing / Resolved visible | *SIP errors increasing*: 30 failed calls → `active` (Alerting) → back to `inactive`; *service is down*: `podman stop kntu_pbx_core` → `pending` after ~1 min → `firing` after 2 min (Alertmanager `active`) → after `podman start` back to `inactive` within a minute | **PASS** |
| KPBX-58 | retention configurable; nothing inside the period deleted | logs `security_log_rotate_days` (14), CDRs `cdr_retention_days` (180); decoy files: 200-day-old deleted, 179-day-old and 1-day-old kept | **PASS** |
| KPBX-59 | unit tests with success and failure cases, `podman` mocked | Pester **69 / 69**, run against the deployed module | **PASS** |

Both alert rules thus completed a full Normal → Pending → Alerting → Normal cycle in Grafana.

## 4. Open points (decisions, not defects)

1. **Credentials:** SIP password `1234` for all 20 users, voicemail PIN = extension number, event-socket password `ClueCon` (remote connections are refused by the ACL). Until the SIP password is changed, FreeSWITCH logs `CRIT WARNING: Change default_password in vars.xml!` for every call. Changing them means a secret in the inventory and re-provisioning the phones, so it was not done here.
2. **Grafana admin password** was reset to the value of `Ansible/credentials/grafana_admin_password` (git-ignored) because the web-UI password was unknown. Whoever changed it in the UI must use the file's password from now on.
3. **Alert notifications** go to a webhook (`alert_webhook_url`) that nothing listens on by default.
4. **Stale PIN entries** `1000` / `2001` remain in the server's database; harmless (30XX only), removable with `Remove-FsConferenceRoom`.
5. **The repository is not committed.** All changes are in the working tree of `~/Downloads/kntu-pbx (1)/kntu-pbx`; the second checkout (`~/Desktop/123/kntu-pbx`) is now behind and should not be deployed from.

## 5. Manual acceptance test plan

The same criteria as a step-by-step manual for a human tester: [`ACCEPTANCE_TEST_PLAN.md`](ACCEPTANCE_TEST_PLAN.md) (21 test cases, expected result for every step).

## 6. How the checks were run

```bash
# everything, from the control machine
ansible-playbook -i Ansible/inventory/pbx.local.yml Ansible/playbook/site.yml

# SIP tests (SIPp + softphones), fs_cli over ssh
KNTU_PBX_HOST=192.168.21.52 KNTU_SIP_PASSWORD=… KNTU_SSH_HOST=root@192.168.21.52 pytest -v tests/

# on the PBX server
python3 /root/pbx-tests/acceptance.py                                   # 34 checks
KNTU_PBX_HOST=192.168.21.52 KNTU_TEST_LOCAL_IP=192.168.21.52 KNTU_SIP_PASSWORD=… \
    python3 load/stress_test.py --steps 5,10,20,40 --hold 20           # capacity report
Invoke-Pester /root/.local/share/powershell/Modules/KntuPbxManager/Tests  # 69 unit tests

# security
python3 tests/onserver/pbxtest.py scan --mode register --count 7 --pps 1   # Fail2Ban ban
python3 tests/onserver/pbxtest.py scan --mode flood --count 600 --pps 150  # rate limit
```
