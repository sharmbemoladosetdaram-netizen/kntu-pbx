# KNTU PBX — Live demo checklist (KPBX-53)

Run through this list once before the final session (rehearsal) and tick every item.
Prepare: three softphones registered as **1001**, **1002**, **1003** (1002 on two devices for hunting;
1001 on two devices for the 3-way merge), a terminal on the PBX server (`pwsh`), and Grafana open at
`http://<server>:3000` → *KNTU PBX · Overview*.

## 0. Pre-flight (5 min before)

- [ ] `podman ps` shows `kntu_pbx_core` and the five `kntu_mon_*` containers *Up*
- [ ] `podman exec kntu_pbx_core fs_cli -x 'sofia status'` → `internal` **RUNNING**
- [ ] `systemctl is-enabled kntu-pbx-core kntu-pbx-monitoring` → both `enabled` (they come back after a reboot)
- [ ] Grafana dashboard: *PBX status* = **UP**, *Registrations* ≥ 3
- [ ] Optional smoke test: `pytest -v tests/ -k "register or basic_call"` passes

## 1. PowerShell CLI (KntuPbxManager)

```powershell
pwsh
Get-FsUser | Select-Object -First 5
Get-FsSequentialHunt                # LegTimeout 15, AdHocMerge Yes
Get-FsConferenceRoom                # PIN rooms with PIN and moderators
Get-FsConference                    # blast dial 3100 with its members, PIN rooms, live merges
Get-FsRegistration                  # every registered device with IP, port, user agent
Get-FsActiveCall                    # while a call is up: caller, called number, state
Get-FsVoicemail
Get-Help Get-FsRegistration -Examples
```

- [ ] Each cmdlet returns structured objects from the live container (no `fs_cli` login needed)
- [ ] `Get-FsActiveCall | Where-Object CallState -eq 'ACTIVE'` filters like any PowerShell object

## 2. Sequential hunting

1. Register extension **1002** on two devices (A and B).
2. From **1001** call **1002**.
- [ ] Device A rings first; let it ring → after **15 s** device B rings → answer on B
- [ ] Call again, **reject** on A → B rings immediately
- [ ] Grafana *Concurrent calls* shows the call; *Latest CDRs* shows the record with its `hangup_cause`

## 3. Blast dial

1. From any phone (e.g. 1004 or the CLI host) dial **3100**.
- [ ] 1001, 1002 and 1003 ring automatically (caller ID `Emergency_Meeting` / `3100`)
- [ ] Everyone who answers is in one conference: `podman exec kntu_pbx_core fs_cli -x 'conference 3100 list'`
- [ ] `Set-FsConference -Members 1001,1002,1003,1004`, call 3100 again → 1004 rings too; put the list back

## 3a. PIN conference room with moderator (KPBX-37)

1. `Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321 -Moderators 1001`
2. Call **3010** from 1002: PIN prompt (Persian) → enter `4321`.
- [ ] 1002 is in the room but hears music on hold: `conference list` shows the room with flag `wait_mod`
- [ ] Call 3010 from 1001 (moderator): no PIN prompt, the music stops, both can talk
- [ ] Call 3010 from 1003 and enter a wrong PIN → "invalid PIN" (Persian), the call ends
- [ ] Call an unprovisioned room (e.g. 3099) → "room not active"

## 3b. Ad-hoc 3-way merge (KPBX-38/39)

1. 1001 calls 1002 (talking). On the same phone: hold, second line, call 1003.
- [ ] When 1003 answers, all three are in `conf_1001` (`conference list`: 3 members) and the first line was released
- [ ] 1002 hangs up → 1001 and 1003 stay connected

## 3c. Second call, hold and announcement

1. 1001 calls 1002 (talking). 1003 calls 1002; 1002 answers the second call.
- [ ] 1001 stays connected and hears the announcement, then music
- [ ] `kntu-pbx-calls list`: one call `HELD`, one `ACTIVE`
- [ ] 1002 switches back → 1001 is `ACTIVE`, 1003 hears the announcement

## 4. Grafana dashboard

- [ ] *Concurrent calls* and *Registrations* follow the live demo
- [ ] Switch the time range (15 m → 24 h) and show auto-refresh (30 s)
- [ ] *SIP errors*: register a phone with a wrong password once → an error appears (do not repeat 5×: Fail2Ban will ban the IP)
- [ ] *Recent warnings and errors* and *Latest CDRs* panels show log lines from Loki
- [ ] *Alerting → Alert rules*: eleven rules, among them **KNTU PBX service is down** and **KNTU PBX SIP errors increasing** (state Normal)

The rules can be shown firing: `podman stop kntu_pbx_core` → after about 4 minutes the first rule is *Alerting*;
`podman start kntu_pbx_core` (or `systemctl restart kntu-pbx-core`) → back to *Normal*.

## 5. Wrap-up (optional)

- [ ] `kntu-pbx-restore.sh --verify` → *verify OK* (backup + restore test)
- [ ] Show the architecture diagram in `README.md`
