# KPBX-59: Pester unit tests for KntuPbxManager.
#
# The tests do not need a container: `podman` is replaced by a function of the same name
# (PowerShell calls functions before external programs).  The fake emulates the few
# `sh -c` commands the module runs inside the container against an in-memory file system
# ($script:FsFiles) and canned fs_cli answers ($script:FsCli).
#
# Run on the PBX server (PowerShell 7 + Pester 5 or newer):
#   Invoke-Pester /root/.local/share/powershell/Modules/KntuPbxManager/Tests -Output Detailed
# or without Pester installed:  pwsh -NoProfile -c "Install-Module Pester -Scope AllUsers -Force"

Import-Module Pester -MinimumVersion 5.1 -ErrorAction Stop

BeforeAll {
    # A KntuPbxManager that is installed on this machine must not shadow the module under test:
    # PowerShell auto-loads it as soon as one of its commands is looked up.  Keep it out of the
    # module path while the tests run.
    $installed = @($env:PSModulePath -split [IO.Path]::PathSeparator | Where-Object { Test-Path (Join-Path $_ 'KntuPbxManager') })
    $script:SavedModulePath = $env:PSModulePath
    if ($installed.Count -gt 0) {
        $env:PSModulePath = (($env:PSModulePath -split [IO.Path]::PathSeparator | Where-Object { $_ -notin $installed }) -join [IO.Path]::PathSeparator)
    }
    Get-Module KntuPbxManager | Remove-Module -Force -ErrorAction SilentlyContinue
    Import-Module (Join-Path $PSScriptRoot '..' 'KntuPbxManager.psm1') -Force -Global

    # ---- the fake container ------------------------------------------------------------
    $script:Dir         = '/etc/freeswitch/directory/default'
    $script:FsFiles     = @{}                                        # path -> content
    $script:FsCli       = @{}                                        # fs_cli command -> answer
    $script:FsCliCalls  = [System.Collections.Generic.List[string]]::new()
    $script:PodmanCalls = [System.Collections.Generic.List[object]]::new()
    $script:PodmanFail  = $false
    $script:FailPattern = $null    # regex: only the sh commands that match fail

    function global:podman {
        $stdinText = (@($input) -join "`n")
        $argv = @($args)
        $script:PodmanCalls.Add([pscustomobject]@{ Args = $argv; Stdin = $stdinText })
        $global:LASTEXITCODE = 0
        if ($script:PodmanFail) { $global:LASTEXITCODE = 1; return }

        if ($argv[0] -ne 'exec') { throw "fake podman: unexpected call '$($argv -join ' ')'" }
        $i = [array]::IndexOf($argv, '-c')
        if ($i -lt 0) { throw "fake podman: no sh -c command in '$($argv -join ' ')'" }
        $cmd = $argv[$i + 1]
        $cmd_safe = "$cmd"          # copy for the failure filter below
        if ($script:FailPattern -and $cmd_safe -match $script:FailPattern) { $global:LASTEXITCODE = 1; return }

        if ($cmd -match "^fs_cli -x 'vm_delete (?<id>\d+)@(?<domain>[^/ ]+)/default (?<uuid>[0-9a-fA-F-]{36})'$") {
            # a deleted message disappears from the listing of its mailbox
            $script:FsCliCalls.Add($cmd.Substring("fs_cli -x '".Length).TrimEnd("'"))
            if ($script:FsCli.ContainsKey($cmd.Substring("fs_cli -x '".Length).TrimEnd("'"))) {
                return $script:FsCli[$cmd.Substring("fs_cli -x '".Length).TrimEnd("'")]
            }
            $listKey = "vm_list $($Matches['id'])@$($Matches['domain'])/default xml"
            if ($script:FsCli.ContainsKey($listKey)) {
                try {
                    $xml = [xml]$script:FsCli[$listKey]
                    @($xml.SelectNodes('/voicemail/message')) | Where-Object { $_.uuid -eq $Matches['uuid'] } | ForEach-Object { [void]$_.ParentNode.RemoveChild($_) }
                    $script:FsCli[$listKey] = $xml.OuterXml
                } catch { }
            }
            return '+OK'
        }
        if ($cmd -match "^fs_cli -x ['`"](?<c>[^'`"]+)['`"]$") {
            $c = $Matches['c']
            $script:FsCliCalls.Add($c)
            if ($script:FsCli.ContainsKey($c)) { return "$($script:FsCli[$c])" }
            return '+OK'
        }
        if ($cmd -match "^test -(?<t>[fd]) '(?<p>[^']+)'$") {
            $t = $Matches['t']; $p = $Matches['p']
            if ($t -eq 'f') {
                if (-not $script:FsFiles.ContainsKey($p)) { $global:LASTEXITCODE = 1 }
                return
            }
            if (@($script:FsFiles.Keys | Where-Object { $_.StartsWith("$p/") }).Count -eq 0) { $global:LASTEXITCODE = 1 }
            return
        }
        if ($cmd -match "^cat '(?<p>[^']+)'$") {
            $p = $Matches['p']
            if (-not $script:FsFiles.ContainsKey($p)) { $global:LASTEXITCODE = 1; return "cat: can't open '$p': No such file" }
            return $script:FsFiles[$p]
        }
        if ($cmd -match "^(?:mkdir -p '[^']+' && )?cat > '(?<p>[^']+)'$") {
            $script:FsFiles[$Matches['p']] = $stdinText
            return
        }
        if ($cmd -match "^rm -f '(?<p>[^']+)'$") {
            [void]$script:FsFiles.Remove($Matches['p'])
            return
        }
        if ($cmd -match "^grep -c '(?<pat>[^']+)' '(?<p>[^']+)'$") {
            $pat = $Matches['pat']; $p = $Matches['p']
            if (-not $script:FsFiles.ContainsKey($p)) { $global:LASTEXITCODE = 1; return '0' }
            $count = @(($script:FsFiles[$p] -split "`n") | Where-Object { $_.Contains($pat) }).Count
            if ($count -eq 0) { $global:LASTEXITCODE = 1 }
            return "$count"
        }
        if ($cmd -match "^for f in '(?<d>[^']+)'/\*\.xml;") {
            $d = $Matches['d']
            $blocks = @($script:FsFiles.Keys | Where-Object { $_.StartsWith("$d/") -and $_.EndsWith('.xml') } | Sort-Object |
                ForEach-Object { "===FS_FILE:$($_ -replace '^.*/', '')==="; $script:FsFiles[$_]; '' })
            return ($blocks -join "`n")
        }
        throw "fake podman: unsupported command: $cmd"
    }

    # ---- helpers -----------------------------------------------------------------------
    function Reset-FakeContainer {
        $script:FsFiles.Clear()
        $script:FsCli.Clear()
        $script:FsCliCalls.Clear()
        $script:PodmanCalls.Clear()
        $script:PodmanFail = $false
        $script:FailPattern = $null
        $script:FsCli['eval \$\${domain_name}'] = '192.168.21.52'
    }

    function Add-FakeUser([string]$UserId, [string]$VmPin = $UserId) {
        $script:FsFiles["$script:Dir/$UserId.xml"] = @"
<include>
  <user id="$UserId">
    <params>
      <param name="password" value="``$``${default_password}"/>
      <param name="vm-password" value="$VmPin"/>
    </params>
    <variables>
      <variable name="toll_allow" value="domestic,international,local"/>
      <variable name="accountcode" value="$UserId"/>
      <variable name="user_context" value="default"/>
      <variable name="effective_caller_id_name" value="Extension $UserId"/>
      <variable name="effective_caller_id_number" value="$UserId"/>
    </variables>
  </user>
</include>
"@
    }

    function Add-FakeBlastDial([string[]]$Members = @('1001', '1002', '1003')) {
        $actions = ($Members | ForEach-Object { "    <action application=`"conference_set_auto_outcall`" data=`"user/$_`"/>" }) -join "`n"
        $script:FsFiles['/etc/freeswitch/dialplan/default/02_conference.xml'] = @"
<extension name="outbound_blast_dial">
  <condition field="destination_number" expression="^3100$">
$actions

    <action application="set" data="conference_auto_outcall_caller_id_name=Emergency_Meeting"/>
    <action application="set" data="conference_auto_outcall_caller_id_number=3100"/>

    <action application="answer"/>
    <action application="conference" data="3100@default"/>
  </condition>
</extension>
"@
    }

    $script:RegistrationOutput = @"

Registrations:
=================================================================================================
Call-ID:     1-111@192.168.20.45
User:        1002@192.168.21.52
Contact:     "" <sip:1002@192.168.20.45:5060;fs_nat=yes>
Agent:       Zoiper
Status:      Registered(UDP-NAT)(unknown) EXP(2026-12-20 17:00:00) EXPSECS(176)
Ping-Status: Reachable
Ping-Time:   0.00
Host:        localhost.localdomain
IP:          192.168.20.45
Port:        5060
Auth-User:   1002
Auth-Realm:  192.168.21.52
MWI-Account: 1002@192.168.21.52

Call-ID:     1-222@192.168.20.46
User:        1002@192.168.21.52
Contact:     <sip:1002@192.168.20.46:5060>
Agent:       Linphone
Status:      Registered(UDP)(unknown) EXP(2026-12-20 17:05:00) EXPSECS(300)
Ping-Status: Reachable
Ping-Time:   0.01
Host:        localhost.localdomain
IP:          192.168.20.46
Port:        5060
Auth-User:   1002
Auth-Realm:  192.168.21.52
MWI-Account: 1002@192.168.21.52

Total items returned: 2
=================================================================================================

"@

    $script:CallsHeader = 'uuid,direction,created,created_epoch,name,state,cid_name,cid_num,ip_addr,dest,presence_id,presence_data,accountcode,callstate,callee_name,callee_num,callee_direction,call_uuid,hostname,sent_callee_name,sent_callee_num,b_uuid,b_direction,b_created,b_created_epoch,b_name,b_state,b_cid_name,b_cid_num,b_ip_addr,b_dest,b_presence_id,b_presence_data,b_accountcode,b_callstate,b_callee_name,b_callee_num,b_callee_direction,b_sent_callee_name,b_sent_callee_num,call_created_epoch'
    $script:CallsOutput = @"
$($script:CallsHeader)
fef2b5f3-e102-4e97-9ed8-4acc27acfa68,inbound,2026-12-20 16:08:00,1797770280,sofia/internal/1018@192.168.21.52,CS_EXECUTE,1018,1018,192.168.20.45,1019,1018@192.168.21.52,,1018,ACTIVE,Outbound Call,1019,SEND,fef2b5f3-e102-4e97-9ed8-4acc27acfa68,localhost.localdomain,Outbound Call,1019,1c65411e-ecc4-4efa-931e-b03adef525f8,outbound,2026-12-20 16:08:00,1797770280,sofia/internal/1019@192.168.20.45:5150,CS_EXCHANGE_MEDIA,Extension 1018,1018,192.168.20.45,1019,,,,ACTIVE,Outbound Call,1019,SEND,Extension 1018,1018,1797770280

1 total.

"@
}

AfterAll {
    $env:PSModulePath = $script:SavedModulePath
    Remove-Item Function:podman -ErrorAction SilentlyContinue
    Remove-Module KntuPbxManager -ErrorAction SilentlyContinue
}

Describe "KntuPbxManager test double" {
    It "replaces the podman program with a function" {
        (Get-Command podman).CommandType | Should -Be 'Function'
    }

    It "answers fs_cli commands from the canned answers" {
        Reset-FakeContainer
        $script:FsCli['db select/kaman_conf_pins/3010'] = '4321'
        $answer = & (Get-Module KntuPbxManager) { (Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_conf_pins/3010'").Output }
        $answer | Should -Be '4321'
    }
}

Describe "Add-FsUser" {
    BeforeEach { Reset-FakeContainer; Add-FakeUser 1001 }

    It "creates the user file, the voicemail PIN and reloads the XML" {
        Add-FsUser -UserId 1020 -Password 'S3cret!' -DisplayName 'Test User' -Confirm:$false

        $file = $script:FsFiles["$script:Dir/1020.xml"]
        $file | Should -BeLike '*<user id="1020">*'
        $file | Should -BeLike '*<param name="password" value="S3cret!" />*'
        $file | Should -BeLike '*<param name="vm-password" value="1020" />*'
        $file | Should -BeLike '*<variable name="effective_caller_id_name" value="Test User" />*'
        $script:FsCliCalls | Should -Contain 'reloadxml'
    }

    It "uses the FreeSWITCH default password when none is given" {
        Add-FsUser -UserId 1020 -Confirm:$false
        $script:FsFiles["$script:Dir/1020.xml"] | Should -BeLike '*<param name="password" value="$${default_password}" />*'
    }

    It "does not touch an existing user" {
        $before = $script:FsFiles["$script:Dir/1001.xml"]
        Add-FsUser -UserId 1001 -Confirm:$false -WarningVariable warning
        $warning | Should -BeLike 'User 1001 already exists*'
        $script:FsFiles["$script:Dir/1001.xml"] | Should -Be $before
        $script:FsCliCalls | Should -Not -Contain 'reloadxml'
    }

    It "fails when the file cannot be written" {
        $script:PodmanFail = $true
        { Add-FsUser -UserId 1020 -Confirm:$false } | Should -Throw
        $script:FsFiles.ContainsKey("$script:Dir/1020.xml") | Should -BeFalse
    }

    It "rejects a user id that is not a number" {
        { Add-FsUser -UserId 'abc' -Confirm:$false } | Should -Throw
    }
}

Describe "Remove-FsUser" {
    BeforeEach { Reset-FakeContainer; Add-FakeUser 1001 }

    It "removes the user file and reloads the XML" {
        Remove-FsUser -UserId 1001 -Confirm:$false
        $script:FsFiles.ContainsKey("$script:Dir/1001.xml") | Should -BeFalse
        $script:FsCliCalls | Should -Contain 'reloadxml'
    }

    It "only warns about an unknown user" {
        Remove-FsUser -UserId 1002 -Confirm:$false -WarningVariable warning
        $warning | Should -BeLike '*1002.xml not found*'
        $script:FsCliCalls | Should -Not -Contain 'reloadxml'
    }

    It "fails when the file cannot be removed" {
        $script:FailPattern = '^rm -f '
        { Remove-FsUser -UserId 1001 -Confirm:$false } | Should -Throw
    }
}

Describe "Get-FsUser" {
    BeforeEach { Reset-FakeContainer; Add-FakeUser 1002; Add-FakeUser 1001 }

    It "lists every extension sorted by number" {
        $users = @(Get-FsUser)
        $users.Count | Should -Be 2
        ($users.UserId -join ',') | Should -Be '1001,1002'
        $users[0].DisplayName | Should -Be 'Extension 1001'
        $users[0].Context | Should -Be 'default'
    }

    It "filters by user id" {
        $users = @(Get-FsUser -UserId 1002)
        $users.Count | Should -Be 1
        $users[0].UserId | Should -Be '1002'
    }

    It "returns nothing for an unknown user id" {
        @(Get-FsUser -UserId 1009) | Should -HaveCount 0
    }

    It "fails when the directory does not exist" {
        { Get-FsUser -DirectoryPath '/no/such/dir' } | Should -Throw
    }
}

Describe "Set-FsSequentialHunt / Get-FsSequentialHunt" {
    BeforeAll { $script:SeqPath = '/etc/freeswitch/dialplan/default/01_sequential.xml' }
    BeforeEach { Reset-FakeContainer }

    It "keeps the ad-hoc merge hook and the voicemail fall-through in the bridge" {
        Set-FsSequentialHunt -Confirm:$false
        $file = $script:FsFiles[$script:SeqPath]
        $file | Should -BeLike '*data="{leg_timeout=15,execute_on_answer=lua $${conf_dir}/scripts/merge_to_conf.lua hook ${uuid}}${seq_contacts}"*'
        $file | Should -BeLike '*VM_GATE_${destination_number}_${vm_state} XML default*'
        $file | Should -BeLike '*leg_timeout=15*'
        $file | Should -BeLike '*<action application="export" data="hold_music=$${kntu_hold_audio}"/>*'
        $script:FsCliCalls | Should -Contain 'reloadxml'
    }

    It "writes the plain bridge with -NoAdHocMerge and a given leg timeout" {
        Set-FsSequentialHunt -LegTimeout 20 -NoAdHocMerge -Confirm:$false
        $script:FsFiles[$script:SeqPath] | Should -BeLike '*data="{leg_timeout=20}${seq_contacts}"*'
        $script:FsFiles[$script:SeqPath] | Should -Not -BeLike '*merge_to_conf*'
    }

    It "does not reload with -NoReload" {
        Set-FsSequentialHunt -NoReload -Confirm:$false
        $script:FsCliCalls | Should -Not -Contain 'reloadxml'
    }

    It "reads the settings back" {
        Set-FsSequentialHunt -Confirm:$false -NoReload
        $hunt = Get-FsSequentialHunt
        $hunt.LegTimeout | Should -Be 15
        $hunt.AdHocMerge | Should -Be 'Yes'
        $hunt.VoicemailRouting | Should -Be 'Yes'
        $hunt.ContinueOnFail | Should -Be 'true'

        Set-FsSequentialHunt -LegTimeout 30 -NoAdHocMerge -Confirm:$false -NoReload
        (Get-FsSequentialHunt).AdHocMerge | Should -Be 'No'
        (Get-FsSequentialHunt).LegTimeout | Should -Be 30
    }

    It "fails when the file cannot be written" {
        $script:PodmanFail = $true
        { Set-FsSequentialHunt -Confirm:$false } | Should -Throw
    }

    It "warns when the dial plan file is missing" {
        $hunt = Get-FsSequentialHunt -WarningVariable warning
        $warning | Should -BeLike '*not found*'
        $hunt | Should -BeNullOrEmpty
    }
}

Describe "Set-FsConferenceRoom" {
    BeforeEach { Reset-FakeContainer }

    It "stores and verifies the PIN of a 30XX room" {
        $script:FsCli['db select/kaman_conf_pins/3010'] = '4321'
        Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321 -Confirm:$false
        $script:FsCliCalls | Should -Contain 'db insert/kaman_conf_pins/3010/4321'
        $script:FsCliCalls | Should -Contain 'db select/kaman_conf_pins/3010'
    }

    It "stores the moderators of the room" {
        $script:FsCli['db select/kaman_conf_pins/3010'] = '4321'
        Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321 -Moderators '1001,1002' -Confirm:$false
        $script:FsCliCalls | Should -Contain 'db insert/kaman_conf_moderators/3010/1001,1002'
    }

    It "removes the moderators when an empty list is given" {
        $script:FsCli['db select/kaman_conf_pins/3010'] = '4321'
        Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321 -Moderators @() -Confirm:$false
        $script:FsCliCalls | Should -Contain 'db delete/kaman_conf_moderators/3010'
    }

    It "refuses room numbers outside 30XX" {
        { Set-FsConferenceRoom -RoomNumber 1000 -Pin 1234 -Confirm:$false } | Should -Throw
        { Set-FsConferenceRoom -RoomNumber 3100 -Pin 1234 -Confirm:$false } | Should -Throw
        $script:PodmanCalls.Count | Should -Be 0
    }

    It "refuses moderators that are not extension numbers" {
        $script:FsCli['db select/kaman_conf_pins/3010'] = '4321'
        { Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321 -Moderators 'sip:1001' -Confirm:$false } | Should -Throw
    }

    It "fails when FreeSWITCH rejects the PIN" {
        $script:FsCli['db insert/kaman_conf_pins/3010/4321'] = '-ERR database is locked'
        { Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321 -Confirm:$false } | Should -Throw
    }

    It "fails when the PIN is not stored as given" {
        $script:FsCli['db select/kaman_conf_pins/3010'] = '9999'
        { Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321 -Confirm:$false } | Should -Throw
    }
}

Describe "Remove-FsConferenceRoom" {
    BeforeEach { Reset-FakeContainer }

    It "removes PIN, state and moderators and accepts '-ERR no reply' as gone" {
        $script:FsCli['db select/kaman_conf_pins/3010'] = '-ERR no reply'
        Remove-FsConferenceRoom -RoomNumber 3010 -Confirm:$false
        $script:FsCliCalls | Should -Contain 'db delete/kaman_conf_pins/3010'
        $script:FsCliCalls | Should -Contain 'db delete/kaman_conf_active/3010'
        $script:FsCliCalls | Should -Contain 'db delete/kaman_conf_moderators/3010'
    }

    It "also removes rooms outside 30XX (cleanup of old entries)" {
        $script:FsCli['db select/kaman_conf_pins/2001'] = '!err!'
        { Remove-FsConferenceRoom -RoomNumber 2001 -Confirm:$false } | Should -Not -Throw
    }

    It "fails when the PIN is still there after the delete" {
        $script:FsCli['db select/kaman_conf_pins/3010'] = '4321'
        { Remove-FsConferenceRoom -RoomNumber 3010 -Confirm:$false } | Should -Throw
    }
}

Describe "Get-FsConferenceRoom" {
    BeforeEach {
        Reset-FakeContainer
        $script:FsCli['db list/kaman_conf_pins'] = '3011,3010'
        $script:FsCli['db select/kaman_conf_pins/3010'] = '4321'
        $script:FsCli['db select/kaman_conf_pins/3011'] = '1111'
        $script:FsCli['db select/kaman_conf_moderators/3010'] = '1001,1002'
        $script:FsCli['conference list'] = "+OK Conference 3010-192.168.21.52 (2 members rate: 8000 flags: running|answered)`n37;sofia/internal/1003@192.168.21.52;uuid-3;1003;1003;hear|speak|talking;0;0;100`n36;sofia/internal/1002@192.168.21.52;uuid-2;1002;1002;hear|speak|talking|moderator;0;0;100"
    }

    It "lists the rooms with PIN, moderators and live state" {
        $rooms = @(Get-FsConferenceRoom)
        $rooms.Count | Should -Be 2
        $live = $rooms | Where-Object RoomNumber -eq '3010'
        $live.Pin | Should -Be '4321'
        $live.Moderators | Should -Be '1001,1002'
        $live.LiveRoom | Should -Be 'Yes'
        ($rooms | Where-Object RoomNumber -eq '3011').LiveRoom | Should -Be 'No'
    }

    It "filters by room number" {
        @(Get-FsConferenceRoom -RoomNumber 3011).Count | Should -Be 1
    }

    It "returns nothing when no room is configured (mod_db answers -ERR no reply)" {
        $script:FsCli['db list/kaman_conf_pins'] = '-ERR no reply'
        { @(Get-FsConferenceRoom).Count | Should -Be 0 } | Should -Not -Throw
    }

    It "fails when the database cannot be read" {
        $script:FsCli['db list/kaman_conf_pins'] = '-ERR database is locked'
        { Get-FsConferenceRoom } | Should -Throw
    }
}

Describe "Get-FsConference" {
    BeforeEach { Reset-FakeContainer; Add-FakeBlastDial }

    It "shows the blast dial room with the extensions it calls" {
        $conf = @(Get-FsConference)
        $conf.Count | Should -Be 1
        $conf[0].Name | Should -Be '3100'
        $conf[0].Type | Should -Be 'BlastDial'
        ($conf[0].Members -join ',') | Should -Be '1001,1002,1003'
        $conf[0].Live | Should -Be 'No'
        $conf[0].LiveMembers | Should -Be 0
    }

    It "reports that the blast dial conference is live" {
        $script:FsCli['conference list'] = "+OK Conference 3100@default (4 members rate: 8000 flags: running|answered)`n+OK"
        $conf = Get-FsConference -Name 3100
        $conf.Live | Should -Be 'Yes'
        $conf.LiveMembers | Should -Be 4
    }

    It "counts a conference with a single member" {
        $script:FsCli['conference list'] = "+OK Conference conf_1002@default (1 member rate: 8000 flags: running)`n+OK"
        (Get-FsConference | Where-Object Name -eq 'conf_1002').LiveMembers | Should -Be 1
    }

    It "lists an ad-hoc merge conference that is currently live" {
        $script:FsCli['conference list'] = "+OK Conference conf_1001@default (3 members rate: 8000 flags: running|answered)`n+OK"
        $adhoc = Get-FsConference | Where-Object Type -eq 'AdHoc'
        $adhoc.Name | Should -Be 'conf_1001'
        $adhoc.LiveMembers | Should -Be 3
    }

    It "lists PIN rooms together with the blast dial" {
        $script:FsCli['db list/kaman_conf_pins'] = '3010'
        $script:FsCli['db select/kaman_conf_pins/3010'] = '4321'
        $script:FsCli['db select/kaman_conf_moderators/3010'] = '1001'
        $types = @(Get-FsConference | ForEach-Object Type) | Sort-Object
        ($types -join ',') | Should -Be 'BlastDial,PinRoom'
    }
}

Describe "Set-FsConference" {
    BeforeAll { $script:ConfPath = '/etc/freeswitch/dialplan/default/02_conference.xml' }
    BeforeEach {
        Reset-FakeContainer
        Add-FakeBlastDial
        foreach ($ext in '1001', '1002', '1003', '1004') {
            $script:FsCli["user_exists id $ext 192.168.21.52"] = 'true'
        }
    }

    It "replaces the blast dial members and keeps the rest of the extension" {
        Set-FsConference -Members 1004,1003,1002,1001 -Confirm:$false
        $file = $script:FsFiles[$script:ConfPath]
        ([regex]::Matches($file, 'conference_set_auto_outcall" data="user/(\d+)"') | ForEach-Object { $_.Groups[1].Value }) -join ',' | Should -Be '1004,1003,1002,1001'
        $file | Should -BeLike '*<action application="conference" data="3100@default"/>*'
        $file | Should -BeLike '*conference_auto_outcall_caller_id_name=Emergency_Meeting*'
        $file | Should -BeLike '*expression="^3100$"*'
        $script:FsCliCalls | Should -Contain 'reloadxml'
    }

    It "accepts a comma separated list and removes duplicates" {
        Set-FsConference -Members '1001, 1002,1001' -Confirm:$false
        ([regex]::Matches($script:FsFiles[$script:ConfPath], 'data="user/(\d+)"') | ForEach-Object { $_.Groups[1].Value }) -join ',' | Should -Be '1001,1002'
    }

    It "refuses a member that is not an extension of the PBX and leaves the file alone" {
        $script:FsCli['user_exists id 1999 192.168.21.52'] = 'false'
        $before = $script:FsFiles[$script:ConfPath]
        { Set-FsConference -Members 1001,1999 -Confirm:$false } | Should -Throw
        $script:FsFiles[$script:ConfPath] | Should -Be $before
        $script:FsCliCalls | Should -Not -Contain 'reloadxml'
    }

    It "refuses members that are not numbers" {
        { Set-FsConference -Members '1001','sip:1002' -Confirm:$false } | Should -Throw
    }

    It "refuses rooms other than 3100" {
        { Set-FsConference -RoomNumber 3010 -Members 1001 -Confirm:$false } | Should -Throw
    }

    It "does not reload with -NoReload" {
        Set-FsConference -Members 1004 -Confirm:$false -NoReload
        $script:FsCliCalls | Should -Not -Contain 'reloadxml'
    }

    It "fails when the dial plan file has no blast dial extension" {
        $script:FsFiles[$script:ConfPath] = '<extension name="nothing"><condition/></extension>'
        { Set-FsConference -Members 1001 -Confirm:$false } | Should -Throw
    }
}

Describe "Get-FsRegistration" {
    BeforeEach { Reset-FakeContainer; $script:FsCli['sofia status profile internal reg'] = $script:RegistrationOutput }

    It "returns one object per registered device" {
        $regs = @(Get-FsRegistration)
        $regs.Count | Should -Be 2
        ($regs.UserId -join ',') | Should -Be '1002,1002'
    }

    It "reads status, transport, address and expiry" {
        $first = @(Get-FsRegistration)[0]
        $first.Domain | Should -Be '192.168.21.52'
        $first.Status | Should -Be 'Registered'
        $first.Transport | Should -Be 'UDP-NAT'
        $first.IP | Should -Be '192.168.20.45'
        $first.Port | Should -Be '5060'
        $first.Agent | Should -Be 'Zoiper'
        $first.Contact | Should -Be 'sip:1002@192.168.20.45:5060;fs_nat=yes'
        $first.ExpiresInSec | Should -Be 176
        $first.Expires | Should -Be ([DateTime]'2026-12-20 17:00:00')
        $first.PingStatus | Should -Be 'Reachable'
    }

    It "shows both devices of an extension that is registered twice" {
            $second = @(Get-FsRegistration)[1]
        $second.IP | Should -Be '192.168.20.46'
        $second.Transport | Should -Be 'UDP'
    }

    It "filters by extension" {
        $regs = @(Get-FsRegistration -UserId 1002)
        $regs.Count | Should -Be 2
        @(Get-FsRegistration -UserId 1003) | Should -HaveCount 0
    }

    It "returns nothing when nobody is registered" {
        $script:FsCli['sofia status profile internal reg'] = "`nRegistrations:`n===== ====`n`nTotal items returned: 0`n"
        { @(Get-FsRegistration) | Should -HaveCount 0 } | Should -Not -Throw
    }
}

Describe "Get-FsActiveCall" {
    BeforeEach { Reset-FakeContainer; $script:FsCli['show calls'] = $script:CallsOutput }

    It "returns one object per call with caller, destination and state" {
        $calls = @(Get-FsActiveCall)
        $calls.Count | Should -Be 1
        $call = $calls[0]
        $call.Uuid | Should -Be 'fef2b5f3-e102-4e97-9ed8-4acc27acfa68'
        $call.CallerNumber | Should -Be '1018'
        $call.CallerName | Should -Be '1018'
        $call.DialedNumber | Should -Be '1019'
        $call.CalledNumber | Should -Be '1019'
        $call.CallState | Should -Be 'ACTIVE'
        $call.Direction | Should -Be 'inbound'
        $call.OtherLegUuid | Should -Be '1c65411e-ecc4-4efa-931e-b03adef525f8'
        $call.DurationSec | Should -BeGreaterThan 0
    }

    It "filters by extension" {
        @(Get-FsActiveCall -UserId 1019).Count | Should -Be 1
        @(Get-FsActiveCall -UserId 1004) | Should -HaveCount 0
    }

    It "returns nothing when no call is up" {
        $script:FsCli['show calls'] = "`n0 total.`n"
        { @(Get-FsActiveCall) | Should -HaveCount 0 } | Should -Not -Throw
    }
}

Describe "Enable-FsVoicemail / Disable-FsVoicemail" {
    BeforeEach { Reset-FakeContainer; Add-FakeUser 1002 }

    It "enables voicemail and verifies the state" {
        $script:FsCli['db select/kaman_vm_enabled/1002'] = 'on'
        Enable-FsVoicemail -UserId 1002 -Confirm:$false
        $script:FsCliCalls | Should -Contain 'db insert/kaman_vm_enabled/1002/on'
    }

    It "disables voicemail and verifies the state" {
        $script:FsCli['db select/kaman_vm_enabled/1002'] = 'off'
        Disable-FsVoicemail -UserId 1002 -Confirm:$false
        $script:FsCliCalls | Should -Contain 'db insert/kaman_vm_enabled/1002/off'
    }

    It "fails when the stored state differs" {
        $script:FsCli['db select/kaman_vm_enabled/1002'] = 'on'
        { Disable-FsVoicemail -UserId 1002 -Confirm:$false } | Should -Throw
    }
}

Describe "Get-FsVoicemail" {
    BeforeEach {
        Reset-FakeContainer
        Add-FakeUser 1001; Add-FakeUser 1002
        $script:FsCli['db select/kaman_vm_enabled/1002'] = 'off'
        $script:FsCli['vm_boxcount default/1001@192.168.21.52|new'] = '2'
        $script:FsCli['vm_boxcount default/1001@192.168.21.52|saved'] = '0'
    }

    It "shows every mailbox: enabled unless stored as off" {
        $boxes = @(Get-FsVoicemail)
        $boxes.Count | Should -Be 2
        ($boxes | Where-Object UserId -eq '1001').VoicemailEnabled | Should -BeTrue
        ($boxes | Where-Object UserId -eq '1001').NewMessages | Should -Be 2
        ($boxes | Where-Object UserId -eq '1002').VoicemailEnabled | Should -BeFalse
        ($boxes | Where-Object UserId -eq '1002').Mailbox | Should -Be '1002@192.168.21.52'
    }

    It "warns about an unknown extension" {
        Get-FsVoicemail -UserId 1009 -WarningVariable warning
        $warning | Should -BeLike 'No directory users matched*'
    }
}

Describe "Set-FsVoicemailPassword" {
    BeforeEach { Reset-FakeContainer; Add-FakeUser 1001 -VmPin 1001 }

    It "replaces the voicemail PIN, verifies it and reloads the XML" {
        Set-FsVoicemailPassword -UserId 1001 -Pin 2468 -Confirm:$false
        $script:FsFiles["$script:Dir/1001.xml"] | Should -BeLike '*<param name="vm-password" value="2468"/>*'
        $script:FsCliCalls | Should -Contain 'reloadxml'
    }

    It "fails for an unknown user" {
        { Set-FsVoicemailPassword -UserId 1009 -Pin 2468 -Confirm:$false } | Should -Throw
    }

    It "fails when the user file has no vm-password parameter" {
        $script:FsFiles["$script:Dir/1002.xml"] = '<include><user id="1002"><params></params></user></include>'
        { Set-FsVoicemailPassword -UserId 1002 -Pin 2468 -Confirm:$false } | Should -Throw
    }
}

Describe "Get-FsVoicemailMessage / Remove-FsVoicemailMessage" {
    BeforeEach {
        Reset-FakeContainer; Add-FakeUser 1001
        $script:Messages = [xml](@"
<voicemail>
  <message>
    <username>1001</username><folder>new</folder><uuid>11111111-1111-1111-1111-111111111111</uuid>
    <cid-number>1004</cid-number><cid-name>Extension 1004</cid-name><message-len>9</message-len>
    <created_epoch>1797770000</created_epoch><read_epoch>0</read_epoch><path>/var/lib/freeswitch/storage/1001/a.wav</path>
  </message>
  <message>
    <username>1001</username><folder>saved</folder><uuid>22222222-2222-2222-2222-222222222222</uuid>
    <cid-number>1005</cid-number><cid-name>Extension 1005</cid-name><message-len>12</message-len>
    <created_epoch>1797760000</created_epoch><read_epoch>1797760100</read_epoch><path>/var/lib/freeswitch/storage/1001/b.wav</path>
  </message>
</voicemail>
"@)
        $script:FsCli['vm_list 1001@192.168.21.52/default xml'] = $script:Messages.OuterXml
    }

    It "lists the messages with sender, length and read state" {
        $messages = @(Get-FsVoicemailMessage -UserId 1001)
        $messages.Count | Should -Be 2
        $new = $messages | Where-Object Uuid -like '1111*'
        $new.FromNumber | Should -Be '1004'
        $new.LengthSec | Should -Be '9'
        $new.IsRead | Should -BeFalse
        ($messages | Where-Object Uuid -like '2222*').IsRead | Should -BeTrue
    }

    It "-OnlyNew returns the unheard messages only" {
        $new = @(Get-FsVoicemailMessage -UserId 1001 -OnlyNew)
        $new.Count | Should -Be 1
        $new[0].Uuid | Should -BeLike '1111*'
    }

    It "returns no row for an empty mailbox" {
        $script:FsCli['vm_list 1001@192.168.21.52/default xml'] = '<voicemail><messages>0</messages></voicemail>'
        { @(Get-FsVoicemailMessage -UserId 1001) | Should -HaveCount 0 } | Should -Not -Throw
    }

    It "removes a message and checks that it is gone" {
        Remove-FsVoicemailMessage -UserId 1001 -MessageId '11111111-1111-1111-1111-111111111111' -Confirm:$false
        $script:FsCliCalls | Should -Contain 'vm_delete 1001@192.168.21.52/default 11111111-1111-1111-1111-111111111111'
    }

    It "fails when the message is still listed after the delete" {
        $script:FsCli['vm_delete 1001@192.168.21.52/default 11111111-1111-1111-1111-111111111111'] = '-ERR cannot delete'
        { Remove-FsVoicemailMessage -UserId 1001 -MessageId '11111111-1111-1111-1111-111111111111' -Confirm:$false } | Should -Throw
    }

    It "needs either -MessageId or -All" {
        { Remove-FsVoicemailMessage -UserId 1001 -Confirm:$false } | Should -Throw
    }
}

Describe "Comment-based help (KPBX-55)" {
    It "every exported cmdlet has a synopsis, its parameters documented and an example" {
        $missing = foreach ($cmd in Get-Command -Module KntuPbxManager) {
            $help = Get-Help $cmd.Name
            $undocumented = @($cmd.Parameters.Keys | Where-Object { $_ -notin [System.Management.Automation.Cmdlet]::CommonParameters -and
                -not ($help.parameters.parameter | Where-Object name -eq $_) })
            if (-not $help.Synopsis -or @($help.examples.example).Count -lt 1 -or $undocumented.Count -gt 0) {
                "$($cmd.Name) (examples: $(@($help.examples.example).Count), undocumented parameters: $($undocumented -join ','))"
            }
        }
        $missing | Should -BeNullOrEmpty
    }
}
