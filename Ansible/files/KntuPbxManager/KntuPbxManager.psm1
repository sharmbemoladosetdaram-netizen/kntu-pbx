$script:DefaultContainer      = "kntu_pbx_core"
$script:DefaultDirectoryPath  = "/etc/freeswitch/directory/default"
$script:DefaultSequentialPath = "/etc/freeswitch/dialplan/default/01_sequential.xml"

function Invoke-FsContainerSh {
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
    [CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$UserId,
        [string]$DirectoryPath = $script:DefaultDirectoryPath,
        [string]$Container = $script:DefaultContainer,
        [switch]$NoReload
    )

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
    [CmdletBinding()]
    param(
        [string]$UserId,
        [string]$DirectoryPath = $script:DefaultDirectoryPath,
        [string]$Container = $script:DefaultContainer
    )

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
    [CmdletBinding(SupportsShouldProcess)]
    param(
        [string]$Name = "sequential_hunting_with_confirm",
        [ValidateRange(1, 300)]
        [int]$LegTimeout = 15,
        [string]$ConfirmFile = "tone_stream://%(200,0,800)",
        [string]$ContinueOnFail = "true",
        [string]$VoicemailRealm = "kaman_vm_enabled",
        [string]$LuaScriptPath = "`$`${conf_dir}/scripts/seq_contacts.lua",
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

    $actions = @(
        @{ app = "set";    data = "group_confirm_file=$ConfirmFile" }
        @{ app = "set";    data = "continue_on_fail=$ContinueOnFail" }
        @{ app = "set";    data = "hangup_after_bridge=true" }
        @{ app = "set";    data = "seq_contacts=`${lua($LuaScriptPath `${destination_number} `${domain_name})}" }
        @{ app = "bridge"; data = "{leg_timeout=$LegTimeout}`${seq_contacts}" }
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
    [CmdletBinding()]
    param(
        [string]$Path = $script:DefaultSequentialPath,
        [string]$Container = $script:DefaultContainer
    )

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

    [PSCustomObject]@{
        Name             = $xml.extension.name
        LegTimeout       = $timeout
        ConfirmFile      = & $getVal "group_confirm_file"
        ContinueOnFail   = & $getVal "continue_on_fail"
        VoicemailRealm   = $vmRealm
        VoicemailRouting = if ($hasVmRouting) { "Yes" } else { "No" }
        Path             = "${Container}:$Path"
    }
}

function Set-FsConferenceRoom {
    [CmdletBinding(SupportsShouldProcess)]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$RoomNumber,

        [Parameter(Mandatory)]
        [ValidatePattern('^\d{3,10}$')]
        [string]$Pin,

        [ValidateSet("inactive", "active")]
        [string]$InitialState = "inactive",

        [string]$Container = $script:DefaultContainer
    )

    $ErrorActionPreference = "Stop"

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

    $verifyRes = Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_conf_pins/$RoomNumber'" -Container $Container
    $storedPin = $verifyRes.Output.Trim()
    if ($storedPin -ne $Pin) {
        Write-Error "Verification failed for room ${RoomNumber}: stored pin is '$storedPin', expected '$Pin'. Is mod_db loaded in the container?"
        return
    }

    Write-Host "Conference room $RoomNumber configured (state=$InitialState, verified)." -ForegroundColor Green
}

function Remove-FsConferenceRoom {
    [CmdletBinding(SupportsShouldProcess, ConfirmImpact = 'High')]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$RoomNumber,

        [string]$Container = $script:DefaultContainer
    )

    if (-not $PSCmdlet.ShouldProcess("${Container}:db(kaman_conf_pins/$RoomNumber)", "Remove conference room $RoomNumber")) {
        return
    }

    Invoke-FsContainerSh -Command "fs_cli -x 'db delete/kaman_conf_pins/$RoomNumber'" -Container $Container | Out-Null
    Invoke-FsContainerSh -Command "fs_cli -x 'db delete/kaman_conf_active/$RoomNumber'" -Container $Container | Out-Null

    $verifyRes = Invoke-FsContainerSh -Command "fs_cli -x 'db select/kaman_conf_pins/$RoomNumber'" -Container $Container
    if ($verifyRes.Output.Trim() -ne '') {
        Write-Error "Failed to remove conference room ${RoomNumber}: pin still present after delete.`n$($verifyRes.Output)"
        return
    }

    Write-Host "Removed conference room $RoomNumber from the conference registry." -ForegroundColor Yellow
}

function Get-FsConferenceRoom {
    [CmdletBinding()]
    param(
        [string]$RoomNumber,
        [string]$Container = $script:DefaultContainer
    )

    $listRes = Invoke-FsContainerSh -Command "fs_cli -x 'db list/kaman_conf_pins'" -Container $Container
    if ($listRes.ExitCode -ne 0 -or $listRes.Output -match '^-ERR|^!err!') {
        Write-Warning "Could not read conference db from ${Container}: $($listRes.Output)"
        return
    }

    $confListRes = Invoke-FsContainerSh -Command "fs_cli -x 'conference list'" -Container $Container
    $confRaw     = $confListRes.Output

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

        $isLive = if ($confRaw -match [regex]::Escape($num)) { "Yes" } else { "No" }

        [PSCustomObject]@{
            RoomNumber = $num
            Pin        = $pin
            State      = $state
            LiveRoom   = $isLive
        }
    }
}

function Enable-FsVoicemail {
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
    [CmdletBinding()]
    param(
        [string]$UserId,
        [string]$Domain,
        [string]$Container = $script:DefaultContainer
    )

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
    [CmdletBinding()]
    param(
        [Parameter(Mandatory)]
        [ValidatePattern('^\d+$')]
        [string]$UserId,

        [switch]$OnlyNew,
        [string]$Domain,
        [string]$Container = $script:DefaultContainer
    )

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

    $messages = @($vm.voicemail.message)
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

Export-ModuleMember -Function Add-FsUser, Remove-FsUser, Get-FsUser, Set-FsSequentialHunt, Get-FsSequentialHunt, Set-FsConferenceRoom, Remove-FsConferenceRoom, Get-FsConferenceRoom, Enable-FsVoicemail, Disable-FsVoicemail, Get-FsVoicemail, Set-FsVoicemailPassword, Get-FsVoicemailMessage, Remove-FsVoicemailMessage