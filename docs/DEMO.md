# KNTU PBX — Live demo checklist (KPBX-53)

Run through this list once before the final session (rehearsal) and tick every item.
Prepare: three softphones registered as **1001**, **1002**, **1003** (1002 on two devices for hunting),
a terminal on the PBX server, and Grafana open at `http://<server>:3000` → *KNTU PBX · Overview*.

## 0. Pre-flight (5 min before)

- [ ] `podman ps` shows `kntu_pbx_core` and the `kntu_mon_*` containers *Up*
- [ ] `podman exec kntu_pbx_core fs_cli -x 'sofia status'` → `internal` **RUNNING**
- [ ] Grafana dashboard: *PBX status* = **UP**, *Registrations* ≥ 3
- [ ] Optional smoke test: `pytest -v tests/ -k "register or basic_call"` passes

## 1. PowerShell CLI (KntuPbxManager)

```powershell
pwsh
Get-FsUser | Select-Object -First 5
Get-FsSequentialHunt
Get-FsConferenceRoom
Get-FsVoicemail
```

- [ ] Each cmdlet returns structured objects from the live container (no `fs_cli` login needed)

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

## 4. Grafana dashboard

- [ ] *Concurrent calls* and *Registrations* follow the live demo
- [ ] Switch the time range (15 m → 24 h) and show auto-refresh (30 s)
- [ ] *SIP errors*: register a phone with a wrong password once → an error appears (do not repeat 5×: Fail2Ban will ban the IP)
- [ ] *Recent warnings and errors* and *Latest CDRs* panels show log lines from Loki

## 5. Wrap-up (optional)

- [ ] `kntu-pbx-restore.sh --verify` → *verify OK* (backup + restore test)
- [ ] Show the architecture diagram in `README.md`
