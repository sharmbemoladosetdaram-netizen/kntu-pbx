# KntuPbxManager: management cmdlets for the KNTU PBX (FreeSWITCH in the kntu_pbx_core container).
# Every cmdlet runs fs_cli / file operations inside the container through `podman exec`;
# -Container overrides the container name.  Get-Help <cmdlet> shows the comment-based help
# (KPBX-55); Tests/KntuPbxManager.Tests.ps1 next to this file holds the Pester tests (KPBX-59).

$script:DefaultContainer      = "kntu_pbx_core"
$script:DefaultDirectoryPath  = "/etc/freeswitch/directory/default"
$script:DefaultSequentialPath = "/etc/freeswitch/dialplan/default/01_sequential.xml"
$script:DefaultConferencePath = "/etc/freeswitch/dialplan/default/02_conference.xml"
$script:DefaultSipProfile     = "internal"
$script:PinRoomPattern        = '^30\d{2}$'      # KPBX-37: PIN-protected conference rooms are 30XX
$script:BlastDialRoom         = '3100'           # emergency meeting that dials its members

function Invoke-FsContainerSh {
    <#
    .SYNOPSIS
        Runs a shell command inside the FreeSWITCH container and returns its exit code and output.
    .DESCRIPTION
        Helper used by all KntuPbxManager cmdlets: executes `sh -c <Command>` in the container
        through `podman exec`.  Nothing is returned to the pipeline; the result is a
        PSCustomObject with the properties ExitCode and Output.
    .PARAMETER Command
        Shell command to run inside the container.
    .PARAMETER StdinContent
        Text that is piped to the command's standard input (used to write files).
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Invoke-FsContainerSh -Command "fs_cli -x 'status'"
        Returns the exit code and the output of `fs_cli -x status`.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [string]$Command,
        [string]$StdinContent,
        [string]$Container = $script:DefaultContainer
    )

    if ($PSBoundParameters.ContainsKey('StdinContent')) {
        $output = $StdinContent | & podman exec -i $Container sh -c $Command 2>&1
    } else {
        $output = & podman exec $Container sh -c $Command 2>&1
    }

    return [PSCustomObject]@{
        ExitCode = $LASTEXITCODE
        Output   = ($output -join "`n")
    }
}

function Invoke-FsReloadXml {
    <#
    .SYNOPSIS
        Makes FreeSWITCH re-read its XML configuration (dial plan, directory).
    .DESCRIPTION
        Runs `fs_cli -x reloadxml` in the container.  Called automatically by the cmdlets that
        change files; pass -NoReload to those cmdlets and call this once at the end when you
        change several things.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Invoke-FsReloadXml
        Reloads the XML configuration.
    #>
    [CmdletBinding()]
    param(
        [string]$Container = $script:DefaultContainer
    )

    $res = Invoke-FsContainerSh -Command 'fs_cli -x "reloadxml"' -Container $Container
    if ($res.ExitCode -ne 0) {
        Write-Error "Failed to reload XML:`n$($res.Output)"
        return
    }
    Write-Host "FreeSWITCH: $($res.Output)" -ForegroundColor Cyan
}

function Add-FsUser {
    <#
    .SYNOPSIS
        Creates a new SIP extension (directory user) in FreeSWITCH.
    .DESCRIPTION
        Writes <UserId>.xml into the directory of the default domain and reloads the XML
        configuration (unless -NoReload).  The user gets the default SIP password
        ($${default_password} from vars.xml) and a voicemail PIN equal to the extension number.
        Nothing is written when the user already exists.
    .PARAMETER UserId
        Extension number (digits only), e.g. 1020.
    .PARAMETER Password
        SIP password.  Defaults to the FreeSWITCH variable $${default_password}.
    .PARAMETER DisplayName
        Caller ID name of the new extension.
    .PARAMETER Context
        Dial plan context of the new extension (default: default).
    .PARAMETER DirectoryPath
        Directory of the user XML files inside the container.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .PARAMETER NoReload
        Do not run reloadxml after creating the user.
    .EXAMPLE
        Add-FsUser -UserId 1020 -Password 'S3cret!' -DisplayName 'Ali Rezaei'
        Creates extension 1020 with its own SIP password.
    #>
    [CmdletBinding(SupportsShouldProcess)]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$UserId,
        [string]$Password = "`$`${default_password}",
        [string]$DisplayName = "Extension $UserId",
        [string]$Context = "default",
        [string]$DirectoryPath = $script:DefaultDirectoryPath,
        [string]$Container = $script:DefaultContainer,
        [switch]$NoReload
    )

    $ErrorActionPreference = "Stop"
    $filePath = "$($DirectoryPath.TrimEnd('/'))/$UserId.xml"

    $existsCheck = Invoke-FsContainerSh -Command "test -f '$filePath'" -Container $Container
    if ($existsCheck.ExitCode -eq 0) {
        Write-Warning "User $UserId already exists in ${Container}:$filePath."
        return
    }

    $settings = [System.Xml.XmlWriterSettings]::new()
    $settings.Indent = $true
    $settings.IndentChars = "  "
    $settings.OmitXmlDeclaration = $true

    $sw = [System.IO.StringWriter]::new()
    $writer = [System.Xml.XmlWriter]::Create($sw, $settings)

    $writer.WriteStartElement("include")
    $writer.WriteStartElement("user")
    $writer.WriteAttributeString("id", $UserId)

    $writer.WriteStartElement("params")
    @(
        @{ name = "password"; value = $Password }
        @{ name = "vm-password"; value = $UserId }
    ) | ForEach-Object {
        $writer.WriteStartElement("param")
        $writer.WriteAttributeString("name", $_.name)
        $writer.WriteAttributeString("value", $_.value)
        $writer.WriteEndElement()
    }
    $writer.WriteEndElement()

    $writer.WriteStartElement("variables")
    @(
        @{ name = "toll_allow"; value = "domestic,international,local" }
        @{ name = "accountcode"; value = $UserId }
        @{ name = "user_context"; value = $Context }
        @{ name = "effective_caller_id_name"; value = $DisplayName }
        @{ name = "effective_caller_id_number"; value = $UserId }
        @{ name = "outbound_caller_id_name"; value = "`$`${outbound_caller_name}" }
        @{ name = "outbound_caller_id_number"; value = "`$`${outbound_caller_id}" }
    ) | ForEach-Object {
        $writer.WriteStartElement("variable")
        $writer.WriteAttributeString("name", $_.name)
        $writer.WriteAttributeString("value", $_.value)
        $writer.WriteEndElement()
    }
    $writer.WriteEndElement()

    $writer.WriteEndElement()
    $writer.WriteEndElement()
    $writer.Flush()
    $writer.Close()

    if ($PSCmdlet.ShouldProcess("${Container}:$filePath", "Create user $UserId")) {
        $writeRes = Invoke-FsContainerSh `
            -Command "mkdir -p '$DirectoryPath' && cat > '$filePath'" `
            -StdinContent $sw.ToString() `
            -Container $Container

        if ($writeRes.ExitCode -ne 0) {
            Write-Error "Failed to write ${filePath}: $($writeRes.Output)"
            return
        }

        Write-Host "Created user $UserId at ${Container}:$filePath" -ForegroundColor Green

        if (-not $NoReload) {
            Invoke-FsReloadXml -Container $Container
        }
    }
}

function Remove-FsUser {
    <#
    .SYNOPSIS
        Removes a SIP extension (directory user) from FreeSWITCH.
    .DESCRIPTION
        Deletes <UserId>.xml from the directory and reloads the XML configuration (unless
        -NoReload).  Asks for confirmation (-Confirm) because the action cannot be undone.
    .PARAMETER UserId
        Extension number to remove (digits only).
    .PARAMETER DirectoryPath
        Directory of the user XML files inside the container.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .PARAMETER NoReload
        Do not run reloadxml after removing the user.
    .EXAMPLE
        Remove-FsUser -UserId 1020 -Confirm:$false
        Removes extension 1020 without asking.
    #>
    [CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$UserId,
        [string]$DirectoryPath = $script:DefaultDirectoryPath,
        [string]$Container = $script:DefaultContainer,
        [switch]$NoReload
    )

    $ErrorActionPreference = "Stop"
    $filePath = "$($DirectoryPath.TrimEnd('/'))/$UserId.xml"
    $existsCheck = Invoke-FsContainerSh -Command "test -f '$filePath'" -Container $Container
    if ($existsCheck.ExitCode -ne 0) {
        Write-Warning "User file ${Container}:$filePath not found."
        return
    }

    if ($PSCmdlet.ShouldProcess("${Container}:$filePath", "Remove user $UserId")) {
        $rmRes = Invoke-FsContainerSh -Command "rm -f '$filePath'" -Container $Container
        if ($rmRes.ExitCode -ne 0) {
            Write-Error "Failed to remove ${filePath}: $($rmRes.Output)"
            return
        }

        Write-Host "Removed user $UserId from $Container." -ForegroundColor Yellow

        if (-not $NoReload) {
            Invoke-FsReloadXml -Container $Container
        }
    }
}

function Get-FsUser {
    <#
    .SYNOPSIS
        Lists the SIP extensions (directory users) of the default domain.
    .DESCRIPTION
        Reads every user XML file in the directory and returns one object per extension with
        UserId, DisplayName, Context and File.  The objects can be filtered and sorted in the
        pipeline.
    .PARAMETER UserId
        Only this extension.
    .PARAMETER DirectoryPath
        Directory of the user XML files inside the container.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Get-FsUser | Where-Object DisplayName -like '*Ali*' | Format-Table
        Shows the extensions whose display name contains "Ali".
    .EXAMPLE
        Get-FsUser -UserId 1001
        Shows extension 1001.
    #>
    [CmdletBinding()]
    param(
        [string]$UserId,
        [string]$DirectoryPath = $script:DefaultDirectoryPath,
        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"
    $dirCheck = Invoke-FsContainerSh -Command "test -d '$DirectoryPath'" -Container $Container
    if ($dirCheck.ExitCode -ne 0) {
        Write-Error "Directory ${Container}:$DirectoryPath not found."
        return
    }

    $shCmd = "for f in '$($DirectoryPath.TrimEnd('/'))'/*.xml; do [ -f `"`$f`" ] || continue; echo '===FS_FILE:'`$(basename `"`$f`")'==='; cat `"`$f`"; echo ''; done"
    $res = Invoke-FsContainerSh -Command $shCmd -Container $Container
    if ($res.ExitCode -ne 0 -or [string]::IsNullOrWhiteSpace($res.Output)) {
        return
    }

    $blocks = $res.Output -split '(?m)^===FS_FILE:' | Where-Object { $_.Trim() -ne '' }
    $results = foreach ($block in $blocks) {
        $lines = $block -split "`n", 2
        if ($lines.Count -lt 2) { continue }
        $fileName = $lines[0].Replace('===', '').Trim()
        $rawXml   = $lines[1].Trim()

        try {
            [xml]$xml = $rawXml
            $userNode = $xml.include.user
            if (-not $userNode) { continue }

            $id = $userNode.id
            if ($UserId -and $id -ne $UserId) { continue }

            $displayName = ($userNode.variables.variable | Where-Object { $_.name -eq "effective_caller_id_name" }).value
            $context     = ($userNode.variables.variable | Where-Object { $_.name -eq "user_context" }).value

            [PSCustomObject]@{
                UserId      = $id
                DisplayName = $displayName
                Context     = $context
                File        = $fileName
            }
        } catch {
            Write-Warning "Failed to parse ${fileName}: $_"
        }
    }

    $results | Sort-Object UserId
}

function Set-FsSequentialHunt {
    <#
    .SYNOPSIS
        Rewrites the sequential hunting dial plan (dialplan/default/01_sequential.xml).
    .DESCRIPTION
        Generates the extension that rings every device of the dialled extension one after the
        other (leg_timeout seconds each) and sends the caller to voicemail when nobody answers.
        By default the bridge also arms the ad-hoc 3-way merge hook (merge_to_conf.lua), which
        must survive every rewrite of this file; -NoAdHocMerge writes the plain bridge.
        The file is replaced and reloadxml is run (unless -NoReload).
    .PARAMETER Name
        Name of the dial plan extension.
    .PARAMETER LegTimeout
        Seconds each device rings before the next one is tried (1-300).
    .PARAMETER ConfirmFile
        Prompt played to the answering side when a confirm key is configured.
    .PARAMETER ContinueOnFail
        Continue with the next device after a failed leg (true / false).
    .PARAMETER VoicemailRealm
        mod_db realm that stores "off" for extensions without voicemail.
    .PARAMETER LuaScriptPath
        Lua script that returns the registered contacts of an extension in hunting order.
    .PARAMETER NoAdHocMerge
        Omit the ad-hoc 3-way conference hook (execute_on_answer=lua merge_to_conf.lua) from the bridge.
    .PARAMETER OutputPath
        Dial plan file to write inside the container.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .PARAMETER NoReload
        Do not run reloadxml after writing the file.
    .EXAMPLE
        Set-FsSequentialHunt -LegTimeout 20
        Every device now rings 20 seconds before the next one is tried.
    .EXAMPLE
        Set-FsSequentialHunt -LegTimeout 15 -Confirm | Out-Null; Get-FsSequentialHunt
        Writes the default configuration and shows the result.
    #>
    [CmdletBinding(SupportsShouldProcess)]
    param(
        [string]$Name = "sequential_hunting_with_confirm",
        [ValidateRange(1, 300)]
        [int]$LegTimeout = 15,
        [string]$ConfirmFile = "tone_stream://%(200,0,800)",
        [string]$ContinueOnFail = "true",
        [string]$VoicemailRealm = "kaman_vm_enabled",
        [string]$LuaScriptPath = "`$`${conf_dir}/scripts/seq_contacts.lua",
        [switch]$NoAdHocMerge,
        [string]$OutputPath = $script:DefaultSequentialPath,
        [string]$Container = $script:DefaultContainer,
        [switch]$NoReload
    )

    $ErrorActionPreference = "Stop"
    $settings = [System.Xml.XmlWriterSettings]::new()
    $settings.Indent = $true
    $settings.IndentChars = "  "
    $settings.OmitXmlDeclaration = $true

    $sw = [System.IO.StringWriter]::new()
    $writer = [System.Xml.XmlWriter]::Create($sw, $settings)

    $writer.WriteStartElement("extension")
    $writer.WriteAttributeString("name", $Name)

    $writer.WriteStartElement("condition")
    $writer.WriteAttributeString("field", "`${user_exists(id `${destination_number} `${domain_name})}")
    $writer.WriteAttributeString("expression", '^true$')

    # execute_on_answer runs merge_to_conf.lua on every leg that answers; when the caller is in a
    # second call from the same phone, both calls are merged into a conference (KPBX-38/39).
    $bridgeOptions = if ($NoAdHocMerge) {
        "leg_timeout=$LegTimeout"
    } else {
        "leg_timeout=$LegTimeout,execute_on_answer=lua `$`${conf_dir}/scripts/merge_to_conf.lua hook `${uuid}"
    }

    $actions = @(
        @{ app = "set";    data = "group_confirm_file=$ConfirmFile" }
        @{ app = "set";    data = "continue_on_fail=$ContinueOnFail" }
        @{ app = "set";    data = "hangup_after_bridge=true" }
        @{ app = "export"; data = "hold_music=`$`${kntu_hold_audio}" }      # what a party on hold hears
        @{ app = "set";    data = "seq_contacts=`${lua($LuaScriptPath `${destination_number} `${domain_name})}" }
        @{ app = "bridge"; data = "{$bridgeOptions}`${seq_contacts}" }
        @{ app = "set";    data = "vm_state=`${cond('`${db(select/$VoicemailRealm/`${destination_number})}' == 'off' ? off : on)}" }
        @{ app = "transfer"; data = "VM_GATE_`${destination_number}_`${vm_state} XML default" }
    )

    foreach ($action in $actions) {
        $writer.WriteStartElement("action")
        $writer.WriteAttributeString("application", $action.app)
        $writer.WriteAttributeString("data", $action.data)
        $writer.WriteEndElement()
    }

    $writer.WriteEndElement()
    $writer.WriteEndElement()
    $writer.Flush()
    $writer.Close()

    if ($PSCmdlet.ShouldProcess("${Container}:$OutputPath", "Update sequential hunting config")) {
        $parentDir = [System.IO.Path]::GetDirectoryName($OutputPath)
        $writeRes = Invoke-FsContainerSh `
            -Command "mkdir -p '$parentDir' && cat > '$OutputPath'" `
            -StdinContent $sw.ToString() `
            -Container $Container

        if ($writeRes.ExitCode -ne 0) {
            Write-Error "Failed to write ${OutputPath}: $($writeRes.Output)"
            return
        }

        Write-Host "Updated sequential hunting config: ${Container}:$OutputPath" -ForegroundColor Green

        if (-not $NoReload) {
            Invoke-FsReloadXml -Container $Container
        }
    }
}

function Get-FsSequentialHunt {
    <#
    .SYNOPSIS
        Shows the settings of the sequential hunting dial plan.
    .DESCRIPTION
        Parses dialplan/default/01_sequential.xml and returns one object: Name, LegTimeout,
        ConfirmFile, ContinueOnFail, VoicemailRealm, VoicemailRouting, AdHocMerge and Path.
    .PARAMETER Path
        Dial plan file to read inside the container.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Get-FsSequentialHunt
        Shows the leg timeout and the other hunting settings.
    #>
    [CmdletBinding()]
    param(
        [string]$Path = $script:DefaultSequentialPath,
        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"
    $res = Invoke-FsContainerSh -Command "cat '$Path'" -Container $Container
    if ($res.ExitCode -ne 0) {
        Write-Warning "File ${Container}:$Path not found."
        return
    }

    [xml]$xml = $res.Output
    $actions = $xml.extension.condition.action

    $getVal = {
        param($key)
        $item = $actions | Where-Object { $_.application -eq "set" -and $_.data -like "$key=*" }
        if ($item) { $item.data.Substring($key.Length + 1) } else { $null }
    }

    $bridgeData = ($actions | Where-Object { $_.application -eq "bridge" }).data
    $timeout = if ($bridgeData -match 'leg_timeout=(\d+)') { [int]$Matches[1] } else { $null }

    $vmState = $actions | Where-Object { $_.application -eq "set" -and $_.data -like "vm_state=*" }
    $vmRealm = if ($vmState.data -match 'db\(select/([^/]+)/') { $Matches[1] } else { $null }
    $hasVmRouting = $actions | Where-Object { $_.application -eq "transfer" -and $_.data -like "VM_GATE_*" }
    $hasMerge = $bridgeData -match 'merge_to_conf\.lua'

    [PSCustomObject]@{
        Name             = $xml.extension.name
        LegTimeout       = $timeout
        ConfirmFile      = & $getVal "group_confirm_file"
        ContinueOnFail   = & $getVal "continue_on_fail"
        VoicemailRealm   = $vmRealm
        VoicemailRouting = if ($hasVmRouting) { "Yes" } else { "No" }
        AdHocMerge       = if ($hasMerge) { "Yes" } else { "No" }
        Path             = "${Container}:$Path"
    }
}

# --- conferences: PIN-protected rooms (KPBX-37) ------------------------------------------

function Set-FsConferenceRoom {
    <#
    .SYNOPSIS
        Creates or changes a PIN-protected conference room (30XX).
    .DESCRIPTION
        Stores the PIN of the room in FreeSWITCH's database (realm kaman_conf_pins) and verifies
        it by reading it back.  Dialling the room plays a Persian prompt and asks for the PIN;
        moderators (extensions in -Moderators) join without PIN.  When moderators are configured,
        everybody else waits in the room until a moderator arrives (wait-mod).
        Only 30XX numbers are accepted: other numbers would shadow an extension or call group.
    .PARAMETER RoomNumber
        Room number, 3000-3099.
    .PARAMETER Pin
        PIN the callers must enter (3-10 digits).
    .PARAMETER Moderators
        Extensions that join the room without PIN (digits, comma separated).  An empty list
        removes the moderators of the room.
    .PARAMETER InitialState
        Stored for compatibility with older tooling (inactive / active); the dial plan ignores it.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321
        Room 3010 is opened with PIN 4321.
    .EXAMPLE
        Set-FsConferenceRoom -RoomNumber 3010 -Pin 4321 -Moderators 1001,1002
        Same room; 1001 and 1002 join without PIN and others wait for one of them.
    #>
    [CmdletBinding(SupportsShouldProcess)]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^30\d{2}$', ErrorMessage = 'The room number must be a 4-digit number in the 30XX range (3000-3099): other numbers would shadow an extension.')]
        [string]$RoomNumber,

        [Parameter(Mandatory)]
        [ValidatePattern('^\d{3,10}$')]
        [string]$Pin,

        [AllowEmptyCollection()]
        [string[]]$Moderators,
        [ValidateSet("inactive", "active")]
        [string]$InitialState = "inactive",

        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"

    $moderatorList = @()
    if ($PSBoundParameters.ContainsKey('Moderators')) {
        $moderatorList = @($Moderators | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
        foreach ($ext in $moderatorList) {
            if ($ext -notmatch '^\d+$') {
                Write-Error "Invalid moderator '$ext': extensions are digits only."
                return
            }
        }
        $moderatorList = @($moderatorList | Select-Object -Unique)
    }

    if (-not $PSCmdlet.ShouldProcess("${Container}:db(kaman_conf_pins/$RoomNumber)", "Configure conference room $RoomNumber")) {
        return
    }

    $res = Invoke-FsContainerSh -Command "fs_cli -x 'db insert/kaman_conf_pins/$RoomNumber/$Pin'" -Container $Container
    if ($res.ExitCode -ne 0 -or $res.Output -match '^-ERR') {
        Write-Error "Failed to insert PIN for conference room ${RoomNumber}:`n$($res.Output)"
        return
    }

    $stateRes = Invoke-FsContainerSh -Command "fs_cli -x 'db insert/kaman_conf_active/$RoomNumber/$InitialState'" -Container $Container
    if ($stateRes.ExitCode -ne 0 -or $stateRes.Output -match '^-ERR') {
        Write-Error "Failed to insert state for conference room ${RoomNumber}:`n$($stateRes.Output)"
        return
    }

    if ($PSBoundParameters.ContainsKey('Moderators')) {
        if ($moderatorList.Count -gt 0) {
            $modRes = Invoke-FsContainerSh -Command "fs_cli -x 'db insert/kaman_conf_moderators/$RoomNumber/$($moderatorList -join ',')'" -Container $Container
            if ($modRes.ExitCode -ne 0 -or $modRes.Output -match '^-ERR') {
                Write-Error "Failed to set the moderators of room ${RoomNumber}:`n$($modRes.Output)"
                return
            }
        } else {
            Invoke-FsContainerSh -Command "fs_cli -x 'db delete/kaman_conf_moderators/$RoomNumber'" -Container $Container | Out-Null
        }
    }

    $verifyRes = Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_conf_pins/$RoomNumber'" -Container $Container
    $storedPin = $verifyRes.Output.Trim()
    if ($storedPin -ne $Pin) {
        Write-Error "Verification failed for room ${RoomNumber}: stored pin is '$storedPin', expected '$Pin'. Is mod_db loaded in the container?"
        return
    }

    $summary = if ($moderatorList.Count -gt 0) { ", moderators: $($moderatorList -join ', ')" } else { "" }
    Write-Host "Conference room $RoomNumber configured (state=$InitialState$summary, verified)." -ForegroundColor Green
}

function Remove-FsConferenceRoom {
    <#
    .SYNOPSIS
        Removes a PIN-protected conference room.
    .DESCRIPTION
        Deletes the PIN, the state and the moderators of the room from FreeSWITCH's database and
        verifies that the PIN is gone.  Any number is accepted so that rooms created before the
        30XX restriction can be cleaned up.  Asks for confirmation (-Confirm).
    .PARAMETER RoomNumber
        Room number to remove.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Remove-FsConferenceRoom -RoomNumber 3010 -Confirm:$false
        Closes room 3010 without asking.
    #>
    [CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$RoomNumber,

        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"

    if (-not $PSCmdlet.ShouldProcess("${Container}:db(kaman_conf_pins/$RoomNumber)", "Remove conference room $RoomNumber")) {
        return
    }

    Invoke-FsContainerSh -Command "fs_cli -x 'db delete/kaman_conf_pins/$RoomNumber'" -Container $Container | Out-Null
    Invoke-FsContainerSh -Command "fs_cli -x 'db delete/kaman_conf_active/$RoomNumber'" -Container $Container | Out-Null
    Invoke-FsContainerSh -Command "fs_cli -x 'db delete/kaman_conf_moderators/$RoomNumber'" -Container $Container | Out-Null

    # A missing key answers "-ERR no reply" (or an empty line) - both mean the
    # room is gone. Only a leftover pin value counts as a failure.
    $left = (Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_conf_pins/$RoomNumber'" -Container $Container).Output.Trim()
    if ($left -ne '' -and $left -notmatch '^(-ERR|!err!)') {
        Write-Error "Failed to remove conference room ${RoomNumber}: pin still present after delete.`n$left"
        return
    }

    Write-Host "Removed conference room $RoomNumber from the conference registry." -ForegroundColor Yellow
}

function Get-FsConferenceRoom {
    <#
    .SYNOPSIS
        Lists the configured PIN-protected conference rooms.
    .DESCRIPTION
        Returns one object per room in FreeSWITCH's database: RoomNumber, Pin, Moderators, State
        and Live (a member is currently in the room).
    .PARAMETER RoomNumber
        Only this room.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Get-FsConferenceRoom | Format-Table
        Shows every configured room with its PIN and moderators.
    .EXAMPLE
        Get-FsConferenceRoom -RoomNumber 3010
        Shows room 3010 only.
    #>
    [CmdletBinding()]
    param(
        [string]$RoomNumber,
        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"
    $listRes = Invoke-FsContainerSh -Command "fs_cli -x 'db list/kaman_conf_pins'" -Container $Container
    if ($listRes.ExitCode -ne 0 -or ($listRes.Output -match '^-ERR|^!err!' -and $listRes.Output -notmatch 'no reply')) {
        Write-Error "Could not read conference db from ${Container}: $($listRes.Output)"
        return
    }
    # mod_db answers "-ERR no reply" for an empty realm: then there is simply no room.

    $confListRes = Invoke-FsContainerSh -Command "fs_cli -x 'conference list'" -Container $Container
    $confRaw     = $confListRes.Output
    $domainRes   = Invoke-FsContainerSh -Command 'fs_cli -x "eval \$\${domain_name}"' -Container $Container
    $domain      = $domainRes.Output.Trim()

    $rooms = ($listRes.Output -split '[\r\n,]') |
        ForEach-Object { $_.Trim() } |
        Where-Object { $_ -match '^\d+$' } |
        Select-Object -Unique

    foreach ($num in $rooms) {
        if ($RoomNumber -and $num -ne $RoomNumber) { continue }

        $pinRes = Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_conf_pins/$num'" -Container $Container
        $pin    = ($pinRes.Output).Trim()
        if ([string]::IsNullOrWhiteSpace($pin) -or $pin -like "-ERR*" -or $pin -like "!err!*") {
            continue
        }

        $stateRes = Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_conf_active/$num'" -Container $Container
        $state    = ($stateRes.Output).Trim()
        if ([string]::IsNullOrWhiteSpace($state) -or $state -like "-ERR*" -or $state -like "!err!*") {
            $state = "inactive"
        }

        $modRes      = Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_conf_moderators/$num'" -Container $Container
        $moderators  = ($modRes.Output).Trim()
        if ([string]::IsNullOrWhiteSpace($moderators) -or $moderators -like "-ERR*" -or $moderators -like "!err!*") {
            $moderators = ""
        }

        # a PIN room's conference is named "<room>-<domain>"; the answer starts with "+OK "
        $isLive = if ($confRaw -match "(?m)^(?:\+OK\s+)?Conference\s+$([regex]::Escape($num))-$([regex]::Escape($domain))\b") { "Yes" } else { "No" }

        [PSCustomObject]@{
            RoomNumber = $num
            Pin        = $pin
            Moderators = $moderators
            State      = $state
            LiveRoom   = $isLive
        }
    }
}

# --- conferences: live view and blast dial (KPBX-41) ------------------------------------

function Get-FsConference {
    <#
    .SYNOPSIS
        Lists the conference rooms of the PBX with their members and live state.
    .DESCRIPTION
        Returns one object per conference:
          BlastDial - the emergency meeting 3100 and the extensions it dials (02_conference.xml);
          PinRoom   - PIN-protected rooms (Set-FsConferenceRoom) and their moderators;
          AdHoc     - conferences that are currently live but not configured, e.g. the ad-hoc
                      3-way merges created by merge_to_conf.lua (conf_<extension>).
        Members     configured members of the room,
        MemberList  the same as a comma separated string,
        Live / LiveMembers  whether the conference is active and how many callers are in it.
    .PARAMETER Name
        Only this conference (room number or conference name).
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Get-FsConference | Format-Table Name, Type, MemberList, LiveMembers
        Shows every configured room and who is in it right now.
    .EXAMPLE
        Get-FsConference -Name 3100 | Select-Object -ExpandProperty Members
        Lists the extensions the emergency meeting dials.
    #>
    [CmdletBinding()]
    param(
        [string]$Name,
        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"
    $domainRes = Invoke-FsContainerSh -Command 'fs_cli -x "eval \$\${domain_name}"' -Container $Container
    $domain    = $domainRes.Output.Trim()

    # live conferences: name -> member count, and the member lines
    $live = @{}
    $listRes = Invoke-FsContainerSh -Command "fs_cli -x 'conference list'" -Container $Container
    # output: "+OK Conference <name> (<n> member(s) rate: 8000 flags: ...)" followed by one line per member
    $livePattern = '(?m)^(?:\+OK\s+)?Conference\s+(?<name>\S+)\s+\((?<count>\d+) members?(?:\s|\))'
    foreach ($m in [regex]::Matches($listRes.Output, $livePattern)) {
        if ($true) {
            $live[$m.Groups[1].Value] = [int]$m.Groups[2].Value
        }
    }

    $result = [System.Collections.Generic.List[object]]::new()

    # 1) blast dial: members configured in the dial plan
    $dialplanRes = Invoke-FsContainerSh -Command "cat '$($script:DefaultConferencePath)'" -Container $Container
    if ($dialplanRes.ExitCode -eq 0) {
        $members = @([regex]::Matches($dialplanRes.Output, 'conference_set_auto_outcall"\s+data="user/(\d+)"') |
            ForEach-Object { $_.Groups[1].Value })
        $confName = "$($script:BlastDialRoom)@default"
        $result.Add([PSCustomObject]@{
            Name         = $script:BlastDialRoom
            Type         = 'BlastDial'
            Members      = $members
            MemberList   = ($members -join ', ')
            Live         = if ($live.ContainsKey($confName)) { 'Yes' } else { 'No' }
            LiveMembers  = if ($live.ContainsKey($confName)) { $live[$confName] } else { 0 }
        })
    }

    # 2) PIN rooms and their moderators
    foreach ($room in @(Get-FsConferenceRoom -Container $Container)) {
        $confName = "$($room.RoomNumber)-$domain"
        $mods = @($room.Moderators -split '[,\s]+' | Where-Object { $_ })
        $result.Add([PSCustomObject]@{
            Name         = $room.RoomNumber
            Type         = 'PinRoom'
            Members      = $mods
            MemberList   = ($mods -join ', ')
            Live         = if ($live.ContainsKey($confName)) { 'Yes' } else { 'No' }
            LiveMembers  = if ($live.ContainsKey($confName)) { $live[$confName] } else { 0 }
        })
    }

    # 3) live conferences that are neither of the above (ad-hoc merges, direct conference calls)
    $known = @($result | ForEach-Object { $_.Name })
    foreach ($confName in $live.Keys) {
        $base = ($confName -split '@')[0]
        $roomNumber = ($base -split '-')[0]
        if ($known -contains $roomNumber -or $known -contains $base) { continue }
        $type = if ($base -like 'conf_*') { 'AdHoc' } else { 'Other' }
        $result.Add([PSCustomObject]@{
            Name         = $base
            Type         = $type
            Members      = @()
            MemberList   = ''
            Live         = 'Yes'
            LiveMembers  = $live[$confName]
        })
    }

    $out = $result | Sort-Object Type, Name
    if ($Name) {
        $out = $out | Where-Object { $_.Name -eq $Name -or $_.Members -contains $Name }
    }
    $out
}

function Set-FsConference {
    <#
    .SYNOPSIS
        Sets the extensions the emergency meeting (blast dial 3100) calls.
    .DESCRIPTION
        Validates every member (digits only, unique, an existing extension in the default
        domain), rewrites the conference_set_auto_outcall entries of the blast dial extension in
        dialplan/default/02_conference.xml and runs reloadxml (unless -NoReload), so the change
        takes effect without a restart.  Members that are already in the file are replaced.
    .PARAMETER RoomNumber
        Number of the blast dial room (3100).
    .PARAMETER Members
        Extensions the meeting calls when somebody dials the room.
    .PARAMETER Path
        Dial plan file that holds the blast dial extension.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .PARAMETER NoReload
        Do not run reloadxml after writing the file.
    .EXAMPLE
        Set-FsConference -Members 1001,1002,1003,1004
        The emergency meeting now calls four extensions.
    .EXAMPLE
        Set-FsConference -Members 1005 | Out-Null; Get-FsConference -Name 3100
        Reduces the member list to 1005 and shows the result.
    #>
    [CmdletBinding(SupportsShouldProcess)]
    param(
        [ValidatePattern('^3100$', ErrorMessage = 'Only the blast dial room 3100 can be configured here; PIN rooms are set with Set-FsConferenceRoom.')]
        [string]$RoomNumber = $script:BlastDialRoom,

        [Parameter(Mandatory)]
        [ValidateNotNullOrEmpty()]
        [string[]]$Members,

        [string]$Path = $script:DefaultConferencePath,
        [string]$Container = $script:DefaultContainer,
        [switch]$NoReload
    )

    $ErrorActionPreference = "Stop"

    # --- validation -------------------------------------------------------------------------
    $list = @($Members | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    if ($list.Count -eq 0) {
        Write-Error "No members given."
        return
    }
    foreach ($ext in $list) {
        if ($ext -notmatch '^\d+$') {
            Write-Error "Invalid member '$ext': extensions are digits only."
            return
        }
    }
    $list = @($list | Select-Object -Unique)

    $domainRes = Invoke-FsContainerSh -Command 'fs_cli -x "eval \$\${domain_name}"' -Container $Container
    $domain = $domainRes.Output.Trim()
    foreach ($ext in $list) {
        $exists = (Invoke-FsContainerSh -Command "fs_cli -x 'user_exists id $ext $domain'" -Container $Container).Output.Trim()
        if ($exists -notmatch '^true') {
            Write-Error "Cannot add '$ext' to the blast dial list: it is not an extension of the PBX."
            return
        }
    }

    if (-not $PSCmdlet.ShouldProcess("${Container}:$Path", "Set the members of blast dial $RoomNumber to $($list -join ', ')")) {
        return
    }

    # --- rewrite the conference_set_auto_outcall actions, keep the rest of the file -----------
    $readRes = Invoke-FsContainerSh -Command "cat '$Path'" -Container $Container
    if ($readRes.ExitCode -ne 0) {
        Write-Error "Failed to read ${Path}: $($readRes.Output)"
        return
    }

    $lines = $readRes.Output -split "`r?`n"
    $out = [System.Collections.Generic.List[string]]::new()
    $replaced = $false
    foreach ($line in $lines) {
        if ($line -match '^(\s*)<action application="conference_set_auto_outcall"') {
            if (-not $replaced) {
                $replaced = $true
                $indent = $Matches[1]
                foreach ($ext in $list) {
                    $out.Add(('{0}<action application="conference_set_auto_outcall" data="user/{1}"/>' -f $indent, $ext))
                }
            }
            continue
        }
        $out.Add($line)
    }
    if (-not $replaced) {
        Write-Error "No blast dial extension (conference_set_auto_outcall) found in ${Path}."
        return
    }

    $writeRes = Invoke-FsContainerSh -Command "cat > '$Path'" -StdinContent ($out -join "`n") -Container $Container
    if ($writeRes.ExitCode -ne 0) {
        Write-Error "Failed to write ${Path}: $($writeRes.Output)"
        return
    }

    $countRes = Invoke-FsContainerSh -Command "grep -c 'conference_set_auto_outcall' '$Path'" -Container $Container
    if ($countRes.Output.Trim() -ne "$($list.Count)") {
        Write-Error "Verification failed: expected $($list.Count) blast dial members in ${Path}, found '$($countRes.Output.Trim())'."
        return
    }

    Write-Host "Blast dial $RoomNumber now calls: $($list -join ', ') (verified)." -ForegroundColor Green

    if (-not $NoReload) {
        Invoke-FsReloadXml -Container $Container
    }
}

# --- live state: registrations and calls (KPBX-40) ---------------------------------------

function Get-FsRegistration {
    <#
    .SYNOPSIS
        Lists the SIP devices that are currently registered on the PBX.
    .DESCRIPTION
        Reads the registration list of the SIP profile (one entry per device, so an extension
        that is registered on several phones appears once per phone) and returns one object per
        registration: UserId, Domain, Status, Transport, Contact, IP, Port, Agent (user agent),
        Expires, ExpiresInSec and PingStatus.  The objects can be filtered in the pipeline.
    .PARAMETER UserId
        Only the registrations of this extension.
    .PARAMETER Profile
        SIP profile to read (default: internal).
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Get-FsRegistration | Format-Table UserId, IP, Port, ExpiresInSec
        Shows every registered device.
    .EXAMPLE
        Get-FsRegistration -UserId 1002
        Shows on which devices extension 1002 is registered right now.
    #>
    [CmdletBinding()]
    param(
        [string]$UserId,
        [string]$Profile = $script:DefaultSipProfile,
        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"
    $res = Invoke-FsContainerSh -Command "fs_cli -x 'sofia status profile $Profile reg'" -Container $Container
    if ($res.ExitCode -ne 0) {
        Write-Error "Could not read the registrations of profile $Profile on ${Container}: $($res.Output)"
        return
    }

    # every registration is a block of "Key:<tab>value" lines separated by blank lines
    foreach ($block in ($res.Output -split '(?:\r?\n){2,}')) {
        if ($block -notmatch '(?m)^User:') { continue }

        $fields = @{}
        foreach ($line in ($block -split '\r?\n')) {
            if ($line -match '^(?<key>[A-Za-z-]+):\s*(?<value>.*)$') {
                $fields[$Matches.key] = $Matches.value.Trim()
            }
        }

        $user, $domain = $fields['User'] -split '@', 2
        if ($UserId -and $user -ne $UserId) { continue }

        $status = $fields['Status']
        $state      = if ($status -match '^(?<s>[A-Za-z-]+)') { $Matches['s'] } else { $status }
        $transport  = if ($status -match '\((?<t>[^)]*)\)') { $Matches['t'] } else { '' }
        $expires    = $null
        $expiresIn  = $null
        if ($status -match 'EXP\((?<e>[^)]+)\)\s*EXPSECS\((?<s>\d+)\)') {
            $parsed = [DateTime]::MinValue
            if ([DateTime]::TryParse($Matches['e'], [ref]$parsed)) { $expires = $parsed }
            $expiresIn = [int]$Matches['s']
        }
        $contact = if ($fields['Contact'] -match '<(?<uri>[^>]+)>') { $Matches['uri'] } else { $fields['Contact'] }

        [PSCustomObject]@{
            UserId       = $user
            Domain       = $domain
            Status       = $state
            Transport    = $transport
            IP           = $fields['IP']
            Port         = $fields['Port']
            Contact      = $contact
            Agent        = $fields['Agent']
            PingStatus   = $fields['Ping-Status']
            Expires      = $expires
            ExpiresInSec = $expiresIn
        }
    }
}

function Get-FsActiveCall {
    <#
    .SYNOPSIS
        Lists the calls that are active on the PBX right now.
    .DESCRIPTION
        Reads FreeSWITCH's call list (one row per call, not per leg) and returns one object per
        call: Uuid, Direction, Created, DurationSec, CallerNumber, CallerName, DialedNumber,
        CalledNumber, CallState and OtherLegUuid.  The objects can be filtered in the pipeline.
    .PARAMETER UserId
        Only the calls in which this extension is the caller or the called party.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Get-FsActiveCall | Format-Table CallerNumber, CalledNumber, CallState, DurationSec
        Shows who is calling whom.
    .EXAMPLE
        Get-FsActiveCall -UserId 1002
        Shows the calls of extension 1002.
    #>
    [CmdletBinding()]
    param(
        [string]$UserId,
        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"
    $res = Invoke-FsContainerSh -Command "fs_cli -x 'show calls'" -Container $Container
    if ($res.ExitCode -ne 0) {
        Write-Error "Could not read the calls on ${Container}: $($res.Output)"
        return
    }

    $lines = $res.Output -split '\r?\n'
    $header = $lines | Where-Object { $_ -like 'uuid,direction*' } | Select-Object -First 1
    if (-not $header) { return }          # "0 total." only
    $columns = $header -split ','
    $now = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()

    foreach ($line in $lines) {
        if ($line -eq $header -or [string]::IsNullOrWhiteSpace($line) -or $line -match '^\d+ total') { continue }
        $values = $line -split ','
        if ($values.Count -lt $columns.Count) { continue }

        $row = @{}
        for ($i = 0; $i -lt $columns.Count; $i++) { $row[$columns[$i]] = $values[$i] }

        $caller = $row['cid_num']
        $called = if ($row['callee_num']) { $row['callee_num'] } else { $row['dest'] }
        if ($UserId -and @($caller, $row['dest'], $called) -notcontains $UserId) { continue }

        $created = 0L
        [void][long]::TryParse($row['created_epoch'], [ref]$created)

        [PSCustomObject]@{
            Uuid         = $row['uuid']
            Direction    = $row['direction']
            Created      = $row['created']
            DurationSec  = if ($created -gt 0) { [int]($now - $created) } else { $null }
            CallerNumber = $caller
            CallerName   = $row['cid_name']
            DialedNumber = $row['dest']
            CalledNumber = $called
            CalledName   = $row['sent_callee_name']
            CallState    = $row['callstate']
            OtherLegUuid = $row['b_uuid']
        }
    }
}

# --- voicemail ---------------------------------------------------------------------------

function Enable-FsVoicemail {
    <#
    .SYNOPSIS
        Enables voicemail for an extension (the default).
    .DESCRIPTION
        Stores "on" for the extension in FreeSWITCH's database (realm kaman_vm_enabled) and
        verifies the value.  Unanswered calls to the extension are then sent to voicemail.
    .PARAMETER UserId
        Extension number.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Enable-FsVoicemail -UserId 1002
        Unanswered calls to 1002 go to voicemail again.
    #>
    [CmdletBinding(SupportsShouldProcess)]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$UserId,

        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"

    if (-not $PSCmdlet.ShouldProcess("${Container}:db(kaman_vm_enabled/$UserId)", "Enable voicemail for extension $UserId")) {
        return
    }

    $res = Invoke-FsContainerSh -Command "fs_cli -x 'db insert/kaman_vm_enabled/$UserId/on'" -Container $Container
    if ($res.ExitCode -ne 0 -or $res.Output -match '^-ERR') {
        Write-Error "Failed to enable voicemail for extension ${UserId}:`n$($res.Output)"
        return
    }

    $verifyRes = Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_vm_enabled/$UserId'" -Container $Container
    if ($verifyRes.Output.Trim() -ne 'on') {
        Write-Error "Verification failed for extension ${UserId}: stored state is '$($verifyRes.Output.Trim())', expected 'on'. Is mod_db loaded in the container?"
        return
    }

    Write-Host "Voicemail enabled for extension $UserId (verified)." -ForegroundColor Green
}

function Disable-FsVoicemail {
    <#
    .SYNOPSIS
        Disables voicemail for an extension.
    .DESCRIPTION
        Stores "off" for the extension in FreeSWITCH's database and verifies the value.  When
        nobody answers, the caller is no longer connected to voicemail.
    .PARAMETER UserId
        Extension number.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Disable-FsVoicemail -UserId 1002
        Unanswered calls to 1002 end without voicemail.
    #>
    [CmdletBinding(SupportsShouldProcess)]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$UserId,

        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"

    if (-not $PSCmdlet.ShouldProcess("${Container}:db(kaman_vm_enabled/$UserId)", "Disable voicemail for extension $UserId")) {
        return
    }

    $res = Invoke-FsContainerSh -Command "fs_cli -x 'db insert/kaman_vm_enabled/$UserId/off'" -Container $Container
    if ($res.ExitCode -ne 0 -or $res.Output -match '^-ERR') {
        Write-Error "Failed to disable voicemail for extension ${UserId}:`n$($res.Output)"
        return
    }

    $verifyRes = Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_vm_enabled/$UserId'" -Container $Container
    if ($verifyRes.Output.Trim() -ne 'off') {
        Write-Error "Verification failed for extension ${UserId}: stored state is '$($verifyRes.Output.Trim())', expected 'off'. Is mod_db loaded in the container?"
        return
    }

    Write-Host "Voicemail disabled for extension $UserId (verified)." -ForegroundColor Yellow
}

function Resolve-FsVoicemailDomain {
    <#
    .SYNOPSIS
        Returns the FreeSWITCH domain used for voicemail mailboxes.
    .DESCRIPTION
        Returns -Domain when it is given, otherwise reads the global variable domain_name from
        FreeSWITCH ($${domain_name}, the IP address of the PBX).
    .PARAMETER Domain
        Domain to pass through.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Resolve-FsVoicemailDomain
        Returns the domain of the default domain.
    #>
    [CmdletBinding()]
    param(
        [string]$Domain,
        [string]$Container = $script:DefaultContainer
    )

    if ($Domain) { return $Domain }

    # \$\$ survives sh so fs_cli receives the FS global, not an empty shell var
    $domRes = Invoke-FsContainerSh -Command 'fs_cli -x "eval \$\${domain_name}"' -Container $Container
    $candidate = $domRes.Output.Trim()
    if ($candidate -and $candidate -notmatch '^-ERR') { return $candidate }

    return $null
}

function Get-FsVoicemail {
    <#
    .SYNOPSIS
        Shows the voicemail box of an extension.
    .DESCRIPTION
        Returns one object per extension: UserId, DisplayName, VoicemailEnabled, NewMessages,
        SavedMessages, Mailbox and Container.
    .PARAMETER UserId
        Only this extension.
    .PARAMETER Domain
        FreeSWITCH domain of the mailbox (default: the domain of the PBX).
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Get-FsVoicemail -UserId 1001
        Shows whether voicemail is enabled for 1001 and how many messages it has.
    #>
    [CmdletBinding()]
    param(
        [string]$UserId,
        [string]$Domain,
        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"
    $users = Get-FsUser -UserId $UserId -Container $Container
    if (-not $users) {
        Write-Warning "No directory users matched '${UserId}'."
        return
    }

    $Domain = Resolve-FsVoicemailDomain -Domain $Domain -Container $Container
    if (-not $Domain) {
        Write-Error "Could not resolve the FreeSWITCH domain. Pass -Domain explicitly."
        return
    }

    foreach ($u in $users) {
        $stateRes = Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_vm_enabled/$($u.UserId)'" -Container $Container
        $state = $stateRes.Output.Trim()
        # default is enabled: only an explicit 'off' disables a box
        $enabled = if ($state -eq 'off') { $false } else { $true }

        $newRes = Invoke-FsContainerSh -Command "fs_cli -x 'vm_boxcount default/$($u.UserId)@$Domain|new'" -Container $Container
        $savedRes = Invoke-FsContainerSh -Command "fs_cli -x 'vm_boxcount default/$($u.UserId)@$Domain|saved'" -Container $Container
        $newCount = $newRes.Output.Trim()
        $savedCount = $savedRes.Output.Trim()
        $newCount = if ($newCount -match '^\d+$') { [int]$newCount } else { $null }
        $savedCount = if ($savedCount -match '^\d+$') { [int]$savedCount } else { $null }

        [PSCustomObject]@{
            UserId          = $u.UserId
            DisplayName     = $u.DisplayName
            VoicemailEnabled = $enabled
            NewMessages     = $newCount
            SavedMessages   = $savedCount
            Mailbox         = "$($u.UserId)@$Domain"
            Container       = $Container
        }
    }
}

function Set-FsVoicemailPassword {
    <#
    .SYNOPSIS
        Changes the voicemail PIN of an extension.
    .DESCRIPTION
        Replaces the vm-password parameter in the extension's directory file, verifies the new
        value and reloads the XML configuration (unless -NoReload).
    .PARAMETER UserId
        Extension number.
    .PARAMETER Pin
        New voicemail PIN (3-10 digits).
    .PARAMETER DirectoryPath
        Directory of the user XML files inside the container.
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .PARAMETER NoReload
        Do not run reloadxml after writing the file.
    .EXAMPLE
        Set-FsVoicemailPassword -UserId 1001 -Pin 2468
        Extension 1001 now uses 2468 to hear its messages.
    #>
    [CmdletBinding(SupportsShouldProcess)]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$UserId,

        [Parameter(Mandatory)]
        [ValidatePattern('^\d{3,10}$')]
        [string]$Pin,

        [string]$DirectoryPath = $script:DefaultDirectoryPath,
        [string]$Container = $script:DefaultContainer,
        [switch]$NoReload
    )

    $ErrorActionPreference = "Stop"

    $filePath = "$($DirectoryPath.TrimEnd('/'))/$UserId.xml"
    $existsCheck = Invoke-FsContainerSh -Command "test -f '$filePath'" -Container $Container
    if ($existsCheck.ExitCode -ne 0) {
        Write-Error "User file ${Container}:$filePath not found. Create the user first with Add-FsUser."
        return
    }

    if (-not $PSCmdlet.ShouldProcess("${Container}:$filePath", "Set voicemail password for extension $UserId")) {
        return
    }

    # sed -i cannot create temp files on the SELinux-labeled bind-mount; read-modify-write via stdin instead
    $readRes = Invoke-FsContainerSh -Command "cat '$filePath'" -Container $Container
    if ($readRes.ExitCode -ne 0) {
        Write-Error "Failed to read ${filePath}: $($readRes.Output)"
        return
    }

    $updatedXml = $readRes.Output -replace '<param name="vm-password" value="[^"]*"/>', "<param name=""vm-password"" value=""$Pin""/>"
    if ($updatedXml -notmatch "<param name=""vm-password"" value=""$Pin""/>") {
        Write-Error "Failed to update voicemail password for extension ${UserId}: vm-password param not found in file."
        return
    }

    $writeRes = Invoke-FsContainerSh -Command "cat > '$filePath'" -StdinContent $updatedXml -Container $Container
    if ($writeRes.ExitCode -ne 0) {
        Write-Error "Failed to write ${filePath}: $($writeRes.Output)"
        return
    }

    $verifyRes = Invoke-FsContainerSh -Command "grep -c '<param name=`"vm-password`" value=`"$Pin`"/>' '$filePath'" -Container $Container
    if ($verifyRes.Output.Trim() -ne '1') {
        Write-Error "Verification failed for extension ${UserId}: vm-password param not found after update."
        return
    }

    Write-Host "Voicemail password for extension $UserId set to $Pin (verified)." -ForegroundColor Green

    if (-not $NoReload) {
        Invoke-FsReloadXml -Container $Container
    }
}

function Get-FsVoicemailMessage {
    <#
    .SYNOPSIS
        Lists the voicemail messages of an extension.
    .DESCRIPTION
        Returns one object per message: UserId, Folder, IsRead, FromNumber, FromName, LengthSec,
        CreatedAt, Uuid and Path.  An empty mailbox returns nothing.
    .PARAMETER UserId
        Extension number.
    .PARAMETER OnlyNew
        Only messages that were not heard yet.
    .PARAMETER Domain
        FreeSWITCH domain of the mailbox (default: the domain of the PBX).
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Get-FsVoicemailMessage -UserId 1001 -OnlyNew | Format-Table FromNumber, CreatedAt, LengthSec
        Shows the new messages of extension 1001.
    #>
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$UserId,

        [switch]$OnlyNew,
        [string]$Domain,
        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"
    $Domain = Resolve-FsVoicemailDomain -Domain $Domain -Container $Container
    if (-not $Domain) {
        Write-Error "Could not resolve the FreeSWITCH domain. Pass -Domain explicitly."
        return
    }

    $res = Invoke-FsContainerSh -Command "fs_cli -x 'vm_list $UserId@$Domain/default xml'" -Container $Container
    if ($res.ExitCode -ne 0 -or $res.Output -match '^-ERR|!err!') {
        Write-Warning "No messages (or vm_list failed) for ${UserId}@$Domain : $($res.Output)"
        return
    }

    try {
        [xml]$vm = $res.Output
    } catch {
        Write-Error "Failed to parse vm_list XML for ${UserId}: $_"
        return
    }

    # Select the <message> elements explicitly: when the mailbox is empty the listing has no
    # <message> element, and property access like $vm.voicemail.message can then return $null or
    # (through the XML adapter) a sibling, which must not become a bogus blank row.
    $messages = @($vm.SelectNodes('/voicemail/message'))
    if ($messages.Count -eq 0) {
        Write-Host "Mailbox $UserId@$Domain is empty." -ForegroundColor Cyan
        return
    }

    foreach ($m in $messages) {
        $isRead = ($m.read_epoch -ne '0')
        if ($OnlyNew -and $isRead) { continue }

        [PSCustomObject]@{
            UserId      = $m.username
            Folder      = $m.folder
            IsRead      = $isRead
            FromNumber  = $m.'cid-number'
            FromName    = $m.'cid-name'
            LengthSec   = $m.'message-len'
            CreatedAt   = if ($m.created_epoch) {
                [DateTimeOffset]::FromUnixTimeSeconds([long]$m.created_epoch).LocalDateTime
            } else { $null }
            Uuid        = $m.uuid
            Path        = $m.path
        }
    }
}

function Remove-FsVoicemailMessage {
    <#
    .SYNOPSIS
        Deletes voicemail messages of an extension.
    .DESCRIPTION
        Removes one message (-MessageId) or all messages (-All) of the mailbox and verifies that
        the message is no longer listed.  Asks for confirmation (-Confirm).
    .PARAMETER UserId
        Extension number.
    .PARAMETER MessageId
        UUID of the message to remove (see Get-FsVoicemailMessage).
    .PARAMETER All
        Remove every message of the mailbox.
    .PARAMETER Domain
        FreeSWITCH domain of the mailbox (default: the domain of the PBX).
    .PARAMETER Container
        Name of the FreeSWITCH container (default: kntu_pbx_core).
    .EXAMPLE
        Get-FsVoicemailMessage -UserId 1001 -OnlyNew | ForEach-Object { Remove-FsVoicemailMessage -UserId 1001 -MessageId $_.Uuid -Confirm:$false }
        Deletes every new message of extension 1001.
    #>
    [CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$UserId,

        [ValidatePattern('^[0-9a-fA-F-]{36}$')]
        [string]$MessageId,

        [switch]$All,
        [string]$Domain,
        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"

    if (-not ($MessageId -xor $All)) {
        Write-Error "Specify either -MessageId <uuid> or -All."
        return
    }

    $Domain = Resolve-FsVoicemailDomain -Domain $Domain -Container $Container
    if (-not $Domain) {
        Write-Error "Could not resolve the FreeSWITCH domain. Pass -Domain explicitly."
        return
    }

    $targets = @()
    if ($All) {
        $listParams = @{
            UserId    = $UserId
            Domain    = $Domain
            Container = $Container
        }
        $targets = @(Get-FsVoicemailMessage @listParams | ForEach-Object { $_.Uuid })
        if ($targets.Count -eq 0) {
            Write-Host "Nothing to remove: mailbox $UserId@$Domain is empty." -ForegroundColor Cyan
            return
        }
    } else {
        $targets = @($MessageId)
    }

    foreach ($uuid in $targets) {
        if (-not $PSCmdlet.ShouldProcess("${Container}:mailbox($UserId@$Domain)", "Remove voicemail message $uuid")) {
            return
        }

        $res = Invoke-FsContainerSh -Command "fs_cli -x 'vm_delete $UserId@$Domain/default $uuid'" -Container $Container
        if ($res.ExitCode -ne 0 -or $res.Output -match '^-ERR') {
            Write-Error "Failed to remove message ${uuid}:`n$($res.Output)"
            return
        }

        # read back: the uuid must no longer appear in the mailbox listing
        $verify = Invoke-FsContainerSh -Command "fs_cli -x 'vm_list $UserId@$Domain/default xml'" -Container $Container
        if ($verify.Output -match $uuid) {
            Write-Error "Verification failed: message ${uuid} still listed after delete."
            return
        }

        Write-Host "Removed voicemail message $uuid from mailbox $UserId@$Domain (verified)." -ForegroundColor Yellow
    }
}

Export-ModuleMember -Function Add-FsUser, Remove-FsUser, Get-FsUser, Set-FsSequentialHunt, Get-FsSequentialHunt, Set-FsConferenceRoom, Remove-FsConferenceRoom, Get-FsConferenceRoom, Get-FsConference, Set-FsConference, Get-FsRegistration, Get-FsActiveCall, Enable-FsVoicemail, Disable-FsVoicemail, Get-FsVoicemail, Set-FsVoicemailPassword, Get-FsVoicemailMessage, Remove-FsVoicemailMessage
