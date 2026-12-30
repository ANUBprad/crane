[CmdletBinding()]
param(
    [string]$ReleaseRoot = (Join-Path (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..')).Path 'build\release'),
    [string]$WorkspaceReleaseVersion = '0.1.2',
    [switch]$MinimalEnvironment
)

# Isolated Windows acceptance harness. It temporarily changes the process
# LOCALAPPDATA and, for the final PATH check, the real user PATH; the original
# PATH is restored in a finally block. Do not run on a machine with unsaved PATH edits.

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$suffix = [guid]::NewGuid().ToString('N').Substring(0, 8)
$system32 = Join-Path $env:WINDIR 'System32'
$testRoot = Join-Path $env:TEMP "crane-acceptance-$suffix"
$logPath = Join-Path $testRoot 'acceptance.log'
New-Item -ItemType Directory -Path $testRoot -Force | Out-Null

function Write-Result([string]$message) {
    Write-Host $message
    Add-Content -LiteralPath $logPath -Value $message
}

function Assert-Step([bool]$condition, [string]$message) {
    if (-not $condition) {
        Write-Result "FAIL: $message"
        throw "Acceptance failure: $message"
    }
    Write-Result "PASS: $message"
}

function Invoke-Native([string]$file, [string[]]$arguments) {
    $output = & $file @arguments 2>&1
    $code = $LASTEXITCODE
    if ($code -ne 0) {
        throw "$file $($arguments -join ' ') failed with exit ${code}: $($output -join [Environment]::NewLine)"
    }
    return [pscustomobject]@{ Output = ($output -join [Environment]::NewLine); Code = $code }
}

function Wait-ForSupervisorStatus([string]$crane, [int]$attempts = 60) {
    for ($attempt = 0; $attempt -lt $attempts; $attempt++) {
        try {
            $result = Invoke-Native $crane @('status')
            if ($result.Output -match 'Supervisor: yes') { return $result.Output }
        }
        catch { }
        Start-Sleep -Milliseconds 500
    }
    return ''
}

function Get-InstalledSupervisorProcesses([string]$root) {
    $versionsPrefix = Join-Path $root 'versions\'
    return @(Get-CimInstance -ClassName Win32_Process -Filter "Name = 'agent.exe'" | Where-Object {
        $_.ExecutablePath -and
        $_.ExecutablePath.StartsWith($versionsPrefix, [StringComparison]::OrdinalIgnoreCase) -and
        $_.CommandLine -match '(?i)(?:^|\s)serve(?:\s|$)'
    })
}

$originalConsoleOutputEncoding = [Console]::OutputEncoding
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)

try {
    $originalProcessPath = $env:Path
    $processPathBaseline = $env:Path
    if ($MinimalEnvironment) {
        $minimalParts = @(
            $system32,
            $env:WINDIR,
            (Join-Path $system32 'Wbem'),
            (Join-Path $system32 'WindowsPowerShell\v1.0')
        ) | Where-Object { -not [string]::IsNullOrWhiteSpace($_) -and (Test-Path -LiteralPath $_) }
        $env:Path = ($minimalParts -join ';')
        $processPathBaseline = $env:Path
        foreach ($tool in @('go', 'python', 'node', 'npm')) {
            $found = Get-Command $tool -ErrorAction SilentlyContinue
            Assert-Step ($null -eq $found) "Minimal environment does not expose $tool on PATH"
        }
        Write-Result 'Minimal-environment mode: packaged acceptance is running without go/python/node/npm on PATH'
    }

    $release010 = Join-Path $ReleaseRoot '0.1.0'
    $release011 = Join-Path $ReleaseRoot '0.1.1'
    Assert-Step (Test-Path -LiteralPath (Join-Path $release010 'release-manifest.json')) 'Release 0.1.0 manifest exists'
    Assert-Step (Test-Path -LiteralPath (Join-Path $release011 'release-manifest.json')) 'Release 0.1.1 manifest exists'

    $fakeLocal = Join-Path $testRoot 'AppData\Local'
    New-Item -ItemType Directory -Path $fakeLocal -Force | Out-Null
    $env:LOCALAPPDATA = $fakeLocal
    $env:CRANE_SKIP_PATH_UPDATE = '1'
    $env:CRANE_RELEASE_SOURCE = $release010
    $installRoot = Join-Path $fakeLocal 'Programs\CRANE'
    $agentCmd = Join-Path $installRoot 'bin\agent.cmd'
    $craneCmd = Join-Path $installRoot 'bin\crane.cmd'
    $dataRoot = Join-Path $fakeLocal 'CRANE'

    Write-Result "Test root: $testRoot"
    Write-Result "Fake LOCALAPPDATA: $fakeLocal"

    & (Join-Path $release010 'install.ps1') -Action Install -ReleaseSource $release010 -InstallRoot $installRoot
    Assert-Step (Test-Path -LiteralPath $agentCmd) 'Fresh install created bin\\agent.cmd'
    Assert-Step ((Get-Content -LiteralPath (Join-Path $installRoot 'current.txt')).Trim() -eq '0.1.0') 'Fresh install active version is 0.1.0'
    foreach ($name in @('config', 'data', 'auth', 'logs', 'mcp', 'tmp', 'cache')) {
        Assert-Step (Test-Path -LiteralPath (Join-Path $dataRoot $name) -PathType Container) "Install created data directory $name"
    }

    $versionResult = Invoke-Native $agentCmd @('--version')
    Assert-Step ($versionResult.Output -match '0\.1\.0') 'Installed agent reports version 0.1.0'
    Assert-Step (Test-Path -LiteralPath $craneCmd) 'Fresh install created bin\\crane.cmd'
    $craneVersion = Invoke-Native $craneCmd @('version')
    Assert-Step ($craneVersion.Output -match '0\.1\.0') 'crane version reports the installed release'

    $init = Invoke-Native $craneCmd @('init')
    Assert-Step ($init.Output -match 'CRANE first-run setup') 'crane init completed first-run setup'
    Assert-Step (Test-Path -LiteralPath (Join-Path $dataRoot 'config\config.json')) 'crane init created user configuration'
    Assert-Step (Test-Path -LiteralPath (Join-Path $dataRoot 'config\config.template.json')) 'crane init created a configuration template'

    $doctor = Invoke-Native $agentCmd @('doctor')
    foreach ($line in @('Active release: yes', 'Python runtime available: yes', 'SQLite available: yes', 'MCP modules available: yes', 'Installed release: 0.1.0')) {
        Assert-Step ($doctor.Output -match [regex]::Escape($line)) "Doctor reports $line"
    }
    Assert-Step ($doctor.Output -match 'Overall: (ok|degraded)') 'Doctor returns a real overall status'

    $run = Invoke-Native $agentCmd @('run', 'isolated acceptance task')
    Assert-Step ($run.Output -match 'task\s+(task-[^\s]+)\s+queued') 'agent run returned a durable task ID'
    $taskId = $Matches[1]

    $statusOutput = ''
    for ($attempt = 0; $attempt -lt 60; $attempt++) {
        try {
            $status = Invoke-Native $agentCmd @('status', $taskId)
            $statusOutput = $status.Output
            if ($statusOutput -match 'Status: succeeded') { break }
        }
        catch { }
        Start-Sleep -Milliseconds 500
    }
    Assert-Step ($statusOutput -match 'Status: succeeded') 'Task reached succeeded status from a new CLI process'
    $result = Invoke-Native $agentCmd @('result', $taskId)
    Assert-Step ($result.Output -match 'execution_mode') 'agent result returned the persisted real result'

    $doctorLive = Invoke-Native $agentCmd @('doctor')
    Assert-Step ($doctorLive.Output -match 'MCP supervisor reachable: yes') 'Doctor reports live MCP controller after task execution'

    $supervisorStatus = Wait-ForSupervisorStatus $craneCmd
    Assert-Step ($supervisorStatus -match 'Supervisor: yes') 'crane status reports a live supervisor'
    $supervisorProcessesBefore = @(Get-InstalledSupervisorProcesses $installRoot)
    Assert-Step ($supervisorProcessesBefore.Count -eq 1) 'Exactly one installed supervisor process is running before idempotent start'
    $idempotentStart = Invoke-Native $craneCmd @('start')
    Assert-Step ($idempotentStart.Output -match '(?i)supervisor is already running') 'crane start reports an already-running supervisor'
    $supervisorProcessesAfter = @(Get-InstalledSupervisorProcesses $installRoot)
    Assert-Step (
        $supervisorProcessesAfter.Count -eq 1 -and
        $supervisorProcessesAfter[0].ProcessId -eq $supervisorProcessesBefore[0].ProcessId
    ) 'Idempotent crane start keeps the same single supervisor process'
    $tasksList = Invoke-Native $craneCmd @('tasks', 'list')
    Assert-Step ($tasksList.Output -match [regex]::Escape($taskId)) 'crane tasks list shows the persisted task'
    $tasksShow = Invoke-Native $craneCmd @('tasks', 'show', $taskId)
    Assert-Step ($tasksShow.Output -match 'Status: succeeded') 'crane tasks show reads the persisted task'
    $mcpList = Invoke-Native $craneCmd @('mcp', 'list')
    Assert-Step ($mcpList.Output -match 'transport=|No MCP servers registered') 'crane mcp list returns a real server summary'
    $modelsOutput = (& $craneCmd @('models') 2>&1) -join [Environment]::NewLine
    Assert-Step ($modelsOutput -match 'Provider:|Ollama reachable:') 'crane models reports real Ollama discovery state'

    $stop = Invoke-Native $craneCmd @('stop')
    Assert-Step ($stop.Output -match 'supervisor stopped') 'crane stop shut down the supervisor gracefully'
    $stoppedOutput = (& $craneCmd @('status') 2>&1) -join [Environment]::NewLine
    Assert-Step ($LASTEXITCODE -ne 0 -and $stoppedOutput -match 'not running') 'crane status reports a stopped supervisor'
    $restart = Invoke-Native $craneCmd @('start')
    Assert-Step ($restart.Output -match 'supervisor started') 'crane start restarted the supervisor'
    $restartedStatus = Wait-ForSupervisorStatus $craneCmd
    Assert-Step ($restartedStatus -match 'Supervisor: yes') 'crane status confirms the restarted supervisor'

    $sentinel = Join-Path $dataRoot 'data\acceptance-sentinel.txt'
    Set-Content -LiteralPath $sentinel -Value 'preserve-me'
    $tokenPath = Join-Path $dataRoot 'auth\token.json'
    Assert-Step (Test-Path -LiteralPath $tokenPath) 'Supervisor created the local API token state'

    $update = Invoke-Native $agentCmd @('update', '-source', $release011, '-version', '0.1.1')
    Assert-Step ($update.Output -match 'Updated CRANE to 0\.1\.1') 'agent update completed'
    Assert-Step ((Get-Content -LiteralPath (Join-Path $installRoot 'current.txt')).Trim() -eq '0.1.1') 'Update switched the active version to 0.1.1'
    Assert-Step ((Get-Content -LiteralPath (Join-Path $installRoot 'previous.txt')).Trim() -eq '0.1.0') 'Update recorded 0.1.0 for rollback'
    Assert-Step (Test-Path -LiteralPath (Join-Path $installRoot 'versions\0.1.0\agent.exe')) 'Update kept the previous binaries'
    Assert-Step ((Get-Content -LiteralPath $sentinel) -eq 'preserve-me') 'Update preserved user data'
    Assert-Step (Test-Path -LiteralPath $tokenPath) 'Update preserved local API credential state'

    $updatedVersion = Invoke-Native $agentCmd @('--version')
    Assert-Step ($updatedVersion.Output -match '0\.1\.1') 'Installed agent reports version 0.1.1 after update'
    $craneUpdatedVersion = Invoke-Native $craneCmd @('version')
    Assert-Step ($craneUpdatedVersion.Output -match '0\.1\.1') 'crane launcher follows the active version after update'
    $updatedStatus = Invoke-Native $agentCmd @('status', $taskId)
    Assert-Step ($updatedStatus.Output -match 'Status: succeeded') 'Task history survived the update'

    & (Join-Path $installRoot 'bin\install.ps1') -Action Rollback
    Assert-Step ((Get-Content -LiteralPath (Join-Path $installRoot 'current.txt')).Trim() -eq '0.1.0') 'Rollback restored active version 0.1.0'
    Assert-Step ((Get-Content -LiteralPath (Join-Path $installRoot 'previous.txt')).Trim() -eq '0.1.1') 'Rollback retained 0.1.1 for forward recovery'
    Assert-Step ((Get-Content -LiteralPath $sentinel) -eq 'preserve-me') 'Rollback preserved user data'
    $rolledBackVersion = Invoke-Native $agentCmd @('--version')
    Assert-Step ($rolledBackVersion.Output -match '0\.1\.0') 'Installed agent reports version 0.1.0 after rollback'
    $craneRolledBackVersion = Invoke-Native $craneCmd @('version')
    Assert-Step ($craneRolledBackVersion.Output -match '0\.1\.0') 'crane launcher follows the active version after rollback'
    $rolledBackStatus = Invoke-Native $agentCmd @('status', $taskId)
    Assert-Step ($rolledBackStatus.Output -match 'Status: succeeded') 'Task history survived rollback'

    $uninstall = Invoke-Native $agentCmd @('uninstall')
    Assert-Step ($uninstall.Output -match 'uninstall started') 'agent uninstall started a detached lifecycle process'
    for ($attempt = 0; $attempt -lt 360 -and (Test-Path -LiteralPath $installRoot); $attempt++) {
        Start-Sleep -Milliseconds 250
    }
    Assert-Step (-not (Test-Path -LiteralPath $installRoot)) 'Uninstall removed installed binaries'
    Assert-Step ((Get-Content -LiteralPath $sentinel) -eq 'preserve-me') 'Uninstall preserved user data by default'

    & (Join-Path $release010 'install.ps1') -Action Install -ReleaseSource $release010 -InstallRoot $installRoot
    $agentCmd = Join-Path $installRoot 'bin\agent.cmd'
    $removeData = Invoke-Native $agentCmd @('uninstall', '--remove-data', '--confirm', 'REMOVE-CRANE-DATA')
    Assert-Step ($removeData.Output -match 'uninstall started') 'agent uninstall accepted explicit confirmed data removal'
    for ($attempt = 0; $attempt -lt 360; $attempt++) {
        if (-not (Test-Path -LiteralPath $installRoot) -and -not (Test-Path -LiteralPath $sentinel)) { break }
        Start-Sleep -Milliseconds 250
    }
    Assert-Step (-not (Test-Path -LiteralPath $installRoot)) 'Confirmed uninstall removed installed binaries'
    Assert-Step (-not (Test-Path -LiteralPath $sentinel)) 'Confirmed uninstall removed CRANE-managed data'

    $tamperedRelease = Join-Path $testRoot 'tampered-release'
    Copy-Item -LiteralPath $release010 -Destination $tamperedRelease -Recurse -Force
    $manifestPath = Join-Path $tamperedRelease 'release-manifest.json'
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    $manifest.signature.scheme = 'x509'
    $manifest | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $manifestPath
    $tamperedFailed = $false
    try {
        & (Join-Path $tamperedRelease 'install.ps1') -Action Install -ReleaseSource $tamperedRelease -InstallRoot (Join-Path $testRoot 'Programs\Tampered') 2>&1 | Out-Null
    }
    catch { $tamperedFailed = $true }
    Assert-Step $tamperedFailed 'Installer rejected unsupported signature metadata'

    $hashTampered = Join-Path $testRoot 'hash-tampered-release'
    Copy-Item -LiteralPath $release010 -Destination $hashTampered -Recurse -Force
    $payload = Get-ChildItem -LiteralPath $hashTampered -Filter 'crane-windows-x64-*.zip' -File | Select-Object -First 1
    $bytes = [IO.File]::ReadAllBytes($payload.FullName)
    $bytes[0] = $bytes[0] -bxor 0xFF
    [IO.File]::WriteAllBytes($payload.FullName, $bytes)
    $hashFailed = $false
    try {
        & (Join-Path $hashTampered 'install.ps1') -Action Install -ReleaseSource $hashTampered -InstallRoot (Join-Path $testRoot 'Programs\HashTampered') 2>&1 | Out-Null
    }
    catch { $hashFailed = $true }
    Assert-Step $hashFailed 'Installer rejected a tampered payload checksum'

    $release012 = Join-Path $ReleaseRoot '0.1.2'
    Assert-Step (Test-Path -LiteralPath (Join-Path $release012 'release-manifest.json')) 'Release 0.1.2 manifest exists'
    $releaseWorkspace = Join-Path $ReleaseRoot $WorkspaceReleaseVersion
    Assert-Step (Test-Path -LiteralPath (Join-Path $releaseWorkspace 'release-manifest.json')) "Workspace release $WorkspaceReleaseVersion manifest exists"
    $workspaceManifest = Get-Content -LiteralPath (Join-Path $releaseWorkspace 'release-manifest.json') -Raw | ConvertFrom-Json
    Assert-Step ($workspaceManifest.version -eq $WorkspaceReleaseVersion) 'Workspace release manifest version matches the requested version'
    foreach ($versionRoot in @($release010, $release011, $release012)) {
        $sbomPath = Join-Path $versionRoot 'sbom.cdx.json'
        Assert-Step (Test-Path -LiteralPath $sbomPath) "Release $([IO.Path]::GetFileName($versionRoot)) includes a CycloneDX SBOM"
        $sbom = Get-Content -LiteralPath $sbomPath -Raw | ConvertFrom-Json
        Assert-Step ($sbom.bomFormat -eq 'CycloneDX' -and $sbom.specVersion -eq '1.5' -and @($sbom.components).Count -gt 0) 'SBOM contains a populated CycloneDX 1.5 component inventory'
        $manifest = Get-Content -LiteralPath (Join-Path $versionRoot 'release-manifest.json') -Raw | ConvertFrom-Json
        $entry = @($manifest.artifacts | Where-Object { $_.name -eq 'sbom.cdx.json' })
        Assert-Step ($entry.Count -eq 1 -and $entry[0].sha256 -eq (Get-FileHash -LiteralPath $sbomPath -Algorithm SHA256).Hash.ToLowerInvariant()) 'Release manifest authenticates the SBOM checksum'
        $sums = Get-Content -LiteralPath (Join-Path $versionRoot 'SHA256SUMS.txt') -Raw
        Assert-Step ($sums -match [regex]::Escape($entry[0].sha256 + '  sbom.cdx.json')) 'SHA256SUMS includes the SBOM'
    }

    $unsupportedRelease = Join-Path $testRoot 'unsupported-release'
    Copy-Item -LiteralPath $release010 -Destination $unsupportedRelease -Recurse -Force
    $manifestPath = Join-Path $unsupportedRelease 'release-manifest.json'
    $manifest = Get-Content -LiteralPath $manifestPath -Raw | ConvertFrom-Json
    $manifest.os = 'linux'
    $manifest.arch = 'arm64'
    $manifest | ConvertTo-Json -Depth 12 | Set-Content -LiteralPath $manifestPath
    $unsupportedFailed = $false
    try {
        & (Join-Path $unsupportedRelease 'install.ps1') -Action Install -ReleaseSource $unsupportedRelease -InstallRoot (Join-Path $testRoot 'Programs\Unsupported') 2>&1 | Out-Null
    }
    catch { $unsupportedFailed = $true }
    Assert-Step $unsupportedFailed 'Installer rejected unsupported OS/architecture metadata'

    $savedAllowRemote = $env:CRANE_ALLOW_REMOTE_RELEASE_SOURCE
    $remoteBlocked = $false
    try {
        Remove-Item Env:\CRANE_ALLOW_REMOTE_RELEASE_SOURCE -ErrorAction SilentlyContinue
        & (Join-Path $release010 'install.ps1') -Action Install -ReleaseSource 'https://example.invalid/crane' -InstallRoot (Join-Path $testRoot 'Programs\RemoteBlocked') 2>&1 | Out-Null
    }
    catch { $remoteBlocked = $true }
    finally {
        if ($null -eq $savedAllowRemote) { Remove-Item Env:\CRANE_ALLOW_REMOTE_RELEASE_SOURCE -ErrorAction SilentlyContinue }
        else { $env:CRANE_ALLOW_REMOTE_RELEASE_SOURCE = $savedAllowRemote }
    }
    Assert-Step $remoteBlocked 'Installer requires explicit opt-in for remote release sources'

    $savedLocal = $env:LOCALAPPDATA
    $rollbackDataLocal = Join-Path $testRoot 'rollback-local'
    $rollbackLocal = Join-Path $rollbackDataLocal 'Local'
    New-Item -ItemType Directory -Path $rollbackLocal -Force | Out-Null
    $env:LOCALAPPDATA = $rollbackLocal
    $rollbackRoot = Join-Path $rollbackLocal 'Programs\CRANE'
    try {
        & (Join-Path $release011 'install.ps1') -Action Install -ReleaseSource $release011 -InstallRoot $rollbackRoot
        $rollbackAgent = Join-Path $rollbackRoot 'bin\agent.cmd'
        $badDb = Join-Path $rollbackLocal 'CRANE\data\crane.db'
        if (Test-Path -LiteralPath $badDb) { Remove-Item -LiteralPath $badDb -Recurse -Force }
        New-Item -ItemType Directory -Path $badDb -Force | Out-Null
        $updateFailed = $false
        try {
            Invoke-Native $rollbackAgent @('update', '-source', $release012, '-version', '0.1.2') | Out-Null
        }
        catch { $updateFailed = $true }
        Assert-Step $updateFailed 'Update with an unhealthy target failed closed'
        Assert-Step ((Get-Content -LiteralPath (Join-Path $rollbackRoot 'current.txt')).Trim() -eq '0.1.1') 'Failed update restored the previous active version'
        Assert-Step (-not (Test-Path -LiteralPath (Join-Path $rollbackRoot 'previous.txt'))) 'Failed update cleared the temporary rollback pointer'
        Assert-Step (Test-Path -LiteralPath (Join-Path $rollbackRoot 'versions\0.1.1\agent.exe')) 'Failed update kept the previous binaries'
    }
    finally { $env:LOCALAPPDATA = $savedLocal }

    $originalUserPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    $pathProcessBeforePathTest = $env:Path
    $pathTestRoot = Join-Path $testRoot 'Programs\PathTest'
    $pathEntry = Join-Path $pathTestRoot 'bin'
    try {
        Remove-Item Env:\CRANE_SKIP_PATH_UPDATE -ErrorAction SilentlyContinue
        [Environment]::SetEnvironmentVariable('Path', $system32, 'User')
        $env:Path = $system32
        & (Join-Path $release010 'install.ps1') -Action Install -ReleaseSource $release010 -InstallRoot $pathTestRoot
        $pathAfterInstall = [Environment]::GetEnvironmentVariable('Path', 'User')
        $pathAfterInstallRegistry = (Get-ItemProperty -Path 'HKCU:\Environment' -Name Path -ErrorAction SilentlyContinue).Path
        $pathAfterInstallEffective = @($pathAfterInstall, $pathAfterInstallRegistry | Where-Object { $_ }) -join ';'
        $expectedNorm = [IO.Path]::GetFullPath($pathEntry).TrimEnd('\').ToLowerInvariant()
        $pathPartsNorm = @($pathAfterInstallEffective -split ';' | ForEach-Object { $_.Trim() } | Where-Object { $_ -ne '' } | ForEach-Object { try { [IO.Path]::GetFullPath($_).TrimEnd('\').ToLowerInvariant() } catch { $_.ToLowerInvariant() } })
        $pathHasEntry = $pathPartsNorm -contains $expectedNorm
        if (-not $pathHasEntry) {
            Write-Result "DIAG: expected entry=$pathEntry"
            Write-Result "DIAG: expected normalized=$expectedNorm"
            Write-Result "DIAG: GetEnvironmentVariable(User)=$pathAfterInstall"
            Write-Result "DIAG: HKCU:\Environment\Path=$pathAfterInstallRegistry"
        }
        Assert-Step $pathHasEntry 'Installer added the CRANE bin directory to the user PATH'
        & (Join-Path $release010 'uninstall.ps1') -InstallRoot $pathTestRoot
        $pathAfterUninstall = [Environment]::GetEnvironmentVariable('Path', 'User')
        $pathAfterUninstallRegistry = (Get-ItemProperty -Path 'HKCU:\Environment' -Name Path -ErrorAction SilentlyContinue).Path
        $pathAfterUninstallEffective = if ($pathAfterUninstall -ceq $system32) { $pathAfterUninstall } else { $pathAfterUninstallRegistry }
        if ($pathAfterUninstallEffective -cne $system32) {
            Write-Result "DIAG: GetEnvironmentVariable(User)=$pathAfterUninstall"
            Write-Result "DIAG: HKCU:\Environment\Path=$pathAfterUninstallRegistry"
        }
        Assert-Step ($pathAfterUninstallEffective -ceq $system32) 'Uninstall restored the user PATH exactly'
        Assert-Step (-not (Test-Path -LiteralPath $pathTestRoot)) 'PATH test uninstall removed installed binaries'
    }
    finally {
        [Environment]::SetEnvironmentVariable('Path', $originalUserPath, 'User')
        $env:Path = $pathProcessBeforePathTest
        $env:CRANE_SKIP_PATH_UPDATE = '1'
    }

    # Workspace acceptance uses a separate installed release in a fresh isolated
    # LOCALAPPDATA so it cannot disturb the update/rollback assertions above.
    $workspaceSavedLocal = $env:LOCALAPPDATA
    $workspaceLocal = Join-Path $testRoot 'workspace-local'
    New-Item -ItemType Directory -Path $workspaceLocal -Force | Out-Null
    $env:LOCALAPPDATA = $workspaceLocal
    $env:CRANE_SKIP_PATH_UPDATE = '1'
    try {
        $workspaceInstallRoot = Join-Path $workspaceLocal 'Programs\CRANE'
        & (Join-Path $releaseWorkspace 'install.ps1') -Action Install -ReleaseSource $releaseWorkspace -InstallRoot $workspaceInstallRoot
        $workspaceCrane = Join-Path $workspaceInstallRoot 'bin\crane.cmd'
        $workspaceInit = Invoke-Native $workspaceCrane @('init')
        Assert-Step ($workspaceInit.Output -match 'CRANE first-run setup') 'Workspace release completed first-run setup'

        $unicodeName = "Project $([char]0x00DC)nicode"
        $workspaceProject = Join-Path $testRoot $unicodeName
        New-Item -ItemType Directory -Path $workspaceProject -Force | Out-Null
        $workspaceExpected = (Resolve-Path -LiteralPath $workspaceProject).Path
        $explicitProject = Join-Path $testRoot 'Explicit Workspace'
        New-Item -ItemType Directory -Path $explicitProject -Force | Out-Null
        $explicitExpected = (Resolve-Path -LiteralPath $explicitProject).Path

        Push-Location -LiteralPath $workspaceProject
        try {
            $workspaceJson = Invoke-Native $workspaceCrane @('workspace', '--output', 'json')
            $workspaceReport = $workspaceJson.Output | ConvertFrom-Json
            $reportedCurrentDirectory = [string]$workspaceReport.current_directory
            $reportedWorkspace = [string]$workspaceReport.workspace
            Write-Result "DIAG: PowerShell expected workspace=$workspaceExpected"
            Write-Result "DIAG: CRANE current_directory=$reportedCurrentDirectory"
            Write-Result "DIAG: CRANE workspace=$reportedWorkspace"
            $workspaceExpected = $reportedCurrentDirectory
            Assert-Step (
                (Test-Path -LiteralPath $reportedCurrentDirectory -PathType Container) -and
                ((Split-Path -Leaf $reportedCurrentDirectory) -ceq $unicodeName) -and
                ($reportedWorkspace -ieq $reportedCurrentDirectory)
            ) 'crane workspace defaults to the current directory with spaces and Unicode'
            Assert-Step ($workspaceReport.source -eq 'current directory') 'crane workspace reports the current directory as its source'

            $doctorJson = Invoke-Native $workspaceCrane @('doctor', '--output', 'json')
            $doctorReport = $doctorJson.Output | ConvertFrom-Json
            Assert-Step ($doctorReport.workspace.valid -eq $true) 'crane doctor --output json reports a valid workspace'
            Assert-Step ($doctorReport.workspace.resolved -ieq $workspaceExpected) 'crane doctor reports the canonical current-directory workspace'

            $runJson = Invoke-Native $workspaceCrane @('run', 'Report the project name only', '--output', 'json')
            $runTask = $null
            foreach ($line in ($runJson.Output -split "`r?`n")) {
                if ($line -match '"type":"task"') { $runTask = $line | ConvertFrom-Json; break }
            }
            Assert-Step ($null -ne $runTask -and $runTask.workspace -ieq $workspaceExpected) 'crane run binds the task to the current directory'
            $workspaceTaskId = $runTask.task_id
            $workspaceStatus = $null
            for ($attempt = 0; $attempt -lt 60; $attempt++) {
                try {
                    $statusJson = Invoke-Native $workspaceCrane @('status', $workspaceTaskId, '--output', 'json')
                    $workspaceStatus = $statusJson.Output | ConvertFrom-Json
                    if ($workspaceStatus.status -in @('succeeded', 'failed', 'cancelled')) { break }
                }
                catch { }
                Start-Sleep -Milliseconds 500
            }
            Assert-Step ($null -ne $workspaceStatus -and $workspaceStatus.status -eq 'succeeded') 'The workspace-bound task completed from a separate CLI process'
            Assert-Step ($workspaceStatus.workspace -ieq $workspaceExpected) 'crane status reads the durable workspace from SQLite'

            $workspaceStop = Invoke-Native $workspaceCrane @('stop')
            Assert-Step ($workspaceStop.Output -match 'supervisor stopped') 'Workspace supervisor stopped cleanly'
            $workspaceStart = Invoke-Native $workspaceCrane @('start')
            Assert-Step ($workspaceStart.Output -match 'supervisor started') 'Workspace supervisor restarted'
            $restartedJson = Invoke-Native $workspaceCrane @('status', $workspaceTaskId, '--output', 'json')
            $restartedStatus = $restartedJson.Output | ConvertFrom-Json
            Assert-Step ($restartedStatus.workspace -ieq $workspaceExpected) 'Task workspace survives supervisor restart'
        }
        finally {
            Pop-Location
        }

        $explicitJson = Invoke-Native $workspaceCrane @('workspace', $explicitProject, '--output', 'json')
        $explicitReport = $explicitJson.Output | ConvertFrom-Json
        $reportedExplicitWorkspace = [string]$explicitReport.workspace
        $explicitCurrentDirectory = [string]$explicitReport.current_directory
        Write-Result "DIAG: PowerShell explicit workspace=$explicitExpected"
        Write-Result "DIAG: CRANE explicit workspace=$reportedExplicitWorkspace"
        Write-Result "DIAG: CRANE current directory=$explicitCurrentDirectory"
        $explicitExpected = $reportedExplicitWorkspace
        Assert-Step (
            (Test-Path -LiteralPath $reportedExplicitWorkspace -PathType Container) -and
            ((Split-Path -Leaf $reportedExplicitWorkspace) -ceq 'Explicit Workspace') -and
            ($reportedExplicitWorkspace -ine $explicitCurrentDirectory)
        ) 'crane workspace validates an explicit path from an unrelated directory'
        Assert-Step ($explicitReport.source -eq 'argument') 'crane workspace reports the argument as its source'

        $createdExplicit = Invoke-Native $workspaceCrane @('task', 'create', '--id', 'isolated-workspace-b', '--input', 'inspect explicit project', '--workspace', $explicitProject)
        Assert-Step ($createdExplicit.Output -match [regex]::Escape("workspace: $explicitExpected")) 'task create stores an explicit workspace from an unrelated directory'
        $isolationJson = Invoke-Native $workspaceCrane @('status', 'isolated-workspace-b', '--output', 'json')
        $isolationStatus = $isolationJson.Output | ConvertFrom-Json
        Assert-Step ($isolationStatus.workspace -ieq $explicitExpected) 'Separate tasks retain separate durable workspaces'
        Assert-Step ($isolationStatus.workspace -ine $workspaceExpected) 'Workspace isolation prevented cross-project task binding'

        $invalidRejected = $false
        try {
            Invoke-Native $workspaceCrane @('task', 'create', '--id', 'invalid-workspace-root', '--input', 'unsafe', '--workspace', [IO.Path]::GetPathRoot($explicitExpected)) | Out-Null
        }
        catch { $invalidRejected = $true }
        Assert-Step $invalidRejected 'Filesystem-root workspace was rejected'
    }
    finally {
        $env:LOCALAPPDATA = $workspaceSavedLocal
        $env:CRANE_SKIP_PATH_UPDATE = '1'
    }

    if ($MinimalEnvironment) {
        foreach ($tool in @('go', 'python', 'node', 'npm')) {
            $found = Get-Command $tool -ErrorAction SilentlyContinue
            Assert-Step ($null -eq $found) "Packaged lifecycle completed without $tool on PATH"
        }
    }

    Write-Result 'ACCEPTANCE RESULT: ALL ISOLATED CHECKS PASSED'
    Write-Result "Evidence log: $logPath"
    $script:acceptanceExitCode = 0
}
catch {
    Write-Result "ACCEPTANCE RESULT: FAILED"
    Write-Result $_.ScriptStackTrace
    Write-Result $_.Exception.Message
    $script:acceptanceExitCode = 1
}
finally {
    if ($null -ne $originalProcessPath) {
        $env:Path = $originalProcessPath
    }
    [Console]::OutputEncoding = $originalConsoleOutputEncoding
}

$global:LASTEXITCODE = $script:acceptanceExitCode
exit $script:acceptanceExitCode
